#!/usr/bin/env python3
"""仓库根目录统一工程入口：自动切换至 jin10-server/.venv 并转发至 app.cli。

示例：
    python plus.py setup            # 首次：创建 .venv 并安装依赖（需要 Python 3.11+）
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


def _setup(argv: list[str]) -> None:
    """Create jin10-server/.venv and install dependencies (works before any dependency exists)."""
    import subprocess

    if sys.version_info < (3, 11):
        raise SystemExit(f"需要 Python 3.11 及以上（当前 {sys.version.split()[0]}），请用 3.12 重新执行：python3.12 plus.py setup")
    venv_dir = SERVER_DIR / ".venv"
    if _venv_python() is None:
        print(f"==> 创建虚拟环境 {venv_dir}")
        subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], check=True)
    py = str(_venv_python())
    run = lambda *a: subprocess.run([py, "-m", "pip", *a], check=True)  # noqa: E731
    run("install", "-q", "--upgrade", "pip")
    lock = SERVER_DIR / "requirements.lock"
    if os.name != "nt" and lock.is_file():
        # The lock file is generated for the Linux container (it pins uvloop), so use it only on POSIX.
        print("==> 按 requirements.lock 安装锁定依赖")
        run("install", "-q", "-r", str(lock))
        run("install", "-q", "--no-deps", "-e", str(SERVER_DIR))
    else:
        print("==> 安装依赖（Windows 不使用 Linux 锁文件）")
        run("install", "-q", "-e", f"{SERVER_DIR}[dev]")
    if "--no-browser" not in argv:
        print("==> 安装 Playwright Chromium（部分栏目取数需要；可用 --no-browser 跳过）")
        subprocess.run([py, "-m", "playwright", "install", "chromium"], check=False)
    print("\n环境就绪。下一步：\n  python plus.py doctor --sqlite\n  python plus.py bootstrap --sqlite --email you@example.com\n  python plus.py up --sqlite")


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "setup":
        _setup(sys.argv[2:])
        return
    venv_py = _venv_python()
    if venv_py is None:
        raise SystemExit("尚未创建运行环境，请先执行：python plus.py setup")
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
