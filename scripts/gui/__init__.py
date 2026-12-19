"""Qt 6 GUI for live heating-table telemetry.

Run from the scripts directory:

    .venv/bin/python -m gui

The package reuses the command-line reader, the CRC-protected settings exchange
and the TOML profile writer, so a GUI session and a CLI session stay compatible.
"""

__all__ = ["config", "session", "serial_worker", "settings_dialog", "main_window"]
