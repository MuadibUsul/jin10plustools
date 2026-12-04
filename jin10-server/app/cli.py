"""PLUS 统一工程管理与启动器（支持 `python plus.py <cmd>` 或 `python -m app.cli <cmd>`）：

运维与本地启动：
    python plus.py doctor                        # 环境、数据库、存储、渲染与端口自检
    python plus.py init-env                      # 从 .env.example 生成带强随机密钥的 .env
    python plus.py migrate                       # 执行数据库迁移（PostgreSQL Alembic / SQLite 建表）
    python plus.py bootstrap --email a@x.com     # 幂等初始化数据库、默认团队与管理员账号
    python plus.py up [--sqlite] [--reload]      # 一键协同启动 API 与固定快讯 Worker（优雅退出）
    python plus.py serve [--host] [--port]       # 仅启动 FastAPI 服务
    python plus.py worker                        # 仅启动固定快讯后台 Worker
    python plus.py check [--only web|server|ext] # 统一运行语法检查、前端与服务端测试套件

团队与账号管理（密码通过交互输入或环境变量 PLUS_NEW_PASSWORD 传入，不落入命令历史）：
    python plus.py create-team "PLUS 研究组"
    python plus.py create-user --team "PLUS 研究组" --email a@x.com --name 张三 --role admin
    python plus.py reset-password --email a@x.com
    python plus.py list-users
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session, selectinload

from app.config import get_settings
from app.db.models import Base, Role, Team, User
from app.db.session import get_engine, get_session_factory
from app.security import hash_password

MIN_PASSWORD = 8
SERVER_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = SERVER_ROOT.parent


# ---------- 路径与环境辅助 ----------


def _apply_sqlite_shortcut(sqlite_flag: bool) -> None:
    """开启 --sqlite 时自动指向本地持久化 SQLite 文件，免 Docker 即开即用。"""
    if not sqlite_flag:
        return
    db_path = (SERVER_ROOT / "data" / "local-dev.db").resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    os.environ["PLUS_DATABASE_URL"] = f"sqlite:///{db_path.as_posix()}"
    if os.environ.get("PLUS_JWT_SECRET", "dev-only-change-me") == "dev-only-change-me":
        os.environ.setdefault("PLUS_JWT_SECRET", "local-dev-ephemeral-secret-change-in-prod")
    get_settings.cache_clear()
    get_engine.cache_clear()
    get_session_factory.cache_clear()


def _port_available(host: str, port: int) -> bool:
    check_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        return sock.connect_ex((check_host, port)) != 0


# ---------- 账号与团队管理 ----------


def _read_password() -> str:
    password = os.environ.get("PLUS_NEW_PASSWORD") or getpass.getpass("密码（至少 8 位）：")
    if len(password) < MIN_PASSWORD:
        sys.exit("密码至少 8 位")
    if "PLUS_NEW_PASSWORD" not in os.environ and getpass.getpass("再次输入：") != password:
        sys.exit("两次输入不一致")
    return password


def _team_by_name(db: Session, name: str) -> Team:
    team = db.scalar(select(Team).where(Team.name == name))
    if team is None:
        sys.exit(f"团队不存在：{name}")
    return team


def create_team(db: Session, args: argparse.Namespace) -> None:
    if db.scalar(select(Team).where(Team.name == args.name)):
        sys.exit(f"团队已存在：{args.name}")
    team = Team(name=args.name)
    db.add(team)
    db.commit()
    print(f"已创建团队「{team.name}」 {team.id}")


def create_user(db: Session, args: argparse.Namespace) -> None:
    team = _team_by_name(db, args.team)
    email = args.email.strip().lower()
    if db.scalar(select(User).where(func.lower(User.email) == email)):
        sys.exit(f"邮箱已被使用：{email}")
    user = User(
        team_id=team.id,
        email=email,
        name=args.name,
        role=args.role,
        password_hash=hash_password(_read_password()),
    )
    db.add(user)
    db.commit()
    print(f"已创建账号 {user.email}（{user.role}）→ 团队「{team.name}」")


def reset_password(db: Session, args: argparse.Namespace) -> None:
    user = db.scalar(select(User).where(func.lower(User.email) == args.email.strip().lower()))
    if user is None:
        sys.exit(f"账号不存在：{args.email}")
    db.execute(
        update(User)
        .where(User.id == user.id)
        .values(password_hash=hash_password(_read_password()), auth_version=User.auth_version + 1)
    )
    db.commit()
    print(f"已重置 {user.email} 的密码")


def list_users(db: Session, _args: argparse.Namespace) -> None:
    for user in db.scalars(select(User).options(selectinload(User.team)).order_by(User.team_id, User.email)):
        state = "" if user.is_active else "（已停用）"
        print(f"{user.team.name}\t{user.email}\t{user.name}\t{user.role}{state}")


# ---------- 环境初始化、迁移与自检 ----------


def run_init_env(args: argparse.Namespace) -> None:
    example = REPO_ROOT / ".env.example"
    target = REPO_ROOT / ".env"
    if not example.is_file():
        sys.exit(f"未找到模板文件：{example}")
    if target.exists() and not args.force:
        print(f"已存在 {target}（如需重新生成请传入 --force）")
        return
    lines: list[str] = []
    for line in example.read_text(encoding="utf-8").splitlines():
        if line.startswith("POSTGRES_PASSWORD="):
            lines.append(f"POSTGRES_PASSWORD={secrets.token_urlsafe(24)}")
        elif line.startswith("PLUS_JWT_SECRET="):
            lines.append(f"PLUS_JWT_SECRET={secrets.token_urlsafe(48)}")
        else:
            lines.append(line)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"已生成安全配置文件：{target}（已自动填充高强度随机数据库密码与 JWT 密钥）")


def migrate_database() -> str:
    engine = get_engine()
    dialect = engine.dialect.name
    if dialect == "sqlite":
        Base.metadata.create_all(engine)
        return f"SQLite 表结构就绪（{engine.url.render_as_string(hide_password=True)}）"
    alembic_ini = SERVER_ROOT / "alembic.ini"
    subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(alembic_ini), "upgrade", "head"],
        cwd=str(SERVER_ROOT),
        check=True,
    )
    return "PostgreSQL Alembic 迁移已完成（head）"


def run_migrate(args: argparse.Namespace) -> None:
    _apply_sqlite_shortcut(getattr(args, "sqlite", False))
    print(migrate_database())


def run_bootstrap(args: argparse.Namespace) -> None:
    _apply_sqlite_shortcut(args.sqlite)
    print(migrate_database())
    with get_session_factory()() as db:
        team = db.scalar(select(Team).where(Team.name == args.team))
        if team is None:
            team = Team(name=args.team)
            db.add(team)
            db.flush()
            print(f"已创建默认团队「{team.name}」 ({team.id})")
        else:
            print(f"团队已存在：「{team.name}」 ({team.id})")

        email = args.email.strip().lower()
        user = db.scalar(select(User).where(func.lower(User.email) == email))
        if user is None:
            user = User(
                team_id=team.id,
                email=email,
                name=args.name,
                role=Role.ADMIN.value,
                password_hash=hash_password(_read_password()),
            )
            db.add(user)
            db.commit()
            print(f"已创建管理员账号 {user.email} → 团队「{team.name}」")
        else:
            db.commit()
            print(f"账号已存在：{user.email}（角色：{user.role}）")


def collect_doctor_report(sqlite_flag: bool = False, port: int = 8000) -> dict[str, Any]:
    _apply_sqlite_shortcut(sqlite_flag)
    settings = get_settings()
    checks: list[dict[str, Any]] = []

    checks.append({
        "name": "python",
        "ok": sys.version_info >= (3, 11),
        "detail": f"{sys.version.split()[0]} ({sys.executable})",
    })

    storage = settings.storage_dir if settings.storage_dir.is_absolute() else (SERVER_ROOT / settings.storage_dir)
    storage_ok = False
    storage_detail = str(storage.resolve())
    try:
        storage.mkdir(parents=True, exist_ok=True)
        probe = storage / f".doctor-probe-{os.getpid()}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        storage_ok = True
    except OSError as exc:
        storage_detail = f"{storage}: {exc}"
    checks.append({"name": "storage", "ok": storage_ok, "detail": storage_detail})

    db_ok = False
    try:
        engine = get_engine()
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        db_ok = True
        db_detail = f"{engine.dialect.name} ({engine.url.render_as_string(hide_password=True)})"
    except Exception as exc:
        db_detail = f"未连接（{exc.__class__.__name__}: {exc}）"
    checks.append({"name": "database", "ok": db_ok, "detail": db_detail})

    jwt_secure = settings.jwt_secret != "dev-only-change-me" and len(settings.jwt_secret) >= 16
    checks.append({
        "name": "jwt_secret",
        "ok": jwt_secure,
        "detail": "已配置自定义密钥" if jwt_secure else "当前使用开发默认密钥，生产环境请运行 init-env 或设置 PLUS_JWT_SECRET",
    })

    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    checks.append({
        "name": "libreoffice_pdf",
        "ok": bool(soffice),
        "detail": soffice or "未安装（日报仍可导出 PPTX；PDF 预览/导出需 LibreOffice）",
        "optional": True,
    })

    node_bin = shutil.which("node")
    npm_bin = shutil.which("npm")
    checks.append({
        "name": "node_toolchain",
        "ok": bool(node_bin and npm_bin),
        "detail": f"node={node_bin or 'missing'}, npm={npm_bin or 'missing'}",
        "optional": True,
    })

    port_free = _port_available("127.0.0.1", port)
    checks.append({
        "name": "port",
        "ok": port_free,
        "detail": f"127.0.0.1:{port} {'空闲可用' if port_free else '已被占用（可能服务已在运行）'}",
        "optional": True,
    })

    hard_ok = all(item["ok"] or item.get("optional") for item in checks)
    return {"ok": hard_ok, "checks": checks}


def run_doctor(args: argparse.Namespace) -> None:
    report = collect_doctor_report(sqlite_flag=args.sqlite, port=args.port)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print("=== PLUS 工程环境自检 ===")
        for item in report["checks"]:
            tag = "OK  " if item["ok"] else ("WARN" if item.get("optional") else "FAIL")
            print(f"[{tag}] {item['name']:<16} {item['detail']}")
        print("结论：" + ("核心环境就绪" if report["ok"] else "存在阻塞项，请按提示修复（或使用 --sqlite 启动本地开发模式）"))
    if not report["ok"] and args.strict:
        sys.exit(1)


# ---------- 服务启动与进程监管 ----------


def _uvicorn_cmd(host: str, port: int, *, reload: bool = False, workers: int = 1) -> list[str]:
    cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "app.main:app",
        "--host",
        host,
        "--port",
        str(port),
        "--proxy-headers",
        "--forwarded-allow-ips=*",
    ]
    if reload:
        cmd.append("--reload")
    elif workers > 1:
        cmd.extend(["--workers", str(workers)])
    return cmd


def run_serve(args: argparse.Namespace) -> None:
    _apply_sqlite_shortcut(args.sqlite)
    if not args.no_migrate:
        print(migrate_database())
    cmd = _uvicorn_cmd(args.host, args.port, reload=args.reload, workers=args.workers)
    os.chdir(SERVER_ROOT)
    sys.exit(subprocess.call(cmd, env=os.environ.copy()))


def run_worker(args: argparse.Namespace) -> None:
    _apply_sqlite_shortcut(args.sqlite)
    if not args.no_migrate:
        print(migrate_database())
    os.chdir(SERVER_ROOT)
    sys.exit(subprocess.call([sys.executable, "-m", "app.briefs.worker"], env=os.environ.copy()))


def run_up(args: argparse.Namespace) -> None:
    """协同监管启动 API 与固定快讯 Worker，统一处理信号与优雅停机。"""
    _apply_sqlite_shortcut(args.sqlite)
    if not _port_available(args.host, args.port):
        sys.exit(f"端口 {args.host}:{args.port} 已被占用，请更换 --port 或停止已有进程。")
    if not args.no_migrate:
        print(migrate_database())

    env = os.environ.copy()
    specs: list[tuple[str, list[str]]] = [
        ("api", _uvicorn_cmd(args.host, args.port, reload=args.reload, workers=args.workers)),
    ]
    if not args.no_worker:
        specs.append(("brief-worker", [sys.executable, "-m", "app.briefs.worker"]))

    display_host = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
    base = f"http://{display_host}:{args.port}"
    print(
        f"\nPLUS 工作台已启动（按 Ctrl+C 优雅停止所有组件）\n"
        f"  · 工作台门户 : {base}/\n"
        f"  · 日报选稿   : {base}/daily/\n"
        f"  · 固定快讯   : {base}/briefs/\n"
        f"  · 系统设置   : {base}/settings/\n"
        f"  · 健康检查   : {base}/api/health\n"
    )

    procs: list[tuple[str, subprocess.Popen[bytes]]] = []
    stopping = False

    def _shutdown(_sig: int | None = None, _frame: Any = None) -> None:
        nonlocal stopping
        if stopping:
            return
        stopping = True
        print("\n正在优雅停止 PLUS 服务组件…", flush=True)
        for _name, proc in procs:
            if proc.poll() is None:
                proc.terminate()
        deadline = time.monotonic() + 8.0
        for _name, proc in procs:
            remaining = max(0.1, deadline - time.monotonic())
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                proc.kill()

    signal.signal(signal.SIGINT, _shutdown)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _shutdown)

    try:
        for name, cmd in specs:
            procs.append((name, subprocess.Popen(cmd, cwd=str(SERVER_ROOT), env=env)))
        while not stopping:
            for name, proc in procs:
                code = proc.poll()
                if code is not None:
                    if not stopping:
                        print(f"组件 [{name}] 已退出（exit={code}），正在同步关闭其余组件…", file=sys.stderr)
                        _shutdown()
                    sys.exit(code)
            time.sleep(0.3)
    finally:
        _shutdown()


# ---------- 统一质量门禁 ----------


def run_check(args: argparse.Namespace) -> None:
    targets = {"web", "extension", "server"} if args.only == "all" else {args.only}

    if "web" in targets:
        node_bin = shutil.which("node")
        if not node_bin:
            sys.exit("未找到 node，无法执行前端语法检查")
        js_files = sorted((SERVER_ROOT / "app" / "web").glob("*.js"))
        print(f"==> 检查 Web 模块语法（共 {len(js_files)} 个文件）")
        for js in js_files:
            subprocess.run([node_bin, "--check", str(js)], check=True)

    if "extension" in targets:
        npm_bin = shutil.which("npm.cmd" if os.name == "nt" else "npm") or shutil.which("npm")
        if not npm_bin:
            sys.exit("未找到 npm，无法执行插件检查")
        ext_dir = REPO_ROOT / "jin10-extension"
        print("==> 运行浏览器插件类型检查、单元测试与代码规范")
        for script in ("typecheck", "test", "lint"):
            subprocess.run([npm_bin, "run", script], cwd=str(ext_dir), check=True)

    if "server" in targets:
        print("==> 运行服务端 Pytest 回归测试")
        subprocess.run([sys.executable, "-m", "pytest", "-q"], cwd=str(SERVER_ROOT), check=True)

    print("全部选定工程检查已通过。")


# ---------- 命令解析 ----------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="plus",
        description="PLUS 工作台统一启动与工程管理命令行",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("doctor", help="检查运行环境、数据库连接、存储目录与依赖工具")
    p.add_argument("--sqlite", action="store_true", help="按本地免 Docker 的 SQLite 模式检查")
    p.add_argument("--port", type=int, default=int(os.environ.get("PLUS_API_PORT", "8000")))
    p.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    p.add_argument("--strict", action="store_true", help="核心检查未通过时返回非零退出码")
    p.set_defaults(runner=run_doctor)

    p = sub.add_parser("init-env", help="从 .env.example 生成包含随机强密钥的 .env")
    p.add_argument("--force", action="store_true", help="覆盖已存在的 .env")
    p.set_defaults(runner=run_init_env)

    p = sub.add_parser("migrate", help="升级数据库结构（PostgreSQL Alembic / SQLite 自动建表）")
    p.add_argument("--sqlite", action="store_true", help="使用本地 data/local-dev.db")
    p.set_defaults(runner=run_migrate)

    p = sub.add_parser("bootstrap", help="幂等执行数据库迁移并初始化默认团队与管理员")
    p.add_argument("--sqlite", action="store_true", help="使用本地 data/local-dev.db")
    p.add_argument("--team", default="PLUS 研究组", help="默认团队名称")
    p.add_argument("--email", required=True, help="管理员邮箱")
    p.add_argument("--name", default="管理员", help="管理员姓名")
    p.set_defaults(runner=run_bootstrap)

    p = sub.add_parser("up", help="一键协同启动 API 服务与固定快讯 Worker")
    p.add_argument("--sqlite", action="store_true", help="免 Docker 使用本地 SQLite (data/local-dev.db)")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=int(os.environ.get("PLUS_API_PORT", "8000")))
    p.add_argument("--workers", type=int, default=1)
    p.add_argument("--reload", action="store_true", help="开启开发代码热重载")
    p.add_argument("--no-worker", action="store_true", help="不启动固定快讯后台 Worker")
    p.add_argument("--no-migrate", action="store_true", help="跳过启动前数据库结构同步")
    p.set_defaults(runner=run_up)

    p = sub.add_parser("serve", help="仅启动 FastAPI Web/API 服务")
    p.add_argument("--sqlite", action="store_true", help="使用本地 SQLite (data/local-dev.db)")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=int(os.environ.get("PLUS_API_PORT", "8000")))
    p.add_argument("--workers", type=int, default=1)
    p.add_argument("--reload", action="store_true")
    p.add_argument("--no-migrate", action="store_true")
    p.set_defaults(runner=run_serve)

    p = sub.add_parser("worker", help="仅启动固定快讯后台任务 Worker")
    p.add_argument("--sqlite", action="store_true", help="使用本地 SQLite (data/local-dev.db)")
    p.add_argument("--no-migrate", action="store_true")
    p.set_defaults(runner=run_worker)

    p = sub.add_parser("check", help="运行统一质量检查（Web 语法、插件测试与服务端测试）")
    p.add_argument("--only", choices=["all", "web", "extension", "server"], default="all")
    p.set_defaults(runner=run_check)

    p = sub.add_parser("create-team", help="创建新团队")
    p.add_argument("name")
    p.set_defaults(db_func=create_team)

    p = sub.add_parser("create-user", help="在指定团队下创建成员账号")
    p.add_argument("--team", required=True)
    p.add_argument("--email", required=True)
    p.add_argument("--name", required=True)
    p.add_argument("--role", choices=[r.value for r in Role], default=Role.EDITOR.value)
    p.set_defaults(db_func=create_user)

    p = sub.add_parser("reset-password", help="重置账号密码并吊销旧会话")
    p.add_argument("--email", required=True)
    p.set_defaults(db_func=reset_password)

    p = sub.add_parser("list-users", help="列出所有团队与账号")
    p.set_defaults(db_func=list_users)

    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    if hasattr(args, "runner"):
        args.runner(args)
        return
    with get_session_factory()() as db:
        args.db_func(db, args)


if __name__ == "__main__":
    main()
