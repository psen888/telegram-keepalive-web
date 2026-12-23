# Telegram 挂机版（网页版，多账号）

网页前端登录 Telegram 账号，显示账号在线状态和最新验证码。新设备登录验证码到达时显示在网页上供账号本人使用，不会自动请求新验证码覆盖旧验证码。

## 一键部署（VPS）
在 VPS 上执行：
```bash
curl -fsSL https://raw.githubusercontent.com/psen888/telegram-keepalive-web/main/deploy.sh | bash
```
脚本会克隆仓库并运行安装：按提示输入 api_id / api_hash，并可自定义管理员密码（至少 12 位，输入两次确认；直接回车则随机生成并显示一次）和访问端口（回车默认 8080）。已有安装再次运行会拉取最新代码更新，`.env` 和 data 不会被覆盖。

## 手动部署
1. `bash install.sh`，按提示输入 api_id / api_hash，并自定义管理员密码（或回车随机生成）。配置写入权限 600 的 `.env`，然后构建并启动。已有 `.env` 时脚本不会覆盖。
2. 也可以手动部署：`cp .env.example .env`，填写真实 api_id、api_hash、管理员密码（至少 12 位）和至少 32 位随机 COOKIE_SECRET，再 `docker compose up -d --build`。占位值会被程序拒绝启动。用域名 + HTTPS 反向代理时，把 `.env` 里 `COOKIE_SECURE` 改为 `1`。
3. 访问端口安装时可自定义（默认 8080，保存在 .env 的 HOST_PORT，改后重建生效），浏览器打开 http://VPS_IP:端口 即可访问。公网 HTTP 是明文，请用强管理员密码；长期使用建议域名 + Caddy/Nginx HTTPS 反向代理，并把 COOKIE_SECURE 改为 1、端口改回 127.0.0.1:8080。
4. 打开网页，用管理员密码登录，添加账号名称和手机号，填写 Telegram 验证码；如开启两步验证，再填密码确认。

## 安全
- 网页能显示验证码并持有完整 session，管理员密码泄露等于账号泄露。必须使用强密码 + HTTPS，最好再加 IP 白名单或 Cloudflare Access。
- session 文件在 data/sessions/，不要外发或提交 Git。
- 验证码只保存在内存用于显示，不写磁盘、不进日志。
- 只用于自己拥有或已获明确授权管理的账号。


## 一键卸载
在项目目录执行（会删除容器、镜像、项目文件和账号数据；可选同时卸载 Docker/git 依赖）：
```bash
bash uninstall.sh
```
