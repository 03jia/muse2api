# Request-level Muse Account Routing Implementation Plan

> 执行方式：用户已于 2026-12-03 确认实施；在当前会话完成，未派生子代理。先运行失败测试，再做最小改动并复查。

**Goal:** 为图片与视频生成增加可选 `account_id`，保证显式指定的请求在排队、执行和重试中始终使用该账号。

**Architecture:** 复用 `app.py` 的账号池和 `_run_generation` 参数，在现有请求模型与入口中传递 ID。通过一个只读校验函数拒绝未知或禁用账号，并修正共享重试分支；保留自动调度请求的现有行为。

**Tech Stack:** 当前项目的 Python、FastAPI、Pydantic v2；离线测试使用标准库 `unittest` / `unittest.mock` 和现有 ASGI 测试方式，不新增运行时依赖。

**Spec:** `docs/superpowers/specs/2026-12-03-request-account-routing-design.md`

## Global Constraints

- 不传或传 `null`：保留现有自动账号调度、失败轮换和视频并行尝试行为。
- 显式指定：初次生成和允许的重试都固定使用该账号，不转移到其他账号，不启动第二账号的视频并行尝试。
- 指定账号繁忙：使用现有账号互斥与独立排队预算等待，不改用空闲账号。
- 未知账号在受理前返回 HTTP 404，禁用账号返回 HTTP 409，不创建异步任务、不启动生成。
- 不修改认证、权限、整体架构或依赖清单，不访问真实生成服务。
- 使用独立临时 Python 3.12.12 虚拟环境，安装现有 `requirements.txt`；不修改宿主全局环境或现有 Docker 服务。
- 不自动提交、推送、合并或部署。

## Review Focus

1. `account_id=""` 或非字符串不能落入自动调度；省略与 JSON `null` 应保持兼容。
2. 编辑接口的 JSON/multipart 两条解析路径与异步模式都必须保留账号 ID。
3. 同一图片幂等键配不同账号应返回 409；同账号重复提交应返回原任务；自动请求须兼容升级前的任务摘要。
4. 指定账号在排队期间被禁用或移除时应失败并释放资源，不借用其他账号。
5. 显式请求的普通、认证、代理或过载失败均不得轮换；自动请求的失败轮换与排队计时应保留。

## 文件职责

| 文件 | 改动 |
| --- | --- |
| `app.py` | 请求字段、账号校验、五个入口的参数传递、共享重试分支 |
| `tests/test_request_account_routing.py` | 新增独立离线回归测试，覆盖入口与严格固定账号语义 |
| `API.md` | 新增本次账号路由功能的中文使用说明；不声称覆盖全部历史 API |
| `README.md` | API 示例附近补充账号选择说明及 `API.md` 链接 |
| 本计划及设计 | 根据实际执行结果记录进度和验证状态 |

### Task 1: 请求模型、入口校验与参数传递

**Files:** Modify `app.py`; Create `tests/test_request_account_routing.py`.

**Interfaces:**
- Consumes: `store.get_account(aid: str) -> dict | None`；现有 `_run_generation(..., account_id: str | None = None, ...)`。
- Produces: `ImageRequest.account_id`、`VideoRequest.account_id`，类型为 `str | None`、默认 `None`、非空字符串；`_validate_generation_account(account_id: str | None) -> None`，未知 ID 抛 `HTTPException(404, ...)`、禁用账号抛 `HTTPException(409, ...)`。

- [x] **Step 1: 编写并运行入口失败测试。** 在临时目录创建两个合成账号，模拟 `_run_generation`，通过 ASGI 覆盖图片生成、图片任务、编辑 JSON/multipart 与两个视频路径；同步/异步收到的 `account_id` 必须等于请求值。省略与 `null` 必须传递 `None`。测试当前代码忽略字段导致断言失败。
- [x] **Step 2: 添加边界失败测试。** 未知/禁用账号分别断言 404/409，且没有新任务或生成调用；空字符串、数字、对象、数组均被拒绝。相同图片幂等键和同账号返回同任务，不同账号返回 409；兼容未指定账号的旧任务摘要。
- [x] **Step 3: 实现最小字段与入口改动。** 新字段复用 Pydantic 校验；编辑手工解析路径提取 `account_id` 并一致地拒绝无效类型。先校验账号再准备参考素材或创建任务，并把 ID 传给同步生成和图片/视频 worker。
- [x] **Step 4: 运行 `python tests/test_request_account_routing.py`。** Task 1 的测试应全部通过；保持生成返回结构不变，检查异步线程在测试结束前退出。

### Task 2: 重试固定账号与资源释放

**Files:** Modify `app.py` 的 `_run_generation_locked`; Extend `tests/test_request_account_routing.py`.

**Interfaces:**
- Consumes: `AccountPoolManager.acquire(account_id=None, ..., timeout=...)`、既有生成错误类型与重试预算。
- Produces: 显式 ID 从首次获取到所有重试保持一致；自动请求继续执行原有轮换。

- [x] **Step 1: 编写并运行重试失败测试。** 给账号 A 指定请求，账号 B 保持空闲，分别模拟普通生成错误、认证错误、代理错误和服务过载；断言所有 `engine.generate(..., account_id=...)` 都只收到 A。过载允许同账号在预算内重试；模型拒绝仅执行一次。当前代码重试轮换到 B 时测试必须失败。
- [x] **Step 2: 补充调度边界测试。** A 已被占用、B 空闲时显式请求只能等 A；A 在等待中被禁用或移除时失败。使用线程事件/受控短超时验证成功、超时和异常都释放账号及并发槽位。显式视频不得调用 `_run_generation_hedged`。自动请求发生可重试失败时仍切换账号。
- [x] **Step 3: 修正共享重试分支。** 重试获取时传入原 `account_id`；显式账号可在既有预算内重试同账号。只对自动调度保留原有“同账号且非过载则停止”的保护；账号获取失败时保留原始错误。
- [x] **Step 4: 运行新增测试及相关离线回归。** 以下命令均应退出码为 0，且不启动真实浏览器生成：

```bash
python tests/test_request_account_routing.py
python tests/test_generation_queue.py
python tests/test_concurrency.py
python tests/test_async_images.py
python tests/test_video_hedge.py
python tests/test_busy_retry.py
python tests/test_refusal_rotation.py
```

### Task 3: API 文档与最终检查

**Files:** Create `API.md`; Modify `README.md`; Update this plan.

**Interfaces:** 文档描述 Task 1、Task 2 已验证的最终行为。

- [x] **Step 1: 更新中文使用文档。** 说明从现有账号列表接口取得账号 `id`（实施时核对路径和返回字段），给出图片、视频 JSON 和编辑 multipart 示例；列出省略/null、404/409、繁忙排队、严格固定账号、幂等键及错误处理语义。
- [x] **Step 2: 静态检查。** 对修改的 Python 文件执行 `python -m py_compile app.py tests/test_request_account_routing.py`；运行 `git diff --check` 并审阅最终 diff，确认改动均与请求相关。若源码修改发生在回归之后，重跑受影响测试。
- [x] **Step 3: 记录实际验证结果。** 更新本计划勾选状态并报告通过/失败的命令；说明使用的 Python 版本、依赖安装限制，以及未做真实 Muse 出片验证。保留变更供用户审阅。

## 实施与验证结果（2026-12-03）

- `app.py` 新增可选字段、入口校验和参数传递，重试固定显式账号；自动请求排除空账号字段以保留旧任务幂等摘要。
- 新增 `tests/test_request_account_routing.py`、`API.md`；更新 `README.md` 与本设计、计划。
- 测试环境：Python 3.12.12、FastAPI 0.165.0、Pydantic 2.14.4、Starlette 1.10.0。现有依赖安装在 `/private/tmp/muse2api-account-routing-8sn2ll9k` 虚拟环境，未新增项目依赖。
- 修复前已复现所有入口忽略账号参数及重试换号问题；新增字段后另行复现旧任务幂等请求错误返回 409，再完成兼容修复。
- 新增测试 17 项全部通过；上列 6 个既有回归脚本以及 `test_account_proxy_routing.py`、`test_ref_image_safety.py` 均通过，共 9 个测试脚本退出码为 0。
- `python -m py_compile app.py tests/test_request_account_routing.py` 与 `git diff --check` 通过，最终代码差异已自查。
- 新增测试中的 multipart 请求会触发现有上传流未关闭的 `ResourceWarning`，该警告在修改前的失败测试中也出现；未扩展本次修改范围处理该问题。
- 实施阶段未读取真实账号或 `.env`；所有生成均为模拟，未进行本次真实 Muse 出片测试。该阶段未重建、重启或替换现有 Docker 容器，未提交或推送。
- 用户随后明确要求重新部署，已于 2026-12-03 17:40（Asia/Shanghai）完成容器替换和无生成验证；镜像内的 9 个测试脚本通过，原容器保留用于回退。线上接口已确认支持 `account_id`，并按镜像管理模式拒绝网页更新。当前 `229ec7924685` 未在账号列表中，详情见 [部署记录](../../deployments/2026-12-03-account-routing.md)。
