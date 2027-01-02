"""插件级语音配置：用户目录中的 ``say-pilot.conf``。

这里保存 STT/TTS 设置与独立 hub 的配置。任务规划使用宿主 agent 自己的模型，
因此模型地址、模型名与密钥不属于插件配置。

读取顺序：同名环境变量 → 配置文件 → 默认值。调用参数的优先级由各
``from_env`` 方法处理。配置文件使用 TOML 的顶层键值语法，扩展名保持
``.conf``，便于多个 agent 共用同一个由本插件自行管理的位置。
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path

CONFIG_FILENAME = "say-pilot.conf"
ENV_CONFIG = "SAY_PILOT_CONFIG"

ALLOWED_KEYS = frozenset({
    "SAY_PILOT_STT_PROVIDER",
    "SAY_PILOT_STT_BASE_URL",
    "SAY_PILOT_STT_API_KEY",
    "SAY_PILOT_STT_MODEL",
    "SAY_PILOT_STT_LANGUAGE",
    "SAY_PILOT_TTS_PROVIDER",
    "SAY_PILOT_TTS_VOICE",
    "SAY_PILOT_TTS_API_VOICE",
    "SAY_PILOT_TTS_BASE_URL",
    "SAY_PILOT_TTS_API_KEY",
    "SAY_PILOT_TTS_MODEL",
    "SAY_PILOT_VOICE_REPLY_HINT",
    "SAY_PILOT_VOICE_FULL_DUPLEX",
    "SAY_PILOT_HUB_AGENT",
    "SAY_PILOT_HUB_BRAIN_MODEL",
    "SAY_PILOT_HUB_PROJECT",
    "SAY_PILOT_HUB_WORKSPACE",
    "SAY_PILOT_HUB_STATE_DIR",
    "SAY_PILOT_HUB_CODEX_BIN",
    "SAY_PILOT_HUB_CLAUDE_BIN",
    "SAY_PILOT_HUB_CODEX_SANDBOX",
    "SAY_PILOT_HUB_CLAUDE_PERMISSION_MODE",
    "SAY_PILOT_HUB_BRAIN_PERMISSION",
    "SAY_PILOT_HUB_MAX_CONCURRENT",
    "SAY_PILOT_HUB_BRAIN_TIMEOUT",
    "SAY_PILOT_HUB_APPROVAL_TIMEOUT",
    "SAY_PILOT_HUB_HOST_ID",
    "SAY_PILOT_HUB_HOST_NAME",
    "SAY_PILOT_HUB_CLOUD_URL",
    "SAY_PILOT_HUB_CLOUD_TOKEN",
    "SAY_PILOT_HUB_TELEGRAM_TOKEN",
    "SAY_PILOT_HUB_TELEGRAM_ALLOWED_USERS",
    "SAY_PILOT_HUB_TELEGRAM_PROXY",
})


# 旧版本地网页配置仅在读取时忽略，更新其他设置时保留用户文件原文。
_RETIRED_KEYS = frozenset({
    "SAY_PILOT_HUB_WEB_HOST",
    "SAY_PILOT_HUB_WEB_PORT",
    "SAY_PILOT_HUB_WEB_USERS",
    "SAY_PILOT_HUB_WEB_SECRET",
})


class ConfigError(RuntimeError):
    """插件配置文件无法读取或格式错误；消息不包含配置值。"""

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.hint = hint

    def to_dict(self) -> dict[str, str]:
        out = {"error": "ConfigError", "message": str(self)}
        if self.hint:
            out["hint"] = self.hint
        return out


def user_config_dir() -> Path:
    """语音插件的用户配置目录，不依赖任何 agent 的私有目录。"""
    if sys.platform == "win32":
        base = os.environ.get("APPDATA")
        if base:
            return Path(base).expanduser() / "say-pilot"
        return Path.home() / "AppData" / "Roaming" / "say-pilot"
    if sys.platform != "darwin":
        base = os.environ.get("XDG_CONFIG_HOME")
        if base:
            return Path(base).expanduser() / "say-pilot"
    return Path.home() / ".config" / "say-pilot"


def default_config_path() -> Path:
    return user_config_dir() / CONFIG_FILENAME


def config_path() -> Path:
    """配置文件路径；``SAY_PILOT_CONFIG`` 可指向任意位置。"""
    override = os.environ.get(ENV_CONFIG, "").strip()
    if override:
        return Path(override).expanduser()
    return default_config_path()


@dataclass(frozen=True)
class PluginConfig:
    path: Path
    exists: bool
    values: dict[str, str]

    def get(self, name: str, default: str = "") -> str:
        """取一个设置：非空环境变量优先，其次配置文件，最后默认值。"""
        env_value = os.environ.get(name)
        if env_value is not None and env_value.strip():
            return env_value.strip()
        return self.values.get(name, default)

    def public_dict(self) -> dict[str, object]:
        """可安全打印的元数据：只显示路径与是否存在，不显示配置值。"""
        return {
            "path": str(self.path),
            "exists": self.exists,
            "overridden_by_env": bool(os.environ.get(ENV_CONFIG, "").strip()),
        }


def _line_column(message: str) -> str:
    match = re.search(r"line (\d+), column (\d+)", message)
    if not match:
        return ""
    return f"第 {match.group(1)} 行、第 {match.group(2)} 列"


def load_config(path: str | Path | None = None) -> PluginConfig:
    """读取并校验配置文件；文件不存在时返回空配置。"""
    selected = Path(path).expanduser() if path is not None else config_path()
    try:
        raw = selected.read_bytes()
    except FileNotFoundError:
        return PluginConfig(path=selected, exists=False, values={})
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        raise ConfigError(
            f"无法读取语音插件配置 {selected}：{reason}",
            "检查文件权限；也可以用 SAY_PILOT_CONFIG 指向另一个可读文件",
        ) from exc

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigError(
            f"语音插件配置不是 UTF-8 文本：{selected}",
            "用 UTF-8 保存 say-pilot.conf",
        ) from exc

    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        where = _line_column(str(exc))
        suffix = f"（{where}）" if where else ""
        raise ConfigError(
            f"语音插件配置格式错误{suffix}：{selected}",
            "使用顶层 KEY = \"value\" 语法；字符串要加引号，完整示例见技能文档",
        ) from exc

    for key in _RETIRED_KEYS:
        data.pop(key, None)
    unknown = sorted(set(data) - ALLOWED_KEYS)
    if unknown:
        raise ConfigError(
            "语音插件配置包含不支持的配置项：" + ", ".join(unknown),
            "say-pilot.conf 只配置语音与 hub 设置；任务规划使用宿主 agent 自己的模型",
        )

    values: dict[str, str] = {}
    for key in sorted(data):
        value = data[key]
        if not isinstance(value, str):
            raise ConfigError(
                f"配置项 {key} 必须是字符串",
                "字符串请用双引号括起来，例如 SAY_PILOT_STT_LANGUAGE = \"zh\"",
            )
        values[key] = value.strip()
    return PluginConfig(path=selected, exists=True, values=values)


def update_config(
    updates: dict[str, str], *, path: str | Path | None = None
) -> Path:
    """原子更新若干配置项，保留其它键、注释和原有顺序。"""
    unknown = sorted(set(updates) - ALLOWED_KEYS)
    if unknown:
        raise ConfigError(
            "语音插件配置包含不支持的配置项：" + ", ".join(unknown),
            "say-pilot.conf 只配置语音与 hub 设置；任务规划使用宿主 agent 自己的模型",
        )
    for key, value in updates.items():
        if not isinstance(value, str):
            raise ConfigError(
                f"配置项 {key} 必须是字符串",
                "配置值使用字符串保存",
            )

    selected = Path(path).expanduser() if path is not None else config_path()
    current = load_config(selected)
    try:
        original = selected.read_text(encoding="utf-8") if current.exists else ""
    except (OSError, UnicodeDecodeError) as exc:
        reason = exc.strerror if isinstance(exc, OSError) and exc.strerror else type(exc).__name__
        raise ConfigError(
            f"无法读取语音插件配置 {selected}：{reason}",
            "检查文件权限；也可以用 SAY_PILOT_CONFIG 指向另一个可读文件",
        ) from exc

    newline = "\r\n" if "\r\n" in original else "\n"
    lines = original.splitlines(keepends=True)
    pending = dict(updates)
    for index, line in enumerate(lines):
        for key, value in pending.items():
            if re.match(rf"^\s*{re.escape(key)}\s*=", line):
                ending = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
                lines[index] = f"{key} = {json.dumps(value, ensure_ascii=False)}{ending}"
                pending.pop(key)
                break
    if pending:
        if lines and not lines[-1].endswith(("\n", "\r")):
            lines[-1] += newline
        for key in sorted(pending):
            value = json.dumps(pending[key], ensure_ascii=False)
            lines.append(f"{key} = {value}{newline}")
    rendered = "".join(lines)

    try:
        selected.parent.mkdir(parents=True, exist_ok=True)
        mode = selected.stat().st_mode & 0o777 if current.exists else None
        handle = tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=selected.parent,
            prefix=f".{selected.name}.",
            suffix=".tmp",
            delete=False,
        )
        temp_path = Path(handle.name)
        try:
            with handle:
                handle.write(rendered)
                handle.flush()
                os.fsync(handle.fileno())
            if mode is not None:
                temp_path.chmod(mode)
            os.replace(temp_path, selected)
        except Exception:
            temp_path.unlink(missing_ok=True)
            raise
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        raise ConfigError(
            f"无法写入语音插件配置 {selected}：{reason}",
            "检查配置文件和目录的写权限",
        ) from exc
    return selected


def describe_config() -> dict[str, object]:
    path = config_path()
    return {
        "path": str(path),
        "exists": path.is_file(),
        "overridden_by_env": bool(os.environ.get(ENV_CONFIG, "").strip()),
    }


__all__ = [
    "ALLOWED_KEYS",
    "CONFIG_FILENAME",
    "ConfigError",
    "ENV_CONFIG",
    "PluginConfig",
    "config_path",
    "default_config_path",
    "describe_config",
    "load_config",
    "update_config",
    "user_config_dir",
]
