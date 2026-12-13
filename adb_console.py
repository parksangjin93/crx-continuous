r"""
adb 연결 기기(XVD302 등 UART 콘솔이 없는 리눅스 기기)용 로그 기록 + 명령 입력.

기기의 syslogd 가 /mnt/user0/syslog_<부팅시각> 파일에 UART 콘솔과 같은 디버그
메시지(dr: (dms4:...) ...)를 남긴다. 이 파일을 adb 로 tail -F 해서 PC 에 저장한다.
기기가 재부팅/USB 재연결되면 스스로 다시 붙는다.

    python adb_console.py --list                  연결된 기기 목록
    python adb_console.py --all                   연결된 전 기기 기록만 (상시 로거)
    python adb_console.py --serial 0010506        한 대: 화면 출력 + 기록 + 명령 입력
    python adb_console.py --serial 0010506 --filter "FOTA|ServerCmdQueue|RecorderFWVersion"

콘솔 모드에서 한 줄 입력 = 기기에서 실행할 셸 명령(adb shell <입력>). 결과는 화면에
나오고 로그에도 남는다. '/quit' 로 종료. 화면 필터(--filter/--exclude)는 화면에만
적용되고 파일에는 전부 기록된다.

저장: <out>\<serial>\<YYYY-MM-DD>\syslog.log  (기본 out = C:\\Users\\HW-RACK\\Desktop\\log\\adb)
      줄 내용은 기기 syslog 원문 그대로라서 FOTA 구간 자르기 등 기존 규칙(트리거/
      RecorderFWVersion 마커)을 그대로 쓸 수 있다.
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

DEFAULT_OUT = Path(r"C:\Users\HW-RACK\Desktop\log\adb")
RECONNECT_WAIT_S = 3.0
RETENTION_DAYS = 14
PRUNE_INTERVAL_S = 3600.0
CMD_TIMEOUT_S = 30

# 기기 쪽에서 돌 스크립트(작은따옴표만 사용). 현재 부팅의 syslog 파일(로테이트 백업
# .N 제외)을 tail -F 하고, 재부팅 직후처럼 가장 최신 파일이 바뀌면 새 파일을 처음부터
# 다시 따라간다. 따라가기 시작할 때 '@@FILE <경로>' 줄을 한 번 찍어 PC 가 어느 파일을
# 보고 있는지 알 수 있게 한다(로그에는 기록하지 않음). {N} 은 첫 파일의 시작 위치
# (0 = 지금부터, +1 = 처음부터).
LATEST_CMD = "ls -t /mnt/user0/syslog_* 2>/dev/null | grep -v '[.][0-9]*$' | head -n 1"
REMOTE_TAIL = (
    "latest(){ " + LATEST_CMD + "; }; "
    "n={N}; "
    "while true; do "
    "f=$(latest); "
    "if [ -z \"$f\" ]; then sleep 2; continue; fi; "
    "echo \"@@FILE $f\"; "
    "tail -F -n $n $f & p=$!; "
    "while [ \"$(latest)\" = \"$f\" ]; do sleep 2; done; "
    "kill $p; n=+1; "
    "done"
)
FILE_MARK = "@@FILE "

# ---------------------------------------------------------------------------
# FOTA 자동 캡처 (XVD-302 / XVD-302X). fota-portal 스킬의 저장 컨벤션을 따른다:
#   파일명  <제품>_<구버전> TO <제품>_<신버전>.txt   (같은 쌍이 또 있으면 끝에 (HH-MM))
#   위치    \\fs2\TEAM_ds1\FW팀\박상진\FOTA\  (접근 안 되면 Desktop\log)
# 구간: 마지막 트리거 줄 ~ 새 버전의 RecorderFWVersion 줄.
#   시작  ServerCmdQueue::new cmd(DOWNLOAD FW)   (재시도로 또 찍히면 거기서 다시 시작)
#   버전  OLD:<구>, NEW:<신>
#   종료  RecorderFWVersion : XVD-302_<신> ...   (재부팅 2번 뒤, ~7분)
# 버전이 X 로 끝나면 XVD-302X, 아니면 XVD-302.
# UART 와 달리 syslog 에는 부트로더/MCU 업그레이드 로그가 없다 - 그 구간은 빠진다.
# ---------------------------------------------------------------------------
FOTA_SAVE_DIR_NET = Path(r"\\fs2\TEAM_ds1\FW팀\박상진\FOTA")
FOTA_SAVE_DIR_FALLBACK = Path(r"C:\Users\HW-RACK\Desktop\log")
FOTA_TRIGGER_RE = re.compile(r"ServerCmdQueue::new cmd\(DOWNLOAD FW\)")
# 버전 문자만 허용한다 - 바이너리 쓰레기 줄에 OLD:/NEW: 가 섞여 파일명이 깨진 적이 있다.
FOTA_OLDNEW_RE = re.compile(r"\bOLD:([0-9A-Za-z._-]+),\s*NEW:([0-9A-Za-z._-]+)")
FOTA_DONE_RE = re.compile(r"RecorderFWVersion\s*:\s*([^\s(]+)")
# 2.0.0.T5X 부터는 FW_VERSION/RecorderFWVersion 에 버전 숫자가 안 찍힌다("XVD-302_" 뿐).
# 대신 부팅 때 "(LogWriter) F/W UPGRADE(<구>-><신>,OK)" 가 찍힌다(구 버전이 빌 때도 있다).
FOTA_UPGRADE_RE = re.compile(r"F/W UPGRADE\(([0-9A-Za-z._-]*)->([0-9A-Za-z._-]+),\s*OK\)")
FOTA_TIMEOUT_S = 30 * 60      # 이 시간 안에 완료 줄이 안 나오면 미완료로 저장
# syslog: "Oct 16 05:45:26 qrbx210-rbx user.notice dr: 본문" -> "05:45:26 dr: 본문"
SYSLOG_RE = re.compile(r"^[A-Z][a-z]{2} +\d+ (\d\d:\d\d:\d\d) \S+ \S+\.\S+ (.*)$")


def _fota_product(version: str) -> str:
    return "XVD-302X" if version.endswith("X") else "XVD-302"


def _fota_save_dir() -> Path:
    try:
        if FOTA_SAVE_DIR_NET.exists():
            return FOTA_SAVE_DIR_NET
    except OSError:
        pass
    return FOTA_SAVE_DIR_FALLBACK


class FotaWatcher:
    def __init__(self, serial: str, say):
        self.serial = serial
        self.say = say                      # 마커 출력(self.mark)
        self.lines: list[str] | None = None  # None = 캡처 중 아님
        self.old = ""
        self.new = ""
        self.started = 0.0

    @staticmethod
    def _convert(text: str) -> str:
        now = datetime.now()
        pc = f"[{now:%m-%d %H:%M:%S}.{now.microsecond // 1000:03d}]"
        m = SYSLOG_RE.match(text)
        return f"{pc} {m.group(1)} {m.group(2)}" if m else f"{pc} {text}"

    def feed(self, text: str) -> None:
        if FOTA_TRIGGER_RE.search(text):
            # 마지막 트리거 기준으로 다시 잡는다 - 재시도로 여러 번 찍힐 수 있다.
            self.lines = []
            self.old = self.new = ""
            self.started = time.monotonic()
            self.say("FOTA 트리거 감지 - 캡처 시작")
        if self.lines is None:
            return
        self.lines.append(self._convert(text))
        m = FOTA_OLDNEW_RE.search(text)
        if m:
            self.old, self.new = m.group(1), m.group(2)
            return
        m = FOTA_UPGRADE_RE.search(text)
        if m and (not self.new or m.group(2) == self.new):
            self.new = m.group(2)
            self.old = self.old or m.group(1)
            self._save(done=True)
            return
        m = FOTA_DONE_RE.search(text)
        if m and self.new:
            token = m.group(1)
            ver = token.split("_", 1)[1] if token.startswith("XVD-302") and "_" in token else token
            if ver == self.new:
                self._save(done=True)
                return
        if time.monotonic() - self.started > FOTA_TIMEOUT_S:
            self._save(done=False)

    def _save(self, done: bool) -> None:
        lines, self.lines = self.lines or [], None
        new = self.new or "UNKNOWN"
        old = self.old or "UNKNOWN"
        prod = _fota_product(new)
        base = f"{prod}_{old} TO {prod}_{new}" + ("" if done else " (미완료)")
        out_dir = _fota_save_dir()
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            path = out_dir / f"{base}.txt"
            if path.exists():
                # xvd302-harness 의 감시기가 방금 같은 구간을 저장했으면 중복으로 또 안 만든다
                if time.time() - path.stat().st_mtime < 300:
                    self.say(f"FOTA 캡처는 이미 저장됨(다른 감시기): {path}")
                    return
                path = out_dir / f"{base} ({datetime.now():%H-%M}).txt"
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            self.say(f"FOTA 캡처 저장: {path}")
        except OSError as e:
            self.say(f"FOTA 캡처 저장 실패: {e}")


def adb_serials() -> list[str]:
    out = subprocess.run(["adb", "devices"], capture_output=True, text=True).stdout
    res = []
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            res.append(parts[0])
    return res


class DeviceLogger:
    def __init__(self, serial: str, out_dir: Path, screen: bool,
                 flt: re.Pattern | None, exc: re.Pattern | None):
        self.serial = serial
        self.base = out_dir / serial
        self.screen = screen
        self.flt = flt
        self.exc = exc
        self.stop_event = threading.Event()
        self._lock = threading.Lock()
        self._fh = None
        self._fh_day = ""
        self._proc: subprocess.Popen | None = None
        # 웹 뷰어 등이 줄을 받아가는 콜백. 파일 기록과 별개로 모든 줄(명령 결과,
        # 마커 포함)이 여기로도 전달된다.
        self.listeners: list = []
        self.connected = False
        self.fota = FotaWatcher(serial, self.mark)
        self.last_file = ""          # 마지막으로 따라간 기기 쪽 syslog 파일

    # ---- 파일 기록 -------------------------------------------------------
    def _file(self):
        day = datetime.now().strftime("%Y-%m-%d")
        if day != self._fh_day:
            if self._fh:
                self._fh.close()
            d = self.base / day
            d.mkdir(parents=True, exist_ok=True)
            self._fh = open(d / "syslog.log", "ab")
            self._fh_day = day
        return self._fh

    def write(self, text: str) -> None:
        with self._lock:
            fh = self._file()
            fh.write(text.encode("utf-8", errors="replace") + b"\n")
            fh.flush()
        for cb in self.listeners:
            cb(text)
        if self.screen and self._visible(text):
            print(f"[{self.serial}] {text}" if self.screen == "prefix" else text,
                  flush=True)

    def _visible(self, text: str) -> bool:
        if self.flt and not self.flt.search(text):
            return False
        if self.exc and self.exc.search(text):
            return False
        return True

    def mark(self, text: str) -> None:
        self.write(f"### {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {text}")

    # ---- 로그 스트림 -----------------------------------------------------
    def run(self) -> None:
        last_prune = 0.0
        was_connected = False
        while not self.stop_event.is_set():
            if time.monotonic() - last_prune > PRUNE_INTERVAL_S:
                self._prune()
                last_prune = time.monotonic()
            if self.serial not in adb_serials():
                if was_connected:
                    self.mark("adb 연결 끊김 - 재연결 대기")
                    was_connected = False
                self.connected = False
                time.sleep(RECONNECT_WAIT_S)
                continue
            self.mark("연결됨")
            was_connected = True
            self.connected = True
            # 재부팅 후 재연결이면 새 부팅 파일을 처음부터 읽는다(부팅 초반 로그 보존).
            # 같은 파일이면(USB 순간 끊김) 중복 기록을 피하려고 지금부터 읽는다.
            start = "0"
            if self.last_file:
                try:
                    cur = subprocess.run(
                        ["adb", "-s", self.serial, "exec-out", LATEST_CMD],
                        capture_output=True, timeout=15).stdout.decode().strip()
                except Exception:                                   # noqa: BLE001
                    cur = ""
                if cur and cur != self.last_file:
                    start = "+1"
            # exec-out: pty 를 안 거쳐서 \r\n 변환이 없다.
            self._proc = subprocess.Popen(
                ["adb", "-s", self.serial, "exec-out", REMOTE_TAIL.replace("{N}", start)],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            for raw in self._proc.stdout:
                text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if not text:
                    continue
                if text.startswith(FILE_MARK):
                    self.last_file = text[len(FILE_MARK):].strip()
                    continue
                self.write(text)
                self.fota.feed(text)
            self._proc.wait()
            if not self.stop_event.is_set():
                self.mark("스트림 종료(재부팅/USB 끊김 추정) - 재연결 시도")
                was_connected = False
                time.sleep(RECONNECT_WAIT_S)

    def stop(self) -> None:
        self.stop_event.set()
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()

    def _prune(self) -> None:
        if not self.base.is_dir():
            return
        cutoff = datetime.now() - timedelta(days=RETENTION_DAYS)
        for d in self.base.iterdir():
            try:
                if d.is_dir() and datetime.strptime(d.name, "%Y-%m-%d") < cutoff:
                    shutil.rmtree(d, ignore_errors=True)
            except ValueError:
                pass

    # ---- 명령 실행 -------------------------------------------------------
    def exec_cmd(self, cmd: str) -> list[str]:
        """기기에서 명령을 한 번 실행하고 결과 줄을 돌려준다(파일/리스너에도 기록)."""
        self.write(f"### $ {cmd}")
        try:
            r = subprocess.run(["adb", "-s", self.serial, "exec-out", cmd],
                               capture_output=True, timeout=CMD_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            msg = f"### (명령 {CMD_TIMEOUT_S}초 초과 - 중단)"
            self.write(msg)
            return [msg]
        lines = (r.stdout + r.stderr).decode("utf-8", errors="replace").splitlines()
        for line in lines:
            with self._lock:
                self._file().write(line.encode("utf-8", errors="replace") + b"\n")
                self._file().flush()
            for cb in self.listeners:
                cb(line)
            # 명령 결과는 화면 필터와 무관하게 항상 보인다.
            if self.screen:
                print(line, flush=True)
        return lines


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--serial", help="adb 시리얼 (adb devices 의 첫 열)")
    g.add_argument("--all", action="store_true", help="연결된 전 기기 기록만")
    g.add_argument("--list", action="store_true", help="연결된 기기 목록")
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--filter", help="화면에 보일 줄 정규식(파일엔 전부 기록)")
    ap.add_argument("--exclude", help="화면에서 뺄 줄 정규식(파일엔 전부 기록)")
    ap.add_argument("--quiet", action="store_true", help="콘솔 모드에서 화면 출력 끔")
    args = ap.parse_args()
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")

    if args.list:
        for s in adb_serials():
            print(s)
        return

    out = Path(args.out)
    flt = re.compile(args.filter) if args.filter else None
    exc = re.compile(args.exclude) if args.exclude else None

    if args.all:
        serials = adb_serials()
        if not serials:
            raise SystemExit("연결된 adb 기기가 없습니다.")
        loggers = [DeviceLogger(s, out, False, None, None) for s in serials]
        for lg in loggers:
            threading.Thread(target=lg.run, daemon=True).start()
        print(f"기록 중({len(loggers)}대): {', '.join(serials)}\n  -> {out}\n  Ctrl+C 로 종료")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            for lg in loggers:
                lg.stop()
        return

    lg = DeviceLogger(args.serial, out, False if args.quiet else True, flt, exc)
    threading.Thread(target=lg.run, daemon=True).start()
    print(f"[{args.serial}] 기록 -> {lg.base}\n"
          "  한 줄 입력 = 기기에서 실행할 셸 명령, '/quit' 종료")
    try:
        for line in sys.stdin:
            cmd = line.strip().lstrip("\ufeff")
            if cmd == "/quit":
                break
            if cmd:
                lg.exec_cmd(cmd)
    except KeyboardInterrupt:
        pass
    finally:
        lg.stop()


if __name__ == "__main__":
    main()
