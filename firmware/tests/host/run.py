"""Run logic checks on Linux with a C compiler, without an attached controller."""
from pathlib import Path
import subprocess
import tempfile

here = Path(__file__).resolve().parent
with tempfile.TemporaryDirectory(prefix="heatingtable-tests-") as directory:
    binary = Path(directory) / "test_controller"
    subprocess.run([
        "cc", "-std=c11", "-Wall", "-Wextra", "-Werror",
        "-Wno-int-to-pointer-cast", "-Wno-array-parameter",
        "-I", str(here), str(here / "test_controller.c"), "-o", str(binary),
    ], check=True)
    subprocess.run([str(binary)], check=True)
