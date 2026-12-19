"""Background readers: live telemetry capture and the HT1 settings exchange.

Telemetry parsing is not duplicated: the worker drives ``read_telemetry.read_lines``
and ``read_telemetry.parse_row``, so damaged rows are rejected exactly as in the
command-line reader.
"""

import csv
from datetime import datetime, timezone

from PyQt6.QtCore import QThread, pyqtSignal

try:
    from .. import controller_link as link
    from ..read_telemetry import parse_row, read_lines
    from .session import SampleEvent
except ImportError:  # Running as ``python -m gui`` from the scripts directory.
    import controller_link as link
    from read_telemetry import parse_row, read_lines
    from gui.session import SampleEvent


READ_TIMEOUT_S = 0.2


def describe_serial_error(error: BaseException, port: str | None) -> str:
    text = str(error)
    name = f" {port}" if port else ""
    if isinstance(error, PermissionError) or "denied" in text.lower():
        return (f"Нет доступа к порту{name}. Закрой монитор PlatformIO и другие программы, "
                "читающие этот порт, и проверь права на устройство.")
    if isinstance(error, ModuleNotFoundError) and "serial" in text:
        return ("Нужен pyserial: из каталога scripts выполни "
                ".venv/bin/python -m pip install -e \".[gui]\".")
    return f"Ошибка порта{name}: {text}"


class SerialWorker(QThread):
    """Reads accepted rows and emits them to the GUI thread."""

    sample = pyqtSignal(object)
    skipped = pyqtSignal(int)
    failed = pyqtSignal(str)

    def __init__(self, port: str, baud: int, parent=None):
        super().__init__(parent)
        self.port = port
        self.baud = baud
        self._stream = None
        self._stopping = False
        self._skipped = 0
        self._count = 0
        self._headers = 0

    @property
    def accepted(self) -> int:
        return self._count

    def request_stop(self) -> None:
        self._stopping = True
        stream = self._stream
        if stream is not None:
            try:
                stream.cancel_read()  # Breaks the blocking read without closing the port.
            except (AttributeError, OSError):
                pass

    def run(self) -> None:
        try:
            import serial
        except ImportError as error:
            self.failed.emit(describe_serial_error(error, self.port))
            return
        try:
            self._stream = serial.Serial(self.port, self.baud, timeout=READ_TIMEOUT_S,
                                         xonxoff=False, rtscts=False, dsrdtr=False)
        except (serial.SerialException, OSError) as error:
            self.failed.emit(describe_serial_error(error, self.port))
            return
        try:
            for raw in read_lines(self._stream, lambda: self._stopping):
                try:
                    values = parse_row(raw)
                except (ValueError, csv.Error):
                    self._skipped += 1
                    self.skipped.emit(self._skipped)
                    continue
                if values is None:
                    self._headers += 1
                    continue
                received_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
                self.sample.emit(SampleEvent(received_at, tuple(values)))
                self._count += 1
        except (serial.SerialException, OSError) as error:
            if not self._stopping:
                self.failed.emit(describe_serial_error(error, self.port))
        finally:
            stream, self._stream = self._stream, None
            if stream is not None:
                try:
                    stream.close()
                except (serial.SerialException, OSError):
                    pass


class ConfigWorker(QThread):
    """One GET or SET exchange; the settings protocol needs the port exclusively."""

    succeeded = pyqtSignal(str, object)
    failed = pyqtSignal(str)

    def __init__(self, port: str, baud: int, operation: str, profile: dict | None = None,
                 parent=None):
        super().__init__(parent)
        if operation not in ("get", "set"):
            raise ValueError("операция должна быть get или set")
        self.port = port
        self.baud = baud
        self.operation = operation
        self.profile = profile

    def run(self) -> None:
        try:
            import serial
        except ImportError as error:
            self.failed.emit(describe_serial_error(error, self.port))
            return
        try:
            with serial.Serial(self.port, self.baud, timeout=READ_TIMEOUT_S,
                               write_timeout=1, xonxoff=False, rtscts=False,
                               dsrdtr=False) as stream:
                if self.operation == "get":
                    channel = (self.profile or {}).get("thermal_model", {}).get("channel", 1)
                    result = link.read_profile(stream, channel, include_programs=True)
                else:
                    result = link.upload_profile(stream, self.profile)
            self.succeeded.emit(self.operation, result)
        except (serial.SerialException, OSError) as error:
            self.failed.emit(describe_serial_error(error, self.port))
        except (ValueError, RuntimeError, TypeError) as error:
            self.failed.emit(str(error))
