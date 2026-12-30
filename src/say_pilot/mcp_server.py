"""MCP 工具面。

工具集刻意保持精简：list_windows / get_ui_tree / act / screenshot / permissions / register_points / open_target。
复杂能力通过参数暴露，而不是堆工具数量。

视觉兜底的定位：宿主 agent 的模型本身就是多模态的，所以本服务不内建 OCR——
它把截图直接作为图像内容返回，由模型看图给出坐标，再用 register_points 登记。
这样对任何「自绘 / 无无障碍 / 纯图标」的界面都能工作，不依赖额外的识别服务。
"""

from __future__ import annotations

import os
import math
import re
import subprocess
import argparse
import inspect
import json
import threading
import time
from functools import wraps
from pathlib import Path
from typing import Any

from . import audit, instant, paths, permissions, platform as plat, policy, screens, task_runtime, windows as win_mod
from . import query as tree_query
from .ax import observer as ax_observer
from .android import PhoneService
from .dispatcher import Dispatcher
from .interaction import InteractionMonitor, sample_input_serial
from .observation import ObservationCache, ObservationHistory, compact_tree, image_tokens
from .resolver import Resolver, refresh_ax, refresh_uia
from .types import Action, ActionResult, SayPilotError, ErrorCode, Rect, Role, Target, WindowInfo
from .uia import observer as uia_observer
from .vision import capture as vision_capture
from .vision import cdp
from .vision import coords
from .vision import multimodal
from .vision import snapshot as vision_snapshot
from .vision.budget import ScreenshotBudget
from .vision.frame_delta import FrameDeltaCache, FrameDeltaError
from .vision.ocr import IncrementalOCRCache
from .vision.reviewer import independent_reviewer_from_env
from .transport_security import LoopbackASGIMiddleware
from .websocket_transport import WebSocketMCPApp
from .voice import barge_in

_DEFAULT_OUT_DIR_NAME = "shots"


def _task_state_path() -> Path | None:
    raw = os.environ.get("SAY_PILOT_STATE_FILE")
    if raw is None:
        return paths.home() / "task-state.json"
    value = raw.strip()
    if not value or value.casefold() in {"0", "off", "false", "none"}:
        return None
    return Path(value).expanduser()


def _default_out_dir() -> Path:
    return paths.home() / _DEFAULT_OUT_DIR_NAME

#: 元素句柄的有效期。与 ``Resolver`` 的 TTL 保持一致：`e*`/`v*` 由 resolver 判过期，
#: `c*` 走另外一条路（DOM 句柄不走 resolver），必须在这里单独判——否则
#: ``register_points`` 对外承诺的「30 秒过期」对 CDP 就是空话，
#: 而 `_cdp_refs` 会随每次取树无限增长。
ID_TTL_SEC = 30.0

#: 一次 act_sequence 最多接受的步数。批量是为了省往返，不是为了把整个任务清单
#: 一把梭：超过这个量说明调用方该先观察再决定下一步，而不是提前写死长剧本。
MAX_SEQUENCE_STEPS = 50

#: CDP 通道支持的动作。必须在**解析页面/建连之前**校验：
#: 早期版本把未知动作的报错放在链末尾，``act('c0','drag')`` 会先去
#: ``list_targets`` 连一次浏览器，连不上时调用方收到的是「端口上没有页面」，
#: 而真正的原因是「CDP 不支持 drag」——一个纯参数错误被报成了环境故障。
_CDP_ACTIONS: frozenset[str] = frozenset(
    {"press", "click", "focus", "right_click", "double_click", "scroll", "drag", "type_text"}
)

#: CDP 不支持的动作 → 为什么。``middle_click`` / ``triple_click`` 只在坐标通道
#: 有实现：DOM 侧要派发 ``auxclick`` / 三次带 ``detail`` 的 click，与浏览器的
#: 原生中键行为（新标签页打开）并不一致，报一个「看起来支持」的动作名只会
#: 让调用方以为已经用它打开过链接。错误文案里必须把这个边界说清楚。
_CDP_UNSUPPORTED_HINT = (
    "可用：press / click / focus / right_click / double_click / scroll / drag / type_text；"
    "middle_click 与 triple_click 只在坐标通道实现（DOM 派发不出浏览器的原生中键/三击语义），"
    "需要时改传 window_id 用坐标注入；c* 上的 drag 终点使用页面 client/CSS 视口坐标"
)

#: 采集时分配的 ID 形态：e*（AX / UIA）/ v*（视觉登记）/ c*（CDP）。
#: 用它区分「参数没给全」和「快照过期」——两者都表现为查不到，但修法完全不同。
_ID_PATTERN = re.compile(r"^[evc]\d+$")

#: 降级来源通道在人读文案里的名字。写成短名而不是「AX 语义通道」：
#: 它要拼进「{X} 与视觉通道都不可用」，长名会把句子拗口化。
_CHANNEL_LABEL = {"ax": "AX", "uia": "UIA"}


def _looks_like_id(element_id: str) -> bool:
    return bool(_ID_PATTERN.match(element_id))


_CHECK_FILTERS = {"role", "label", "label_contains", "value", "enabled", "focused"}
_SEQUENCE_STEP_FIELDS = {
    "element_id", "action", "value", "text", "pid", "window_id", "role", "label",
    "verify", "quiet", "allow_risky", "action_id", "confirmation_id", "checks", "check", "query",
    "max_nodes", "max_depth", "text_limit",
}


def _validate_sequence_steps(steps: list[dict[str, Any]]) -> None:
    if not isinstance(steps, list):
        raise SayPilotError(ErrorCode.UNRESOLVABLE, "steps 必须是对象列表")
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            raise SayPilotError(ErrorCode.UNRESOLVABLE, f"第 {index} 步必须是对象")
        unknown = sorted(set(step) - _SEQUENCE_STEP_FIELDS)
        if unknown:
            raise SayPilotError(
                ErrorCode.UNRESOLVABLE,
                f"第 {index} 步包含未知字段：{', '.join(unknown)}",
                "使用 element_id、action、value、text、pid、window_id、role、label、checks",
            )


def _normalize_task_checks(checks: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if checks is None:
        return []
    if not isinstance(checks, list):
        raise SayPilotError(ErrorCode.UNRESOLVABLE, "checks 必须是条件对象列表")
    normalized: list[dict[str, Any]] = []
    for index, raw in enumerate(checks):
        if not isinstance(raw, dict):
            raise SayPilotError(ErrorCode.UNRESOLVABLE, f"第 {index} 个验证条件必须是对象")
        kind = raw.get("kind", "present")
        if kind not in ("present", "absent", "count", "value"):
            raise SayPilotError(
                ErrorCode.UNRESOLVABLE, f"未知验证条件 kind={kind!r}",
                "可用 present / absent / count / value",
            )
        allowed = _CHECK_FILTERS | {"kind"} | ({"min", "max"} if kind == "count" else set())
        unknown = sorted(set(raw) - allowed)
        if unknown:
            raise SayPilotError(
                ErrorCode.UNRESOLVABLE, f"验证条件包含未知字段：{', '.join(unknown)}",
            )
        filters: dict[str, Any] = {}
        for key in _CHECK_FILTERS:
            if key not in raw:
                continue
            value = raw[key]
            if key in ("enabled", "focused"):
                if not isinstance(value, bool):
                    raise SayPilotError(ErrorCode.UNRESOLVABLE, f"验证条件 {key} 必须是布尔值")
            elif not isinstance(value, str):
                raise SayPilotError(ErrorCode.UNRESOLVABLE, f"验证条件 {key} 必须是字符串")
            elif key == "label_contains" and not value:
                raise SayPilotError(ErrorCode.UNRESOLVABLE, "label_contains 不能为空")
            filters[key] = value
        if kind in ("present", "absent") and not filters:
            raise SayPilotError(
                ErrorCode.UNRESOLVABLE, f"{kind} 条件至少要限定 role、label 或 value",
            )
        if kind == "value" and "value" not in filters:
            raise SayPilotError(ErrorCode.UNRESOLVABLE, "value 条件必须提供期望的 value")
        item: dict[str, Any] = {"kind": kind, "filters": filters}
        if kind == "count":
            for bound in ("min", "max"):
                if bound in raw:
                    value = raw[bound]
                    if type(value) is not int or value < 0:
                        raise SayPilotError(
                            ErrorCode.UNRESOLVABLE, f"count 的 {bound} 必须是非负整数",
                        )
                    item[bound] = value
            if "min" not in item and "max" not in item:
                raise SayPilotError(ErrorCode.UNRESOLVABLE, "count 条件至少提供 min 或 max")
            if ("min" in item and "max" in item and item["min"] > item["max"]):
                raise SayPilotError(ErrorCode.UNRESOLVABLE, "count 条件 min 不能大于 max")
        normalized.append(item)
    return normalized


def _walk_ui_nodes(roots: list[Any]):
    for node in roots:
        if not isinstance(node, dict):
            continue
        yield node
        yield from _walk_ui_nodes(node.get("children") or [])


def _node_matches_check(node: dict[str, Any], filters: dict[str, Any]) -> bool:
    role = filters.get("role")
    if role is not None and str(node.get("role", "")).casefold() != role.casefold():
        return False
    label = filters.get("label")
    if label is not None and str(node.get("label", "")) != label:
        return False
    contains = filters.get("label_contains")
    if contains is not None and contains.casefold() not in str(node.get("label", "")).casefold():
        return False
    if "value" in filters:
        if node.get("password") or node.get("value") is None:
            return False
        if str(node.get("value")) != filters["value"]:
            return False
    if "enabled" in filters and bool(node.get("enabled", True)) is not filters["enabled"]:
        return False
    if "focused" in filters and bool(node.get("focused", False)) is not filters["focused"]:
        return False
    return True


def _evaluate_task_checks(
    roots: list[Any], checks: list[dict[str, Any]],
) -> tuple[bool, list[dict[str, Any]]]:
    nodes = list(_walk_ui_nodes(roots))
    results: list[dict[str, Any]] = []
    for check in checks:
        filters = check["filters"]
        matched = [node for node in nodes if _node_matches_check(node, filters)]
        kind = check["kind"]
        if kind == "present" or kind == "value":
            ok = bool(matched)
        elif kind == "absent":
            ok = not matched
        else:
            ok = (("min" not in check or len(matched) >= check["min"])
                  and ("max" not in check or len(matched) <= check["max"]))
        public: dict[str, Any] = {
            "kind": kind, "ok": ok, "matched": len(matched),
            "sample_ids": [node.get("id") for node in matched[:3] if node.get("id")],
        }
        for key in ("role", "label", "label_contains", "enabled", "focused"):
            if key in filters:
                public[key] = filters[key]
        if "value" in filters:
            public["value_filtered"] = True
        for key in ("min", "max"):
            if key in check:
                public[key] = check[key]
        results.append(public)
    return bool(results) and all(item["ok"] for item in results), results


def _review_nodes(nodes: list[Any], *, budget: list[int], depth: int = 0) -> list[dict[str, Any]]:
    """只保留未标记的可见语义；不传编号、坐标、动作列表或密码值。"""
    if depth > 12 or budget[0] <= 0:
        return []
    result: list[dict[str, Any]] = []
    for node in nodes:
        if budget[0] <= 0 or not isinstance(node, dict):
            break
        budget[0] -= 1
        item: dict[str, Any] = {
            "role": str(node.get("role") or ""),
            "label": str(node.get("label") or "")[:300],
        }
        if node.get("password"):
            item["password"] = True
        elif node.get("value") is not None:
            item["value"] = str(node.get("value"))[:300]
        if node.get("enabled") is False:
            item["enabled"] = False
        if node.get("focused"):
            item["focused"] = True
        children = node.get("children")
        if isinstance(children, list) and children:
            item["children"] = _review_nodes(children, budget=budget, depth=depth + 1)
        result.append(item)
    return result


def _review_observation(data: dict[str, Any]) -> dict[str, Any]:
    observation: dict[str, Any] = {
        "channel": str(data.get("channel") or ""),
        "node_count": int(data.get("node_count") or 0),
        "truncated": bool(data.get("truncated")),
        "nodes": _review_nodes(data.get("roots") or [], budget=[250]),
    }
    window_id = data.get("window_id")
    if isinstance(window_id, int):
        try:
            window = win_mod.get_window(window_id)
            observation["window"] = {
                "app": str(getattr(window, "app", ""))[:120],
                "title": str(getattr(window, "title", ""))[:160],
            }
        except Exception:  # noqa: BLE001 - 窗口摘要缺失不影响只读观察
            pass
    return observation


def _apply_query(result: dict[str, Any], roots: list, expr: str, area: Rect | None = None) -> dict[str, Any]:
    """把 ``query`` 结果写回工具返回值。

    ``node_count`` 保留采集时的**全量**值：它是判断「这棵树有多大」的唯一依据，
    被查询改成命中数后调用方就再也不知道自己省下了多少。实际输出量看
    ``query.returned``。
    """
    limit = tree_query.MAX_QUERY_MATCHES if expr else result["node_count"]
    qres = tree_query.filter_tree(roots, expr, limit=limit, area=area)
    result["roots"] = [n.to_dict() for n in qres.roots]
    if not expr:
        result["in_region"] = qres.matched
        return result
    result["query"] = {"expr": expr, **qres.to_dict()}
    if qres.matched == 0:
        result["query"]["note"] = (
            "没有节点命中；query 是大小写无关的子串匹配，"
            "支持 role=button / label=保存 这类字段限定。确认无结果时去掉 query 拿全量树。"
        )
    return result


#: macOS ``wait_change`` 默认订阅的通知。刻意不含 ``AXValueChanged``——它在滚动
#: 和动画期间会连续触发，"等到第一次变化"会立刻返回，失去等待的意义。
#: Windows 使用 ``uia_observer.NOTIFICATIONS`` 对应的一组 UIA 事件。
_WAIT_NOTIFICATIONS = (
    "AXTitleChanged",
    "AXWindowResized",
    "AXWindowMoved",
    "AXUIElementDestroyed",
    "AXLayoutChanged",
    "AXFocusedUIElementChanged",
)


def _voice_task(fn):
    """在等待串行锁之前记录代号，排队的旧动作也必须失效。"""
    @wraps(fn)
    def call(self, *args, **kwargs):
        with barge_in.task(self.session_key):
            return fn(self, *args, **kwargs)
    return call


def _serialized(fn):
    """保证同一服务内取树、绑定编号、动作及失效不会交错。"""
    @wraps(fn)
    def call(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)
    return call


def _record_observation_call(fn):
    """保留原工具签名，并在所有返回路径上登记一次观察元数据。"""
    signature = inspect.signature(fn)

    @wraps(fn)
    def call(self, *args, **kwargs):
        out = fn(self, *args, **kwargs)
        try:
            bound = signature.bind_partial(self, *args, **kwargs)
            query = bound.arguments.get("query")
            values = dict(bound.arguments)
        except TypeError:
            query, values = None, {}
        self._record_observed_result(out, query=query, arguments=values)
        return out

    return call


class SayPilot:
    """MCP 工具的宿主对象，持有 resolver 与 dispatcher 状态。"""

    def __init__(
        self,
        screenshot_dir: Path | None = None,
        *,
        session_key: str | None = None,
    ) -> None:
        #: 显式传入的会话 key（测试/调试）；为空时按每次请求的 threadId 动态派生。
        self._session_key = session_key
        self._lock = threading.RLock()
        self._ax_cache = ax_observer.SnapshotCache()
        self._history = ObservationHistory()
        self._observation_cache = ObservationCache()
        self._captures: dict[str, tuple[float, str | None, vision_capture.Capture]] = {}
        self._capture_sessions: dict[str, str] = {}
        self._capture_seq = 0
        self._screenshot_budget = ScreenshotBudget(ttl_seconds=ID_TTL_SEC)
        self._frame_deltas = FrameDeltaCache("desktop")
        self._ocr_cache = IncrementalOCRCache()
        self.ocr_backend = None
        self.reviewer = independent_reviewer_from_env()
        self.resolver = Resolver(session_ids=True)
        self.dispatcher = Dispatcher(self.resolver)
        self.task_runtime = task_runtime.TaskRuntime(state_path=_task_state_path())
        self.interaction_monitor = InteractionMonitor(
            self.task_runtime,
            lambda: self._session_token(),
            input_serial=sample_input_serial,
        )
        self.task_runtime.interaction_probe = self.interaction_monitor.observe
        self.phone = PhoneService(self.task_runtime, self._session_token)
        # 每次构造时重新解析：导入期算成常量会让 ``SAY_PILOT_HOME`` 改了也不生效。
        self.screenshot_dir = screenshot_dir or _default_out_dir()
        #: element_id → (pid, window_id)。多窗口应用必须精确绑定窗口：
        #: 只凭 e* 也能定位窗口，所以同一实例跨窗口不复用编号。
        #: 值里的时间戳用于按 TTL 清理，避免长时间运行后只增不减。
        self._id_scope: dict[str, tuple[tuple[int, int | None], float]] = {}
        #: 句柄首次分配时的会话。账本按 session 隔离，这张表负责在查账前
        #: 拦住“另一个会话拿着本进程里的旧编号”的跨会话使用。
        self._handle_sessions: dict[str, str] = {}
        #: 视觉节点的自增序号。与 AX 的 e* 分开，避免模型把两种 ID 混用
        self._vision_seq = 0
        #: CDP 节点的自增序号。同理独立编号，前缀 c*，一眼能看出通道
        self._cdp_seq = 0
        #: element_id → CDP 句柄 {port, backend_node_id}。act 时用它走 DOM 层动作
        self._cdp_refs: dict[str, dict[str, Any]] = {}
        #: 最近一次 UIA 采集失败的原因。只用于填 ``degraded_reason``：
        #: 让「UIA 不可用」不是凭空出现，错了什么、错在哪一步都能看到。
        self._uia_reason: str | None = None
        #: 最近一次 CDP 认领失败的原因。同理，只用于诊断。
        #: 浏览器没开调试端口是常态，所以它不影响返回值，只解释「为什么没走 CDP」。
        self._cdp_reason: str | None = None
        #: 语音/文本快命令上一次成功的滚动（monotonic 时间, "down:3" 形式），
        #: 供「再来一次 / 多一点」在 15 秒内复用。
        self._last_quick_scroll: tuple[float, str] | None = None
        #: 悬浮语音窗事件队列的读取位置；每个 MCP server 各自维护游标。
        self._voice_inbox_cursors: dict[str | None, tuple[str, int]] = {}
        self._voice_inbox_lock = threading.Lock()

    @property
    def session_key(self) -> str | None:
        """当前请求的会话 key：显式覆盖 > 请求 threadId 派生 > 环境变量派生。

        三者都没有时返回 None（对应无后缀的默认状态/队列文件，兼容 CLI 用法）。
        """
        if self._session_key is not None:
            return self._session_key
        from .voice import session as voice_session

        thread = voice_session.current_thread_id()
        if thread:
            return voice_session.session_key_for(thread)
        for name in ("CODEX_THREAD_ID", "CODEX_SESSION_ID"):
            value = os.environ.get(name, "").strip()
            if value:
                return voice_session.session_key_for(value)
        return None

    def _session_token(self) -> str:
        return str(self.session_key or barge_in.DEFAULT_SESSION_KEY)

    @staticmethod
    def _safe_window_bounds(pid: int, window_id: int | None) -> dict[str, float] | None:
        if window_id is None:
            return None
        try:
            window = win_mod.get_window(window_id)
        except (SayPilotError, OSError):
            return None
        if window.pid != pid:
            return None
        return window.bounds.to_dict()

    def voice_thread_id(self) -> str | None:
        """当前请求所属的宿主会话 id（Codex threadId 或环境变量兜底）。"""
        from .voice import session as voice_session

        thread = voice_session.current_thread_id()
        if thread:
            return thread
        for name in ("CODEX_THREAD_ID", "CODEX_SESSION_ID"):
            value = os.environ.get(name, "").strip()
            if value:
                return value
        return None

    def _bind(self, scope: tuple[int, int | None], snap) -> None:
        """把本次采集产生的 element_id 绑定到作用域，供 act 反查 pid/window。"""
        self._prune_ids()
        sid = self._session_token()
        pid, window_id = scope
        self.task_runtime.invalidate_scope(
            sid, pid, window_id, ("e",), reason="snapshot_refreshed",
        )
        bounds = self._safe_window_bounds(pid, window_id)
        evidence = self.task_runtime.record_observation(
            sid, kind="ui_snapshot", pid=pid, window_id=window_id,
            fingerprint=task_runtime.TaskRuntime.fingerprint(
                snap.to_dict(include_roots=True)
            ),
            metadata={
                "channel": str(getattr(snap, "channel", "")),
                "node_count": int(getattr(snap, "node_count", 0) or 0),
                "truncated": bool(getattr(snap, "truncated", False)),
                "window_bounds": bounds,
            },
            ttl=ID_TTL_SEC,
        )

        now = time.time()
        for eid, (bound, _) in list(self._id_scope.items()):
            if bound == scope and eid.startswith("e"):
                del self._id_scope[eid]

        handle_specs: list[dict[str, Any]] = []

        def walk(nodes) -> None:
            for n in nodes:
                self._id_scope[n.element_id] = (scope, now)
                self._handle_sessions[n.element_id] = sid
                handle_specs.append({
                    "handle_id": n.element_id,
                    "pid": pid,
                    "window_id": window_id,
                    "channel": str(getattr(snap, "channel", "")),
                    "target_identity": task_runtime.TaskRuntime.fingerprint(
                        (str(n.role), n.label)
                    ),
                    "evidence_id": evidence.evidence_id,
                    "ttl": ID_TTL_SEC,
                    "metadata": {
                        "window_bounds": bounds,
                        "role": str(n.role),
                        "label": n.label[:120],
                    },
                })
                walk(n.children)

        walk(snap.roots)
        if handle_specs:
            self.task_runtime.bind_handles(sid, handle_specs)
        else:
            self.task_runtime.persist()

    def _prune_ids(self) -> None:
        """按 TTL 清理两张句柄表。

        不清理的后果不只是内存：`c*` 的 backendNodeId 属于某个旧快照，
        页面重渲染后它指向的节点可能已经不存在，拿着它去点会命中错误的元素
        或者干脆静默失败——而调用方以为操作的是它看到的那棵树。
        """
        cutoff = time.time() - ID_TTL_SEC
        for eid, (_, ts) in list(self._id_scope.items()):
            if ts < cutoff:
                del self._id_scope[eid]
                self._handle_sessions.pop(eid, None)
        for eid, ref in list(self._cdp_refs.items()):
            if ref.get("created_at", 0.0) < cutoff:
                del self._cdp_refs[eid]
                self._handle_sessions.pop(eid, None)
        self.resolver.prune_stale()

    def _infer_scope(self, pid: int, window_id: int | None) -> tuple[int, int | None]:
        """按窗口采集时，同一应用的其他窗口不应互相看到对方的 ID。

        如果调用方只给了 window_id（常见情形），pid 从窗口反查即可；
        只给了 pid 时沿用全树作用域，并附上 guidance 提示。
        """
        return (pid, window_id)

    # -- 只读 ---------------------------------------------------------------

    def permissions(self) -> dict[str, Any]:
        state = permissions.inspect()
        return {**state.to_dict(), "ok": state.ok}

    def list_windows(self, include_offscreen: bool = False) -> list[dict[str, Any]]:
        return [w.to_dict() for w in win_mod.list_windows(include_offscreen)]

    def open_target(self, target: str, app: str | None = None) -> dict[str, Any]:
        value = str(target or "").strip()
        if not value:
            raise SayPilotError(
                ErrorCode.INTERNAL, "target 不能为空", hint="传应用名、应用路径或 URL",
            )
        chosen = str(app or "").strip()
        if plat.MACOS:
            if chosen:
                command = ["/usr/bin/open", "-a", chosen, value]
            elif re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", value) or Path(value).expanduser().exists():
                command = ["/usr/bin/open", value]
            else:
                command = ["/usr/bin/open", "-a", value]
        elif plat.WINDOWS:
            command = ["cmd", "/c", "start", ""]
            if chosen:
                command.append(chosen)
            command.append(value)
        else:
            raise SayPilotError(ErrorCode.PLATFORM_UNSUPPORTED, "当前平台不支持打开应用或 URL")
        try:
            proc = subprocess.run(command, capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.SubprocessError) as exc:
            raise SayPilotError(ErrorCode.INTERNAL, f"打开失败：{exc}")
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise SayPilotError(
                ErrorCode.INTERNAL,
                f"打开失败：{detail or '系统命令返回错误'}",
                hint="检查应用名或路径是否正确",
            )
        return {"ok": True, "target": value, "app": chosen or None}

    def _record_observed_result(
        self,
        out: Any,
        *,
        query: str | None = None,
        arguments: dict[str, Any] | None = None,
    ) -> None:
        """登记已返回观察的版本；只记结构元数据，不留下正文、路径或句柄。"""
        if not isinstance(out, dict) or out.get("cached"):
            return
        channel = out.get("channel")
        if not channel:
            return
        values = arguments or {}
        frame_delta = out.get("frame_delta")
        if not isinstance(frame_delta, dict):
            frame_delta = {}
        capture = out.get("capture")
        capture_meta: dict[str, Any] = {}
        if isinstance(capture, dict):
            capture_meta = {
                key: capture[key]
                for key in ("capture_id", "pixel_size", "bounds", "scale", "max_dimension")
                if key in capture
            }
        ocr = out.get("ocr") if isinstance(out.get("ocr"), dict) else None
        if channel == "vision_ocr":
            ocr = out
        ocr_meta: dict[str, Any] = {}
        if ocr is not None:
            ocr_meta = {
                "mode": ocr.get("mode"),
                "reason": ocr.get("reason"),
                "ocr_calls": int(ocr.get("ocr_calls", 0) or 0),
                "reused_tokens": int(ocr.get("reused_tokens", 0) or 0),
                "tokens": len(ocr.get("tokens") or ()),
                "regions": len(ocr.get("regions") or ()),
                "available": bool(ocr.get("available")),
            }
        metadata: dict[str, Any] = {
            "query_applied": bool(query),
            "max_nodes": values.get("max_nodes"),
            "max_depth": values.get("max_depth"),
            "text_limit": values.get("text_limit"),
            "degraded_from": out.get("degraded_from"),
            "degraded_reason": out.get("degraded_reason"),
            "frame_delta": {
                "mode": frame_delta.get("mode"),
                "reason": frame_delta.get("reason"),
                "frame_id": frame_delta.get("frame_id"),
                "changed_tiles": len(frame_delta.get("changed_tiles") or ()),
            },
            "capture": capture_meta,
            "ocr": ocr_meta,
        }
        node_count = int(out.get("node_count") or 0)
        if channel == "vision_ocr" and not node_count:
            node_count = len(out.get("tokens") or ())
        tree_version = str(
            out.get("snapshot_id") or out.get("version")
            or frame_delta.get("frame_id") or out.get("capture_id") or ""
        )
        self._observation_cache.record(
            session=self._session_token(),
            channel=str(channel),
            pid=out.get("pid"), window_id=out.get("window_id"),
            query=query, tree_version=tree_version,
            node_count=node_count, truncated=bool(out.get("truncated")),
            metadata=metadata, ttl_seconds=ID_TTL_SEC,
        )

    def _invalidate_observation(self, reason: str = "action") -> None:
        self._ax_cache.invalidate()
        self._history.invalidate(reason)
        self._observation_cache.invalidate(reason)
        self._ocr_cache.invalidate(reason)
        self._captures.clear()

    @_voice_task
    def wait_change(
        self,
        pid: int | None = None,
        window_id: int | None = None,
        timeout: float = 2.0,
        notifications: list[str] | None = None,
    ) -> dict[str, Any]:
        """等界面变完再继续，替代固定 sleep。

        macOS 用 AXObserver，Windows 用 UIA 事件处理器；事件只在**订阅的那个
        进程**里排队。调用方常见的顺序是 ``act(...)`` → ``wait_change(...)`` →
        ``get_ui_tree(...)``，中间那次等待决定了重读时能不能看到新状态。

        默认只订阅名称、尺寸、位置、子树与焦点变化，不订阅值变化：后者在滚动、
        动画、光标闪烁时会疯狂触发，导致"等到第一次变化"提前返回。Windows 只传
        pid 时会自动选该进程最靠前的可见窗口作为 UIA 订阅根。
        """
        barge_in.check()
        if pid is None and window_id is None:
            raise SayPilotError(
                ErrorCode.UNRESOLVABLE,
                "必须提供 pid 或 window_id",
                "先调用 list_windows 拿到窗口 ID",
            )
        if plat.WINDOWS:
            if window_id is not None:
                win = win_mod.get_window(window_id)
                if pid is not None and int(pid) != int(win.pid):
                    raise SayPilotError(
                        ErrorCode.UNRESOLVABLE,
                        f"pid {pid} 与窗口 {window_id} 不属于同一进程",
                        "UIA 事件以窗口为订阅根；只传 window_id，或传与窗口一致的 pid",
                    )
            else:
                win = win_mod.resolve_window(pid=pid)
            names = tuple(notifications) if notifications else uia_observer.NOTIFICATIONS
            result = uia_observer.wait_change(
                win.window_id,
                pid=win.pid,
                timeout=timeout,
                notifications=names,
                abort_check=barge_in.cancelled,
            )
        else:
            if pid is None:
                pid = win_mod.get_window(window_id).pid
            names = tuple(notifications) if notifications else _WAIT_NOTIFICATIONS
            result = ax_observer.wait_change(
                pid, timeout=timeout, notifications=names,
                abort_check=barge_in.cancelled,
            )
        barge_in.check()
        if result.get("changes"):
            with self._lock:
                self._invalidate_observation("notification")
        return result

    @_serialized
    @_record_observation_call
    def get_ui_tree(
        self,
        pid: int | None = None,
        window_id: int | None = None,
        force_vision: bool = False,
        max_dimension: int | None = None,
        query: str | None = None,
        max_nodes: int | None = None,
        max_depth: int | None = None,
        text_limit: int | None = None,
        *,
        auto_vision: bool = True,
        refresh: bool | None = None,
        region: list[int] | None = None,
    ) -> dict[str, Any]:
        """采集压缩树。**语义树优先（AX / UIA），视觉兜底**。

        正常路径：macOS 走 AX 树，Windows 走 UIA 树，两者对调用方都是
        ``channel`` + ``e*`` 编号的同一形状。只有当语义通道不可用（无权限 /
        树为空 / 桥接进程失败）时才自动降级到视觉通道，把截图交给调用方的
        多模态模型。视觉通道每次都要截图，所以不在语义树健康时浪费这次开销。

        ``force_vision=True`` 跳过语义树直接看画面（用于调试，或语义树明明有
        内容但调用方不信的情况）。

        ``max_dimension`` 只对视觉通道生效（语义树不产生图像）：限制截图长边像素。

        ``query`` 在**输出侧**筛选：只保留命中节点及其祖先链，编号不变。
        refresh 默认 None 保留 Python 接口每次实读，False 可复用短时快照，True 强制更新。
        auto_vision=False 时仅显式 force_vision 才会截图。
        **知道要找什么（按钮标题 / 角色）时就应该传它**，尤其对上千节点的界面。

        ``max_nodes`` / ``max_depth`` / ``text_limit`` 是采集预算，``None`` 表示
        各通道的历史默认值（AX 3000 / 40 / 不截，UIA 4000 / 不截 / 1000）。
        它们是**硬上限**：一旦因预算被裁，结果里除了 ``truncated=True`` 还会有
        ``truncated_reason``（形如 ``max_nodes=3000 已满``），指明该放宽哪个参数——
        没有它，调用方只能盲试。
        """
        if refresh is None or force_vision:
            self._ax_cache.invalidate()
        adopt = False
        win = None
        if pid is None:
            if window_id is None:
                raise SayPilotError(
                    ErrorCode.UNRESOLVABLE, "pid 与 window_id 至少提供一个"
                )
            win = win_mod.get_window(window_id)
            pid = win.pid
        elif window_id is None:
            # 只给 pid：先收敛到该应用最靠前的窗口，再走按窗口采集的
            # 快路径（只给 pid 的全量采集会把菜单栏和所有窗口都拉一遍，
            # 实测活动监视器要 43s，按窗口只要百毫秒级）。
            win = win_mod.frontmost_window_of_pid(pid)
            if win is None:
                raise SayPilotError(
                    ErrorCode.WINDOW_NOT_FOUND,
                    f"进程 {pid} 没有可用的可见窗口",
                    "应用可能已最小化；恢复后重新 list_windows，或直接传 window_id",
                )
            window_id, adopt = win.window_id, True
        elif refresh is not None or region is not None:
            win = win_mod.get_window(window_id)
            if win.pid != pid:
                raise SayPilotError(ErrorCode.WINDOW_NOT_FOUND, "窗口与进程不匹配，请重新列出窗口")

        area = vision_capture.region_bounds(win.bounds, region) if region is not None else None
        if force_vision:
            out = self._vision_tree(
                pid, window_id, reason="force_vision", max_dimension=max_dimension, region=region,
            )
            return self._note_query_ignored(out, query)
        if area is not None:
            # 局部请求禁止退回整窗图片。CDP 的 CSS 坐标也不能与全局坐标混用。
            auto_vision = False

        if area is not None and self.ocr_backend is not None:
            ocr_out = self._ocr_region(win, area)
            if ocr_out.get("available"):
                return ocr_out

        # CDP 优先于语义树（AX / UIA）：网页内容在 AX 里只是单个 AXWebArea，
        # 在 UIA 里只是单个 Document 节点，内部的按钮、输入框都拿不到；
        # CDP 能给出与 AX 同构的真实语义树。只有浏览器开了
        # --remote-debugging-port 才有，拿不到就静静回到 AX / UIA。
        #
        # 位置很关键：必须在 ``can_uia`` / ``can_accessibility`` 两个平台判定
        # **之前**。Windows 上 ``can_accessibility`` 恒为 False，后面那段会直接
        # return 到视觉通道，CDP 永远没机会跑；而 CDP 恰是绕开 Windows 桌面
        # 边界（注入要求目标窗口在前台、截图要求那块桌面可见）的唯一通道，
        # 丢了它就只能拿到一张截图当树。
        self._cdp_reason = None
        if area is None and (win.app.lower() in self._BROWSER_APPS if win else self._pid_is_browser(pid)):
            cdp_out = self._try_cdp(pid, window_id, query)
            if cdp_out is not None:
                self._ax_cache.invalidate()
                return cdp_out

        # UIA 优先于视觉：Windows 没有 AX 树，但有 UI Automation。
        # 早于 ``can_accessibility`` 判定——那条路在 Windows 上恒为 False，
        # 会把这台机器直接钉死在视觉通道上，UIA 永远没机会跑。
        if plat.can_uia():
            self._ax_cache.invalidate()
            uia_out = self._try_uia(
                pid, window_id, query, max_nodes=max_nodes, text_limit=text_limit, area=area
            )
            if uia_out is not None:
                return uia_out

        # 平台没有 Accessibility 树时不要先去试探（Windows）：直接走视觉通道，
        # 并且换个 reason，不要伪装成「AX 树为空」。
        # 如果 UIA 刚失败过，reason 必须说 UIA 失败而不是「平台没有语义通道」——
        # 后者会让调用方以为这台机器本来就不支持，不会去查桌面/权限。
        if not plat.can_accessibility():
            hint = f"UI Automation 采集失败：{self._uia_reason}" if self._uia_reason else ""
            if self._cdp_reason:
                hint = f"{hint}；CDP 未接管：{self._cdp_reason}".strip("；")
            if not auto_vision:
                return {"window_id": window_id, "pid": pid, "roots": [], "node_count": 0,
                        "channel": "uia" if plat.WINDOWS else "ax",
                        "error": "UIA_FAILED" if self._uia_reason else "PLATFORM_NO_AX",
                        "hint": hint or "没有可用的语义通道"}
            if self._uia_reason:
                return self._vision_fallback(
                    pid, window_id, reason="UIA_FAILED",
                    ax_hint=hint,
                    degraded_from="uia",
                    max_dimension=max_dimension,
                )
            return self._vision_fallback(
                pid, window_id, reason="PLATFORM_NO_AX",
                ax_hint=hint,
                degraded_from="uia" if plat.WINDOWS else "ax",
                max_dimension=max_dimension,
            )

        # AX 主路径。无权限时不要直接抛给调用方——视觉通道不需要辅助功能权限，
        # 正好是这条路的兜底，唯一代价是要有屏幕录制权限。
        try:
            permissions.require_accessibility()
        except SayPilotError as e:
            self._ax_cache.invalidate()
            if not auto_vision:
                raise
            return self._vision_fallback(
                pid, window_id, reason=str(e.code), max_dimension=max_dimension
            )

        scope = self._infer_scope(pid, window_id)

        def collect():
            snap = refresh_ax(
                self.resolver, pid, window_id, adopt_window=adopt, max_depth=max_depth,
                max_nodes=max_nodes, text_limit=text_limit,
            )
            self._bind(scope, snap)
            return snap

        if refresh is None:
            snap = collect()
        else:
            key = (self.session_key, scope, win, adopt, max_depth, max_nodes, text_limit)
            snap, cached = self._ax_cache.read(pid, key, refresh, collect)
        result = snap.to_dict(include_roots=not query and area is None)
        if refresh is not None:
            result.update(revision=self._ax_cache.revision, cached=cached)
        result["window_id"] = window_id
        result["channel"] = "ax"

        from .ax.provider import is_empty_tree, is_too_sparse

        if snap.ghost_window is not None:
            result["guidance"] = (
                f"窗口 {window_id} 在 AX 侧不存在（应用可能已最小化），"
                "已退回全应用采集，结果含菜单栏等非窗口内容。请恢复窗口后重试。"
            )
            return self._query_or_raw(result, snap.roots, query, area)

        if not auto_vision:
            if is_empty_tree(snap):
                result["reason"] = "AX_EMPTY"
            elif is_too_sparse(snap) and not snap.truncated:
                result["reason"] = "AX_TOO_SPARSE"
            return self._query_or_raw(result, snap.roots, query, area)

        if is_empty_tree(snap):
            return self._note_query_ignored(
                self._vision_fallback(
                    pid, window_id, reason="AX_EMPTY",
                    ax_hint="应用未暴露无障碍树（部分 Electron 需在设置里开启）或缺少辅助功能权限",
                    max_dimension=max_dimension,
                ),
                query,
            )
        if is_too_sparse(snap):
            # 过瘦不算彻底失败：把 AX 结果（通常只有窗口节点）一并带回落，
            # 让模型有窗口 bounds 可参照，同时明确这是视觉兜底。
            fb = self._vision_fallback(
                pid, window_id, reason="AX_TOO_SPARSE", max_dimension=max_dimension
            )
            fb["ax_fallback_tree"] = {**result, "roots": [n.to_dict() for n in snap.roots]}
            return self._note_query_ignored(fb, query)
        return self._query_or_raw(result, snap.roots, query)

    def _query_or_raw(
        self, result: dict[str, Any], roots: list, query: str | None, area: Rect | None = None
    ) -> dict[str, Any]:
        """有 ``query`` 就只回命中子树，否则原样返回（保持旧输出不变）。"""
        if not query and area is None:
            return result
        return _apply_query(result, roots, query or "", area)

    def _note_query_ignored(
        self, out: dict[str, Any], query: str | None
    ) -> dict[str, Any]:
        """视觉通道没有树，``query`` 无法生效。不能默默忽略这个参数。"""
        if query:
            out["query_ignored"] = (
                f"当前走的是视觉通道，没有语义树可筛（query={query!r} 未生效）；"
                "看图自行定位，或用 register_points 登记坐标。"
            )
        return out

    @_serialized
    def observe(
        self, pid: int | None = None, window_id: int | None = None, *,
        query: str | None = None, region: list[int] | None = None,
        force_vision: bool = False, max_dimension: int | None = None,
        max_nodes: int | None = None, max_depth: int | None = None, text_limit: int | None = None,
        compact: bool = True, refresh: bool = False, strategy: str = "balanced",
        for_action: bool = True, round_ms: float | None = None, result_limit: int | None = None,
    ) -> dict[str, Any]:
        """MCP 与独立 Agent 共用的观察入口。能用节点做精确查询时不竞价。"""
        started = time.perf_counter()
        if pid is None and window_id is None:
            raise SayPilotError(ErrorCode.UNRESOLVABLE, "pid 与 window_id 至少提供一个")
        if strategy not in ("balanced", "speed", "economy", "tree"):
            raise SayPilotError(ErrorCode.UNRESOLVABLE, "strategy 仅支持 balanced/speed/economy/tree")
        if strategy == "tree" and force_vision:
            raise SayPilotError(ErrorCode.UNRESOLVABLE, "纯节点模式不能请求截图")
        limit = vision_capture.normalize_max_dimension(1280 if max_dimension is None else max_dimension)
        compare = strategy != "tree" and compact and not (query or refresh or force_vision)
        history = self._history
        estimates = None
        failure = None

        def finish(out):
            if estimates:
                out["estimate"] = estimates.summary()
            if failure:
                out["vision_error"] = failure
            out["observe_ms"] = round((time.perf_counter() - started) * 1000, 1)
            return out

        def picture():
            nonlocal failure
            before = time.perf_counter()
            try:
                raw = self._vision_tree(win.pid, win.window_id, max_dimension=limit, region=region,
                                        expected_window=win)
            except SayPilotError as exc:
                if force_vision:
                    raise
                failure = str(exc.code)
                return None
            finally:
                history.image_ms = (time.perf_counter() - before) * 1000
            # 路径只给本地传输层使用。避免重复发送 capture、screen 与坐标说明。
            out = {key: raw[key] for key in (
                "channel", "window_id", "pid", "image_path", "capture_id", "coordinate_system",
            )}
            for optional in ("frame_delta", "ocr"):
                if optional in raw:
                    out[optional] = raw[optional]
            out["guidance"] = "像素定位用本图 capture_id 和 pixel=true，无需再截图。"
            return finish(self._note_query_ignored(out, query))

        if compare or force_vision:
            win = self._quick_window(pid, window_id)
            if pid is not None and win.pid != pid:
                raise SayPilotError(ErrorCode.WINDOW_NOT_FOUND, "窗口与进程不匹配")
            area = vision_capture.region_bounds(win.bounds, region) if region is not None else win.bounds
            key = (self.session_key, win, area, limit, max_depth, max_nodes, text_limit)
            if history.key != key:
                self._history = history = ObservationHistory(key)
            if force_vision:
                return picture()
            tokens = image_tokens(area, limit, plat.WINDOWS)
            # 只在固定区域、相同窗口、近期有样本且没有可复用树时跳过慢采集。
            if region and history.can_skip_tree() and self._ax_cache.can_use_history():
                estimates = history.costs(tokens, for_action, round_ms, collected=False, result_limit=result_limit)
                if estimates.prefer_image(strategy):
                    image = picture()
                    if image:
                        return image

        result = self.get_ui_tree(
            pid=pid, window_id=window_id, query=query, max_nodes=max_nodes, max_depth=max_depth,
            text_limit=text_limit, auto_vision=False, refresh=refresh, region=region,
        )
        if not result.get("cached"):
            history.invalidate("tree_refresh")
        if not compact or "error" in result:
            return finish(result)
        actionable, sensitive = compact_tree(result)
        if (compare and result.get("channel") in ("ax", "uia") and result.get("tree")
                and not result.get("ghost_window") and not result.get("truncated")
                and result.get("window_id") == win.window_id):
            history.record_tree(result["tree"], (time.perf_counter() - started) * 1000,
                                result.get("cached", False), actionable, sensitive,
                                scope=(result.get("pid"), result.get("window_id")),
                                tree_version=str(result.get("snapshot_id") or result.get("version") or ""),
                                capture_metadata={
                                    "channel": result.get("channel"),
                                    "node_count": result.get("node_count", 0),
                                    "truncated": bool(result.get("truncated")),
                                })
            estimates = history.costs(tokens, for_action, round_ms, collected=True, result_limit=result_limit)
            if not sensitive and not failure and estimates.prefer_image(strategy):
                image = picture()
                if image:
                    return image
        return finish(result)

    def _ocr_capture(
        self,
        cap: vision_capture.Capture,
        *,
        frame_delta: dict[str, Any],
        capture_id: str,
        label: str,
    ) -> dict[str, Any]:
        """对一次截图调度增量 OCR，并把图内像素框映射到全局逻辑坐标。"""
        bounds = cap.image_bounds
        scope = (
            f"{self._session_token()}:{cap.window.window_id}:{label}:"
            f"{bounds.x}:{bounds.y}:{bounds.width}:{bounds.height}:"
            f"{cap.pixel_width}:{cap.pixel_height}:{cap.scale:.6f}"
        )
        result = self._ocr_cache.update(
            self.ocr_backend, str(cap.path),
            scope=scope,
            image_size=(cap.pixel_width, cap.pixel_height),
            frame_delta=frame_delta,
        )
        tokens: list[dict[str, Any]] = []
        for token in result.get("tokens") or ():
            origin = cap.pixel_to_logical(float(token["x"]), float(token["y"]))
            tokens.append({
                **token,
                "global_x": round(origin.x, 3),
                "global_y": round(origin.y, 3),
            })
        return {
            **result,
            "channel": "vision_ocr",
            "tokens": tokens,
            "capture_id": capture_id,
            "coordinate_system": "global_logical",
            "for_action": False,
        }

    def _ocr_region(self, win: WindowInfo, area: Rect) -> dict[str, Any]:
        """对窗口内区域做增量 OCR；结果只作为观察线索，不生成可执行句柄。"""
        relative = [
            round(area.x - win.bounds.x), round(area.y - win.bounds.y),
            round(area.width), round(area.height),
        ]
        try:
            cap = vision_capture.capture_window(
                win.window_id, self.screenshot_dir, region=relative,
            )
        except Exception:  # noqa: BLE001 - OCR 是可选通道，失败交给原观察路径
            return {"available": False, "reason": "capture_failed", "tokens": []}
        try:
            if cap.window != win:
                return {"available": False, "reason": "window_changed", "tokens": []}
            frame_delta = self._frame_delta(cap)
            capture_id = self._remember_capture(cap)
            result = self._ocr_capture(
                cap, frame_delta=frame_delta, capture_id=capture_id, label="region",
            )
            result["frame_delta"] = frame_delta
            return result
        finally:
            if not any(entry[2] is cap for entry in self._captures.values()):
                vision_capture.drop_shot(cap.path)

    # -- CDP 浏览器通道 -----------------------------------------------------

    #: 已知会暴露 WebArea 的浏览器。只在这些进程上探测 CDP，
    #: 避免每次 get_ui_tree 都去扫 9222 等端口。
    #: 后半段是 Windows 的可执行文件名（``windows.py`` 里 ``app`` 取自进程名，
    #: 不含扩展名且大小写不固定，所以匹配时统一转小写）。
    _BROWSER_APPS = {
        "google chrome", "chromium", "microsoft edge", "brave browser", "safari", "arc",
        "chrome", "msedge", "brave", "firefox", "vivaldi", "opera", "360se", "qqbrowser",
    }

    def _pid_is_browser(self, pid: int) -> bool:
        try:
            wins = win_mod.list_windows_by_pid(pid)
        except SayPilotError:
            return False
        return any(w.app.lower() in self._BROWSER_APPS for w in wins)

    def _try_cdp(
        self, pid: int, window_id: int | None, query: str | None = None
    ) -> dict[str, Any] | None:
        """尝试走 CDP。端口不通 / 页面不属于本窗口 / 采集失败都返回 None（不报错）。

        降级顺序：CDP → UIA → 视觉。CDP 拿不到不等于失败，浏览器可能
        只是没开调试端口，UIA 仍能给出窗口骨架。

        ``pid`` 与 ``window_id`` 不是装饰：``--remote-debugging-port`` 是
        **浏览器实例级**的开关，而目标是**某个窗口**。同一台机器上 A 实例开了
        端口、B 实例没开时，光凭「端口通了」就去抓树，抓到的会是 A 的 DOM，
        却盖上 B 的窗口身份——调用方按这棵树点击，动作落到一个它从未看到过的
        页面上，而且全程不报错。所以必须先用端口归属（pid）和窗口边界
        证明「这个页面确实属于这个窗口」，证不了就不许认领。
        """
        self._cdp_reason = None
        if window_id is None:
            self._cdp_reason = "缺少 window_id，无法确认页面属于哪个窗口"
            return None
        try:
            win = win_mod.get_window(window_id)
        except SayPilotError as e:
            self._cdp_reason = f"窗口信息不可用：{e.message}"
            return None
        try:
            ports = cdp.open_ports()
        except Exception as e:  # noqa: BLE001 - 探测层不该把降级路径弄崩
            self._cdp_reason = f"端口探测失败：{type(e).__name__}"
            return None
        if not ports:
            self._cdp_reason = "没有监听中的调试端口"
            return None

        try:
            port, target, why = cdp.claim(
                ports, pid=win.pid, bounds=win.bounds, title=win.title
            )
        except Exception as e:  # noqa: BLE001 - 同上
            self._cdp_reason = f"归属判定失败：{type(e).__name__}: {e}"
            return None
        if target is None:
            self._cdp_reason = why
            return None

        try:
            nodes, meta = cdp.snapshot_tree(port, target.get("id"))
        except SayPilotError as e:
            self._cdp_reason = f"采集失败：{e.message}"
            return None

        self._assign_cdp_ids(
            nodes, port, meta.get("target_id") or target.get("id"),
            pid=win.pid, window_id=window_id,
        )
        out = {
            "channel": "cdp",
            "window_id": window_id,
            "pid": win.pid,
            "node_count": len(nodes),
            "roots": [] if query else [n.to_dict() for n in nodes],
            "browser": meta,
            "guidance": (
                "网页内容走 CDP，bounds 为页面 CSS 像素（非全局逻辑坐标），"
                "仅供判断可见性；act 会走 DOM 层，不产生系统级输入。"
            ),
        }
        # CDP 的节点是**扁平列表**（无 children），没有祖先链要保留，
        # 直接筛一层即可——与 AX/UIA 的树形裁剪不能共用同一套递归。
        if query:
            spec = tree_query.parse(query)
            hits = [n for n in nodes if tree_query.matches(n, spec)]
            out["roots"] = [n.to_dict() for n in hits]
            out["query"] = {
                "expr": query,
                "matched": len(hits),
                "returned": len(hits),
                "scanned": len(nodes),
                "truncated": False,
            }
        return out

    def _assign_cdp_ids(
        self, nodes: list[Any], port: int, target_id: str | None = None,
        *, pid: int | None = None, window_id: int | None = None,
    ) -> None:
        """给 CDP 节点分配 ``c*`` 编号，并把 backendNodeId 记进 _cdp_refs。

        只给「有 backendNodeId 且角色可操作」的节点发 ID：纯文本节点
        发了也点不了，只会把 ID 空间搅浑。

        ``target_id`` 必须一并存下。backendNodeId 只在**它所属的那个页面**里有意义，
        而 ``act`` 阶段是重新建连的——只记 port 就得靠「取第一个页面」猜，
        浏览器开了多个标签时会把点击打到错的页面上（而且不报错）。
        """
        from .types import Role as _Role

        self._prune_ids()

        actionable = {
            _Role.BUTTON, _Role.CHECKBOX, _Role.RADIO, _Role.TEXT_FIELD,
            _Role.TEXT_AREA, _Role.LINK, _Role.TAB, _Role.DROP_DOWN,
            _Role.MENU_ITEM, _Role.SLIDER, _Role.CELL, _Role.ROW,
        }
        now = time.time()
        sid = self._session_token()
        if pid is not None:
            self.task_runtime.invalidate_scope(
                sid, pid, window_id, ("c",), reason="snapshot_refreshed",
            )
        created: list[tuple[str, Any]] = []
        for n in nodes:
            ref = n.elements_ref
            if not isinstance(ref, dict) or n.role not in actionable:
                continue
            eid = f"c{self._cdp_seq}"
            self._cdp_seq += 1
            n.element_id = eid
            self._cdp_refs[eid] = {
                "port": port,
                "backend_node_id": ref.get("backendNodeId"),
                "target_id": target_id,
                "created_at": now,
            }
            self._handle_sessions[eid] = sid
            created.append((eid, n))

        evidence = self.task_runtime.record_observation(
            sid, kind="cdp_snapshot", pid=pid, window_id=window_id,
            fingerprint=task_runtime.TaskRuntime.fingerprint([
                (eid, str(n.role), n.label,
                 n.bounds.to_dict() if n.bounds is not None else None,
                 n.elements_ref.get("backendNodeId") if isinstance(n.elements_ref, dict) else None)
                for eid, n in created
            ]),
            metadata={
                "channel": "cdp", "port": port, "target_id": target_id,
                "node_count": len(nodes),
                "window_bounds": self._safe_window_bounds(pid, window_id)
                if pid is not None else None,
            },
            ttl=ID_TTL_SEC,
        )
        handle_specs = [{
            "handle_id": eid,
            "pid": pid,
            "window_id": window_id,
            "channel": "cdp",
            "target_identity": task_runtime.TaskRuntime.fingerprint(
                (str(n.role), n.label, n.bounds.to_dict() if n.bounds else None)
            ),
            "evidence_id": evidence.evidence_id,
            "ttl": ID_TTL_SEC,
            "metadata": {
                    "window_bounds": evidence.metadata.get("window_bounds"),
                    "role": str(n.role),
                    "label": n.label[:120],
            },
        } for eid, n in created]
        if handle_specs:
            self.task_runtime.bind_handles(sid, handle_specs)
        else:
            self.task_runtime.persist()

    def _cdp_act(self, element_id: str, action: Action, value: str | None) -> dict[str, Any]:
        """CDP 节点的动作：DOM 层执行，不注入系统级事件。

        审计接线与 dispatcher 一致（attempt → done/blocked/error）：CDP 点击的是
        真实页面上的真实按钮，
        “为什么这个表单被提交了”同样需要可追溯，不能因为「没经过系统事件流」就不记。
        这里不复用 dispatcher 的那套是因为 CDP 句柄不经过 resolver，
        它连 pid/window_id 都没有（只有 port 与 backendNodeId）。
        """
        ref = self._cdp_refs[element_id]
        audit.record(
            "attempt",
            element_id=element_id,
            action=str(action),
            value=audit.redact(str(action), value),
            channel="cdp",
            port=ref.get("port"),
            target_id=ref.get("target_id"),
            backend_node_id=ref.get("backend_node_id"),
        )
        try:
            return self._cdp_act_inner(element_id, action, value, ref)
        except SayPilotError as e:
            audit.record(
                "blocked", element_id=element_id, action=str(action),
                channel="cdp", error=str(e.code), message=e.message,
            )
            raise
        except Exception as e:  # noqa: BLE001 - 未知异常也要留痕
            audit.record(
                "error", element_id=element_id, action=str(action),
                channel="cdp", error=type(e).__name__, message=str(e),
            )
            raise

    def _cdp_act_inner(
        self, element_id: str, action: Action, value: str | None, ref: dict[str, Any]
    ) -> dict[str, Any]:
        started = time.perf_counter()
        # 先判动作是否受支持，再碰网络：参数错误不该被报成环境故障。
        if action not in _CDP_ACTIONS:
            raise SayPilotError(
                ErrorCode.ACTION_UNSUPPORTED,
                f"CDP 通道不支持 {action}",
                _CDP_UNSUPPORTED_HINT,
            )
        age = time.time() - ref.get("created_at", 0.0)
        if age > ID_TTL_SEC:
            # 过期句柄不能「尽量试一下」：backendNodeId 可能已被页面重建复用，
            # 拿旧句柄去点会命中另一个元素，而且不会报错。
            del self._cdp_refs[element_id]
            raise SayPilotError(
                ErrorCode.STALE_ELEMENT,
                f"元素 {element_id} 的缓存已超过 {ID_TTL_SEC:.0f}s",
                "重新调用 get_ui_tree 获取最新的 c* 编号",
            )
        port = ref["port"]
        backend = ref["backend_node_id"]
        if backend is None:
            raise SayPilotError(
                ErrorCode.ACTION_UNSUPPORTED,
                f"{element_id} 没有可用的 DOM 句柄",
                "重新 get_ui_tree 后再操作",
            )
        if action == "type_text" and not value:
            raise SayPilotError(ErrorCode.UNRESOLVABLE, "type_text 需要 value")
        scroll_delta = coords.parse_scroll(value) if action == "scroll" else None
        drag_end = coords.parse_drag(value) if action == "drag" else None
        ws = self._cdp_ws(port, ref.get("target_id"))
        task_runtime.checkpoint("before_dispatch")
        barge_in.check()
        task_runtime.mark_dispatched()
        if action in ("press", "click"):
            cdp.click_backend(port, ws, backend)
            detail = "DOM click"
        elif action == "focus":
            # 必须单独走 focus_backend：复用 click 会让「只聚焦」变成「点一下」。
            cdp.focus_backend(port, ws, backend)
            detail = "DOM focus"
        elif action == "right_click":
            cdp.secondary_click_backend(port, ws, backend, double=False)
            detail = "DOM contextmenu"
        elif action == "double_click":
            cdp.secondary_click_backend(port, ws, backend, double=True)
            detail = "DOM dblclick"
        elif action == "scroll":
            assert scroll_delta is not None
            dy, dx = scroll_delta
            res = cdp.scroll_backend(port, ws, backend, dy, dx)
            # 回读结果决定 detail 说什么：拿不到读数时不能编一个「已滚动」
            if isinstance(res, dict) and res.get("before") and res.get("after"):
                b, a = res["before"], res["after"]
                detail = (
                    f"DOM scroll dy={dy} dx={dx}，{res.get('target')} "
                    f"({b[0]},{b[1]})→({a[0]},{a[1]})"
                )
            else:
                detail = f"DOM scroll dy={dy} dx={dx}（位置未回读，位移无法验证）"
        elif action == "drag":
            assert drag_end is not None
            res = cdp.drag_backend(port, ws, backend, drag_end.x, drag_end.y)
            start = res.get("start") if isinstance(res, dict) else None
            if isinstance(start, list) and len(start) == 2:
                detail = (
                    f"DOM drag ({float(start[0]):.1f}, {float(start[1]):.1f})"
                    f" -> ({drag_end.x:.1f}, {drag_end.y:.1f})"
                )
            else:
                detail = (
                    f"DOM drag -> ({drag_end.x:.1f}, {drag_end.y:.1f})"
                    "（起点未回读）"
                )
        elif action == "type_text":
            cdp.type_backend(port, ws, backend, value)
            detail = "DOM value + input/change"
        else:  # pragma: no cover - 已被 _CDP_ACTIONS 拦住
            raise SayPilotError(
                ErrorCode.ACTION_UNSUPPORTED, f"CDP 通道不支持 {action}"
            )
        task_runtime.checkpoint("before_result")
        elapsed_ms = (time.perf_counter() - started) * 1000
        audit.record(
            "done", element_id=element_id, action=str(action), channel="cdp",
            ok=True, elapsed_ms=round(elapsed_ms, 2), detail=detail,
        )
        return {
            "ok": True,
            "element_id": element_id,
            "action": action,
            "channel": "cdp",
            "degraded": False,
            "elapsed_ms": round(elapsed_ms, 1),
            "detail": detail,
        }

    def _cdp_ws(self, port: int, target_id: str | None = None) -> str:
        """取这个元素所属页面的 ws 地址。

        必须按 ``target_id`` 精确定位：backendNodeId 只在它所属的页面里有效，
        多标签页时「取第一个」会把动作打到另一个页面上，且不会有任何报错。
        ``target_id`` 缺失时（旧快照）才退回到第一个页面，并在无法唯一定位时报错。
        """
        targets = cdp.list_targets(port)
        if not targets:
            raise SayPilotError(ErrorCode.WINDOW_NOT_FOUND, f"端口 {port} 上没有页面")
        if target_id is None:
            if len(targets) > 1:
                raise SayPilotError(
                    ErrorCode.UNRESOLVABLE,
                    f"端口 {port} 上有 {len(targets)} 个页面，而元素未记录所属页面，"
                    "无法确定该操作哪个标签页",
                    "重新调用 get_ui_tree 以绑定页面（或只保留一个标签页）",
                )
            return targets[0]["webSocketDebuggerUrl"]
        for t in targets:
            if t.get("id") == target_id:
                return t["webSocketDebuggerUrl"]
        raise SayPilotError(
            ErrorCode.WINDOW_NOT_FOUND,
            f"端口 {port} 上找不到页面 {target_id}（标签页可能已关闭）",
            "重新调用 get_ui_tree 获取新的 c* 编号",
        )

    # -- UIA 通道 -----------------------------------------------------------

    def _try_uia(
        self,
        pid: int,
        window_id: int | None,
        query: str | None = None,
        max_nodes: int | None = None,
        text_limit: int | None = None,
        area: Rect | None = None,
    ) -> dict[str, Any] | None:
        """采集 UIA 树。拿不到就返回 ``None`` 让调用方继续降级。

        为什么把错误吞成 ``None``：UIA 失败的原因很杂（目标窗口在另一张桌面、
        桥接进程超时、应用不暴露 UIA 树），但它们对调用方只意味着同一件事——
        这条路走不通。真正的诊断信息写在 ``degraded_reason`` 里，既不让调用方
        去处理一堆 Windows 专有错误码，也不隐藏原因。
        """
        if window_id is None:
            self._uia_reason = "缺少 window_id，UIA 需要按窗口定位"
            return None
        self._uia_reason = None
        scope = self._infer_scope(pid, window_id)
        try:
            snap = refresh_uia(
                self.resolver, pid, window_id, max_nodes=max_nodes, text_limit=text_limit
            )
        except SayPilotError as e:
            self._uia_reason = f"{e.code}: {e.message}"
            return None
        except Exception as e:  # noqa: BLE001 - 桥接进程的异常类型不可穷举
            self._uia_reason = f"{type(e).__name__}: {e}"
            return None

        self._bind(scope, snap)
        out = snap.to_dict(include_roots=not query and area is None)
        out["window_id"] = window_id
        out["pid"] = pid
        out["guidance"] = (
            "UIA 语义通道：e* 编号可直接 act(id,'press')，走 IPC 不产生输入事件、"
            "不要求窗口在前台。定位优先 AutomationId；label 是本地化文本仅供参考。"
            "元素 ID 有 30 秒有效期。"
        )
        return self._query_or_raw(out, snap.roots, query, area)

    def _vision_fallback(
        self,
        pid: int,
        window_id: int | None,
        reason: str,
        ax_hint: str = "",
        degraded_from: str = "ax",
        max_dimension: int | None = None,
    ) -> dict[str, Any]:
        """语义通道不可用时自动落到视觉通道，并在结果里写明为什么降级。

        ``degraded_from`` 必须跟着实际通道走：UIA 失败却标成 ``ax``，
        调用方会照着去查辅功能权限，而这条路在 Windows 上根本不存在。
        """
        try:
            out = self._vision_tree(
                pid, window_id, reason=reason, max_dimension=max_dimension
            )
        except SayPilotError as e:
            # 连截图都不行（无屏幕录制权限 / 没有 window_id）时，才把错误抛给调用方。
            # 提示里要同时说明两条路都不通，否则调用方会以为是参数写错了。
            label = _CHANNEL_LABEL.get(degraded_from, degraded_from.upper())
            raise SayPilotError(
                e.code,
                f"{label} 与视觉通道都不可用：{e.message}",
                f"{label} 侧原因 {reason}；{ax_hint or ''} 视觉侧：{e.hint or ''}".strip(),
            ) from e
        out["degraded_from"] = degraded_from
        out["degraded_reason"] = reason
        if ax_hint:
            out["ax_hint"] = ax_hint
        return out

    def _vision_tree(
        self,
        pid: int,
        window_id: int | None,
        reason: str = "",
        max_dimension: int | None = None,
        region: list[int] | None = None,
        expected_window: WindowInfo | None = None,
    ) -> dict[str, Any]:
        """视觉通道：截图 + 坐标上下文，交给调用方的多模态模型。

        这里**不做文字识别**。自绘界面、纯图标工具栏、地图/画布，
        OCR 都无能为力；而多模态模型看图就能直接说出"搜索框在 (1203, 186)"。
        本方法负责的是把「窗口内像素」这层信息交清楚：
        scale、窗口 bounds、以及换算公式，让模型给的坐标能被确定性验证。

        模型拿到的坐标应当是**全局逻辑坐标**（与 list_windows 的 bounds 同系），
        这样无需理解 Retina 缩放；如果模型更习惯按图片像素给（0~pixel_width），
        传 pixel=true 再由本服务换算。

        ``max_dimension`` 限制截图长边：视觉通道一次传一张图走上下文，
        面积翻四倍就是 token 翻四倍，而降采样后 bounds/scale 仍能精确换算。
        """
        if window_id is None:
            raise SayPilotError(
                ErrorCode.UNRESOLVABLE,
                "视觉通道需要 window_id",
                "先 list_windows 拿到 window_id；只给 pid 无法截图",
            )
        cap = vision_capture.capture_window(
            window_id, self.screenshot_dir, max_dimension=max_dimension,
            **({"region": region} if region is not None else {}),
        )
        if cap.window.pid != pid or (expected_window is not None and cap.window != expected_window):
            vision_capture.drop_shot(cap.path)
            raise SayPilotError(ErrorCode.STALE_ELEMENT, "截图前窗口已变化，请重新定位")
        problem = vision_capture.coordinate_problem(cap)
        if problem is not None:
            # 这张图的像素与逻辑宽度不是同一个比例（窗口被裁掉一部分），
            # 交出去模型就会照着算坐标。先收图再报错，别把原图留在临时目录。
            vision_capture.drop_shot(cap.path)
            raise SayPilotError(
                ErrorCode.OUT_OF_BOUNDS,
                f"窗口 {window_id} 的几何关系不可用，不返回坐标图：{problem}",
                "把窗口完全移回屏幕内（最小化/跨屏/超出边缘都会让截图只包含屏内部分），"
                "或改用 get_ui_tree 的语义通道；语义通道不依赖截图比例",
            )
        ok, note = vision_capture.verify_scale(cap)
        win = cap.window

        # 多屏环境信息：截图的 scale 是从像素宽反推的（窗口级，天然正确），
        # 但调用方需要知道这块窗口在哪块屏、该屏 scale 多少，才能在
        # 「按屏区域截图」或「模型给全局像素坐标」时不差一倍。
        try:
            screen_info = screens.describe_rect(win.bounds)
        except SayPilotError as e:
            screen_info = {"error": str(e.code), "message": e.message}

        capture_id = self._remember_capture(cap)
        frame_delta = self._frame_delta(cap)
        ocr_result = None
        if self.ocr_backend is not None:
            ocr_result = self._ocr_capture(
                cap, frame_delta=frame_delta, capture_id=capture_id, label="frame",
            )
        output = {
            "channel": "vision",
            "capture_id": capture_id,
            "frame_delta": frame_delta,
            "window_id": window_id,
            "pid": win.pid,
            "capture": cap.to_dict(),
            "screen": screen_info,
            # 工具层看到这个字段就把截图作为真正的 MCP Image 一并返回。
            # 设计承诺「把截图交给调用方的多模态模型」，而只给路径不算兑现：
            # 模型读不到本地文件，必须多调一次 screenshot 才能继续，两跳且容易断。
            "image_path": str(cap.path),
            "scale_check": {"ok": ok, "note": note},
            "roots": [],
            "coordinate_system": {
                "kind": "global_logical",
                "window_bounds": win.bounds.to_dict(),
                "image_bounds": (getattr(cap, "region", None) or win.bounds).to_dict(),
                "pixel_size": {"width": cap.pixel_width, "height": cap.pixel_height},
                "scale": round(cap.scale, 4),
                "formula": "global = image_bounds.origin + pixel / scale",
            },
            "how_to_use": (
                "图片已随本次结果一并返回，直接看图定位。"
                "随后调用 register_points 登记坐标（role/label/x/y），"
                "返回的 v* 编号可直接用于 act。像素坐标请带 pixel=true。"
            ),
            "guidance": (
                ("已附加本地 OCR 线索；OCR 文本与坐标只用于定位，不能当作稳定元素句柄。"
                 if ocr_result is not None else
                 "视觉通道未配置 OCR：请由调用方的多模态模型直接读图定位。"
                 "若当前模型不支持图像输入，改用 AX 树通道。")
            ),
        }
        if ocr_result is not None:
            output["ocr"] = ocr_result
        return output

    def _remember_capture(self, cap: vision_capture.Capture) -> str:
        now = time.monotonic()
        self._capture_seq += 1
        key = f"img{self._capture_seq}"
        removed = self._screenshot_budget.prune()
        self._captures[key] = (now, self.session_key, cap)
        self._capture_sessions[key] = self._session_token()
        removed.extend(self._screenshot_budget.add(key, cap.path))
        for old in removed:
            self._captures.pop(old, None)
            session = self._capture_sessions.pop(old, self._session_token())
            self.task_runtime.forget_capture(session, old, "budget")
        self.task_runtime.record_capture(
            self._session_token(), key, cap, ttl=ID_TTL_SEC,
        )
        return key

    def _frame_delta(self, cap: vision_capture.Capture) -> dict[str, Any]:
        region = getattr(cap, "region", None)
        try:
            result = vision_snapshot.update_from_png(
                self._frame_deltas, cap.path,
                scope=f"{self.session_key or ''}:{cap.window.window_id}:{region}",
            )
        except FrameDeltaError:
            return {"available": False, "reason": "frame_delta_unavailable"}
        return {"available": True, **result.to_dict()}

    @_serialized
    def screenshot(
        self, window_id: int, fmt: str = "png", max_dimension: int | None = None
    ) -> dict[str, Any]:
        cap = vision_capture.capture_window(
            window_id, self.screenshot_dir, fmt, max_dimension=max_dimension
        )
        problem = vision_capture.coordinate_problem(cap)
        if problem is not None:
            vision_capture.drop_shot(cap.path)
            raise SayPilotError(
                ErrorCode.OUT_OF_BOUNDS,
                f"窗口 {window_id} 的几何关系不可用，不返回截图：{problem}",
                "把窗口完全移回屏幕内后再截；只读文字也需要一张比例正确的图，"
                "因为 max_dimension 的换算是按图宽反推的",
            )
        ok, note = vision_capture.verify_scale(cap)
        return {**cap.to_dict(), "capture_id": self._remember_capture(cap),
                "frame_delta": self._frame_delta(cap),
                "scale_check": {"ok": ok, "note": note}}

    # -- 视觉坐标登记 -------------------------------------------------------

    @_serialized
    def register_points(
        self,
        window_id: int,
        points: list[dict[str, Any]],
        pixel: bool = False,
        max_dimension: int | None = None,
        capture_id: str | None = None,
    ) -> dict[str, Any]:
        """把模型看图后给出的坐标登记成可操作元素，返回 v* 编号。

        每个点形如 ``{"x": 1203, "y": 186, "role": "textfield", "label": "搜索", "width": 226, "height": 31}``。
        只给 x/y 时按 DEFAULT_POINT_RADIUS 造一个小框，点击落点就是那个点。

        像素以图像左上角为原点，传 pixel=True 和 capture_id 即可复用原图的
        范围与比例。仅兼容旧整窗图时才按原 max_dimension 重拍。
        """
        if not points:
            raise SayPilotError(ErrorCode.UNRESOLVABLE, "points 不能为空")
        win = win_mod.get_window(window_id)

        cap = None
        capture_evidence: task_runtime.EvidenceRecord | None = None
        if capture_id is not None:
            if not pixel:
                raise SayPilotError(ErrorCode.UNRESOLVABLE, "使用 capture_id 时请传 pixel=true 和图内像素坐标")
            try:
                capture_evidence = self.task_runtime.validate_capture(
                    self._session_token(), capture_id, win, ttl=ID_TTL_SEC,
                )
            except SayPilotError as exc:
                if exc.code is ErrorCode.STALE_EVIDENCE:
                    raise SayPilotError(
                        ErrorCode.STALE_ELEMENT, "原图已过期或窗口发生变化，请重新定位",
                    ) from exc
                raise
            entry = self._captures.get(capture_id)
            if (not entry or time.monotonic() - entry[0] >= ID_TTL_SEC
                    or entry[1] != self.session_key or entry[2].window != win):
                raise SayPilotError(ErrorCode.STALE_ELEMENT, "原图已过期或窗口发生变化，请重新定位")
            cap = entry[2]
        elif pixel:
            latest = next((cap for _, session, cap in reversed(self._captures.values())
                           if session == self.session_key and cap.window.window_id == window_id), None)
            if latest is not None and (latest.window != win or latest.region is not None
                    or (latest.downscaled and latest.max_dimension != max_dimension)):
                raise SayPilotError(ErrorCode.UNRESOLVABLE, "请传原图 capture_id，避免坐标原点或比例不一致")
            cap = vision_capture.capture_window(
                window_id, self.screenshot_dir, max_dimension=max_dimension
            )
            # 这是整个流程里唯一会把「错 scale」变成「错点击」的入口：
            # 像素坐标直接除以 scale 就进了注入队列，中间没有任何人能发现偏差。
            # 所以几何不可用时必须在这里拒绝换算，而不是登记一批注定点偏的 v*。
            problem = vision_capture.coordinate_problem(cap)
            if problem is not None:
                vision_capture.drop_shot(cap.path)
                raise SayPilotError(
                    ErrorCode.OUT_OF_BOUNDS,
                    f"窗口 {window_id} 的截图比例不可信，拒绝按像素换算坐标：{problem}",
                    "把窗口完全移回屏幕内后重新截图；若坐标本来就是全局逻辑坐标，"
                    "可以不传 pixel=true（服务端会直接采用，不做换算）",
                )
            capture_id = self._remember_capture(cap)
            capture_evidence = self.task_runtime.validate_capture(
                self._session_token(), capture_id, win, ttl=ID_TTL_SEC,
            )

        specs: list[tuple[str, Role, str, Rect, float]] = []
        ids: list[str] = []
        rejected: list[dict[str, Any]] = []
        for p in points:
            if not isinstance(p, dict):
                raise SayPilotError(ErrorCode.UNRESOLVABLE, f"points 元素必须是对象：{p!r}")
            x, y = p.get("x"), p.get("y")
            w, h = p.get("width"), p.get("height")
            if pixel:
                if cap is None:
                    raise SayPilotError(ErrorCode.INTERNAL, "内部错误：缺少截图上下文")
                if capture_id is not None:
                    if (not all(isinstance(v, (int, float)) and math.isfinite(v) for v in (x, y, w or 0, h or 0))
                            or not (0 <= x < cap.pixel_width and 0 <= y < cap.pixel_height)
                            or not (0 <= (w or 0) <= cap.pixel_width - x and 0 <= (h or 0) <= cap.pixel_height - y)):
                        raise SayPilotError(ErrorCode.OUT_OF_BOUNDS, "坐标超出原图边界")
                if w and h:
                    p1 = cap.pixel_to_logical(x, y)
                    p2 = cap.pixel_to_logical(x + w, y + h)
                    rect = Rect(p1.x, p1.y, p2.x - p1.x, p2.y - p1.y)
                else:
                    pt = cap.pixel_to_logical(x, y)
                    rect = multimodal.point_to_rect(pt)
            else:
                rect = multimodal.resolve_box(x, y, w, h)

            try:
                rect = multimodal.clamp_rect_to_window(rect, win.bounds)
            except SayPilotError as e:
                # 单点越界不该拖垮整批：其余点照常登记，越界点单独报告
                rejected.append({"input": p, "error": str(e.code), "message": e.message})
                continue
            eid = f"v{self._vision_seq}"
            self._vision_seq += 1
            conf = float(p.get("confidence", 0.5))
            _, role, label, _, conf = multimodal.as_target_spec(
                p.get("role"), p.get("label", ""), rect, conf
            )
            specs.append((eid, role, label, rect, conf))
            ids.append(eid)

        self.resolver.register_coord(win.pid, window_id, specs)
        now = time.time()
        sid = self._session_token()
        if capture_evidence is None:
            capture_evidence = self.task_runtime.record_observation(
                sid, kind="coordinate_registration", pid=win.pid,
                window_id=window_id,
                fingerprint=task_runtime.TaskRuntime.fingerprint([
                    (eid, str(role), label, rect.to_dict())
                    for eid, role, label, rect, _ in specs
                ]),
                metadata={"window_bounds": win.bounds.to_dict()},
                ttl=ID_TTL_SEC,
            )
        handle_specs: list[dict[str, Any]] = []
        for eid in ids:
            self._id_scope[eid] = ((win.pid, window_id), now)
            self._handle_sessions[eid] = sid
            spec = next(item for item in specs if item[0] == eid)
            handle_specs.append({
                "handle_id": eid,
                "pid": win.pid,
                "window_id": window_id,
                "channel": "vision",
                "target_identity": task_runtime.TaskRuntime.fingerprint(
                    (str(spec[1]), spec[2], spec[3].to_dict())
                ),
                "evidence_id": capture_evidence.evidence_id,
                "ttl": ID_TTL_SEC,
                "metadata": {
                    "window_bounds": win.bounds.to_dict(),
                    "role": str(spec[1]),
                    "label": spec[2][:120],
                },
            })
        if handle_specs:
            self.task_runtime.bind_handles(sid, handle_specs)
        else:
            self.task_runtime.persist()

        out: dict[str, Any] = {
            "ok": True,
            "window_id": window_id,
            "pid": win.pid,
            "registered": [
                {"id": s[0], "role": str(s[1]), "label": s[2], "bounds": s[3].to_dict(),
                 "confidence": round(s[4], 2)}
                for s in specs
            ],
            "guidance": "用 act(id, 'click' 或 'type_text') 操作；这批 ID 与 e*/c* 一样有 30 秒有效期。",
        }
        if rejected:
            out["rejected"] = rejected
            out["guidance"] = (
                f"{len(rejected)} 个坐标完全落在窗口外被丢弃（其余已登记）。"
                "坐标应为全局逻辑坐标：x 在窗口 left~right 之间，y 在 top~bottom 之间。"
            )
        return out

    # -- 写入 ---------------------------------------------------------------

    def _quick_window(self, pid: int | None, window_id: int | None):
        if window_id is not None:
            return win_mod.get_window(window_id)
        if pid is not None:
            win = win_mod.frontmost_window_of_pid(pid)
            if win is None:
                raise SayPilotError(
                    ErrorCode.WINDOW_NOT_FOUND, f"进程 {pid} 没有可用的可见窗口"
                )
            return win
        win = win_mod.frontmost_window()
        if win is None:
            raise SayPilotError(
                ErrorCode.WINDOW_NOT_FOUND, "当前没有可操作的前台窗口"
            )
        return win

    @_voice_task
    @_serialized
    def quick(
        self,
        text: str,
        pid: int | None = None,
        window_id: int | None = None,
        allow_risky: bool = False,
        quiet: bool = True,
        verify: bool = False,
        task_id: str | None = None,
        action_id: str | None = None,
        confirmation_id: str | None = None,
    ) -> dict[str, Any]:
        """本地快命令：命中固定句式就直接执行，不命中返回 ``matched=false``。

        执行仍走 Dispatcher：危险词拦截、前台校验、UIA 落点校验、审计一个不少，
        语义动作照常可用。命中失败（比如「打开设置并关闭深色模式」）不做任何
        猜测，原样返回文本给调用方交给模型。
        """
        barge_in.check()
        started = time.perf_counter()
        platform = "mac" if plat.MACOS else "win"
        intent = instant.parse_command(text, platform=platform, browser=False)
        win = None
        if intent is None:
            browser_intent = instant.parse_command(text, platform=platform, browser=True)
            if browser_intent is None:
                return {
                    "matched": False, "text": text,
                    "hint": "不是本地快命令：把这句交给模型规划，或改用 act / act_sequence",
                }
            win = self._quick_window(pid, window_id)
            if not self._pid_is_browser(win.pid):
                return {
                    "matched": False, "text": text,
                    "hint": "这是浏览器限定快捷命令，但目标窗口不是已识别的浏览器",
                }
            intent = browser_intent
        if intent.kind == "repeat":
            prev = self._last_quick_scroll
            if prev is None or time.monotonic() - prev[0] > 15.0:
                return {
                    "matched": False, "text": text,
                    "hint": "15 秒内没有成功滚动过，无法「再来一次」",
                }
            direction, _, size = prev[1].partition(":")
            count = max(1, int(int(size) * intent.amount))
            intent = instant.Intent(
                "scroll", "scroll", f"{direction}:{count}", intent.label,
                note=f"repeat scroll {direction} x{count}",
            )

        fingerprint = task_runtime.TaskRuntime.fingerprint((
            "quick", self._session_token(), text, pid, window_id,
            allow_risky, quiet, verify, confirmation_id,
        ))
        replay = self.task_runtime.replay_action(
            self._session_token(), action_id=action_id,
            fingerprint=fingerprint, task_id=task_id,
        )
        if replay is not None:
            return replay

        if win is None:
            win = self._quick_window(pid, window_id)

        bounds = win.bounds
        if intent.kind == "click":
            point = coords.pointer_position()
            if point is None:
                raise SayPilotError(
                    ErrorCode.PLATFORM_UNSUPPORTED,
                    "读取不到当前指针位置，无法在指针处执行快命令点击",
                    "改用 get_ui_tree + act(element_id=...)，或改用 quick 的滚动/键入/按键",
                )
            bounds = Rect(point.x - 1.0, point.y - 1.0, 2.0, 2.0)

        target = Target(
            kind="coord", element_id="q0", role=Role.UNKNOWN,
            label=intent.label, bounds=bounds, channel="vision",
        )
        target_fingerprint = task_runtime.TaskRuntime.fingerprint((
            "quick-target", self._session_token(), win.pid, win.window_id,
            intent.kind, intent.action, intent.value, intent.label,
            bounds.to_dict(),
        ))
        policy_decision = policy.authorize_action(
            target, action=intent.action, allow_risky=False,
        )
        dangerous = policy_decision.rule is not None
        authorized = False
        if dangerous and allow_risky and task_id is not None:
            if not confirmation_id:
                raise SayPilotError(
                    ErrorCode.RISKY_BLOCKED,
                    "显式任务中的危险快命令需要绑定 confirmation_id",
                    "先调用 confirm_action(text=...)，再把票据用于同一窗口和命令",
                )
            self.task_runtime.consume_confirmation(
                self._session_token(), confirmation_id, task_id=task_id,
                window_id=win.window_id, target_fingerprint=target_fingerprint,
                action=intent.action,
            )
            authorized = True

        def execute() -> dict[str, Any]:
            self._invalidate_observation()
            barge_in.check()
            res = self._coerce_action_result(self.dispatcher.dispatch(
                target, win.pid, win.window_id, intent.action, intent.value,
                allow_risky=allow_risky, verify=verify, quiet=quiet,
            ))
            if intent.kind == "scroll" and intent.value and res.get("ok"):
                self._last_quick_scroll = (time.monotonic(), intent.value)
            return {
                "matched": True,
                "ok": bool(res.get("ok")),
                "text": text,
                "intent": intent.note,
                "action": intent.action,
                "value": intent.value,
                "window_id": win.window_id,
                "result": res,
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
            }

        return self._run_task_action(
            fingerprint=fingerprint, call=execute, task_id=task_id,
            action_id=action_id, goal=f"quick:{intent.action}",
            window_id=win.window_id, element_id=None, action=intent.action,
            target_fingerprint=target_fingerprint, dangerous=dangerous,
            before_fingerprint=task_runtime.TaskRuntime.fingerprint((
                win.pid, win.window_id, getattr(win, "title", ""), win.bounds.to_dict(),
            )),
            authorized=authorized or (allow_risky and task_id is None),
        )

    def _locate_step(self, step: dict[str, Any]) -> str:
        """只在窗口内有唯一、完整且可执行的精确匹配时合并定位和动作。"""
        label, role = step.get("label"), step.get("role")
        action, window_id = step.get("action"), step.get("window_id")
        if (not isinstance(label, str) or not label.strip() or not isinstance(role, str)
                or type(window_id) is not int or action not in ("press", "focus", "set_value")
                or step.get("element_id") is not None or step.get("text") is not None):
            raise SayPilotError(ErrorCode.UNRESOLVABLE, "精确定位需要 window_id、role、label 和语义动作")
        # 有些应用增加同名控件时不发 AX 通知。省掉模型往返时仍需现场确认唯一性。
        data = self.get_ui_tree(
            pid=step.get("pid"), window_id=window_id, auto_vision=False, refresh=True,
        )
        if data.get("truncated") or data.get("ghost_window") or data.get("error"):
            raise SayPilotError(ErrorCode.UNRESOLVABLE, "窗口节点不完整，无法确认唯一目标")

        def matches(nodes):
            for node in nodes:
                if node["label"] == label and node["role"].casefold() == role.casefold():
                    yield node
                yield from matches(node.get("children", []))

        targets = list(matches(data["roots"]))
        if (len(targets) != 1 or not targets[0].get("enabled", True) or targets[0].get("password")
                or action not in targets[0].get("actions", ()) or not targets[0].get("id")):
            raise SayPilotError(
                ErrorCode.UNRESOLVABLE, "没有唯一可执行的同名控件", "先用 get_ui_tree(query=...) 确认目标",
            )
        return targets[0]["id"]

    @_voice_task
    @_serialized
    def act_sequence(
        self,
        steps: list[dict[str, Any]],
        allow_risky: bool = False,
        verify: bool = False,
        quiet: bool = True,
        stop_on_error: bool = True,
        observe_window_id: int | None = None,
        observe_query: str | None = None,
        task_id: str | None = None,
        action_id: str | None = None,
        confirmation_id: str | None = None,
        check_steps: bool = False,
    ) -> dict[str, Any]:
        """在**一次工具调用**里顺序执行多步动作，每步仍走完整的 act / quick 校验。

        这是流式逐句执行的 MCP 等价物：省的是模型与工具之间的往返时间，
        不是安全检查。

        每一步用下列任一形式。按完整标题定位时，角色和标题的组合必须唯一。
          {"window_id": 7, "role": "Button", "label": "保存", "action": "press"}
          {"element_id": "e3", "action": "press", "value": null}
          {"text": "向下滚动三行"}                      # 本地快命令，可不依赖模型
        可选 pid / window_id。第一步失败即停（stop_on_error 默认 true），
        后面的步骤不会执行。observe_window_id 给定时，动作结束后附带一次
        get_ui_tree（可配 observe_query 收窄）作为新的观察结果。
        """
        started = time.perf_counter()
        _validate_sequence_steps(steps)
        if not steps:
            raise SayPilotError(ErrorCode.ACTION_UNSUPPORTED, "steps 不能为空")
        if len(steps) > MAX_SEQUENCE_STEPS:
            raise SayPilotError(
                ErrorCode.ACTION_UNSUPPORTED,
                f"steps 最多 {MAX_SEQUENCE_STEPS} 步，收到 {len(steps)} 步",
                "拆成多次调用，每次执行后先重新观察界面再决定下一步",
            )

        results: list[dict[str, Any]] = []
        needs_replan = False
        stopped_early = False
        interrupted = False
        for index, step in enumerate(steps):
            step_started = time.perf_counter()
            source_step = dict(step) if isinstance(step, dict) else step
            step_action_id = (
                f"{action_id[:100]}:{index}" if action_id is not None else None
            )
            if barge_in.cancelled():
                interrupted = True
                stopped_early = True
                break
            try:
                if not isinstance(step, dict):
                    raise SayPilotError(
                        ErrorCode.ACTION_UNSUPPORTED, f"第 {index} 步必须是对象"
                    )
                if "label" in step and step.get("element_id") is None and step.get("text") is None:
                    step = {**step, "element_id": self._locate_step(step)}
                if step.get("text") is not None:
                    out = self.quick(
                        str(step["text"]), pid=step.get("pid"), window_id=step.get("window_id"),
                        allow_risky=allow_risky, quiet=quiet, verify=verify,
                        task_id=task_id, action_id=step_action_id,
                        confirmation_id=step.get("confirmation_id") or confirmation_id,
                    )
                    ok = bool(out.get("matched")) and bool(out.get("ok"))
                    entry: dict[str, Any] = {
                        "index": index, "kind": "quick", "text": step["text"],
                        "ok": ok, "result": out,
                    }
                    if not ok and not out.get("matched"):
                        entry["note"] = "未命中本地快命令，交给模型或改用 act"
                else:
                    element_id = step.get("element_id")
                    action = step.get("action")
                    if not element_id or not action:
                        raise SayPilotError(
                            ErrorCode.ACTION_UNSUPPORTED,
                            f"第 {index} 步需要 text，或 element_id 与 action",
                        )
                    out = self.act(
                        str(element_id), action, pid=step.get("pid"),
                        window_id=step.get("window_id"), value=step.get("value"),
                        allow_risky=allow_risky, verify=verify, quiet=quiet,
                        task_id=task_id, action_id=step_action_id,
                        confirmation_id=step.get("confirmation_id") or confirmation_id,
                        _fingerprint_payload=("sequence-step", index, action_id, source_step),
                    )
                    entry = {
                        "index": index, "kind": "act", "element_id": element_id,
                        "action": action, "ok": bool(out.get("ok")), "result": out,
                    }
            except SayPilotError as e:
                entry = {
                    "index": index, "ok": False,
                    "error": str(e.code), "message": e.message, "hint": e.hint,
                }
            check_failed = False
            raw_checks = (
                step.get("checks", step.get("check"))
                if isinstance(step, dict) else None
            )
            if entry.get("ok") and (raw_checks is not None or check_steps):
                try:
                    if raw_checks is None:
                        raw_checks = []
                    elif isinstance(raw_checks, dict):
                        raw_checks = [raw_checks]
                    checks = _normalize_task_checks(raw_checks)
                    result = entry.get("result") if isinstance(entry.get("result"), dict) else {}
                    receipt = result.get("receipt") if isinstance(result.get("receipt"), dict) else {}
                    check_window_id = (
                        step.get("window_id") if isinstance(step, dict) else None
                    ) or result.get("window_id") or receipt.get("window_id") or observe_window_id
                    check_pid = step.get("pid") if isinstance(step, dict) else None
                    if check_pid is None:
                        check_pid = result.get("pid")
                    if check_window_id is None and check_pid is None:
                        raise SayPilotError(
                            ErrorCode.UNRESOLVABLE,
                            f"第 {index} 步缺少用于 fresh observation 的 pid 或 window_id",
                        )
                    fresh = self.observe(
                        pid=check_pid, window_id=check_window_id, query=(
                            step.get("query") if isinstance(step, dict) else None
                        ), strategy="tree", refresh=True, compact=False,
                    )
                    usable = not (
                        fresh.get("error") or fresh.get("ghost_window") or fresh.get("truncated")
                    )
                    if usable:
                        passed, check_results = _evaluate_task_checks(
                            fresh.get("roots") or [], checks,
                        )
                    else:
                        passed = False
                        check_results = [{
                            "kind": "observation", "ok": False,
                            "error": fresh.get("error") or (
                                "TRUNCATED" if fresh.get("truncated") else "GHOST_WINDOW"
                            ),
                        }]
                    entry["checks"] = check_results
                    entry["observed"] = {
                        "channel": fresh.get("channel"),
                        "window_id": fresh.get("window_id", check_window_id),
                        "node_count": fresh.get("node_count", 0),
                        "truncated": bool(fresh.get("truncated")),
                    }
                    entry["step_done"] = bool(passed)
                    entry["needs_replan"] = not passed
                    check_failed = not passed
                except SayPilotError as exc:
                    entry["checks"] = [{
                        "kind": "observation", "ok": False,
                        "error": str(exc.code), "message": exc.message,
                    }]
                    entry["step_done"] = False
                    entry["needs_replan"] = True
                    check_failed = True
            else:
                entry["checks"] = []
                entry["step_done"] = False
                entry["needs_replan"] = False
            needs_replan = needs_replan or bool(entry.get("needs_replan"))
            entry["elapsed_ms"] = round((time.perf_counter() - step_started) * 1000, 1)
            results.append(entry)
            if entry.get("error") == str(ErrorCode.VOICE_INTERRUPTED):
                results.pop()
                interrupted = True
                stopped_early = True
                break
            if barge_in.cancelled():
                interrupted = True
                stopped_early = index < len(steps) - 1
                break
            if check_failed:
                stopped_early = index < len(steps) - 1
                break
            if not entry["ok"] and stop_on_error:
                stopped_early = index < len(steps) - 1
                break

        out: dict[str, Any] = {
            "ok": (
                bool(results) and all(r["ok"] for r in results)
                and not interrupted and not stopped_early and not needs_replan
            ),
            "executed": len(results),
            "total": len(steps),
            "stopped_early": stopped_early,
            "step_done": [bool(item.get("step_done")) for item in results],
            "checks": [item.get("checks", []) for item in results],
            "needs_replan": needs_replan,
            "steps": results,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        }
        if interrupted:
            out.update(
                interrupted=True,
                error=str(ErrorCode.VOICE_INTERRUPTED),
                message="用户已经开口插话，后续步骤没有执行",
                hint="不要继续旧计划；等待并处理新的语音指令",
            )
        if observe_window_id is not None and not interrupted:
            try:
                snap = self.observe(window_id=observe_window_id, query=observe_query,
                                    strategy="tree", refresh=True)
                snap.pop("image_path", None)
                out["snapshot"] = snap
            except SayPilotError as exc:
                # 操作可能已经成功。复查失败不能抹掉动作结果并诱发重放。
                out["snapshot"] = exc.to_dict()
            out["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
        return out

    def voice_listen(
        self,
        max_seconds: float = 15.0,
        language: str | None = None,
        execute: bool = True,
        allow_risky: bool = False,
    ) -> dict[str, Any]:
        """录一句话 → 转写 → 本地快命令；不是快命令就标记 ``needs_model``。

        语音/转写依赖（sounddevice、whisper.cpp 或 OpenAI 兼容转写接口）在这一层
        转成 ``SayPilotError``，让 MCP 返回统一的 ``{error, message, hint}``。
        识别未命中的句子不在这里调模型：宿主 agent 自己就是模型。
        """
        from .voice.capture import MicError
        from .voice.pipeline import VoiceSession, listen_once
        from .voice.stt import SttConfig, SttError, TranscriptionClient
        from .plugin_config import ConfigError

        try:
            seconds = float(max_seconds)
        except (TypeError, ValueError):
            seconds = 15.0
        seconds = max(1.0, min(seconds, 60.0))
        session: VoiceSession | None = None
        try:
            session = VoiceSession(
                TranscriptionClient(SttConfig.from_env(language=language)), language=language,
                session_key=self.session_key,
            )
            return listen_once(
                self, session=session, max_seconds=seconds,
                execute=execute, allow_risky=allow_risky,
                session_key=self.session_key,
            )
        except MicError as e:
            raise SayPilotError(
                ErrorCode.PLATFORM_UNSUPPORTED, str(e),
                e.hint or "pip install 'say-pilot[voice]'",
            ) from e
        except SttError as e:
            raise SayPilotError(
                ErrorCode.INTERNAL, str(e),
                e.hint or "检查 SAY_PILOT_STT_BASE_URL 与 SAY_PILOT_STT_API_KEY",
            ) from e
        except ConfigError as e:
            raise SayPilotError(
                ErrorCode.INTERNAL, str(e),
                e.hint or "检查 say-pilot.conf 的 STT/TTS 配置",
            ) from e
        finally:
            if session is not None:
                session.close()

    @_voice_task
    def voice_speak(self, text: str) -> dict[str, Any]:
        """按 TTS 配置朗读文本；被用户打断不算失败，返回 interrupted。"""
        from .plugin_config import ConfigError
        from .voice import echo, tts as voice_tts
        from .voice.tts import TtsConfig

        content = str(text or "").strip()
        if not content:
            raise SayPilotError(ErrorCode.ACTION_UNSUPPORTED, "朗读文本不能为空")
        barge_in.check()
        try:
            config = TtsConfig.from_env()
        except ConfigError as e:
            raise SayPilotError(
                ErrorCode.INTERNAL, str(e),
                e.hint or "检查 say-pilot.conf 的 TTS 配置",
            ) from e
        started = time.time()
        voice_tts.last_error = ""
        voice_tts.last_error_hint = ""
        with voice_tts.session_scope(self.session_key), voice_tts.track_speech(config) as report:
            barge_in.check()
            spoken = voice_tts.speak(content, voice=config.voice)
        from_voice = barge_in.cancelled()
        if not spoken or from_voice:
            if from_voice or report.interrupted or echo.interrupted_since(
                started, owner=self.session_key or barge_in.DEFAULT_SESSION_KEY,
            ):
                out = {
                    "ok": True,
                    "spoken": False,
                    "interrupted": True,
                    "barge_in": from_voice,
                    "tts": report.public_dict(),
                    "chars": len(content),
                }
                if from_voice:
                    out["hint"] = "用户已语音插话，停止旧任务并等待新的语音指令"
                return out
            detail = report.error if report.engine else voice_tts.last_error
            raise SayPilotError(
                ErrorCode.PLATFORM_UNSUPPORTED,
                "TTS 朗读失败" + (f"：{detail}" if detail else ""),
                (report.hint if report.engine else voice_tts.last_error_hint)
                or (
                    "确认系统具备 say（macOS）或 System.Speech（Windows）；"
                    "云端或第三方接口设置 SAY_PILOT_TTS_PROVIDER = \"api\"，"
                    "并检查 SAY_PILOT_TTS_BASE_URL、SAY_PILOT_TTS_API_KEY、"
                    "SAY_PILOT_TTS_MODEL 与 SAY_PILOT_TTS_VOICE"
                ),
            )
        return {
            "ok": True,
            "spoken": True,
            "tts": report.public_dict(),
            "chars": len(content),
        }

    def voice_next(self, wait_seconds: float = 30.0) -> dict[str, Any]:
        """等待悬浮语音窗的下一条转写，让同一 agent 会话持续接收语音。

        队列只在本机；没有语音时最多等待 ``wait_seconds`` 秒（上限 60），
        期间不调用 STT 或 LLM。悬浮窗暂停 / 未启动时返回可读错误。
        """
        from .voice.inbox import read_events

        try:
            wait = float(wait_seconds)
        except (TypeError, ValueError):
            wait = 30.0
        wait = max(0.0, min(wait, 60.0))
        deadline = time.monotonic() + wait
        key = self.session_key

        while True:
            events = read_events(session_key=key)
            latest_index: int | None = None
            session_id: str | None = None
            for index, event in enumerate(events):
                if event.get("type") == "session_start" and event.get("session"):
                    latest_index = index
                    session_id = str(event["session"])

            if latest_index is None or session_id is None:
                if time.monotonic() >= deadline:
                    return {
                        "ok": False, "error": "NOT_LISTENING", "listening": False,
                        "hint": "在悬浮窗点击“开始监听”后再调用 voice_next",
                    }
                time.sleep(0.15)
                continue

            with self._voice_inbox_lock:
                previous_session = self._voice_inbox_cursors.get(key, ("", 0))[0]
            if previous_session != session_id:
                self.task_runtime.resume(key, up_to="stop")

            while True:
                with self._voice_inbox_lock:
                    previous, cursor = self._voice_inbox_cursors.get(key, ("", 0))
                    if previous != session_id or cursor <= latest_index:
                        cursor = latest_index + 1
                    if cursor >= len(events):
                        break
                    event = events[cursor]
                    self._voice_inbox_cursors[key] = (session_id, cursor + 1)
                if event.get("session") != session_id:
                    continue
                kind = event.get("type")
                if kind == "transcript":
                    text = str(event.get("text") or "").strip()
                    if not text:
                        continue
                    event_generation = event.get("generation", 0)
                    if not barge_in.release(key, generation=event_generation):
                        continue
                    self.task_runtime.release_voice_hold(key, event_generation)
                    matched = bool(event.get("matched"))
                    return {
                        "ok": bool(event.get("ok", True)),
                        "transcript": text,
                        "matched": matched,
                        "needs_model": not matched,
                        "source": "widget",
                        "session": session_id,
                        "listening": True,
                    }
                if kind == "session_paused":
                    self.task_runtime.pause(
                        key, "stop", "悬浮窗已暂停监听", invalidate=True,
                    )
                    self._invalidate_observation("session_paused")
                    return {
                        "ok": False, "error": "PAUSED", "paused": True,
                        "listening": False, "session": session_id,
                        "hint": "悬浮窗已暂停监听；需要继续时重新点击开始监听",
                    }

            last = events[-1]
            if last.get("type") == "session_paused" and last.get("session") == session_id:
                self.task_runtime.pause(
                    key, "stop", "悬浮窗已暂停监听", invalidate=True,
                )
                self._invalidate_observation("session_paused")
                return {
                    "ok": False, "error": "PAUSED", "paused": True,
                    "listening": False, "session": session_id,
                    "hint": "悬浮窗已暂停监听；需要继续时重新点击开始监听",
                }
            if time.monotonic() >= deadline:
                return {
                    "ok": False, "error": "NO_SPEECH", "listening": True,
                    "session": session_id,
                    "hint": "暂时没有新的语音；继续监听请再次调用 voice_next",
                }
            time.sleep(0.15)

    def voice_auto_start(
        self,
        thread_id: str | None = None,
        language: str | None = None,
    ) -> dict[str, Any]:
        """开启后台连续语音监听：每句话自动转写后作为用户消息进入当前会话。"""
        from .voice import auto

        tid = str(thread_id or "").strip() or self.voice_thread_id()
        self.task_runtime.resume(self._session_token(), up_to="stop")
        return auto.start(
            thread_id=tid,
            language=language,
            session_key=self._session_key,
            project=self.voice_project(),
        )

    @staticmethod
    def voice_project() -> str:
        from .voice import session as voice_session

        return voice_session.session_label()

    def voice_auto_stop(self) -> dict[str, Any]:
        """结束后台连续语音监听守护进程。"""
        from .voice import auto

        result = auto.stop(self.session_key, thread_id=self.voice_thread_id())
        self.task_runtime.pause(
            self._session_token(), "stop", "后台语音监听已停止", invalidate=True,
        )
        self._invalidate_observation("session_paused")
        return result

    def voice_auto_status(self) -> dict[str, Any]:
        """查看后台连续语音监听的状态。"""
        from .voice import auto

        return auto.status(self.session_key, thread_id=self.voice_thread_id())

    def begin_task(self, goal: str) -> dict[str, Any]:
        """开启显式任务；新指令会取消旧任务并推进会话 epoch。"""
        if not isinstance(goal, str) or not goal.strip():
            raise SayPilotError(ErrorCode.UNRESOLVABLE, "goal 不能为空")
        self.interaction_monitor.observe()
        task = self.task_runtime.begin_task(self._session_token(), goal)
        self._invalidate_observation("task_epoch")
        return {"ok": True, **task.to_dict()}

    def task_status(self, task_id: str | None = None) -> dict[str, Any]:
        status = self.task_runtime.status(self._session_token(), task_id)
        persistence = self.task_runtime.persistence_status()
        saved_path = persistence.pop("path", None)
        persistence["path_digest"] = (
            task_runtime.TaskRuntime.fingerprint(saved_path)[:16] if saved_path else None
        )
        observation = self._observation_cache.snapshot(recent=1)
        latest_observation = observation["recent"][-1] if observation["recent"] else None
        return {
            "ok": True,
            **status,
            "diagnostics": {
                "persistence": persistence,
                "session": self.task_runtime.ledger.summary(self._session_token()),
                "runtime": self.task_runtime.diagnostics(self._session_token(), task_id),
                "latest_observation": latest_observation,
                "observation_cache": {
                    key: value for key, value in observation.items() if key != "recent"
                },
                "ocr_cache": self._ocr_cache.snapshot(),
            },
        }

    def finish_task(self, task_id: str | None = None) -> dict[str, Any]:
        task = self.task_runtime.finish_task(self._session_token(), task_id)
        return {"ok": True, **task.to_dict()}

    def stop_task(
        self, task_id: str | None = None, reason: str = "user_stop",
    ) -> dict[str, Any]:
        task = self.task_runtime.cancel_task(
            self._session_token(), task_id, reason or "user_stop",
        )
        self._invalidate_observation("task_epoch")
        return {"ok": True, **task.to_dict()}

    def confirm_action(
        self, element_id: str | None = None, action: str = "",
        task_id: str | None = None, uses: int = 1, ttl: float = 90.0,
        text: str | None = None, pid: int | None = None,
        window_id: int | None = None,
    ) -> dict[str, Any]:
        """为已观察目标或 quick 命令签发短期、有限次数确认票据。"""
        target_fingerprint: str
        record: task_runtime.HandleRecord | None = None
        if element_id:
            record = self._validate_runtime_handle(element_id)
            if record is None:
                raise SayPilotError(
                    ErrorCode.STALE_ELEMENT, f"元素 {element_id} 没有可确认的运行时句柄",
                    "重新调用 get_ui_tree 后再确认",
                )
            target_fingerprint = record.target_identity
            window_id = record.window_id
        elif text:
            platform = "mac" if plat.MACOS else "win"
            intent = instant.parse_command(text, platform=platform, browser=False)
            if intent is None:
                intent = instant.parse_command(text, platform=platform, browser=True)
                if intent is not None:
                    win = self._quick_window(pid, window_id)
                    if not self._pid_is_browser(win.pid):
                        raise SayPilotError(ErrorCode.UNRESOLVABLE, "quick 命令目标不是已识别的浏览器")
                else:
                    raise SayPilotError(ErrorCode.UNRESOLVABLE, "text 不是可确认的 quick 命令")
            else:
                win = self._quick_window(pid, window_id)
            bounds = win.bounds
            if intent.kind == "click":
                point = coords.pointer_position()
                if point is None:
                    raise SayPilotError(ErrorCode.PLATFORM_UNSUPPORTED, "读取不到当前指针位置，无法确认点击目标")
                bounds = Rect(point.x - 1.0, point.y - 1.0, 2.0, 2.0)
            if intent.kind == "repeat":
                raise SayPilotError(ErrorCode.UNRESOLVABLE, "再来一次需要先重新确认具体滚动命令")
            window_id = win.window_id
            target_fingerprint = task_runtime.TaskRuntime.fingerprint((
                "quick-target", self._session_token(), win.pid, win.window_id,
                intent.kind, intent.action, intent.value, intent.label,
                bounds.to_dict(),
            ))
            action = intent.action
        else:
            raise SayPilotError(ErrorCode.UNRESOLVABLE, "确认票据需要 element_id 或 text")
        if not action:
            raise SayPilotError(ErrorCode.UNRESOLVABLE, "确认票据需要 action")
        status = self.task_runtime.status(self._session_token(), task_id)
        selected = task_id or status.get("task_id")
        if not selected:
            raise SayPilotError(ErrorCode.UNRESOLVABLE, "确认危险动作前必须先调用 begin_task")
        grant = self.task_runtime.issue_confirmation(
            self._session_token(), selected, window_id=window_id,
            target_fingerprint=target_fingerprint, action=str(action),
            uses=uses, ttl=ttl,
        )
        return {"ok": True, **grant.to_dict()}

    @_voice_task
    @_serialized
    def verify_task(
        self,
        task_id: str | None = None,
        checks: list[dict[str, Any]] | None = None,
        pid: int | None = None,
        window_id: int | None = None,
        max_nodes: int | None = None,
        max_depth: int | None = None,
        text_limit: int | None = None,
    ) -> dict[str, Any]:
        """重新观察当前界面并按条件验证目标；调用方不能直接声明 checks_passed。"""
        normalized = _normalize_task_checks(checks)
        status = self.task_runtime.status(self._session_token(), task_id)
        if status.get("task_id") is None:
            raise SayPilotError(ErrorCode.UNRESOLVABLE, "当前会话还没有任务", "先调用 begin_task")
        receipts = status.get("receipts") or []
        receipt_windows = [
            item.get("window_id") for item in receipts
            if isinstance(item, dict) and isinstance(item.get("window_id"), int)
        ]
        if window_id is None and receipt_windows:
            window_id = receipt_windows[-1]
        elif window_id is not None and receipt_windows and window_id not in receipt_windows:
            raise SayPilotError(
                ErrorCode.STALE_EVIDENCE, "验证窗口不属于该任务的动作回执",
                "对任务实际操作过的窗口重新观察，或开始一个绑定新窗口的任务",
            )
        if pid is None and window_id is None:
            raise SayPilotError(
                ErrorCode.UNRESOLVABLE, "验证任务需要 window_id 或 pid",
                "传入任务目标窗口，服务端会重新观察后再判断",
            )

        started = time.perf_counter()
        try:
            data = self.get_ui_tree(
                pid=pid, window_id=window_id, auto_vision=False, refresh=True,
                max_nodes=max_nodes, max_depth=max_depth, text_limit=text_limit,
            )
        except SayPilotError as exc:
            if exc.code in (ErrorCode.SESSION_RESET, ErrorCode.VOICE_INTERRUPTED):
                raise
            evidence = self.task_runtime.record_observation(
                self._session_token(), kind="verification_error", pid=pid,
                window_id=window_id, fingerprint=task_runtime.TaskRuntime.fingerprint(
                    (str(exc.code), exc.message)
                ), metadata={"error": str(exc.code)}, ttl=ID_TTL_SEC,
            )
            checks_out = [{"kind": "observation", "ok": False, "error": str(exc.code)}]
            task = self.task_runtime.verify_task(
                self._session_token(), task_id, evidence, False, checks_out,
            )
            return {
                "ok": False, **task.to_dict(), "checks": checks_out,
                "evidence_id": evidence.evidence_id,
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
            }

        observed_pid = data.get("pid", pid)
        observed_window = data.get("window_id", window_id)
        evidence = self.task_runtime.record_observation(
            self._session_token(), kind="verification_snapshot",
            pid=observed_pid, window_id=observed_window,
            fingerprint=task_runtime.TaskRuntime.fingerprint((
                data.get("channel"), observed_window, data.get("node_count"),
                data.get("truncated"), data.get("roots", []),
            )),
            metadata={
                "channel": data.get("channel"),
                "truncated": bool(data.get("truncated")),
                "node_count": data.get("node_count", 0),
            },
            ttl=ID_TTL_SEC,
        )
        usable = not (
            data.get("error") or data.get("ghost_window") or data.get("truncated")
        )
        review_record: dict[str, Any] | None = None
        if usable:
            if normalized:
                passed, checks_out = _evaluate_task_checks(data.get("roots") or [], normalized)
            else:
                decision = self.reviewer.review(
                    str(status.get("goal") or ""), _review_observation(data),
                )
                review_record = decision.to_dict()
                passed = decision.approved
                checks_out = [{
                    "kind": "reviewer", "ok": passed,
                    "outcome": decision.outcome, "reason": decision.reason,
                }]
        else:
            passed = False
            checks_out = [{
                "kind": "observation", "ok": False,
                "error": data.get("error") or (
                    "TRUNCATED" if data.get("truncated") else "GHOST_WINDOW"
                ),
            }]
        task = self.task_runtime.verify_task(
            self._session_token(), task_id, evidence, passed, checks_out,
            review=review_record,
        )
        return {
            "ok": passed, **task.to_dict(), "checks": checks_out,
            "evidence_id": evidence.evidence_id,
            "observed": {
                "channel": data.get("channel"), "window_id": observed_window,
                "node_count": data.get("node_count", 0),
                "truncated": bool(data.get("truncated")),
            },
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        }

    @staticmethod
    def _coerce_action_result(raw: Any) -> dict[str, Any]:
        if isinstance(raw, ActionResult):
            return raw.to_dict()
        if isinstance(raw, dict):
            return dict(raw)
        converter = getattr(raw, "to_dict", None)
        if callable(converter):
            try:
                converted = converter()
            except Exception:  # noqa: BLE001 - 兼容测试替身与第三方结果对象
                converted = None
            if isinstance(converted, dict):
                return dict(converted)
        elapsed = getattr(raw, "elapsed_ms", 0.0)
        change = getattr(raw, "change", None)
        return {
            "ok": getattr(raw, "ok", False) is True,
            "element_id": value if isinstance((value := getattr(raw, "element_id", "")), str) else "",
            "action": value if isinstance((value := getattr(raw, "action", "")), str) else "",
            "channel": value if isinstance((value := getattr(raw, "channel", "")), str) else "",
            "elapsed_ms": float(elapsed) if isinstance(elapsed, (int, float)) else 0.0,
            "degraded": getattr(raw, "degraded", False) is True,
            **({"uncertain": True} if getattr(raw, "uncertain", False) is True else {}),
            **({"detail": value} if isinstance((value := getattr(raw, "detail", "")), str) and value else {}),
            **({"change": dict(change)} if isinstance(change, dict) else {}),
        }

    def _run_task_action(
        self,
        *,
        fingerprint: str,
        call: Any,
        task_id: str | None,
        action_id: str | None,
        goal: str,
        window_id: int | None,
        element_id: str | None,
        action: str,
        target_fingerprint: str | None = None,
        before_fingerprint: str | None = None,
        dangerous: bool = False,
        authorized: bool = False,
    ) -> dict[str, Any]:
        execution, replay = self.task_runtime.begin_action(
            self._session_token(), action_id=action_id, fingerprint=fingerprint,
            task_id=task_id, goal=goal, window_id=window_id,
            element_id=element_id, action=action,
            target_fingerprint=target_fingerprint, before_fingerprint=before_fingerprint,
            dangerous=dangerous,
            authorized=authorized,
        )
        if replay is not None:
            return replay
        assert execution is not None
        try:
            with task_runtime.execution_scope(execution):
                result = self._coerce_action_result(call())
                return self.task_runtime.complete_action(execution, result)
        except Exception as exc:
            self.task_runtime.fail_action(execution, exc)
            raise

    def _validate_runtime_handle(self, element_id: str) -> task_runtime.HandleRecord | None:
        sid = self._session_token()
        owner = self._handle_sessions.get(element_id)
        if owner is not None and owner != sid:
            raise SayPilotError(
                ErrorCode.SESSION_RESET, f"元素 {element_id} 属于另一个会话",
                "在当前会话重新观察界面并获取新的编号",
            )
        try:
            record = self.task_runtime.validate_handle(sid, element_id)
        except SayPilotError as exc:
            if exc.code is ErrorCode.STALE_ELEMENT:
                self._prune_ids()
                if "超过句柄有效期" in exc.message:
                    raise SayPilotError(
                        ErrorCode.STALE_ELEMENT,
                        f"元素 {element_id} 的缓存已超过 {ID_TTL_SEC:.0f}s",
                        "重新调用 get_ui_tree 获取最新的编号",
                    ) from exc
            raise
        if (record is not None and record.pid is not None and record.channel != "cdp"
                and element_id not in self._id_scope
                and element_id not in self._cdp_refs):
            self._id_scope[element_id] = (
                (record.pid, record.window_id), time.time(),
            )
        if (record is not None and record.window_id is not None
                and record.metadata.get("window_bounds") is not None):
            try:
                window = win_mod.get_window(record.window_id)
            except SayPilotError as exc:
                raise SayPilotError(
                    ErrorCode.STALE_EVIDENCE, f"句柄 {element_id} 所属窗口已不可用",
                    "重新观察目标窗口并获取新的编号",
                ) from exc
            record = self.task_runtime.validate_handle(sid, element_id, window=window)
        return record

    @_voice_task
    @_serialized
    def act(
        self,
        element_id: str,
        action: Action,
        pid: int | None = None,
        window_id: int | None = None,
        value: str | None = None,
        allow_risky: bool = False,
        verify: bool = False,
        quiet: bool = True,
        task_id: str | None = None,
        action_id: str | None = None,
        confirmation_id: str | None = None,
        _fingerprint_payload: Any = None,
    ) -> dict[str, Any]:
        barge_in.check()
        fingerprint = task_runtime.TaskRuntime.fingerprint(
            _fingerprint_payload if _fingerprint_payload is not None else (
                "act", self._session_token(), pid, window_id, element_id,
                str(action), value, allow_risky, verify, quiet, confirmation_id,
            )
        )
        replay = self.task_runtime.replay_action(
            self._session_token(), action_id=action_id,
            fingerprint=fingerprint, task_id=task_id,
        )
        if replay is not None:
            return replay
        record = self._validate_runtime_handle(element_id)
        receipt_window_id = window_id
        if receipt_window_id is None and record is not None and record.window_id is not None:
            # 回执记录动作真正落在哪个窗口，verify_task 才能据此重新观察。
            # 只影响回执元数据，不改 _act_inner 收到的参数（旧路径依赖它为 None 时的判定）。
            receipt_window_id = record.window_id
        target_fingerprint = record.target_identity if record is not None else None
        label = str(record.metadata.get("label", "")) if record is not None else ""
        policy_target = {
            "label": label,
            "role": record.metadata.get("role", "Unknown") if record is not None else "Unknown",
        }
        policy_decision = policy.authorize_action(
            policy_target, action=str(action), allow_risky=False,
        )
        dangerous = policy_decision.rule is not None
        effective_allow_risky = allow_risky
        authorized = False
        if dangerous and allow_risky and task_id is not None:
            if not confirmation_id:
                raise SayPilotError(
                    ErrorCode.RISKY_BLOCKED,
                    "显式任务中的危险动作需要绑定 confirmation_id",
                    "先调用 confirm_action，并只把票据用于同一窗口和目标",
                )
            self.task_runtime.consume_confirmation(
                self._session_token(), confirmation_id, task_id=task_id,
                window_id=receipt_window_id, target_fingerprint=target_fingerprint or "",
                action=str(action),
            )
            authorized = True
        if record is not None and record.channel == "cdp":
            decision = policy.authorize_action(
                policy_target, action=str(action), allow_risky=effective_allow_risky,
            )
            if decision.outcome is policy.Authorization.REFUSE:
                raise SayPilotError(ErrorCode.MODE_BLOCKED, decision.reason, decision.hint)
            if decision.outcome is policy.Authorization.CONFIRM:
                raise SayPilotError(ErrorCode.RISKY_BLOCKED, decision.reason, decision.hint)
        before_fingerprint = None
        if record is not None and record.evidence_id:
            evidence = self.task_runtime.evidence_for(
                self._session_token(), record.evidence_id,
            )
            if evidence is not None:
                before_fingerprint = evidence.fingerprint
        return self._run_task_action(
            fingerprint=fingerprint,
            call=lambda: self._act_inner(
                element_id, action, pid, window_id, value,
                effective_allow_risky, verify, quiet,
            ),
            task_id=task_id, action_id=action_id,
            goal=f"{action}:{element_id}", window_id=receipt_window_id,
            element_id=element_id, action=str(action),
            target_fingerprint=target_fingerprint, dangerous=dangerous,
            before_fingerprint=before_fingerprint,
            authorized=authorized or (allow_risky and task_id is None),
        )

    def _act_inner(
        self,
        element_id: str,
        action: Action,
        pid: int | None = None,
        window_id: int | None = None,
        value: str | None = None,
        allow_risky: bool = False,
        verify: bool = False,
        quiet: bool = True,
    ) -> dict[str, Any]:
        barge_in.check()
        # element_id 优先于调用方给出的 pid/window：ID 是采集时分配的，
        # 天然绑定到当时的窗口，跨窗口误用应直接在这里纠正而不是解析到别的元素。
        # CDP 节点不走 dispatcher：DOM 层动作不产生系统级输入，
        # 也不需要前台窗口/边界校验（元素在页面里的位置由浏览器负责）。
        # 必须先清理再分发：纯 CDP / 纯视觉会话不会经过 _bind，
        # 只有 act 这条路径能清。否则长时间运行后两张句柄表只增不减，
        # 过期句柄还会一直看着像有效句柄。
        self._invalidate_observation()
        self._prune_ids()
        if element_id in self._cdp_refs:
            return self._cdp_act(element_id, action, value)

        bound_scope = self._id_scope.get(element_id)
        if bound_scope is not None:
            pid, window_id = bound_scope[0]
        elif pid is None and window_id is None and _looks_like_id(element_id):
            # 能看出「这是一个采集时分配的 ID」，但绑定已经不在表里了。
            # 报 UNRESOLVABLE（「pid 与 window_id 至少提供一个」）会把排查方向
            # 引到参数写法上，而真实原因是快照过期——两张表都是 30 秒。
            #
            # 这里必须自己记审计：dispatcher 在下一行之后才接手，
            # 而这条路径根本到不了它那里。不记的话，「拿着过期句柄去点
            # 已经关闭的标签页 / 已重建的窗口」就是审计里唯一看不见的一类尝试。
            audit.record(
                "blocked", element_id=element_id, action=str(action),
                value=audit.redact(str(action), value),
                error=str(ErrorCode.STALE_ELEMENT),
                message="句柄绑定不存在或已过期",
            )
            raise SayPilotError(
                ErrorCode.STALE_ELEMENT,
                f"元素 {element_id} 的绑定不存在或已超过 {ID_TTL_SEC:.0f}s",
                "重新调用 get_ui_tree（或 register_points）获取新的编号",
            )
        elif pid is None:
            if window_id is None:
                audit.record(
                    "blocked", element_id=element_id, action=str(action),
                    value=audit.redact(str(action), value),
                    error=str(ErrorCode.UNRESOLVABLE),
                    message="pid 与 window_id 均未提供",
                )
                raise SayPilotError(
                    ErrorCode.UNRESOLVABLE, "pid 与 window_id 至少提供一个"
                )
            pid = win_mod.get_window(window_id).pid

        barge_in.check()
        return self.dispatcher.act(
            pid=pid,
            window_id=window_id,
            element_id=element_id,
            action=action,
            value=value,
            allow_risky=allow_risky,
            verify=verify,
            quiet=quiet,
        ).to_dict()


# ---------------------------------------------------------------------------
# MCP server 入口
# ---------------------------------------------------------------------------


#: 用户仅用 ``@`` 提及本插件时，模型必须立刻执行的动作。写进 MCP 服务级说明，
#: 这样即使模型没读 SKILL.md（或读错了路径），也不会把提及当成普通对话去做别的事。
VOICE_MENTION_INSTRUCTIONS = (
    "语音监听：用户 @ 提及本插件（消息里出现 plugin://say-pilot… 链接，或只有插件名）时，"
    "第一步必须调用 voice_auto_start()，不要先读技能文件、不要反问、不要操作窗口、"
    "不要继续上一轮的其它任务；成功后只回一句“已开始监听，直接说话就行；"
    "说「停止监听」结束”，并结束本轮回复。"
)


def build_server(*, enable_voice_widget: bool = False):  # pragma: no cover - 需要 mcp 依赖
    try:
        from mcp.server.mcpserver import MCPServer, Image
        from mcp_types import ToolAnnotations
    except ModuleNotFoundError:
        from mcp.server.fastmcp import FastMCP as _FastMCP
        from mcp.server.fastmcp import Image
        from mcp.types import ToolAnnotations as _ToolAnnotations

        class _ToolCallResult(list):
            """兼容旧测试与宿主的内容列表，同时保留 MCP 序列语义。"""

            is_error = False

            @property
            def content(self):
                return self

        class ToolAnnotations(_ToolAnnotations):
            def __init__(
                self,
                *,
                read_only_hint: bool | None = None,
                destructive_hint: bool | None = None,
                idempotent_hint: bool | None = None,
                open_world_hint: bool | None = None,
                **kwargs,
            ):
                super().__init__(
                    readOnlyHint=read_only_hint,
                    destructiveHint=destructive_hint,
                    idempotentHint=idempotent_hint,
                    openWorldHint=open_world_hint,
                    **kwargs,
                )

            @property
            def read_only_hint(self):
                return self.readOnlyHint

            @property
            def destructive_hint(self):
                return self.destructiveHint

            @property
            def idempotent_hint(self):
                return self.idempotentHint

            @property
            def open_world_hint(self):
                return self.openWorldHint

        class MCPServer(_FastMCP):
            def __init__(self, *, name: str, title: str | None = None, instructions: str | None = None):
                del title
                super().__init__(name=name, instructions=instructions)

            async def call_tool(self, name: str, arguments: dict[str, Any]):
                result = await super().call_tool(name, arguments)
                if isinstance(result, list) and not isinstance(result, _ToolCallResult):
                    return _ToolCallResult(result)
                if hasattr(result, "isError") and not hasattr(result, "is_error"):
                    try:
                        setattr(
                            result.__class__,
                            "is_error",
                            property(lambda value: bool(value.isError)),
                        )
                    except Exception:  # pragma: no cover - 仅兼容旧 MCP 对象
                        pass
                return result

    platform_title = "macOS 桌面自动化" if plat.MACOS else "Windows 桌面自动化"
    platform_instructions = VOICE_MENTION_INSTRUCTIONS + (
        "以 Accessibility 树为主路径操作 macOS 界面。"
        "窗口未知时用 list_windows，按需 get_ui_tree 取节点后用 act 操作，编号有效期 30 秒。"
        "需要打开应用或 URL 时调用 open_target（可用 app 指定 Chrome 等应用），不要依赖 shell 的 open 命令。"
        if plat.MACOS
        else (
            "Windows 上的主路径是 UI Automation 语义通道：list_windows 找窗口 → "
            "get_ui_tree（can_uia() 为真时自动返回 channel=\"uia\" 的节点树）→ "
            "act 按 e* 编号执行 press / set_value / focus / increment / decrement。"
            "UIA 动作是纯 IPC，不会把鼠标键盘投进系统事件流，也不要求窗口在前台。"
            "需要看图时用 force_vision，随后用 register_points 登记位置。"
            "浏览器页面优先走 CDP（需开 --remote-debugging-port）。"
            "元素 ID 有 30 秒有效期，过期需重新取树。"
        )
    )

    platform_instructions += (
        "明确快命令直接 quick。已知唯一角色和完整标题优先 act_sequence 合并定位、操作与复查，其他按名称 query。"
        "get_ui_tree 默认返回精简节点，复杂界面会权衡耗时、调用次数和 token。"
        "只看局部传 region，只需节点传 strategy=tree，纯视觉任务传 force_vision=true。"
    )
    app = MCPServer(
        name="say-pilot",
        title=platform_title,
        instructions=platform_instructions,
    )
    voice_session_key: str | None = None
    if enable_voice_widget:
        import atexit

        from .voice import session as voice_session
        from .voice.widget_host import VoiceWidgetHost, widget_activity_middleware

        widget_host = VoiceWidgetHost(
            session_label=voice_session.session_label(),
            panel=True,
        )
        atexit.register(widget_host.stop)
        widget_middleware = widget_activity_middleware(widget_host)
        if hasattr(app, "middleware"):
            # 旧版 MCPServer 暴露了请求中间件列表。
            app.middleware.append(widget_middleware)
        else:
            # 新版 FastMCP 不再暴露该列表，包装底层 tools/call 处理器，
            # 保持悬浮窗的会话登记与线程上下文行为。
            from types import SimpleNamespace

            from mcp.types import CallToolRequest

            handlers = getattr(getattr(app, "_mcp_server", None), "request_handlers", {})
            original_handler = handlers.get(CallToolRequest)
            if original_handler is not None:
                async def handle_tool_request(request):
                    raw_meta = getattr(request.params, "meta", None)
                    if hasattr(raw_meta, "model_dump"):
                        raw_meta = raw_meta.model_dump(exclude_none=True)
                    context = SimpleNamespace(
                        method="tools/call",
                        params={"name": request.params.name},
                        meta=raw_meta,
                    )

                    async def call_next(_context):
                        return await original_handler(request)

                    return await widget_middleware(context, call_next)

                handlers[CallToolRequest] = handle_tool_request
    elif not hasattr(app, "middleware"):
        # FastMCP 旧版本没有公开请求中间件列表。没有语音浮窗时仍需把
        # tools/call 的 _meta.threadId 绑定到当前 contextvar，否则不同
        # WebSocket 连接会错误地共享默认任务会话。
        from mcp.types import CallToolRequest

        from .voice import session as voice_session

        handlers = getattr(getattr(app, "_mcp_server", None), "request_handlers", {})
        original_handler = handlers.get(CallToolRequest)
        if original_handler is not None:
            async def handle_tool_request(request):
                raw_meta = getattr(request.params, "meta", None)
                if hasattr(raw_meta, "model_dump"):
                    raw_meta = raw_meta.model_dump(exclude_none=True, by_alias=True)
                thread_id = voice_session.extract_thread_id(raw_meta)
                context_token = voice_session.set_current_thread_id(thread_id)
                try:
                    return await original_handler(request)
                finally:
                    voice_session.reset_current_thread_id(context_token)

            handlers[CallToolRequest] = handle_tool_request
    cu = SayPilot(session_key=voice_session_key)
    from mcp.types import CallToolResult, TextContent

    def wrap(fn):
        """统一错误转换：把 SayPilotError 转成可读文本返回给模型。"""
        def inner(*a, **kw):
            try:
                return fn(*a, **kw)
            except SayPilotError as e:
                return CallToolResult(
                    content=[TextContent(
                        type="text",
                        text=json.dumps(e.to_dict(), ensure_ascii=False, indent=2),
                    )],
                    isError=True,
                )
        return inner

    @app.tool(annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True))
    def permissions() -> dict:
        """检查辅助功能与屏幕录制权限是否已授予。"""
        return cu.permissions()

    @app.tool(annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True))
    def list_windows(include_offscreen: bool = False) -> list:
        """列出可操作的窗口（窗口 ID、进程、应用名、标题、逻辑坐标边界）。"""
        return cu.list_windows(include_offscreen)

    @app.tool(annotations=ToolAnnotations(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    ))
    def open_target(target: str, app: str | None = None) -> dict:
        """打开应用、文件或 URL；app 可指定用于打开的应用（如 Google Chrome）。"""
        return wrap(cu.open_target)(target, app)

    @app.tool(annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=False))
    def begin_task(goal: str) -> dict:
        """开始一个显式任务。新任务会取消本会话旧任务并推进 epoch，使旧句柄失效。

        返回 task_id、generation 和 epoch。后续 act / quick / act_sequence 可传
        task_id 关联动作，再用 finish_task 表示动作链结束，用 verify_task 做独立复核。
        """
        return wrap(cu.begin_task)(goal)

    @app.tool(annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True))
    def task_status(task_id: str | None = None) -> dict:
        """查看任务状态、动作回执、证据摘要、当前 generation 与暂停来源。"""
        return wrap(cu.task_status)(task_id)

    @app.tool(annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=True))
    def finish_task(task_id: str | None = None) -> dict:
        """结束动作链并返回 completed；它不等于目标已验证。

        uncertain 或等待用户决定的任务会被拒绝。只有 verify_task 通过新观察后才能进入
        verified。
        """
        return wrap(cu.finish_task)(task_id)

    @app.tool(annotations=ToolAnnotations(
        read_only_hint=False, idempotent_hint=False, open_world_hint=True,
    ))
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
        return wrap(cu.verify_task)(
            task_id, checks, pid, window_id, max_nodes, max_depth, text_limit,
        )

    @app.tool(annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=False))
    def stop_task(task_id: str | None = None, reason: str = "user_stop") -> dict:
        """取消任务并推进会话 epoch；旧任务回执不能再继续，已发送动作保持不可撤回。"""
        return wrap(cu.stop_task)(task_id, reason)

    @app.tool(annotations=ToolAnnotations(
        read_only_hint=False, idempotent_hint=False,
    ))
    def confirm_action(element_id: str | None = None, action: str = "",
                       task_id: str | None = None, uses: int = 1,
                       ttl: float = 90.0, text: str | None = None,
                       pid: int | None = None, window_id: int | None = None) -> dict:
        """为同一任务、窗口和目标签发短期确认票据，模型不能自行生成票据。

        元素动作传 element_id 和 action。quick 动作传完全相同的 text，并可传 pid 或
        window_id。返回的 confirmation_id 只允许在原任务和原目标上使用有限次数。
        """
        return wrap(cu.confirm_action)(
            element_id=element_id, action=action, task_id=task_id,
            uses=uses, ttl=ttl, text=text, pid=pid, window_id=window_id,
        )

    # Android 手机控制面：设备作用域、截图证据、用户确认、任务回执与审计。
    @app.tool(annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=True, open_world_hint=True,
    ))
    def phone_list_devices() -> dict:
        """列出 ADB 可见的 Android 设备（serial、连接方式和授权状态）。

        多设备时每次手机操作都必须显式传 device_serial，不会自动选择默认设备。
        未授权、离线和设备不存在会返回不同的稳定错误码。
        """
        return wrap(cu.phone.list_devices)()

    @app.tool(annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=False, open_world_hint=True,
    ))
    def phone_screenshot(device_serial: str, session_id: str | None = None):
        """截取 Android 设备屏幕并返回 [图片, 证据元数据]。

        capture_id 绑定当前任务、epoch、设备状态、旋转、前台应用和 TTL。
        锁屏、屏幕关闭、FLAG_SECURE 或几乎全黑时拒绝建立证据。先 begin_task，
        截图后由用户明确确认，再执行 phone_tap / phone_swipe / phone_input_text。
        任何手机动作成功后旧截图证据立即失效，必须重新截图和确认。
        传入 session_id 时，截图同时成为该模型驱动会话的唯一新鲜证据；重启、
        新指令或动作之后都必须重新截图。
        """
        out = wrap(cu.phone.screenshot)(device_serial, session_id=session_id)
        if not isinstance(out, dict) or "error" in out:
            return out
        raw = out.pop("bytes")
        return [Image(data=raw, format="png"), out]

    @app.tool(annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=False,
        open_world_hint=True,
    ))
    def phone_start_session(device_serial: str, instruction: str,
                            max_steps: int = 8, ttl_s: float = 300.0) -> dict:
        """为 Android 设备建立有预算的模型驱动会话。

        指令正文只计算长度和 sha256 摘要，不写入状态、审计或工具结果。会话绑定
        显式设备、任务、epoch 与 generation；每次动作仍需用户通过 phone_confirm
        签发票据。先开始会话，再用 phone_screenshot(session_id=...) 获取新鲜截图。
        """
        return wrap(cu.phone.start_session)(
            device_serial, instruction, max_steps=max_steps, ttl_s=ttl_s,
        )

    @app.tool(annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=False,
        open_world_hint=True,
    ))
    def phone_send_instruction(session_id: str, instruction: str) -> dict:
        """向活动 Android 会话提交新的用户指令并推进 revision。

        新指令不会重置已消耗的步骤预算或延长 TTL，并立即让旧截图证据失效。
        uncertain 会话不能通过新指令恢复，必须先由用户显式取消或决定下一步。
        """
        return wrap(cu.phone.send_instruction)(session_id, instruction)

    @app.tool(annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=True, open_world_hint=True,
    ))
    def phone_session_status(session_id: str | None = None) -> dict:
        """查看当前或指定 Android 会话的状态、预算、TTL 与新鲜截图状态。

        不返回原始指令或截图像素。状态会同步任务取消、完成、epoch/generation
        变化、TTL 到期与 uncertain 结果。
        """
        return wrap(cu.phone.session_status)(session_id)

    @app.tool(annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=True,
        open_world_hint=True,
    ))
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
        return wrap(cu.phone.session_step)(
            session_id, action_id, action, capture_id=capture_id,
            x=x, y=y, x2=x2, y2=y2, duration_ms=duration_ms,
            text=text, nav=nav, package=package, confirmation_id=confirmation_id,
        )

    @app.tool(annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=True,
        open_world_hint=True,
    ))
    def phone_cancel_session(session_id: str) -> dict:
        """取消 Android 会话并使当前任务、截图证据和后续步骤失效。"""
        return wrap(cu.phone.cancel_session)(session_id)

    @app.tool(annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=False, idempotent_hint=False,
        open_world_hint=True,
    ))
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
        return wrap(cu.phone.confirm)(
            device_serial, action, capture_id=capture_id, x=x, y=y, x2=x2, y2=y2,
            duration_ms=duration_ms, package=package, text=text, nav=nav,
            task_id=task_id, uses=uses, ttl=ttl,
        )

    @app.tool(annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=False,
        open_world_hint=True,
    ))
    def phone_tap(device_serial: str, capture_id: str, x: int, y: int,
                  task_id: str | None = None, action_id: str | None = None,
                  confirmation_id: str | None = None) -> dict:
        """点击 Android 截图上的像素坐标（左上角原点）。

        必须提供 phone_confirm 签发的 confirmation_id；没有票据会被拒绝。
        坐标越界、截图过期或设备状态变化都会被拒绝，成功后旧截图证据立即失效。
        同一 action_id 在同一设备、截图和参数上重放原回执，不会重复点击。
        """
        return wrap(cu.phone.tap)(
            device_serial, capture_id, x, y, task_id=task_id,
            action_id=action_id, confirmation_id=confirmation_id,
        )

    @app.tool(annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=False,
        open_world_hint=True,
    ))
    def phone_swipe(device_serial: str, capture_id: str, x: int, y: int,
                    x2: int, y2: int, duration_ms: int = 300,
                    task_id: str | None = None, action_id: str | None = None,
                    confirmation_id: str | None = None) -> dict:
        """在 Android 截图上从 (x, y) 滑到 (x2, y2)，duration_ms 范围 1..10000。

        必须提供 phone_confirm 签发的 confirmation_id，票据绑定截图、两端坐标和时长。
        起点或终点越界、截图过期或设备状态变化都会拒绝；成功后旧截图证据失效。
        """
        return wrap(cu.phone.swipe)(
            device_serial, capture_id, x, y, x2, y2, duration_ms,
            task_id=task_id, action_id=action_id, confirmation_id=confirmation_id,
        )

    @app.tool(annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=False,
        open_world_hint=True,
    ))
    def phone_input_text(device_serial: str, capture_id: str, text: str,
                         task_id: str | None = None, action_id: str | None = None,
                         confirmation_id: str | None = None) -> dict:
        """向 Android 当前焦点输入文本，必须提供 phone_confirm 签发的 confirmation_id。

        当前 ADB 后端只支持可打印 ASCII（最多 500 字符），拒绝换行、控制字符和非 ASCII。
        文本不写入审计或回执正文，只返回长度与 sha256 摘要。成功后旧截图证据失效。
        """
        return wrap(cu.phone.input_text)(
            device_serial, capture_id, text, task_id=task_id,
            action_id=action_id, confirmation_id=confirmation_id,
        )

    @app.tool(annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=False,
        open_world_hint=True,
    ))
    def phone_nav(device_serial: str, nav: str,
                  task_id: str | None = None, action_id: str | None = None,
                  confirmation_id: str | None = None) -> dict:
        """执行 Android 系统导航：back / home / recents / notification。

        必须提供 phone_confirm(action="phone_nav", nav=...) 签发的 confirmation_id。
        票据绑定确认时的设备状态指纹；锁屏、息屏、旋转或前台应用变化后拒绝执行。
        """
        return wrap(cu.phone.nav)(
            device_serial, nav, task_id=task_id, action_id=action_id,
            confirmation_id=confirmation_id,
        )

    @app.tool(annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=False,
        open_world_hint=True,
    ))
    def phone_launch_app(device_serial: str, package: str,
                         task_id: str | None = None, action_id: str | None = None,
                         confirmation_id: str | None = None) -> dict:
        """启动 Android 应用，必须提供 phone_confirm 签发的 confirmation_id。

        package 必须通过 SAY_PILOT_ANDROID_ALLOWED_PACKAGES 配置的白名单；
        未配置白名单时所有应用启动都会被拒绝。票据绑定确认时的设备状态指纹。
        """
        return wrap(cu.phone.launch_app)(
            device_serial, package, task_id=task_id, action_id=action_id,
            confirmation_id=confirmation_id,
        )


    # 注解不是给模型看的（那靠 docstring），是给宿主的权限层看的：
    # 只读的观察类工具被自动放行，而 act / register_points 这类会改变界面
    # 或占用光标坐标空间的工具必须让宿主有机会拦下来问用户。
    # 只读工具同时标 idempotent：重读一百次界面也不会多按一个键。
    @app.tool(annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True))
    def get_ui_tree(pid: int | None = None, window_id: int | None = None,
                    force_vision: bool = False,
                    max_dimension: int | None = None,
                    query: str | None = None,
                    max_nodes: int | None = None,
                    max_depth: int | None = None,
                    text_limit: int | None = None,
                    region: list[int] | None = None, strategy: str = "balanced",
                    for_action: bool = True, compact: bool = True, refresh: bool = False):
        """按窗口或 pid 观察界面。节点 tree 按缩进显示层级、ID 和 actions，编号最长有效 30 秒。

        优先传 query（如 保存、role=button label=保存），保留祖先。compact=false 取完整 roots 和坐标。
        refresh=true 强制重新读树。region=[x,y,width,height] 为窗口内逻辑坐标，左上角为原点。
        strategy=balanced 综合耗时、额外模型调用与输入量，speed 偏速度，economy 偏节省，tree 禁图。
        只阅读传 for_action=false。复杂界面可能直接返回图。颜色、画布或无节点时用 force_vision=true。
        max_dimension 默认 1280，0 为原图。按图定位用 register_points(pixel=true,capture_id=...)。
        """
        out = wrap(cu.observe)(
            pid, window_id, force_vision=force_vision, max_dimension=max_dimension, query=query,
            max_nodes=max_nodes, max_depth=max_depth, text_limit=text_limit, region=region,
            strategy=strategy, for_action=for_action, compact=compact, refresh=refresh,
        )
        img = out.get("image_path") if isinstance(out, dict) else None
        if not img:
            return out
        # image_path 只是传输用的内部字段，不对外暴露：同时给出路径与图片二进制
        # 会让模型困惑该用哪个，也可能误导它去读本地文件。
        meta = {k: v for k, v in out.items() if k != "image_path"}
        return [Image(path=Path(img)), meta]

    # act / quick / act_sequence / voice_listen 都会真的投键鼠事件或触发动作，
    # 因而是 destructive；同一串点击重复两次跟一次不一样，所以不标 idempotent。
    @app.tool(annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=False
    ))
    def act(element_id: str, action: str, pid: int | None = None,
            window_id: int | None = None, value: str | None = None,
            allow_risky: bool = False, verify: bool = False,
            quiet: bool = True, task_id: str | None = None,
            action_id: str | None = None,
            confirmation_id: str | None = None) -> dict:
        """对元素执行动作。

        语义动作（走 AX，无系统输入事件，**不需要前台**）：
          press / set_value / focus / increment / decrement
        坐标注入（由前台应用接收，必须目标窗口在前台）：
          click / right_click / double_click / middle_click / triple_click /
          scroll / drag / type_text / key_press

        鼠标类动作（click / right_click / double_click / middle_click / triple_click /
        scroll / drag）对 e* 与 v* 都可直接用：对 e* 会先投影成坐标目标再注入。
        控件 AXPress 无响应（自绘 / 被遮挡）时改用它。
        triple_click 用于选中整段/整行（多用于文本框与列表）；
        middle_click 用于浏览器新标签页打开。两者只走坐标通道。

        quiet（默认 true）：不打扰用户。判据是「这次动作会不会改变当前前台窗口」：
          - 目标已是前台 → 不改变前台 → 放行（用户正在用那个窗口）
          - 目标在后台 + 需要系统事件流 → 拒绝，返回 NOT_QUIET_CAPABLE，不抢焦点
          - AX 语义动作 / activate / CDP → 与前台无关，永远放行
        包含降级链路：AX 的 press 失败会退化成 click（要前台），quiet 下同样拒绝，
        且错误消息保留原动作名 press。确实需要点击并愿意占用前台时才传 quiet=false。

        value 的约定：
          set_value / type_text → 文本
          key_press           → "cmd+shift+t"（修饰键可多个，不识别会报错）
          scroll              → "down" / "up" / "left" / "right" / "down:3"
          drag                → "x,y" 拖拽终点（**全局逻辑坐标**，与 list_windows 的 bounds 同系）

        type_text 的落点校验（Windows / UIA）：它注入的是全局键盘事件，落点是
        **当前焦点控件**而不是 element_id，所以「窗口在前台」不等于「文本会写进这个
        输入框」。执行前会先问一次 UIA 焦点是谁，不满足就拒绝，不会盲打：
          RISKY_BLOCKED    焦点在别的控件 / 不在本窗口内（传 quiet=false 也不放行）
          ACTION_UNSUPPORTED 焦点不是 Edit/Document，或控件只读
          UNRESOLVABLE     焦点完全查不出，且窗口内有多个可编辑控件（无法确定落点）
          PLATFORM_UNSUPPORTED UIA 通道不可用，无法校验
        遇到这些错误先对目标调用 act(action='focus') 显式置焦；能不按键就不要按键，
        直接用 set_value 走 ValuePattern 赋值更可靠。浏览器页面优先走 CDP。

        verify=True 时对坐标注入动作做前后截图 diff，结果放在 change 字段：
        changed=false 且 suspect=no_visible_change 说明点下去了但界面没动
        （元素失效、被遮挡或点偏），应重取树而不是直接重试。
        """
        return wrap(cu.act)(
            element_id, action, pid=pid, window_id=window_id, value=value,
            allow_risky=allow_risky, verify=verify, quiet=quiet,
            task_id=task_id, action_id=action_id, confirmation_id=confirmation_id,
        )

    @app.tool(annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=False
    ))
    def quick(text: str, pid: int | None = None, window_id: int | None = None,
              allow_risky: bool = False, quiet: bool = True,
              verify: bool = False, task_id: str | None = None,
              action_id: str | None = None,
              confirmation_id: str | None = None) -> dict:
        """本地快命令：一句固定句式直接执行，**不调用任何模型**。

        适合「向下滚动三行」「按 cmd+f」「双击」「输入：你好」这类明确动作，
        省掉一次模型往返。命中时返回 matched=true 与执行结果；没命中返回
        matched=false，原样把 text 交给模型规划（不要换别的句式反复试）。

        支持（中英文）：scroll up/down [N]，上下/左右+滚动 [N 行]，下一页/上一页，
        滚到底/顶，click / double click / right click（在**当前指针处**），
        press <键和弦>（cmd+shift+t / ctrl+c / 回车 / 空格），type/write/输入 <文本>
        （多步任务句式不会命中），浏览器限定快捷键 find / go back / go forward /
        reload / new tab / close tab（只在已知浏览器里生效），通用 undo / copy /
        paste / cut / select all / zoom in / zoom out，以及 15 秒内「再来一次 /
        a little more」重复上一次滚动。

        不传 pid / window_id 时作用于当前前台窗口；点击类动作要求指针在该窗口内。
        执行走与 act 完全相同的安全检查：危险词拦截（RISKY_BLOCKED）、前台校验、
        坐标边界、Windows 键入落点校验与审计；allow_risky 默认 false。
        """
        return wrap(cu.quick)(
            text, pid, window_id, allow_risky, quiet, verify,
            task_id=task_id, action_id=action_id, confirmation_id=confirmation_id,
        )

    @app.tool(annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=False
    ))
    def act_sequence(steps: list[dict], allow_risky: bool = False,
                     verify: bool = False, quiet: bool = True,
                     stop_on_error: bool = True,
                     observe_window_id: int | None = None,
                     observe_query: str | None = None,
                     task_id: str | None = None,
                     action_id: str | None = None,
                     confirmation_id: str | None = None,
                     check_steps: bool = False) -> dict:
        """一次调用顺序执行多步动作，每步仍走 act / quick 的完整校验。

        每步可用以下任一形式。精确定位仅支持 press/focus/set_value，标题与角色须唯一匹配。
          {"window_id":7,"role":"Button","label":"保存","action":"press"}
          {"element_id": "e3", "action": "press"}
          {"text": "向下滚动三行"}
        可选 pid / window_id。某步失败默认立即停止，后续步骤不执行，返回里
        executed / total / stopped_early 说明实际做到哪一步。
        传 observe_window_id 时，动作结束后附带一次 get_ui_tree（可用
        observe_query 收窄）作为新的界面快照，替代单独的「做一步、看一眼」往返。
        """
        return wrap(cu.act_sequence)(
            steps, allow_risky, verify, quiet, stop_on_error,
            observe_window_id, observe_query, task_id, action_id, confirmation_id,
            check_steps,
        )

    @app.tool(annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=False,
        open_world_hint=True,
    ))
    def voice_listen(max_seconds: float = 15.0, language: str | None = None,
                     execute: bool = True, allow_risky: bool = False) -> dict:
        """录一句话 → 语音转写 → 本地快命令（**不调用任何模型**）。

        流程：麦克风采集（可选依赖 sounddevice）→ 能量端点检测（静音自动收尾，
        最长 max_seconds 秒，上限 60）→ OpenAI 兼容转写接口（默认本地 whisper.cpp：
        http://127.0.0.1:8178/v1；用用户目录的 say-pilot.conf 或
        SAY_PILOT_STT_BASE_URL / API_KEY / MODEL / LANGUAGE 改）→ quick(text)。

        返回：transcript、matched、ok、needs_model。matched=true 表示动作已走与 act
        完全相同的安全检查并执行；matched=false 且 needs_model=true 说明这句话不是
        本地快命令——由你（宿主模型）照常规划，不要再重复调用 voice_listen。
        插件不读取也不要求额外的 LLM 配置。

        execute=false 时只转写、不执行任何动作。没有麦克风时可用 CLI 对 WAV 转写：
        python -m say_pilot.voice listen --file speech.wav
        语音未命中常用短语时可传 language="zh" / "en" 提高识别率。
        """
        return wrap(cu.voice_listen)(max_seconds, language, execute, allow_risky)

    @app.tool(annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=False,
        idempotent_hint=False, open_world_hint=True,
    ))
    def voice_next(wait_seconds: float = 30.0) -> dict:
        """等待悬浮语音窗的下一条转写，用于同一 agent 会话的连续语音模式。

        悬浮语音窗出现后由用户点击“开始监听”；本工具最多等待 wait_seconds 秒
        （上限 60）读取下一条语音转写。返回 transcript 后，把它当作用户这一句的
        语音指令处理；处理完再次调用 voice_next。返回 PAUSED 表示用户暂停了监听，
        NOT_LISTENING 表示还没有点击开始，NO_SPEECH 表示本次等待超时。

        MCP 不能向宿主聊天注入伪造的用户消息；语音会作为本次工具结果进入当前
        会话，由宿主 agent 自己的模型继续处理。空闲等待期间不调用 STT，也不调用 LLM。
        只有用户明确要求连续语音监听时才循环调用；收到“停止监听 / 退出语音”后停止。
        """
        return wrap(cu.voice_next)(wait_seconds)

    @app.tool(annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=False,
        idempotent_hint=False, open_world_hint=False,
    ))
    def voice_speak(text: str) -> dict:
        """按 TTS 配置朗读一段文字：本机系统 TTS 或 OpenAI 兼容语音接口。

        provider 来自用户级 say-pilot.conf 或同名环境变量：system（默认，
        macOS say / Windows System.Speech）、api（POST {SAY_PILOT_TTS_BASE_URL}/audio/speech，
        WAV 优先交给 macOS / Windows 全双工监听器播放，否则用 afplay / SoundPlayer）或 auto（系统合成失败时可回退 API）。
        系统音色用 SAY_PILOT_TTS_VOICE；API 音色用 SAY_PILOT_TTS_API_VOICE，
        默认 alloy。该工具不调用 LLM（api 只调用 TTS 语音合成接口），也不操作其它应用。
        用户可在悬浮面板点「打断朗读」中途停止：此时返回 ok=true、spoken=false、
        interrupted=true，直接继续后续流程，不要当作出错重试朗读。
        若返回 barge_in=true，说明用户已经开口插话：立刻停止旧任务，不要继续调用
        act / quick / act_sequence，等待并处理用户接下来送达的新指令。
        """
        return wrap(cu.voice_speak)(text)

    @app.tool(annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=False,
        idempotent_hint=False, open_world_hint=True,
    ))
    def voice_auto_start(thread_id: str | None = None,
                         language: str | None = None) -> dict:
        """开启后台连续语音监听：用户之后说的每句话自动进入当前会话。

        触发条件：用户 @ 提及本插件（消息里出现 plugin://say-pilot… 链接或只有插件名），
        或用户明确要用语音控制电脑。满足时第一步就调用它：不要先读技能文件、不要反问、
        不要先探索或操作窗口、不要接着做上一轮的任务（也不用等用户说“开始监听”）。
        成功后只回一句“已开始监听，直接说话就行；说「停止监听」结束”并结束本轮。
        守护进程持续录音 → 转写，每句话经
        `codex queue` 作为用户消息送进当前 Codex 会话。默认只发送转写文本，
        可在插件配置里打开 voice_speak 提示；你收到这样的用户消息时照常规划执行，
        并先用 voice_speak 朗读简短口头回答。

        不需要调用 voice_next 轮询。用户说“停止监听 / 退出语音”时守护进程自己
        退出；也可以用 voice_auto_stop 手动停止，voice_auto_status 查看状态。
        thread_id 留空时使用当前 MCP 请求的 threadId；非 MCP CLI 场景才读取环境变量。
        返回 running / pid / thread_id；ok=false 时把 message / hint 告诉用户。
        """
        return wrap(cu.voice_auto_start)(thread_id, language)

    @app.tool(annotations=ToolAnnotations(
        read_only_hint=False, destructive_hint=False,
        idempotent_hint=True, open_world_hint=True,
    ))
    def voice_auto_stop() -> dict:
        """结束后台连续语音监听（等价于说“停止监听”）。"""
        return wrap(cu.voice_auto_stop)()

    @app.tool(annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=True, open_world_hint=True,
    ))
    def voice_auto_status() -> dict:
        """查看后台连续语音监听是否在跑、送出了几句、最近一句是什么。"""
        return wrap(cu.voice_auto_status)()

    # 截图只读且幂等，但 open_world_hint 保持开启：截图只能反映调用那一刻的
    # 屏幕内容，两次调用的结果不一定相同（界面可能在变）。
    @app.tool(annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=False, open_world_hint=True
    ))
    def screenshot(window_id: int, fmt: str = "png", max_dimension: int | None = None):
        """截取单个窗口**并直接返回图像内容**，供多模态模型查看。

        返回顺序：[图片, 元数据]。元数据含窗口逻辑 bounds、像素尺寸、scale，
        模型据此把"图上看到的位置"换算成全局逻辑坐标后传给 register_points。

        max_dimension 限制截图长边像素（常用 1280 / 1600，0 = 原始像素）。
        scale 由输出图宽反推，降采样后按 pixel / scale 换算仍准确；
        若元数据里 max_dimension_applied=false，说明这条平台路径无法缩放，
        请按返回的 pixel_size 换算。

        fmt 只接受 png / jpeg / jpg / tiff。tiff 会被推断成 application/octet-stream，
        模型看不到图，仅适合本地留存。
        """
        meta = wrap(cu.screenshot)(window_id, fmt, max_dimension)
        if isinstance(meta, dict) and "error" in meta:
            return meta
        return [Image(path=Path(meta.pop("path"))), meta]

    # 等待本身不改变界面（act 已经改完了），但它观察的是外部世界，
    # 结果取决于应用是否真的发了通知，所以只标只读。
    @app.tool(annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=False, open_world_hint=True
    ))
    def wait_change(pid: int | None = None, window_id: int | None = None,
                    timeout: float = 2.0, notifications: list[str] | None = None) -> dict:
        """等待界面变更后再继续，替代固定 sleep。

        在 act 之后、重新 get_ui_tree 之前调用。返回 changes 列表（通知名 +
        受影响元素句柄），timed_out=True 表示超时无变化——这通常说明操作没生效，
        或该应用不响应无障碍通知（Electron 类常见），此时应退化为直接重取树。
        """
        return wrap(cu.wait_change)(pid, window_id, timeout, notifications)

    # 只登记坐标、不投事件：不是只读（它往 resolver 里写 v* 编号），
    # 但也不是破坏性的——坐标算小了只是换算错，不会点到别的东西。
    @app.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False))
    def register_points(window_id: int, points: list[dict], pixel: bool = False,
                        max_dimension: int | None = None, capture_id: str | None = None) -> dict:
        """登记模型看图得到的坐标，返回可 act 的 v* 编号。

        points 每项：{"x":,"y":,"role":"button|textfield|text|icon|...","label":,"width":,"height":}。
        pixel=True 表示 x/y 是按截图像素给的（原点图像左上），服务端换算成逻辑坐标。
        优先传原图 capture_id 直接换算，局部图必须传它。旧整窗图无编号时传相同 max_dimension。
        """
        return wrap(cu.register_points)(window_id, points, pixel, max_dimension, capture_id)

    return app


def main(argv: list[str] | None = None) -> None:  # pragma: no cover
    parser = argparse.ArgumentParser(description="say-pilot MCP server")
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http", "websocket"),
        default="stdio",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)
    if args.transport == "stdio":
        server = build_server(enable_voice_widget=True)
        server.run()
        return
    if args.host not in ("127.0.0.1", "::1"):
        raise SystemExit("本地 transport 只允许绑定 127.0.0.1 或 ::1")
    server = build_server(enable_voice_widget=True)
    import uvicorn

    transport_app = (
        WebSocketMCPApp(server)
        if args.transport == "websocket"
        else server.streamable_http_app()
    )
    app = LoopbackASGIMiddleware(transport_app)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":  # pragma: no cover
    main()
