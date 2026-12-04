# Muse2API 图片与视频生成 API（AI 执行说明）

按本文完成连接检查、账号选择、素材准备、任务提交、轮询和结果交付。任务返回 `completed` 且取得有效媒体文件，才可以报告生成成功。本文中的账号用途由用户指定，更新于 2026-12-03。

## 1. 准备连接并检查服务

| 调用端变量 | 值或来源 |
| --- | --- |
| `MUSE2API_BASE_URL` | 本机默认 `http://127.0.0.1:18610`，不带末尾 `/` 或 `/v1`；远程调用时替换为调用方提供的服务地址 |
| `MUSE2API_KEY` | 由调用方安全注入的 API 密钥；缺少时先取得密钥，不猜测或输出密钥 |
| `MUSE2API_IMAGE_REQUEST_KEY` | 每个逻辑图片任务生成一个唯一值，例如 UUID；同一任务的重发沿用同一值，最长 256 字符 |

以下 curl 示例假定这些变量已设置。JSON 请求统一使用 `Content-Type: application/json`；除健康检查、OpenAPI 和媒体下载外，接口均携带 `Authorization: Bearer ${MUSE2API_KEY}`。

执行以下只读检查，通过后再提交生成请求：

1. `GET /healthz`：HTTP 200 且 JSON 的 `status` 为 `ok`。
2. `GET /openapi.json`：确认 `components.schemas.ImageRequest.properties.account_id` 和 `components.schemas.VideoRequest.properties.account_id` 均存在。缺少时停止并报告“目标服务尚未支持账号选择，需要部署更新”；旧服务可能忽略该参数。
3. `GET /admin/accounts`：从返回的 `accounts` 数组核对本次要用的账号 `id` 存在，且 `enabled` 为 `true`。列表检查不代表会话或生成能力一定有效，实际结果以任务为准。

```bash
curl -sS --max-time 30 "${MUSE2API_BASE_URL}/admin/accounts" \
  -H "Authorization: Bearer ${MUSE2API_KEY}"
```

本机服务已于 2026-12-03 17:40（Asia/Shanghai）部署并验证 `account_id`，镜像为 `muse2api:account-routing-20261203-143039a0`，地址仍为 `http://127.0.0.1:18610`。已启用镜像管理模式，网页一键更新返回 409，不会安装上游更新；尚未实现自动合并本地定制功能的增量更新。后续升级需先合并上游改动、验证账号选择功能，再构建镜像并替换容器。其他实例仍须完成上述检查。部署验证与回退信息见 [部署记录](docs/deployments/2026-12-03-account-routing.md)。

## 2. 根据任务类型选择账号

| 用途 | 约定的 `account_id` | 选择规则 |
| --- | --- | --- |
| 生图、图片编辑、图片任务 | `be743cf40c05`、`5085df102e23`、`229ec7924685` | 用户指定时使用指定值；未指定时默认使用 `be743cf40c05`。独立批量图片任务可在已核实存在且启用的生图账号间交替分配 |
| 文生视频、图生视频 | `d1818f14df5a` | 使用此账号 |

2026-12-03 部署核对：`be743cf40c05`、`5085df102e23` 和 `d1818f14df5a` 存在且已启用；用户随后确认 `5085df102e23` 也用于生图。`229ec7924685` 当前不在账号列表中，调用会返回 404，恢复前不可用于批量分配。重新导入时以接口返回的实际 ID 为准并更新本表。账号状态可能变化，每次执行仍以 `GET /admin/accounts` 为准。

每次生成 POST 都显式传入选定的 `account_id`。以上用途是本实例的调用约定，服务不会按任务类型自动应用这张表。

账号一旦随请求提交，排队、执行和允许的重试都固定使用它。账号忙碌时等待它空闲；账号不可用或任务失败时保留原账号和任务信息，不自动换号重提。需要换号重新生成时，由调用方明确选择新的账号并作为新任务处理。

接口本身允许省略 `account_id` 或传 JSON `null`，此时使用自动调度；按本文的账号分工执行时应始终显式填写。multipart 中的 `account_id` 是文本字段，字符串 `null` 不等于 JSON `null`。

## 3. 有参考图时先准备素材

无参考图时省略 `images`。有参考图时，在图片或视频 JSON 中增加：

```json
{
  "images": [
    {"url": "<完整的图片 Data URL 或可公开访问的图片 URL>"}
  ]
}
```

此处是需要合并到请求体的字段示例，不能单独提交；用实际素材替换占位文本。多图按数组顺序上传，提示词用“第一张图”“第二张图”说明各图用途。单张图片用于视频时作为起始画面参考；多图视频应在提示词中说明各图用途。

调用端本地 PNG 可用 Python 转成 Data URL，再把 `reference_data_url` 放入 `images[0].url`：

```python
import base64
from pathlib import Path

reference_data_url = "data:image/png;base64," + base64.b64encode(
    Path("reference.png").read_bytes()
).decode("ascii")
```

JPEG、WebP 等使用匹配的 MIME，例如 `image/jpeg`、`image/webp`。服务默认拒绝把本地路径或私网/回环 URL 当作参考图读取；服务已有媒体应先通过返回的媒体 URL 下载，再转成 Data URL 提交，不能直接传 `data/media/...` 或 `http://127.0.0.1:18610/v1/media/...`。

参考素材合计最多 10 个，单个不超过 40 MiB，总计不超过 100 MiB。`images` 数组与旧版单图字段 `image`、`reference_image`、`image_url` 选择一种表达方式，避免混用。

## 4. 提交图片任务（推荐异步）

生图和带参考图编辑统一优先使用 `POST /v1/images/tasks`。将以下 JSON 保存为调用端的 `image-request.json`，按用户目标修改提示词和比例；选择另一个已启用的生图账号时，将 `account_id` 改成 `5085df102e23`。`229ec7924685` 仅在恢复并核实启用后使用。有参考图时合并第 3 节的 `images` 字段。

```json
{
  "model": "muse-image",
  "prompt": "一只穿着宇航服的柴犬，电影级光影",
  "account_id": "be743cf40c05",
  "n": 1,
  "size": "16:9",
  "response_format": "url",
  "timeout": 600
}
```

```bash
curl -sS -i --max-time 30 -X POST "${MUSE2API_BASE_URL}/v1/images/tasks" \
  -H "Authorization: Bearer ${MUSE2API_KEY}" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: ${MUSE2API_IMAGE_REQUEST_KEY}" \
  --data-binary @image-request.json
```

受理成功为 HTTP 202。立即保存响应中的 `id`（`task_id` 为同一值），进入第 6 节轮询；受理不等于出图成功。每个请求返回一张图片，多张输出拆成独立任务，不依赖 `n>1`。

同一幂等键、同一账号及完全相同的请求输入返回原任务；同键改变账号、提示词或参考素材会返回 HTTP 409。提交超时且未收到任务 ID 时，可以用相同键和原请求体重试此接口以找回任务。未指定账号的旧任务幂等记录继续兼容，省略账号与传 JSON `null` 等价。

## 5. 提交视频任务

使用 `POST /v1/videos`。将以下 JSON 保存为调用端的 `video-request.json`。无 `images` 时为文生视频；加入第 3 节的 `images` 后为图生视频，并在 `prompt` 中描述运动、镜头和参考图用途。

```json
{
  "model": "muse-video",
  "prompt": "金色枫叶在微风中缓缓飘落，镜头平稳向前推进",
  "account_id": "d1818f14df5a",
  "duration": 5,
  "size": "9:16",
  "timeout": 600
}
```

```bash
curl -sS -i --max-time 30 -X POST "${MUSE2API_BASE_URL}/v1/videos" \
  -H "Authorization: Bearer ${MUSE2API_KEY}" \
  -H "Content-Type: application/json" \
  --data-binary @video-request.json
```

受理成功为 HTTP 200，JSON 包含 `id`、`task_id` 和 `status: "queued"`。立即保存任务 ID，进入第 6 节轮询。显式指定账号的视频不会在第二账号上并行生成。

视频创建接口不提供上述图片接口的幂等保证。提交超时且没有收到任务 ID 时，报告“提交结果未知”，先核查已有任务；不要自动重复 POST，以免重复生成。

## 6. 轮询并交付结果

根据任务类型，每 3 秒 GET 对应查询地址。`<task_id>` 必须来自创建响应：

| 任务类型 | 查询接口 |
| --- | --- |
| 图片 | `GET /v1/images/tasks/<task_id>` |
| 视频 | `GET /v1/videos/<task_id>` |

```bash
curl -sS --max-time 30 "${MUSE2API_BASE_URL}/v1/images/tasks/<task_id>" \
  -H "Authorization: Bearer ${MUSE2API_KEY}"
```

视频查询把路径换成 `/v1/videos/<task_id>`。按响应的 `status` 执行：

| `status` | 下一步 |
| --- | --- |
| `queued` | 等待 3 秒后继续查同一任务 |
| `processing` | 等待 3 秒后继续查询；`progress` 只表示已观察到的进度 |
| `completed` | 读取媒体并验证后交付 |
| `failed` | 停止轮询，报告 `error`，附任务 ID、`account` 和 `attempt`（若存在） |
| 缺失或其他状态 | 保留原响应和任务 ID，报告接口异常，不自行判为成功或重复提交 |

查询超时或临时网络故障只重试 GET。排队和生成独立计时：排队默认最多 3600 秒（实例可调整，0 表示不限），`timeout` 是取得并发槽位及账号后的生成预算，不是整个任务的墙钟时限。若执行环境无法继续等待，交还任务 ID 和最后状态，明确任务尚未完成，后续继续查询原 ID。

`completed` 后依次尝试以下字段，取首个非空值：

| 类型 | 媒体字段 |
| --- | --- |
| 图片 URL | `data[0].url` → `result.url` → `url` |
| 视频 URL | `video.url` → `result.url` → `url` |
| 图片 Base64（请求了 `response_format: "b64_json"`） | `data[0].b64_json`，解码为文件 |

以 `/v1/media/...` 开头的相对 URL，前面拼接 `MUSE2API_BASE_URL`；绝对 URL 原样使用。示例：

```bash
curl -f -L --max-time 120 "<解析后的完整媒体URL>" -o "<输出文件路径>"
```

媒体下载接口无需 Bearer 密钥。确认下载成功、文件非空且能作为图片/视频打开；需要精确时长或分辨率时检查实际文件，不把 `duration`、`size` 请求值当作实测值。下载失败先重试同一媒体 URL；没有有效媒体时报告“任务完成但结果取回失败”，不重新生成。

最终向调用方交付：任务 ID、实际账号（取任务的 `account`）、媒体 URL/本地文件路径；被要求时附上实测尺寸与视频时长。失败或未完成则交付对应错误或当前状态。

## 7. 常用参数与兼容入口

| 参数 | 说明 |
| --- | --- |
| `prompt` | 生成目标；JSON 图片/视频请求必填 |
| `account_id` | 非空账号 ID 字符串，按第 2 节选择 |
| `size` / `aspect_ratio` | 建议只选一个；常用 `16:9`、`9:16`、`1:1` |
| `timeout` | 生成预算，秒；图片范围 1–600，视频示例使用 600；省略时默认图片 240、视频 600，实例可调整 |
| `duration` | 视频目标秒数，示例为 5；省略时提示词按 6 秒构造，最终时长以上游产物为准 |
| `resolution` | 视频画质要求字符串，可选；最终分辨率以文件为准 |
| `response_format` | 图片可选 `url`（默认）或 `b64_json` |
| `extra` | 可选的附加生成要求字符串 |

其他兼容入口：

| 接口 | 行为 |
| --- | --- |
| `POST /v1/images/generations` | 与图片任务相同的 JSON；默认同步返回 HTTP 200 和 `data`，增加 `"async": true` 返回 HTTP 202 和图片任务 ID |
| `POST /v1/images/edits` | 支持相同账号参数的 JSON 或 multipart；默认同步，`async=true` 时返回图片任务 ID |
| `POST /v1/videos/generations` | `/v1/videos` 的别名；对应查询为 `GET /v1/videos/generations/<task_id>` |

优先使用第 4、5 节的异步入口以避开长连接超时。`Idempotency-Key` 仅在 `POST /v1/images/tasks` 生效。multipart 编辑本地图片的调用示例：

```bash
curl -sS -i --max-time 30 -X POST "${MUSE2API_BASE_URL}/v1/images/edits" \
  -H "Authorization: Bearer ${MUSE2API_KEY}" \
  -F "prompt=保留主体，将背景改为海边日落" \
  -F "account_id=be743cf40c05" \
  -F "async=true" \
  -F "image=@reference.png"
```

## 8. HTTP 错误处理

`/v1/` 错误响应使用 `error.message` 描述原因。根据请求阶段和消息区分下列情况：

| HTTP 状态 | 原因与处理 |
| --- | --- |
| `400` | 素材不合法、限制超出或参数冲突；修正输入后再提交 |
| `401` | 检查 API 鉴权错误或同步生成中的上游账号认证错误；保留错误消息，交由调用方处理 |
| `404` | 创建时可能是账号不存在，查询时可能是任务不存在；核对 ID 和服务地址，不猜测替代 ID |
| `409` | 账号已禁用或图片幂等键与输入冲突；根据 `error.message` 处理，不自动换号 |
| `422` | 参数校验失败，包括空字符串、非字符串的 `account_id` 或将其作为 multipart 文件上传 |
| `429` | 图片等待/运行任务已达队列上限；等待后以原幂等键和原请求体重试图片任务接口 |
| `5xx` / 请求超时 | 已有任务 ID 时继续查原任务；没有 ID 时，图片任务用原幂等键恢复，视频及无幂等保证的入口先核查提交结果 |

异步生成失败通常通过查询结果中的 `status: "failed"` 和 `error` 报告，即使该次查询的 HTTP 状态为 200。受理后账号被移除、禁用、会话失效或排队超时时，同样以原任务的失败结果为准。只读检查和正常查询不需要重新生成内容。
