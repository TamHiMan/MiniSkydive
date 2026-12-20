import asyncio
import json
from types import SimpleNamespace

import skydive_agent.agent.runtime as runtime_module
from skydive_agent.actions.executor import CallbackExecutor
from skydive_agent.actions.parser import parse_action_line
from skydive_agent.api.skydive_session import _SkydiveWireExecutor
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.agent.prompts import SHARED_SYSTEM_PROMPT
from skydive_agent.types import ActionResult


class _OverlayThenStrokeLLM:
    def __init__(self):
        self.last_usage = {}
        self.last_ttft_ms = 1.0

    async def stream_fast_action(self, _messages):
        yield "pen 100 100 200 200 color=coral width=6\n"
        yield "circle 300 300 30 color=sky width=5\n"
        yield "ellipse 350 350 20 40 0 color=mint width=5\n"
        yield "stroke 400 400 450 450 500 400\n"
        yield "circle 450 450 20\n"
        yield "ellipse 500 450 25 15 0\n"
        yield "drag 520 400 560 440\n"
        yield 'done "ok"\n'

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


def test_in_app_drawing_goal_classifier_distinguishes_overlay_annotation():
    assert "HARD ROUTING RULE" in SHARED_SYSTEM_PROMPT
    assert "overlay_forbidden_for_in_app_drawing" in SHARED_SYSTEM_PROMPT
    assert runtime_module.goal_requires_in_app_drawing(
        "在 Freeform 里用画笔实际画一只兔子并保存",
        frontmost_app="Freeform",
    )
    assert runtime_module.goal_requires_in_app_drawing(
        "去点击画笔，然后我用画笔画，我要保存下来的东西",
        frontmost_app="Freeform",
    )
    assert not runtime_module.goal_requires_in_app_drawing(
        "在屏幕上圈出这个按钮并高亮",
        frontmost_app="Safari",
    )
    assert runtime_module.goal_requires_in_app_drawing(
        "Draw a cat in Freeform with its brush, save it, and do not use the transparent overlay.",
        frontmost_app="Freeform",
    )
    assert runtime_module.goal_requires_in_app_drawing(
        "在 Freeform 里用画笔圈出重点并标注，完成后保存",
        frontmost_app="Freeform",
    )
    assert runtime_module.goal_requires_in_app_drawing(
        "In Freeform, use the pen tool to make a flower and save it.",
        frontmost_app="Freeform",
    )
    assert runtime_module.goal_requires_in_app_drawing(
        "在 Freeform 里帮我画",
        frontmost_app="Freeform",
    )
    assert runtime_module.goal_requires_in_app_drawing(
        "在 Freeform 里画小猫",
        frontmost_app="Freeform",
    )
    assert runtime_module.goal_requires_in_app_drawing(
        "在 Freeform 里随便画",
        frontmost_app="Freeform",
    )
    assert runtime_module.goal_requires_in_app_drawing(
        "在 Freeform 里画三朵花",
        frontmost_app="Freeform",
    )
    assert not runtime_module.goal_requires_in_app_drawing(
        "Draw a circle around this button and highlight it.",
        frontmost_app="Freeform",
    )
    assert not runtime_module.goal_requires_in_app_drawing(
        "Draw an arrow pointing to the error.",
        frontmost_app="Freeform",
    )
    assert not runtime_module.goal_requires_in_app_drawing(
        "在按钮旁边画个箭头",
        frontmost_app="Freeform",
    )
    assert not runtime_module.goal_requires_in_app_drawing(
        "Draw a sticky note on the screen and highlight the title.",
        frontmost_app="Safari",
    )
    assert not runtime_module.goal_requires_in_app_drawing(
        "Do not draw in Freeform; just draw a circle around this button and highlight it.",
        frontmost_app="Freeform",
    )


def test_drawing_app_goal_blocks_overlay_and_allows_real_stroke(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_module, "_frontmost_application_name", lambda: "Freeform")
    executed: list[str] = []
    executed_raw: list[str] = []
    failed: list[tuple[str, str | None]] = []

    async def execute(cmd, _frame):
        executed.append(cmd.verb)
        executed_raw.append(cmd.raw)
        return ActionResult(command=cmd, ok=True, simulated=True)

    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.auto_capture_screen = False
    rt = SkyDiveRuntime(
        cfg,
        llm=_OverlayThenStrokeLLM(),
        asr=MockASR(),
        executor=CallbackExecutor(execute),
        history=HistoryStore(tmp_path, session_id="drawing-guard"),
    )
    rt.on_event(lambda ev: failed.append((ev.data.get("verb", ""), ev.data.get("error"))) if ev.type == "action.result" and not ev.data.get("ok") else None)

    result = asyncio.run(rt.submit_text(
        "在 Freeform 里用软件自己的画笔实际画一只兔子，不要屏幕浮层，画完保存",
        wait=True,
    ))

    assert result["status"] == "completed"
    assert "pen" not in executed
    assert "stroke" in executed
    assert "circle" in executed
    assert "ellipse" in executed
    assert "drag" in executed
    assert "circle 300 300 30 color=sky width=5" not in executed_raw
    assert "ellipse 350 350 20 40 0 color=mint width=5" not in executed_raw
    assert any(verb == "pen" and error and "overlay_forbidden" in error for verb, error in failed)


def test_early_partial_in_freeform_cannot_execute_overlay_pen(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_module, "_frontmost_application_name", lambda: "Freeform")
    executed_raw: list[str] = []

    async def execute(cmd, _frame):
        executed_raw.append(cmd.raw)
        return ActionResult(command=cmd, ok=True, simulated=True)

    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.auto_capture_screen = False
    rt = SkyDiveRuntime(
        cfg,
        llm=_OverlayThenStrokeLLM(),
        asr=MockASR(),
        executor=CallbackExecutor(execute),
        history=HistoryStore(tmp_path, session_id="drawing-guard-partial"),
    )

    result = asyncio.run(rt.submit_partial_speech("在 Freeform 里帮我画", wait=True))

    assert result["status"] == "early_noop"
    assert executed_raw == []


def test_real_in_app_stroke_does_not_mirror_overlay_ink_before_execution():
    events: list[str] = []
    executed: list[str] = []
    frame = runtime_module.ScreenFrame(jpeg_bytes=b"x", width=1470, height=956, seq=1)

    class _Session:
        mode = "drive"
        latest_app_frame = frame
        latest_app_seq = 1
        runtime = SimpleNamespace(cfg=SimpleNamespace(agent=SimpleNamespace(coord_space="pixel")))
        base_runtime = runtime

        def _resolved_target(self):
            return "macos"

        async def emit(self, kind, **_data):
            events.append(kind)

    class _Executor:
        async def execute(self, cmd, _frame):
            executed.append(cmd.verb)
            return ActionResult(command=cmd, ok=True)

    bridge = _SkydiveWireExecutor(_Session())
    bridge._local_executor = lambda: _Executor()
    cmd = parse_action_line("stroke 400 400 450 450 500 400")
    assert cmd is not None

    result = asyncio.run(bridge.execute(cmd, frame))

    assert result.ok
    assert executed == ["stroke"]
    assert "ink.draw" not in events
