"""Sandbox entrypoint: hand the bind receipt to the grader, nothing more.

The live strategy lives in python/main.py and runs on the entrant's machine;
this offline program only copies PREDICTED.json into the output folder.
"""

import os
import shutil
import stat
import sys
from pathlib import Path


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    source = bot_dir / "PREDICTED.json"
    if not source.is_file():  # local runs: receipt sits beside this file
        source = Path(__file__).resolve().parent / "PREDICTED.json"
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / "PREDICTED.json"
    try:
        target.write_bytes(source.read_bytes())
        target.chmod(target.stat().st_mode | stat.S_IWUSR)
    except OSError as exc:
        print(f"could not copy PREDICTED.json: {exc}", file=sys.stderr)
        return 1
    print(f"copied {source} -> {target} ({target.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
