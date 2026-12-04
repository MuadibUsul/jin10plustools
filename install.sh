#!/usr/bin/env bash
# PLUS 一键安装（Linux 服务器，需要 Docker 与 docker compose v2）。
#
#   ./install.sh --email admin@your-company.com [--name 管理员] [--team "PLUS 研究组"]
#
# 做的事：生成 .env（强随机密钥）→ 构建并启动 数据库 / API / 固定快讯 Worker →
#         等待就绪 → 创建默认团队与管理员（可重复执行，不会重复创建）。
# 可选环境变量：PLUS_API_PORT（默认 8000）、PLUS_ADMIN_PASSWORD（不设则随机生成并只显示一次）。
set -Eeuo pipefail
cd "$(dirname "$0")"

email="" name="管理员" team="PLUS 研究组"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --email) email="${2:?--email 需要值}"; shift 2 ;;
    --name)  name="${2:?--name 需要值}"; shift 2 ;;
    --team)  team="${2:?--team 需要值}"; shift 2 ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) echo "未知参数：$1（见 ./install.sh --help）" >&2; exit 2 ;;
  esac
done
[[ -n "$email" ]] || { echo "请用 --email 指定管理员邮箱，例如：./install.sh --email you@company.com" >&2; exit 2; }

say() { printf '\n\033[1;34m==>\033[0m %s\n' "$*"; }
die() { printf '\033[1;31m错误：\033[0m%s\n' "$*" >&2; exit 1; }

say "检查环境"
command -v docker >/dev/null || die "未安装 Docker。可执行：curl -fsSL https://get.docker.com | sh"
docker compose version >/dev/null 2>&1 || die "需要 docker compose v2 插件（docker compose version 应能运行）"
docker info >/dev/null 2>&1 || die "无法连接 Docker 守护进程（是否需要 sudo，或把当前用户加入 docker 组？）"
mem_mb=$(awk '/MemAvailable/ {print int($2/1024)}' /proc/meminfo 2>/dev/null || echo 0)
if [[ "$mem_mb" -gt 0 && "$mem_mb" -lt 2500 ]]; then
  echo "警告：当前可用内存约 ${mem_mb} MB。PLUS 生成 PDF 与取数时需要较多内存，建议至少 4 GB 的独立服务器。"
fi

rand() { LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c "$1"; }

say "准备配置 .env"
if [[ -f .env ]]; then
  echo "已存在 .env，保持不变（如需重新生成请先删除它；注意更换数据库密码不会修改已有数据库）"
else
  [[ -f .env.example ]] || die "缺少 .env.example"
  sed -e "s|^POSTGRES_PASSWORD=.*|POSTGRES_PASSWORD=$(rand 28)|" \
      -e "s|^PLUS_JWT_SECRET=.*|PLUS_JWT_SECRET=$(rand 64)|" .env.example > .env
  chmod 600 .env
  echo "已生成 .env（含随机数据库密码与登录签名密钥，权限 600，请勿提交到代码库）"
fi
port="$(grep -E '^PLUS_API_PORT=' .env | cut -d= -f2 || true)"; port="${PLUS_API_PORT:-${port:-8000}}"

say "构建并启动服务（首次需下载依赖与浏览器，约 5–15 分钟）"
docker compose up -d --build

say "等待服务就绪"
ready=0
for _ in $(seq 1 90); do
  if curl -fsS "http://127.0.0.1:${port}/api/ready" >/dev/null 2>&1; then ready=1; break; fi
  sleep 3
done
if [[ "$ready" -ne 1 ]]; then
  docker compose ps
  die "服务在 4.5 分钟内未就绪。查看日志：docker compose logs --tail=100 api"
fi

say "初始化团队与管理员账号"
password="${PLUS_ADMIN_PASSWORD:-}"; generated=0
if [[ -z "$password" ]]; then password="$(rand 16)"; generated=1; fi
docker compose exec -T -e PLUS_NEW_PASSWORD="$password" api \
  python -m app.cli bootstrap --team "$team" --email "$email" --name "$name"

host_hint="$(hostname -I 2>/dev/null | awk '{print $1}')"; host_hint="${host_hint:-<服务器IP>}"
cat <<EOF

========================================================
 PLUS 已启动
   访问地址   : http://${host_hint}:${port}/   （本机：http://127.0.0.1:${port}/）
   管理员邮箱 : ${email}
EOF
if [[ "$generated" -eq 1 ]]; then
  echo "   初始密码   : ${password}      <-- 只显示这一次，请登录后立即修改/保存"
else
  echo "   初始密码   : （使用你提供的 PLUS_ADMIN_PASSWORD）"
fi
cat <<EOF
 下一步：
   1. 对外提供服务请在前面加 HTTPS 反向代理（见 DEPLOY.md「HTTPS」）
   2. 同事安装采集插件：登录页「安装采集插件（Chrome）」
   3. 常用命令：docker compose ps | logs -f api | restart
========================================================
EOF
