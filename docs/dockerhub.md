# 频谱 · IPTV Studio

自托管 IPTV 频道与多线路管理工具：导入自己的直播订阅，检测并整理线路，为电视和播放器输出统一订阅。首次启动为空频道库，不内置直播源。

**镜像：** `talktoo/iptv-studio:{{VERSION}}` · `latest` 跟随最新稳定版  
**平台：** `linux/amd64`，适用于 x86-64 NAS、Linux 服务器及使用 Linux 容器的 Docker 环境。

从 **v1.1.4** 起采用精简运行环境，保留完整检测、试播、节目单与导出功能；镜像内仍包含 Python、Node.js、FFmpeg、证书、时区和许可。`latest` 使用此开发主线，升级后沿用原数据目录及端口配置。

## Docker Compose 部署

将以下内容保存为 `compose.yaml`：

```yaml
{{COMPOSE}}
```

在同一目录启动：

```bash
docker compose pull
docker compose up -d
```

打开 **`http://服务器局域网IP:8787`**，在「源管理」添加 M3U / TXT 直播订阅；需要节目单时添加 XMLTV。随后检测线路、调整启停，在频道库点击“M3U 订阅”复制地址并填入播放器。

## 数据与端口

| 配置 | 说明 |
| --- | --- |
| `8787:8787` | 左侧为宿主机端口，右侧为容器端口。宿主机端口冲突时可改为 `8788:8787` |
| `./data:/app/data` | 保存频道、订阅、设置、检测记录和管理密码。升级时继续挂载原目录 |
| `init: true` | 回收检测、解码等子进程 |

默认使用上海时区，**无需在 Compose 中设置 `TZ`**。需要其他时区时，才在 `environment` 中添加，例如 `TZ: Europe/London`。

应用以 **UID/GID 1000:1000** 运行。首次挂载空目录时会设置所需权限；已有目录应允许该用户读写。不要同时启动多个实例访问同一数据库。

## 播放器订阅

将服务器地址替换为你的实际地址：

| 地址 | 用途 |
| --- | --- |
| `http://服务器IP:8787/live.m3u` | M3U 频道与线路 |
| `http://服务器IP:8787/live.txt` | 分组 TXT 多线路 |
| `http://服务器IP:8787/live.json` | 结构化频道数据 |
| `http://服务器IP:8787/guide.xml` | XMLTV 节目单 |

导出的媒体地址通常由播放器直连上游，请确保播放器也能访问直播源。网页试播支持 HLS、MP4、WebM，实际解码能力取决于浏览器。

## 更新与回退

升级前停止服务并备份整个数据目录，保留原 Compose 和数据挂载：

```bash
docker compose stop
# 在此时备份 ./data，再继续升级
docker compose pull
docker compose up -d
```

需要固定版本时，把镜像改为 `talktoo/iptv-studio:{{VERSION}}`。旧版本标签会保留，例如 `v1.1.0`；回退前同样备份数据，必要时恢复对应版本的数据备份。

## 日志与排错

```bash
docker compose logs --tail=100 -f iptv-studio
```

默认按“时间 · 类型 · 状态 · 内容”输出简短中文日志：处理进度蓝色、数据结果绿色、策略说明和耗时汇总黄色；整行按内容类型着色，不按成功或失败变色。时间形如 `2026-11-17 16:30:25.123`。后台轮询和逐片信息默认隐藏。持续遇到问题时，在 `environment` 中按需添加：

```yaml
      IPTV_LOG_LEVEL: DEBUG
      IPTV_LOG_FORMAT: text
```

保存后执行 `docker compose up -d` 应用配置。需要结构化诊断时，将 `IPTV_LOG_FORMAT` 改为 `json`；排查完成后恢复 `IPTV_LOG_LEVEL: INFO`。终端及容器默认自动按内容类型着色；若查看器不支持颜色，可设 `IPTV_LOG_COLOR: never`，需要强制启用则设 `always`。JSON 日志始终不包含颜色控制字符。

- **打不开管理台：** 检查容器是否运行、端口映射和 NAS 防火墙。
- **数据目录不可写：** 检查挂载目录是否允许 UID/GID 1000:1000 读写。
- **更新失败：** 查看订阅地址、网络与授权；失败时保留旧快照。
- **429、超时或网络拦截：** 表示本次未能验证，可稍后复核，不直接认定废源。
- **网页无法播放：** 查看同一时间的播放提示，也可切换线路或使用独立播放器复核。

可在服务下配置 Docker 日志轮转，限制宿主机日志占用：

```yaml
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "3"
```

## 访问设置

默认仅允许局域网访问。跨网络（如公网域名）访问时，按以下方式配置（页面或环境变量二选一，模式与访问密码相同：环境变量设置后锁定页面字段）：

1. 对外访问地址：在「设置与订阅 → 对外访问」填写完整地址（如 `https://iptv.example.com`）并保存，保存即放行 Host 匹配该地址（域名与端口一致）的跨网络访问，并作为通过该域名访问时的订阅、节目单、台标与中继链接前缀；局域网访问仍生成局域网地址。也可用环境变量 `PUBLIC_BASE_URL` 设置，此时页面字段锁定。
2. 访问密码：在局域网内打开「设置与订阅 → 访问控制」设置密码（账号 `admin`），跨网络进入管理台时必须输入；也可用环境变量 `ADMIN_PASSWORD` 固定密码（设置后页面锁定）。
3. 反向代理需保留原始 `Host` 透传，HTTPS 由反向代理终止。`/live.m3u` 等订阅接口不需要管理台密码，能访问该对外地址的人可直接获取；若需限制，请在反向代理或 VPN 层加认证或白名单。

管理台密码至少 8 位（`ADMIN_PASSWORD` 过短时启动日志会警告）。关闭密码只能在局域网内操作（跨网络留空保存会被拒绝）；默认局域网访问免密码，需要时设 `LAN_NO_PASSWORD=0` 强制局域网也用密码。登录失败按来源 IP 限速（默认 5 次/5 分钟，超过返回 429 并附 `Retry-After`），拒绝原因只写入 `docker logs` 而不返回页面/接口；响应带点击劫持与内容嗅探等安全头，连接默认 30 秒超时、并发上限 128（可用 `IPTV_REQUEST_TIMEOUT`、`IPTV_MAX_CONNECTIONS` 调整）。登录限速不影响播放器订阅与中继流量。经反向代理访问时来源 IP 是代理地址，若被恶意尝试临时限流，可从局域网直连管理台处理或等待窗口结束，并建议在反向代理层额外限速与限制来源。

`ALLOW_PUBLIC_ACCESS: "1"` 仅用于兼容/特殊场景（例如直接使用公网 IP、多域名、VPN 入口），会放行任意 Host 的跨网络访问；常规域名部署使用 `PUBLIC_BASE_URL` 或页面「对外访问」即可，无需设置。请勿把家庭订阅或凭证写入公开说明。

### 常用环境变量

| 参数 | 默认值 | 作用 |
| --- | --- | --- |
| `PORT` | `8787` | 容器监听端口，与宿主机端口映射配合 |
| `TZ` | `Asia/Shanghai` | 运行时区，仅需修改时设置 |
| `ADMIN_PASSWORD` | 空 | 可选，固定管理密码；设置后页面「访问控制」锁定 |
| `PUBLIC_BASE_URL` | 空 | 可选，部署级对外访问地址；设置后自动放行该域名跨网络访问并锁定页面「对外访问」 |
| `ALLOW_PUBLIC_ACCESS` | 空 | 高级兼容，`1` 放行任意 Host 的跨网络访问 |
| `IPTV_AUTH_MAX_FAILURES` / `IPTV_AUTH_WINDOW_SECONDS` | `5` / `300` | 管理台登录失败限速阈值与窗口秒数，一般无需修改 |
| `LAN_NO_PASSWORD` | `1` | 默认局域网访问免密码；设为 `0` 后局域网访问管理台也需密码 |
| `IPTV_MAX_CONNECTIONS` | `128` | 并发连接上限；观看人数多或弱网客户端多时可调大 |
| `IPTV_REQUEST_TIMEOUT` | `30` | 连接读写空闲超时（秒）；弱网环境可调大 |
| `IPTV_TRANSPORT_LOCAL_ADDR` | 空 | UDP/RTP/组播时指定接收网卡地址（通常需 host 网络模式） |
| `IPTV_LOG_LEVEL` / `IPTV_LOG_FORMAT` / `IPTV_LOG_COLOR` | `INFO` / `text` / `auto` | 排查日志时使用 |

## 项目与许可

[项目与完整使用说明](https://github.com/Ringas/iptv-studio) · [版本更新与下载](https://github.com/Ringas/iptv-studio/releases) · [日志排错说明](https://github.com/Ringas/iptv-studio/blob/main/docs/logging.md)

项目采用 **GPL-3.0-only**。镜像保留项目、HLS.js、Node、FFmpeg 及基础系统的必要许可文件。
