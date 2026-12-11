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

由反向代理负责 TLS 和额外的访问控制。如果网关已有自己的登录，可以让代理代填口令，页面就不会再询问：在 location 里加 `proxy_set_header Authorization "Bearer <口令>";`，并把该配置文件设为仅 root 可读。控制台端口本身仍需要口令。直接 `--bind 0.0.0.0` 会以明文传输口令，启动时会给出警告。

**挂在已有网关的子路径下**：页面使用相对地址，可以由反向代理挂在 `/fish/` 等前缀下。Nginx 示例（`auth_request` 一行换成网关已有的登录校验；没有的话去掉）：

```nginx
location = /fish { return 308 /fish/; }
location ^~ /fish/ {
    auth_request /_auth/check;            # 网关自己的登录（可选）
    proxy_pass http://127.0.0.1:18190/;   # 末尾的 / 会去掉 /fish 前缀
    proxy_set_header Host 127.0.0.1:18190; # 与控制台的 Host 校验一致
    proxy_buffering off;
    client_max_body_size 8k;
}
```

控制台在另一台机器上时，可以从那台机器建反向隧道：`ssh -N -R 127.0.0.1:<网关端口>:127.0.0.1:18190 网关`，再让 Nginx 指向网关的本地端口。

## 手工（非 Docker）部署

不使用 `install.sh`/Docker、而是手工在宿主机上启动各进程时，在私有文件 `data/console/console.json` 里描述部署方式：

```json
{
  "mode": "native",
  "dataDir": "data",
  "logs": [
    {"id": "dsh", "label": "主模型 / QQ 桥", "path": "/srv/fish/logs/dsh.log"}
  ],
  "processes": [
    {"id": "dsh", "label": "主模型 / QQ 桥", "match": "dsh web"}
  ],
  "actions": [
    {"id": "restart-dsh", "label": "重启 DSH", "argv": ["bash", "scripts/restart-dsh.sh"],
     "group": "服务", "timeout": 120, "mutating": true, "confirm": "重启 DSH，聊天会短暂中断。继续？"}
  ]
}
```

- `dataDir`：状态监控写 `health/`、`usage/` 的目录，相对项目根目录。
- `logs`：可在日志页查看的文件；只能看这里列出的文件。写 `"process": "dsh web"` 代替 `path` 时，跟随该进程当前的标准输出文件，适合每次重启写到不同日志的进程。
- `processes`：按命令行包含的文字匹配进程，概览页显示是否在运行、运行时长和内存；省略时使用内置的组件列表。页面只返回 PID、时长和内存，不返回命令行参数。
- `actions`：控制页的按钮。`argv` 直接执行（不经过 shell），工作目录是项目根目录。写了 `actions` 就只提供这些命令，不再提供 fishctl 命令。**不要把会发送消息的脚本放进来。**

- `qqLoginQr`：NapCat 保存登录二维码的位置（如 `napcat/cache/qrcode.png`）。QQ 离线且二维码是 3 分钟内生成的时，概览页顶部直接显示二维码，用机器人账号的手机 QQ 扫码即可重新登录。

- `napcatWebui`：`{"url": "http://127.0.0.1:6099", "tokenFile": "napcat/config/webui.json"}`。配置后，QQ 离线且有人开着概览页时，控制台会在二维码超过 90 秒时请 NapCat 换一张新码（NapCat 自己在几小时没人扫码后会停止换码），页面上也有“换一张二维码”按钮。它只生成二维码，不会登录账号。
- `diary`：两本日记的位置，`stateDir`（写作记录）、`sharedDir`（共享本）、`privateDir`（私密本）。日记页列出每天两本的写作记录并显示共享本正文；私密本正文默认不显示，设 `"privateReadable": true` 才开放。

`console.json` 在 `data/` 下，不会进入 git 或源码包。修改后重启控制台生效。

## 参数

| 参数 / 环境变量 | 默认 | 说明 |
| --- | --- | --- |
| `--port` / `FISH_CONSOLE_PORT` | 18190 | 监听端口 |
| `--bind` / `FISH_CONSOLE_BIND` | 127.0.0.1 | 监听地址 |
| `--allow-host` / `FISH_CONSOLE_ALLOWED_HOSTS` | 无 | 额外允许的 Host 头，逗号分隔；回环监听时自动允许 127.0.0.1/localhost，用于防 DNS 重绑定 |
| `--show-token` | — | 在终端显示访问口令 |
| `FISH_CONSOLE_TOKEN` | 自动生成 | 固定访问口令 |
| `FISH_CONSOLE_CONFIG` | `data/console/console.json` | 部署描述文件位置 |
