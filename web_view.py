"""
브라우저 로그 뷰어 - 2단계 보완.

    python web_view.py

터미널 스크롤로는 보기 불편하다는 피드백으로 추가함. CoTerm 처럼 화면으로
보는 용도이고, 읽기 전용이다 - 입력은 input_console.py 로만 한다
(쓰기는 한 번에 1접속 제한이 걸려 있어 여기서 같이 손대면 안 된다).

monitor.py(하네스)의 화면 구성을 참고했지만 완전히 별개 파일이다.
하네스는 전혀 건드리지 않는다. config/duts.yaml 경로만 읽어서 참조한다.
"""

from __future__ import annotations

import argparse
import asyncio
import socket as pysocket
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime
from pathlib import Path

import uvicorn
import yaml
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

ROOT = Path(__file__).resolve().parent
DEFAULT_DUT_CONFIG = ROOT.parent / "crx-harness" / "config" / "duts.yaml"
CONTROL_PORT_BASE = 17000
CAPTURE_POLL_S = 0.3

app = FastAPI(title="CRX Continuous Log Viewer")
_duts_cache: list[dict] | None = None
_capture_threads: dict[str, dict] = {}   # dut 이름 -> {"stop_event", "out_path", "thread"}


def _load_duts(path: Path) -> list[dict]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    defaults = raw.get("defaults") or {}
    return [{**defaults, **d} for d in raw.get("duts", [])]


def _duts() -> list[dict]:
    global _duts_cache
    if _duts_cache is None:
        _duts_cache = _load_duts(DEFAULT_DUT_CONFIG)
    return _duts_cache


def _today_dir(base: Path) -> Path:
    return base / "continuous" / datetime.now().strftime("%Y-%m-%d")


def _resolve_latest(dir_: Path) -> Path | None:
    marker = dir_ / "latest.txt"
    try:
        if marker.exists():
            p = dir_ / marker.read_text(encoding="utf-8").strip()
            if p.exists():
                return p
    except OSError:
        pass
    # 2026-12-09: latest.txt 가 없으면 폴더의 가장 최근 *.log 를 쓴다.
    # continuous_log.py 의 14일 보관 정리가 쓰고 있는 날짜 폴더의
    # latest.txt 를 지워서 3대 화면이 빈 채로 나왔다.
    try:
        logs = list(dir_.glob("*.log"))
        if logs:
            return max(logs, key=lambda q: q.stat().st_mtime)
    except OSError:
        pass
    return None


def _current_log_path(base_log_dir: Path) -> Path | None:
    """
    오늘 폴더를 우선 찾고, 자정을 넘겨 재시작 전이라 어제 폴더에 계속 쓰는
    중이면 continuous/ 밑에서 가장 최근에 바뀐 폴더를 대신 찾는다.
    """
    p = _resolve_latest(_today_dir(base_log_dir))
    if p is not None:
        return p
    cont = base_log_dir / "continuous"
    if not cont.is_dir():
        return None
    subs = [d for d in cont.iterdir() if d.is_dir()]
    if not subs:
        return None
    latest_dir = max(subs, key=lambda d: d.stat().st_mtime)
    return _resolve_latest(latest_dir)


def _tail_lines(path: Path, n: int) -> list[str]:
    # 파일 끝부분만 읽는다. 예전에는 파일 전체를 읽었는데, 연속 로그는 200MB 까지
    # 커지고 화면은 0.4초마다 묻기 때문에 응답이 아예 안 나왔다
    # (2026-11-30 실측: 190MB 파일, 뷰어 메모리 1.1GB, 요청 15초 넘게 무응답).
    # 줄은 "\n" 으로만 나눈다 - 이유는 view_log.py 의 tail_lines() 주석 참고.
    chunk = 256 * 1024
    with path.open("rb") as f:
        f.seek(0, 2)
        size = f.tell()
        while True:
            start = max(0, size - chunk)
            f.seek(start)
            data = f.read(size - start)
            # 줄이 모자라면 더 앞에서부터 다시 읽는다 (최대 8MB)
            if start == 0 or data.count(b"\n") > n or chunk >= 8 * 1024 * 1024:
                break
            chunk *= 4
    lines = data.decode("utf-8", errors="replace").split("\n")
    if start > 0:
        lines = lines[1:]            # 중간에서 잘린 첫 줄은 버린다
    if lines and lines[-1] == "":
        lines.pop()
    return lines[-n:]


@app.get("/api/duts")
def api_duts():
    return JSONResponse({"duts": [{"name": d["name"], "product": d.get("product", "")}
                                   for d in _duts()]})


def _product(d: dict) -> str:
    # continuous_log.py 의 product = dut.get("product") or name.upper() 와
    # 반드시 같은 공식이어야 한다 - 마커 파일 경로가 거기서 맞춰져 있다.
    return d.get("product") or d["name"].upper()


def _pause_marker(d: dict) -> Path:
    return Path(d["log_dir"]) / f"dut_{_product(d)}.pause_request"


def _paused_status(d: dict) -> Path:
    return Path(d["log_dir"]) / f"dut_{_product(d)}.paused"


def _alive_file(d: dict) -> Path:
    return Path(d["log_dir"]) / f"dut_{_product(d)}.alive"


ALIVE_MAX_AGE_S = 8.0       # 로거 heartbeat 는 2초마다 갱신된다
SPAWN_GRACE_S = 25.0        # 로거를 띄운 직후 heartbeat 가 찍히기까지 기다려주는 시간
_spawned_at: dict[str, float] = {}


def _logger_alive(d: dict) -> bool:
    try:
        return time.time() - _alive_file(d).stat().st_mtime < ALIVE_MAX_AGE_S
    except OSError:
        return False


def _connection_state(d: dict) -> str:
    """
    running  정상 수집 중
    pausing  해제 요청은 갔는데 로거가 아직 포트를 안 놓음
    paused   포트를 반납하고 대기 중
    resuming 재연결 요청은 갔는데 로거가 아직 포트를 안 잡음
    starting 로거 프로세스를 방금 띄움
    down     로거 프로세스가 없음 (죽었거나 PC 재부팅 후 안 띄움)
    """
    if not _logger_alive(d):
        if time.time() - _spawned_at.get(d["name"], 0) < SPAWN_GRACE_S:
            return "starting"
        return "down"
    req = _pause_marker(d).exists()
    status = _paused_status(d).exists()
    if req and status:
        return "paused"
    if req:
        return "pausing"
    if status:
        return "resuming"
    return "running"


def _spawn_logger(d: dict) -> None:
    """continuous_log.py 를 뷰어와 독립된 프로세스로 띄운다 (뷰어를 닫아도 계속 돈다)."""
    base = Path(d["log_dir"])
    base.mkdir(parents=True, exist_ok=True)
    err = (base / "logger_stderr.log").open("ab")
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(
        [sys.executable, "-u", "continuous_log.py", "--dut", d["name"],
         "--dut-config", str(DEFAULT_DUT_CONFIG)],
        cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err,
        creationflags=flags, close_fds=True)
    _spawned_at[d["name"]] = time.time()


@app.get("/api/log")
def api_log(dut: str = "", n: int = 300):
    d = next((x for x in _duts() if x["name"] == dut), None)
    if d is None:
        return JSONResponse({"lines": [], "path": None, "mtime": None, "state": "down"})
    state = _connection_state(d)
    path = _current_log_path(Path(d["log_dir"]))
    if path is None:
        return JSONResponse({"lines": [], "path": None, "mtime": None, "state": state})
    return JSONResponse({
        "lines": _tail_lines(path, n),
        "path": str(path),
        "mtime": path.stat().st_mtime,
        "state": state,
    })


@app.post("/api/connection/disconnect")
def connection_disconnect(dut: str = ""):
    d = next((x for x in _duts() if x["name"] == dut), None)
    if d is None:
        return JSONResponse({"ok": False, "msg": "알 수 없는 DUT"})
    if not _logger_alive(d):
        return JSONResponse({"ok": False, "msg": "로거가 꺼져 있습니다 - 먼저 '로거 시작'을 누르세요"})
    marker = _pause_marker(d)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(datetime.now().isoformat(), encoding="utf-8")
    return JSONResponse({"ok": True})


@app.post("/api/connection/reconnect")
def connection_reconnect(dut: str = ""):
    d = next((x for x in _duts() if x["name"] == dut), None)
    if d is None:
        return JSONResponse({"ok": False, "msg": "알 수 없는 DUT"})
    try:
        _pause_marker(d).unlink()
    except OSError:
        pass
    if _logger_alive(d):
        return JSONResponse({"ok": True, "started": False})
    # 로거가 죽어 있으면 요청을 지워봐야 받아줄 프로세스가 없다 - 직접 다시 띄운다.
    # 죽은 프로세스가 남긴 .paused 도 같이 치운다(새 로거도 시작 때 치우지만 그 사이 표시가 어긋난다).
    if time.time() - _spawned_at.get(d["name"], 0) < SPAWN_GRACE_S:
        return JSONResponse({"ok": True, "started": False})
    try:
        _paused_status(d).unlink()
    except OSError:
        pass
    try:
        _spawn_logger(d)
    except OSError as e:
        return JSONResponse({"ok": False, "msg": f"로거 시작 실패: {e}"})
    return JSONResponse({"ok": True, "started": True})


def _captures_dir(base_log_dir: Path) -> Path:
    d = base_log_dir / "captures"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _capture_worker(base_log_dir: Path, out_path: Path, stop_event: threading.Event) -> None:
    """
    "시작"을 누른 순간부터 바로바로 새 파일에 이어 쓴다(사후에 원본에서
    잘라내는 게 아니라). 연속 로그가 회전되거나(200MB) 자정 이후
    재시작되면 그 새 파일로 자동으로 갈아탄다.
    """
    cur_path: Path | None = None
    pos = 0
    with out_path.open("ab") as out_f:
        while not stop_event.is_set():
            new_path = _current_log_path(base_log_dir)
            if new_path is None:
                time.sleep(CAPTURE_POLL_S)
                continue
            if new_path != cur_path:
                cur_path = new_path
                pos = 0                      # 새 파일은 처음부터 따라간다
            try:
                size = cur_path.stat().st_size
            except OSError:
                time.sleep(CAPTURE_POLL_S)
                continue
            if size < pos:
                pos = 0
            if size > pos:
                with cur_path.open("rb") as f:
                    f.seek(pos)
                    data = f.read()
                out_f.write(data)
                out_f.flush()
                pos = size
            time.sleep(CAPTURE_POLL_S)


@app.post("/api/capture/start")
def capture_start(dut: str = ""):
    d = next((x for x in _duts() if x["name"] == dut), None)
    if d is None:
        return JSONResponse({"ok": False, "msg": "알 수 없는 DUT"})
    if dut in _capture_threads:
        return JSONResponse({"ok": False, "msg": "이미 저장 중입니다"})
    base_log_dir = Path(d["log_dir"])
    if _current_log_path(base_log_dir) is None:
        return JSONResponse({"ok": False, "msg": "아직 로그 파일이 없습니다"})

    out_dir = _captures_dir(base_log_dir)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = out_dir / f"{dut}_{stamp}.txt"
    stop_event = threading.Event()
    th = threading.Thread(target=_capture_worker,
                          args=(base_log_dir, out_path, stop_event), daemon=True)
    _capture_threads[dut] = {"stop_event": stop_event, "out_path": out_path, "thread": th}
    th.start()
    return JSONResponse({"ok": True, "file": out_path.name})


@app.post("/api/capture/stop")
def capture_stop(dut: str = ""):
    cap = _capture_threads.pop(dut, None)
    if cap is None:
        return JSONResponse({"ok": False, "msg": "저장 중이 아닙니다"})
    cap["stop_event"].set()
    cap["thread"].join(timeout=CAPTURE_POLL_S * 5)

    out_path: Path = cap["out_path"]
    try:
        data = out_path.read_bytes()
    except OSError:
        data = b""
    return JSONResponse({
        "ok": True,
        "file": out_path.name,
        "bytes": len(data),
        "lines": data.count(b"\n"),
        "download": f"/api/capture/download?dut={dut}&file={out_path.name}",
    })


@app.get("/api/capture/download")
def capture_download(dut: str = "", file: str = ""):
    d = next((x for x in _duts() if x["name"] == dut), None)
    if d is None:
        return JSONResponse({"error": "알 수 없는 DUT"}, status_code=404)
    safe_name = Path(file).name          # 경로 조작 방지 - 파일명만 받는다
    p = _captures_dir(Path(d["log_dir"])) / safe_name
    if not p.exists():
        return JSONResponse({"error": "파일 없음"}, status_code=404)
    return FileResponse(p, filename=safe_name, media_type="text/plain")


@app.websocket("/ws/input")
async def ws_input(websocket: WebSocket, dut: str):
    """
    브라우저 <-> continuous_log.py 의 입력 소켓(127.0.0.1:1700X) 중계.
    한 번에 1접속 제한은 continuous_log.py 쪽 InputGate 가 그대로 지킨다 -
    여기서는 그냥 웹소켓 메시지를 그 소켓으로 전달만 한다.
    """
    await websocket.accept()
    d = next((x for x in _duts() if x["name"] == dut), None)
    if d is None or d.get("pdu_channel") is None:
        await websocket.send_json({"type": "error", "msg": "알 수 없는 DUT 이거나 pdu_channel 설정이 없습니다"})
        await websocket.close()
        return
    port = CONTROL_PORT_BASE + int(d["pdu_channel"])

    loop = asyncio.get_event_loop()
    try:
        sock = await loop.run_in_executor(
            None, lambda: pysocket.create_connection(("127.0.0.1", port), timeout=5))
    except OSError as e:
        await websocket.send_json({"type": "error", "msg": f"입력 접속 실패: {e}"})
        await websocket.close()
        return

    greeting = await loop.run_in_executor(None, lambda: sock.recv(4096))
    text = greeting.decode("utf-8", errors="replace")
    if text.startswith("BUSY"):
        await websocket.send_json({"type": "busy", "msg": text.strip()})
        sock.close()
        await websocket.close()
        return

    await websocket.send_json({"type": "ok"})
    try:
        while True:
            msg = await websocket.receive_text()
            await loop.run_in_executor(
                None, lambda m=msg: sock.sendall((m + "\n").encode("utf-8")))
    except WebSocketDisconnect:
        pass
    finally:
        sock.close()


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return PAGE


PAGE = r"""<!doctype html><html lang="ko"><meta charset="utf-8">
<title>CRX Continuous Log Viewer</title>
<style>
:root{--bg:#14151a;--fg:#e6e6e6;--dim:#8b8f98;--line:#2a2c35;--card:#1b1d24;
      --ok:#4ea672;--ng:#d05a52;--warn:#c8912f;--acc:#5b8dd6}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
     font:14px/1.6 "Malgun Gothic",system-ui,sans-serif}
header{display:flex;gap:4px;align-items:center;padding:10px 16px;
       border-bottom:1px solid var(--line)}
h1{font-size:15px;font-weight:500;margin:0 20px 0 0}
button.tab{background:none;border:none;color:var(--dim);padding:7px 14px;
     cursor:pointer;font-size:14px;border-radius:6px;font-family:inherit}
button.tab.on{background:var(--card);color:var(--fg)}
button.tab .dot{display:inline-block;width:7px;height:7px;border-radius:50%;
     margin-right:6px;background:var(--dim)}
button.tab.live .dot{background:var(--ok)}
#path{margin-left:auto;font-size:11px;color:var(--dim);word-break:break-all;
      max-width:46vw;text-align:right}
main{padding:16px}
#grid{height:calc(100vh - 140px);display:grid;gap:8px;
      grid-template-columns:repeat(2,1fr);grid-template-rows:repeat(2,1fr)}
.pane{display:flex;flex-direction:column;min-height:0;min-width:0;
      background:#0e0f13;border:1px solid var(--line);border-radius:8px;
      overflow:hidden;cursor:pointer}
.pane.sel{border-color:var(--acc)}
.pane.paused{opacity:.6}
.pane-head{display:flex;align-items:center;gap:6px;padding:6px 10px;
      border-bottom:1px solid var(--line);font-size:12px;color:var(--dim);
      flex:0 0 auto}
.pane-head .dot{display:inline-block;width:7px;height:7px;border-radius:50%;
      background:var(--dim)}
.pane-head.live .dot{background:var(--ok)}
.pane-head .name{color:var(--fg)}
.pane-head .disc-btn{margin-left:auto;background:var(--card);border:1px solid var(--line);
      color:var(--fg);border-radius:5px;padding:3px 9px;cursor:pointer;
      font-family:inherit;font-size:11px}
.pane-head .disc-btn.active{color:var(--warn);border-color:var(--warn)}
.pane-head .disc-btn:disabled{opacity:.5;cursor:default}
.pane-body{flex:1;overflow:auto;padding:10px;cursor:text;
      font:13px/1.55 Consolas,monospace;white-space:pre-wrap;word-break:break-all}
.l-err{color:var(--ng)}.l-hit{color:var(--ok)}.l-krn{color:var(--dim)}
.l-input{color:var(--acc)}
.empty{color:var(--dim);padding:14px 0}
#inputbar{display:flex;gap:8px;align-items:center;margin-top:10px}
#inputbar input[type=text]{flex:1;background:#0e0f13;border:1px solid var(--line);
     color:var(--fg);border-radius:6px;padding:8px 10px;font:13px Consolas,monospace}
#inputbar input[type=text]:disabled{opacity:.4}
#inputbar button{background:var(--card);border:1px solid var(--line);color:var(--fg);
     border-radius:6px;padding:8px 14px;cursor:pointer;font-family:inherit}
#inputbar button.danger{color:var(--ng)}
#instatus{font-size:12px;color:var(--dim);min-width:120px}
#capturebar{display:flex;gap:8px;align-items:center}
#capturebar button{background:var(--card);border:1px solid var(--line);color:var(--fg);
     border-radius:6px;padding:7px 14px;cursor:pointer;font-family:inherit;font-size:13px}
#capturebar button.danger{color:var(--ng)}
#capstatus{font-size:12px;color:var(--dim);white-space:nowrap;overflow:hidden;
     text-overflow:ellipsis;max-width:34vw}
#capstatus a{color:var(--acc)}
</style>
<header>
  <h1>CRX Continuous Log</h1>
  <div id="tabs"></div>
  <div id="capturebar">
    <button id="capbtn" onclick="toggleCapture()">로그 저장 시작</button>
    <span id="capstatus"></span>
  </div>
  <div id="path"></div>
</header>
<main>
  <div class="grid" id="grid"></div>
  <div id="inputbar">
    <button id="inbtn" onclick="toggleInput()">입력 모드 시작</button>
    <span id="instatus"></span>
    <input id="intext" type="text" placeholder="명령 입력 후 Enter" disabled
           onkeydown="if(event.key==='Enter') sendInput()">
    <button onclick="sendInput()" id="sendbtn" disabled>보내기</button>
  </div>
</main>
<script>
let duts=[], sel=null, lastMtime={}, gridDuts=[], connState={};
let ws=null;

// 서버가 내려주는 state(running/pausing/paused/resuming/starting/down)별 화면 규칙.
// act 가 null 이면 전환 중이라 버튼을 막는다.
const CONN_UI = {
  running:  {btn:'연결 해제',    act:'disconnect', dim:false, msg:null},
  pausing:  {btn:'해제 중...',   act:null,         dim:false, msg:null},
  paused:   {btn:'재연결',       act:'reconnect',  dim:true,
             msg:'연결 해제됨 - 제품 교체 등 다른 작업 중입니다.<br>끝나면 "재연결"을 눌러 포트를 다시 잡습니다.'},
  resuming: {btn:'재연결 중...', act:null,         dim:true,  msg:'포트를 다시 잡는 중입니다...'},
  starting: {btn:'시작 중...',   act:null,         dim:true,  msg:'로거 프로세스를 시작하는 중입니다 (최대 30초)...'},
  down:     {btn:'로거 시작',    act:'reconnect',  dim:true,
             msg:'로거 프로세스(continuous_log.py)가 꺼져 있습니다.<br>"로거 시작"을 누르면 다시 띄웁니다.'},
};

// 제품 교체 등으로 잠시 COM 포트를 놓아줄 때 쓴다. continuous_log.py 가
// pause_request 파일을 보고 포트를 반납한 뒤 대기하므로, 프로세스를
// 죽이지 않고도 안전하게 뺐다 다시 꽂을 수 있다. 로거가 죽어 있으면
// 재연결 요청이 서버에서 로거를 직접 다시 띄운다.
async function toggleConnection(name){
  const ui = CONN_UI[connState[name]];
  if(!ui || !ui.act) return;
  try{
    const r = await (await fetch('/api/connection/'+ui.act+'?dut='+encodeURIComponent(name), {method:'POST'})).json();
    if(!r.ok) alert(r.msg || '요청 실패');
  }catch(e){ alert('서버 요청 실패: '+e); }
}

function setInputUI(connected, msg){
  intext.disabled = !connected;
  sendbtn.disabled = !connected;
  inbtn.textContent = connected ? '입력 모드 종료' : '입력 모드 시작';
  inbtn.classList.toggle('danger', connected);
  instatus.textContent = msg || '';
}

function toggleInput(){
  if(ws){ ws.close(); return; }
  if(!sel){ return; }
  ws = new WebSocket('ws://'+location.host+'/ws/input?dut='+encodeURIComponent(sel));
  setInputUI(false, '접속 중...');
  ws.onmessage = (ev)=>{
    const d = JSON.parse(ev.data);
    if(d.type==='ok'){ setInputUI(true, sel+' 에 입력 중'); }
    else if(d.type==='busy'){ setInputUI(false, d.msg); ws=null; }
    else if(d.type==='error'){ setInputUI(false, d.msg); ws=null; }
  };
  ws.onclose = ()=>{ setInputUI(false, '입력 접속 종료됨'); ws=null; };
  ws.onerror = ()=>{ setInputUI(false, '접속 오류'); };
}

function sendInput(){
  if(!ws || ws.readyState!==1) return;
  const v = intext.value;
  if(!v) return;
  ws.send(v);
  intext.value='';
}
const esc=s=>String(s??'').replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));

// DUT 별로 독립적으로 저장한다 - 여러 대를 동시에 저장해도 서로 안 막는다.
// (입력은 장비마다 1접속 제한이 있지만, 저장은 그냥 파일을 잘라내는
// 읽기 동작이라 그런 제약이 필요 없다.)
let captureState = {};   // dut -> {startedAt, timerId}
let captureMsg = {};      // dut -> 마지막 결과 메시지(HTML)

function updateCaptureUI(){
  const st = captureState[sel];
  const active = !!st;
  capbtn.textContent = active ? '로그 저장 중지' : '로그 저장 시작';
  capbtn.classList.toggle('danger', active);
  if(active){
    capstatus.textContent = '저장 중... '+Math.floor((Date.now()-st.startedAt)/1000)+'초';
  } else {
    capstatus.innerHTML = captureMsg[sel] || '';
  }
}

async function toggleCapture(){
  if(!sel) return;
  const dut = sel;   // 클릭 시점 DUT 를 고정한다 - 나중에 탭을 바꿔도 안 헷갈리게
  if(!captureState[dut]){
    const r = await (await fetch('/api/capture/start?dut='+encodeURIComponent(dut), {method:'POST'})).json();
    if(!r.ok){ captureMsg[dut] = esc(r.msg); if(sel===dut) updateCaptureUI(); return; }
    const timerId = setInterval(()=>{ if(sel===dut) updateCaptureUI(); }, 1000);
    captureState[dut] = {startedAt: Date.now(), timerId};
    if(sel===dut) updateCaptureUI();
  } else {
    const st = captureState[dut];
    clearInterval(st.timerId);
    delete captureState[dut];
    const r = await (await fetch('/api/capture/stop?dut='+encodeURIComponent(dut), {method:'POST'})).json();
    if(!r.ok){ captureMsg[dut] = esc(r.msg); }
    else {
      captureMsg[dut] = (r.note? esc(r.note)+'<br>' : '')
        + r.lines+'줄, '+r.bytes+'바이트 저장됨 - '
        + '<a href="'+r.download+'" download>'+esc(r.file)+' 다운로드</a>';
    }
    if(sel===dut) updateCaptureUI();
  }
}

async function boot(){
  const d=await (await fetch('/api/duts')).json();
  duts=d.duts;
  if(!sel && duts.length){ sel=duts[0].name; updateCaptureUI(); }
  drawGrid();
  drawTabs();
}

// DUT 목록이 바뀌었을 때만 칸을 새로 그린다 - 매번 다시 그리면
// 각 칸의 스크롤 위치(자동 따라가기 여부)가 날아가 버린다.
function drawGrid(){
  const names = duts.map(d=>d.name).join(',');
  if(names === gridDuts.join(',')) return;
  gridDuts = duts.map(d=>d.name);
  grid.innerHTML = duts.map(d=>
    '<div class="pane" id="pane-'+d.name+'" onclick="pick(\''+d.name+'\')">'
    +'<div class="pane-head" id="head-'+d.name+'"><span class="dot"></span>'
    +'<span class="name">'+esc(d.name)+'</span>'
    +'<button class="disc-btn" onclick="event.stopPropagation();toggleConnection(\''+d.name+'\')">연결 해제</button>'
    +'</div>'
    +'<div class="pane-body" id="body-'+d.name+'"><div class="empty">로딩 중...</div></div>'
    +'</div>'
  ).join('');
}

function drawTabs(){
  tabs.innerHTML = duts.map(d=>{
    const live = (lastMtime[d.name] && (Date.now()/1000 - lastMtime[d.name]) < 5);
    return '<button class="tab '+(d.name===sel?'on ':'')+(live?'live':'')+'" '
      +'onclick="pick(\''+d.name+'\')"><span class="dot"></span>'
      +esc(d.name)+'</button>';
  }).join('');
  duts.forEach(d=>{
    const live = (lastMtime[d.name] && (Date.now()/1000 - lastMtime[d.name]) < 5);
    const paneEl = document.getElementById('pane-'+d.name);
    const headEl = document.getElementById('head-'+d.name);
    if(paneEl) paneEl.classList.toggle('sel', d.name===sel);
    if(headEl) headEl.classList.toggle('live', !!live);
  });
}

function pick(n){
  if(n===sel) return;
  if(ws){ ws.close(); }
  sel=n; drawTabs(); poll();
  updateCaptureUI();
}

// 4대를 동시에 병렬로 조회한다 - 선택된 1대만 보던 것을 칸마다 각자 갱신하도록 바꿨다.
async function poll(){
  if(!duts.length){ return; }
  await Promise.all(duts.map(async d=>{
    const name = d.name;
    const bodyEl = document.getElementById('body-'+name);
    if(!bodyEl) return;
    try{
      const r = await (await fetch('/api/log?dut='+encodeURIComponent(name)+'&n=300')).json();
      connState[name] = r.state;
      const ui = CONN_UI[r.state] || CONN_UI.down;
      const paneEl = document.getElementById('pane-'+name);
      const headEl = document.getElementById('head-'+name);
      const btn = headEl ? headEl.querySelector('.disc-btn') : null;
      if(paneEl) paneEl.classList.toggle('paused', ui.dim);
      if(btn){
        btn.textContent = ui.btn;
        btn.disabled = !ui.act;
        btn.classList.toggle('active', ui.dim);
      }
      if(ui.msg){
        bodyEl.innerHTML = '<div class="empty">'+ui.msg+'</div>';
        return;
      }
      if(r.mtime) lastMtime[name]=r.mtime;
      if(name===sel) path.textContent = r.path || '';
      if(!r.lines.length){
        bodyEl.innerHTML='<span class="l-krn">아직 로그가 없습니다 - '
          +'continuous_log.py 가 이 DUT 으로 돌고 있는지 확인하세요.</span>';
        return;
      }
      const stick = bodyEl.scrollTop+bodyEl.clientHeight >= bodyEl.scrollHeight-60;
      bodyEl.innerHTML = r.lines.map(l=>{
        let c='';
        if(/INPUT (START|END)/.test(l)) c='l-input';
        else if(/Kernel panic|Call trace|Err |FAIL|error/i.test(l)) c='l-err';
        else if(/LogWriter\)|U-Boot|Loader Start/.test(l)) c='l-hit';
        return '<div class="'+c+'">'+esc(l)+'</div>';
      }).join('');
      if(stick) bodyEl.scrollTop = bodyEl.scrollHeight;
    }catch(e){}
  }));
  drawTabs();
}

boot();
setInterval(poll, 400);
setInterval(boot, 5000);
</script></html>"""


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8778)
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()

    url = f"http://127.0.0.1:{a.port}/"
    print(f"로그 뷰어 실행 중 -> {url}   (Ctrl+C 로 종료)")
    if not a.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    uvicorn.run(app, host="127.0.0.1", port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
