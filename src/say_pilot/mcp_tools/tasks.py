"""显式任务生命周期与动作确认工具。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .sdk import MCPServer, tool

if TYPE_CHECKING:
    from ..mcp_server import SayPilot


def register(app: MCPServer, cu: SayPilot) -> None:
    @tool(app, read_only_hint=False, idempotent_hint=False)
    def begin_task(goal: str) -> dict:
        """开始一个显式任务。新任务会取消本会话旧任务并推进 epoch，使旧句柄失效。

        返回 task_id、generation 和 epoch。后续 act / quick / act_sequence 可传
        task_id 关联动作，再用 finish_task 表示动作链结束，用 verify_task 做独立复核。
        """
        return cu.begin_task(goal)

    @tool(app, read_only_hint=True, idempotent_hint=True)
    def task_status(task_id: str | None = None) -> dict:
        """查看任务状态、动作回执、证据摘要、当前 generation 与暂停来源。"""
        return cu.task_status(task_id)

    @tool(app, read_only_hint=False, idempotent_hint=True)
    def finish_task(task_id: str | None = None) -> dict:
        """结束动作链并返回 completed；它不等于目标已验证。

        uncertain 或等待用户决定的任务会被拒绝。只有 verify_task 通过新观察后才能进入
        verified。
        """
        return cu.finish_task(task_id)

    @tool(
        app,
        read_only_hint=False, idempotent_hint=False, open_world_hint=True,
    )
    def verify_task(task_id: str | None = None,
                    checks: list[dict] | None = None,
                    pid: int | None = None,
                    window_id: int | None = None,
                    max_nodes: int | None = None,
                    max_depth: int | None = None,
                    text_limit: int | None = None) -> dict:
        """服务端重新观察界面并验证目标；不能由调用方直接声明通过。

        checks 是确定性条件列表，未提供或任一条件不满足时任务进入 blocked：
          {"kind":"present","role":"Button","label":"已保存"}
          {"kind":"absent","label":"未保存"}
          {"kind":"value","role":"TextField","label":"名称","value":"报告"}
          {"kind":"count","role":"Row","min":1,"max":3}
        可用过滤字段为 role、label、label_contains、value、enabled、focused。
        截图、vision 或无法得到完整语义树时不会进入 verified。
        """
        return cu.verify_task(
            task_id, checks, pid, window_id, max_nodes, max_depth, text_limit,
        )

    @tool(app, read_only_hint=False, idempotent_hint=False)
    def stop_task(task_id: str | None = None, reason: str = "user_stop") -> dict:
        """取消任务并推进会话 epoch；旧任务回执不能再继续，已发送动作保持不可撤回。"""
        return cu.stop_task(task_id, reason)

    @tool(
        app,
        read_only_hint=False, idempotent_hint=False,
    )
    def confirm_action(element_id: str | None = None, action: str = "",
                       task_id: str | None = None, uses: int = 1,
                       ttl: float = 90.0, text: str | None = None,
                       pid: int | None = None, window_id: int | None = None) -> dict:
        """为同一任务、窗口和目标签发短期确认票据，模型不能自行生成票据。

        元素动作传 element_id 和 action。quick 动作传完全相同的 text，并可传 pid 或
        window_id。返回的 confirmation_id 只允许在原任务和原目标上使用有限次数。
        """
        return cu.confirm_action(
            element_id=element_id, action=action, task_id=task_id,
            uses=uses, ttl=ttl, text=text, pid=pid, window_id=window_id,
        )
