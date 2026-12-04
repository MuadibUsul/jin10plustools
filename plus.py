#!/usr/bin/env python3
"""仓库根目录统一工程入口：自动切换至 jin10-server/.venv 并转发至 app.cli。

示例：
    python plus.py doctor
    python plus.py init-env
    python plus.py bootstrap --sqlite --email admin@plus.local
    python plus.py up --sqlite --reload
    python plus.py check
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SERVER_DIR = ROOT / "jin10-server"


def _venv_python() -> Path | None:
    candidates = (
        [SERVER_DIR / ".venv" / "Scripts" / "python.exe"]
        if os.name == "nt"
        else [SERVER_DIR / ".venv" / "bin" / "python"]
    )
    for path in candidates:
        if path.is_file():
            return path
    return None


def main() -> None:
    venv_py = _venv_python()
    current = Path(sys.executable).resolve()
    if venv_py is not None and current != venv_py.resolve() and os.environ.get("_PLUS_REEXEC") != "1":
        env = {**os.environ, "_PLUS_REEXEC": "1"}
        if os.name == "nt":
            import subprocess

            raise SystemExit(subprocess.call([str(venv_py), str(Path(__file__).resolve()), *sys.argv[1:]], env=env))
        os.execve(str(venv_py), [str(venv_py), str(Path(__file__).resolve()), *sys.argv[1:]], env)

    if str(SERVER_DIR) not in sys.path:
        sys.path.insert(0, str(SERVER_DIR))
    os.chdir(SERVER_DIR)

    from app.cli import main as cli_main

    cli_main()


if __name__ == "__main__":
    main()
