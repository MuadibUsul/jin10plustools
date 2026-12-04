# PLUS 部署与交接说明

适用：一台 **Linux 服务器**（建议至少 2 核 4 GB 内存、20 GB 以上磁盘），已安装 Docker 与 docker compose v2。

## 1. 三步部署

```bash
unzip plus-handoff-*.zip && cd plus-handoff-*     # 解压并进入目录
chmod +x install.sh
./install.sh --email admin@your-company.com        # 构建、启动、创建管理员
```

脚本会自动完成：生成 `.env`（随机数据库密码与登录密钥）→ 构建并启动数据库 / API / 固定快讯 Worker → 等待就绪 → 创建默认团队和管理员。
首次构建需要 5–15 分钟（下载依赖和浏览器）。结束时屏幕会显示访问地址和**只显示一次的初始密码**。

可选：`--name 管理员姓名`、`--team "团队名"`；环境变量 `PLUS_API_PORT`（默认 8000）、`PLUS_ADMIN_PASSWORD`（自定初始密码）。脚本可重复执行，不会重复创建账号。

## 2. 验证是否成功

```bash
docker compose ps                                  # 三个服务应为 running / healthy
curl http://127.0.0.1:8000/api/ready               # 应返回 {"status":"ready"}
```

浏览器打开 `http://服务器IP:8000/`：用管理员邮箱和初始密码登录，进入「日报选稿」「固定快讯」「设置」。

## 3. HTTPS 与域名（对外提供服务必须做）

服务默认只提供 HTTP。请在前面加反向代理，例如 Caddy（自动签发证书）：

```caddyfile
plus.your-domain.com {
    reverse_proxy 127.0.0.1:8000
}
```

域名的 A 记录指向服务器 IP 后，重载 Caddy 即可。完成后建议在服务器防火墙只开放 80/443，关闭 8000 的对外访问（或把 `.env` 里的 `PLUS_API_PORT` 改为只在本机监听的方案）。

## 4. 同事使用采集插件

- 登录页的「安装采集插件（Chrome）」提供插件压缩包下载，按页面步骤加载即可。
- 在插件设置里**填写你自己的服务器地址**（例如 `https://plus.your-domain.com`）和账号登录，浏览器会请求访问该地址的权限，点允许即可，无需重新打包。
- 账号由管理员创建：

```bash
docker compose exec -e PLUS_NEW_PASSWORD='至少8位密码' api \
  python -m app.cli create-user --team "PLUS 研究组" --email a@company.com --name 张三 --role editor
# 角色：admin 管理 / editor 采集与生成 / viewer 只读；重置密码用 reset-password --email ...
```

## 5. AI 功能（可选）

不填密钥也能运行：AI 文案会自动退回规则稿。需要 AI 时，在 `.env` 中填写 `PLUS_JEV_API_KEY`（素材分类评分）、`PLUS_BRIEFS_DEEPSEEK_API_KEY` 或 `PLUS_OPENAI_API_KEY`（固定快讯文案），然后 `docker compose up -d` 使其生效。也可在网页「设置」中按团队配置。

## 6. 数据与升级

- 数据在两个 Docker 卷：`pgdata`（数据库）和 `storage`（图片与产出文件）。升级前自行备份这两个卷。
- 升级：替换代码后再次执行 `docker compose up -d --build`，容器启动时会自动执行数据库迁移。
- 停止：`docker compose down`（保留数据卷，不要加 `-v`）。

## 7. 从旧服务器迁移数据

旧环境的生产数据（数据库与 `storage` 卷）**不在本压缩包里**。迁移方式：在旧机器导出 PostgreSQL（`pg_dump`）和 `storage` 卷，在新机器启动后用 `psql` 恢复数据库、把文件放回 `storage` 卷，再重启服务。

## 8. 交接清单

- [ ] 在新服务器完成部署并能登录
- [ ] 配置 HTTPS 与域名
- [ ] 创建同事账号并安装插件
- [ ] 按需填写 AI 密钥
- [ ] 旧环境的密钥全部更换（数据库密码、登录签名密钥、chat2api 等）
- [ ] 确认包内第三方数据（`docs/ai-compute/sources/`）、字体与模板（`jin10-server/app/briefs/assets`、`jin10-server/templates`）的使用授权

## 9. 常见问题

| 现象 | 处理 |
|---|---|
| 构建很慢或内存不足 | 服务器内存太小；建议 4 GB 以上，必要时加 swap |
| 8000 端口被占用 | 在 `.env` 设置 `PLUS_API_PORT=其他端口` 后重新运行脚本 |
| 没有 PDF / PPT 导出失败 | 查看 `docker compose logs api`，PDF 依赖镜像内的 LibreOffice |
| 忘记管理员密码 | `docker compose exec -e PLUS_NEW_PASSWORD='新密码' api python -m app.cli reset-password --email 邮箱` |

更多说明见 `README.md`、`jin10-server/README.md` 与 `docs/`。
