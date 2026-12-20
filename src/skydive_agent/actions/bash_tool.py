"""Controlled async Bash tool for the Slow Planner/Verifier model.

Lets the slow model inspect archived session memory (`history.txt`, `events.jsonl`, `frames/`),
check local files/processes/clipboard, or run quick shell helpers directly while blocking
catastrophic destructive commands and bounding execution time & output size.
"""
from __future__ import annotations

import asyncio
import re
import shlex
import time
from dataclasses import dataclass
from pathlib import Path

_DANGEROUS_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\brm\s+-[^\s]*r[^\s]*\s+(?:/\s*$|/\*|\~/?\s*$|~/?\*|\$HOME\b)", re.IGNORECASE), "destructive recursive delete on root/home"),
    (re.compile(r"\b(?:mkfs|diskutil\s+erase|dd\s+if=.*of=/dev/)", re.IGNORECASE), "disk formatting / raw device overwrite"),
    (re.compile(r"\b(?:shutdown|reboot|halt|poweroff)\b", re.IGNORECASE), "system power command"),
    (re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:"), "fork bomb"),
)

_READONLY_DIAGNOSTIC_COMMANDS = frozenset(
    {
        "cat",
        "cut",
        "echo",
        "file",
        "grep",
        "head",
        "ls",
        "pwd",
        "printf",
        "rg",
        "stat",
        "tail",
        "wc",
    }
)
_SHELL_OPERATOR_CHARS = frozenset(";&|<>()")


@dataclass
class BashExecResult:
    command: str
    exit_code: int
    stdout: str
    stderr: str
    elapsed_ms: float
    timed_out: bool = False
    blocked: bool = False
    block_reason: str = ""

    def format_text(self, max_chars: int = 6000) -> str:
        if self.blocked:
            return (
                f"$ {self.command}\n"
                f"[BLOCKED by safety guardrail: {self.block_reason}]\n"
                "Ask the user for explicit confirmation or choose a safe alternative."
            )
        status = "TIMEOUT" if self.timed_out else f"exit_code={self.exit_code}"
        header = f"$ {self.command}\n[{status} | {self.elapsed_ms:.0f}ms]"
        out = self.stdout.strip()
        err = self.stderr.strip()
        parts = [header]
        if out:
            parts.append("STDOUT:\n" + out)
        if err:
            parts.append("STDERR:\n" + err)
        if not out and not err:
            parts.append("(no output)")
        joined = "\n".join(parts)
        if len(joined) > max_chars:
            joined = joined[: max_chars - 40] + "\n... (output truncated)"
        return joined


def parse_bash_directive(plan: str) -> str | None:
    """Parse `run_bash <cmd>` or `bash <cmd>` from the slow model's `next_action_plan`.

    Preserves multi-line shell scripts and heredocs (e.g. `cat <<'EOF' > app.py\\n...\\nEOF`).
    """
    text = (plan or "").strip()
    if not text:
        return None
    m = re.match(r"^(?:run_bash|bash)\s+(.+)$", text, re.IGNORECASE | re.DOTALL)
    if not m:
        return None
    cmd = m.group(1).strip()
    # Unwrap matching outer quotes only if the entire single-line command was wrapped in quotes
    if "\n" not in cmd and len(cmd) >= 2 and ((cmd[0] == '"' and cmd[-1] == '"') or (cmd[0] == "'" and cmd[-1] == "'")):
        inner = cmd[1:-1]
        if cmd[0] not in inner:
            cmd = inner
    return cmd.strip() or None


def check_bash_safety(command: str) -> str | None:
    for pat, reason in _DANGEROUS_PATTERNS:
        if pat.search(command):
            return reason
    return None


def regular_desktop_slow_bash_reason(command: str) -> str | None:
    """校验 regular_desktop 慢思考 shell 白名单；仅放行无控制符的本地只读诊断，返回阻断原因或 None，不执行命令。"""
    text = str(command or "").strip()
    prefix = "gui_control_via_shell: "
    if not text:
        return prefix + "empty command is not allowed"
    if "\n" in text or "\r" in text:
        return prefix + "multi-line shell scripts are not allowed for GUI desktop tasks"
    try:
        lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return prefix + "unparseable shell syntax is not allowed"
    if not tokens:
        return prefix + "empty command is not allowed"
    executable = tokens[0]
    if "/" in executable or executable.lower() not in _READONLY_DIAGNOSTIC_COMMANDS:
        return (
            prefix
            + f"`{executable}` is not in the read-only diagnostic allowlist; use native GUI actions for desktop apps"
        )
    for token in tokens[1:]:
        if token and all(ch in _SHELL_OPERATOR_CHARS for ch in token):
            return prefix + "shell operators, pipes and redirection are not allowed"
        if "`" in token or "$(" in token or "${" in token:
            return prefix + "command substitution is not allowed"
    if executable.lower() == "rg" and any(token.startswith("--pre") for token in tokens[1:]):
        return prefix + "ripgrep preprocessors are not allowed"
    if executable.lower() == "tail" and any(
        token in {"-f", "-F", "--follow"} or token.startswith("--follow=") for token in tokens[1:]
    ):
        return prefix + "following files is not allowed"
    return None


async def run_safe_bash(
    command: str,
    *,
    cwd: str | Path,
    timeout_s: float = 30.0,
    max_output_chars: int = 6000,
) -> BashExecResult:
    """Execute a shell command asynchronously with safety checks, timeout, and bounded output."""
    t0 = time.perf_counter()
    reason = check_bash_safety(command)
    if reason is not None:
        return BashExecResult(
            command=command,
            exit_code=-1,
            stdout="",
            stderr=reason,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            blocked=True,
            block_reason=reason,
        )

    proc = await asyncio.create_subprocess_shell(
        command,
        cwd=str(cwd),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        raw_out, raw_err = await asyncio.wait_for(proc.communicate(), timeout=max(1.0, timeout_s))
        elapsed = (time.perf_counter() - t0) * 1000.0
        out = raw_out.decode("utf-8", errors="replace")[: max_output_chars * 2]
        err = raw_err.decode("utf-8", errors="replace")[: max_output_chars * 2]
        return BashExecResult(
            command=command,
            exit_code=int(proc.returncode or 0),
            stdout=out,
            stderr=err,
            elapsed_ms=elapsed,
        )
    except TimeoutError:
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass
        return BashExecResult(
            command=command,
            exit_code=-1,
            stdout="",
            stderr=f"Command timed out after {timeout_s:.1f}s",
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            timed_out=True,
        )
