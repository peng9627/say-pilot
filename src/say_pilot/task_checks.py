"""动作序列的参数检查、任务条件匹配和供独立复核使用的观察摘要。"""

from __future__ import annotations

from typing import Any

from . import windows as win_mod
from .types import ErrorCode, SayPilotError

_CHECK_FILTERS = {"role", "label", "label_contains", "value", "enabled", "focused"}
_SEQUENCE_STEP_FIELDS = {
    "element_id", "action", "value", "text", "pid", "window_id", "role", "label",
    "verify", "quiet", "allow_risky", "action_id", "confirmation_id", "checks", "check", "query",
    "max_nodes", "max_depth", "text_limit",
}


def validate_sequence_steps(steps: list[dict[str, Any]]) -> None:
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


def normalize_task_checks(checks: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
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


def evaluate_task_checks(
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


def review_observation(data: dict[str, Any]) -> dict[str, Any]:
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
