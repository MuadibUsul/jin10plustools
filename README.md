# 金十 PLUS 工作台

统一工作台部署目标为 Vercel 项目 `jin10plustools-main`。部署后使用项目的 Vercel 域名；日报选稿位于 `/daily/`，固定快讯位于 `/briefs/`，另有 Plus新鲜事、Plus注解辅助、Skill 库和设置。`/test/` 已退役。

## 本地启动、开发与验证

仓库根目录提供跨平台统一工程入口 `plus.py`（自动识别并使用 `jin10-server/.venv`，无需手动切换目录或拼装多终端命令）：

```powershell
# 0. 首次使用：创建虚拟环境并安装依赖（需要 Python 3.11+，推荐 3.12；Windows 不使用 Linux 锁文件）
python plus.py setup

# 1. 环境自检（检查 Python、数据库、存储卷、PDF 渲染器与端口状态）
python plus.py doctor --sqlite

# 2. 免 Docker 本地快速启动（自动建表 + 初始化团队与管理员 + 协同启动 API 与 Worker）
$env:PLUS_NEW_PASSWORD="your-strong-password"
python plus.py bootstrap --sqlite --email admin@plus.local
python plus.py up --sqlite --reload

# 3. 生产同构本地环境（PostgreSQL + Docker Compose）
python plus.py init-env
docker compose up -d

# 4. 统一运行全量质量门禁（Web 语法 + 插件 TypeScript/Vitest/ESLint + 服务端 Pytest）
python plus.py check
```

服务端位于 `jin10-server/`，浏览器扩展位于 `jin10-extension/`。Python 依赖见服务端 `pyproject.toml`，配置项见 `app/config.py`，不要提交真实密钥。

```powershell
cd jin10-server
.venv/Scripts/python.exe -m pytest -q
```

真实 PostgreSQL 检查需要将 `PLUS_TEST_POSTGRES_URL` 指向独立测试数据库。测试会创建并删除随机 schema，不应连接生产数据库。

```powershell
cd jin10-extension
npm ci
npm test
npm run build
npm run lint
```

## 构建和部署

Docker 构建上下文必须是仓库根目录，确保根目录的 `skills/` 同时进入镜像：

```sh
docker build -f jin10-server/Dockerfile -t plus-api .
```

根目录及 `deploy/` 中的 Compose 配置都使用这一构建方式。部署脚本为 `deploy/deploy.sh`；现有运行时的增量发布可使用 `deploy/Dockerfile.release`。API 与 brief-worker 必须使用同一发布镜像。升级使用 Alembic 增量迁移，保留生产数据库、存储卷和环境设置。

GitHub Actions 的 **Deploy PLUS** 工作流只允许在 `main` 分支手动触发，先完成服务端、隔离 PostgreSQL、实际 PDF 渲染及扩展检查。首次使用须配置 `PLUS_DEPLOY_SSH_KEY` 和经核对的 `PLUS_DEPLOY_KNOWN_HOSTS`。本地 `deploy/deploy.sh` 和 Actions 使用同一发布过程：复用并核验已锁定的运行时，等待任务结束并通过数据库屏障停止空闲 worker，再仅更新 `api` 和 `brief-worker`，执行增量迁移及就绪、心跳检查。保留生产数据库、存储卷、服务器 Compose 和环境设置。不创建备份，不自动回退；成功后仅清理未被任何运行容器使用的 PLUS 镜像标签。

### Vercel + Supabase（小流量私有部署）

根目录 `vercel.json` 将扩展 ZIP、FastAPI 容器和后台 Daemon 放在同一 Vercel 项目中。Vercel 项目的 Framework 选择 **Services**。数据 API 需要 PLUS 账号登录；网页静态资源和登录入口可以从公网访问。当前扩展没有 Vercel Deployment Protection 的绕过凭据支持，直接开启该功能可能阻断扩展请求。后台 Daemon 只在 Vercel 生产环境按工作日启停。

路由为：`/plus-research-extension.zip` 只交给 `extension` 静态服务；`/api/*` 和其余页面交给 `server`。扩展在用户浏览器内运行，通过设置的团队服务端地址直接调用公开的 `/api/*`，所以它不是 Vercel 服务间的服务器调用，不配置 binding。固定快讯由编辑在工作台手动触发，不再自动排入九栏；两项 AI 算力快讯在生成时先核验公开数据，仅在目标数据日通过后出稿。`worker` 是无入站流量的后台 Daemon，仅允许北京时间周一至周五 08:00–10:00、22:00–23:30 运行（每天最多 3.5 小时）。Vercel Cron 在 00:00 和 14:00 UTC（北京时间 08:00 和 22:00）启动 Daemon；快讯队列和符合条件的素材 AI 队列都清空后，空闲 60 秒即缩容至 0。窗口内新增快讯或素材会按需唤醒 Daemon；窗口外唤醒会被拒绝。这样无任务日两次启动的空闲占用目标低于 3 分钟，低于每天 10 分钟的基础用量要求；有任务时按需运行，但严格在窗口边界缩容。`terminationGracePeriodSeconds=0` 让缩容立即生效；窗口结束时仍在执行的任务可能被中断，快讯租约到期后会重新排队。

在 Vercel 项目的 Production 环境配置以下变量：

```text
PORT=80
PLUS_DATABASE_URL=postgresql+psycopg://...（Supabase Session Pooler 连接串）
PLUS_DATABASE_POOL_SIZE=2
PLUS_DATABASE_MAX_OVERFLOW=0
PLUS_JWT_SECRET=<随机长密钥>
PLUS_TEAM_KEY_SECRET=<固定且长期保留的随机密钥>
PLUS_STORAGE_BACKEND=supabase
PLUS_STORAGE_DIR=/tmp/plus-storage
PLUS_SUPABASE_URL=https://<project-ref>.supabase.co
PLUS_SUPABASE_STORAGE_BUCKET=plus-files
PLUS_SUPABASE_SERVICE_ROLE_KEY=<仅服务端使用的 Supabase service_role key>
PLUS_EXTERNAL_WORKER_MODE=true
CRON_SECRET=<随机 bearer secret>
PLUS_VERCEL_API_TOKEN=<仅此项目的 Vercel token，用于调节 worker 实例数>
PLUS_VERCEL_PROJECT_ID=<Vercel project id>
PLUS_VERCEL_TEAM_ID=<Vercel team id>
```

`PLUS_TEAM_KEY_SECRET` 在 Vercel/Supabase 等无持久磁盘环境中必须设置并长期保留；它用于解密数据库中的 AI 服务密钥。应用不会将本地生成的加密密钥同步到 Supabase Storage。

如果团队选择 chat2api，还需配置可从 Vercel 网络访问的 `PLUS_CHAT2API_URL` 与对应前缀/密钥；默认的 `http://chat2api:5005` 只适用于 Docker Compose 网络。

首次 API/Daemon 启动会串行执行 Alembic 迁移；Supabase Storage 私有 bucket 会在第一次请求或 worker 启动时自动创建。由于日报历史与来源归档仍使用路径式文件接口，Vercel API 和 Daemon 会将临时工作目录与该 bucket 同步；此设计适合小型、低并发服务，存储文件数量增加后应迁移为按对象读写，避免全桶同步带来的额外请求和延迟。采集插件与工作台以 2 MiB 分块上传图片，以适配 Hobby 的函数请求体限制；反馈示意图在 Supabase 部署下限制为 3,000,000 字节，保证 MCP 图片响应不超过函数响应体限制。旧版插件的大图单次上传会失败，请从 `/plus-research-extension.zip` 更新。不要给 `PLUS_SUPABASE_SERVICE_ROLE_KEY` 配置 `NEXT_PUBLIC_` 前缀，也不要将其提交到仓库。

## 生产约束

- 固定快讯由规则取数、计算、制图，再经 Skill 文案阶段。AI 只选择允许的表达，失败自动回退完整规则稿；稿件仍需人工确认。团队正文模板只支持命名占位值，不接受硬编码行情数值或执行代码。
- 固定快讯改为手动触发，不再按九栏自动排程。AI算力CPI、AI景气度指标由编辑点击生成时读取并归档公开摘要页；仅在目标数据日核验通过时生成草稿，缺数或日期不符时安全失败，不用旧值补稿。编辑也可使用人工录入流程。
- Plus新鲜事和 Plus注解辅助由 `NEWS_SKILL_OS_ENABLED` 控制；生产已启用，本地默认关闭。产物仅保存为待审核稿件，不自动发布。
- 所有最终图片经过 `app/services/image_delivery.py`，使用原始 PLUS 水印，最多 266,000 字节；下载名称使用生产日期和标题 MD5。估值图的既定布局保持不变。
- 稿件最多保留最新两版及已确认版；查看者只能看到已确认版。缓存必须匹配 pipeline/delivery 签名。
- 设置中的数据导出严格按团队隔离，所有登录成员均可使用。导出不包含密码、密钥、原始网页或来源二进制。算力修订及业务配置历史也在导出注册表中。
- 日报编辑和清空需携带 `If-Match` 版本；过期编辑返回 409，客户端应刷新后重新确认。
- 扩展离线队列按服务器和团队隔离，切换团队不会把旧团队未同步内容上传到新团队。

本次审查逐项记录见 [项目审查修复记录](docs/项目审查修复-20261023.md)。
