# 控制台

`bash fishctl console` 在部署机（宿主机，容器之外）启动一个网页控制台，默认地址 <http://127.0.0.1:18190/>。

它把分散的信息放在一页里：

| 页签 | 内容 |
| --- | --- |
| 概览 | QQ 在线、作息/主动聊天重试、日记、B站/小红书浏览器、语音、监控进程；容器状态与健康；容器内各进程；近 7 天浏览摘要 Token 用量；状态变化时间线；功能开关与白名单数量；各管理网页入口 |
| 日志 | 组件日志（dsh、activities、diary、tts、bilibili、xiaohongshu、speech-model、monitor）与容器日志（fish、napcat、wechat），可筛选、高亮、每 5 秒跟随 |
| 控制 | 白名单内的 `fishctl` 命令：查看状态、重启 fish/NapCat/全部、`up` 重建、`down` 停止、微信暂停/恢复；输出实时显示，最近 30 次任务可回看 |

## 数据来源与边界

- 状态来自容器内已有的状态监控（`FISH_STATUS_PORT`，默认 18180）；连不上时退回 `data/app/health/status.json`，页面会提示数据可能过期。
- 容器信息来自 `docker compose ps`/`logs`；当前用户不能访问 Docker 时，会像 `fishctl` 一样尝试免密 `sudo docker`。
- 配置概要只显示功能开关、模型和白名单**数量**，不显示 QQ 号或群号。
- 不读取聊天会话、日记正文、浏览器登录态；日志与命令输出会屏蔽 `.env` 中的 KEY/TOKEN/PASSWORD 值和常见凭据格式。
- 控制命令只限上表白名单；不会发送聊天、扫码登录或发布第三方内容。控制类命令同一时间只运行一个，危险操作需在页面上二次确认。

## 访问口令

首次启动时生成随机口令，保存在 `data/console/token`（权限 600，已被 git 忽略），并在终端打印一次带口令的链接 `http://127.0.0.1:18190/#token=...`。口令放在 `#` 之后，不会出现在服务器访问日志里。之后查看：

```bash
bash fishctl console --show-token
```

也可在 `.env` 设置 `FISH_CONSOLE_TOKEN` 固定口令。更换口令后，已登录的浏览器需要重新输入。

## 部署方式

**本机**：直接运行 `bash fishctl console`，浏览器打开打印出的地址。

**服务器（推荐 SSH 转发）**：在服务器上常驻运行（见 `deploy/fish-console.service` 的 systemd 用户服务示例），然后在自己电脑：

```bash
ssh -N -L 18190:127.0.0.1:18190 user@your-server
```

再打开 <http://127.0.0.1:18190/>。概览页里的其他管理入口同样指向服务器回环地址，需一并转发对应端口（见 README 的远程访问一节）。

**经反向代理公开（不推荐）**：控制台可以重启和停止服务。如确需不经 SSH 访问，让控制台仍监听回环地址，由 HTTPS 反向代理转发，并固定允许的 Host：

```bash
bash fishctl console --allow-host fish.example.com
```

由反向代理负责 TLS 和额外的访问控制。直接 `--bind 0.0.0.0` 会以明文传输口令，启动时会给出警告。

## 参数

| 参数 / 环境变量 | 默认 | 说明 |
| --- | --- | --- |
| `--port` / `FISH_CONSOLE_PORT` | 18190 | 监听端口 |
| `--bind` / `FISH_CONSOLE_BIND` | 127.0.0.1 | 监听地址 |
| `--allow-host` / `FISH_CONSOLE_ALLOWED_HOSTS` | 无 | 额外允许的 Host 头，逗号分隔；回环监听时自动允许 127.0.0.1/localhost，用于防 DNS 重绑定 |
| `--show-token` | — | 在终端显示访问口令 |
| `FISH_CONSOLE_TOKEN` | 自动生成 | 固定访问口令 |
