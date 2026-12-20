import asyncio
import json

import skydive_agent.agent.runtime as runtime_module
from skydive_agent.actions.executor import CallbackExecutor
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.agent.prompts import SHARED_SYSTEM_PROMPT
from skydive_agent.types import ActionResult


class _WeChatActionsLLM:
    def __init__(self):
        self.last_usage = {}
        self.last_ttft_ms = 1.0

    async def stream_fast_action(self, _messages):
        yield 'open_app "WeChat"\n'
        yield "click 100 100\n"
        yield 'type "hello"\n'
        yield "press cmd+v\n"
        yield "scroll 100 100 0 120\n"
        yield "stroke 100 100 120 120\n"
        yield 'say "微信已设为受保护应用，请手动操作"\n'
        yield 'done "protected"\n'

    async def reflect_low_thinking(self, _messages) -> LLMCallResult:
        return LLMCallResult(
            content=json.dumps({
                "task_completed": True,
                "should_continue": False,
                "next_action_plan": "",
                "reason": "done",
                "confidence": 0.99,
            }),
            elapsed_ms=1.0,
        )

    async def aclose(self):
        return None


def test_protected_input_app_classifier_covers_wechat_names():
    assert "WeChat/微信 is protected" in SHARED_SYSTEM_PROMPT
    assert "protected_app_input_blocked" in SHARED_SYSTEM_PROMPT
    assert runtime_module.is_protected_input_app("WeChat")
    assert runtime_module.is_protected_input_app("微信")
    assert not runtime_module.is_protected_input_app("Safari")
    assert not runtime_module.is_protected_input_app("WeChat Work")
    assert not runtime_module.is_protected_input_app("Weixin Work")
    assert not runtime_module.is_protected_input_app("企业微信")
    assert not runtime_module.is_protected_input_app("微信读书")


def test_wechat_blocks_synthetic_input_but_allows_open_and_reply(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_module, "_frontmost_application_name", lambda: "WeChat")
    executed: list[str] = []
    blocked: list[tuple[str, str | None]] = []

    async def execute(cmd, _frame):
        executed.append(cmd.verb)
        return ActionResult(command=cmd, ok=True, simulated=True)

    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.auto_capture_screen = False
    rt = SkyDiveRuntime(
        cfg,
        llm=_WeChatActionsLLM(),
        asr=MockASR(),
        executor=CallbackExecutor(execute),
        history=HistoryStore(tmp_path, session_id="wechat-guard"),
    )
    rt.on_event(
        lambda ev: blocked.append((ev.data.get("verb", ""), ev.data.get("error")))
        if ev.type == "action.result" and not ev.data.get("ok")
        else None
    )

    result = asyncio.run(rt.submit_text("帮我在微信里回复消息", wait=True))

    assert result["status"] == "completed"
    assert executed == ["open_app", "say", "done"]
    for verb in ("click", "type", "press", "scroll", "stroke"):
        assert any(v == verb and error and "protected_app_input_blocked" in error for v, error in blocked)


def test_non_protected_app_still_allows_input(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_module, "_frontmost_application_name", lambda: "Safari")
    executed: list[str] = []

    class _SafariClickLLM(_WeChatActionsLLM):
        async def stream_fast_action(self, _messages):
            yield "click 100 100\n"
            yield 'done "ok"\n'

    async def execute(cmd, _frame):
        executed.append(cmd.verb)
        return ActionResult(command=cmd, ok=True, simulated=True)

    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.auto_capture_screen = False
    rt = SkyDiveRuntime(
        cfg,
        llm=_SafariClickLLM(),
        asr=MockASR(),
        executor=CallbackExecutor(execute),
        history=HistoryStore(tmp_path, session_id="safari-control"),
    )

    result = asyncio.run(rt.submit_text("点击 Safari 页面", wait=True))

    assert result["status"] == "completed"
    assert "click" in executed


def test_wechat_early_partial_cannot_inject_click(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_module, "_frontmost_application_name", lambda: "微信")
    executed: list[str] = []

    class _PartialClickLLM(_WeChatActionsLLM):
        async def stream_fast_action(self, _messages):
            yield "click 100 100\n"
            yield "noop\n"

    async def execute(cmd, _frame):
        executed.append(cmd.verb)
        return ActionResult(command=cmd, ok=True, simulated=True)

    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.auto_capture_screen = False
    rt = SkyDiveRuntime(
        cfg,
        llm=_PartialClickLLM(),
        asr=MockASR(),
        executor=CallbackExecutor(execute),
        history=HistoryStore(tmp_path, session_id="wechat-partial"),
    )

    result = asyncio.run(rt.submit_partial_speech("在微信里点击", wait=True))

    assert result["status"] == "early_noop"
    assert "click" not in executed
