import asyncio
import json

import pytest

import skydive_agent.agent.runtime as runtime_module
from skydive_agent.actions.bash_tool import regular_desktop_slow_bash_reason
from skydive_agent.actions.executor import CallbackExecutor
from skydive_agent.agent.runtime import SkyDiveRuntime, _route_verification_policy
from skydive_agent.agent.router import RouteDecision
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ActionResult
from skydive_agent.agent.router import (
    CLARIFICATION_VERBS,
    REGULAR_DESKTOP_VERBS,
)


@pytest.mark.parametrize(
    "command",
    [
        "osascript -e 'tell application \"System Events\" to keystroke \"f\" using command down'",
        "/usr/bin/osascript -e 'tell application \"WeChat\" to activate'",
        "sh -c 'osascript -e \"tell application \\\"WeChat\\\" to activate\"'",
        "env osascript -e 'tell application \"WeChat\" to activate'",
        "x=osascript; $x -e 'tell application \"WeChat\" to activate'",
        "cat history.txt; osascript -e 'tell application \"WeChat\" to activate'",
        "cat $(which osascript)",
        "rg --pre osascript pattern history.txt",
        "screencapture -x /tmp/now.png",
        "swift -e 'import CoreGraphics; _ = CGWindowListCopyWindowInfo(.optionAll, kCGNullWindowID)'",
        "python3 -c 'from Quartz import CGWindowListCopyWindowInfo'",
        "open -a WeChat",
        "cliclick c:100,120",
        "cat history.txt > /tmp/history-copy.txt",
    ],
)
def test_gui_control_shell_commands_are_classified(command):
    """验证 regular_desktop 慢思考的路径/引用/变量/解释器/控制符绕过均被只读白名单拒绝。"""
    assert regular_desktop_slow_bash_reason(command)


@pytest.mark.parametrize(
    "command",
    [
        "wc -l history.txt events.jsonl",
        "ls -la frames",
        "rg -n ERROR history.txt",
        "rg -n 'osascript|System Events|CGWindowListCopyWindowInfo' history.txt",
        "grep -n \"Quartz\" config.py",
        "cat \"System Events notes.txt\"",
        "cat config.toml",
    ],
)
def test_local_read_only_shell_commands_remain_allowed(command):
    """验证含自动化触发词的普通只读搜索不被误伤，白名单命令返回 None。"""
    assert regular_desktop_slow_bash_reason(command) is None


class _GuiBashLoopLLM:
    """模拟慢模型连续尝试 osascript 控制微信；验证运行时阻断后强制回到原生 GUI 动作。"""

    def __init__(self):
        """初始化动作/反思调用记录与固定耗时字段。"""
        self.last_usage = {}
        self.last_ttft_ms = 1.0
        self.action_messages = []
        self.reflect_calls = 0

    async def stream_fast_action(self, messages):
        """首步打开微信，次步在阻断反馈后执行原生点击、输入与完成。"""
        self.action_messages.append(messages)
        lines = (
            ['open_app "WeChat"', 'done "opened"']
            if len(self.action_messages) == 1
            else ['click 500 200', 'type "联系人甲"', 'say "已完成"', 'done "done"']
        )
        for line in lines:
            yield line + "\n"

    async def reflect_low_thinking(self, _messages):
        """先两次尝试 shell GUI 控制，再确认任务完成，制造真实日志中的循环模式。"""
        self.reflect_calls += 1
        if self.reflect_calls == 1:
            payload = {
                "task_completed": False,
                "should_continue": True,
                "next_action_plan": "run_bash osascript -e 'tell application \"WeChat\" to activate'",
            }
        elif self.reflect_calls == 2:
            payload = {
                "task_completed": False,
                "should_continue": True,
                "next_action_plan": "run_bash screencapture -x /tmp/wechat.png",
            }
        else:
            payload = {
                "task_completed": True,
                "should_continue": False,
                "next_action_plan": "",
            }
        return LLMCallResult(content=json.dumps(payload, ensure_ascii=False))

    async def aclose(self):
        """兼容运行时关闭协议，无外部资源。"""
        return None


def _make_runtime(tmp_path, llm, executed, route):
    """创建带固定 regular_desktop 路由的运行时；仅用内存假执行器，无外部副作用。"""
    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.auto_capture_screen = False
    cfg.agent.semantic_routing = True
    cfg.agent.reflect_mode = "always"
    cfg.agent.allow_slow_bash = True
    cfg.agent.max_steps_per_task = 3
    cfg.llm.model = "semantic-test"
    cfg.llm.base_url = "https://example.invalid/v1"

    async def execute(cmd, _frame):
        executed.append((cmd.verb, cmd.raw))
        return ActionResult(command=cmd, ok=True, simulated=False)

    rt = SkyDiveRuntime(
        cfg,
        llm=llm,
        asr=MockASR(),
        executor=CallbackExecutor(execute),
        history=HistoryStore(tmp_path, session_id="gui-shell-guard"),
    )

    async def fake_route_goal(goal, frame, *, prior_dialogue=None):
        rt._active_route = route
        return route

    rt._route_goal = fake_route_goal  # type: ignore[method-assign]
    return rt


def test_slow_gui_shell_control_is_blocked_and_returns_to_native_gui(tmp_path, monkeypatch):
    """验证慢模型不能以 osascript/screencapture 替代 GUI 动作，连续两次尝试后立即切回 fast 动作。"""
    monkeypatch.setattr(runtime_module, "_frontmost_application_name", lambda: "WeChat")
    monkeypatch.setattr(
        runtime_module,
        "check_macos_permissions",
        lambda: {"screen_recording": True, "accessibility": True},
    )

    async def forbidden_bash(*_args, **_kwargs):
        raise AssertionError("GUI-control shell must be blocked before run_safe_bash")

    monkeypatch.setattr(runtime_module, "run_safe_bash", forbidden_bash)
    route = RouteDecision(
        task_domain="regular_desktop",
        target_app="WeChat",
        confidence=0.96,
        needs_confirmation=False,
        allowed_verbs=REGULAR_DESKTOP_VERBS,
        forbidden_verbs=frozenset(),
        requires_canvas_verification=False,
        requires_save_verification=False,
        reason="在微信中搜索联系人",
        source="llm",
    )
    llm = _GuiBashLoopLLM()
    executed = []
    rt = _make_runtime(tmp_path, llm, executed, route)

    result = asyncio.run(rt.submit_text("在微信里搜索联系人甲", wait=True))

    assert result["status"] == "completed"
    assert llm.reflect_calls >= 3
    second_prompt = json.dumps(llm.action_messages[1], ensure_ascii=False)
    assert "GUI shell control" in second_prompt
    assert ("click", "click 500 200") in executed
    assert not any(verb == "bash" for verb, _ in executed)


def test_regular_desktop_route_policy_forbids_shell_gui_control():
    """验证 regular_desktop 的反思策略明确要求原生 GUI 动作，不能再用 shell 自动化 App。"""
    route = RouteDecision(
        task_domain="regular_desktop",
        target_app="WeChat",
        confidence=0.96,
        needs_confirmation=False,
        allowed_verbs=REGULAR_DESKTOP_VERBS,
        forbidden_verbs=frozenset(),
        requires_canvas_verification=False,
        requires_save_verification=False,
        reason="普通桌面任务",
        source="llm",
    )
    text = _route_verification_policy(route, real_canvas_input_ok=False)
    assert "native GUI" in text
    assert "run_bash" in text
    assert "osascript" in text
