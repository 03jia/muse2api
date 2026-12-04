# 账号选择功能部署记录

2026-12-03 17:40（Asia/Shanghai），按用户明确要求，将工作区的 `account_id` 功能部署到本机 Docker 服务。图片生成、图片任务、JSON/multipart 图片编辑及两个视频入口支持显式账号选择，排队和重试保持指定账号。

## 运行配置

| 项目 | 已部署值 |
| --- | --- |
| 服务容器 | `muse2api` |
| 镜像 | `muse2api:account-routing-20261203-143039a0` |
| 构建标识 | `local-143039a0a42f`，表示本地定制源码，不是 Git 提交 |
| 镜像 ID | `sha256:90a5a8e3722d99659f0b5ecc588fe7472accd75979c167faea3818d5ab778eec` |
| 地址 | `http://127.0.0.1:18610`，保留原绑定 |
| 数据挂载 | `/Volumes/MacOS/Creation/application/muse2api/data` → `/app/data` |
| 重启策略 | `unless-stopped`，保留原值 |
| 镜像管理模式 | `MUSE2API_MANAGED_DEPLOYMENT=1` |
| 回退容器 | `muse2api-rollback-20261203-174010`，已停止并保留 |

保留原启动命令、鉴权配置、网络、资源设置与数据挂载；配置在内存中转交，未打印或写入部署记录。没有读取 `.env` 内容、修改账号或删除数据。后续本地源码改动仍需构建镜像、替换容器；网页一键更新已被现有镜像管理模式阻止，返回 HTTP 409。

镜像管理模式通过拒绝在线升级来保护当前功能，尚未实现自动合并定制代码的增量更新。原在线升级会强制检出上游文件，失败时改用归档覆盖，不保证保留本地功能；升级到新上游版本时，应先合并改动并运行账号路由回归，再构建和替换容器。

构建使用明确列出的应用文件与 `deploy/`、`extension/`、`tools/`，未把数据、媒体或隐藏配置加入构建上下文。依赖清单未变化，沿用原可用镜像 `muse2api:runtime-612b72ed5642` 的 Python 3.11.18、Chromium 和 FFmpeg。本次未修改项目 Dockerfile 或 Compose 配置。构建上下文摘要为 `143039a0a42f2fc28bcd1be4bbc65a39f86de57017bf8f089261c13b7ffaea3f`。

## 实际验证

- 新镜像在不联网、不挂载真实数据的临时容器中，通过 `test_request_account_routing.py`（17 项）、`test_generation_queue.py`、`test_concurrency.py`、`test_async_images.py`、`test_video_hedge.py`、`test_busy_retry.py`、`test_refusal_rotation.py`、`test_account_proxy_routing.py` 和 `test_ref_image_safety.py`，9 个脚本退出码均为 0。multipart 测试仍有既有的 `ResourceWarning`。
- 切换前没有排队或处理中的已记录任务；新容器在最终切换后约 1.17 秒恢复健康。`GET /healthz` 返回 200，`ImageRequest`、`VideoRequest` 的线上 OpenAPI 都含 `account_id`。
- 五个生成入口对未知账号返回 404、空账号 ID 返回 422；使用现有账号和无效 Data URL 时返回素材校验错误 400，生成前即终止。不存在的 `229ec7924685` 返回 404。
- `POST /admin/update/upgrade` 返回 409，确认镜像管理模式生效；启动后源码摘要与本地实现一致，Chromium 和 FFmpeg 均可用。
- 部署验证前后账号 ID 及启用状态一致，8 条任务记录（4 完成、4 失败）一致，11 个媒体文件的路径和大小一致；未创建生成任务或媒体文件，未进行真实出片或额度测试。

首次切换时，部署检查脚本错误地按 `detail` 读取 `/v1/` 错误信息，自动恢复原服务。已在隔离容器确认实际格式为 `error.message`，修正检查后复用候选容器完成部署；应用代码未因此改动。

## 当前账号核对

| 约定用途 | ID | 部署时状态 |
| --- | --- | --- |
| 生图、图片编辑 | `be743cf40c05` | 存在，已启用 |
| 生图、图片编辑 | `229ec7924685` | 当前不存在，调用返回 404 |
| 生视频 | `d1818f14df5a` | 存在，已启用 |
| 生图、图片编辑 | `5085df102e23` | 存在，已启用；用户在部署后确认用途 |

上述列表只证明账号存在和启用，不证明当前上游会话或生成额度可用。AI 调用流程见 [API.md](../../API.md)。`229ec7924685` 需恢复或重新导入后再使用；重新导入以实际返回的 ID 为准。

## 回退

需要回退时先确认没有排队或运行中的任务，再执行以下命令。旧容器不含本次 `account_id` 功能；回退后相关调用方应停止发送生成请求，直到重新部署支持该字段的版本。

```bash
docker stop --time 30 muse2api
docker rename muse2api muse2api-account-routing-retained-20261203
docker rename muse2api-rollback-20261203-174010 muse2api
docker start muse2api
```

回退后检查 `/healthz`。所有容器共用原数据目录；本次没有数据结构变更。未删除原容器或镜像，未提交或推送 Git 变更。
