# Telegram 挂机版（网页版，多账号）

网页前端登录 Telegram 账号，显示账号在线状态和最新验证码。新设备登录验证码到达时显示在网页上。
- 注意是只申请一个API，不用每个账号都需要申请API。可以任意TG账号申请
- Telegram api_id / api_has获取：https://my.telegram.org/apps
- 平台选择Bot/Server
- 申请报错换原生家宽IP申请

## 一键部署（VPS）
在 VPS 上执行：
```bash
curl -fsSL https://raw.githubusercontent.com/psen888/telegram-keepalive-web/main/deploy.sh | bash
```
脚本会克隆仓库并运行安装：按提示输入 api_id / api_hash，并可自定义管理员密码（至少 12 位，输入两次确认；直接回车则随机生成并显示一次）和访问端口（回车默认 8080）。已有安装再次运行会拉取最新代码更新，`.env` 和 data 不会被覆盖。


## 一键卸载
在项目目录执行（会删除容器、镜像、项目文件和账号数据；可选同时卸载 Docker/git 依赖）：
```bash
cd telegram-keepalive-web
bash uninstall.sh
```
