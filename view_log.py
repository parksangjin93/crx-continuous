"""
로그 보기 전용 뷰어 - 2단계.

상시 기록 중인 uart.log 를 읽기 전용으로 tail 한다.
파일을 열어서 읽기만 하므로 continuous_log.py(쓰기 쪽)와 전혀 간섭하지 않고,
여러 명이 동시에 띄워도 서로 영향 없다.

    python view_log.py --dut xvm508
    python view_log.py --dut xvm508 -n 100

crx-harness 는 건드리지 않는다. config/duts.yaml 경로만 참조해서 읽는다.
"""

from __future__ import annotations

import argparse
import time
from datetime import datetime
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
DEFAULT_DUT_CONFIG = ROOT.parent / "crx-harness" / "config" / "duts.yaml"
POLL_INTERVAL_S = 0.3


def load_dut(path: Path, name: str) -> dict:
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    defaults = raw.get("defaults") or {}
    for d in raw.get("duts", []):
        if d.get("name") == name:
            return {**defaults, **d}
    raise SystemExit(f"'{name}' 을(를) {path} 에서 찾을 수 없습니다.")


def today_dir(base: Path) -> Path:
    return base / "continuous" / datetime.now().strftime("%Y-%m-%d")


def _resolve_latest(dir_: Path) -> Path | None:
    marker = dir_ / "latest.txt"
    if marker.exists():
        p = dir_ / marker.read_text(encoding="utf-8").strip()
        if p.exists():
            return p
    return None


def current_log_path(base_log_dir: Path) -> Path | None:
    """
    오늘 날짜 폴더의 latest.txt 가 가리키는 파일을 우선 찾는다.
    자정을 넘겨도 continuous_log.py 는 재시작 전까지 어제 폴더에 계속 쓰므로,
    오늘 폴더가 없으면 continuous/ 밑에서 가장 최근에 바뀐 폴더를 대신 찾는다.
    """
    p = _resolve_latest(today_dir(base_log_dir))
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


def tail_lines(path: Path, n: int) -> list[str]:
    # newline="\n" 로 고정한다. 기본(universal newlines) 모드는 장비가
    # 프롬프트를 다시 그리려고 보내는 \r 단독도 줄바꿈으로 쳐서, 그 \r 에서
    # 줄이 쪼개지며 뒷부분(프롬프트 본문)이 시각 접두사를 잃어버린다.
    with path.open(encoding="utf-8", errors="replace", newline="\n") as f:
        lines = f.readlines()
    return [l.rstrip("\n") for l in lines[-n:]]


def follow(dut: dict, n: int) -> None:
    name = dut["name"]
    base_log_dir = Path(dut["log_dir"])
    path: Path | None = None
    pos = 0

    while True:
        new_path = current_log_path(base_log_dir)

        if new_path is None:
            if path is None:
                print(f"[{name}] 아직 로그 파일이 없습니다. "
                      "상시 기록 프로그램(continuous_log.py)이 돌고 있는지 확인하세요.")
            time.sleep(POLL_INTERVAL_S)
            continue

        if new_path != path:
            # 처음 접속했거나, 회전/날짜전환으로 파일이 바뀜
            path = new_path
            lines = tail_lines(path, n)
            print(f"--- {path} (최근 {len(lines)}줄) ---")
            for l in lines:
                print(l)
            pos = path.stat().st_size
            time.sleep(POLL_INTERVAL_S)
            continue

        try:
            size = path.stat().st_size
        except OSError:
            time.sleep(POLL_INTERVAL_S)
            continue

        if size < pos:
            # 파일이 다시 열리며 작아짐 (재시작으로 초기화된 경우) - 처음부터
            pos = 0
        if size > pos:
            with path.open(encoding="utf-8", errors="replace", newline="\n") as f:
                f.seek(pos)
                for line in f:
                    print(line.rstrip("\n"))
                pos = f.tell()

        time.sleep(POLL_INTERVAL_S)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dut", required=True, help="duts.yaml 의 DUT 이름 (예: xvm508)")
    ap.add_argument("--dut-config", default=str(DEFAULT_DUT_CONFIG))
    ap.add_argument("-n", type=int, default=50, help="처음 보여줄 줄 수 (기본 50)")
    args = ap.parse_args()

    dut_cfg_path = Path(args.dut_config)
    if not dut_cfg_path.exists():
        raise SystemExit(f"DUT 설정이 없습니다: {dut_cfg_path}")

    dut = load_dut(dut_cfg_path, args.dut)
    try:
        follow(dut, args.n)
    except KeyboardInterrupt:
        print(f"\n[{dut['name']}] 종료")


if __name__ == "__main__":
    main()
