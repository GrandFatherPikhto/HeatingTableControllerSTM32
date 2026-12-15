"""Single serial owner: CSV telemetry and HT1 jobs share one port.

The worker never lets the GUI block on a reply. Jobs are callables built from
``controller_link`` functions; they receive a pyserial-like stream that also
dispatches every telemetry line to the GUI while the job waits for its answer.
Incomplete input bytes belong to the connection, not to one job, so a CSV or
HT1 frame may be split across idle time and neighbouring jobs.
"""

import csv
from collections import deque
from datetime import datetime, timezone
import threading
import time

from PyQt6.QtCore import QThread, pyqtSignal

try:
    from .. import controller_link as link
    from ..read_telemetry import MAX_LINE, parse_row
    from .session import SampleEvent
except ImportError:  # Running as ``python -m gui`` from the scripts directory.
    import controller_link as link
    from read_telemetry import MAX_LINE, parse_row
    from gui.session import SampleEvent


READ_TIMEOUT_S = 0.2
RECONNECT_DELAY_S = 1.0
QUEUE_LIMIT = 64
HANDSHAKE_TIMEOUT_S = 2.0
FINISH_ON_CLOSE = frozenset({"save", "csave", "stop"})


class LinkInterrupted(RuntimeError):
    """The current request was interrupted by STOP or transport shutdown."""


class JobStream:
    """pyserial-like view for one job; telemetry is delivered as a side effect."""

    def __init__(self, worker):
        self.worker = worker
        self.pending = bytearray()

    @property
    def in_waiting(self) -> int:
        return len(self.pending) or 4096

    @property
    def interrupted(self) -> bool:
        return self.worker.interrupted or self.worker._stop.is_set()

    def write(self, data) -> int:
        if self.interrupted:
            raise LinkInterrupted("прервано командой STOP")
        count = self.worker.serial.write(data)
        if self.interrupted:
            raise LinkInterrupted("соединение закрывается")
        if count != len(data):
            raise OSError("неполная запись команды в USART")
        return count

    def flush(self) -> None:
        # pyserial.write already submits the whole frame with write_timeout.
        # tcdrain() in Serial.flush has no timeout/cancellation on POSIX and can
        # block forever on a broken USB device. The HT1 ACK proves delivery.
        if self.interrupted:
            raise LinkInterrupted("соединение закрывается")

    def read(self, size: int) -> bytes:
        deadline = time.monotonic() + READ_TIMEOUT_S
        while time.monotonic() < deadline:
            if self.interrupted:
                raise LinkInterrupted("прервано командой STOP")
            if self.pending:
                chunk = bytes(self.pending[:size])
                del self.pending[:size]
                return chunk
            data = self.worker.serial.read(4096)
            if data:
                self.worker.consume(data, self)
        return b""


class LinkWorker(QThread):
    sample = pyqtSignal(object)
    skipped = pyqtSignal(int)
    connected = pyqtSignal()
    disconnected = pyqtSignal(str)
    job_done = pyqtSignal(int, str, object)
    job_failed = pyqtSignal(int, str, str)
    job_unknown = pyqtSignal(int, str, str)
    job_cancelled = pyqtSignal(int, str, str)

    def __init__(self, port: str, baud: int, parent=None):
        super().__init__(parent)
        self.port = port
        self.baud = baud
        self.serial = None
        self.caps: dict = {}
        self.interrupted = False
        self._stop = threading.Event()
        self._drain = threading.Event()
        self._lock = threading.Lock()
        self._jobs: deque = deque()
        self._token = 0
        self._running_job: tuple | None = None
        self._rx = bytearray()
        self._generation = 0
        self._opened_before = False
        self._skipped = 0
        self._accepted = 0

    @property
    def accepted(self) -> int:
        return self._accepted

    @property
    def idle(self) -> bool:
        with self._lock:
            return not self._jobs and self._running_job is None

    def submit(self, name: str, function, *, priority: bool = False) -> int:
        """Queue one job; ``function(stream)`` runs in this thread."""
        cancelled = []
        with self._lock:
            if self._stop.is_set() or self._drain.is_set():
                raise RuntimeError("соединение закрывается")
            stopping = priority and name == "stop"
            if len(self._jobs) >= QUEUE_LIMIT and not stopping:
                raise RuntimeError("очередь команд переполнена")
            self._token += 1
            token = self._token
            job = (token, name, function, self._generation)
            if stopping:
                # STOP also cancels queued starts/edits: none may execute later
                # and turn the heater back on after a successful stop.
                cancelled = list(self._jobs)
                self._jobs.clear()
            if priority:
                self._jobs.appendleft(job)
                if self._running_job is not None and name == "stop":
                    self.interrupted = True
            else:
                self._jobs.append(job)
        for old_token, old_name, _function, _generation in cancelled:
            self.job_failed.emit(old_token, old_name, "отменено командой STOP")
        return token

    def request_stop(self, *, finish_saves: bool = False) -> None:
        """Close transport; application exit first finishes requested flash writes.

        No new work/reconnect is allowed. Pending START and background reads are
        cancelled; an explicitly requested STOP still runs before disconnect.
        """
        cancelled = []
        with self._lock:
            if finish_saves and not self._stop.is_set():
                self._drain.set()
                keep = deque()
                for job in self._jobs:
                    (keep if job[1] in FINISH_ON_CLOSE else cancelled).append(job)
                self._jobs = keep
                if self._running_job is not None:
                    if self._running_job[1] not in FINISH_ON_CLOSE:
                        self.interrupted = True
                elif not self._jobs:
                    self._stop.set()
                    self.interrupted = True
            else:
                self._stop.set()
                self.interrupted = True
        for token, name, _function, _generation in cancelled:
            self.job_cancelled.emit(token, name, "задание отменено при закрытии соединения")
        stream = self.serial
        if stream is not None and self.interrupted:
            for method in ("cancel_read", "cancel_write"):
                try:
                    getattr(stream, method)()
                except (AttributeError, OSError):
                    pass

    # ------------------------------------------------------------ internals

    def consume(self, data: bytes, sink: JobStream | None) -> None:
        """Assemble lines in one connection-wide buffer, then route whole frames."""
        self._rx.extend(data)
        while b"\n" in self._rx:
            raw, _, remainder = self._rx.partition(b"\n")
            self._rx[:] = remainder
            if len(raw) > MAX_LINE:
                continue
            raw = bytes(raw).rstrip(b"\r")
            if not raw:
                continue
            if raw.startswith(b"HT1 "):
                if sink is not None:
                    sink.pending.extend(raw + b"\r\n")
                continue
            try:
                values = parse_row(raw)
            except (ValueError, csv.Error):
                self._skipped += 1
                self.skipped.emit(self._skipped)
                continue
            if values is None:
                continue
            received_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            self.sample.emit(SampleEvent(received_at, tuple(values)))
            self._accepted += 1
        if len(self._rx) > MAX_LINE * 2:
            self._rx.clear()

    def _next_job(self):
        while True:
            with self._lock:
                if self._stop.is_set():
                    return None
                if not self._jobs:
                    self._running_job = None
                    if self._drain.is_set():
                        self._stop.set()
                    return None
                job = self._jobs.popleft()
                if job[3] == self._generation and self.serial is not None:
                    self._running_job = job
                    self.interrupted = False
                    return job
            self.job_failed.emit(job[0], job[1],
                                 "соединение изменилось; отложенное задание отменено")

    def _finish_job(self) -> None:
        with self._lock:
            self._running_job = None
            if self._drain.is_set() and not self._jobs:
                self._stop.set()
            self.interrupted = self._stop.is_set()

    def _invalidate_connection(self, reason: str) -> None:
        """No command from the old connection may run after reconnect."""
        with self._lock:
            self._generation += 1
            jobs = list(self._jobs)
            self._jobs.clear()
            self._running_job = None
            self._rx.clear()
            self.caps = {}
            if self._drain.is_set():
                self._stop.set()
        for token, name, _function, _generation in jobs:
            self.job_failed.emit(token, name, f"{reason}; отложенное задание отменено")

    def _run_job(self, job) -> None:
        token, name, function, _generation = job
        stream = JobStream(self)
        try:
            result = function(stream)
        except LinkInterrupted:
            if self._stop.is_set() or self._drain.is_set():
                self.job_cancelled.emit(token, name, "выполнение прервано; результат не подтверждён")
            else:
                self.job_failed.emit(token, name, "прервано командой STOP")
        except link.LinkResultUnknown as error:
            self.job_unknown.emit(token, name, str(error))
        except (RuntimeError, ValueError, TypeError, TimeoutError) as error:
            self.job_failed.emit(token, name, str(error))
        except OSError as error:
            if self._stop.is_set():
                self.job_cancelled.emit(token, name, "выполнение прервано; результат не подтверждён")
            else:
                self.job_failed.emit(token, name, str(error))
            raise
        else:
            self.job_done.emit(token, name, result)
        finally:
            self._finish_job()

    def _open_stream(self):
        import serial
        stream = serial.Serial(self.port, self.baud, timeout=READ_TIMEOUT_S,
                               write_timeout=1, xonxoff=False, rtscts=False,
                               dsrdtr=False)
        self.serial = stream
        with self._lock:
            if self._opened_before:
                self._generation += 1
            self._opened_before = True
            self._rx.clear()
            self.interrupted = False
        probe = JobStream(self)
        caps = link.info(probe, timeout=HANDSHAKE_TIMEOUT_S)
        self.caps = caps
        return stream

    def _close_stream(self) -> None:
        stream, self.serial = self.serial, None
        if stream is not None:
            try:
                stream.close()
            except Exception:  # pyserial normally raises SerialException.
                pass

    def run(self) -> None:
        import serial
        while not self._stop.is_set():
            try:
                self._open_stream()
            except (TimeoutError, RuntimeError, ValueError, OSError,
                    serial.SerialException) as error:
                self._close_stream()
                if self._stop.is_set():
                    break
                self._invalidate_connection(f"Нет соединения с {self.port}: {error}")
                if self._stop.wait(RECONNECT_DELAY_S):
                    break
                continue
            self.connected.emit()
            try:
                while not self._stop.is_set():
                    job = self._next_job()
                    if job is not None:
                        self._run_job(job)
                        continue
                    data = self.serial.read(4096)
                    if data:
                        self.consume(data, None)
            except (serial.SerialException, OSError) as error:
                self._invalidate_connection(f"Связь потеряна: {error}")
                self.disconnected.emit(f"Связь потеряна: {error}")
            finally:
                self._close_stream()
            if self._stop.wait(RECONNECT_DELAY_S):
                break
        with self._lock:
            jobs = list(self._jobs)
            self._jobs.clear()
            self._running_job = None
        for token, name, _function, _generation in jobs:
            self.job_cancelled.emit(token, name, "задание отменено при закрытии соединения")
