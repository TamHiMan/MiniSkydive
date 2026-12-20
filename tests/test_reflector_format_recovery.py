import asyncio

from skydive_agent.actions.executor import CallbackExecutor
from skydive_agent.agent.reflector import PostActionReflector
from skydive_agent.agent.runtime import SkyDiveRuntime
from skydive_agent.audio.asr import MockASR
from skydive_agent.config import AppConfig, VADConfig
from skydive_agent.context.memory import SharedKVCacheMemory32K
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.llm.client import LLMCallResult
from skydive_agent.types import ActionResult


class _InvalidThenValidReflectorLLM:
    """首次返回带推理的非 JSON 文本，第二次在格式纠正后返回完整有效决策。"""

    def __init__(self):
        """初始化调用记录，所有返回值仅存在内存中。"""
        self.calls = []

    async def reflect_low_thinking(self, messages):
        """记录每次严格递增的上下文，并模拟一次可恢复的模型 JSON 格式错误。"""
        snapshot = [dict(message) for message in messages]
        self.calls.append(snapshot)
        if len(self.calls) == 1:
            return LLMCallResult(
                content="我先检查一下，应该需要继续。",
                reasoning_content="model forgot JSON formatting",
                elapsed_ms=100.0,
                usage={"total_tokens": 10},
            )
        return LLMCallResult(
            content='{"task_completed": false, "should_continue": true, "next_action_plan": "click 500 200"}',
            reasoning_content="corrected",
            elapsed_ms=80.0,
            usage={"total_tokens": 20},
        )


def test_reflector_retries_once_after_nonempty_invalid_json_without_mutating_prefix():
    """验证慢思考输出非空坏 JSON 时只重试一次，正确决策生效且上下文保持 append-only。"""
    llm = _InvalidThenValidReflectorLLM()
    reflector = PostActionReflector(llm)
    memory = SharedKVCacheMemory32K("system")

    report = asyncio.run(
        reflector.evaluate(
            goal="在微信里搜索联系人甲",
            step=2,
            action_results=[],
            memory=memory,
            post_action_frame=None,
            history_path="history.txt",
            verification_policy="Use native GUI actions only.",
        )
    )

    assert len(llm.calls) == 2
    assert report.decision.should_continue is True
    assert report.decision.next_action_plan == "click 500 200"
    assert report.elapsed_ms >= 180.0
    second_call = llm.calls[1]
    assert second_call[: len(llm.calls[0])] == llm.calls[0]
    repair_prompt = str(second_call[-1]["content"])
    assert "format correction" in repair_prompt.lower()
    assert "canvas_verified" in repair_prompt
    assert report.usage["total_tokens"] == 30


class _AlwaysInvalidRuntimeLLM:
    """模型连续返回非 JSON 反思，用于验证运行时不会静默暂停。"""

    def __init__(self):
        """初始化最小调用字段。"""
        self.last_usage = {}
        self.last_ttft_ms = 1.0

    async def stream_fast_action(self, _messages):
        """执行一个无害的原生 GUI 动作，使流程进入慢思考验收。"""
        yield "click 100 100\n"

    async def reflect_low_thinking(self, _messages):
        """始终返回带推理的非 JSON 文本，使格式纠正也失败。"""
        return LLMCallResult(content="还是没有按 JSON 返回", reasoning_content="format failure")

    async def aclose(self):
        """兼容运行时关闭协议。"""
        return None


def test_unfinished_runtime_task_emits_honest_user_notice(tmp_path):
    """验证反思格式恢复仍失败时，用户会收到“未完成并已停止”的明确提示，而不是静默结束。"""
    cfg = AppConfig(vad=VADConfig(backend="energy"))
    cfg.agent.auto_capture_screen = False
    cfg.agent.semantic_routing = False
    cfg.agent.reflect_mode = "always"
    cfg.agent.max_steps_per_task = 1
    executed = []

    async def execute(cmd, _frame):
        executed.append((cmd.verb, cmd.raw))
        return ActionResult(command=cmd, ok=True, simulated=False)

    rt = SkyDiveRuntime(
        cfg,
        llm=_AlwaysInvalidRuntimeLLM(),
        asr=MockASR(),
        executor=CallbackExecutor(execute),
        history=HistoryStore(tmp_path, session_id="unfinished-notice"),
    )
    result = asyncio.run(rt.submit_text("执行桌面操作", wait=True))

    assert result["status"] == "paused"
    assert executed[-1][0] == "say"
    assert "没有完成目标" in executed[-1][1]
    assert "已停止" in executed[-1][1]
