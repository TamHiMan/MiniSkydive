import asyncio
import json

import skydive_agent.agent.runtime as runtime_module
from skydive_agent.actions.executor import CallbackExecutor
from skydive_agent.agent.router import (
    CLARIFICATION_VERBS,
    REGULAR_DESKTOP_VERBS,
    RouteDecision,
)
from skydive_agent.agent.runtime import (
    SkyDiveRuntime,
    _route_policy_block,
    _route_policy_error,
    _route_verification_policy,
)
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ActionCommand, ActionResult


def _line_payload(domain: str, *, reason: str) -> dict:
    """构造测试路由结果；输入领域与理由，返回完整模型 JSON 字典且无副作用。"""
    regular = domain == "regular_desktop"
    return {
        "task_domain": domain,
        "target_app": "WeChat" if regular else "",
        "confidence": 0.96,
        "needs_confirmation": not regular,
        "requires_canvas_verification": False,
        "requires_save_verification": False,
        "reason": reason,
    }


class _ContextSensitiveFollowupLLM:
    """模拟只在收到最近对话后才能把澄清短答还原为可执行任务的语义模型。"""

    def __init__(self):
        """初始化路由输入、动作调用计数与固定验收结果。"""
        self.route_messages: list[list[dict]] = []
        self.action_calls = 0
        self.last_usage = {}
        self.last_ttft_ms = 1.0

    async def complete_json(self, messages, **_kwargs):
        """按路由输入是否携带上一轮目标与助手的澄清问题，返回不同语义路由。"""
        self.route_messages.append(messages)
        route_text = json.dumps(messages, ensure_ascii=False)
        if (
            "帮我找到联系人甲" in route_text
            and "微信里面的" in route_text
            and "想我喺边度揾" in route_text
        ):
            return LLMCallResult(
                content=json.dumps(
                    _line_payload("regular_desktop", reason="已结合最近对话消解目标 App 与指代"),
                    ensure_ascii=False,
                )
            )
        return LLMCallResult(
            content=json.dumps(
                _line_payload("ask_clarification", reason="单独一句短答缺少目标上下文"),
                ensure_ascii=False,
            )
        )

    async def stream_fast_action(self, _messages):
        """首轮只发澄清问题，后续轮执行微信搜索命令，用于验证路由恢复后确实可操作。"""
        self.action_calls += 1
        if self.action_calls == 1:
            lines = [
                'say "想我喺边度揾联系人甲？微信定其他 App？"',
                'done "已询问目标位置"',
            ]
        else:
            lines = [
                'hotkey "cmd+f"',
                'type "联系人甲"',
                'say "已找到联系人甲"',
                'done "搜索完成"',
            ]
        for line in lines:
            yield line + "\n"

    async def reflect_low_thinking(self, _messages):
        """返回已完成验收，避免慢思考改写本测试聚焦的路由行为。"""
        return LLMCallResult(
            content=json.dumps(
                {
                    "task_completed": True,
                    "should_continue": False,
                    "next_action_plan": "",
                    "reason": "verified",
                    "confidence": 0.99,
                    "canvas_verified": False,
                    "save_verified": False,
                    "verification_note": "routing follow-up executed",
                },
                ensure_ascii=False,
            ),
            elapsed_ms=1.0,
        )

    async def aclose(self):
        """兼容运行时关闭协议，不持有外部资源。"""
        return None


def _make_runtime(tmp_path, llm, executed):
    """创建无屏幕捕获的语义路由运行时；输入测试目录、假模型和执行记录，返回运行实例。"""
    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.auto_capture_screen = False
    cfg.agent.semantic_routing = True
    cfg.agent.dry_run = False
    cfg.llm.model = "semantic-vision-test"
    cfg.llm.base_url = "https://example.invalid/v1"

    async def execute(cmd, _frame):
        executed.append((cmd.verb, cmd.raw))
        return ActionResult(command=cmd, ok=True, simulated=False)

    return SkyDiveRuntime(
        cfg,
        llm=llm,
        asr=MockASR(),
        executor=CallbackExecutor(execute),
        history=HistoryStore(tmp_path, session_id="route-followup"),
    )


def test_clarification_followup_reroutes_with_recent_dialogue(tmp_path, monkeypatch):
    """验证用户回答澄清后，第二轮会携带上一轮目标与助手问题并恢复为可执行桌面路由。"""
    monkeypatch.setattr(runtime_module, "_frontmost_application_name", lambda: "WeChat")
    monkeypatch.setattr(
        runtime_module,
        "check_macos_permissions",
        lambda: {"screen_recording": True, "accessibility": True},
    )
    llm = _ContextSensitiveFollowupLLM()
    executed = []
    rt = _make_runtime(tmp_path, llm, executed)

    first = asyncio.run(rt.submit_text("请帮我找到联系人甲。", wait=True))
    second = asyncio.run(rt.submit_text("微信里面的。", wait=True))

    assert first["route"]["task_domain"] == "ask_clarification"
    assert second["route"]["task_domain"] == "regular_desktop"
    assert len(llm.route_messages) == 2
    second_route_text = json.dumps(llm.route_messages[1], ensure_ascii=False)
    assert "最近对话" in second_route_text
    assert "帮我找到联系人甲" in second_route_text
    assert "想我喺边度揾" in second_route_text
    second_verbs = {verb for verb, raw in executed[2:]}
    assert {"hotkey", "type"} <= second_verbs


def test_clarification_blocks_never_blame_missing_os_permissions():
    """验证内部澄清门禁的提示明确区别于 macOS 权限失败，避免模型向用户误报。"""
    route = RouteDecision(
        task_domain="ask_clarification",
        target_app="",
        confidence=0.2,
        needs_confirmation=True,
        allowed_verbs=CLARIFICATION_VERBS,
        forbidden_verbs=frozenset(),
        requires_canvas_verification=False,
        requires_save_verification=False,
        reason="缺少目标信息",
        source="fallback",
    )
    cmd = ActionCommand(verb="click", args={"x": 1, "y": 1}, raw="click 1 1")
    messages = "\n".join(
        (
            _route_policy_block(route),
            _route_policy_error(route, cmd) or "",
            _route_verification_policy(route, real_canvas_input_ok=False),
        )
    )

    assert "not an OS permission" in messages
    assert "system permissions are missing" in messages


def test_missing_capability_route_keeps_real_permission_reason():
    """验证真实缺少无障碍能力时，画布路由仍保留权限不足理由且不声称“没有权限问题”。"""
    route = RouteDecision(
        task_domain="in_app_canvas_draw",
        target_app="Freeform",
        confidence=0.96,
        needs_confirmation=True,
        allowed_verbs=CLARIFICATION_VERBS,
        forbidden_verbs=frozenset(),
        requires_canvas_verification=True,
        requires_save_verification=False,
        reason="用户要在 Freeform 画图；前置能力不足（无障碍/输入注入能力）",
        source="llm",
    )
    cmd = ActionCommand(verb="stroke", args={}, raw="stroke 1 1 2 2")
    block = _route_policy_block(route)
    error = _route_policy_error(route, cmd) or ""
    verification = _route_verification_policy(route, real_canvas_input_ok=False)
    messages = "\n".join((block, error, verification))

    assert "前置能力不足" in messages
    assert "not an OS permission" not in messages
    assert "not an OS permission failure" not in messages


def test_clear_context_removes_recent_dialogue_from_next_route(tmp_path, monkeypatch):
    """验证清空上下文后下一轮路由不会携带清空前的用户目标或助手澄清问题。"""
    monkeypatch.setattr(runtime_module, "_frontmost_application_name", lambda: "WeChat")
    monkeypatch.setattr(
        runtime_module,
        "check_macos_permissions",
        lambda: {"screen_recording": True, "accessibility": True},
    )
    llm = _ContextSensitiveFollowupLLM()
    rt = _make_runtime(tmp_path, llm, [])

    asyncio.run(rt.submit_text("请帮我找到联系人甲。", wait=True))
    assert rt._recent_dialogue

    rt.clear_context()
    assert rt._recent_dialogue == []

    asyncio.run(rt.submit_text("微信里面的。", wait=True))
    second_route_text = json.dumps(llm.route_messages[1], ensure_ascii=False)
    assert "帮我找到联系人甲" not in second_route_text
    assert "想我喺边度揾" not in second_route_text


def test_recent_dialogue_is_bounded_and_semantic_off_does_not_record(tmp_path):
    """验证最近对话最多六条、单条截断至 320 字，且关闭语义路由时不积累缓存。"""
    rt = _make_runtime(tmp_path, _ContextSensitiveFollowupLLM(), [])
    for index in range(8):
        rt._remember_dialogue_turn("user", f"{index}:" + "甲" * 400)

    assert len(rt._recent_dialogue) == 6
    assert rt._recent_dialogue[0]["text"].startswith("2:")
    assert all(len(item["text"]) == 320 for item in rt._recent_dialogue)

    rt.clear_context()
    rt.cfg.agent.semantic_routing = False
    asyncio.run(rt.submit_text("不需要语义路由的短句", wait=True))
    assert rt._recent_dialogue == []
