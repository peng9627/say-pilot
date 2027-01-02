"""单次语音、收件箱、朗读与后台监听工具。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .sdk import MCPServer, tool

if TYPE_CHECKING:
    from ..mcp_server import SayPilot


def register(app: MCPServer, cu: SayPilot) -> None:
    @tool(
        app,
        read_only_hint=False, destructive_hint=True, idempotent_hint=False,
        open_world_hint=True,
    )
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
        return cu.voice_listen(max_seconds, language, execute, allow_risky)

    @tool(
        app,
        read_only_hint=False, destructive_hint=False,
        idempotent_hint=False, open_world_hint=True,
    )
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
        return cu.voice_next(wait_seconds)

    @tool(
        app,
        read_only_hint=False, destructive_hint=False,
        idempotent_hint=False, open_world_hint=False,
    )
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
        return cu.voice_speak(text)

    @tool(
        app,
        read_only_hint=False, destructive_hint=False,
        idempotent_hint=False, open_world_hint=True,
    )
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
        return cu.voice_auto_start(thread_id, language)

    @tool(
        app,
        read_only_hint=False, destructive_hint=False,
        idempotent_hint=True, open_world_hint=True,
    )
    def voice_auto_stop() -> dict:
        """结束后台连续语音监听（等价于说“停止监听”）。"""
        return cu.voice_auto_stop()

    @tool(
        app,
        read_only_hint=True, idempotent_hint=True, open_world_hint=True,
    )
    def voice_auto_status() -> dict:
        """查看后台连续语音监听是否在跑、送出了几句、最近一句是什么。"""
        return cu.voice_auto_status()
