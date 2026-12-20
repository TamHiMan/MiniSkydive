"""Post-action low-thinking JSON reflector sharing 100% of the append-only 32K KV-cache prefix."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from ..actions.bash_tool import BashExecResult
from ..context.history_store import HistoryRecallResult
from ..context.memory import SharedKVCacheMemory32K
from ..llm.client import DualModeLLM, LLMCallResult
from ..types import ActionResult, ReflectionDecision, ScreenFrame, format_ts

_JSON_OBJ = re.compile(r"\{.*\}", re.S)


def _extract_json_dict(raw: str) -> dict[str, Any]:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I).strip()
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        m = _JSON_OBJ.search(text)
        if not m:
            raise ValueError(f"reflection did not return JSON: {raw[:200]!r}") from None
        obj = json.loads(m.group(0))
    if not isinstance(obj, dict):
        raise ValueError("reflection JSON must be an object")
    return obj


def parse_reflection_json(raw: str) -> ReflectionDecision:
    obj = _extract_json_dict(raw)
    if "need_continue" in obj and "should_continue" not in obj:
        obj["should_continue"] = obj.pop("need_continue")
    if "next_step" in obj and "next_action_plan" not in obj:
        obj["next_action_plan"] = obj.pop("next_step")
    return ReflectionDecision.model_validate(obj)


@dataclass
class ProactiveStateCleanup:
    resolved_items: list[str]
    remaining_active_watches: list[str]
    should_keep_watching: bool
    elapsed_ms: float = 0.0


def parse_proactive_cleanup_json(raw: str) -> ProactiveStateCleanup:
    obj = _extract_json_dict(raw)
    as_list = lambda v: [str(x).strip() for x in v if str(x).strip()] if isinstance(v, list) else ([v.strip()] if isinstance(v, str) and v.strip() else [])
    resolved = as_list(obj.get("resolved_items") or obj.get("completed_items"))
    remaining = as_list(obj.get("remaining_active_watches") or obj.get("remaining_tasks") or obj.get("active_watches"))
    keep = bool(obj["should_keep_watching"]) if "should_keep_watching" in obj else (True if remaining else not bool(obj.get("task_completed", True)))
    return ProactiveStateCleanup(resolved_items=resolved, remaining_active_watches=remaining, should_keep_watching=keep)


@dataclass
class ReflectionReport:
    decision: ReflectionDecision
    raw_content: str
    reasoning_content: str
    elapsed_ms: float
    usage: dict[str, Any]
    messages_sent: int
    evicted_before_call: bool


class PostActionReflector:
    def __init__(self, llm: DualModeLLM):
        self.llm = llm

    async def evaluate(
        self,
        *,
        goal: str,
        step: int,
        action_results: list[ActionResult],
        memory: SharedKVCacheMemory32K,
        post_action_frame: ScreenFrame | None,
        history_path: str,
        loop_note: str = "",
        history_bounds: tuple[str, str] | None = None,
        session_index: str = "",
        frame_warning: str = "",
        verification_policy: str = "",
    ) -> ReflectionReport:
        """执行动作后的视觉验收：输入目标、动作结果、最新截图与路由验证策略，
        返回严格反思决策；仅追加到共享记忆并调用已配置模型，不直接执行动作。"""
        lines = []
        for result in action_results:
            outcome = "ok" if result.ok else "error: " + (result.error or "unknown")
            if result.ok and str(result.output or "").strip():
                outcome += f" | output: {str(result.output).strip()[:1200]}"
            lines.append(f"- [{format_ts(result.finished_at)}] {result.command.raw} -> {outcome}")
        executed = "\n".join(lines) or "- (no commands executed)"

        frame_note = (
            f"Post-action screenshot seq={post_action_frame.seq} ({post_action_frame.width}x{post_action_frame.height} px; "
            f"use pixel coordinates X in 0..{post_action_frame.width}, Y in 0..{post_action_frame.height}) "
            f"captured at {post_action_frame.ts_str} (saved in {history_path})."
            if post_action_frame is not None
            else f"No new screenshot attached (full history archived in {history_path})."
        )
        if frame_warning:
            frame_note = f"{frame_note}\n{frame_warning.strip()}"
        if session_index:
            bounds_note = (
                f"\n{session_index}\n"
                "(Tools available via next_action_plan: `recall_history HH:MM:SS HH:MM:SS` | `recall_history last 5m` | "
                "`recall_history turns A-B` | `recall_history seq A-B` | `run_bash <cmd>`.)"
            )
        elif history_bounds is not None:
            bounds_note = (
                f"\nArchived history time range: {history_bounds[0]} .. {history_bounds[1]} "
                "(Tools: `recall_history HH:MM:SS HH:MM:SS`, `recall_history last 5m`, `recall_history turns A-B`, `run_bash <cmd>`.)"
            )
        else:
            bounds_note = ""
        loop_block = f"\nWARNING: {loop_note}\n" if loop_note else "\n"
        verification_block = (
            f"\n[ROUTE VERIFICATION POLICY]\n{verification_policy.strip()}\n"
            "When verification is required, also return boolean `canvas_verified`, boolean `save_verified`, "
            "and a short `verification_note`; never set them true without screenshot/action evidence.\n"
            if verification_policy.strip()
            else "\n"
        )
        reflect_prompt = (
            f"[MODE: LOW_THINK_REFLECT]\n"
            f"Timestamp: {format_ts()}\n"
            f"Goal: {goal}\n"
            f"Completed step: {step}\n"
            f"Actions executed:\n{executed}\n"
            f"{frame_note}"
            f"{bounds_note}"
            f"{loop_block}"
            f"{verification_block}"
            "Critically verify from the screenshot whether the ENTIRE goal (including visual quality and completeness) is truly achieved. "
            "If you need earlier interactions/screenshots or local shell info, invoke `recall_history ...` or `run_bash ...` in next_action_plan. "
            "Otherwise write a clear ordered milestone plan in next_action_plan (with exact pixel coordinates for the immediate next step). "
            "Return strict JSON with required keys: task_completed, should_continue, next_action_plan"
            + (
                ", plus canvas_verified, save_verified, verification_note when route verification is present."
                if verification_policy.strip()
                else "."
            )
        )
        return await self._run_reflect_turn(
            prompt=reflect_prompt,
            memory=memory,
            frame=post_action_frame,
            extra_frames=None,
            tag_prefix=f"reflect_step_{step}",
            require_verification_fields=bool(verification_policy.strip()),
        )

    async def evaluate_with_recall(
        self,
        *,
        goal: str,
        step: int,
        memory: SharedKVCacheMemory32K,
        recalled: HistoryRecallResult,
        history_path: str,
        recall_index: int = 1,
        verification_policy: str = "",
    ) -> ReflectionReport:
        """把历史回忆与截图送回慢模型，并保留当前路由的验证策略；仅生成下一决策，不执行动作。"""
        verification_block = (
            f"\n[ROUTE VERIFICATION POLICY]\n{verification_policy.strip()}\n"
            "When verification is required, also return boolean `canvas_verified`, boolean `save_verified`, "
            "and a short `verification_note`; never set them true without screenshot/action evidence.\n"
            if verification_policy.strip()
            else "\n"
        )
        recall_prompt = (
            f"[MODE: LOW_THINK_REFLECT]\n"
            f"Timestamp: {format_ts()}\n"
            f"Goal: {goal}\n"
            f"[RECALLED HISTORY FROM {history_path}]\n"
            f"{recalled.format_text()}\n"
            f"{verification_block}"
            "Use the recalled operations and attached historical screenshots above to decide the actual task status, "
            "run another `recall_history ...` / `run_bash ...` if needed, or emit a concrete next_action_plan. "
            "Keep reasoning concise and emit strict JSON immediately with required keys: task_completed, should_continue, next_action_plan"
            + (
                ", plus canvas_verified, save_verified, verification_note when route verification is present."
                if verification_policy.strip()
                else "."
            )
        )
        primary = recalled.frames[0] if recalled.frames else None
        extras = recalled.frames[1:] if len(recalled.frames) > 1 else None
        return await self._run_reflect_turn(
            prompt=recall_prompt,
            memory=memory,
            frame=primary,
            extra_frames=extras,
            tag_prefix=f"reflect_recall_{recall_index}_step_{step}",
            require_verification_fields=bool(verification_policy.strip()),
        )

    async def evaluate_with_bash(
        self,
        *,
        goal: str,
        step: int,
        memory: SharedKVCacheMemory32K,
        bash_result: BashExecResult,
        tool_index: int = 1,
        verification_policy: str = "",
    ) -> ReflectionReport:
        """把受控 bash 结果送回慢模型，并保留当前路由验证策略；仅追加记忆与返回决策，不修改系统。"""
        gui_blocked = "gui_control_via_shell" in str(bash_result.block_reason or "")
        blocked_note = ""
        if bash_result.blocked:
            blocked_note = (
                "\nThe shell command was blocked by the runtime. Do not retry the same shell path. "
                + (
                    "GUI shell control was blocked: use only native fast executor verbs "
                    "(open_app, click, hotkey, type, scroll, wait) for the target app, or tell the user if its window is unavailable. "
                    if gui_blocked
                    else "Choose a safe alternative or ask the user. "
                )
            )
        verification_block = (
            f"\n[ROUTE VERIFICATION POLICY]\n{verification_policy.strip()}\n"
            "When verification is required, also return boolean `canvas_verified`, boolean `save_verified`, "
            "and a short `verification_note`; never set them true without screenshot/action evidence.\n"
            if verification_policy.strip()
            else "\n"
        )
        bash_prompt = (
            f"[MODE: LOW_THINK_REFLECT]\n"
            f"Timestamp: {format_ts()}\n"
            f"Goal: {goal}\n"
            f"[BASH TOOL RESULT]\n"
            f"{bash_result.format_text()}\n"
            f"{blocked_note}"
            f"{verification_block}"
            "Use the command result above to decide whether the goal is now complete, "
            + (
                "then provide the next concrete native GUI action plan for the fast executor. "
                if gui_blocked
                else "invoke another `run_bash ...` / `recall_history ...`, or provide the next concrete action plan. "
            )
            + "Return strict JSON with required keys: task_completed, should_continue, next_action_plan"
            + (
                ", plus canvas_verified, save_verified, verification_note when route verification is present."
                if verification_policy.strip()
                else "."
            )
        )
        return await self._run_reflect_turn(
            prompt=bash_prompt,
            memory=memory,
            frame=None,
            extra_frames=None,
            tag_prefix=f"reflect_bash_{tool_index}_step_{step}",
            require_verification_fields=bool(verification_policy.strip()),
        )

    async def cleanup_proactive_state(
        self,
        *,
        spoken_summary: str,
        current_watches: list[str],
        memory: SharedKVCacheMemory32K,
        step: int = 1,
    ) -> ProactiveStateCleanup:
        """Low-think System 2 cleanup after a proactive alert: drop only resolved items, keep outer watches."""
        watch_block = "\n".join(f"- {w}" for w in current_watches) or "(infer active monitoring/nested tasks from conversation)"
        prompt = (
            f"[MODE: LOW_THINK_STATE_CLEANUP]\nTimestamp: {format_ts()}\n"
            f"Proactive alert just delivered:\n{spoken_summary}\nPreviously tracked watches:\n{watch_block}\n"
            "1. Put ONLY the specific alert/request JUST fulfilled into `resolved_items`.\n"
            "2. Keep EVERY OTHER unfinished outer/nested user request or narration rule verbatim in `remaining_active_watches`.\n"
            "3. Set `should_keep_watching` to true iff at least one unfinished watch remains.\n"
            "Return strict JSON ONLY with keys: resolved_items, remaining_active_watches, should_keep_watching."
        )
        memory.append_user(prompt, frame=None, tag=f"state_cleanup_step_{step}_prompt")
        try:
            res: LLMCallResult = await self.llm.reflect_low_thinking(memory.messages())
        except BaseException:
            fallback = {"resolved_items": [], "remaining_active_watches": list(current_watches), "should_keep_watching": bool(current_watches)}
            memory.append_assistant(json.dumps(fallback, ensure_ascii=False), tag=f"state_cleanup_step_{step}_interrupted")
            raise
        memory.record_usage(res.usage)
        try:
            cleanup = parse_proactive_cleanup_json(res.content)
        except Exception:
            cleanup = ProactiveStateCleanup([], list(current_watches), bool(current_watches))
        cleanup.elapsed_ms = res.elapsed_ms
        reply = res.content.strip() or json.dumps(
            {"resolved_items": cleanup.resolved_items, "remaining_active_watches": cleanup.remaining_active_watches, "should_keep_watching": cleanup.should_keep_watching},
            ensure_ascii=False,
        )
        memory.append_assistant(reply, tag=f"state_cleanup_step_{step}_reply")
        return cleanup

    async def _run_reflect_turn(
        self,
        *,
        prompt: str,
        memory: SharedKVCacheMemory32K,
        frame: ScreenFrame | None,
        extra_frames: list[ScreenFrame] | None,
        tag_prefix: str,
        require_verification_fields: bool = False,
    ) -> ReflectionReport:
        """执行一轮慢思考验收：追加提示、调用模型并解析严格 JSON，返回 ReflectionReport；
        会修改共享记忆并可能在一次格式纠正后二次调用模型，非空坏 JSON 最多重试一次。"""
        # Append directly onto the shared multi-turn memory -> 100% prefix hit with the preceding call!
        evicted = memory.append_user(
            prompt,
            frame=frame,
            extra_frames=extra_frames,
            tag=f"{tag_prefix}_prompt",
        )
        messages = memory.messages()
        try:
            res: LLMCallResult = await self.llm.reflect_low_thinking(messages)
        except BaseException:
            # Preserve strict alternation, JSON protocol consistency, and 100% KV-cache prefix alignment on cancel
            interrupted_json = json.dumps(
                {
                    "task_completed": False,
                    "should_continue": False,
                    "next_action_plan": "interrupted by user",
                }
            )
            memory.append_assistant(interrupted_json, tag=f"{tag_prefix}_interrupted")
            raise
        memory.record_usage(res.usage)

        parse_error: Exception | None = None
        try:
            decision = parse_reflection_json(res.content)
        except Exception as exc:
            if not res.content.strip() and res.reasoning_content:
                decision = ReflectionDecision(
                    task_completed=False,
                    should_continue=True,
                    next_action_plan="Inspect the latest live screenshot directly and execute the immediate next action now.",
                )
            else:
                parse_error = exc

        if parse_error is not None:
            # 非空坏 JSON 常见于模型把推理混入输出；保留原回复并只做一次格式纠正，避免任务无提示暂停。
            memory.append_assistant(
                res.content.strip() or "(empty invalid reflection)",
                tag=f"{tag_prefix}_invalid_reply",
            )
            verification_fields = (
                ", plus boolean canvas_verified, boolean save_verified, and string verification_note"
                if require_verification_fields
                else ""
            )
            repair_prompt = (
                "[REFLECTION FORMAT CORRECTION]\n"
                f"Your previous response was not valid strict JSON: {parse_error}. "
                "Do not include reasoning, markdown fences, prose, or extra text. "
                "Return exactly one JSON object now with boolean task_completed, boolean should_continue, "
                f"and string next_action_plan{verification_fields}."
            )
            evicted = memory.append_user(
                repair_prompt,
                frame=None,
                tag=f"{tag_prefix}_format_repair",
            ) or evicted
            messages = memory.messages()
            try:
                res_retry: LLMCallResult = await self.llm.reflect_low_thinking(messages)
            except BaseException:
                interrupted_json = json.dumps(
                    {
                        "task_completed": False,
                        "should_continue": False,
                        "next_action_plan": "interrupted by user",
                    }
                )
                memory.append_assistant(interrupted_json, tag=f"{tag_prefix}_interrupted")
                raise
            memory.record_usage(res_retry.usage)
            try:
                decision = parse_reflection_json(res_retry.content)
            except Exception as retry_exc:
                decision = ReflectionDecision(
                    task_completed=False,
                    should_continue=False,
                    next_action_plan=f"invalid reflection JSON after one format correction: {retry_exc}",
                )
            reply_to_store = res_retry.content.strip() or decision.model_dump_json()
            memory.append_assistant(reply_to_store, tag=f"{tag_prefix}_reply")
            combined_usage = dict(res.usage or {})
            for key, value in (res_retry.usage or {}).items():
                if isinstance(value, (int, float)) and isinstance(combined_usage.get(key), (int, float)):
                    combined_usage[key] = combined_usage[key] + value
                else:
                    combined_usage[key] = value
            return ReflectionReport(
                decision=decision,
                raw_content=reply_to_store,
                reasoning_content=res_retry.reasoning_content,
                elapsed_ms=res.elapsed_ms + res_retry.elapsed_ms,
                usage=combined_usage,
                messages_sent=len(messages),
                evicted_before_call=evicted,
            )

        # Append the reflection JSON reply verbatim so the next fast-action call reuses 100% of this KV cache!
        reply_to_store = res.content.strip() or decision.model_dump_json()
        memory.append_assistant(reply_to_store, tag=f"{tag_prefix}_reply")

        return ReflectionReport(
            decision=decision,
            raw_content=reply_to_store,
            reasoning_content=res.reasoning_content,
            elapsed_ms=res.elapsed_ms,
            usage=res.usage,
            messages_sent=len(messages),
            evicted_before_call=evicted,
        )
