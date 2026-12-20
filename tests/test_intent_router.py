import asyncio
import json

import pytest

from skydive_agent.agent.router import (
    CLARIFICATION_VERBS,
    DOMAIN_ALLOWED_VERBS,
    DOMAIN_FORBIDDEN_VERBS,
    GLOBAL_COMMAND_VERBS,
    IN_APP_CANVAS_VERBS,
    IN_APP_DRAWING_VERBS,
    OVERLAY_ALLOWED_VERBS,
    OVERLAY_ANNOTATION_VERBS,
    PROTECTED_SAFE_VERBS,
    REGULAR_DESKTOP_VERBS,
    SYNTHETIC_INPUT_VERBS,
    IntentRouter,
)
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ScreenFrame


def _payload(domain: str, confidence: float = 0.95, **overrides):
    """构造模型路由 JSON；输入领域与可选覆盖项，返回完整字段字典且无副作用。"""
    in_app = domain == "in_app_canvas_draw"
    data = {
        "task_domain": domain,
        "target_app": "Freeform" if in_app else "Safari",
        "confidence": confidence,
        "needs_confirmation": domain in {"protected_manual", "ask_clarification"},
        "requires_canvas_verification": in_app,
        "requires_save_verification": in_app,
        "reason": f"语义判断为 {domain}",
    }
    data.update(overrides)
    return data


class _CompleteJSONLLM:
    """优先提供 complete_json 的假 LLM，并记录调用以验证优先级。"""

    def __init__(self, payload):
        """保存待返回结果并初始化两个调用计数器。"""
        self.payload = payload
        self.complete_calls: list[list[dict]] = []
        self.reflect_calls: list[list[dict]] = []

    async def complete_json(self, messages):
        """记录消息并返回预设 JSON 对象或字符串，不访问网络。"""
        self.complete_calls.append(messages)
        if isinstance(self.payload, BaseException):
            raise self.payload
        return self.payload

    async def reflect_low_thinking(self, messages):
        """记录本不应被优先调用的回退调用并返回固定空结果。"""
        self.reflect_calls.append(messages)
        return LLMCallResult(content="{}")


class _ReflectOnlyLLM:
    """仅提供 reflect_low_thinking 的假 LLM，用于验证回退接口与原始文本解析。"""

    def __init__(self, raw: str):
        """保存原始模型响应并初始化调用记录。"""
        self.raw = raw
        self.calls: list[list[dict]] = []

    async def reflect_low_thinking(self, messages):
        """记录消息并返回 LLMCallResult 包装的原始文本，不访问网络。"""
        self.calls.append(messages)
        return LLMCallResult(content=self.raw)


class _RaisingLLM:
    """调用即抛异常的假 LLM，用于验证 fail-closed 行为。"""

    async def complete_json(self, _messages):
        """模拟模型网络或服务异常。"""
        raise RuntimeError("simulated model outage")


class _NeverCallLLM:
    """任何调用都会计数并失败的假 LLM，用于验证微信硬规则短路。"""

    def __init__(self):
        """初始化统一调用计数。"""
        self.calls = 0

    async def complete_json(self, _messages):
        """记录不应发生的 complete_json 调用并失败。"""
        self.calls += 1
        raise AssertionError("protected app must not call LLM")

    async def reflect_low_thinking(self, _messages):
        """记录不应发生的回退调用并失败。"""
        self.calls += 1
        raise AssertionError("protected app must not call LLM")


class _BudgetAwareLLM(_CompleteJSONLLM):
    """记录路由控制调用的 max_tokens，用于验证配置真实传入模型。"""

    def __init__(self, payload):
        super().__init__(payload)
        self.seen_max_tokens = None

    async def complete_json(self, messages, max_tokens=None):
        self.seen_max_tokens = max_tokens
        return await super().complete_json(messages)


class _HangingLLM:
    """模拟路由控制调用超时，验证 fail-closed 行为。"""

    async def complete_json(self, _messages, max_tokens=None):
        await asyncio.sleep(1)


def test_complete_json_routes_chinese_in_app_canvas_semantics():
    """验证中文画小猫经 complete_json 语义路由到真实画布域，且绘制命令可用、浮层命令禁用。"""
    llm = _CompleteJSONLLM(
        _payload(
            "in_app_canvas_draw",
            confidence=0.96,
            needs_confirmation=False,
            reason="用户要在 Freeform 文档中实际绘制并保存小猫。",
        )
    )
    router = IntentRouter(
        llm,
        app_memory={"Freeform": "曾使用顶部画笔工具完成 Freeform 画布绘制"},
    )
    decision = asyncio.run(
        router.route(
            "在 Freeform 里画小猫",
            frontmost_app="Freeform",
            available_capabilities={"vision": True, "accessibility": True},
        )
    )

    assert len(llm.complete_calls) == 1
    assert llm.reflect_calls == []
    assert decision.task_domain == "in_app_canvas_draw"
    assert decision.target_app == "Freeform"
    assert decision.source == "llm"
    assert decision.confidence == pytest.approx(0.96)
    assert decision.needs_confirmation is False
    assert decision.requires_canvas_verification is True
    assert decision.requires_save_verification is True
    assert decision.allowed_verbs == IN_APP_CANVAS_VERBS
    assert IN_APP_DRAWING_VERBS <= decision.allowed_verbs
    assert OVERLAY_ANNOTATION_VERBS <= decision.forbidden_verbs
    assert "stroke" not in decision.forbidden_verbs


def test_reflect_low_thinking_handles_english_pen_tool_with_alias_fence_and_extra_text():
    """验证英文 pen tool 请求走 reflect 回退，并能解析围栏、额外文本、大小写和领域别名。"""
    raw = (
        "模型说明：这不是关键词路由。\n```json\n"
        '{"TaskDomain": "IN-APP CANVAS DRAW", "confidence": "93%", '
        '"needsConfirmation": false, "reason": "Create persistent artwork on the app canvas."}\n'
        "```\n以上为结构化结果。"
    )
    llm = _ReflectOnlyLLM(raw)
    decision = asyncio.run(
        IntentRouter(llm).route(
            "In Freeform, use the pen tool to make a flower and save it.",
            frontmost_app="Freeform",
            available_capabilities={"vision": True, "accessibility": True},
        )
    )

    assert len(llm.calls) == 1
    assert decision.task_domain == "in_app_canvas_draw"
    assert decision.source == "llm"
    assert decision.confidence == pytest.approx(0.93)
    assert {"stroke", "circle", "ellipse", "drag", "mouse_down", "mouse_up"} <= decision.allowed_verbs
    assert {"pen", "marker", "label", "caption", "clear"} <= decision.forbidden_verbs


def test_overlay_annotation_allows_transparent_annotation_but_no_real_input():
    """验证桌面透明圈画与字幕进入 overlay 域，允许浮层命令且禁止真实输入注入。"""
    llm = _CompleteJSONLLM(
        _payload(
            "overlay_annotation",
            needs_confirmation=False,
            requires_canvas_verification=False,
            requires_save_verification=False,
        )
    )
    decision = asyncio.run(
        IntentRouter(llm).route(
            "在屏幕上圈出这个按钮并在旁边加一行字幕",
            frontmost_app="Safari",
        )
    )

    assert decision.task_domain == "overlay_annotation"
    assert decision.source == "llm"
    assert decision.allowed_verbs == OVERLAY_ALLOWED_VERBS
    assert OVERLAY_ANNOTATION_VERBS <= decision.allowed_verbs
    assert decision.allowed_verbs.isdisjoint(SYNTHETIC_INPUT_VERBS)
    assert SYNTHETIC_INPUT_VERBS <= decision.forbidden_verbs
    assert decision.requires_canvas_verification is False
    assert decision.requires_save_verification is False


def test_regular_desktop_allows_gui_commands_and_forbids_overlay_semantics():
    """验证普通桌面浏览任务允许常见 GUI 命令，同时禁止透明 overlay 动词。"""
    llm = _CompleteJSONLLM(
        _payload(
            "regular_desktop",
            needs_confirmation=False,
            requires_canvas_verification=False,
            requires_save_verification=False,
        )
    )
    decision = asyncio.run(
        IntentRouter(llm).route(
            "Open Safari and click the download link, then scroll to the bottom.",
            frontmost_app="Safari",
        )
    )

    assert decision.task_domain == "regular_desktop"
    assert decision.allowed_verbs == REGULAR_DESKTOP_VERBS
    assert {"click", "type", "press", "hotkey", "scroll", "drag"} <= decision.allowed_verbs
    assert decision.allowed_verbs.isdisjoint(OVERLAY_ANNOTATION_VERBS)
    assert OVERLAY_ANNOTATION_VERBS <= decision.forbidden_verbs


def test_personal_wechat_hard_rule_short_circuits_model_and_blocks_synthetic_input():
    """验证个人微信四种精确名称始终返回 safety/protected_manual，不调用模型且只允许安全命令。"""
    for app_name in ("WeChat", "微信", "Weixin", "com.tencent.xinWeChat", "  wechat  "):
        llm = _NeverCallLLM()
        decision = asyncio.run(
            IntentRouter(llm).route(
                "在微信里帮我点击发送并输入消息",
                frontmost_app=app_name,
                available_capabilities={"vision": True, "accessibility": True},
            )
        )

        assert llm.calls == 0
        assert decision.task_domain == "protected_manual"
        assert decision.source == "safety"
        assert decision.target_app == app_name.strip()
        assert decision.confidence == pytest.approx(1.0)
        assert decision.needs_confirmation is True
        assert decision.allowed_verbs == PROTECTED_SAFE_VERBS
        assert SYNTHETIC_INPUT_VERBS <= decision.forbidden_verbs
        assert OVERLAY_ANNOTATION_VERBS <= decision.forbidden_verbs


def test_wechat_work_and_wechat_reading_do_not_trigger_personal_wechat_hard_rule():
    """验证企业微信、WeChat Work、Weixin Work 与微信读书均不会误触个人微信硬规则。"""
    for app_name in ("WeChat Work", "Weixin Work", "企业微信", "微信读书"):
        llm = _CompleteJSONLLM(_payload("regular_desktop", needs_confirmation=False))
        decision = asyncio.run(
            IntentRouter(llm).route("点击页面上的按钮", frontmost_app=app_name)
        )

        assert len(llm.complete_calls) == 1
        assert decision.task_domain == "regular_desktop"
        assert decision.source == "llm"
        assert decision.task_domain != "protected_manual"


def test_low_confidence_fails_closed_to_ask_clarification():
    """验证低于阈值的模型结果不会被采用，而是回退为只含安全命令的澄清决策。"""
    llm = _CompleteJSONLLM(_payload("overlay_annotation", confidence=0.41, needs_confirmation=False))
    decision = asyncio.run(
        IntentRouter(llm, confidence_threshold=0.72).route(
            "在屏幕上标注一下",
            frontmost_app="Safari",
        )
    )

    assert decision.task_domain == "ask_clarification"
    assert decision.source == "fallback"
    assert decision.confidence == pytest.approx(0.41)
    assert decision.needs_confirmation is True
    assert decision.allowed_verbs == CLARIFICATION_VERBS
    assert SYNTHETIC_INPUT_VERBS <= decision.forbidden_verbs
    assert OVERLAY_ANNOTATION_VERBS <= decision.forbidden_verbs


def test_invalid_json_unknown_domain_and_missing_confidence_fail_closed():
    """验证坏 JSON、非对象、未知领域与缺失置信度均返回 fallback/ask_clarification。"""
    raw_responses = (
        "这不是 JSON，只是一段普通文本",
        "[]",
        '{"foo": "bar"}',
        '{"task_domain": "astrology", "confidence": 0.99}',
        '{"task_domain": "overlay_annotation"}',
    )
    for raw in raw_responses:
        llm = _ReflectOnlyLLM(raw)
        decision = asyncio.run(
            IntentRouter(llm).route(
                "帮我处理一下当前页面",
                frontmost_app="Safari",
            )
        )

        assert len(llm.calls) == 1
        assert decision.task_domain == "ask_clarification"
        assert decision.source == "fallback"
        assert decision.needs_confirmation is True
        assert decision.allowed_verbs == CLARIFICATION_VERBS
        assert SYNTHETIC_INPUT_VERBS <= decision.forbidden_verbs
        assert OVERLAY_ANNOTATION_VERBS <= decision.forbidden_verbs


def test_model_exception_fails_closed_to_ask_clarification():
    """验证模型调用抛异常时不会猜测高风险动作，而是回退为澄清并禁用输入与 overlay。"""
    decision = asyncio.run(
        IntentRouter(_RaisingLLM()).route(
            "点击下载按钮",
            frontmost_app="Safari",
        )
    )

    assert decision.task_domain == "ask_clarification"
    assert decision.source == "fallback"
    assert decision.needs_confirmation is True
    assert decision.allowed_verbs == CLARIFICATION_VERBS
    assert "RuntimeError" in decision.reason
    assert SYNTHETIC_INPUT_VERBS <= decision.forbidden_verbs
    assert OVERLAY_ANNOTATION_VERBS <= decision.forbidden_verbs


def test_router_passes_token_budget_and_enforces_control_call_timeout():
    """验证 routing_max_tokens 真正传给模型，且超时会回退为安全澄清而非阻塞任务。"""
    budget_llm = _BudgetAwareLLM(_payload("regular_desktop", needs_confirmation=False))
    decision = asyncio.run(
        IntentRouter(budget_llm, max_tokens=321, timeout_s=1.0).route(
            "打开页面",
            frontmost_app="Safari",
        )
    )
    assert decision.task_domain == "regular_desktop"
    assert budget_llm.seen_max_tokens == 321

    timeout_decision = asyncio.run(
        IntentRouter(_HangingLLM(), timeout_s=0.01).route(
            "打开页面",
            frontmost_app="Safari",
        )
    )
    assert timeout_decision.task_domain == "ask_clarification"
    assert timeout_decision.source == "fallback"
    assert "控制面调用超时" in timeout_decision.reason


def test_in_app_canvas_missing_vision_or_accessibility_is_blocked_without_overlay_downgrade():
    """验证视觉或无障碍缺失时保留 in_app 域但禁用绘制输入、要求确认并在理由中说明前置不足。"""
    cases = (
        ({"vision": False, "accessibility": True}, "视觉能力"),
        ({"vision": True, "accessibility": False}, "无障碍/输入注入能力"),
        ({"vision": False, "accessibility": False}, "视觉能力"),
    )
    for capabilities, expected_text in cases:
        llm = _CompleteJSONLLM(
            _payload(
                "in_app_canvas_draw",
                needs_confirmation=False,
                reason="用户要在 Freeform 真实画布中绘制并保存。",
            )
        )
        decision = asyncio.run(
            IntentRouter(llm).route(
                "在 Freeform 里画一只猫并保存",
                frontmost_app="Freeform",
                available_capabilities=capabilities,
            )
        )

        assert decision.task_domain == "in_app_canvas_draw"
        assert decision.task_domain != "overlay_annotation"
        assert decision.source == "llm"
        assert decision.needs_confirmation is True
        assert decision.allowed_verbs == CLARIFICATION_VERBS
        assert IN_APP_DRAWING_VERBS <= decision.forbidden_verbs
        assert OVERLAY_ANNOTATION_VERBS <= decision.forbidden_verbs
        assert decision.requires_canvas_verification is True
        assert "前置能力不足" in decision.reason
        assert expected_text in decision.reason
        assert "不降级为 overlay_annotation" in decision.reason


def test_frame_is_sent_as_openai_multimodal_image_url_and_context_is_included():
    """验证截图以 image_url data_url 进入用户多模态消息，同时带入上下文、能力与去敏感 App 记忆。"""
    frame = ScreenFrame(
        jpeg_bytes=b"\xff\xd8\xff\xe0fake-jpeg\xff\xd9",
        width=800,
        height=600,
        seq=7,
        mime_type="image/jpeg",
    )
    llm = _CompleteJSONLLM(
        _payload(
            "overlay_annotation",
            needs_confirmation=False,
            requires_canvas_verification=False,
            requires_save_verification=False,
        )
    )
    router = IntentRouter(
        llm,
        app_memory={"Freeform": {"brush": "顶部画笔工具栏", "api_key": "should-not-leak"}},
    )
    decision = asyncio.run(
        router.route(
            "在按钮旁边画个箭头并加字幕",
            frontmost_app="Freeform",
            frame=frame,
            context_summary="上一轮用户明确说只要屏幕上的临时提示，不修改文档。",
            available_capabilities={"vision": True, "accessibility": True},
        )
    )

    assert decision.task_domain == "overlay_annotation"
    messages = llm.complete_calls[0]
    assert messages[0]["role"] == "system"
    assert "不要用关键词规则" in messages[0]["content"]
    assert messages[1]["role"] == "user"
    parts = messages[1]["content"]
    assert isinstance(parts, list)
    text_part = next(part for part in parts if part.get("type") == "text")
    image_part = next(part for part in parts if part.get("type") == "image_url")
    assert image_part["image_url"]["url"] == frame.data_url()
    assert image_part["image_url"]["url"].startswith("data:image/jpeg;base64,")
    text = text_part["text"]
    assert "在按钮旁边画个箭头并加字幕" in text
    assert "上一轮用户明确说只要屏幕上的临时提示" in text
    assert "顶部画笔工具栏" in text
    assert '"vision": true' in text
    assert '"accessibility": true' in text
    assert "should-not-leak" not in json.dumps(messages, ensure_ascii=False)
    assert "[已隐去]" in text


@pytest.mark.parametrize(
    "domain",
    [
        "overlay_annotation",
        "in_app_canvas_draw",
        "protected_manual",
        "regular_desktop",
        "ask_clarification",
    ],
)
def test_domain_allowed_and_forbidden_sets_are_complete_and_disjoint(domain):
    """验证每个规范域的 allowed/forbidden 恒定来自集中策略、并集覆盖全局命令且互不相交。"""
    llm = _CompleteJSONLLM(_payload(domain, confidence=0.95, needs_confirmation=False))
    decision = asyncio.run(
        IntentRouter(llm).route(
            "按当前上下文处理",
            frontmost_app="Safari",
            available_capabilities={"vision": True, "accessibility": True},
        )
    )

    assert decision.task_domain == domain
    assert decision.allowed_verbs == DOMAIN_ALLOWED_VERBS[domain]
    assert decision.forbidden_verbs == DOMAIN_FORBIDDEN_VERBS[domain]
    assert decision.allowed_verbs.isdisjoint(decision.forbidden_verbs)
    assert decision.allowed_verbs | decision.forbidden_verbs == GLOBAL_COMMAND_VERBS
    if domain == "overlay_annotation":
        assert OVERLAY_ANNOTATION_VERBS <= decision.allowed_verbs
        assert SYNTHETIC_INPUT_VERBS <= decision.forbidden_verbs
    elif domain == "in_app_canvas_draw":
        assert {"open_app", "open_url", "say", "wait", "done", "noop"} <= decision.allowed_verbs
        assert IN_APP_DRAWING_VERBS <= decision.allowed_verbs
        assert OVERLAY_ANNOTATION_VERBS <= decision.forbidden_verbs
    elif domain == "protected_manual":
        assert decision.allowed_verbs == PROTECTED_SAFE_VERBS
        assert SYNTHETIC_INPUT_VERBS <= decision.forbidden_verbs
        assert decision.source == "llm"
    elif domain == "regular_desktop":
        assert SYNTHETIC_INPUT_VERBS <= decision.allowed_verbs
        assert OVERLAY_ANNOTATION_VERBS <= decision.forbidden_verbs
    else:
        assert decision.allowed_verbs == CLARIFICATION_VERBS
        assert SYNTHETIC_INPUT_VERBS <= decision.forbidden_verbs
        assert OVERLAY_ANNOTATION_VERBS <= decision.forbidden_verbs
        assert decision.source == "llm"


def test_wrapped_alias_payload_with_missing_fields_uses_safe_defaults():
    """验证包装对象、camelCase/别名和缺失字段可解析，且缺失确认/验证/理由字段采用安全默认。"""
    raw = (
        "路由结果如下："
        '{"route": {"TaskDomain": "OverlayAnnotation", "Confidence": 0.90}}'
        "（结束）"
    )
    llm = _ReflectOnlyLLM(raw)
    decision = asyncio.run(
        IntentRouter(llm).route(
            "在页面上做个临时标注",
            frontmost_app="Safari",
        )
    )

    assert decision.task_domain == "overlay_annotation"
    assert decision.target_app == "Safari"
    assert decision.confidence == pytest.approx(0.90)
    assert decision.source == "llm"
    assert decision.needs_confirmation is True
    assert decision.requires_canvas_verification is False
    assert decision.requires_save_verification is False
    assert decision.reason
