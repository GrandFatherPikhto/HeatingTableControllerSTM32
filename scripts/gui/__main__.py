"""Entry point: ``python -m gui`` from scripts/ or ``python -m scripts.gui`` from the root."""

import sys


MISSING = (
    "Для GUI нужны PyQt6 и pyqtgraph. Из каталога scripts выполни:\n"
    "  python3 -m venv .venv\n"
    "  .venv/bin/python -m pip install -e \".[gui]\""
)


def main() -> int:
    try:
        from .app import main as run
    except ImportError as error:
        print(MISSING, file=sys.stderr)
        print(f"Подробности: {error}", file=sys.stderr)
        return 1
    return run(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
