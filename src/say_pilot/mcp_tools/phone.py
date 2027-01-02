"""Android 设备、截图、会话与动作工具。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .sdk import Image, MCPServer, tool

if TYPE_CHECKING:
    from ..mcp_server import SayPilot


def register(app: MCPServer, cu: SayPilot) -> None:
    # Android 手机控制面：设备作用域、截图证据、用户确认、任务回执与审计。
    @tool(
        app,
        read_only_hint=True, idempotent_hint=True, open_world_hint=True,
    )
    def phone_list_devices() -> dict:
        """列出 ADB 可见的 Android 设备（serial、连接方式和授权状态）。

        多设备时每次手机操作都必须显式传 device_serial，不会自动选择默认设备。
        未授权、离线和设备不存在会返回不同的稳定错误码。
        """
        return cu.phone.list_devices()

    @tool(
        app,
        read_only_hint=True, idempotent_hint=False, open_world_hint=True,
    )
    def phone_screenshot(device_serial: str, session_id: str | None = None):
        """截取 Android 设备屏幕并返回 [图片, 证据元数据]。

        capture_id 绑定当前任务、epoch、设备状态、旋转、前台应用和 TTL。
        锁屏、屏幕关闭、FLAG_SECURE 或几乎全黑时拒绝建立证据。先 begin_task，
        截图后由用户明确确认，再执行 phone_tap / phone_swipe / phone_input_text。
        任何手机动作成功后旧截图证据立即失效，必须重新截图和确认。
        传入 session_id 时，截图同时成为该模型驱动会话的唯一新鲜证据；重启、
        新指令或动作之后都必须重新截图。
        """
        out = cu.phone.screenshot(device_serial, session_id=session_id)
        if not isinstance(out, dict) or "error" in out:
            return out
        public = {k: v for k, v in out.items() if k != "bytes"}
        return [Image(data=out["bytes"], format="png"), public]

    @tool(
        app,
        read_only_hint=False, destructive_hint=False, idempotent_hint=False,
        open_world_hint=True,
    )
    def phone_start_session(device_serial: str, instruction: str,
                            max_steps: int = 8, ttl_s: float = 300.0) -> dict:
        """为 Android 设备建立有预算的模型驱动会话。

        指令正文只计算长度和 sha256 摘要，不写入状态、审计或工具结果。会话绑定
        显式设备、任务、epoch 与 generation；每次动作仍需用户通过 phone_confirm
        签发票据。先开始会话，再用 phone_screenshot(session_id=...) 获取新鲜截图。
        """
        return cu.phone.start_session(
            device_serial, instruction, max_steps=max_steps, ttl_s=ttl_s,
        )

    @tool(
        app,
        read_only_hint=False, destructive_hint=False, idempotent_hint=False,
        open_world_hint=True,
    )
    def phone_send_instruction(session_id: str, instruction: str) -> dict:
        """向活动 Android 会话提交新的用户指令并推进 revision。

        新指令不会重置已消耗的步骤预算或延长 TTL，并立即让旧截图证据失效。
        uncertain 会话不能通过新指令恢复，必须先由用户显式取消或决定下一步。
        """
        return cu.phone.send_instruction(session_id, instruction)

    @tool(
        app,
        read_only_hint=True, idempotent_hint=True, open_world_hint=True,
    )
    def phone_session_status(session_id: str | None = None) -> dict:
        """查看当前或指定 Android 会话的状态、预算、TTL 与新鲜截图状态。

        不返回原始指令或截图像素。状态会同步任务取消、完成、epoch/generation
        变化、TTL 到期与 uncertain 结果。
        """
        return cu.phone.session_status(session_id)

    @tool(
        app,
        read_only_hint=False, destructive_hint=True, idempotent_hint=True,
        open_world_hint=True,
    )
    def phone_session_step(session_id: str, action_id: str, action: str,
                           capture_id: str | None = None,
                           x: int | None = None, y: int | None = None,
                           x2: int | None = None, y2: int | None = None,
                           duration_ms: int = 300, text: str | None = None,
                           nav: str | None = None, package: str | None = None,
                           confirmation_id: str | None = None) -> dict:
        """在 Android 会话内执行一个受预算约束的手机步骤。

        action 使用 phone_tap / phone_swipe / phone_input_text / phone_nav /
        phone_launch_app。执行前必须有同一会话的新鲜截图，且底层 phone_confirm
        票据仍绑定当前设备、任务、证据和全部参数。action_id 是稳定幂等键：相同
        参数重放原结果且不重复执行，换参数会报 IDEMPOTENCY_CONFLICT。
        """
        return cu.phone.session_step(
            session_id, action_id, action, capture_id=capture_id,
            x=x, y=y, x2=x2, y2=y2, duration_ms=duration_ms,
            text=text, nav=nav, package=package, confirmation_id=confirmation_id,
        )

    @tool(
        app,
        read_only_hint=False, destructive_hint=False, idempotent_hint=True,
        open_world_hint=True,
    )
    def phone_cancel_session(session_id: str) -> dict:
        """取消 Android 会话并使当前任务、截图证据和后续步骤失效。"""
        return cu.phone.cancel_session(session_id)

    @tool(
        app,
        read_only_hint=False, destructive_hint=False, idempotent_hint=False,
        open_world_hint=True,
    )
    def phone_confirm(device_serial: str, action: str, capture_id: str | None = None,
                      x: int | None = None, y: int | None = None,
                      x2: int | None = None, y2: int | None = None,
                      duration_ms: int = 300, package: str | None = None,
                      text: str | None = None, nav: str | None = None,
                      task_id: str | None = None, uses: int = 1,
                      ttl: float = 90.0) -> dict:
        """用户明确确认后，为一次 Android 动作签发短期、有限次数确认票据。

        模型不能自行调用或生成票据。action 必须是 phone_tap / phone_swipe /
        phone_input_text / phone_nav / phone_launch_app，并传入随后动作使用的完整参数：
        tap/swipe/input 传 capture_id（以及坐标、duration_ms 或 text）；nav 传
        nav=back|home|recents|notification；launch_app 传白名单内的 package。
        票据绑定当前任务、会话 epoch、设备、截图证据（或设备状态指纹）和全部参数；
        设备状态、前台应用、旋转或证据变化后票据不再匹配。
        """
        return cu.phone.confirm(
            device_serial, action, capture_id=capture_id, x=x, y=y, x2=x2, y2=y2,
            duration_ms=duration_ms, package=package, text=text, nav=nav,
            task_id=task_id, uses=uses, ttl=ttl,
        )

    @tool(
        app,
        read_only_hint=False, destructive_hint=True, idempotent_hint=False,
        open_world_hint=True,
    )
    def phone_tap(device_serial: str, capture_id: str, x: int, y: int,
                  task_id: str | None = None, action_id: str | None = None,
                  confirmation_id: str | None = None) -> dict:
        """点击 Android 截图上的像素坐标（左上角原点）。

        必须提供 phone_confirm 签发的 confirmation_id；没有票据会被拒绝。
        坐标越界、截图过期或设备状态变化都会被拒绝，成功后旧截图证据立即失效。
        同一 action_id 在同一设备、截图和参数上重放原回执，不会重复点击。
        """
        return cu.phone.tap(
            device_serial, capture_id, x, y, task_id=task_id,
            action_id=action_id, confirmation_id=confirmation_id,
        )

    @tool(
        app,
        read_only_hint=False, destructive_hint=True, idempotent_hint=False,
        open_world_hint=True,
    )
    def phone_swipe(device_serial: str, capture_id: str, x: int, y: int,
                    x2: int, y2: int, duration_ms: int = 300,
                    task_id: str | None = None, action_id: str | None = None,
                    confirmation_id: str | None = None) -> dict:
        """在 Android 截图上从 (x, y) 滑到 (x2, y2)，duration_ms 范围 1..10000。

        必须提供 phone_confirm 签发的 confirmation_id，票据绑定截图、两端坐标和时长。
        起点或终点越界、截图过期或设备状态变化都会拒绝；成功后旧截图证据失效。
        """
        return cu.phone.swipe(
            device_serial, capture_id, x, y, x2, y2, duration_ms,
            task_id=task_id, action_id=action_id, confirmation_id=confirmation_id,
        )

    @tool(
        app,
        read_only_hint=False, destructive_hint=True, idempotent_hint=False,
        open_world_hint=True,
    )
    def phone_input_text(device_serial: str, capture_id: str, text: str,
                         task_id: str | None = None, action_id: str | None = None,
                         confirmation_id: str | None = None) -> dict:
        """向 Android 当前焦点输入文本，必须提供 phone_confirm 签发的 confirmation_id。

        当前 ADB 后端只支持可打印 ASCII（最多 500 字符），拒绝换行、控制字符和非 ASCII。
        文本不写入审计或回执正文，只返回长度与 sha256 摘要。成功后旧截图证据失效。
        """
        return cu.phone.input_text(
            device_serial, capture_id, text, task_id=task_id,
            action_id=action_id, confirmation_id=confirmation_id,
        )

    @tool(
        app,
        read_only_hint=False, destructive_hint=True, idempotent_hint=False,
        open_world_hint=True,
    )
    def phone_nav(device_serial: str, nav: str,
                  task_id: str | None = None, action_id: str | None = None,
                  confirmation_id: str | None = None) -> dict:
        """执行 Android 系统导航：back / home / recents / notification。

        必须提供 phone_confirm(action="phone_nav", nav=...) 签发的 confirmation_id。
        票据绑定确认时的设备状态指纹；锁屏、息屏、旋转或前台应用变化后拒绝执行。
        """
        return cu.phone.nav(
            device_serial, nav, task_id=task_id, action_id=action_id,
            confirmation_id=confirmation_id,
        )

    @tool(
        app,
        read_only_hint=False, destructive_hint=True, idempotent_hint=False,
        open_world_hint=True,
    )
    def phone_launch_app(device_serial: str, package: str,
                         task_id: str | None = None, action_id: str | None = None,
                         confirmation_id: str | None = None) -> dict:
        """启动 Android 应用，必须提供 phone_confirm 签发的 confirmation_id。

        package 必须通过 SAY_PILOT_ANDROID_ALLOWED_PACKAGES 配置的白名单；
        未配置白名单时所有应用启动都会被拒绝。票据绑定确认时的设备状态指纹。
        """
        return cu.phone.launch_app(
            device_serial, package, task_id=task_id, action_id=action_id,
            confirmation_id=confirmation_id,
        )
