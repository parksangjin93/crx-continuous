"""
입력 접속 - 3단계.

상시 기록 프로그램(continuous_log.py)에 붙어서 명령을 보낸다.
포트는 continuous_log.py 가 독점하고 있으므로, 이 프로그램은 직접 포트를
열지 않고 로컬 소켓으로 "이거 써줘"라고 부탁한다.

한 번에 한 접속만 허용된다. 이미 다른 입력 접속이 있으면 거절된다.

    python input_console.py --dut xvm508

crx-harness 는 건드리지 않는다. config/duts.yaml 경로만 참조해서 읽는다.
"""

from __future__ import annotations

import argparse
import socket
import sys
import threading
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
DEFAULT_DUT_CONFIG = ROOT.parent / "crx-harness" / "config" / "duts.yaml"
CONTROL_PORT_BASE = 17000


def load_dut(path: Path, name: str) -> dict:
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    defaults = raw.get("defaults") or {}
    for d in raw.get("duts", []):
        if d.get("name") == name:
            return {**defaults, **d}
    raise SystemExit(f"'{name}' 을(를) {path} 에서 찾을 수 없습니다.")


def control_port(dut: dict) -> int:
    ch = dut.get("pdu_channel")
    if ch is None:
        raise SystemExit(
            f"'{dut.get('name')}' 은 pdu_channel 이 없어 입력 접속 포트를 정할 수 없습니다.")
    return CONTROL_PORT_BASE + int(ch)


def _reader(sock: socket.socket) -> None:
    try:
        while True:
            data = sock.recv(4096)
            if not data:
                break
            sys.stdout.write(data.decode("utf-8", errors="replace"))
            sys.stdout.flush()
    except OSError:
        pass


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dut", required=True, help="duts.yaml 의 DUT 이름 (예: xvm508)")
    ap.add_argument("--dut-config", default=str(DEFAULT_DUT_CONFIG))
    args = ap.parse_args()

    dut_cfg_path = Path(args.dut_config)
    if not dut_cfg_path.exists():
        raise SystemExit(f"DUT 설정이 없습니다: {dut_cfg_path}")
    dut = load_dut(dut_cfg_path, args.dut)
    port = control_port(dut)
    name = dut["name"]

    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    except OSError as e:
        raise SystemExit(
            f"[{name}] 입력 접속 실패 (127.0.0.1:{port}): {e}\n"
            "  continuous_log.py 가 이 DUT 으로 돌고 있는지 확인하세요.")

    greeting = sock.recv(4096).decode("utf-8", errors="replace")
    if greeting.startswith("BUSY"):
        print(f"[{name}] {greeting.strip()}")
        sock.close()
        return

    print(f"[{name}] 입력 접속됨. 한 줄씩 입력하세요. (Ctrl+C 로 종료)")
    threading.Thread(target=_reader, args=(sock,), daemon=True).start()

    try:
        for line in sys.stdin:
            sock.sendall(line.encode("utf-8"))
    except KeyboardInterrupt:
        pass
    finally:
        sock.close()
        print(f"\n[{name}] 입력 접속 종료")


if __name__ == "__main__":
    main()
