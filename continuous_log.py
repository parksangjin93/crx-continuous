"""
상시 포트 프로그램 - 1단계: 기록만 한다.

DUT 하나를 맡아 포트를 찾고 계속 읽어 연속 로그를 남긴다.
연결이 끊기면(USB 뽑힘, 기기 재부팅 등) 스스로 재연결한다.

    python continuous_log.py --dut xvm508

crx-harness 는 건드리지 않는다. config/duts.yaml 경로만 참조해서 읽는다.
ports.py / logsource.py 는 crx-harness/harness 의 복사본이고, 이 폴더
안에서 독립적으로 관리한다(원본과 동기화하지 않는다).

로그 폴더: <duts.yaml 의 log_dir>/continuous/<오늘 날짜>/uart.log
날짜가 바뀌어도 파일은 자동으로 안 옮겨간다. 다음 날 새 폴더로 넘어가려면
이 프로그램을 재시작하면 된다 (재시작 시점 날짜로 새로 만들어짐).
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import socket
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import yaml

from logsource import SerialLogSource
from ports import PortNotFound, resolve

ROOT = Path(__file__).resolve().parent
DEFAULT_DUT_CONFIG = ROOT.parent / "crx-harness" / "config" / "duts.yaml"
RECONNECT_WAIT_S = 5.0

# ---------------------------------------------------------------------------
# FOTA 자동 캡처. fota-portal 스킬(SKILL.md)의 "FOTA 검증" 캡처 규칙을
# 그대로 따른다 - 자체 추측 금지, 과거에 이걸 어겨서 형식이 다 틀렸던 적
# 있음(메모리 feedback-fota-debug-message-format 참고).
#
# 여기 4대(XVM508/VMC8PRO/CRX3212/TRX3208)는 전부 "A그룹" - 트리거/완료
# 패턴이 가장 단순하다. 다른 그룹(B~F)은 패턴이 달라서 이 코드로 안 맞는다.
#   시작: ServerCmdQueue::new cmd(DOWNLOAD FW)   (마지막 걸로 - 재시도 대비)
#   버전: @@@ New FW Name is <NEW-bname> (old:<OLD-bname>)
#   종료: RecorderFWVersion : <bname>(...)
# ---------------------------------------------------------------------------

# fw-test-prep/products.json 의 fwPortalAbbrev 그대로 - bname 에서 뗄 내부
# 코드 접두사. 여기 없는 제품은 추측하지 않고 원본 bname 을 그대로 쓴다.
FOTA_ABBREV = {
    "XVM508": "VG3",
    "TRX3208": "TR3",
    "VMC8PRO": "VMC3",
    "CRX3212": "CG3",
}

FOTA_TRIGGER_RE = re.compile(r"ServerCmdQueue::new cmd\(DOWNLOAD FW\)")
FOTA_NEWNAME_RE = re.compile(r"@@@ New FW Name is (\S+) \(old:(\S+)\)")
FOTA_DONE_RE = re.compile(r"RecorderFWVersion\s*:\s*([^\s(]+)")

# 저장 위치(고정, SKILL.md 2026-09-29 기준) - 네트워크 경로 안 되면 대체 경로.
FOTA_SAVE_DIR_NET = Path(r"\\fs2\TEAM_ds1\FW팀\박상진\FOTA")
FOTA_SAVE_DIR_FALLBACK = Path(r"C:\Users\HW-RACK\Desktop\log")

# 트리거 줄이 확실히 포함되도록 감지 시점에서 이만큼 앞에서부터 잘라낸다.
# 바이트 단위 정확한 경계를 안 잡고 넉넉히 잡는 쪽을 택했다 - 몇 줄 더
# 들어가는 건 무해하지만, 트리거 줄이 잘려나가면 안 된다.
FOTA_TRIGGER_BACKOFF = 400

# 보관 기간. continuous/ 밑 날짜 폴더 중 이보다 오래된 것은 지운다.
# captures/ (사람이 따로 뽑아둔 것)는 손대지 않는다.
RETENTION_DAYS = 14
PRUNE_INTERVAL_S = 3600.0

# 입력 접속(3단계) 로컬 소켓 포트. pdu_channel 기반으로 정한다 - COM 번호는
# USB 재연결마다 바뀔 수 있지만 pdu_channel 은 duts.yaml 에 고정돼 있어
# continuous_log.py 와 input_console.py 가 서로 다른 값을 계산할 일이 없다.
CONTROL_PORT_BASE = 17000
INPUT_BUSY_MSG = "BUSY: 이미 다른 입력 접속이 있습니다\n"


def load_dut(path: Path, name: str) -> dict:
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    defaults = raw.get("defaults") or {}
    for d in raw.get("duts", []):
        if d.get("name") == name:
            return {**defaults, **d}
    raise SystemExit(f"'{name}' 을(를) {path} 에서 찾을 수 없습니다.")


def today_dir(base: Path) -> Path:
    return base / "continuous" / datetime.now().strftime("%Y-%m-%d")


def _last_write(d: Path) -> datetime | None:
    """폴더 안 파일 중 가장 최근 수정 시각. 파일이 없으면 None."""
    newest = None
    try:
        for f in d.iterdir():
            try:
                m = f.stat().st_mtime
            except OSError:
                continue
            if newest is None or m > newest:
                newest = m
    except OSError:
        return None
    return datetime.fromtimestamp(newest) if newest is not None else None


def prune_old_logs(base_log_dir: Path, name: str,
                   keep_days: int = RETENTION_DAYS,
                   active_dir: Path | None = None) -> None:
    """continuous/ 밑 날짜 폴더 중 keep_days 보다 오래된 것을 지운다.
    captures/ 는 사람이 따로 뽑아둔 것이라 건드리지 않는다.

    2026-12-09 수정: 예전에는 폴더 이름(= 이 프로그램을 띄운 날)만 보고
    지웠다. 이 프로그램은 재시작 전까지 같은 폴더에 계속 쓰므로, 띄운 지
    14일이 되자 쓰고 있는 폴더를 지우려 했다. 열린 로그 파일만 남고
    latest.txt 와 지난 로그가 지워져 하네스·뷰어가 로그를 못 찾았다
    (12/9 00:27, vmc8pro/trx3208/xvm508). 이제
      - 지금 쓰고 있는 폴더(active_dir)는 절대 안 지우고,
      - 나이는 폴더 안 마지막 쓰기 시각으로 판단한다(이름은 참고만).
    """
    cont = base_log_dir / "continuous"
    if not cont.is_dir():
        return
    cutoff = datetime.now() - timedelta(days=keep_days)
    active = None
    if active_dir is not None:
        try:
            active = Path(active_dir).resolve()
        except OSError:
            active = Path(active_dir)
    for d in cont.iterdir():
        if not d.is_dir():
            continue
        try:
            datetime.strptime(d.name, "%Y-%m-%d")
        except ValueError:
            continue       # 날짜 형식이 아닌 폴더는 건드리지 않는다
        try:
            if active is not None and d.resolve() == active:
                continue   # 지금 쓰고 있는 폴더
        except OSError:
            continue
        last = _last_write(d)
        if last is None:
            try:
                last = datetime.fromtimestamp(d.stat().st_mtime)
            except OSError:
                continue
        if last < cutoff:
            shutil.rmtree(d, ignore_errors=True)
            print(f"[{name}] 보관기간({keep_days}일) 지남 - 삭제: {d} "
                  f"(마지막 쓰기 {last:%Y-%m-%d %H:%M})")


def _fota_save_dir() -> Path:
    try:
        if FOTA_SAVE_DIR_NET.exists():
            return FOTA_SAVE_DIR_NET
    except OSError:
        pass
    return FOTA_SAVE_DIR_FALLBACK


def _fota_version_name(bname: str, product_full: str) -> str:
    """bname(장비가 찍는 내부 식별자)에서 내부 코드 접두사를 떼고
    '<제품명>_<버전>' 으로 바꾼다. 모르는 접두사면 원본 bname 을 그대로
    붙인다 - 틀리게 추측해서 잘라내지 않는다."""
    abbrev = FOTA_ABBREV.get(product_full)
    if abbrev and bname.startswith(abbrev):
        rest = bname[len(abbrev):].lstrip("-_")
        return f"{product_full}_{rest}"
    return f"{product_full}_{bname}"


class FotaWatcher:
    """
    FOTA 트리거 ~ RecorderFWVersion 구간을 자동으로 잘라
    '<제품>_<구버전> TO <제품>_<신버전>.txt' 로 저장한다.
    A그룹(XVM508/VMC8PRO/CRX3212/TRX3208) 전용.
    """

    def __init__(self, name: str, product_full: str):
        self.name = name
        self.product_full = product_full
        self._trigger_pos: int | None = None
        self._old_bname: str | None = None

    def feed(self, text: str, artifact: Path | None) -> None:
        if artifact is None:
            return
        if FOTA_TRIGGER_RE.search(text):
            # 마지막 트리거 기준으로 다시 잡는다 - 재시도로 여러 번 찍힐 수 있다.
            try:
                size = artifact.stat().st_size
            except OSError:
                return
            self._trigger_pos = max(0, size - FOTA_TRIGGER_BACKOFF)
            self._old_bname = None
            print(f"[{self.name}] FOTA 트리거 감지 - 캡처 시작")
            return
        if self._trigger_pos is None:
            return
        m = FOTA_NEWNAME_RE.search(text)
        if m:
            self._old_bname = m.group(2)
            return
        m2 = FOTA_DONE_RE.search(text)
        if m2:
            self._finish(artifact, m2.group(1))

    def _finish(self, artifact: Path, final_bname: str) -> None:
        start = self._trigger_pos
        self._trigger_pos = None
        if start is None:
            return
        try:
            end = artifact.stat().st_size
            with artifact.open("rb") as f:
                f.seek(start)
                data = f.read(max(0, end - start))
        except OSError as e:
            print(f"[{self.name}] FOTA 캡처 읽기 실패: {e}")
            return

        old_name = (_fota_version_name(self._old_bname, self.product_full)
                    if self._old_bname else f"{self.product_full}_UNKNOWN")
        new_name = _fota_version_name(final_bname, self.product_full)
        out_dir = _fota_save_dir()
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            print(f"[{self.name}] FOTA 저장 폴더 접근 실패: {e}")
            return

        base = f"{old_name} TO {new_name}"
        out_path = out_dir / f"{base}.txt"
        if out_path.exists():
            # 같은 버전 쌍이 하루에 여러 번이면 트리거 시각을 붙여 구분한다.
            out_path = out_dir / f"{base} ({datetime.now().strftime('%H-%M')}).txt"
        try:
            out_path.write_bytes(data)
            print(f"[{self.name}] FOTA 캡처 저장: {out_path}")
        except OSError as e:
            print(f"[{self.name}] FOTA 캡처 저장 실패: {e}")


def control_port(dut: dict) -> int:
    ch = dut.get("pdu_channel")
    if ch is None:
        raise SystemExit(
            f"'{dut.get('name')}' 은 pdu_channel 이 없어 입력 접속 포트를 정할 수 없습니다.")
    return CONTROL_PORT_BASE + int(ch)


class InputGate:
    """입력 접속을 한 번에 하나만 허용하고, dut_<product>.lock 을 관리한다."""

    def __init__(self, product: str, base_log_dir: Path):
        self.lock_path = Path(base_log_dir) / f"dut_{product}.lock"
        self._busy = threading.Lock()
        # 로거가 입력 접속 도중에 죽으면(PC 재시작 등) lock 파일이 남는다.
        # 방금 시작한 로거에는 입력 접속이 있을 수 없으므로 남은 것은 지운다.
        try:
            self.lock_path.unlink()
            print(f"[{product}] 남아 있던 {self.lock_path.name} 삭제")
        except OSError:
            pass

    def try_acquire(self) -> bool:
        acquired = self._busy.acquire(blocking=False)
        if acquired:
            try:
                self.lock_path.write_text(
                    f"input session pid={os.getpid()} at={datetime.now().isoformat()}\n",
                    encoding="utf-8")
            except OSError:
                pass
        return acquired

    def release(self) -> None:
        try:
            self.lock_path.unlink()
        except OSError:
            pass
        self._busy.release()


def _handle_input_client(conn: socket.socket, src_holder: dict, gate: InputGate,
                          name: str) -> None:
    if not gate.try_acquire():
        try:
            conn.sendall(INPUT_BUSY_MSG.encode("utf-8"))
        finally:
            conn.close()
        return

    src = src_holder.get("src")
    if src is not None:
        src.mark(">>> INPUT START <<<")
    print(f"[{name}] 입력 접속 시작")
    try:
        conn.sendall(b"OK\n")
        conn.settimeout(1.0)
        buf = b""
        while True:
            try:
                chunk = conn.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                text = line.decode("utf-8", errors="replace").rstrip("\r")
                cur = src_holder.get("src")
                if cur is not None:
                    cur.write(text + "\r\n")
    finally:
        cur = src_holder.get("src")
        if cur is not None:
            cur.mark(">>> INPUT END <<<")
        gate.release()
        conn.close()
        print(f"[{name}] 입력 접속 종료")


def _run_control_server(port: int, src_holder: dict, gate: InputGate,
                         stop_event: threading.Event, name: str) -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port))
    srv.listen(1)
    srv.settimeout(1.0)
    try:
        while not stop_event.is_set():
            try:
                conn, _addr = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=_handle_input_client,
                              args=(conn, src_holder, gate, name),
                              daemon=True).start()
    finally:
        srv.close()


def _wait_while_paused(pause_marker: Path, paused_status: Path, name: str) -> None:
    """
    pause_marker 파일이 있는 동안 포트를 열지 않고 대기한다. 웹뷰의
    "연결 해제" 버튼이 이 파일을 만들고, "재연결" 버튼이 지운다 - 프로세스를
    죽이지 않고 포트만 반납해서, 제품을 교체해 다른 테스트를 할 수 있게 한다.
    """
    if not pause_marker.exists():
        return
    try:
        paused_status.write_text(datetime.now().isoformat(), encoding="utf-8")
    except OSError:
        pass
    print(f"[{name}] 연결 해제 요청 감지 - 포트 반납하고 대기")
    while pause_marker.exists():
        time.sleep(1.0)
    try:
        paused_status.unlink()
    except OSError:
        pass
    print(f"[{name}] 재연결 요청 감지 - 포트 다시 찾는 중")


def _heartbeat(alive_path: Path, stop_event: threading.Event) -> None:
    """뷰어가 이 프로세스가 살아있는지 알 수 있도록 주기적으로 파일을 갱신한다."""
    while not stop_event.is_set():
        try:
            alive_path.write_text(str(time.time()), encoding="utf-8")
        except OSError:
            pass
        stop_event.wait(2.0)


def run(dut: dict) -> None:
    name = dut["name"]
    base_log_dir = Path(dut["log_dir"])
    product = dut.get("product") or name.upper()
    pause_marker = base_log_dir / f"dut_{product}.pause_request"
    paused_status = base_log_dir / f"dut_{product}.paused"
    alive_path = base_log_dir / f"dut_{product}.alive"
    src: SerialLogSource | None = None

    # 이전 프로세스가 해제 상태로 죽으면 .paused 가 남는다. 해제 요청이 아직
    # 살아있으면 아래 _wait_while_paused 가 다시 쓰고, 없으면 이게 잔여물이다.
    base_log_dir.mkdir(parents=True, exist_ok=True)
    if not pause_marker.exists():
        try:
            paused_status.unlink()
        except OSError:
            pass

    # 입력 접속(3단계) 서버는 재연결과 무관하게 프로세스 수명 내내 하나만 띄운다.
    # src_holder 를 통해 "지금 살아있는 SerialLogSource"를 간접 참조한다 -
    # 재연결로 src 가 통째로 바뀌어도 입력 접속은 그대로 유지된다.
    src_holder: dict = {"src": None}
    gate = InputGate(product, base_log_dir)
    fota = FotaWatcher(name, name.upper())
    stop_event = threading.Event()
    threading.Thread(target=_heartbeat, args=(alive_path, stop_event),
                     daemon=True).start()
    ctrl_port = control_port(dut)
    threading.Thread(target=_run_control_server,
                      args=(ctrl_port, src_holder, gate, stop_event, name),
                      daemon=True).start()
    print(f"[{name}] 입력 접속 포트: 127.0.0.1:{ctrl_port}")

    # 포트가 오래(며칠) 막혀 있으면(예: CoTerm 이 쥐고 있음) 5초마다 실패
    # 메시지를 계속 찍다가 또 같은 출력 용량 한도에 걸려 죽는다(2026-10
    # 실측 - 줄마다 print() 제거만으로는 부족했음). 첫 실패는 바로 보여주고,
    # 그 뒤로는 10분에 한 번만 "아직도 안 됨"을 보여준다.
    retry_state = {"count": 0, "last_print": 0.0}

    def log_retry(msg: str) -> None:
        retry_state["count"] += 1
        now = time.monotonic()
        if retry_state["count"] == 1 or now - retry_state["last_print"] > 600:
            print(f"{msg} (누적 {retry_state['count']}회 실패, 계속 재시도 중)")
            retry_state["last_print"] = now

    try:
        while True:
            _wait_while_paused(pause_marker, paused_status, name)
            try:
                port = resolve(dut.get("port_match"), dut.get("serial_port"))
            except PortNotFound as e:
                log_retry(f"[{name}] {e}")
                time.sleep(RECONNECT_WAIT_S)
                continue

            log_dir = today_dir(base_log_dir)
            src = SerialLogSource(
                port,
                baudrate=dut.get("baudrate", 115200),
                log_dir=log_dir,
                max_mb=dut.get("log_max_mb", 200),
                keep=dut.get("log_keep", 20),
                stem="uart",
            )
            try:
                src.start()
            except Exception as e:                              # noqa: BLE001
                log_retry(f"[{name}] 포트 열기 실패 ({port}): {e}")
                time.sleep(RECONNECT_WAIT_S)
                continue

            retry_state["count"] = 0
            src_holder["src"] = src
            print(f"[{name}] 연결됨 -> {port}")
            print(f"  기록 위치: {src.artifact}")

            prune_old_logs(base_log_dir, name, active_dir=log_dir)
            last_prune = time.monotonic()
            while src._thread.is_alive():
                if pause_marker.exists():
                    break   # 연결 해제 요청 - 아래에서 포트를 반납한다
                # 줄마다 print() 하지 않는다 - 24시간 넘게 돌면 콘솔 출력이
                # 무한정 쌓여서(실측 31.8MB) 이 환경의 백그라운드 작업
                # 출력 용량 제한에 걸려 트레이스백도 없이 강제 종료당했다
                # (2026-10-06 실측, crx3212/trx3208 동시 다운). 실제 기록은
                # 어차피 SerialLogSource 가 파일에 이미 하고 있어서 이
                # print() 는 콘솔 확인용일 뿐이었다 - 없어도 손실 없다.
                line = src.next_line(1.0)
                if line is not None:
                    fota.feed(line.text, src.artifact)
                if time.monotonic() - last_prune > PRUNE_INTERVAL_S:
                    prune_old_logs(base_log_dir, name, active_dir=log_dir)
                    last_prune = time.monotonic()

            src_holder["src"] = None
            src.stop()
            if pause_marker.exists():
                print(f"[{name}] 연결 해제 요청으로 포트 반납")
                continue   # 루프 맨 위에서 _wait_while_paused 가 대기를 이어받는다
            print(f"[{name}] 연결 끊김 - 재연결 시도")
            time.sleep(RECONNECT_WAIT_S)
    except KeyboardInterrupt:
        stop_event.set()
        if src is not None:
            src.stop()
        try:
            alive_path.unlink()
        except OSError:
            pass
        print(f"\n[{name}] 종료")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dut", required=True, help="duts.yaml 의 DUT 이름 (예: xvm508)")
    ap.add_argument("--dut-config", default=str(DEFAULT_DUT_CONFIG))
    args = ap.parse_args()

    dut_cfg_path = Path(args.dut_config)
    if not dut_cfg_path.exists():
        raise SystemExit(f"DUT 설정이 없습니다: {dut_cfg_path}")

    run(load_dut(dut_cfg_path, args.dut))


if __name__ == "__main__":
    main()
