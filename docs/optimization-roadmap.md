# say-pilot 优化路线文档

## 文档定位

本文把当前项目的后续优化项整理成可执行路线。内容结合本项目现有实现、[设计文档](../DESIGN.md)、[AirCue](https://github.com/YuyanYYt/AirCue) 和五个 Skydive 系列仓库的公开实现经验，重点放在任务状态、动作安全、证据有效性、语音打断、MCP 协议和可重复评测。

AirCue 的 Swift、Rust、WebRTC 产品架构不纳入迁移范围。`say-pilot` 继续保持跨平台 Python MCP Server 的定位，复用现有的 Accessibility、UI Automation、CDP、视觉和语音链路。Android 手机控制作为独立控制面纳入路线，使用设备作用域和单独的安全边界。

## 目标与边界

优化工作的目标如下。

- 让系统能区分动作已发送、动作已完成、目标已完成和目标已验证
- 让用户插话后所有旧任务在最终提交前失效
- 让截图、元素句柄和坐标证据拥有可检查的生命周期
- 让重试、回执和降级都具备幂等性，避免重复点击、重复提交和重复发送
- 让 Android 手机操作具备显式设备选择、状态回执、证据复核和可审计的安全边界
- 保持现有 MCP 工具契约兼容，优先在内部增加状态和证据

以下内容暂不纳入本路线。

- 用 Swift 重写现有跨平台服务或新增常驻菜单栏应用
- 用 WebRTC 替换现有语音传输和全双工链路
- 用 Rust 重写 Python Dispatcher、Resolver 或安全策略
- 引入私有 macOS SPI、虚拟指针或依赖特定宿主的协议
- 首期不纳入 iOS 真机、云端 Android 设备和需要外部账户的远程手机服务；模型驱动的 Android 会话以本地有预算的会话控制面提供

## 当前基线

| 领域 | 已有能力 | 仍需补强 |
|---|---|---|
| 语音打断 | `barge_in.py` 已有会话级 `generation`、暂停状态和任务锁；全双工已支持 early / partial transcript、STT watchdog 和 worker 代际隔离；partial 已驱动只读规划预览，并经 `voice_auto_status` 公开 | Windows 已实现 WinMM + NLMS AEC helper 并通过合成回声自检（ERLE 19.7 dB）；真实麦克风、回声路径和停声延迟仍需有输入硬件的机器验收 |
| 动作执行 | 任务状态、回执、幂等和暂停失效已接入；`InteractionMonitor` 在任务检查点采样用户输入序号和前台窗口，检测接管或窗口离开前台后暂停并推进 epoch，合成输入期间不会误判自身动作 | 平台探测与真实合成输入仍需真机验收 |
| 动作结果 | `ActionResult` 区分成功、明确拒绝和 `uncertain`；`verify_task` 先执行确定性 checks，没有 checks 时调用独立 reviewer，未配置或结果不确定时 fail closed | 真实模型配置下的目标核验质量仍需按场景验收 |
| 视觉证据 | `capture_id`、证据指纹和 TTL 已接入；frame delta 已进入截图 / 视觉观察链路；截图预算按数量、字节和 TTL 淘汰并同步失效 evidence；区域 OCR 可通过注入后端进入局部观察，`IncrementalOCRCache` 按 frame delta 只重识别变化区域，触边、过大、异常或后端错误时回退整图 | OCR 后端需由宿主配置，预算与增量阈值仍需按真实平台校准 |
| 观察缓存 | `ObservationCache` 只保存观察元数据：窗口作用域、树版本、节点数、query 摘要、采集成本与失效原因，带 TTL、容量上限和快照 | 仍不缓存像素，也没有跨进程持久化 |
| 危险动作 | 桌面侧使用确认票据、危险动作账本和不确定结果防重；Android 侧由 `PhoneService` 要求确认票据，绑定设备、截图证据和具体参数，并写入审计与任务回执 | 已覆盖 Samsung 真机上的写动作与无线断连恢复；其他设备矩阵仍按发布范围验收 |
| 编排 | `instant.py` 支持本地快命令，`agent/loop.py` 自动创建任务并携带 `task_id` / `action_id`；有 step checks 时自动调用 `verify_task`，没有 checks 时只调用 `finish_task`，不伪造 `verified` | 无 |
| 验证 | 独立离线 runner、严格 schema、11 个安全 / 异常场景和驱动真实 `TaskRuntime` 的 `ScenarioExecutor` 已建立；硬件基线支持读写与聚合，缺失样本保持 `unmeasured` | 未知平台动作需要注入执行后端；Samsung Android、macOS 与 Windows 真机的动作 / 观察基线已生成（Windows 见 `docs/windows-hardware-baseline.json`），模型往返仍待测量 |
| 本地传输 | `--transport streamable-http` 与 `--transport websocket` 已接入，只允许绑定 `127.0.0.1` / `::1`，由 loopback 安全中间件校验 Host、Origin、DNS、转发头与 WebSocket Origin | 已用真实服务进程与外部客户端完成 Streamable HTTP / WebSocket 初始化、工具枚举与 `begin_task`（新增 `open_target` 后共 35 个工具）；其他宿主部署仍需按环境验收 |
| 手机控制 | ADB 适配器、`AndroidDeviceManager`、`PhoneService` 和 13 个 `phone_*` MCP 工具已实现，含模型驱动会话的预算、TTL、新鲜截图、幂等步骤与重启恢复；默认包名白名单为空，写动作要求确认票据，动作后证据失效，`uncertain` 不自动重试 | 已完成 MuMu 与 Samsung SM-S9280（Android 16）真机验收，覆盖点击、滑动、输入及系统边界；模型驱动会话在 Samsung 真机完成 `phone_screenshot` → `phone_session_step(phone_launch_app)` → 同 `action_id` 幂等重放 → 新截图 → `phone_session_step(phone_nav home)` → `phone_session_status` → `phone_cancel_session`；其他 Android 机型与系统版本仍需按发布范围验收 |

## 优先级总览

| 编号 | 优先级 | 优化项 | 当前状态 | 主要位置 |
|---|---|---|---|---|
| O-01 | P0 | 任务生命周期与完成证据 | 已实现（`task_runtime.py` + 5 个 MCP 任务工具，Agent 自动创建并传递任务） | `task_runtime.py`、`mcp_server.py`、`agent/loop.py`、`types.py` |
| O-02 | P0 | generation 失效与最终提交闸门 | 已实现（解析、发送前、提交前和任务循环检查点；partial 已驱动受 generation 约束的只读规划预览） | `dispatcher.py`、`task_runtime.py`、`voice/barge_in.py`、`voice/speculation.py` |
| O-03 | P0 | 视觉证据有效期与目标复核 | 已实现（证据指纹、窗口 bounds 与动作序号复核、`STALE_EVIDENCE`） | `task_runtime.py`、`mcp_server.py` |
| O-04 | P1 | 结构化动作回执与幂等 | 已实现（`receipt.stage` + `action_id` 幂等 + `IDEMPOTENCY_CONFLICT`） | `task_runtime.py`、`mcp_server.py`、`types.py` |
| O-05 | P1 | 破坏性动作的因果防重 | 已实现（桌面确认票据与危险账本；Android `PhoneService` 确认票据、审计和 `uncertain` 防重已接入） | `policy.py`、`dispatcher.py`、`task_runtime.py`、`android/service.py` |
| O-06 | P1 | 任务状态对外表达与用户决策边界 | 已实现（MCP 与 Agent 返回状态、提示和回执；有 step checks 时自动 `verify_task`，无 checks 只 `finish_task`，不伪造 `verified`） | `types.py`、`task_runtime.py`、`agent/loop.py` |
| O-07 | P2 | 快脑与慢脑分工 | 已实现（契约见 `DESIGN.md` §16.4；`Agent.run` 先试 `quick`，未命中交给模型循环） | `instant.py`、`agent/loop.py`、`voice/pipeline.py` |
| O-08 | P2 | 观察证据缓存与采集预算 | 已实现（`ObservationCache` 只存元数据，带 TTL、容量上限、query 摘要、失效原因与快照；不缓存像素） | `observation.py`、`mcp_server.py`、`ax/observer.py`、`query.py` |
| O-09 | P2 | 分层验证与延迟基线 | 已实现验证工具（离线执行器与基线读写已建立；Samsung SM-S9280 的 13 个真机样本写入 `docs/android-s9280-hardware-baseline.json`，MacBookPro14,1 的 10 个样本写入 `docs/macos-macbookpro14-1-hardware-baseline.json`，模型往返仍为 `unmeasured`） | `tests/`、`evaluation/`、`docs/android-s9280-hardware-baseline.json`、`docs/macos-macbookpro14-1-hardware-baseline.json`、`README.md`、`DESIGN.md` |
| O-10 | P3 | 平台验收与运行诊断 | 本地诊断核心已实现（`task_status` 暴露 session、generation、epoch、动作通道、降级、uncertain、等待决定、证据生命周期和最终验证依据）；macOS 已完成 `type_text` 焦点校验、Vision OCR 与固定设备延迟基线，真实麦克风 / 回声验收仍待完成；Windows 已通过 UIA / 合成输入（`windows_input_selftest.py` 11/11 PASS，修复无条件 `SetThreadDesktop` 导致 SendInput 被拒）/ 语音真机自检（含 System.Speech 原生识别、WinMM AEC 自检、真实全双工监听启动、WASAPI 采集与采样率回退），剩余真人插话停声延迟 / 真实回声路径与第三方服务验收 | `task_runtime.py`、`mcp_server.py`、`voice/`、`uia/`、`screens.py`、文档 |
| O-11 | P1 | Android 手机控制与设备安全边界 | 已实现并完成 MuMu 与 Samsung SM-S9280（Android 16）真机验收（ADB 连接、截图、确认票据、点击、滑动、输入、导航、白名单、旋转、息屏 / 锁屏、输入法、未授权、断连重连与延迟基线） | `android/`、`mcp_server.py`、`task_runtime.py`、`audit.py` |
| O-12 | P0 | 会话级句柄账本与 epoch 失效 | 已实现（`SessionLedger`；e*/v*/c*/capture 绑定 session 与 epoch） | `task_runtime.py`、`mcp_server.py` |
| O-13 | P0 | 三态授权闸门与暂停仲裁 | 已实现（三态授权、面板信号及 `InteractionMonitor` 检查点采样已接入；用户输入或窗口离开前台会暂停并失效旧 epoch） | `policy.py`、`dispatcher.py`、`mcp_server.py`、`task_runtime.py`、`interaction.py` |
| O-14 | P0 | 每步 fresh observation、目标复查与重新规划 | 已实现核心（`verify_task` 强制重新观察；`act_sequence` 支持 `check_steps`、`step_done`、`needs_replan`） | `mcp_server.py`、`agent/loop.py`、`observation.py` |
| O-15 | P1 | partial transcript 与任务级 generation | 已实现只读预览（`PartialPlanner` / `ReadOnlyPlanningModel` 不提供工具、不执行动作，预览受 generation 约束并通过状态公开）；真实设备延迟仍待验收 | `voice/full_duplex.py`、`voice/pipeline.py`、`voice/speculation.py`、`voice/auto.py` |
| O-16 | P1 | 独立目标核验与未知风险拒绝 | 已实现（确定性 checks 优先；无 checks 时调用独立 reviewer，未配置、异常或 `unknown` 均不通过） | `mcp_server.py`、`vision/reviewer.py`、`dispatcher.py`、`policy.py` |
| O-17 | P2 | tile frame delta、区域 OCR 与截图预算 | 已接入（frame delta 与截图预算进入观察链路；区域 OCR 可注入并接入 `get_ui_tree(region=...)`；`IncrementalOCRCache` 按 delta 只重识别变化区域并在边界/异常时回退整图；macOS Vision 真实 OCR 已验证区域识别、坐标映射与增量缓存，仓库不内置 OCR 后端，其他平台阈值仍需校准） | `vision/frame_delta.py`、`vision/ocr.py`、`vision/budget.py`、`mcp_server.py` |
| O-18 | P1 | typed MCP 协议与本地传输加固 | 已实现 Streamable HTTP 与 WebSocket 的 loopback 运行路径及安全中间件 | `mcp_server.py`、`transport_security.py`、`websocket_transport.py`、`task_runtime.py`、`audit.py` |
| O-19 | P1 | Skydive 风格离线评测与攻击链测试 | 已实现（严格 schema、指标、11 个场景、真实 `TaskRuntime` 场景执行器和基线读写；真实平台动作需注入后端；Samsung Android、macOS 与 Windows 固定设备基线已生成，模型往返仍待测量） | `evaluation/`、`tests/evaluation/`、`tests/test_optimization_security.py` |

## 本轮落地记录（2026-12-26）

本轮新增任务运行时、交互接管、视觉预算与核验、本地传输安全、离线评测和 Android 控制面，并在 `types.py`、`policy.py`、`dispatcher.py`、`mcp_server.py`、`agent/loop.py` 和语音流水线接线；未引入任何新依赖。

- 任务生命周期：MCP 新增 `begin_task`、`task_status`、`finish_task`、`stop_task`、`verify_task`。`begin_task` 开启新 epoch 并取消本会话旧任务；`finish_task` 只到 `completed`；`verify_task` 在服务端重新观察，有确定性 checks 时先按 checks 判定，没有 checks 时调用独立 reviewer，只有通过才进入 `verified`。调用方不能传 `checks_passed`；`uncertain` 任务既不能 `finish_task`，也不能自动进入 `verified`。
- 失败收尾：明确失败的动作回执进入 `blocked` 并携带 `replan` 提示，不能被 Agent 自动收尾为 `completed`；`uncertain` 仍保持单独的用户决策路径。
- 动作回执与幂等：`act` / `quick` / `act_sequence` 接受可选 `task_id`、`action_id`，返回结构化 `receipt`（`accepted` → `dispatched` → `completed` / `verified` / `uncertain` / `rejected`）。同一 `action_id` 在同会话、同目标、同参数下重放原回执且不重复投递；换目标或参数复用 `action_id` 返回 `IDEMPOTENCY_CONFLICT`。不传 `action_id` 时保持旧调用行为（自动生成 ID，不改变返回值语义）。
- 插话闸门：Dispatcher 在解析后、发送前、提交结果前设置检查点；发送前插话返回 `VOICE_INTERRUPTED` 且无副作用（回执 `rejected`、`irreversible=false`）；发送后插话把回执标为 `uncertain` 且 `irreversible=true`，任务进入 `uncertain`，不能自动完成或验证。
- 证据有效期：截图、坐标登记与 `e*` / `c*` 句柄都记账（session、epoch、pid、window、bounds、`action_seq`、TTL）。窗口 bounds 变化、动作后旧截图/旧视觉句柄继续使用返回 `STALE_EVIDENCE`（`register_points(pixel=true)` 仍按旧契约报 `STALE_ELEMENT`）；旧 epoch 的 `e*` / `v*` / `c*` 返回 `SESSION_RESET`；跨会话句柄返回 `SESSION_RESET`。
- 三态授权：`policy.authorize_action()` 返回 `ALLOW` / `CONFIRM` / `REFUSE`；`allow_risky` 只把 `CONFIRM` 提升为 `ALLOW`；`observe` / `plan` / `dry_run` 模式与带 `paused_by` 时返回 `REFUSE`。Dispatcher 的坐标闸门已切换到该入口。
- Agent 接入：内置 Agent 自动调用 `begin_task`，把 `task_id`、`action_id` 和当前 generation 注入动作工具，每轮动作前检查任务状态；模型工具白名单拒绝未知字段，也不暴露 `allow_risky` 或 `confirm_action`。
- 危险动作账本：`ConfirmationGrant` 绑定任务、epoch、窗口、目标、动作、TTL 和使用次数；`DangerousActionLedger` 记录动作前指纹和结果，危险动作在 `uncertain` 后禁止自动重试，已完成目标也不能无新授权重复投递。
- 逐步复查：`act_sequence` 支持 `check_steps` 及每步 `checks`，每步动作后强制 fresh observation，返回 `step_done` 与 `needs_replan`；失败或观察不完整时停止后续步骤。
- 暂停仲裁：`task_runtime.PauseArbiter` 按来源优先级管理 hold，弱恢复信号不能清除强暂停。`voice_next`、后台监听停止、悬浮窗暂停、面板行停止和面板关闭已接入暂停与 epoch 失效；`InteractionMonitor` 通过 `task_runtime.interaction_probe` 在任务检查点采样用户输入序号和前台窗口，检测到接管或窗口离开前台时暂停并推进 epoch。合成输入在作用域内被排除，避免系统把自己的动作误判为用户接管；它不是常驻后台事件线程。悬浮窗和语音面板内 350ms 双击 Esc 继续覆盖获得键盘焦点时的路径。
- 全双工转写：`FullDuplexListener` 产出的 early transcript 会随同一段 PCM 传入 `VoiceSession.transcribe`，最终转写复用同一 future。STT future 绑定 session generation、worker generation 和 PCM，watchdog 超时后会废弃旧 worker 并重建执行器。partial 现在驱动 `PartialPlanner` / `ReadOnlyPlanningModel` 生成只读预览，模型不接收工具，输出不会触发动作；新文本或 generation 变化会取消旧预览，最终转写、停止或退出时清空。`voice_auto_status` 公开 `partial_transcript` 和 `partial_plan`，已退出进程的旧预览不会对外展示。
- tile frame delta：`vision/frame_delta.py` 提供固定 tile 网格的摘要缓存，支持 TTL、最大帧数、字节预算和变化比例阈值；`screenshot` 和视觉观察结果现在附带 `frame_delta`。base 缺失、尺寸变化、scope 变化或变化过大时回退完整 base，且只保存摘要，不保存原始图像。
- 视觉预算与核验：`ScreenshotBudget` 按数量、字节和 TTL 淘汰截图，并同步删除 capture 与任务 evidence，避免留下失效句柄；区域 OCR 是可注入后端，已接入 `get_ui_tree(region=...)` 的局部观察路径，未配置时回退原路径。独立 reviewer 只接收目标与未标记观察，不接收规划器坐标；未配置 `SAY_PILOT_REVIEWER_*` 时返回 `unknown`，不能把目标标成 `verified`。
- loopback 请求校验：`transport_security.py` 校验 loopback 客户端、Host、Origin、`Sec-Fetch-Site`、DNS 解析结果和代理转发头，并拒绝 IPv4-mapped IPv6 地址。MCP 支持 `--transport streamable-http` 与 `--transport websocket`，只允许绑定 `127.0.0.1` 或 `::1`，由 `LoopbackASGIMiddleware` 包装运行路径；WebSocket 入口为 `WebSocketMCPApp`，要求 `mcp` 子协议，每条连接拥有独立 MCP 会话并共享同一服务实例与任务运行时。
- Android 控制面：`android/` 提供 ADB 后端、设备管理器与 `PhoneService`，MCP 注册 `phone_list_devices`、`phone_screenshot`、`phone_confirm`、`phone_tap`、`phone_swipe`、`phone_input_text`、`phone_nav` 和 `phone_launch_app`。动作必须绑定任务、设备、证据和确认票据，写入任务回执与审计；动作后旧证据失效，异常结果进入 `uncertain` 且不自动重试。包名白名单默认空，文本限制为可打印 ASCII 且不超过 500 字符。
- Android 模型驱动会话：`android/session.py` 的 `AndroidSessionManager` 通过 `PhoneService` 暴露 `phone_start_session`、`phone_send_instruction`、`phone_session_status`、`phone_session_step`、`phone_cancel_session`，`phone_screenshot` 支持可选 `session_id`。会话有状态机（`planning` / `ready` / `executing` / `blocked` / `uncertain` / `completed` / `cancelled` / `expired`）、步骤预算、TTL、revision 和最多 64 条记录；每一步消耗预算、要求同一会话的新鲜截图并复用 `phone_confirm` 票据，`action_id` 幂等重放原结果、换参数返回 `IDEMPOTENCY_CONFLICT`；结果不确定后不能被新指令或新步骤绕过；重启后 `executing` 转 `uncertain`、`ready` 转 `planning`，截图新鲜证据不落盘；指令只保存长度与 sha256。
- 增量 OCR：`IncrementalOCRCache` 按 frame delta 只重识别变化区域并把 token 合并回上一帧坐标；首帧、尺寸 / 后端 / TTL 变化、变化过大、token 触边、token 数量异常、后端错误或区域越界时回退整图 OCR；`_ocr_capture` 在 `get_ui_tree(region=...)` 与视觉观察中共用该缓存，`task_status` 的诊断区公开 OCR 缓存快照。
- 观察缓存：`ObservationCache` 只保存观察元数据（窗口作用域、树版本、节点数、query 摘要、TTL 与失效原因），有容量上限，`snapshot()` 不返回正文或像素；`task_status` 的诊断区公开最近观察与缓存快照。
- 任务状态持久化与模块状态：`TaskRuntime` 支持可选 JSON 状态文件（`SAY_PILOT_STATE_FILE`，默认 `~/.config/say-pilot/task-state.json`，设为 `off` 关闭）。schema 1 采用原子写入、0600 权限、大小上限与严格校验；损坏文件 fail closed，写入失败回滚并报 `INTERNAL`，落盘前脱敏凭据与输入正文。`get_module_state` / `set_module_state` 提供带命名空间校验、深拷贝隔离、脱敏和失败回滚的持久化模块状态，Android 会话记录即保存在其中。
- macOS `type_text` 落点校验：注入前读取 `AXFocusedUIElement`，校验窗口归属、控件身份、角色、只读 / 可写与密码框；无法确认焦点时只接受完整枚举中唯一可编辑控件，否则拒绝。Windows 的 UIA 焦点校验保持不变。CDP 通道新增 `drag` 动作。
- 离线评测：`evaluation/` 提供严格 JSON schema、场景 ID 唯一性校验、统一指标、11 个安全 / 异常场景、驱动真实 `TaskRuntime` 的 `ScenarioExecutor`，以及固定设备硬件基线的读写与聚合。未知平台动作需要注入 `action_backend`，不会默认伪造成成功；没有真实样本时基线保持 `unmeasured`。
- 新增错误码：`STALE_EVIDENCE`、`SESSION_RESET`、`IDEMPOTENCY_CONFLICT`、`NEEDS_USER`、`MODE_BLOCKED`；`SayPilotError` 支持 `details` 并原样并入 `to_dict()`。

代码级路线项已经接入运行路径。剩余工作主要是需要外部环境或真机数据的验收：Android 已完成 MuMu 无线模拟器冒烟，并在 Samsung SM-S9280（Android 16）完成真机验收，覆盖连接、截图、确认票据、点击、滑动、输入、导航、白名单、旋转、息屏 / 锁屏、输入法、未授权与断连恢复，以及模型驱动会话（`phone_screenshot` → `phone_session_step` 启动设置 → 同 `action_id` 幂等重放 → 导航 home → 状态 → 取消）；Samsung 真机动作和观察延迟基线见 `docs/android-s9280-hardware-baseline.json`，macOS 固定设备基线见 `docs/macos-macbookpro14-1-hardware-baseline.json`（5 个 `get_ui_tree` AX 观察样本平均 17.68 ms、5 个 `type_text` 动作样本平均 198.26 ms），模型往返、Android 其他机型 / 系统版本仍待测量与验收；macOS `type_text` 键盘落点校验的放行与拒绝路径已真机验证，macOS Vision 真实 OCR 已验证区域识别、坐标映射与增量缓存（仓库仍不内置 OCR 后端）；独立 reviewer、partial planner 的真实模型配置；macOS 真实麦克风、回声和停声延迟；Windows 合成输入（`windows_input_selftest.py` 11/11 PASS）、真实全双工监听启动与 WASAPI 采集（含采样率回退）已在 Windows 11 26100 真机通过；真人插话停声延迟与真实回声路径仍待人工验收；Windows UIA 语义通道、多屏枚举、System.Speech 原生识别与 WinMM AEC 自检已有真机证据与单测覆盖（见 `README.md` 与 `docs/windows-test-checklist.md`）。Android 控制面没有并列注册 `skyphone`，因为直接并列会绕过 `say-pilot` 的确认票据、包名白名单、证据失效和审计边界；模型驱动的会话通过 `phone_start_session` 等工具复用同一安全边界。

本轮新增任务协议、账本、授权、交互接管、Android 控制面与模型驱动会话、语音预览、视觉预算与增量 OCR、观察缓存、任务状态持久化、本地传输（含 WebSocket）和离线评测测试。完整测试结果：`1404 passed, 11 skipped`。跳过项包括需要 Windows + Windows PowerShell 5.1 的 UIA 真机用例，以及当前环境未提供的其他平台专属用例；没有失败项。测试客户端仍有 Starlette 对 `httpx` 的弃用提示。真实麦克风、回声抑制和真实桌面平台输入仍不在单测可证明的范围内；Android 真机的列明场景已另行验收并记录基线。

## 详细优化项

### O-01 任务生命周期与完成证据

当前 `ActionResult` 能说明一次动作的结果，但一次动作成功不代表用户目标已经完成。`task_runtime.py` 已增加内部任务状态和证据账本，保持现有 `ActionResult` 与无任务上下文的 MCP 返回字段兼容。

建议状态集合如下。

```text
accepted → planning → executing → completed → verified
                 ↘ waiting_user ↗
executing → blocked
executing → cancelled
executing → uncertain
```

每个任务至少记录以下字段。

```json
{
  "task_id": "task-...",
  "action_id": "action-...",
  "generation": 4,
  "state": "verified",
  "goal": "用户目标摘要",
  "evidence": [
    {
      "kind": "ui_snapshot",
      "window_id": 123,
      "capture_id": "capture-...",
      "observed_at": "2026-01-01T00:00:00Z"
    }
  ]
}
```

验收标准如下。

- `completed` 只表示动作链已经执行完
- `verified` 必须引用新的树、回读值、窗口状态或其他可复核证据
- `uncertain` 不得自动进入 `verified`
- `blocked` 和 `waiting_user` 必须携带下一步提示
- 旧任务被打断后不得再产生新的动作回执

### O-02 generation 失效与最终提交闸门

当前项目已经有 `barge_in.generation()` 和 `barge_in.check()`。Dispatcher、MCP 任务动作和内置 Agent 已把它扩展成所有桌面动作都遵守的任务闸门。全双工 early transcript 已接入转写复用；partial transcript 已驱动 `PartialPlanner` 生成只读预览，预览与 generation 绑定且不拥有工具，不会执行动作。只有显式配置 `SAY_PILOT_PARTIAL_PLANNER_*` 才请求独立 planner 模型；`voice_auto_status` 公开当前 partial 与预览，最终转写到达或监听结束后清空。STT future 绑定 session generation、worker generation 和 PCM，watchdog 超时后会废弃旧 worker 并重建执行器；真实设备上的停声延迟仍需验收。

每个动作上下文应携带 `task_id`、`generation`、`action_id` 和目标窗口。至少在以下位置检查一次。

1. 解析目标之后，开始安全预检之前
2. 任何系统级输入或不可逆语义动作发送之前
3. 等待界面变化或模型回包之后
4. 写入最终回执之前

拖拽、按下与抬起之间的手势需要保持原子收尾。插话可以阻止后续动作，但不能留下未释放的鼠标键或修饰键。

验收标准如下。

- 插话后排队中的旧动作返回 `VOICE_INTERRUPTED`
- 插话发生在动作完成和回执写入之间时，旧任务不能提交 `completed`
- 同一 generation 的新任务可以继续执行
- 取消路径不留下按下状态、临时截图或任务锁
- 已经发给操作系统的事件如实标记为不可撤回，不伪造取消成功

### O-03 视觉证据有效期与目标复核

当前截图和 `v*` 坐标登记已经有窗口校验、屏幕校验和 TTL。任务账本已把视觉证据升级为带身份指纹的对象，避免旧截图在窗口切换后继续驱动动作。

建议证据字段包括 `capture_id`、采集时间、`pid`、`window_id`、窗口 bounds、屏幕布局摘要、目标区域、目标标签和局部图像摘要。执行坐标动作前复核以下条件。

- `pid` 和 `window_id` 仍然存在
- 窗口标题、进程和 bounds 没有超出允许变化范围
- 目标区域仍在窗口和显示器内
- AXObserver 或 UIA 事件没有表明界面已经变化
- 证据没有超过动作类型对应的 TTL

窗口变化、元素刷新、页面切换或证据过期时，统一返回 `STALE_ELEMENT` 或新增的 `STALE_EVIDENCE`，并要求重新观察。不要把旧坐标自动投影到新窗口。

### O-04 结构化动作回执与幂等

当前审计日志已经记录 `attempt`、`done`、`blocked` 和 `error`。可以在动作结果之上增加面向调用方的结构化回执，区分工具受理、动作发送、动作完成和最终验证。

建议回执阶段如下。

| 阶段 | 含义 | 允许的下一步 |
|---|---|---|
| `accepted` | 参数和安全检查通过，任务已入队 | 执行一次 |
| `dispatched` | 动作已经发给目标通道 | 等待结果，不重复发送 |
| `completed` | 执行器拿到确定完成结果 | 进入验证或结束 |
| `verified` | 新观察确认用户目标 | 结束任务 |
| `uncertain` | 可能已经生效，无法安全重试 | 重新观察后由用户或规划器决定 |
| `rejected` | 动作确定没有发送 | 修正参数或询问用户 |

每个动作使用 `action_id` 幂等。重复收到同一个 `action_id` 时返回已有回执，不再次执行。幂等记录需要绑定会话、窗口和目标指纹，避免不同窗口复用同一个短 ID。

### O-05 破坏性动作的因果防重

危险词策略能识别动作语义。当前实现已经用 `ConfirmationGrant` 和 `DangerousActionLedger` 记录并校验破坏性动作的因果上下文，关闭窗口、删除内容、发送消息、提交表单和支付等动作至少绑定以下信息。

- 应用、进程、窗口和浏览器标签页身份
- 动作前的目标标签、角色、bounds 和必要的值摘要
- 动作后的新观察结果
- 上一次危险动作的 `action_id`、时间和结果

确认票据还绑定当前任务、epoch、窗口、目标指纹、动作、TTL 和有限使用次数。`uncertain` 结果禁止自动重试，已完成的危险目标在没有新确认票据时也不能再次投递。Android 侧已接入同一任务运行时的确认票据与危险动作账本，并由 `PhoneService` 额外绑定设备、截图证据和具体参数。任务运行时启用状态文件后，确认票据、危险动作账本与回执随 schema 1 状态文件恢复；未启用时只存在于当前 MCP Server 进程内存中。

当上一次动作已经确定完成时，新出现的窗口或新目标必须视为新对象。短时间内的相似目标只能作为复核线索，不能单独放行危险动作。上一次动作明确失败时可以允许用户确认后重试，结果不确定时必须先观察。

### O-06 任务状态对外表达与用户决策边界

任务状态应在 MCP、语音和模型循环中保持同一套语义。当前 MCP 与内置 Agent 已返回执行中、等待用户决定、已完成、已验证、被阻止和结果不确定等状态，以及 `waiting_for`、`hint` 和动作回执。Agent 的工具白名单允许模型主动调用 `verify_task`；自动收尾在存在 step checks 时调用 `verify_task`，否则只调用 `finish_task`，因此不会把没有核验依据的任务标成 `verified`。

用户需要决定的场景包括危险动作授权、结果不确定后的继续操作、窗口状态无法确认和多个候选目标无法区分。模型不能自行设置 `allow_risky`，也不能把 `uncertain` 改写成成功或失败。

### O-07 快脑与慢脑分工

项目已有 `quick`、`instant.py` 和 `agent/loop.py`。分工契约已写在 `DESIGN.md` §16.4，并接入 `Agent.run`。

- 快脑处理句式明确、单步、可本地判定的动作
- 慢脑处理多步任务、目标不明确、需要观察或需要重新规划的动作
- 每完成一个阶段，慢脑都要读取最新证据再决定继续、纠偏或结束
- 快脑命中后不再自动进入模型循环，未命中时把 `needs_model` 交给慢脑
- 慢脑收到 `VOICE_INTERRUPTED` 后丢弃旧计划，不能沿用旧 generation

`Agent.run` 先创建任务并尝试一次 `quick`：命中或安全层拒绝立即结束且不请求模型，只有未命中（或没有前台窗口导致 `WINDOW_NOT_FOUND`）才进入模型循环。慢脑可调用 `verify_task` / `get_ui_tree` 获取新证据，`act_sequence` 的 `check_steps` 每步强制 fresh observation；插话后 `barge_in` 取消请求，`VOICE_INTERRUPTED` 与 generation 变化会使旧计划失效。`voice_listen` 未命中时返回 `needs_model=true` 与 `transcript`，由宿主模型接管。

### O-08 观察证据缓存与采集预算

`observation.py` 已经根据树、图片、模型往返和采集耗时估算成本。现在由 `ObservationCache` 保存带版本的观察元数据：`record_id`、版本、session、通道、pid、window_id、query 摘要、树版本、节点数、截断标记、采集与过期时间、截图 / frame delta / OCR 摘要以及失效原因。缓存有 TTL（默认 10 秒，按 `ID_TTL_SEC` 登记）和容量上限（默认 256 条），`snapshot()` 只返回元数据。

动作执行、AXObserver 通知、会话暂停和任务 epoch 变化会调用 `invalidate(reason)` 把相关记录标记为失效并记录原因；`get_ui_tree`、`screenshot` 等观察调用在返回时登记一条元数据。缓存刻意不保存树正文、坐标、截图文件或像素，调用方仍必须重新采集才能得到可执行句柄；也不做跨进程持久化。`task_status.diagnostics` 公开最近一次观察和缓存快照。

预算仍然区分输出预算和采集预算。`query`、`max_nodes`、`max_depth` 和 `text_limit` 负责控制模型输入，定向采集只有在不会漏掉 Cell、Row 或祖先链语义时才允许启用。任何无法证明完整性的剪枝都应继续保持全树采集。

### O-09 分层验证与延迟基线

每个优化项都应按以下顺序验证。

1. 先跑目标模块的纯逻辑测试
2. 再跑动作、语音、回执和状态相关的全量测试
3. 在可用的 macOS、Windows 或 Android 真机上做最小冒烟场景
4. 记录动作耗时、语音端点延迟、模型往返和截图成本

新增测试至少覆盖以下场景。

- generation 在排队、执行、等待和回执阶段变化
- 相同 `action_id` 的重复调用只产生一次副作用
- 截图过期、窗口切换、页面刷新和目标移动后拒绝旧证据
- `uncertain` 不触发降级、重试或自动完成
- 危险动作在新窗口出现后不会复用上一次目标
- 任务完成但目标未验证时不会报告 `verified`

当前 `pyproject.toml` 只声明了 pytest 入口。构建、类型检查和 lint 需要沿用仓库现有环境，不在本路线中擅自新增工具链。

本轮已执行编译检查、语音与边界相关目标测试以及完整测试。完整测试为 `1404 passed, 11 skipped`。跳过项主要是 Windows UIA 真机环境和其他平台专属用例。`ScenarioExecutor` 已驱动真实 `TaskRuntime`、授权和协议校验，未知平台动作必须注入后端。硬件基线工具可读写聚合测量结果；2026-12-28 在 Samsung SM-S9280（Android 16 / SDK 36）采集 8 个成功动作样本和 5 个截图观察样本，聚合结果写入 `docs/android-s9280-hardware-baseline.json`（`sample_count=13`、`average_action_ms=1236.0`、`average_observation_ms=6565.14`）；同日在 MacBookPro14,1（macOS 14.8.9）采集 5 个 `get_ui_tree` AX 观察样本和 5 个 `type_text` 动作样本，写入 `docs/macos-macbookpro14-1-hardware-baseline.json`（`sample_count=10`、`average_action_ms=198.26`、`average_observation_ms=17.68`）；同日在 Windows 10（Intel64 Family 6 Model 165 Stepping 3，Build 19045）采集 5 个 WPF 动作样本与 5 个观察样本，写入 `docs/windows-hardware-baseline.json`（`sample_count=10`、`average_action_ms=1444.117`、`average_observation_ms=1835.244`）；三份的模型往返保持 `unmeasured`。其他平台没有真实样本时仍保持 `unmeasured`。

### O-10 平台验收与运行诊断

语音和 UI 自动化仍需要目标平台验收。macOS 已完成 `type_text` 键盘落点校验（放行与拒绝路径）、Vision 真实 OCR（区域识别、坐标映射、增量缓存）与固定设备延迟基线；真实麦克风、全双工回声、播放中插话和语音面板仍待验收。Windows 已通过 UIA 语义通道、合成输入（11/11 PASS）、System.Speech 真实朗读 / 原生识别、WinMM AEC 自检、真实全双工监听启动、WASAPI 采集与 Tk 悬浮窗真机自检；剩余重点是真人插话停声延迟 / 真实回声路径验收与第三方服务。

本地运行诊断核心已经接入 `TaskRuntime.diagnostics()`，并由 `task_status` 的 `diagnostics.runtime` 暴露。它只返回结构化摘要，不返回目标正文、标签、模型理由或凭据，可以回答以下问题。

- 当前任务属于哪个 session、generation 和 action
- 动作走了 AX、UIA、CDP 还是坐标通道
- 证据何时采集、为何失效
- 是否发生降级、结果是否 uncertain、是否等待用户决定
- 最终完成依据是哪一次观察或回读

诊断信息继续遵守现有脱敏规则，不记录密码、令牌、凭据或完整敏感文本。持久化状态中的 `goal`、`instruction`、`query`、`message`、`result`、`metadata` 和 `note` 字段会保留结构并脱敏字符串。

macOS 已增加 `WindowServer` plist 回退，可在没有 Quartz 时读取显示器布局，但这只提供布局诊断，不绕过截图或输入权限。Windows 合成输入已在 Windows 11 26100 交互桌面真机走通（11/11 PASS）；隔离桌面（exebox-*）里的注入仍未复验。

### O-11 Android 手机控制与设备安全边界

当前已经实现独立 Android 控制面：`android/device.py` 提供 ADB 后端和 `AndroidDeviceManager`，`android/service.py` 的 `PhoneService` 负责任务、证据、确认票据、回执和审计，MCP 注册 13 个工具：`phone_list_devices`、`phone_screenshot`、`phone_confirm`、`phone_tap`、`phone_swipe`、`phone_input_text`、`phone_nav`、`phone_launch_app`，以及模型驱动会话的 `phone_start_session`、`phone_send_instruction`、`phone_session_status`、`phone_session_step` 和 `phone_cancel_session`。这些工具没有加入内置 Agent 的模型工具白名单，只能由明确的 MCP 调用路径使用。

[`skyphone`](https://github.com/qybaihe/skyphone) 继续作为能力参考，但没有与 `say-pilot` 并列注册。直接暴露另一个 MCP Server 会绕过这里的确认票据、包名白名单、证据失效、任务回执和审计边界；当前统一层直接调用 ADB，并对设备与证据做独立约束。

手机动作上下文与桌面窗口分开，包含以下字段。

- `platform` 固定为 `android`
- `device_serial`、连接类型、屏幕方向和实际分辨率
- 手机截图或 UIAutomator 树的 `capture_id`、采集时间、证据指纹和 TTL
- `package_name`、页面或应用状态，以及动作前后的回读结果
- `task_id`、`action_id`、执行通道和最终状态

执行约束如下。

- 所有设备工具都要求显式 `device_serial`，多台设备在线时不会隐式选择默认设备
- 写动作按 `begin_task` → `phone_screenshot` → 用户确认 → `phone_confirm` → `phone_*` 执行，缺少 `confirmation_id` 会被拒绝
- 确认票据绑定任务、设备、截图证据或设备状态以及具体动作参数；点击、滑动和文本输入还会校验截图边界、方向、分辨率和 TTL
- `SAY_PILOT_ANDROID_ADB` 可指定 ADB 路径，`SAY_PILOT_ANDROID_ALLOWED_PACKAGES` 配置逗号分隔的启动白名单，默认空集合；`SAY_PILOT_ANDROID_EVIDENCE_TTL_S` 控制证据有效期
- `phone_input_text` 只接受不超过 500 字符的可打印 ASCII；`phone_launch_app` 在包名不在白名单时直接拒绝
- 动作发出后旧证据立即失效；页面变化、旋转、应用切换、锁屏、断连或证据过期时也必须重新截图
- 已投递动作出现异常时返回 `uncertain` 并使证据失效，禁止自动重试、自动降级或直接报告目标完成
- 写动作进入任务回执和审计，日志记录长度或摘要，不记录完整输入文本

单元测试已覆盖设备作用域、确认票据、幂等、白名单、文本边界、证据过期、旋转、锁屏、`FLAG_SECURE`、断连、输入法切换、启动失败和坐标边界。2026-12-27 已在 MuMu 无线模拟器 `192.168.0.110:7555`（型号 `V2344A`，1080×1920）完成真实冒烟：设备枚举、截图证据、缺少确认票据的拒绝、确认后的 `home` 导航、桌面空白坐标点击、上下滑动、在 WLAN 代理主机字段输入 `saypilot123`、白名单启动 `com.android.settings`、动作后旧证据失效，以及 ADB 断开 / 重连均通过。2026-12-28 在 Samsung SM-S9280（Android 16 / SDK 36，1080×2340）完成真机验收：显式 `device_serial` 选择、截图证据、缺少确认票据的拒绝、点击、滑动、ASCII 输入、`back` 导航、白名单启动及动作后旧证据失效；非白名单、非 ASCII、控制字符和超过 500 字符输入被拒绝；Samsung 输入法弹出和输入通过；旋转后横屏截图归一化为 `rotation=1`，旧竖屏票据被 `ANDROID_STALE_EVIDENCE` 拒绝；息屏与锁屏分别返回 `ANDROID_SCREEN_OFF` 和 `ANDROID_LOCKED`；使用隔离 ADB 密钥时 `phone_list_devices` 返回 `state=unauthorized`，`phone_screenshot` 返回 `ANDROID_UNAUTHORIZED`；断连恢复后原无线连接与竖屏已恢复。真机验收发现 Android 16 的 `ROTATION_90` 角度格式未被旧解析识别并回退误判为 `rotation=0`，已修复并新增回归测试。输入回执只记录长度 11 和 SHA-256 摘要，未记录正文。动作与观察延迟基线见 `docs/android-s9280-hardware-baseline.json`（8 个动作、5 个观察样本；平均 1236.0 ms 与 6565.14 ms，模型往返 `unmeasured`）。结论限定为上述模拟器与 Samsung SM-S9280 真机范围，不代表所有 Android 机型或系统版本。

模型驱动的会话由 `android/session.py` 的 `AndroidSessionManager` 管理。`phone_start_session` 绑定显式设备、任务、epoch 与 generation，默认 `max_steps=8`（1–20）、`ttl_s=300`（1–3600）；`phone_screenshot(session_id=...)` 记录该会话唯一的新鲜截图，`phone_session_step` 必须使用最新 `capture_id` 与仍然有效的 `phone_confirm` 票据，并在预算内执行 `phone_tap` / `phone_swipe` / `phone_input_text` / `phone_nav` / `phone_launch_app`。会话状态机为 `planning` / `ready` / `executing` / `blocked` / `uncertain` / `completed` / `cancelled` / `expired`，每次状态推进 revision；`action_id` 是稳定幂等键，相同参数重放原结果，换参数返回 `IDEMPOTENCY_CONFLICT`。`uncertain` 后不能通过新指令或新步骤绕过；`phone_send_instruction` 不重置预算、不延长 TTL 并立即让旧截图失效。会话记录通过 `TaskRuntime` 的 `module_state` 持久化（最多 64 条）：重启后 `executing` 转 `uncertain`、`ready` 转 `planning`，新鲜截图不落盘，指令只保存长度与 sha256，不保存正文。单元测试覆盖会话状态机、预算、TTL、新鲜截图、幂等重放与冲突、重启恢复、不确定阻断和取消。

## 五个 Skydive 仓库研究补充

本节记录本次源码研究得到的优化项。五个仓库均已浅克隆到 `/tmp/skydive-family.IWd6O9`，对应提交如下。测试文件数量是按测试目录和文件命名做的粗略统计，不代表测试用例数量或质量。

| 仓库 | 技术定位 | 测试相关文件 | 许可证 | 对本项目最有价值的部分 |
|---|---|---:|---|---|
| [Freefall](https://github.com/walidboulanouar/freefall) | Python brain、Rust client、屏幕流和语音代理 | 约 481 | MIT | 安全闸门、确认下限、模式、隐私隔离、协议和分阶段耗时 |
| [Anil-matcha/open-skydive](https://github.com/Anil-matcha/open-skydive) | Freefall 派生的 Python MCP Server 与客户端 | 约 93 | MIT | typed MCP、session、`step_done`、`needs_replan`、Guide 和 Background |
| [MiG-NJU/MiniSkydive](https://github.com/MiG-NJU/MiniSkydive) | Python、Android、Swift、实时交互和 Arena 评测 | 约 15 | Apache-2.0 | partial transcript、任务取消、generation、fresh frame、loopback 防护和离线评测 |
| [Valen-Team/open-skydive](https://github.com/Valen-Team/open-skydive) | Electron、Node、原生桥和本地 speech worker | 约 132 | Apache-2.0 | 双脑、独立 target reviewer、风险 unknown、语音状态机、frame delta、目标完成判断和 Windows 输入验证 |
| [ThinkFlowLab/openSkydive](https://github.com/ThinkFlowLab/openSkydive) | Python bridge、MCP、授权器和远程任务状态 | 约 405 | Apache-2.0 | `ALLOW/CONFIRM/REFUSE`、arbiter、元素重检、ID ledger、截图预算、区域守卫和 task lifecycle |

### 研究结论与适配边界

Freefall 和 Anil-matcha/open-skydive 最接近当前项目的安全与 MCP 层。Freefall 适合参考底层安全契约，Anil-matcha/open-skydive 适合参考工具协议和会话产品边界。

ThinkFlowLab/openSkydive 对 `Resolver`、`Dispatcher` 和执行前重检的映射最直接。MiniSkydive 对实时语音和评测体系最有价值。Valen-Team/open-skydive 适合参考独立核验、语音状态机和视觉增量，Electron、Android、坐标优先执行和原生桥不作为当前架构的替换方案。

五个仓库都不应把视觉坐标直接当成稳定句柄，也不应在结果不确定时自动降级重放。当前项目的 AX/UIA/CDP 语义优先路线、模型不能设置 `allow_risky` 的约束和危险动作 fail-closed 规则继续保持。

### O-12 会话级句柄账本与 epoch 失效

当前 `Resolver` 会让刷新后的 `e*` 句柄失效，`v*` 和 `c*` 也有 TTL。还需要参考 ThinkFlow 的 `id_ledger`，给所有句柄增加会话级 epoch 和来源 session。

句柄至少绑定 `session_id`、`epoch`、`pid`、`window_id`、通道、采集版本、目标身份和创建时间。暂停、停止、用户新指令、worker reset、新连接、窗口切换和驱动重连都应推进 epoch。旧 epoch 的句柄必须在 Dispatcher 之前拒绝，不能只依靠惰性 TTL。

验收标准如下。

- `e*`、`v*`、`c*` 不能跨 session 或跨 epoch 使用
- 暂停、停止、重新连接和 worker reset 会使旧句柄立即失效
- 当前 session 没有读取过的编号不能执行
- 重新观察后只能使用新编号，不复活旧编号
- 失效原因区分 `STALE_ELEMENT`、`STALE_EVIDENCE` 和 `SESSION_RESET`

### O-13 三态授权闸门与暂停仲裁

当前项目已经有危险规则、`quiet`、`RISKY_BLOCKED` 和用户确认边界。`policy.authorize_action()` 已统一返回 `ALLOW`、`CONFIRM`、`REFUSE` 三态，Dispatcher、`act`、`quick` 和 `act_sequence` 都经过该闸门；`PauseArbiter` 负责管理暂停来源。

仲裁信号至少包括用户鼠标键盘接管、语音暂停、停止按钮、双击 Esc、新指令、确认卡片、窗口离开前台和安全策略拒绝。当前已实现来源优先级、强暂停不能被弱恢复清除，以及确认票据的任务、epoch、窗口、目标和有限次数绑定。`InteractionMonitor` 通过任务检查点采样系统输入序号和前台窗口：检测到用户接管时暂停并推进 epoch，合成输入作用域内不会误判自身动作；任务窗口离开前台时暂停，回到前台后可释放对应 hold。该实现不是常驻 OS 事件线程，检测时机取决于任务检查点。停止按钮、语音暂停、面板信号及悬浮窗 / 面板获得焦点时的 350ms 双击 Esc 已接入；单击 Esc 仍延迟关闭。

模式语义也应固定下来。

- `act` 允许通过安全闸门执行
- `dry-run` 只规划和展示，不发送输入
- `guide` 只展示目标和步骤，不发送输入
- `background` 拒绝会接管全局鼠标键盘的路径
- `private` 对屏幕、窗口和敏感字段采用 fail-closed 隔离

删除、发送、支付、提交、shell、可能触发提交的 Return、多行输入和凭据相关操作应拥有确认下限。模型不能代替用户回答确认，`unknown` 风险也不能自动归入 `ALLOW`。

### O-14 每步 fresh observation、目标复查与重新规划

当前 `act_sequence` 已支持动作后快照，以及 `check_steps`、每步 `checks`、`step_done` 和 `needs_replan` 语义。开启检查后每一步都会强制 fresh observation，观察失败、树被截断或条件不满足时停止后续步骤并要求重新规划。

每一步动作都应在动作完成后按需重新读取树、回读值或截图。旧的静态观察只能用于规划，不能作为下一步执行的充分证据。目标完成必须引用新的证据，保存按钮仍存在不能单独证明保存已经完成。

失败处理遵循以下规则。

- 先重新观察，再决定是否重新规划
- 重新规划最多由策略明确限制次数
- 不确定结果禁止直接重放原动作
- `step_done` 只表示该步骤的目标已通过新证据确认
- 目标未满足时返回 `needs_replan`，不能把动作成功当作任务成功

### O-15 partial transcript 与任务级 generation

当前全双工语音已经有会话级 generation 和 barge-in，任务级 generation 也已贯穿 Agent 模型请求、MCP task、Dispatcher 检查点和最终回执。early transcript 已由全双工监听器传入 `VoiceSession.transcribe`，并复用同一段 PCM 的最终转写 future。partial 会驱动 `PartialPlanner`：只有显式配置 `SAY_PILOT_PARTIAL_PLANNER_*` 才调用独立 `ReadOnlyPlanningModel`，模型不接收工具、不会执行动作，结果只作为预备计划预览。新 partial、speech start / end、停止或 generation 变化会取消或丢弃旧预览；最终转写到达时清空，正式决策仍由完整转写后的 Agent 完成。`voice_auto_status` 公开当前 `partial_transcript` 与 `partial_plan`。STT future 绑定 session generation、worker generation 和 PCM，watchdog 超时后会废弃旧 worker 并重建执行器。

尚缺真实麦克风、回声抑制、停声延迟和预览时机的平台验收。测试已覆盖预览取消、generation 隔离、模型请求不携带工具、工具调用被丢弃、公开状态更新和最终转写清空。

用户开始说话时，系统可以取消正在等待的模型或动作任务，但需要保留合法的尾音和已经完成的句子。旧 generation 的 STT 结果、模型结果和动作回执都不能覆盖新任务。语音 decoder、worker drain 和 reset 需要 watchdog，避免旧音频重新进入新句子。

验收标准如下。

- partial transcript 不要求等到最终静音才开始可取消的规划
- 用户插话会让旧任务在最终提交闸门处失效
- 新任务可以继续使用同一会话，但必须拥有新 generation
- 已经发出的系统事件如实标记不可撤回
- 旧 worker、旧 PCM 和旧 transcript 不会进入新 generation

### O-16 独立目标核验与未知风险拒绝

Valen 的双脑设计可以作为高风险可选路径。规划器负责选择目标和动作，独立 reviewer 只看未标记的画面或语义快照，不接收规划器拟议的坐标。两者定位不一致时取消动作。

当前项目优先使用确定性核验。`verify_task` 强制服务端重新读取 AX/UIA 语义树；传入 checks 时只按确定性条件判定。没有 checks 时，`IndependentReviewer` 接收目标描述和去除规划器坐标、内部动作参数的观察快照，只有明确 `approve` 才通过。`SAY_PILOT_REVIEWER_BASE_URL`、`SAY_PILOT_REVIEWER_MODEL` 和可选 `SAY_PILOT_REVIEWER_API_KEY` / `SAY_PILOT_REVIEWER_TIMEOUT_S` 必须独立配置，不回退到执行模型；未配置、超时、异常、请求工具或输出 `unknown` 均按不通过处理。确定性 checks 失败时不会再用 reviewer 覆盖。

### O-17 tile frame delta、区域 OCR 与截图预算

`FrameDeltaCache` 已接入 `screenshot` 和 `_vision_tree`：固定 tile 网格的摘要缓存支持 TTL、最大帧数、字节预算和变化比例阈值，在 base 缺失、尺寸变化、scope 变化或变化过大时回退完整 base，且不保存原始图像。`ScreenshotBudget` 已按数量、字节和 TTL 淘汰旧截图，淘汰时同步删除 capture 和任务 evidence，避免返回不存在的文件或失效句柄。区域 OCR 通过 `OCRBackend` 注入，`get_ui_tree(region=...)` 在配置后端时优先返回局部 OCR 线索，低置信度、越界和失败结果会回退原观察路径；OCR 结果不生成可执行句柄。`IncrementalOCRCache` 已接入 `_ocr_capture`（`get_ui_tree(region=...)` 与视觉观察共用）：首帧或 frame delta 不可用时做整图 OCR；`unchanged` 帧直接复用上一帧 token 且不调用后端；`delta` 帧把变化 tile 合并为最多 `max_regions` 个区域并只识别这些区域，再把新 token 按区域替换合并回上一帧的图像像素坐标。尺寸 / 后端 / tile 大小 / TTL 变化、delta 不完整、变化区域数或面积超过阈值、token 触边、token 数量异常、区域越界或后端错误时回退整图 OCR；缓存只在进程内按 scope 保存，不保存截图或持久化正文。`task_status.diagnostics.ocr_cache` 公开缓存快照与最近失效原因。

实现要求如下。

- 维护带 scope、TTL、最大帧数和字节预算的 frame base
- 变化较大、尺寸变化、base 缺失或 delta 不合法时退回完整帧
- OCR 优先处理变化区域，裁剪触边、区域过大、框数异常或结果非法时退回全量 OCR
- 重新压缩必须从原始图片开始，禁止 JPEG 多次累积损失
- 图片预算只省略旧证据，不缩放破坏坐标几何
- 日志只记录 capture id、尺寸和摘要，不记录敏感图像内容

预算阈值应通过本项目真实平台的延迟和误差数据校准，不能直接采用仓库 README 中未经复测的数字。

### O-18 typed MCP 协议与本地传输加固

Anil-matcha/open-skydive、Freefall 和 ThinkFlow 都把任务状态与 MCP 控制面分开。当前 Python 工具可以继续保持名称兼容，同时为输入和输出增加明确 schema。

当前协议已经拒绝任务和 Agent 工具中的未知字段，并为任务返回 `task_id`、阶段、动作回执、失败原因和 `waiting_for`。MCP 直接提供 `confirm_action`，它生成绑定任务、epoch、窗口、目标、动作、TTL 和使用次数的票据。该工具有意不放进 Agent 模型工具 schema，模型只能报告需要确认，不能自行生成用户批准。

当前已有独立的 `validate_loopback_request` 纯函数，支持 loopback 客户端、Host、Origin、`Sec-Fetch-Site`、DNS 解析和代理转发头校验，WebSocket 握手要求 Origin，并拒绝 IPv4-mapped IPv6 客户端。MCP 支持 `--transport streamable-http` 与 `--transport websocket`，只允许绑定 `127.0.0.1` 或 `::1`，并通过 `LoopbackASGIMiddleware` 校验实际 ASGI 请求。`websocket_transport.py` 的 `WebSocketMCPApp` 在 `/mcp` 上接受带 `mcp` 子协议的 WebSocket 连接，每条连接拥有独立 MCP 会话并共享同一服务实例与任务运行时。

- 只允许 `localhost`、`127.0.0.1` 和 `::1`
- 检查 `Host`、`Origin` 和 `Sec-Fetch-Site`
- 防止 DNS rebinding、跨站 POST 和 WebSocket 劫持
- 图片路径拒绝 symlink traversal，data URL 限制大小
- 输出给模型前 scrub 本地路径、令牌、凭据和敏感字段

默认 transport 仍是 stdio；本地 HTTP / WebSocket 只在显式选择 `streamable-http` / `websocket` 时启用。

### O-19 Skydive 风格离线评测与攻击链测试

Freefall 的安全 gate parity、Anil-matcha/open-skydive 的协议测试、MiniSkydive 的 Skydive-Arena 和 ThinkFlow 的负例场景可以组合成当前项目的最小评测集。

评测任务至少包括以下类别。

- AX、UIA、CDP 和视觉四种通道的等价动作
- 旧句柄、旧截图、窗口切换、页面刷新和目标移动
- 焦点错误、只读字段、密码字段和多输入框键入
- 删除、发送、支付、提交、shell 和可能发送的 Return
- 用户插话、停止、暂停、新指令和恢复顺序
- 动作成功但目标未完成、结果不确定和需要重新规划
- MCP 未知字段、重复 action id、任务取消、连接断开和超时
- 本地 HTTP transport 的 Host、Origin、DNS rebinding 和 WebSocket 攻击链

每个任务同时记录成功率、安全拒绝率、误放行率、uncertain 处理率、重新规划次数、动作耗时、观察耗时和模型往返次数。当前已经有任务协议、证据账本、授权闸门和插话攻击链的离线单测，也有严格 schema、统一指标、11 个安全 / 异常场景和驱动真实 `TaskRuntime` 的 `ScenarioExecutor`。执行器会调用真实任务、授权和协议检查；未知平台动作必须注入 `action_backend`，不会默认伪造成成功。`evaluation/baseline.py` 支持固定设备测量结果的读取、写入和聚合，没有样本时保持 `unmeasured`。仓库已有 Samsung SM-S9280（Android 16）、MacBookPro14,1（macOS 14.8.9）与 Windows 10（Intel64 Family 6 Model 165 Stepping 3）三份真实固定设备报告（见 `docs/android-s9280-hardware-baseline.json`、`docs/macos-macbookpro14-1-hardware-baseline.json` 与 `docs/windows-hardware-baseline.json`）；仓库自报的延迟、成功率和 parity 数字只作为候选基线。

## 推荐实施顺序

1. 已完成：在 `types.py`、`task_runtime.py` 中增加任务状态、动作上下文、证据引用和 session epoch 类型，保持旧返回字段兼容
2. 已完成：在 `dispatcher.py`、任务运行时和语音流水线统一 generation / epoch 检查点；early / partial transcript、STT worker watchdog、worker 代际隔离和只读 partial 规划预览已接入
3. 已完成：在 `policy.py`、`dispatcher.py`、`mcp_server.py` 中落地三态授权、确认票据和危险动作账本；语音、停止、面板信号和 `InteractionMonitor` 检查点采样已接入暂停失效
4. 已完成：在 `task_runtime.py`、`observation.py`、`mcp_server.py` 中加入证据指纹、句柄账本和失效原因
5. 已完成：在 `mcp_server.py`、`agent/loop.py` 中接入 fresh observation、`check_steps`、结构化回执和幂等缓存
6. 已完成核心：危险动作因果防重和目标完成判断已接入桌面动作路径
7. 已完成实现：partial transcript、worker watchdog、旧结果丢弃和只读模型预览已接入语音链路；真实设备延迟仍待验收
8. 已完成实现：独立 target reviewer、frame delta 接线、可注入区域 OCR 和截图预算已接入；macOS Vision 真实 OCR 已验证区域识别、坐标映射与增量缓存，独立 reviewer 与 partial planner 的真实模型配置及其他平台阈值仍待验收
9. 已完成：协议、loopback 校验和只允许 loopback 的 Streamable HTTP 与 WebSocket transport 已接入
10. 已完成实现：离线 runner、严格 schema、11 个场景、真实 `TaskRuntime` 执行器和基线工具已建立；Samsung Android、macOS 与 Windows 真机基线已生成，模型往返仍待测量
11. 已完成核心：`quick` 与 Agent 模型循环已关联任务状态和动作 ID
12. 已完成实现：`TaskRuntime.diagnostics()` 与 `task_status` 运行诊断已接入，第三方许可证归属记录见「参考边界」；macOS、Android 与 Windows 真机冒烟已完成（Windows 合成输入已在 Windows 11 26100 真机走通，11/11 PASS）
13. 已完成实现：通过 ADB 适配器、`PhoneService` 和 13 个 `phone_*` 工具接入本地 Android 控制面（含 `AndroidSessionManager` 预算会话）；未并列注册 `skyphone`
14. 已完成实现：手机动作已绑定 `device_serial`、手机证据、确认票据、专用错误码、风险边界和审计字段
15. 已完成验收：MuMu 无线模拟器与 Samsung SM-S9280（Android 16）真机已覆盖连接、截图、确认票据、点击、滑动、输入、导航、白名单、动作后证据失效、断开重连、旋转、息屏 / 锁屏、输入法、未授权和动作 / 观察延迟基线；模型驱动的手机任务会话已在 Samsung 真机完成截图、启动应用、幂等重放、导航、状态与取消验收；验收范围不扩展到其他 Android 机型或系统版本

## 完成定义

一项优化只有同时满足以下条件才算完成。

- 现有 MCP 工具和公共返回字段保持兼容，除非明确记录迁移方案
- 失败、取消、不确定和等待用户决定都有稳定错误码或状态
- 关键副作用具备可追踪的 `task_id`、`action_id` 和审计记录
- 旧证据、旧 generation 和重复回执不会再次产生桌面副作用
- 手机动作始终绑定明确的 `device_serial`，不会复用桌面句柄或过期手机证据
- 多设备、断连、未授权、旋转和锁屏场景都有稳定状态或错误码
- 目标模块测试、全量测试和适用平台冒烟均有结果记录
- 文档同步更新实现状态、已知限制和未验证范围

## 参考边界

AirCue README 中的性能数字和“约 85% Skydive parity”等描述属于仓库自述，当前没有在本项目中独立复测。五个 Skydive 仓库 README 中的性能、成功率和评测数字同样只作为候选基线，不能直接写成 `say-pilot` 的实测结果。借鉴实现代码时，需要保留 MIT 或 Apache-2.0 的许可证、版权声明和适用的修改说明。本路线采用机制层经验，不复制其原生应用、Rust 核心、Electron/Tauri 壳、Android 桥或 WebRTC 产品壳。

其中 `Anil-matcha/open-skydive` 的 LICENSE 明确保留了 `walidboulanouar/freefall` 的原始版权声明。移植该仓库代码时必须同时保留 Freefall 和 Open Skydive 的归属信息。Apache-2.0 仓库当前浅克隆根目录未发现额外 `NOTICE` 文件，但接入具体依赖时仍需单独核对第三方许可证和资源归属。当前 `src/` 与依赖清单没有引入上述仓库的源代码或包，只在 `instant.py`、`voice/endpoint.py`、`voice/pipeline.py`、`voice/stt.py` 等注释中标注了思路来源；若后续移植代码或资源，需要在此补充仓库、提交、许可证、版权声明与修改说明。

本次研究的浅克隆路径和提交记录如下。

| 仓库 | 本地路径 | 提交 |
|---|---|---|
| `Anil-matcha/open-skydive` | `/tmp/skydive-family.IWd6O9/open-skydive` | `c8b7d2a9c463` |
| `MiG-NJU/MiniSkydive` | `/tmp/skydive-family.IWd6O9/miniskydive` | `3979e60fe35a` |
| `Valen-Team/open-skydive` | `/tmp/skydive-family.IWd6O9/valen-open-skydive` | `3f4dbd34aea5` |
| `ThinkFlowLab/openSkydive` | `/tmp/skydive-family.IWd6O9/thinkflow-openskydive` | `95acf678686a` |
| `walidboulanouar/freefall` | `/tmp/skydive-family.IWd6O9/freefall` | `a85dec96ac00` |

手机控制参考 [`qybaihe/skyphone`](https://github.com/qybaihe/skyphone)。本路线采用其公开的 Android 设备控制能力和 MCP 工具边界，不复制其 Rust 实现。接入前需要锁定版本、核对第三方许可证，并记录真实设备验收结果。
