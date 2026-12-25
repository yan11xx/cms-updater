# cms-updater

一个非侵入式的 [cloud-media-sync (CMS)](https://hub.docker.com/r/imaliang/cloud-media-sync) 外挂工具容器：不修改 CMS 镜像本体，通过挂载 `docker.sock` 和 CMS 目录为其扩展能力。

## 功能

### 1. Web 一键更新
- 在 CMS 网页右上角注入「检查更新 / 一键更新」按钮（通过 CMS nginx `sub_filter` 注入 `/inject.js`）。
- 后台执行 `docker compose pull + up -d --force-recreate` 更新 cms 容器，无需命令行。
- API 严格鉴权（`X-Api-Token`），仅允许目标 `cms`，拒绝 `cms1` / `all` 等其他容器。

### 2. 分享 STRM 整理插件
- 嵌入 CMS「插件扩展」页面的原生风格插件卡片：开关、Cron 配置、立即运行、最近运行结果。
- 把分享同步生成的裸 STRM 文件（默认 `/media/share_raw`）按 CMS 的识别/重命名/二级分类规则整理到 `/media/share`，不改动云端分享目录。
- Cron 调度内置在容器内，配置持久化在 `/root/docker/cms/share_organizer_config.json`。

### 3. Telegram 通知（不抢 CMS 原生 Bot）
- 默认不启用独立命令轮询（避免与 CMS 原生 bot 的 `getUpdates` 409 冲突）。
- 仅复用 CMS bot 的 `sendMessage` 发送更新/整理通知；配置独立 `TG_BOT_TOKEN` 时才启用命令轮询。

## 部署

```bash
# 1. 准备 nginx：把 /__updater/ 反代到本容器（见下方 nginx 片段），并在 server 段注入：
#    sub_filter '</head>' '<script src="/__updater/inject.js"></script></head>';

# 2. 修改 compose.yml 中的 API_TOKEN / TG_PROXY / 静态 IP
docker compose up -d --build
```

nginx 参考片段：

```nginx
location /__updater/ {
    proxy_pass http://192.168.1.189:8899/;
    proxy_set_header Host $host;
}
```

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 健康检查 |
| GET | `/api/status` | cms 容器当前版本/状态 |
| GET | `/inject.js` | 前端注入脚本 |
| GET/POST | `/api/share-organizer/config` | 整理插件配置（cron/目录/开关） |
| POST | `/api/share-organizer/run` | 立即执行整理 |
| POST | `/api/update` | 触发 cms 容器更新 |

写操作均需请求头 `X-Api-Token: <API_TOKEN>`。

## 文件说明

- `app.py` — 主服务（HTTP API、TG 通知、cron 调度、内置 inject.js）
- `share_strm_organizer.py` — STRM 整理脚本（部署在 `/root/docker/cms/`，由 cms-updater 调用）
- `Dockerfile` / `compose.yml` — 基于 `docker:cli` + Python3 的轻量镜像

## Docker Hub

```bash
docker pull yan11xx/cms-updater:latest
```

版本遵循语义化标签（1.0.0 起）。
