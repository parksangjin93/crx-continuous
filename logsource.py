"""
로그 소스.

UART 는 로그와 명령이 같은 선을 쓴다. 그래서 원칙이 두 가지다.

  1. Serial 객체는 하나만 만든다. 같은 COM 포트를 두 번 열면
     Windows 에서는 실패하고, 열리더라도 바이트가 랜덤하게 나뉜다.
  2. 리더 스레드도 하나만 둔다. 그 스레드가 모든 줄을 읽어
     판정 큐와 명령 응답 큐로 나눠 보낸다.

명령 실행 중 오가는 줄(에코 포함)은 판정 큐로 보내지 않는다.
안 그러면 내가 친 명령 문자열이 CHECK 에 매칭되는 오탐이 난다.
"""

from __future__ import annotations

import queue
import re
import threading
import time
from datetime import datetime
from abc import ABC, abstractmethod
from pathlib import Path

# 기존 캡처 툴 형식: [2026-09-01-13시17분49.871초]본문
TS_RE = re.compile(r"^\[(\d{4})-(\d{2})-(\d{2})-(\d{2})시(\d{2})분([\d.]+)초\]")

# 하네스가 쓰는 형식: 09:58:10.346 |    1.2 | dvr_app | 본문
HARNESS_RE = re.compile(
    r"^(\d{2}):(\d{2}):(\d{2})\.(\d{3})\s*\|\s*([\d.-]+)\s*\|\s*(\S+)\s*\|\s?(.*)$")

# 부팅 기준점. 이 문자열이 보이면 경과 시간을 0 으로 되돌린다.
BOOT_MARK_RE = re.compile(r"U-Boot 20|Loader Start")

# 본문 앞에 붙는 출처 태그: "dvr_app: ", "dvr: ", "dms4: "
# 소문자로 시작하는 것만 인정한다. 안 그러면 "Password: " 나
# "Stopping bluetoothd: " 같은 본문이 출처로 잘못 잡힌다.
SRC_RE = re.compile(r"^([a-z][a-z0-9_.-]{0,15}):\s")


def split_source(text: str) -> tuple[str, str]:
    """본문에서 출처 태그를 떼어낸다. 없으면 '---'."""
    m = SRC_RE.match(text)
    if m:
        return m.group(1), text[m.end():]
    return "---", text


def format_line(wall: float, since_boot: float, text: str) -> str:
    """
    시각 | 경과 | 출처 | 본문

    경과는 마지막 부팅 기준 초. (LogWriter) BOOT 가 45초에 떴는지
    60초에 떴는지 뺄셈 없이 바로 보인다.
    """
    src, body = split_source(text)
    hhmmss = datetime.fromtimestamp(wall).strftime("%H:%M:%S.") + \
        f"{int(wall * 1000) % 1000:03d}"
    return f"{hhmmss} | {since_boot:7.1f} | {src:<8.8s} | {body}"


# 줄바꿈 없이 이 시간 이상 멈춰 있으면 버퍼를 한 줄로 내보낸다.
# 115200 에서 한 줄이 이보다 오래 걸릴 일은 없다.
PARTIAL_FLUSH_S = 0.15

# 장비로 보내는 글자를 나눠 보내는 단위와 간격 (write() 설명 참고).
# 115200bps 에서 16바이트는 약 1.4ms. 장비 UART FIFO 를 넘지 않는 크기로 잡았다.
# 2026-12-14: 효과가 없고 오히려 나빠져서 끔 (0 = 한 번에 보냄).
TX_CHUNK = 0
TX_GAP_S = 0.01


class LogLine:
    __slots__ = ("t", "text", "raw", "partial")

    def __init__(self, t: float, text: str, raw: str):
        self.partial = False
        self.t = t          # 단조 시각(초). 판정의 유일한 기준
        self.text = text    # 타임스탬프 제거한 본문
        self.raw = raw

    def __repr__(self) -> str:
        return f"<{self.t:.3f} {self.text[:60]}>"


class LogSource(ABC):
    """실시간(UART)과 오프라인(파일)이 같은 인터페이스를 쓴다."""

    @abstractmethod
    def start(self) -> None: ...

    @abstractmethod
    def stop(self) -> None: ...

    @abstractmethod
    def next_line(self, timeout: float) -> LogLine | None: ...

    @abstractmethod
    def now(self) -> float: ...


# 2026-09-16 실측: 매 줄마다 flush() 하면, 부팅 직후 ADAS/BSD 모델 로딩처럼
# 같은 1ms 안에 수십 줄이 몰아치는 구간에서 리더 스레드가 디스크 flush 를
# 기다리느라 UART 를 못 읽어 OS 수신 버퍼가 넘친다. 그 결과 'reboot: Power
# down', 'update disk info SD:' 같은 줄이 그 부팅 사이클에서만 통째로
# 사라지는 걸 여러 DUT/여러 메시지에서 반복 확인했다. 매 줄 flush 대신
# 시간 간격으로만 flush 해 리더 스레드가 burst 구간에서 막히지 않게 한다.
FLUSH_INTERVAL_S = 0.1


class RotatingLog:
    """
    UART 로그 파일. 실행 시각으로 이름을 짓고, 커지면 순번을 올린다.

        2026-09-08-14시23분05초.log        실행 시작
        2026-09-08-14시23분05초.002.log    max_mb 를 넘어 넘어간 것

    크기로 통째로 잘라내지 않고 회전시키는 이유는, 결함이 난 순간의
    로그가 잘려나가면 안 되기 때문이다. 오래된 파일부터 지운다.
    """

    def __init__(self, log_dir: Path, max_mb: int = 200, keep: int = 20,
                 stem: str | None = None):
        self.dir = Path(log_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.max_bytes = max(1, max_mb) * 1024 * 1024
        self.keep = max(1, keep)
        # 실행 폴더 이름이 이미 시각이므로 파일명은 uart 로 고정한다.
        self.stem = stem or datetime.now().strftime("%Y-%m-%d-%H시%M분%S초")
        self.seq = 1
        self.written = 0
        self.path = self.dir / f"{self.stem}.log"
        self.fh = self.path.open("w", encoding="utf-8", errors="replace")
        self._last_flush = time.monotonic()
        # 입력 접속(3단계)이 mark() 로 다른 스레드에서 동시에 쓸 수 있어 보호한다.
        self._lock = threading.Lock()
        self._link_latest()
        self._prune()

    def _link_latest(self) -> None:
        """모니터와 scan 이 항상 같은 이름으로 최신 파일을 찾게 한다."""
        try:
            (self.dir / "latest.txt").write_text(self.path.name, encoding="utf-8")
        except OSError:
            pass

    def write(self, text: str) -> None:
        with self._lock:
            data = text + "\n"
            self.fh.write(data)
            now = time.monotonic()
            if now - self._last_flush >= FLUSH_INTERVAL_S:
                self.fh.flush()      # 크래시가 나도 로그가 남게 주기적으로만 flush
                self._last_flush = now
            self.written += len(data.encode("utf-8", errors="replace"))
            if self.written >= self.max_bytes:
                self._roll()

    def _roll(self) -> None:
        self.fh.close()
        self.seq += 1
        self.path = self.dir / f"{self.stem}.{self.seq:03d}.log"
        self.fh = self.path.open("w", encoding="utf-8", errors="replace")
        self._last_flush = time.monotonic()
        self.written = 0
        self._link_latest()
        self._prune()

    def _prune(self) -> None:
        files = sorted(self.dir.glob("*.log"), key=lambda p: p.stat().st_mtime)
        for old in files[:-self.keep]:
            try:
                old.unlink()
            except OSError:
                pass

    def close(self) -> None:
        try:
            self.fh.close()
        except OSError:
            pass


class SerialLogSource(LogSource):
    """실시간 UART. Serial 객체와 리더 스레드를 각각 하나만 소유한다."""

    def __init__(self, port: str, baudrate: int = 115200,
                 artifact: Path | None = None,
                 log_dir: Path | None = None,
                 max_mb: int = 200, keep: int = 20,
                 stem: str | None = None):
        self.port = port
        self.baudrate = baudrate
        self.artifact = artifact
        self.log_dir = log_dir
        self.max_mb = max_mb
        self.keep = keep
        self.stem = stem
        self.rot: RotatingLog | None = None
        self._boot_t: float = 0.0
        self._ser = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._verdict_q: queue.Queue[LogLine] = queue.Queue()
        self._cmd_q: queue.Queue[LogLine] = queue.Queue()
        self._divert = threading.Event()    # set 이면 명령 응답 큐로 보낸다
        self.divert_log: list = []          # divert 구간에 지나간 줄
        self._fh = None
        self._lock = threading.Lock()

    def start(self) -> None:
        import serial  # pyserial

        self._ser = serial.Serial(self.port, self.baudrate, timeout=0.2)
        # 2026-09-16: pyserial(Windows) 의 기본 수신 버퍼는 4096B 다.
        # DUT 4대를 프로세스로 동시에 돌리면 부팅 직후 몰아치는 로그
        # burst 구간에서 리더 스레드가 OS 스케줄링에 밀려 잠깐 못
        # 읽는 순간, 4096B 는 수십 줄만 돼도 넘친다. 그 결과가
        # 'reboot: Power down' / '(LogWriter) BOOT' 같은 줄이 특정
        # 부팅 사이클에서만 사라지는 현상으로 보인다. flush 주기를
        # 줄인 것만으론 부족했으니 OS 버퍼 자체를 넉넉히 키운다.
        try:
            self._ser.set_buffer_size(rx_size=131072, tx_size=4096)
        except AttributeError:
            pass    # Windows 전용 확장. 다른 OS 에서는 조용히 건너뛴다.
        if self.log_dir:
            self.rot = RotatingLog(self.log_dir, self.max_mb, self.keep, self.stem)
            self.artifact = self.rot.path
        elif self.artifact:
            self.artifact.parent.mkdir(parents=True, exist_ok=True)
            self._fh = self.artifact.open("w", encoding="utf-8", errors="replace")

        def run() -> None:
            buf = b""
            # "포트가 조용해졌는지"가 아니라 "이 미완성 버퍼 내용 자체가
            # 안 변하고 있는지"를 본다. 2026-10 daemon 모드 실측: dvr_app
            # 디버그 로그가 쉴 새 없이(1초 미만 간격) 찍히는 장비에서는
            # read() 가 거의 항상 뭔가를 반환해 "포트 조용함" 기준의 last
            # 가 계속 갱신되는 바람에, login:/# 같은 줄바꿈 없는 프롬프트가
            # 다른 완결된 줄과 안 섞였는데도 전혀 플러시되지 않는 경우가
            # 있었다(ensure_login() 이 daemon 경유일 때 간헐적으로 수십초
            # 넘게 프롬프트를 못 잡음). 버퍼 "내용"이 바뀌었는지로 보면
            # 다른 완결된 줄이 몰아쳐도 이 버퍼 자체는 그대로이므로 영향이
            # 없다.
            buf_mark = (b"", time.monotonic())
            while not self._stop.is_set():
                try:
                    # OS 버퍼(131072B)를 한 번에 최대한 비워 밀린 만큼
                    # 라운드트립을 줄인다. read() 는 그만큼 안 쌓여
                    # 있으면 있는 만큼만 반환하니 과도하게 기다리지 않는다.
                    chunk = self._ser.read(65536)
                except Exception as e:                       # noqa: BLE001
                    self._verdict_q.put(LogLine(time.monotonic(),
                                                f"!!! serial reader died: {e}", ""))
                    return
                if chunk:
                    buf += chunk
                    while b"\n" in buf:
                        raw, buf = buf.split(b"\n", 1)
                        self._emit(raw.decode("utf-8", errors="replace").rstrip("\r"))
                if buf:
                    if buf != buf_mark[0]:
                        buf_mark = (buf, time.monotonic())
                    elif time.monotonic() - buf_mark[1] > PARTIAL_FLUSH_S:
                        # 줄바꿈 없이 멈춘 버퍼를 내보낸다.
                        # 셸 프롬프트("# ")와 로그인 프롬프트("login: ")는
                        # 입력을 기다리는 상태라 \n 이 안 붙는다.
                        # 이게 없으면 프롬프트가 영영 안 보인다.
                        self._emit(buf.decode("utf-8", errors="replace").rstrip("\r"),
                                   partial=True)
                        buf = b""
                        buf_mark = (b"", time.monotonic())
                else:
                    buf_mark = (b"", time.monotonic())

        self._thread = threading.Thread(target=run, daemon=True, name="uart-reader")
        self._thread.start()

    def _emit(self, text: str, partial: bool = False) -> None:
        line = LogLine(time.monotonic(), text, text)
        line.partial = partial
        if BOOT_MARK_RE.search(text):
            self._boot_t = line.t          # 부팅 감지 -> 경과 시간 리셋
        rec = format_line(time.time(), line.t - self._boot_t, text)
        if self.rot:
            self.rot.write(rec)
            self.artifact = self.rot.path      # 회전하면 최신 경로로 갱신
        elif self._fh:
            self._fh.write(rec + "\n")
            self._fh.flush()    # 크래시가 나도 로그는 남아야 한다
        if self._divert.is_set():
            self._cmd_q.put(line)
            # divert 구간의 줄도 따로 남긴다. 명령 실행 중에 나온 장비 로그가
            # 판정에서 통째로 사라지면 안 된다 (BOOT 직후 FW_VERSION 등).
            self.divert_log.append(line)
        else:
            self._verdict_q.put(line)

    def write(self, data: str) -> None:
        # 2026-12-10: 한 줄을 통째로 밀어 넣으면 장비가 바쁠 때(부팅 직후 BSD/ADAS
        # 초기화 등) 장비 UART 수신 FIFO 가 넘쳐 글자가 빠진다 ("ttyS0: N input
        # overrun(s)"). 11/26~12/10 하네스 쓰기 명령 약 20건에서 경로 글자가
        # 빠져 엉뚱한 파일이 생기거나 설정 적용이 실패했다.
        # TX_CHUNK 바이트씩 끊고 사이에 TX_GAP_S 를 둬서 장비가 비울 틈을 준다.
        # 250자 명령 기준 약 0.2초 늘어난다.
        #
        # 2026-12-14 되돌림: 나눠 보내기(16B/10ms)를 12/10~12/14 실행에 써 보니
        # 글자 빠짐이 오히려 늘었다 (쓰기 명령 기준 약 0.05% -> 0.4%, 6건/1,510건).
        # 빠지는 자리도 줄의 78~79번째 바이트로 몰렸다. 보내는 시간이 0.02초에서
        # 0.3초로 길어져 장비가 수신을 못 받는 구간과 겹칠 확률이 커진 것으로
        # 보인다(원인 미확정). TX_CHUNK = 0 이면 예전처럼 한 번에 보낸다.
        raw = data.encode()
        with self._lock:
            if TX_CHUNK <= 0:
                self._ser.write(raw)
                self._ser.flush()
                return
            for i in range(0, len(raw), TX_CHUNK):
                if i:
                    time.sleep(TX_GAP_S)
                self._ser.write(raw[i:i + TX_CHUNK])
                self._ser.flush()

    def mark(self, text: str) -> None:
        """
        입력 접속 시작/종료 같은 표시 줄을 판정/명령 큐를 거치지 않고
        로그 파일에 바로 남긴다 (3단계, 입력 구간 표시용).
        """
        rec = format_line(time.time(), time.monotonic() - self._boot_t, text)
        if self.rot:
            self.rot.write(rec)
            self.artifact = self.rot.path
        elif self._fh:
            self._fh.write(rec + "\n")
            self._fh.flush()

    def divert(self, on: bool) -> None:
        """명령 실행 구간에만 켠다. 그 사이 줄은 판정에서 제외된다."""
        if on:
            while not self._cmd_q.empty():
                self._cmd_q.get_nowait()
            self.divert_log = []
            self._divert.set()
        else:
            self._divert.clear()

    def next_cmd_line(self, timeout: float) -> LogLine | None:
        try:
            return self._cmd_q.get(timeout=timeout)
        except queue.Empty:
            return None

    def next_line(self, timeout: float) -> LogLine | None:
        try:
            return self._verdict_q.get(timeout=timeout)
        except queue.Empty:
            return None

    def drain(self) -> int:
        """
        쌓여 있던 로그를 버린다. 자극을 주기 직전에 호출한다.
        안 비우면 이전 TC 가 남긴 줄을 이번 자극의 결과로 오판한다.
        """
        n = 0
        while not self._verdict_q.empty():
            self._verdict_q.get_nowait()
            n += 1
        return n

    def now(self) -> float:
        return time.monotonic()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)
        if self._ser:
            self._ser.close()
        if self.rot:
            self.rot.close()
        if self._fh:
            self._fh.close()


class FileLogSource(LogSource):
    """
    오프라인 재생. 캡처된 로그로 판정식을 먼저 검증할 때 쓴다.

    타임스탬프를 파싱해 상대 시각으로 바꾸므로 TIMEOUT 판정이
    실시간과 동일하게 동작한다. 실제로 기다리지는 않는다.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lines: list[LogLine] = []
        self._i = 0
        self._day = 0

    def start(self) -> None:
        t0 = None
        prev = None
        self._day = 0
        out: list[LogLine] = []
        with self.path.open(encoding="utf-8", errors="replace") as f:
            for raw in f:
                raw = raw.rstrip("\r\n").lstrip("﻿")
                m = TS_RE.match(raw)
                if m:
                    y, mo, d, hh, mm, ss = m.groups()
                    # 날짜가 바뀌어도 단조 증가하도록 epoch 로 환산
                    import datetime as dt
                    base = dt.datetime(int(y), int(mo), int(d), int(hh), int(mm))
                    t = base.timestamp() + float(ss)
                    text = raw[m.end():]
                else:
                    h2 = HARNESS_RE.match(raw)
                    if h2:
                        # 하네스가 쓴 로그. 자정을 넘기면 시:분:초가 되돌아가므로
                        # 되돌아간 순간 하루를 더해 단조 증가를 유지한다.
                        hh, mm, ss, ms, _elapsed, src, body = h2.groups()
                        t = (int(hh) * 3600 + int(mm) * 60 + int(ss)
                             + int(ms) / 1000.0) + self._day * 86400
                        if prev is not None and t < prev - 3600:
                            self._day += 1
                            t += 86400
                        prev = t
                        text = body if src == "---" else f"{src}: {body}"
                    else:
                        t = t0 if t0 is not None else 0.0
                        text = raw
                if t0 is None:
                    t0 = t
                out.append(LogLine(t - t0, text, raw))
        self._lines = out
        self._i = 0

    def next_line(self, timeout: float) -> LogLine | None:
        # timeout 은 무시한다. 시간 판정은 LogLine.t 로 한다.
        if self._i >= len(self._lines):
            return None
        line = self._lines[self._i]
        self._i += 1
        return line

    def now(self) -> float:
        if not self._lines:
            return 0.0
        i = min(self._i, len(self._lines) - 1)
        return self._lines[i].t

    def seek_start(self) -> None:
        self._i = 0

    def stop(self) -> None:
        pass
