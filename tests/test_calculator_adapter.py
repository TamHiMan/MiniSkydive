import asyncio
import json
from decimal import Decimal, InvalidOperation
from threading import Event

import pytest

import skydive_agent.actions.executor as executor_module
import skydive_agent.agent.runtime as runtime_module
from skydive_agent.actions.calculator_adapter import (
    CalculatorAccessibilityAdapter,
    _calculator_display_matches,
    _parse_calculator_display,
    evaluate_basic_expression,
    extract_calculator_expression,
    format_decimal_result,
    resolve_calculator_expression,
)
from skydive_agent.actions.android_executor import AndroidExecutor
from skydive_agent.actions.executor import CallbackExecutor, MacOSExecutor
from skydive_agent.actions.parser import parse_action_line
from skydive_agent.actions.windows_executor import WindowsExecutor
from skydive_agent.agent.router import REGULAR_DESKTOP_VERBS
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ActionCommand, ActionResult


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("打开计算器，计算 12+30，并把结果显示给我。", "12+30"),
        ("用计算器算一下 8 × 7", "8*7"),
        ("Calculate 10 / 4 in Calculator", "10/4"),
        ("计算器计算 2*(3+4)", None),  # 基础适配器不冒险支持嵌套括号
        ("帮我打开微信", None),
    ],
)
def test_extract_calculator_expression_requires_context_and_basic_arithmetic(text, expected):
    """验证只从带计算器语境的目标中提取基础四则表达式，不误触发其他应用任务。"""
    assert extract_calculator_expression(text) == expected


def test_extract_calculator_expression_can_accept_bare_expression_for_internal_call():
    """验证内部显式调用可要求无语境解析纯表达式，普通用户入口仍默认要求计算器语境。"""
    assert extract_calculator_expression("12+30") is None
    assert extract_calculator_expression("12+30", require_context=False) == "12+30"


@pytest.mark.parametrize(
    ("expr", "expected"),
    [("12+30", "42"), ("2+3*4", "14"), ("10/4", "2.5"), ("7-10", "-3")],
)
def test_evaluate_basic_expression_uses_safe_arithmetic(expr, expected):
    """验证表达式白名单支持四则/优先级/负数并正确格式化结果。"""
    assert format_decimal_result(evaluate_basic_expression(expr)) == expected


def test_evaluate_basic_expression_preserves_long_decimal_precision():
    """验证长小数直接按源码字面量转 Decimal，不因经过二进制 float 丢失精度。"""
    value = evaluate_basic_expression("0.1234567890123456789+1")
    assert format_decimal_result(value) == "1.1234567890123456789"


@pytest.mark.parametrize("expr", ["1/0", "__import__('os').system('id')", "2**8", "abc+1"])
def test_evaluate_basic_expression_rejects_division_zero_and_code(expr):
    """验证除零、幂运算、变量与任意代码都不在计算器 AST 白名单中。"""
    with pytest.raises((ValueError, SyntaxError)):
        evaluate_basic_expression(expr)


def test_calculator_adapter_presses_exact_controls_and_checks_current_display():
    """验证适配器清屏、逐键输入、按等号，并只接受当前显示值与期望一致的结果。"""
    state = {"pressed": [], "display": "0", "foreground": 99}

    def press(identifier):
        state["pressed"].append(identifier)
        if identifier == "AllClear":
            state["display"] = "0"
        if identifier == "Equals":
            state["display"] = "42"

    adapter = CalculatorAccessibilityAdapter(
        ensure_running=lambda: 123,
        press_button=press,
        read_display=lambda: state["display"],
        foreground_pid=lambda: state["foreground"],
        sleep=lambda _seconds: None,
    )
    result = adapter.calculate("12+30")

    assert state["pressed"] == [
        "AllClear", "One", "Two", "Add", "Three", "Zero", "Equals",
    ]
    assert result == {"expression": "12+30", "result": "42", "background_preserved": True}


def test_calculator_adapter_rejects_stale_history_or_wrong_display_as_success():
    """验证显示值不是期望结果时立即失败，不能被计算器侧栏旧历史里的 42 误导。"""
    adapter = CalculatorAccessibilityAdapter(
        ensure_running=lambda: 123,
        press_button=lambda _identifier: None,
        read_display=lambda: "0",
        foreground_pid=lambda: 99,
        sleep=lambda _seconds: None,
    )
    with pytest.raises(RuntimeError, match="expected 42, display shows 0"):
        adapter.calculate("12+30")


def test_calculator_adapter_rejects_when_clear_does_not_reset_stale_42():
    """验证旧显示一直是42且按键全无效时，清屏校验会失败，不会碰巧等于期望结果而假成功。"""
    adapter = CalculatorAccessibilityAdapter(
        ensure_running=lambda: 123,
        press_button=lambda _identifier: None,
        read_display=lambda: "42",
        foreground_pid=lambda: 99,
        sleep=lambda _seconds: None,
    )
    with pytest.raises(RuntimeError, match="clear verification failed"):
        adapter.calculate("12+30")


def test_calculator_adapter_accepts_calculator_rounded_repeating_decimal():
    """验证循环小数按计算器约16位有效数字舍入后可通过，而明显错误的0.33仍被拒绝。"""
    def adapter_for(display: str) -> CalculatorAccessibilityAdapter:
        state = {"display": "0"}

        def press(identifier: str) -> None:
            if identifier == "AllClear":
                state["display"] = "0"
            elif identifier == "Equals":
                state["display"] = display

        return CalculatorAccessibilityAdapter(
            ensure_running=lambda: 123,
            press_button=press,
            read_display=lambda: state["display"],
            foreground_pid=lambda: 99,
            sleep=lambda _seconds: None,
        )

    assert adapter_for("0.33333333…").calculate("1/3")["result"] == "0.33333333…"
    with pytest.raises(RuntimeError) as exc_info:
        adapter_for("0.33…").calculate("1/3")
    assert "calculator verification failed: expected 0.333333" in str(exc_info.value)
    assert "display shows 0.33…" in str(exc_info.value)


def test_calculator_display_rejects_wrong_last_digit_loose_relative_match_and_nonfinite():
    """验证仅接受Calculator真实ROUND_HALF_UP结果显示，错误末位、宽松容差与非有限值均被拒绝。"""
    expected_long = evaluate_basic_expression("0.1234567890123456789+1")
    assert _calculator_display_matches(Decimal("1.12345679"), expected_long, truncated=True)
    assert not _calculator_display_matches(Decimal("1.12345678"), expected_long, truncated=True)
    third = evaluate_basic_expression("1/3")
    assert not _calculator_display_matches(Decimal("0.3333333333333332"), third, truncated=False)
    assert not _calculator_display_matches(Decimal("1000000000000000"), Decimal("1000000000000001"))
    assert not _calculator_display_matches(Decimal("sNaN"), expected_long, truncated=False)
    with pytest.raises(InvalidOperation):
        _parse_calculator_display("sNaN")


def test_calculator_adapter_retries_transient_empty_ax_display_read():
    """验证后台刚启动时 AX 树短暂缺少显示字段会重试读取，而不是在1秒内误判失败。"""
    calls = {"count": 0}
    state = {"display": "0"}

    def press(identifier):
        if identifier == "AllClear":
            state["display"] = "0"
        elif identifier == "Equals":
            state["display"] = "42"

    def read():
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("Calculator display field not found")
        return state["display"]

    adapter = CalculatorAccessibilityAdapter(
        ensure_running=lambda: 123,
        press_button=press,
        read_display=read,
        foreground_pid=lambda: 99,
        sleep=lambda _seconds: None,
    )
    assert adapter.calculate("12+30")["result"] == "42"
    assert calls["count"] == 3


def test_calculator_adapter_times_out_instead_of_blocking_forever():
    """验证AX路径受总截止时间约束，时钟耗尽时抛出TimeoutError而不是无限等待。"""
    ticks = iter([0.0, 0.0, 0.0, 0.0, 30.0, 30.0])
    adapter = CalculatorAccessibilityAdapter(
        ensure_running=lambda: 123,
        press_button=lambda _identifier: None,
        read_display=lambda: "0",
        foreground_pid=lambda: 99,
        sleep=lambda _seconds: None,
        clock=lambda: next(ticks),
        timeout_s=20.0,
    )
    with pytest.raises(TimeoutError, match="timed out"):
        adapter.calculate("12+30")


def test_calculator_adapter_honors_cancel_event_before_any_axpress():
    """验证取消事件已触发时适配器立即停止，不会继续按计算器控件。"""
    cancelled = Event()
    cancelled.set()
    pressed = []
    adapter = CalculatorAccessibilityAdapter(
        ensure_running=lambda: 123,
        press_button=lambda identifier: pressed.append(identifier),
        read_display=lambda: "0",
        foreground_pid=lambda: 99,
        sleep=lambda _seconds: None,
        cancel_event=cancelled,
    )
    with pytest.raises(RuntimeError, match="cancelled"):
        adapter.calculate("12+30")
    assert pressed == []


def test_macos_executor_maps_timeout_to_nonempty_diagnostic_error(monkeypatch):
    """验证适配器超时经MacOSExecutor转换为非空错误信息，而不是 ActionResult.error 为空。"""
    monkeypatch.setattr(executor_module.sys, "platform", "darwin")
    monkeypatch.setattr(
        executor_module,
        "check_macos_permissions",
        lambda: {"quartz_available": True, "accessibility": True},
    )
    observed = {}

    def fake_calculate(_expression, *, cancel_event=None):
        observed["cancel_event"] = cancel_event
        raise TimeoutError()

    monkeypatch.setattr(executor_module, "calculate_with_calculator", fake_calculate)
    cmd = ActionCommand(verb="calculator_eval", args={"text": "12+30"}, raw='calculator_eval "12+30"')
    result = asyncio.run(MacOSExecutor().execute(cmd, None))
    assert not result.ok
    assert result.error and "timed out" in result.error
    assert observed["cancel_event"] is not None


def test_calculator_adapter_retries_transient_axpress_cannot_complete():
    """验证计算器刚后台唤起时AXPress返回-25204会短重试，而不是立即失败并回退到慢视觉路径。"""
    state = {"display": "0", "all_clear_attempts": 0}

    def press(identifier):
        if identifier == "AllClear":
            state["all_clear_attempts"] += 1
            if state["all_clear_attempts"] < 3:
                raise RuntimeError("Calculator AXPress failed for AllClear: -25204")
            state["display"] = "0"
        elif identifier == "Equals":
            state["display"] = "42"

    adapter = CalculatorAccessibilityAdapter(
        ensure_running=lambda: 123,
        press_button=press,
        read_display=lambda: state["display"],
        foreground_pid=lambda: 99,
        sleep=lambda _seconds: None,
    )
    assert adapter.calculate("12+30")["result"] == "42"
    assert state["all_clear_attempts"] == 3


def test_calculator_eval_is_not_public_in_text_json_or_mcp_but_allowed_internally():
    """验证文本DSL、JSON与MCP computer_action都拒绝calculator_eval，仅内部普通桌面白名单可构造。"""
    assert parse_action_line('calculator_eval "12+30"') is None
    assert parse_action_line('{"verb":"calculator_eval","text":"12+30"}') is None
    assert "calculator_eval" in REGULAR_DESKTOP_VERBS
    from skydive_agent.mcp_server import SkydiveMCPServer

    server = SkydiveMCPServer(dry_run=True)
    result = asyncio.run(
        server.handle_tool_call(
            "computer_action",
            {"commands": '{"verb":"calculator_eval","text":"12+30"}', "return_screenshot": False},
        )
    )
    assert result.get("isError") is True


def test_resolve_calculator_followup_prefers_new_expression_and_only_reuses_on_repeat():
    """验证短追问“那8*7呢”使用新算式，只有明确重算才复用上一轮算式。"""
    history = [
        {"role": "user", "text": "打开计算器，计算 12+30"},
        {"role": "assistant", "text": "计算器结果：12+30 = 42"},
    ]
    assert resolve_calculator_expression("那 8*7 呢", history) == "8*7"
    assert resolve_calculator_expression("再算一次", history) == "12+30"
    assert resolve_calculator_expression("把结果写到备忘录", history) is None
    assert resolve_calculator_expression("用计算器算 8*7，然后把结果写到备忘录。", history) is None
    assert resolve_calculator_expression("用计算器算 8*7 并打开微信发给张三", history) is None
    assert resolve_calculator_expression("不要用计算器计算 12+30", history) is None
    assert resolve_calculator_expression("用计算器算 8*7", history) == "8*7"
    assert resolve_calculator_expression("Calculate 10 / 4 in Calculator", history) == "10/4"


@pytest.mark.parametrize(
    ("goal", "expected"),
    [
        ("算8*7", "8*7"),
        ("算一算8*7", "8*7"),
        ("帮我算8*7", "8*7"),
        ("再算8*7", "8*7"),
        ("8*7等于多少", "8*7"),
        ("Compute 8*7", "8*7"),
        ("What is 8*7?", "8*7"),
        ("How much is 8*7?", "8*7"),
    ],
)
def test_resolve_calculator_single_intent_works_without_history(goal, expected):
    """验证常见中英文纯计算首轮请求无需历史即可直达后台适配器。"""
    assert resolve_calculator_expression(goal, []) == expected


def test_resolve_calculator_rejects_bare_date_questions():
    """验证日期减法形状的“What is 2026-12-20?”不会被误判为计算器算式。"""
    assert resolve_calculator_expression("What is 2026-12-20?", []) is None
    assert resolve_calculator_expression("打算2026-12-20去旅行", []) is None


def test_non_macos_executors_reject_calculator_eval_instead_of_fake_success():
    """验证Windows与Android执行器对计算器专用动作明确失败，不返回未知命令假成功。"""
    cmd = ActionCommand(verb="calculator_eval", args={"text": "12+30"}, raw='calculator_eval "12+30"')
    win = asyncio.run(WindowsExecutor().execute(cmd, None))
    android = asyncio.run(AndroidExecutor().execute(cmd, None))
    assert not win.ok and "only on macOS" in (win.error or "")
    assert not android.ok and "only on macOS" in (android.error or "")


class _CalculatorRouteLLM:
    """路由到普通桌面；若仍调用通用 fast 模型则测试失败。"""

    def __init__(self):
        self.fast_calls = 0
        self.last_usage = {}
        self.last_ttft_ms = 1.0

    async def complete_json(self, _messages, **_kwargs):
        return LLMCallResult(
            content=json.dumps(
                {
                    "task_domain": "regular_desktop",
                    "target_app": "Calculator",
                    "confidence": 0.98,
                    "needs_confirmation": False,
                    "requires_canvas_verification": False,
                    "requires_save_verification": False,
                    "reason": "在计算器执行四则运算",
                },
                ensure_ascii=False,
            )
        )

    async def stream_fast_action(self, _messages):
        self.fast_calls += 1
        raise AssertionError("calculator adapter should bypass screenshot-driven fast model")
        yield

    async def reflect_low_thinking(self, _messages):
        raise AssertionError("verified calculator adapter should complete without another slow call")

    async def aclose(self):
        return None


@pytest.mark.parametrize(
    ("goal", "expected_expr", "expected_result"),
    [
        ("打开计算器，计算 12+30，并把结果显示给我。", "12+30", "42"),
        ("算8*7", "8*7", "56"),
    ],
)
def test_runtime_routes_calculator_directly_to_background_adapter_and_replies(
    tmp_path,
    monkeypatch,
    goal,
    expected_expr,
    expected_result,
):
    """验证计算器请求跳过视觉模型和截图步骤，直接后台执行、显示结果并立即完成。"""
    monkeypatch.setattr(runtime_module, "_frontmost_application_name", lambda: "Calculator")
    monkeypatch.setattr(
        runtime_module,
        "check_macos_permissions",
        lambda: {"screen_recording": True, "accessibility": True},
    )
    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.auto_capture_screen = False
    cfg.agent.semantic_routing = True
    cfg.agent.reflect_mode = "always"
    cfg.llm.model = "semantic-test"
    cfg.llm.base_url = "https://example.invalid/v1"
    executed = []
    replies = []

    async def execute(cmd, _frame):
        executed.append(cmd.verb)
        output = f"计算器结果：{expected_expr} = {expected_result}" if cmd.verb == "calculator_eval" else ""
        return ActionResult(command=cmd, ok=True, output=output, simulated=False)

    llm = _CalculatorRouteLLM()
    rt = SkyDiveRuntime(
        cfg,
        llm=llm,
        asr=MockASR(),
        executor=CallbackExecutor(execute),
        history=HistoryStore(tmp_path, session_id="calculator-adapter"),
    )
    rt.on_event(lambda event: replies.append(event.data.get("text", "")) if event.type == "assistant.reply" else None)

    result = asyncio.run(rt.submit_text(goal, wait=True))

    assert result["status"] == "completed"
    assert llm.fast_calls == 0
    assert executed == ["calculator_eval", "done"]
    assert any(f"{expected_expr} = {expected_result}" in text for text in replies)
    assert result["steps"][0]["actions"][0]["output"] == f"计算器结果：{expected_expr} = {expected_result}"


def test_skydive_wire_executor_routes_calculator_to_local_macos_adapter():
    """验证桌面 App 的 WebSocket 执行器会本地执行 calculator_eval 并返回输出，而非当未知命令假成功。"""
    from types import SimpleNamespace

    from skydive_agent.api.skydive_session import _SkydiveWireExecutor

    class _Session:
        mode = "drive"
        latest_app_frame = None
        latest_app_seq = 0
        runtime = SimpleNamespace(cfg=SimpleNamespace(agent=SimpleNamespace(coord_space="pixel")))
        base_runtime = runtime

        def _resolved_target(self):
            return "macos"

        async def emit(self, _kind, **_data):
            raise AssertionError("calculator adapter must not send a fake App wire command")

    bridge = _SkydiveWireExecutor(_Session())
    called = []

    async def execute(cmd, _frame):
        called.append(cmd.verb)
        return ActionResult(command=cmd, ok=True, output="计算器结果：12+30 = 42")

    bridge._local_macos = SimpleNamespace(execute=execute)
    cmd = ActionCommand(verb="calculator_eval", args={"text": "12+30"}, raw='calculator_eval "12+30"')
    result = asyncio.run(bridge.execute(cmd, None))
    assert called == ["calculator_eval"] and result.output.endswith("= 42")
