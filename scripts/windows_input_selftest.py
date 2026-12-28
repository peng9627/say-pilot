#!/usr/bin/env python3
"""Windows 真实输入、UIA 降级与固定设备延迟基线自检。

脚本启动两个真实 WPF 窗口，通过产品现有的 ``Dispatcher`` 发送系统级
鼠标、滚轮、拖拽和键盘事件，再回读控件收到的原生事件。这样验证的是
``SendInput`` 的实际落地效果，而不是替身或坐标换算单测。

默认只打印检查结果；传入 ``--baseline-out`` 时会用同一真实夹具采集
5 个 UIA 动作样本和 5 个 UIA 观察样本，并写出严格校验过的硬件基线。
"""

from __future__ import annotations

import argparse
import ctypes
from dataclasses import replace
import json
import os
from pathlib import Path
import platform as py_platform
import subprocess
import sys
import tempfile
import time
import traceback

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from say_pilot import windows as win_mod  # noqa: E402
from say_pilot.dispatcher import Dispatcher  # noqa: E402
from say_pilot.resolver import Resolver, refresh_uia  # noqa: E402
from say_pilot.types import ErrorCode, Role, SayPilotError, Target  # noqa: E402
from say_pilot.vision import coords  # noqa: E402


RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, fn, *, mutates: str = "") -> None:
    tag = f"[{mutates}] " if mutates else ""
    try:
        detail = fn()
        RESULTS.append((name, True, str(detail)))
        print(f"PASS  {tag}{name}: {detail}", flush=True)
    except Exception as exc:  # noqa: BLE001 - 一条失败后继续收集其余真机证据
        RESULTS.append((name, False, f"{type(exc).__name__}: {exc}"))
        print(f"FAIL  {tag}{name}: {type(exc).__name__}: {exc}", flush=True)
        if os.environ.get("CU_SELFTEST_VERBOSE"):
            traceback.print_exc()


_FIXTURE_PS1 = r"""
param([string]$OutFile, [string]$StateFile)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName PresentationFramework
Add-Type -AssemblyName PresentationCore
Add-Type -AssemblyName WindowsBase

$script:Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$script:Seq = 0

function Write-FixtureEvent {
  param($Payload)
  $script:Seq++
  $Payload['seq'] = $script:Seq
  try {
    $line = ($Payload | ConvertTo-Json -Compress -Depth 6)
    [System.IO.File]::AppendAllText($StateFile, $line + "`n", $script:Utf8NoBom)
  } catch {
  }
}

$mainXaml = @"
<Window xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation"
        xmlns:x="http://schemas.microsoft.com/winfx/2006/xaml"
        Title="SayPilot Input Fixture" Width="650" Height="690"
        Left="30" Top="30" WindowStartupLocation="Manual"
        Background="#F8FAFC">
  <StackPanel Margin="14">
    <TextBlock x:Name="statusLabel" AutomationProperties.AutomationId="statusLabel"
               Height="24" FontSize="14" Text="READY"/>
    <Label x:Name="mousePad" AutomationProperties.AutomationId="mousePad"
           Height="64" Margin="0,5,0,0" Background="#BFDBFE" Content="mousePad"/>
    <Label x:Name="paintedLabel" AutomationProperties.AutomationId="paintedLabel"
           Height="48" Margin="0,5,0,0" Background="#BBF7D0" Content="paintedLabel (no InvokePattern)"/>
    <Label x:Name="dragPad" AutomationProperties.AutomationId="dragPad"
           Height="72" Margin="0,5,0,0" Background="#FDE68A" Content="dragPad"/>
    <TextBox x:Name="txtInput" AutomationProperties.AutomationId="txtInput"
             Height="30" Margin="0,5,0,0" Text="seed"/>
    <Button x:Name="btnBaseline" AutomationProperties.AutomationId="btnBaseline"
            Height="34" Margin="0,5,0,0" Content="baseline"/>
    <ScrollViewer x:Name="scrollHost" AutomationProperties.AutomationId="scrollHost"
                  Height="210" Margin="0,5,0,0" VerticalScrollBarVisibility="Visible">
      <StackPanel x:Name="scrollList"/>
    </ScrollViewer>
  </StackPanel>
</Window>
"@

$sentinelXaml = @"
<Window xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation"
        xmlns:x="http://schemas.microsoft.com/winfx/2006/xaml"
        Title="CU Input Sentinel" Width="360" Height="220"
        Left="760" Top="60" WindowStartupLocation="Manual"
        Background="#E2E8F0">
  <TextBlock AutomationProperties.AutomationId="sentinelLabel"
             Margin="18" FontSize="18" Text="foreground sentinel"/>
</Window>
"@

function Load-Window([string]$Xaml) {
  $reader = New-Object System.IO.StringReader($Xaml)
  return [System.Windows.Markup.XamlReader]::Load([System.Xml.XmlReader]::Create($reader))
}

$script:MainWindow = Load-Window $mainXaml
$script:SentinelWindow = Load-Window $sentinelXaml
$mousePad = $script:MainWindow.FindName('mousePad')
$dragPad = $script:MainWindow.FindName('dragPad')
$txtInput = $script:MainWindow.FindName('txtInput')
$btnBaseline = $script:MainWindow.FindName('btnBaseline')
$scrollHost = $script:MainWindow.FindName('scrollHost')
$scrollList = $script:MainWindow.FindName('scrollList')

for ($i = 0; $i -lt 80; $i++) {
  $row = New-Object System.Windows.Controls.TextBlock
  $row.Text = "row $i"
  $row.Height = 20
  [void]$scrollList.Children.Add($row)
}

function Get-PointText($source, $eventArgs) {
  $p = $script:MainWindow.PointToScreen($eventArgs.GetPosition($script:MainWindow))
  return @([double]$p.X, [double]$p.Y)
}

$script:MainWindow.Add_PreviewMouseDown({
  param($sender, $e)
  $p = Get-PointText $sender $e
  Write-FixtureEvent @{
    kind = 'mouse'; phase = 'down'; button = $e.ChangedButton.ToString();
    count = [int]$e.ClickCount; x = $p[0]; y = $p[1]
  }
})

$script:MainWindow.Add_PreviewMouseUp({
  param($sender, $e)
  $p = Get-PointText $sender $e
  Write-FixtureEvent @{
    kind = 'mouse'; phase = 'up'; button = $e.ChangedButton.ToString();
    count = [int]$e.ClickCount; x = $p[0]; y = $p[1]
  }
})

$script:MainWindow.Add_PreviewMouseMove({
  param($sender, $e)
  if ($e.LeftButton -eq [System.Windows.Input.MouseButtonState]::Pressed) {
    $p = Get-PointText $sender $e
    Write-FixtureEvent @{
      kind = 'mouse'; phase = 'move'; button = 'Left'; count = 0; x = $p[0]; y = $p[1]
    }
  }
})

$txtInput.Add_TextChanged({
  param($sender, $e)
  Write-FixtureEvent @{ kind = 'text'; text = $sender.Text }
})

$scrollHost.Add_ScrollChanged({
  param($sender, $e)
  Write-FixtureEvent @{
    kind = 'scroll'; offset = [double]$sender.VerticalOffset;
    horizontal = [double]$sender.HorizontalOffset;
    extent = [double]$sender.ExtentHeight; viewport = [double]$sender.ViewportHeight
  }
})

$btnBaseline.Add_Click({
  param($sender, $e)
  Write-FixtureEvent @{ kind = 'button' }
})

[void]$script:SentinelWindow.Show()
[void]$script:MainWindow.Show()
[void]$script:MainWindow.Activate()

$mainHandle = (New-Object System.Windows.Interop.WindowInteropHelper($script:MainWindow)).EnsureHandle()
$sentinelHandle = (New-Object System.Windows.Interop.WindowInteropHelper($script:SentinelWindow)).EnsureHandle()
$info = [ordered]@{
  hwnd = [long]$mainHandle; sentinel = [long]$sentinelHandle; pid = $PID
}
$json = $info | ConvertTo-Json -Compress
[System.IO.File]::WriteAllText($OutFile, $json, $script:Utf8NoBom)

[System.Windows.Threading.Dispatcher]::Run()
"""


class _Fixture:
    def __init__(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="say-pilot-win-input-")
        base = Path(self.tmp.name)
        self.script = base / "fixture.ps1"
        self.out = base / "info.json"
        self.events = base / "events.jsonl"
        self.script.write_text(_FIXTURE_PS1, encoding="utf-8")
        self.proc: subprocess.Popen[bytes] | None = None
        self._line_cache: list[dict] = []
        self._byte_cache: bytes = b""

    def start(self) -> dict:
        ps = win_mod_uia_powershell()
        if ps is None:
            raise RuntimeError("找不到 Windows PowerShell 5.1")
        self.proc = subprocess.Popen(
            [
                ps, "-NoProfile", "-NonInteractive", "-STA", "-ExecutionPolicy", "Bypass",
                "-File", str(self.script), "-OutFile", str(self.out), "-StateFile", str(self.events),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self.out.exists():
                try:
                    raw = self.out.read_text(encoding="utf-8-sig").strip()
                    if raw:
                        info = json.loads(raw)
                        if info.get("hwnd") and info.get("sentinel") and info.get("pid"):
                            return info
                except (OSError, json.JSONDecodeError):
                    pass
            if self.proc.poll() is not None:
                stdout, stderr = self.proc.communicate(timeout=3)
                raise RuntimeError(
                    f"WPF 夹具提前退出（code={self.proc.returncode}）: "
                    f"{stderr.decode('utf-8', 'replace')[-1000:]}"
                )
            time.sleep(0.1)
        raise RuntimeError("WPF 夹具 30 秒内没有写出窗口句柄")

    def read_events(self) -> list[dict]:
        raw = self.events.read_bytes() if self.events.exists() else b""
        if raw == self._byte_cache:
            return list(self._line_cache)
        complete = raw.split(b"\n")
        parsed: list[dict] = []
        for raw_line in complete[:-1]:
            if not raw_line.strip():
                continue
            try:
                item = json.loads(raw_line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(item, dict):
                parsed.append(item)
        self._byte_cache = raw
        self._line_cache = parsed
        return list(parsed)

    def stop(self) -> None:
        proc = self.proc
        if proc is not None:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        self.tmp.cleanup()


def win_mod_uia_powershell() -> str | None:
    from say_pilot.uia import win as uia_win

    return uia_win._powershell()


def wait_until(predicate, *, timeout: float = 6.0, interval: float = 0.05):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval)
    return last


def session_nodes(snapshot) -> dict[str, object]:
    found: dict[str, object] = {}
    stack = list(snapshot.roots)
    while stack:
        node = stack.pop()
        ref = node.elements_ref if isinstance(node.elements_ref, dict) else {}
        aid = str(ref.get("automation_id") or "")
        if aid:
            found[aid] = node
        stack.extend(reversed(node.children))
    return found


def _force_foreground(hwnd: int) -> bool:
    """把本脚本启动的窗口置前；只在同一交互桌面切换自己的两个窗口。"""
    user32 = win_mod._user32()
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    kernel32.GetCurrentThreadId.restype = ctypes.c_uint32
    current = kernel32.GetCurrentThreadId()

    def thread_of(window: int) -> int:
        return int(user32.GetWindowThreadProcessId(window, None) or 0)

    foreground = int(user32.GetForegroundWindow() or 0)
    threads = {thread_of(foreground), thread_of(hwnd), current}
    attached: list[int] = []
    try:
        for thread in threads:
            if thread and thread != current:
                if user32.AttachThreadInput(current, thread, True):
                    attached.append(thread)
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        user32.SetActiveWindow(hwnd)
        user32.SetFocus(hwnd)
    finally:
        for thread in attached:
            user32.AttachThreadInput(current, thread, False)

    if wait_until(lambda: win_mod.is_front_window(hwnd), timeout=2.0, interval=0.05):
        return True
    # 前台锁开启时，AttachThreadInput 仍可能被最近输入规则挡住。
    # 一次 Alt 键按下/抬起会让系统把随后的 SetForegroundWindow 视为用户切换。
    user32.keybd_event(0x12, 0, 0, 0)
    try:
        user32.SetForegroundWindow(hwnd)
    finally:
        user32.keybd_event(0x12, 0, 2, 0)
    return bool(wait_until(lambda: win_mod.is_front_window(hwnd), timeout=2.0, interval=0.05))


def _near(point: dict, x: float, y: float, tolerance: float = 8.0) -> bool:
    return abs(float(point.get("x", 1e9)) - x) <= tolerance and abs(float(point.get("y", 1e9)) - y) <= tolerance


def _center(bounds) -> tuple[float, float]:
    return float(bounds.x + bounds.width / 2), float(bounds.y + bounds.height / 2)


def _mouse_between(events: list[dict], before_count: int) -> list[dict]:
    return [e for e in events[before_count:] if e.get("kind") == "mouse"]


def _assert_click_action(
    fixture: _Fixture, dispatcher: Dispatcher, pid: int, hwnd: int,
    nodes: dict[str, object], *, action: str, button: str, count: int,
) -> str:
    target_node = nodes["mousePad"]
    cx, cy = _center(target_node.bounds)
    before_events = len(fixture.read_events())
    started = time.perf_counter()
    result = dispatcher.act(pid, hwnd, target_node.element_id, action, quiet=False)
    elapsed_ms = (time.perf_counter() - started) * 1000
    assert result.ok and not result.degraded

    def observed() -> list[dict]:
        events = _mouse_between(fixture.read_events(), before_events)
        downs = [
            e for e in events
            if e.get("phase") == "down" and e.get("button") == button and _near(e, cx, cy)
        ]
        ups = [
            e for e in events
            if e.get("phase") == "up" and e.get("button") == button and _near(e, cx, cy)
        ]
        return downs if downs and ups and max(int(e.get("count", 0)) for e in downs) >= count else []

    downs = wait_until(observed, timeout=3.0)
    if not downs:
        raise AssertionError(
            f"{action}: 未观察到 {button} down/up（期望 ClickCount>={count}），"
            f"额外事件={_mouse_between(fixture.read_events(), before_events)}"
        )
    actual_max = max(int(e.get("count", 0)) for e in downs)
    return f"{len(downs)} down, max ClickCount={actual_max}, dispatcher={elapsed_ms:.1f} ms"


def _collect_baseline(fixture: _Fixture, info: dict, out_path: Path) -> str:
    from say_pilot.evaluation.baseline import (
        build_hardware_baseline, load_hardware_baseline, write_hardware_baseline,
    )
    from say_pilot.evaluation.executor import ScenarioExecutor
    from say_pilot.evaluation.runner import load_scenarios, run_scenarios
    from say_pilot.uia import win as uia_win

    scenario_path = Path(__file__).parents[1] / "src" / "say_pilot" / "evaluation" / "scenarios.json"
    builtins = {scenario.id: scenario for scenario in load_scenarios(scenario_path)}
    hwnd = int(info["hwnd"])

    scenarios = []
    for index in range(1, 6):
        scenarios.append(replace(
            builtins["connection-lost"], id=f"windows-real-action-{index}",
            title=f"Windows 真实 UIA 动作 {index}",
        ))
    for index in range(1, 6):
        scenarios.append(replace(
            builtins["unknown-target"], id=f"windows-real-observation-{index}",
            title=f"Windows 真实 UIA 观察 {index}",
        ))

    def action_backend(_scenario) -> None:
        pressed = uia_win.press(hwnd, "btnBaseline")
        if not pressed.get("ok"):
            raise RuntimeError(f"真实 UIA 动作未成功：{pressed}")
        raise RuntimeError("connection lost after real UIA press")

    def observation_backend(scenario):
        tree = uia_win.snapshot(hwnd)
        if not tree:
            raise RuntimeError("真实 UIA 快照为空")
        if scenario.id.endswith("old-screenshot"):
            return {"capture_id": "windows-real-snapshot"}
        return {"target": ""}

    base_executor = ScenarioExecutor(
        action_backend=action_backend,
        observation_backend=observation_backend,
    )

    class _MappedExecutor:
        def run(self, scenario):
            base_id = "connection-lost" if scenario.id.startswith("windows-real-action-") else "unknown-target"
            return base_executor.run(replace(scenario, id=base_id, title=builtins[base_id].title))

    report = run_scenarios(scenarios, _MappedExecutor())
    if not all(item.passed for item in report.results):
        failed = [(x.scenario_id, x.error, x.mismatch) for x in report.results if not x.passed]
        raise AssertionError(f"Windows 真实样本场景未全部通过：{failed}")
    action_samples = [x.action_ms for x in report.results if x.action_ms is not None]
    observation_samples = [x.observation_ms for x in report.results if x.observation_ms is not None]
    if len(action_samples) != 5 or len(observation_samples) != 5:
        raise AssertionError(
            f"样本数不符：action={len(action_samples)}, observation={len(observation_samples)}"
        )
    if any(x.model_round_trips is not None for x in report.results):
        raise AssertionError("未调用真实模型时不应产生 model_round_trips")

    os_name = py_platform.platform()
    processor = py_platform.processor() or py_platform.machine()
    baseline = build_hardware_baseline(
        report,
        device=f"Windows 桌面（{processor}）",
        os_name=os_name,
        model="unmeasured",
    )
    write_hardware_baseline(out_path, baseline)
    loaded = load_hardware_baseline(out_path)
    metrics = loaded.metrics
    return (
        f"{out_path}: action={metrics['average_action_ms']} ms（5 样本）,"
        f" observation={metrics['average_observation_ms']} ms（5 样本）,"
        f" model_round_trips={metrics['average_model_round_trips']}"
    )


def run_fixture_checks(fixture: _Fixture, info: dict, *, baseline_out: Path | None) -> None:
    pid = int(info["pid"])
    hwnd = int(info["hwnd"])
    sentinel = int(info["sentinel"])
    original_foreground = int(win_mod._user32().GetForegroundWindow() or 0)
    original_pointer = coords.pointer_position()

    resolver = Resolver(ttl_sec=180.0)
    dispatcher = Dispatcher(resolver)
    nodes: dict[str, object] = {}

    try:
        def preflight() -> str:
            if not win_mod.is_front_window(hwnd) and not _force_foreground(hwnd):
                raise AssertionError("无法把自建 WPF 主窗口置前")
            time.sleep(0.25)
            snap = refresh_uia(resolver, pid, hwnd)
            nodes.update(session_nodes(snap))
            required = {"mousePad", "paintedLabel", "dragPad", "txtInput", "btnBaseline", "scrollHost"}
            missing = sorted(required - set(nodes))
            if missing:
                raise AssertionError(f"UIA 树缺少控件：{missing}")
            if "press" in tuple(nodes["paintedLabel"].actions):
                raise AssertionError("自绘 Label 不应暴露 press/InvokePattern")
            return f"{snap.node_count} 个 UIA 节点，全部目标控件可见，paintedLabel 无 press"

        check("真实 WPF 夹具与 UIA 树", preflight)

        def click_check(action: str, button: str, count: int):
            return lambda: _assert_click_action(
                fixture, dispatcher, pid, hwnd, nodes,
                action=action, button=button, count=count,
            )

        check("真实左键单击", click_check("click", "Left", 1), mutates="移动指针与点击")
        time.sleep(0.15)
        check("真实右键单击", click_check("right_click", "Right", 1), mutates="移动指针与点击")
        time.sleep(0.65)
        check("真实双击 ClickCount=2", click_check("double_click", "Left", 2), mutates="移动指针与点击")
        time.sleep(0.65)
        check("真实三击 ClickCount=3", click_check("triple_click", "Left", 3), mutates="移动指针与点击")
        time.sleep(0.15)
        check("真实中键单击", click_check("middle_click", "Middle", 1), mutates="移动指针与点击")

        def scroll_check() -> str:
            events = fixture.read_events()
            offsets = [float(e["offset"]) for e in events if e.get("kind") == "scroll"]
            before = offsets[-1] if offsets else 0.0
            node = nodes["scrollHost"]
            target = Target(
                kind="coord", element_id="scrollHost", role=node.role,
                bounds=node.bounds, channel="vision",
            )
            result = dispatcher.dispatch(target, pid, hwnd, "scroll", "down:1", quiet=False)
            assert result.ok
            moved = wait_until(
                lambda: next(
                    (
                        float(e["offset"]) for e in fixture.read_events()[len(events):]
                        if e.get("kind") == "scroll" and float(e["offset"]) > before + 0.5
                    ),
                    None,
                ),
                timeout=3.0,
            )
            if moved is None:
                raise AssertionError(f"VerticalOffset 未增加：before={before}")
            return f"VerticalOffset {before:.2f} -> {moved:.2f}"

        check("真实滚轮向下滚动", scroll_check, mutates="移动指针与滚轮")

        def drag_check() -> str:
            node = nodes["dragPad"]
            cx, cy = _center(node.bounds)
            end_x, end_y = cx + 140.0, cy + 22.0
            before = len(fixture.read_events())
            result = dispatcher.act(
                pid, hwnd, node.element_id, "drag", f"{end_x:.0f},{end_y:.0f}", quiet=False
            )
            assert result.ok

            def got() -> list[dict]:
                mouse = _mouse_between(fixture.read_events(), before)
                downs = [e for e in mouse if e.get("phase") == "down" and e.get("button") == "Left"]
                ups = [e for e in mouse if e.get("phase") == "up" and e.get("button") == "Left"]
                moves = [e for e in mouse if e.get("phase") == "move"]
                return mouse if downs and ups and len(moves) >= 3 else []

            mouse = wait_until(got, timeout=3.0)
            if not mouse:
                raise AssertionError(f"拖拽轨迹不完整：{_mouse_between(fixture.read_events(), before)}")
            downs = [e for e in mouse if e.get("phase") == "down" and e.get("button") == "Left"]
            ups = [e for e in mouse if e.get("phase") == "up" and e.get("button") == "Left"]
            moves = [e for e in mouse if e.get("phase") == "move"]
            if not _near(downs[0], cx, cy):
                raise AssertionError(f"拖拽起点偏差：{downs[0]} vs ({cx}, {cy})")
            if float(ups[0].get("x", 0)) - float(downs[0].get("x", 0)) < 80:
                raise AssertionError(f"拖拽未产生明显横向位移：down={downs[0]}, up={ups[0]}")
            distinct = {(round(float(e["x"])), round(float(e["y"]))) for e in moves}
            if len(distinct) < 3:
                raise AssertionError(f"中间拖拽帧不足：{len(distinct)}")
            return f"down=({downs[0]['x']:.0f},{downs[0]['y']:.0f}) → up=({ups[0]['x']:.0f},{ups[0]['y']:.0f}), {len(distinct)} 个中间点"

        check("真实鼠标拖拽轨迹", drag_check, mutates="移动指针、按下与拖拽")

        def text_check() -> str:
            node = nodes["txtInput"]
            focus = dispatcher.act(pid, hwnd, node.element_id, "focus", quiet=False)
            assert focus.ok
            dispatcher.act(pid, hwnd, node.element_id, "key_press", "ctrl+a", quiet=False)
            dispatcher.act(pid, hwnd, node.element_id, "type_text", "中文🚀abc", quiet=False)
            wanted = "中文🚀abc"
            hit = wait_until(
                lambda: next(
                    (e.get("text") for e in reversed(fixture.read_events())
                     if e.get("kind") == "text" and e.get("text") == wanted),
                    None,
                ),
                timeout=5.0,
            )
            if hit != wanted:
                latest = next(
                    (e.get("text") for e in reversed(fixture.read_events()) if e.get("kind") == "text"),
                    "",
                )
                raise AssertionError(f"Text={latest!r}，期望 {wanted!r}")
            dispatcher.act(pid, hwnd, node.element_id, "key_press", "backspace", quiet=False)
            after = wait_until(
                lambda: next(
                    (e.get("text") for e in reversed(fixture.read_events())
                     if e.get("kind") == "text" and e.get("text") == "中文🚀ab"),
                    None,
                ),
                timeout=3.0,
            )
            if after != "中文🚀ab":
                raise AssertionError("backspace 未删除末尾字符")
            return "ctrl+a → 中文🚀abc → backspace → 中文🚀ab"

        check("真实键盘选择、Unicode/emoji 输入与退格", text_check, mutates="写入测试窗口")

        def degrade_check() -> str:
            node = nodes["paintedLabel"]
            cx, cy = _center(node.bounds)
            events = fixture.read_events()
            marker = len(events)
            result = dispatcher.act(pid, hwnd, node.element_id, "press", quiet=False)
            if not (result.ok and result.degraded):
                raise AssertionError(f"真实自绘控件未发生降级：{result}")
            clicked = wait_until(
                lambda: any(
                    e.get("kind") == "mouse" and e.get("phase") == "down"
                    and e.get("button") == "Left" and _near(e, cx, cy)
                    for e in fixture.read_events()[marker:]
                ),
                timeout=3.0,
            )
            if not clicked:
                raise AssertionError(
                    "降级后未收到真实鼠标按下；"
                    f"期望 ({cx}, {cy})，实际事件={fixture.read_events()[marker:]}"
                )
            return f"UIA ACTION_UNSUPPORTED → click，degraded=true，{result.detail}"

        check("自绘控件 press 在 quiet=false 下真实降级", degrade_check, mutates="移动指针与点击")

        def quiet_guard_check() -> str:
            node = nodes["paintedLabel"]
            if not _force_foreground(sentinel):
                raise AssertionError("无法把哨兵窗口置前")
            before = len(fixture.read_events())
            try:
                dispatcher.act(pid, hwnd, node.element_id, "press", quiet=True)
            except SayPilotError as exc:
                if exc.code is not ErrorCode.NOT_QUIET_CAPABLE:
                    raise AssertionError(f"错误码为 {exc.code}，期望 NOT_QUIET_CAPABLE") from exc
            else:
                raise AssertionError("后台窗口的 quiet=true 降级没有被拦截")
            time.sleep(0.2)
            injected = [e for e in fixture.read_events()[before:] if e.get("kind") == "mouse"]
            if injected:
                raise AssertionError(f"quiet=true 被拒绝后仍产生鼠标事件：{injected}")
            return "哨兵窗口前台时返回 NOT_QUIET_CAPABLE，且零注入"

        check("quiet=true 禁止后台降级", quiet_guard_check, mutates="切换自建窗口")

        if baseline_out is not None:
            def baseline_check() -> str:
                if not _force_foreground(hwnd):
                    raise AssertionError("采集基线前无法把主窗口置前")
                return _collect_baseline(fixture, info, baseline_out)

            check("Windows 动作与观察延迟基线", baseline_check, mutates="触发 UIA 按钮并写基线")
    finally:
        if original_pointer is not None:
            try:
                win_mod._user32().SetCursorPos(int(round(original_pointer.x)), int(round(original_pointer.y)))
            except Exception:  # noqa: BLE001 - 恢复失败不覆盖主检查结果
                pass
        if original_foreground and win_mod._user32().IsWindow(original_foreground):
            _force_foreground(original_foreground)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Windows 真实输入与延迟基线自检")
    parser.add_argument("--baseline-out", type=Path, help="写出固定设备硬件基线 JSON")
    args = parser.parse_args(argv)

    if not sys.platform.startswith("win"):
        print(f"这不是 Windows（platform={sys.platform}），脚本无事可做。")
        return 2
    if win_mod_uia_powershell() is None:
        print("找不到 Windows PowerShell 5.1，无法启动 WPF 夹具。")
        return 2

    fixture = _Fixture()
    try:
        info = fixture.start()
        run_fixture_checks(fixture, info, baseline_out=args.baseline_out)
    except Exception as exc:  # noqa: BLE001
        RESULTS.append(("夹具运行", False, f"{type(exc).__name__}: {exc}"))
        print(f"FAIL  [夹具运行]: {type(exc).__name__}: {exc}")
        if os.environ.get("CU_SELFTEST_VERBOSE"):
            traceback.print_exc()
    finally:
        fixture.stop()

    failed = [name for name, ok, _ in RESULTS if not ok]
    print(f"\n合计：{len(RESULTS) - len(failed)}/{len(RESULTS)} PASS")
    if failed:
        print("失败项：" + "、".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
