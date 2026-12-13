"""
adb 기기 브라우저 라이브 뷰어.

    python adb_web_view.py            # http://127.0.0.1:8779/

adb 로 연결된 전 기기의 syslog(디버그메시지)를 실시간으로 보여주고, 같은 프로세스가
파일로도 저장한다(adb_console.py 의 DeviceLogger 재사용 - 저장 위치/형식 동일:
<out>\\<serial>\\<날짜>\\syslog.log). 화면 아래 입력창에서 기기 셸 명령도 실행할 수 있다.

기존 web_view.py(UART, 8778)와는 별개다. 같은 기기를 adb_console.py 와 이 뷰어가
동시에 기록하면 파일이 섞이니 하나만 띄울 것.
"""

from __future__ import annotations

import argparse
import json
import re
import threading
import time
import webbrowser
from collections import deque
from datetime import datetime
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from adb_console import DEFAULT_OUT, DeviceLogger, adb_serials

BUFFER_LINES = 5000
DISCOVER_INTERVAL_S = 5.0
VER_RE = re.compile(r"RecorderFWVersion\s*:\s*([^\s(]+)")
# 2.0.0.T5X 부터는 RecorderFWVersion/FW_VERSION 에 버전 숫자가 안 찍혀서("XVD-302_" 뿐)
# 부팅 때 찍히는 "F/W UPGRADE(<구>-><신>,OK)" 를 버전으로 쓴다.
UPG_RE = re.compile(r"F/W UPGRADE\([0-9A-Za-z._-]*->([0-9A-Za-z._-]+),\s*OK\)")
# 부팅 때 LogWriter 가 찍는 온전한 버전 줄: "FW_VERSION XVD-302_0cbae4_261125X" (버전이 비면 "XVD-302_" 뿐)
FULL_RE = re.compile(r"\bFW_VERSION\s+(\S+_[0-9A-Za-z][^\s(]*)")
SEARCH_TIME_LIMIT_S = 25.0

app = FastAPI(title="ADB Live Log Viewer")
_out_dir: Path = DEFAULT_OUT
_devices: dict[str, dict] = {}     # serial -> {logger, buf, seq, label}
_lock = threading.Lock()
_labels: dict[str, str] = {}       # serial -> 마지막으로 알아낸 FW 버전 (재시작해도 유지)


# 2026-11-26: 탭에 랙 번호(#1, #2 ...)를 같이 보여준다. 시리얼 -> 번호 대응은 이 파일 옆의
# unit_names.json 에 둔다. 요청마다 다시 읽으므로(파일이 바뀌었을 때만) 고친 뒤 재시작이 필요 없다.
# 파일이 없거나 깨졌으면 번호 없이 시리얼만 보인다.
UNIT_NAMES_PATH = Path(__file__).with_name("unit_names.json")
_unit_cache: dict = {"mtime": None, "names": {}}


def _unit_names() -> dict[str, str]:
    try:
        mtime = UNIT_NAMES_PATH.stat().st_mtime
    except OSError:
        _unit_cache.update(mtime=None, names={})
        return {}
    if mtime != _unit_cache["mtime"]:
        try:
            data = json.loads(UNIT_NAMES_PATH.read_text(encoding="utf-8-sig"))
            names = {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
        except (OSError, ValueError):
            names = {}
        _unit_cache.update(mtime=mtime, names=names)
    return _unit_cache["names"]


def _unit_sort_key(serial: str, unit: str):
    """번호가 있는 기기를 번호순으로 앞에, 없는 기기는 시리얼순으로 뒤에."""
    m = re.search(r"\d+", unit)
    return (0, int(m.group()), serial) if m else (1, 0, serial)


def _labels_path() -> Path:
    return _out_dir / "fw_labels.json"


def _load_labels() -> None:
    try:
        _labels.update(json.loads(_labels_path().read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass


def _set_label(serial: str, dev: dict, label: str) -> None:
    """버전 문자열이 비어 있거나 'XVD-302_' 처럼 숫자가 없는 값은 쓰지 않는다."""
    if not label or label.endswith("_") or dev["label"] == label:
        return
    dev["label"] = label
    _labels[serial] = label
    try:
        _labels_path().parent.mkdir(parents=True, exist_ok=True)
        _labels_path().write_text(json.dumps(_labels, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass


def _pick_label(text: str, current: str) -> str:
    """
    로그 텍스트(한 줄 또는 여러 줄)에서 탭에 쓸 버전을 고른다. 없으면 "".

    2026-11-26: 커밋 빌드(예: 0cbae4_261125X)는 "F/W UPGRADE(2.0.1.RC2X->261125X,OK)" 줄에 커밋 해시가
    잘려서 날짜만 찍힌다. 온전한 값은 "FW_VERSION XVD-302_0cbae4_261125X" 줄에 있으므로 그쪽을 먼저 쓴다.
    F/W UPGRADE 줄은 FW_VERSION 에 버전이 안 찍히는 FW(2.0.0.T5X 등)에서만 쓰고, 그 값이 지금 표시 중인
    버전의 뒷부분이면(잘린 같은 버전) 덮어쓰지 않는다.
    """
    full = FULL_RE.findall(text)
    if full:
        return full[-1]
    m = VER_RE.findall(text)
    m = [v for v in m if not v.endswith("_")]
    if m:
        return m[-1]
    upg = UPG_RE.findall(text)
    if upg and not (current and current.endswith(upg[-1])):
        return upg[-1]
    return ""


def _add_device(serial: str) -> None:
    with _lock:
        if serial in _devices:
            return
        lg = DeviceLogger(serial, _out_dir, False, None, None)
        dev = {"logger": lg, "buf": deque(maxlen=BUFFER_LINES), "seq": 0,
               "label": _labels.get(serial, "")}
        _devices[serial] = dev

    def on_line(text: str, dev=dev, serial=serial) -> None:
        with _lock:
            dev["seq"] += 1
            dev["buf"].append((dev["seq"], text))
        label = _pick_label(text, dev["label"])
        if label:
            dev["live"] = True        # 실시간으로 읽은 값이 늦게 끝난 파일 조회보다 우선한다
            _set_label(serial, dev, label)

    lg.listeners.append(on_line)
    threading.Thread(target=lg.run, daemon=True).start()
    threading.Thread(target=_probe_label, args=(serial, dev), daemon=True).start()


def _probe_label(serial: str, dev: dict) -> None:
    """뷰어를 늦게 켜도 탭에 제품/버전이 보이도록, 현재 부팅 syslog 에서 한 번 읽는다."""
    import subprocess
    # 버전 줄은 부팅/FOTA 때만 찍혀서 현재 파일엔 없을 수 있다 - 최신 파일부터
    # 로테이트 백업(.N)까지 거슬러 올라가며 처음 나오는 걸 쓴다(한 번만, 백그라운드).
    cmd = ("f=$(ls -t /mnt/user0/syslog_* 2>/dev/null | grep -v '[.][0-9]*$' | head -n 1); "
           "[ -n \"$f\" ] || exit 0; "
           "for x in $f $(ls -t $f.* 2>/dev/null); do "
           "r=$(grep -h -E 'F/W UPGRADE[(]|FW_VERSION [^ (]*_[0-9A-Za-z]|RecorderFWVersion : [^ (]*_[0-9A-Za-z]' $x | tail -n 6); "
           "if [ -n \"$r\" ]; then echo \"$r\"; break; fi; done")
    try:
        out = subprocess.run(["adb", "-s", serial, "exec-out", cmd],
                             capture_output=True, timeout=120).stdout
    except Exception:                                           # noqa: BLE001
        return
    text = out.decode("utf-8", errors="replace")
    label = _pick_label(text, "")
    if label and not dev.get("live"):
        _set_label(serial, dev, label)


def _discover_loop() -> None:
    while True:
        try:
            for s in adb_serials():
                _add_device(s)
        except Exception:                                       # noqa: BLE001
            pass
        time.sleep(DISCOVER_INTERVAL_S)


@app.get("/api/devices")
def api_devices():
    units = _unit_names()
    with _lock:
        devs = [{"serial": s, "unit": units.get(s, ""), "label": d["label"],
                 "connected": d["logger"].connected, "seq": d["seq"]}
                for s, d in _devices.items()]
    devs.sort(key=lambda x: _unit_sort_key(x["serial"], x["unit"]))
    return JSONResponse({"devices": devs})


@app.get("/api/log")
def api_log(serial: str = "", since: int = 0, n: int = 800):
    """since 이후 새 줄만 돌려준다. since=0 이면 최근 n 줄."""
    with _lock:
        d = _devices.get(serial)
        if d is None:
            return JSONResponse({"lines": [], "last": 0})
        items = [(q, t) for q, t in d["buf"] if q > since]
        last = d["seq"]
    if since == 0:
        items = items[-n:]
    return JSONResponse({"lines": items, "last": last})


@app.get("/api/search")
def api_search(serial: str = "", q: str = "", regex: int = 0, case: int = 0,
               days: int = 3, limit: int = 500):
    """
    저장 파일(<out>/<serial>/<날짜>/syslog.log)에서 찾는다. 화면 버퍼는 최근 수 분치뿐이라
    그 전 로그는 여기서만 찾을 수 있다. 일치한 줄 중 최근 limit 줄을 시간순으로 돌려준다.
    """
    if not q:
        return JSONResponse({"ok": False, "msg": "검색어가 비었습니다"})
    try:
        rx = re.compile(q if regex else re.escape(q), 0 if case else re.I)
    except re.error as e:
        return JSONResponse({"ok": False, "msg": f"정규식 오류: {e}"})
    base = _out_dir / serial
    if not re.fullmatch(r"[0-9A-Za-z._-]+", serial or "") or serial in (".", "..") or not base.is_dir():
        return JSONResponse({"ok": False, "msg": "저장된 로그가 없습니다"})
    day_dirs = sorted((p for p in base.iterdir() if p.is_dir() and (p / "syslog.log").exists()),
                      key=lambda p: p.name)[-max(1, days):]
    hits: deque = deque(maxlen=limit)
    total = scanned = 0
    partial = False
    t0 = time.monotonic()
    for d in day_dirs:
        with open(d / "syslog.log", "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                scanned += 1
                if rx.search(line):
                    total += 1
                    hits.append((d.name, line.rstrip("\r\n")))
                if scanned % 20000 == 0 and time.monotonic() - t0 > SEARCH_TIME_LIMIT_S:
                    partial = True
                    break
        if partial:
            break
    return JSONResponse({"ok": True, "matches": list(hits), "total": total, "scanned": scanned,
                         "days": [d.name for d in day_dirs], "partial": partial})


class ExecReq(BaseModel):
    serial: str
    cmd: str


_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost"}


@app.post("/api/exec")
def api_exec(req: ExecReq, request: Request):
    # --lan 으로 외부에 열어도 기기 셸 명령은 이 PC(루프백)에서 온 요청만 받는다.
    host = request.client.host if request.client else ""
    if host not in _LOCAL_HOSTS:
        return JSONResponse({"ok": False, "msg": "원격 접속에서는 명령 실행이 막혀 있습니다(읽기 전용)"},
                            status_code=403)
    with _lock:
        d = _devices.get(req.serial)
    if d is None:
        return JSONResponse({"ok": False, "msg": "알 수 없는 기기"})
    cmd = req.cmd.strip()
    if not cmd:
        return JSONResponse({"ok": False, "msg": "빈 명령"})
    d["logger"].exec_cmd(cmd)      # 결과는 로그 스트림(리스너)으로도 화면에 나온다
    return JSONResponse({"ok": True})


@app.get("/api/info")
def api_info():
    return JSONResponse({"out": str(_out_dir)})


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return PAGE


PAGE = r"""<!doctype html><html lang="ko"><meta charset="utf-8">
<title>ADB Live Log</title>
<style>
:root{--bg:#14151a;--fg:#e6e6e6;--dim:#8b8f98;--line:#2a2c35;--card:#1b1d24;
      --ok:#4ea672;--ng:#d05a52;--warn:#c8912f;--acc:#5b8dd6}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);height:100vh;display:flex;
     flex-direction:column;font:14px/1.5 "Malgun Gothic",system-ui,sans-serif}
header{display:flex;gap:6px;align-items:center;padding:8px 14px;
       border-bottom:1px solid var(--line);flex-wrap:wrap}
h1{font-size:15px;font-weight:500;margin:0 14px 0 0}
#tabs{display:flex;gap:4px;flex-wrap:wrap}
button.tab{background:none;border:none;color:var(--dim);padding:6px 11px;
     cursor:pointer;font-size:13px;border-radius:6px;font-family:inherit;text-align:left}
button.tab.on{background:var(--card);color:var(--fg)}
button.tab .dot{display:inline-block;width:7px;height:7px;border-radius:50%;
     margin-right:6px;background:var(--ng)}
button.tab.live .dot{background:var(--ok)}
button.tab b.unit{color:var(--acc);font-weight:600}
button.tab small{display:block;color:var(--dim);font-size:10px;margin-left:13px}
#bar{display:flex;gap:8px;align-items:center;padding:8px 14px;
     border-bottom:1px solid var(--line);flex-wrap:wrap;font-size:12px;color:var(--dim)}
#bar input[type=text]{background:#0e0f13;border:1px solid var(--line);color:var(--fg);
     border-radius:6px;padding:5px 8px;font:12px Consolas,monospace;width:260px}
#bar input.bad{border-color:var(--ng)}
#bar button{background:var(--card);border:1px solid var(--line);color:var(--fg);
     border-radius:6px;padding:5px 11px;cursor:pointer;font-family:inherit;font-size:12px}
#out{flex:1;overflow:auto;padding:10px 14px;background:#0e0f13;
     font:13px/1.5 Consolas,monospace;white-space:pre-wrap;word-break:break-all}
#out div.l-err{color:var(--ng)}#out div.l-hit{color:var(--ok)}
#out div.l-mark{color:var(--acc)}#out div.l-krn{color:var(--dim)}
#cmdbar{display:flex;gap:8px;padding:8px 14px;border-top:1px solid var(--line)}
#cmdbar input{flex:1;background:#0e0f13;border:1px solid var(--line);color:var(--fg);
     border-radius:6px;padding:8px 10px;font:13px Consolas,monospace}
#cmdbar button{background:var(--card);border:1px solid var(--line);color:var(--fg);
     border-radius:6px;padding:8px 14px;cursor:pointer;font-family:inherit}
#msg{padding:0 14px 6px;font-size:11px;color:var(--dim)}
.hide{display:none!important}
#fbar{display:flex;gap:8px;align-items:center;padding:7px 14px;background:#1b1d24;
      border-bottom:1px solid var(--line);flex-wrap:wrap;font-size:12px;color:var(--dim)}
#fbar input[type=text]{background:#0e0f13;border:1px solid var(--acc);color:var(--fg);
      border-radius:6px;padding:5px 8px;font:13px Consolas,monospace;width:280px}
#fbar input.bad{border-color:var(--ng)}
#fbar select,#fbar button{background:var(--card);border:1px solid var(--line);color:var(--fg);
      border-radius:6px;padding:4px 10px;cursor:pointer;font-family:inherit;font-size:12px}
#fcnt{min-width:90px;color:var(--fg);font-variant-numeric:tabular-nums}
mark.fm{background:#6b5200;color:#fff;border-radius:2px;padding:0 1px}
mark.fm.cur{background:#e0a100;color:#000;outline:1px solid #ffd27a}
#out div.l-sav{color:var(--fg)}#out span.dt{color:var(--dim)}
</style>
<header><h1>ADB Live Log</h1><div id="tabs"></div></header>
<div id="bar">
  보기 필터 <input type="text" id="flt" placeholder="포함 정규식 (예: FOTA|ServerCmdQueue)">
  제외 <input type="text" id="exc" placeholder="제외 정규식">
  <label><input type="checkbox" id="follow" checked> 자동 스크롤</label>
  <button onclick="clearView()">화면 지우기</button>
  <button onclick="openFind()">찾기 (Ctrl+F)</button>
  <span id="info"></span>
</div>
<div id="fbar" class="hide">
  찾기 <input type="text" id="fq" placeholder="찾을 단어 (Enter: 다음, Shift+Enter: 이전, Esc: 닫기)" autocomplete="off">
  <label><input type="checkbox" id="fre"> 정규식</label>
  <label><input type="checkbox" id="fcase"> 대소문자</label>
  <select id="fscope" title="화면: 지금 보이는 로그 / 저장 파일: 최근 3일 저장분 전체">
    <option value="screen">화면</option><option value="saved">저장 파일(최근 3일)</option>
  </select>
  <button id="fprev" onclick="stepFind(-1)">▲ 이전</button>
  <button id="fnext" onclick="stepFind(1)">▼ 다음</button>
  <span id="fcnt"></span>
  <button onclick="closeFind()">닫기</button>
</div>
<div id="out"></div>
<div id="msg">필터는 화면에만 적용됩니다 - 파일에는 전부 저장됩니다. 한 번 실행하고 끝나는 명령만 가능합니다(vi/top 불가).</div>
<div id="cmdbar">
  <input id="cmd" type="text" placeholder="기기에서 실행할 셸 명령 입력 후 Enter (예: cat /proc/version)"
         onkeydown="if(event.key==='Enter') runCmd()">
  <button onclick="runCmd()">실행</button>
</div>
<script>
const MAXV = 4000;
let devs=[], sel=null;
let lines={}, last={};          // serial -> [[seq,text]], serial -> last seq
let incRe=null, excRe=null;
let findRe=null, curEl=null, resultMode=false, lastSavedKey='', fTimer=null;
const out=document.getElementById('out');
const store=(k,v)=>{try{localStorage.setItem(k,v)}catch(e){}};
const load=(k,d)=>{try{return localStorage.getItem(k) ?? d}catch(e){return d}};
const fltEl=document.getElementById('flt'), excEl=document.getElementById('exc');
fltEl.value=load('flt',''); excEl.value=load('exc','\\[cds_ol\\]');

const esc=s=>String(s??'').replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
function mk(el,v){
  try{ el.classList.remove('bad'); return v?new RegExp(v,'i'):null; }
  catch(e){ el.classList.add('bad'); return null; }
}
function cls(t){
  if(t.startsWith('###')) return 'l-mark';
  if(/Kernel panic|Call trace|segfault|Oops|FAIL|error/i.test(t)) return 'l-err';
  if(/ServerCmdQueue|SvrKey|RecorderFWVersion|FOTA|DOWNLOAD FW/.test(t)) return 'l-hit';
  if(/ kernel: /.test(t)) return 'l-krn';
  return '';
}
function visible(t){
  if(t.startsWith('###')) return true;       // 명령/연결 마커는 항상 보인다
  if(incRe && !incRe.test(t)) return false;
  if(excRe && excRe.test(t)) return false;
  return true;
}
function hl(t){            // 찾기 단어를 <mark> 로 감싼다 (찾기가 켜져 있을 때만)
  if(!findRe) return esc(t);
  let r='', i=0, m; findRe.lastIndex=0;
  while((m=findRe.exec(t))){
    if(m[0]===''){ findRe.lastIndex++; continue; }
    r+=esc(t.slice(i,m.index))+'<mark class="fm">'+esc(m[0])+'</mark>';
    i=m.index+m[0].length;
  }
  return r+esc(t.slice(i));
}
function lineHtml(t){ const c=cls(t); return '<div'+(c?' class="'+c+'"':'')+'>'+hl(t)+'</div>'; }

function applyFilters(){
  incRe=mk(fltEl,fltEl.value); excRe=mk(excEl,excEl.value);
  store('flt',fltEl.value); store('exc',excEl.value);
  redraw();
}
function redraw(){
  const arr=lines[sel]||[];
  out.innerHTML=arr.filter(x=>visible(x[1])).slice(-MAXV).map(x=>lineHtml(x[1])).join('');
  out.scrollTop=out.scrollHeight;
}
function clearView(){ lines[sel]=[]; out.innerHTML=''; }
fltEl.oninput=applyFilters; excEl.oninput=applyFilters;

function drawTabs(){
  tabs.innerHTML=devs.map(d=>
    '<button class="tab '+(d.serial===sel?'on ':'')+(d.connected?'live':'')+'" '
    +'onclick="pick(\''+d.serial+'\')"><span class="dot"></span>'
    +(d.unit?'<b class="unit">'+esc(d.unit)+'</b> ':'')+esc(d.serial)
    +'<small>'+esc(d.label||'...')+'</small></button>').join('');
}
function pick(s){
  if(s===sel) return; sel=s; drawTabs(); resultMode=false; lastSavedKey=''; redraw(); poll();
  if(findOpen()) runFind();
}

// ---- 찾기 (Ctrl+F) ---------------------------------------------------------
// 브라우저 기본 찾기는 로그가 계속 갱신돼서 하이라이트가 풀리고, 화면 밖(오래된) 로그는
// 못 찾는다. 그래서 따로 만들었다: 화면 모드는 보이는 줄, 저장 파일 모드는 최근 3일 전체.
const fbar=document.getElementById('fbar'), fq=document.getElementById('fq'),
      fre=document.getElementById('fre'), fcase=document.getElementById('fcase'),
      fscope=document.getElementById('fscope'), fcnt=document.getElementById('fcnt');
const findOpen=()=>!fbar.classList.contains('hide');
function openFind(){
  fbar.classList.remove('hide'); fq.focus(); fq.select();
  if(fq.value) runFind();
}
function closeFind(){
  fbar.classList.add('hide'); findRe=null; curEl=null; resultMode=false; lastSavedKey='';
  fcnt.textContent=''; redraw();
}
function buildFindRe(){
  fq.classList.remove('bad');
  const v=fq.value; if(!v) return null;
  try{
    return new RegExp(fre.checked?v:v.replace(/[.*+?^${}()|[\]\\]/g,'\\$&'), fcase.checked?'g':'gi');
  }catch(e){ fq.classList.add('bad'); return null; }
}
function marks(){ return Array.from(out.querySelectorAll('mark.fm')); }
function showCount(){
  const ms=marks();
  if(!findRe){ fcnt.textContent=''; return; }
  const i=curEl?ms.indexOf(curEl):-1;
  fcnt.textContent=ms.length?((i>=0?i+1:'-')+' / '+ms.length+(resultMode?' (저장)':'')):'없음';
}
function gotoMark(i){
  const ms=marks(); if(!ms.length){ curEl=null; showCount(); return; }
  i=((i%ms.length)+ms.length)%ms.length;
  if(curEl) curEl.classList.remove('cur');
  curEl=ms[i]; curEl.classList.add('cur');
  curEl.scrollIntoView({block:'center'});
  follow.checked=false;                 // 자동 스크롤이 보던 위치를 끌고 가지 않게
  showCount();
}
function stepFind(d){
  if(fscope.value==='saved' && savedKey()!==lastSavedKey){ runFind(); return; }
  const ms=marks(); if(!ms.length) return;
  const i=curEl?ms.indexOf(curEl):-1;
  gotoMark(i<0?(d>0?0:ms.length-1):i+d);
}
const savedKey=()=>[sel,fq.value,fre.checked,fcase.checked].join('|');
async function runFind(){
  findRe=buildFindRe(); curEl=null;
  if(!findRe){ resultMode=false; fcnt.textContent=fq.value?'식 오류':''; redraw(); return; }
  if(fscope.value==='saved'){
    if(!sel) return;
    fcnt.textContent='검색 중...';
    const key=savedKey();
    try{
      const r=await (await fetch('/api/search?serial='+encodeURIComponent(sel)+'&q='+encodeURIComponent(fq.value)
        +'&regex='+(fre.checked?1:0)+'&case='+(fcase.checked?1:0))).json();
      if(key!==savedKey()) return;      // 검색 중에 검색어가 바뀜
      if(!r.ok){ fcnt.textContent=r.msg; return; }
      lastSavedKey=key; resultMode=true;
      const head='<div class="l-mark">### 저장 파일 검색 \''+esc(fq.value)+'\' : '+r.total+'건'
        +(r.total>r.matches.length?' 중 최근 '+r.matches.length+'건':'')
        +' (대상 '+esc(r.days.join(', '))+', '+r.scanned+'줄 검사'+(r.partial?', 시간 초과로 일부만':'')+')</div>';
      out.innerHTML=head+r.matches.map(x=>'<div class="l-sav"><span class="dt">'+esc(x[0])+'</span> '+hl(x[1])+'</div>').join('');
      const ms=marks(); gotoMark(ms.length-1);     // 가장 최근 일치부터
    }catch(e){ fcnt.textContent='검색 실패'; }
    return;
  }
  resultMode=false;
  redraw();                              // findRe 로 하이라이트해서 다시 그린다
  const ms=marks(); if(ms.length) gotoMark(ms.length-1); else showCount();
}
fq.addEventListener('input',()=>{
  clearTimeout(fTimer);
  if(fscope.value==='saved'){ lastSavedKey=''; return; }   // 저장 파일 검색은 Enter 로 시작
  fTimer=setTimeout(runFind,150);
});
fq.addEventListener('keydown',e=>{
  if(e.key==='Enter'){
    e.preventDefault();
    if(fscope.value==='saved' && savedKey()!==lastSavedKey) runFind(); else stepFind(e.shiftKey?-1:1);
  }
});
fre.onchange=fcase.onchange=fscope.onchange=()=>{ lastSavedKey=''; if(fq.value) runFind(); };
document.addEventListener('keydown',e=>{
  if((e.ctrlKey||e.metaKey)&&!e.altKey&&e.key.toLowerCase()==='f'){ e.preventDefault(); openFind(); }
  else if(e.key==='F3' && findOpen()){ e.preventDefault(); stepFind(e.shiftKey?-1:1); }
  else if(e.key==='Escape' && findOpen()){ closeFind(); }
});

async function boot(){
  try{
    devs=(await (await fetch('/api/devices')).json()).devices;
    if(!sel && devs.length) sel=devs[0].serial;
    drawTabs();
  }catch(e){}
}
async function poll(){
  if(!sel) return;
  const s=sel;
  try{
    const r=await (await fetch('/api/log?serial='+encodeURIComponent(s)+'&since='+(last[s]||0))).json();
    if(!lines[s]) lines[s]=[];
    if(r.lines.length){
      lines[s].push(...r.lines);
      if(lines[s].length>MAXV*2) lines[s]=lines[s].slice(-MAXV);
      last[s]=r.last;
      if(s===sel && !resultMode){          // 저장 파일 검색 결과를 보는 중이면 화면을 건드리지 않는다
        const add=r.lines.filter(x=>visible(x[1])).map(x=>lineHtml(x[1])).join('');
        if(add){
          out.insertAdjacentHTML('beforeend',add);
          while(out.childElementCount>MAXV) out.removeChild(out.firstChild);
          if(follow.checked) out.scrollTop=out.scrollHeight;
          if(findRe) showCount();
        }
      }
    } else if(r.last<(last[s]||0)){ last[s]=0; }
  }catch(e){}
}
async function runCmd(){
  const v=cmd.value.trim(); if(!v||!sel) return;
  cmd.value='';
  await fetch('/api/exec',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({serial:sel,cmd:v})});
  poll();
}
fetch('/api/info').then(r=>r.json()).then(d=>info.textContent='저장: '+d.out+'\\<시리얼>');
applyFilters(); boot();
setInterval(poll,300); setInterval(boot,3000);
</script></html>"""


def main() -> None:
    global _out_dir
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8779)
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--lan", action="store_true",
                    help="0.0.0.0 으로 열어 다른 PC 에서도 보게 한다(원격은 읽기 전용, /api/exec 차단)")
    a = ap.parse_args()
    _out_dir = Path(a.out)
    _load_labels()

    threading.Thread(target=_discover_loop, daemon=True).start()
    url = f"http://127.0.0.1:{a.port}/"
    print(f"ADB 라이브 뷰어 -> {url}   저장: {_out_dir}   (Ctrl+C 로 종료)")
    if not a.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    if a.lan:
        print(f"  LAN 공개: http://<이 PC IP>:{a.port}/  (원격은 읽기 전용, 방화벽에서 허용 IP 제한할 것)")
    uvicorn.run(app, host="0.0.0.0" if a.lan else "127.0.0.1", port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
