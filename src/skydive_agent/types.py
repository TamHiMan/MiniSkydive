"""Core types and strict schemas for skydive-agent."""
from __future__ import annotations

import base64
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


def format_ts(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else time.time())
    return dt.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


@dataclass(frozen=True)
class ScreenFrame:
    """One captured desktop screenshot with exact timestamp and optional persisted path."""

    jpeg_bytes: bytes
    width: int
    height: int
    seq: int = 0
    ts: float = field(default_factory=time.time)
    mime_type: str = "image/jpeg"
    saved_path: str | None = None

    @property
    def ts_str(self) -> str:
        return format_ts(self.ts)

    def data_url(self) -> str:
        b64 = base64.b64encode(self.jpeg_bytes).decode("ascii")
        return f"data:{self.mime_type};base64,{b64}"

    def estimate_image_tokens(self, default_tokens: int = 900) -> int:
        if self.width > 0 and self.height > 0:
            return max(512, min(1600, (self.width * self.height) // 600))
        return default_tokens


@dataclass(frozen=True)
class ActionCommand:
    verb: str
    args: dict[str, Any]
    raw: str
    emitted_at: float = field(default_factory=time.time)


@dataclass(frozen=True)
class ActionResult:
    command: ActionCommand
    ok: bool = True
    error: str | None = None
    output: str = ""
    elapsed_ms: float = 0.0
    simulated: bool = False
    finished_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        """序列化动作结果；输入无，返回含命令、状态、错误/输出和耗时的事件字典，无副作用。"""
        return {
            "raw": self.command.raw,
            "verb": self.command.verb,
            "args": self.command.args,
            "ok": self.ok,
            "error": self.error,
            "output": self.output,
            "elapsed_ms": round(self.elapsed_ms, 2),
            "simulated": self.simulated,
            "ts": format_ts(self.finished_at),
        }


class ReflectionDecision(BaseModel):
    """动作后低思考验收输出；必填三键，路由要求视觉验收时可附画布/保存布尔证据。"""

    task_completed: bool = Field(description="True if the user's goal is completely done.")
    should_continue: bool = Field(description="True if another fast-action step is needed.")
    next_action_plan: str = Field(
        default="",
        description="Concrete next-step plan (including any user-facing `say` reply) when should_continue is true; empty when complete.",
    )
    canvas_verified: bool | None = Field(
        default=None,
        description="Optional visual verification that real marks exist inside the target app canvas.",
    )
    save_verified: bool | None = Field(
        default=None,
        description="Optional verification that the requested save/persistence step succeeded.",
    )
    verification_note: str = Field(
        default="",
        description="Optional short evidence note for canvas/save verification.",
    )


@dataclass(frozen=True)
class EngineEvent:
    type: Literal[
        "vad.speech_start",
        "vad.speech_end",
        "asr.partial",
        "asr.final",
        "frame.captured",
        "input.accepted",
        "task.started",
        "route.decision",
        "action.emit",
        "action.result",
        "assistant.reply",
        "reflection.json",
        "history.recalled",
        "bash.result",
        "context.stats",
        "context.prefilled",
        "task.completed",
        "task.stopped",
        "error",
    ]
    data: dict[str, Any]
    ts: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {"type": self.type, "ts": format_ts(self.ts), "data": self.data}
