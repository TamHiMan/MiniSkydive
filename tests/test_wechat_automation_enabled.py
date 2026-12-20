import asyncio
import json

import skydive_agent.agent.runtime as runtime_module
from skydive_agent.actions.executor import CallbackExecutor
from skydive_agent.agent.prompts import SHARED_SYSTEM_PROMPT
from skydive_agent.agent.router import REGULAR_DESKTOP_VERBS, IntentRouter
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ActionResult


class _WeChatAutomationLLM:
    def __init__(self):
        self.last_usage = {}
        self.last_ttft_ms = 1.0

    async def complete_json(self, _messages, **_kwargs):
        return LLMCallResult(content=json.dumps({
            "task_domain": "regular_desktop",
            "target_app": "WeChat",
            "confidence": 0.98,
            "needs_confirmation": False,
            "requires_canvas_verification": False,
            "requires_save_verification": False,
            "reason": "normal desktop GUI automation",
        }))

    async def stream_fast_action(self, _messages):
        yield "click 100 100\n"
        yield 'type "hello"\n'
        yield "press cmd+v\n"
        yield "scroll 100 100 0 120\n"
        yield 'done "已操作微信"\n'

    async def reflect_low_thinking(self, _messages):
        return LLMCallResult(content=json.dumps({
            "task_completed": True,
            "should_continue": False,
            "next_action_plan": "",
        }))

    async def aclose(self):
        return None


def test_prompt_no_longer_contains_wechat_protected_input_rule():
    assert "WeChat/微信 is protected" not in SHARED_SYSTEM_PROMPT
    assert "protected_app_input_blocked" not in SHARED_SYSTEM_PROMPT


def test_wechat_model_route_allows_regular_desktop_input():
    decision = asyncio.run(
        IntentRouter(_WeChatAutomationLLM()).route(
            "在微信里点击发送并输入消息",
            frontmost_app="WeChat",
            available_capabilities={"vision": True, "accessibility": True},
        )
    )

    assert decision.task_domain == "regular_desktop"
    assert decision.target_app == "WeChat"
    assert decision.allowed_verbs == REGULAR_DESKTOP_VERBS
    assert {"click", "type", "press", "scroll"} <= decision.allowed_verbs


def test_wechat_frontmost_runtime_executes_synthetic_input(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_module, "_frontmost_application_name", lambda: "WeChat")
    monkeypatch.setattr(
        runtime_module,
        "check_macos_permissions",
        lambda: {"screen_recording": True, "accessibility": True},
    )
    executed = []

    async def execute(cmd, _frame):
        executed.append(cmd.verb)
        return ActionResult(command=cmd, ok=True, simulated=False)

    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.auto_capture_screen = False
    cfg.agent.semantic_routing = True
    cfg.agent.dry_run = False
    cfg.llm.model = "vision-test"
    cfg.llm.base_url = "https://example.invalid/v1"
    rt = SkyDiveRuntime(
        cfg,
        llm=_WeChatAutomationLLM(),
        asr=MockASR(),
        executor=CallbackExecutor(execute),
        history=HistoryStore(tmp_path, session_id="wechat-automation"),
    )

    result = asyncio.run(rt.submit_text("在微信里点击并输入消息", wait=True))

    assert result["status"] == "completed"
    assert {"click", "type", "press", "scroll"}.issubset(set(executed))
