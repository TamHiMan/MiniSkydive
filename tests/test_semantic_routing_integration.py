import asyncio
import json

import skydive_agent.agent.runtime as runtime_module
from skydive_agent.actions.executor import CallbackExecutor
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ActionResult


class _SemanticRouteLLM:
    def __init__(self, route_payload, action_lines):
        self.route_payload = route_payload
        self.action_lines = action_lines
        self.last_usage = {}
        self.last_ttft_ms = 1.0
        self.route_messages = []
        self.action_messages = []
        self.reflect_messages = []

    async def complete_json(self, messages, **_kwargs):
        self.route_messages.append(messages)
        return LLMCallResult(content=json.dumps(self.route_payload, ensure_ascii=False))

    async def stream_fast_action(self, messages):
        self.action_messages.append(messages)
        for line in self.action_lines:
            yield line + "\n"

    async def reflect_low_thinking(self, messages):
        self.reflect_messages.append(messages)
        return LLMCallResult(
            content=json.dumps({
                "task_completed": True,
                "should_continue": False,
                "next_action_plan": "",
                "reason": "verified",
                "confidence": 0.99,
            }),
            elapsed_ms=1.0,
        )

    async def aclose(self):
        return None


def _route_payload(domain: str, **overrides):
    data = {
        "task_domain": domain,
        "target_app": "Freeform",
        "confidence": 0.96,
        "needs_confirmation": domain in {"ask_clarification", "protected_manual"},
        "requires_canvas_verification": domain == "in_app_canvas_draw",
        "requires_save_verification": domain == "in_app_canvas_draw",
        "reason": f"semantic route: {domain}",
    }
    data.update(overrides)
    return data


def _make_runtime(tmp_path, llm, executed, *, accessibility=True):
    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.auto_capture_screen = False
    cfg.agent.semantic_routing = True
    cfg.llm.model = "semantic-vision-test"
    cfg.llm.base_url = "https://example.invalid/v1"

    async def execute(cmd, _frame):
        executed.append((cmd.verb, cmd.raw))
        return ActionResult(command=cmd, ok=True, simulated=True)

    return SkyDiveRuntime(
        cfg,
        llm=llm,
        asr=MockASR(),
        executor=CallbackExecutor(execute),
        history=HistoryStore(tmp_path, session_id="semantic-route"),
    )


def test_semantic_route_guides_in_app_drawing_and_records_app_memory(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_module, "_frontmost_application_name", lambda: "Freeform")
    monkeypatch.setattr(
        runtime_module,
        "check_macos_permissions",
        lambda: {"screen_recording": True, "accessibility": True},
    )
    llm = _SemanticRouteLLM(
        _route_payload("in_app_canvas_draw"),
        [
            "pen 100 100 200 200 color=coral width=6",
            "circle 300 300 30 color=sky width=5",
            "stroke 400 400 450 450 500 400",
            "drag 520 400 560 440",
            'done "完成"',
        ],
    )
    executed = []
    rt = _make_runtime(tmp_path, llm, executed)

    result = asyncio.run(rt.submit_text("在 Freeform 里画一只小猫并保存", wait=True))

    assert result["status"] == "completed"
    assert result["route"]["task_domain"] == "in_app_canvas_draw"
    assert "pen" not in [verb for verb, _ in executed]
    assert {"stroke", "drag"} <= {verb for verb, _ in executed}
    route_text = json.dumps(llm.route_messages[0], ensure_ascii=False)
    assert "in_app_canvas_draw" in route_text
    assert "在 Freeform 里画一只小猫并保存" in route_text
    action_text = json.dumps(llm.action_messages[0], ensure_ascii=False)
    assert "SEMANTIC ROUTE" in action_text
    assert "in_app_canvas_draw" in action_text
    reflection_text = json.dumps(llm.reflect_messages[-1], ensure_ascii=False)
    assert "real in-app canvas drawing task" in reflection_text
    snapshot = rt.app_memory.snapshot()
    freeform = snapshot["apps"]["Freeform"]
    assert freeform["route_success_count"] == 1
    assert freeform["canvas_verification"]["passed"] == 1
    assert freeform["canvas_verification"]["real_brush_passed"] == 1


def test_low_confidence_route_fails_closed_and_blocks_fast_actions(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_module, "_frontmost_application_name", lambda: "Safari")
    monkeypatch.setattr(
        runtime_module,
        "check_macos_permissions",
        lambda: {"screen_recording": True, "accessibility": True},
    )
    llm = _SemanticRouteLLM(
        _route_payload("regular_desktop", confidence=0.31),
        [
            "click 100 100",
            'say "请先确认你是要标注还是要在应用画布中绘制"',
            'done "已请求澄清"',
        ],
    )
    executed = []
    rt = _make_runtime(tmp_path, llm, executed)

    result = asyncio.run(rt.submit_text("帮我处理一下当前页面", wait=True))

    assert result["route"]["task_domain"] == "ask_clarification"
    assert "click" not in [verb for verb, _ in executed]
    assert "say" in [verb for verb, _ in executed]


def test_missing_accessibility_turns_canvas_draw_route_into_clarification_only(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_module, "_frontmost_application_name", lambda: "Freeform")
    monkeypatch.setattr(
        runtime_module,
        "check_macos_permissions",
        lambda: {"screen_recording": True, "accessibility": False},
    )
    llm = _SemanticRouteLLM(
        _route_payload("in_app_canvas_draw"),
        [
            "stroke 100 100 200 200",
            'say "需要先开启辅助功能权限"',
            'done "等待授权"',
        ],
    )
    executed = []
    rt = _make_runtime(tmp_path, llm, executed, accessibility=False)

    result = asyncio.run(rt.submit_text("在 Freeform 里画一个圆并保存", wait=True))

    assert result["route"]["task_domain"] == "in_app_canvas_draw"
    assert "stroke" not in [verb for verb, _ in executed]
    assert "say" in [verb for verb, _ in executed]
    reflection_text = json.dumps(llm.reflect_messages[-1], ensure_ascii=False)
    assert "Evidence of at least one successful real in-app drawing command: no" in reflection_text
