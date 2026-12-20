"""跨会话的通用 App 操作经验记忆。

只保存路由统计、操作模式、绘图能力验证结论和最后成功/失败时间，
不保存聊天正文、截图、凭据或用户文件内容。
"""

from __future__ import annotations

import copy
import json
import math
import os
import re
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

__all__ = ["AppOperationMemory"]

_SCHEMA_VERSION = 1
_MAX_APPS = 30
_MAX_ROUTE_STATS = 20
_MAX_RECENT_PATTERNS = 8
_MAX_REASON_CHARS = 160
_MAX_EVIDENCE_CHARS = 160
_MAX_DOMAIN_CHARS = 80
_MAX_APP_NAME_CHARS = 80
_MAX_ACTION_CHARS = 40
_MAX_ACTION_ITEMS = 12
_MAX_SIGNATURE_CHARS = 120
_MAX_PATTERN_CHARS = 300
_MAX_SUMMARY_CHARS = 1800
_MAX_COUNT = 1_000_000_000
_REDACTED = "[REDACTED]"

_UNKNOWN_APP_VALUES = {
    "",
    "unknown",
    "none",
    "null",
    "n/a",
    "<unknown>",
    "未知",
    "未知应用",
}

_SECRET_LABEL_RE = re.compile(
    r"""(?ix)
    (?<![A-Za-z0-9_])
    (
      (?:[A-Za-z0-9]+[_-])*(?:token|secret|password|passwd|pwd|key)
      |
      (?:api|access|refresh|id|auth|session|client|webhook|signing|secret|private)
      (?:token|secret|password|passwd|pwd|key)
      |
      authorization | credentials?
      |
      密码 | 密钥 | 令牌
    )
    \s*[:=：]\s*
    (?:(?:bearer|basic)\s+)?
    (?:(?P<quote>["']).*?(?P=quote)|[^\s,;|]+)
    """
)
_AUTH_SCHEME_RE = re.compile(
    r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{6,}"
)
_JWT_RE = re.compile(
    r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"
)
_KNOWN_TOKEN_RE = re.compile(
    r"""(?ix)\b(?:
        sk-[A-Za-z0-9_-]{6,} |
        sk_(?:live|test)_[A-Za-z0-9]{8,} |
        gh[pousr]_[A-Za-z0-9]{8,} |
        github_pat_[A-Za-z0-9_]{10,} |
        xox[baprs]-[A-Za-z0-9-]{8,} |
        (?:AKIA|ASIA)[0-9A-Z]{12,} |
        AIza[0-9A-Za-z_-]{12,} |
        ya29\.[0-9A-Za-z_-]{10,} |
        hf_[A-Za-z0-9]{10,} |
        glpat-[A-Za-z0-9_-]{10,}
    )\b"""
)
_OPAQUE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z0-9._~+/=-]{28,}(?![A-Za-z0-9])"
)

_PATH_LOCKS: dict[str, threading.RLock] = {}
_PATH_LOCKS_GUARD = threading.Lock()


def _redact_opaque(match: re.Match[str]) -> str:
    """用途：识别并替换高熵长串；输入为正则匹配；输出为脱敏结果；副作用：无；边界：仅处理长度至少 28 的紧凑串。"""
    token = match.group(0)
    has_digit = any(ch.isdigit() for ch in token)
    has_upper = any(ch.isupper() for ch in token)
    has_lower = any(ch.islower() for ch in token)
    looks_mixed = len(token) >= 32 and has_upper and has_lower
    looks_structured = len(token) >= 32 and (
        token.count("-") >= 2 or token.count("_") >= 2
    )
    if (
        len(token) >= 40
        or has_digit
        or looks_mixed
        or looks_structured
        or token.startswith("eyJ")
    ):
        return _REDACTED
    return token


def _redact_sensitive(text: str) -> str:
    """用途：脱敏疑似凭据；输入为原始字符串；输出为脱敏字符串；副作用：无；边界：采用模式匹配，不追踪真实密钥值。"""
    cleaned = _SECRET_LABEL_RE.sub(rf"\1={_REDACTED}", text)
    cleaned = _AUTH_SCHEME_RE.sub(rf"\1 {_REDACTED}", cleaned)
    cleaned = _JWT_RE.sub(_REDACTED, cleaned)
    cleaned = _KNOWN_TOKEN_RE.sub(_REDACTED, cleaned)
    return _OPAQUE_TOKEN_RE.sub(_redact_opaque, cleaned)


def _clean_text(raw: Any, max_chars: int, default: str = "") -> str:
    """用途：清洗并截断自由文本；输入为原始值、上限和默认值；输出为单行安全字符串；副作用：无；边界：非字符串回退默认值且结果不超过上限。"""
    if not isinstance(raw, str) or max_chars <= 0:
        return default
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", raw)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return default
    text = _redact_sensitive(text)
    return text[:max_chars]


def _clean_app_name(raw: Any) -> str:
    """用途：规范化 App 名；输入为原始名称；输出为安全名称或空串；副作用：无；边界：空白、非字符串和 unknown 哨兵值均忽略。"""
    if not isinstance(raw, str):
        return ""
    cleaned = _clean_text(raw, _MAX_APP_NAME_CHARS)
    if cleaned.casefold() in _UNKNOWN_APP_VALUES:
        return ""
    if not re.fullmatch(r"[0-9A-Za-z\u4e00-\u9fff .+&()_-]{1,64}", cleaned):
        return ""
    return cleaned


def _clean_actions(raw: Any) -> list[str]:
    """用途：规范化通用动作标签；输入为动作序列；输出为去空后的有限列表；副作用：无；边界：最多 12 项、每项最多 40 字符并执行脱敏。"""
    if isinstance(raw, str):
        candidates: list[Any] = [raw]
    elif isinstance(raw, (list, tuple)):
        candidates = list(raw[:_MAX_ACTION_ITEMS])
    else:
        return []
    result: list[str] = []
    for item in candidates:
        if not isinstance(item, str):
            continue
        cleaned = _clean_text(item, _MAX_ACTION_CHARS)
        if cleaned:
            result.append(cleaned)
    return result


def _signature_for(actions: list[str]) -> str:
    """用途：生成动作序列签名；输入为已清洗动作列表；输出为短签名；副作用：无；边界：空列表返回 no_actions，长度不超过 120。"""
    if not actions:
        return "no_actions"
    return " > ".join(actions)[:_MAX_SIGNATURE_CHARS]


def _canonical_route_pattern(task_domain: str, signature: str, success: bool) -> str:
    """用途：生成可去重的路由模式文本；输入为领域、签名和成败；输出为通用模式串；副作用：无；边界：不包含 reason 或用户正文。"""
    result = "success" if success else "failure"
    return f"route|domain={task_domain}|actions={signature}|result={result}"


def _canonical_canvas_pattern(
    passed: bool,
    used_real_brush: bool,
    persisted_after_reopen: bool | None,
) -> str:
    """用途：生成可去重的画布验证模式文本；输入为验证结果；输出为通用模式串；副作用：无；边界：不包含 evidence 或用户正文。"""
    if persisted_after_reopen is None:
        persisted = "unknown"
    else:
        persisted = "yes" if persisted_after_reopen else "no"
    return (
        f"canvas|passed={'yes' if passed else 'no'}"
        f"|used_real_brush={'yes' if used_real_brush else 'no'}"
        f"|persisted_after_reopen={persisted}"
    )


def _add_recent_pattern(patterns: list[str], pattern: str) -> None:
    """用途：向近期模式追加去重项；输入为内部列表和新模式；输出无；副作用：原地移动/追加并截断；边界：最多保留 8 条。"""
    patterns[:] = [item for item in patterns if item != pattern]
    patterns.append(pattern)
    del patterns[:-_MAX_RECENT_PATTERNS]


def _safe_nonnegative_float(value: Any) -> float | None:
    """用途：校验时间戳数值；输入为任意值；输出为有限非负浮点数或 None；副作用：无；边界：拒绝布尔值、NaN 和无穷大。"""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number


def _safe_count(value: Any, default: int = 0) -> int:
    """用途：校验计数；输入为任意值和默认值；输出为非负有限整数；副作用：无；边界：拒绝布尔值并钳制到统一上限。"""
    if isinstance(value, bool):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(0, min(number, _MAX_COUNT))


def _empty_canvas_stats() -> dict[str, Any]:
    """用途：创建空白画布统计；输入无；输出为新字典；副作用：无；边界：每次调用都返回独立可变对象。"""
    return {
        "attempts": 0,
        "passed": 0,
        "failed": 0,
        "real_brush_attempts": 0,
        "real_brush_passed": 0,
        "non_real_brush_attempts": 0,
        "non_real_brush_passed": 0,
        "reopen_checks": 0,
        "persisted_after_reopen": 0,
        "not_persisted_after_reopen": 0,
        "last_passed": None,
        "last_used_real_brush": None,
        "last_persisted_after_reopen": None,
        "last_success_at": None,
        "last_failure_at": None,
        "last_at": None,
        "last_evidence": "",
    }


def _empty_app_entry() -> dict[str, Any]:
    """用途：创建空白 App 记忆项；输入无；输出为新字典；副作用：无；边界：每次调用都返回独立可变对象。"""
    return {
        "route_stats": [],
        "route_success_count": 0,
        "route_failure_count": 0,
        "last_success_at": None,
        "last_failure_at": None,
        "last_used_at": None,
        "canvas_verification": _empty_canvas_stats(),
        "recent_patterns": [],
    }


def _empty_state() -> dict[str, Any]:
    """用途：创建空白持久化状态；输入无；输出为新状态字典；副作用：无；边界：每次调用都返回独立可变对象。"""
    return {
        "version": _SCHEMA_VERSION,
        "updated_at": None,
        "apps": {},
    }


def _normalize_canvas_stats(raw: Any) -> dict[str, Any]:
    """用途：恢复画布统计并修复不一致计数；输入为磁盘原始值；输出为规范统计；副作用：无；边界：非法字段回退默认且不抛异常。"""
    stats = _empty_canvas_stats()
    if not isinstance(raw, dict):
        return stats
    count_keys = (
        "attempts",
        "passed",
        "failed",
        "real_brush_attempts",
        "real_brush_passed",
        "non_real_brush_attempts",
        "non_real_brush_passed",
        "reopen_checks",
        "persisted_after_reopen",
        "not_persisted_after_reopen",
    )
    for key in count_keys:
        stats[key] = _safe_count(raw.get(key))
    stats["attempts"] = min(
        _MAX_COUNT, max(stats["attempts"], stats["passed"] + stats["failed"])
    )
    stats["real_brush_attempts"] = min(
        _MAX_COUNT, max(stats["real_brush_attempts"], stats["real_brush_passed"])
    )
    stats["non_real_brush_attempts"] = min(
        _MAX_COUNT,
        max(stats["non_real_brush_attempts"], stats["non_real_brush_passed"]),
    )
    stats["reopen_checks"] = min(
        _MAX_COUNT,
        max(
            stats["reopen_checks"],
            stats["persisted_after_reopen"]
            + stats["not_persisted_after_reopen"],
        ),
    )
    for key in ("last_passed", "last_used_real_brush", "last_persisted_after_reopen"):
        stats[key] = raw.get(key) if isinstance(raw.get(key), bool) else None
    for key in ("last_success_at", "last_failure_at", "last_at"):
        stats[key] = _safe_nonnegative_float(raw.get(key))
    # 自由文本不进入长期记忆；旧版本遗留内容在下次规范写回时清除。
    stats["last_evidence"] = ""
    return stats


def _normalize_route_entry(raw: Any) -> dict[str, Any] | None:
    """用途：规范化单条路由聚合；输入为磁盘原始值；输出为安全条目或 None；副作用：无；边界：缺少布尔 success 的脏条目直接忽略。"""
    if not isinstance(raw, dict):
        return None
    success = raw.get("success")
    if not isinstance(success, bool):
        return None
    actions = _clean_actions(raw.get("actions"))
    if actions:
        signature = _signature_for(actions)
    else:
        signature = _clean_text(
            raw.get("signature"), _MAX_SIGNATURE_CHARS, "no_actions"
        )
        if not signature:
            signature = "no_actions"
    count = _safe_count(raw.get("count"), 1)
    if count < 1:
        count = 1
    return {
        "task_domain": _clean_text(
            raw.get("task_domain"), _MAX_DOMAIN_CHARS, "general"
        )
        or "general",
        "success": success,
        "signature": signature,
        "actions": actions,
        "count": count,
        "last_at": _safe_nonnegative_float(raw.get("last_at")),
    }


def _normalize_route_stats(raw: Any) -> list[dict[str, Any]]:
    """用途：恢复并按聚合键合并路由统计；输入为磁盘原始列表；输出为最多 20 条新列表；副作用：无；边界：只保留最近活跃条目并按计数合并。"""
    if not isinstance(raw, list):
        return []
    merged: dict[tuple[str, bool, str], dict[str, Any]] = {}
    for item in raw:
        entry = _normalize_route_entry(item)
        if entry is None:
            continue
        key = (entry["task_domain"], entry["success"], entry["signature"])
        old = merged.get(key)
        if old is None:
            merged[key] = entry
            continue
        total = min(_MAX_COUNT, old["count"] + entry["count"])
        old_time = old.get("last_at") or 0.0
        new_time = entry.get("last_at") or 0.0
        newer = entry if new_time >= old_time else old
        newer["count"] = total
        newer["last_at"] = max(old_time, new_time) or None
        merged[key] = newer
    entries = sorted(
        merged.values(),
        key=lambda entry: entry.get("last_at") or 0.0,
    )
    return entries[-_MAX_ROUTE_STATS:]


def _normalize_recent_patterns(raw: Any) -> list[str]:
    """用途：恢复近期模式并去重；输入为磁盘原始列表；输出为最多 8 条新列表；副作用：无；边界：忽略非字符串项并重新脱敏。"""
    if not isinstance(raw, list):
        return []
    patterns: list[str] = []
    for item in raw:
        if isinstance(item, str):
            candidate = item
        elif isinstance(item, dict):
            candidate = item.get("summary") or item.get("pattern")
        else:
            continue
        cleaned = _clean_text(candidate, _MAX_PATTERN_CHARS)
        if cleaned and cleaned not in patterns:
            patterns.append(cleaned)
    return patterns[-_MAX_RECENT_PATTERNS:]


def _normalize_app_entry(raw: Any) -> dict[str, Any]:
    """用途：规范化单个 App 的完整记忆；输入为磁盘原始值；输出为安全独立字典；副作用：无；边界：派生时间与计数并执行上限约束。"""
    entry = _empty_app_entry()
    if not isinstance(raw, dict):
        return entry
    entry["route_stats"] = _normalize_route_stats(raw.get("route_stats"))
    entry["canvas_verification"] = _normalize_canvas_stats(
        raw.get("canvas_verification")
    )
    entry["recent_patterns"] = _normalize_recent_patterns(
        raw.get("recent_patterns")
    )
    derived_success = sum(
        item["count"] for item in entry["route_stats"] if item["success"]
    )
    derived_failure = sum(
        item["count"] for item in entry["route_stats"] if not item["success"]
    )
    entry["route_success_count"] = min(
        _MAX_COUNT,
        max(
            _safe_count(raw.get("route_success_count")),
            derived_success,
        ),
    )
    entry["route_failure_count"] = min(
        _MAX_COUNT,
        max(
            _safe_count(raw.get("route_failure_count")),
            derived_failure,
        ),
    )
    success_times = [
        item["last_at"]
        for item in entry["route_stats"]
        if item["success"] and item.get("last_at") is not None
    ]
    failure_times = [
        item["last_at"]
        for item in entry["route_stats"]
        if not item["success"] and item.get("last_at") is not None
    ]
    canvas = entry["canvas_verification"]
    if canvas.get("last_success_at") is not None:
        success_times.append(canvas["last_success_at"])
    if canvas.get("last_failure_at") is not None:
        failure_times.append(canvas["last_failure_at"])
    raw_success = _safe_nonnegative_float(raw.get("last_success_at"))
    raw_failure = _safe_nonnegative_float(raw.get("last_failure_at"))
    if raw_success is not None:
        success_times.append(raw_success)
    if raw_failure is not None:
        failure_times.append(raw_failure)
    entry["last_success_at"] = max(success_times) if success_times else None
    entry["last_failure_at"] = max(failure_times) if failure_times else None
    used_times = [
        item["last_at"]
        for item in entry["route_stats"]
        if item.get("last_at") is not None
    ]
    if canvas.get("last_at") is not None:
        used_times.append(canvas["last_at"])
    raw_used = _safe_nonnegative_float(raw.get("last_used_at"))
    if raw_used is not None:
        used_times.append(raw_used)
    entry["last_used_at"] = max(used_times) if used_times else None
    return entry


def _normalize_state(raw: Any) -> dict[str, Any]:
    """用途：从任意 JSON 结构恢复安全状态；输入为解析结果；输出为规范状态；副作用：无；边界：最多 30 个 App，损坏字段安全回退。"""
    state = _empty_state()
    if not isinstance(raw, dict):
        return state
    raw_apps = raw.get("apps")
    apps: dict[str, dict[str, Any]] = {}
    if isinstance(raw_apps, dict):
        for raw_name, raw_entry in raw_apps.items():
            name = _clean_app_name(raw_name)
            if not name:
                continue
            apps[name] = _normalize_app_entry(raw_entry)
    if len(apps) > _MAX_APPS:
        ordered = sorted(
            apps.items(),
            key=lambda item: (
                item[1].get("last_used_at") or 0.0,
                item[0],
            ),
        )
        apps = dict(ordered[-_MAX_APPS:])
    state["updated_at"] = _safe_nonnegative_float(raw.get("updated_at"))
    state["apps"] = apps
    return state


def _fallback_data_dir() -> Path:
    """用途：解析用户级回退目录；输入无；输出为路径；副作用：可能导入配置模块但不写文件；边界：配置模块不可用时按平台提供内置路径。"""
    try:
        from ..config import _default_user_data_dir

        configured = Path(_default_user_data_dir()).expanduser()
        if configured:
            return configured
    except (AttributeError, ImportError, OSError, RuntimeError):
        pass
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Skydive-Agent"
    if sys.platform == "win32":
        local_appdata = os.environ.get("LOCALAPPDATA")
        base = (
            Path(local_appdata)
            if local_appdata
            else Path.home() / "AppData" / "Local"
        )
        return base / "MiniSkydive"
    return Path.home() / ".local" / "share" / "skydive-agent"


def _prepare_writable_dir(directory: Path) -> bool:
    """用途：验证目录可写；输入为目录路径；输出为布尔值；副作用：可能创建目录并短暂创建探测文件；边界：只在目标目录内测试且不保留探测文件。"""
    fd = -1
    probe = ""
    try:
        directory.mkdir(parents=True, exist_ok=True)
        if not directory.is_dir():
            return False
        if not os.access(directory, os.W_OK | os.X_OK):
            return False
        fd, probe = tempfile.mkstemp(
            prefix=".skydive-memory-probe-", dir=str(directory)
        )
        os.close(fd)
        fd = -1
        return True
    except OSError:
        return False
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if probe:
            try:
                os.unlink(probe)
            except OSError:
                pass


def _get_path_lock(path: Path) -> threading.RLock:
    """用途：取得同一存储路径共享的可重入锁；输入为文件路径；输出为锁对象；副作用：更新模块级锁表；边界：仅保证同进程内串行化。"""
    try:
        key = os.path.normcase(os.path.realpath(os.fspath(path)))
    except OSError:
        key = os.path.normcase(os.path.abspath(os.fspath(path)))
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[key] = lock
        return lock


def _get_or_create_app_entry_locked(
    apps: dict[str, dict[str, Any]], app_name: str
) -> dict[str, Any]:
    """用途：在持锁状态下取出或创建 App 项；输入为 App 映射和名称；输出为独立 App 字典；副作用：按最近使用淘汰映射项；边界：调用方负责重新放回映射，最多保留 30 个 App。"""
    existing = apps.pop(app_name, None)
    if existing is not None:
        return existing
    if len(apps) >= _MAX_APPS:
        oldest = min(
            apps,
            key=lambda name: apps[name].get("last_used_at") or 0.0,
        )
        apps.pop(oldest, None)
    return _empty_app_entry()


def _format_timestamp(value: float | None) -> str:
    """用途：格式化 UTC 时间；输入为时间戳或 None；输出为短文本；副作用：无；边界：非法或越界时间返回空串。"""
    if value is None:
        return ""
    try:
        return datetime.fromtimestamp(value, tz=timezone.utc).strftime(
            "%Y-%m-%d %H:%M:%SZ"
        )
    except (OverflowError, OSError, ValueError):
        return ""


def _canvas_lessons(canvas: dict[str, Any]) -> list[str]:
    """用途：从画布计数提炼通用结论；输入为规范画布统计；输出为短结论列表；副作用：无；边界：只描述已记录结果，不推断未验证能力。"""
    lessons: list[str] = []
    passed = canvas.get("passed", 0)
    failed = canvas.get("failed", 0)
    non_real_attempts = canvas.get("non_real_brush_attempts", 0)
    non_real_passed = canvas.get("non_real_brush_passed", 0)
    real_passed = canvas.get("real_brush_passed", 0)
    reopen_checks = canvas.get("reopen_checks", 0)
    persisted = canvas.get("persisted_after_reopen", 0)
    not_persisted = canvas.get("not_persisted_after_reopen", 0)
    if passed > 0 and real_passed > 0:
        lessons.append("real brush verified")
    if non_real_attempts > 0 and non_real_passed == 0:
        lessons.append("overlay/non-real-brush does not pass; use the app's real brush")
    if reopen_checks > 0 and persisted == 0 and not_persisted > 0:
        lessons.append("canvas marks did not persist after reopen")
    elif reopen_checks > 0 and persisted == reopen_checks:
        lessons.append("persisted after reopen")
    elif reopen_checks > 0 and persisted > 0:
        lessons.append(
            f"persisted after reopen in {persisted}/{reopen_checks} checks"
        )
    if failed > 0 and passed == 0:
        lessons.append("canvas verification has not passed")
    return lessons


class AppOperationMemory:
    """有界、脱敏、原子落盘的跨会话 App 通用操作经验存储。"""

    def __init__(self, runs_root: str | Path = "runs") -> None:
        """用途：初始化 App 记忆并选择可写存储路径；输入为运行目录；输出为实例；副作用：可能创建目录、探测写入并初始化锁；边界：主目录不可写时改用用户数据目录，全部不可写则降级为进程内记忆。"""
        self.runs_root = Path(runs_root).expanduser()
        primary_path = self.runs_root / "app_operation_memory.json"
        fallback_dir = _fallback_data_dir()
        fallback_path = fallback_dir / "app_operation_memory.json"
        same_target = os.path.abspath(primary_path) == os.path.abspath(fallback_path)
        if _prepare_writable_dir(primary_path.parent):
            self.path = primary_path
            self._persist_enabled = True
        elif not same_target and _prepare_writable_dir(fallback_path.parent):
            self.path = fallback_path
            self._persist_enabled = True
        else:
            self.path = primary_path if same_target else fallback_path
            self._persist_enabled = False
        self.fallback_path = fallback_path
        self._lock = _get_path_lock(self.path)
        self._state = _empty_state()
        self._dirty = not self._persist_enabled
        self._scrub_legacy_free_text()

    def _scrub_legacy_free_text(self) -> None:
        """用途：升级旧版记忆文件时立即移除 reason/evidence 自由文本；输入无；
        输出无；副作用：仅在确有遗留字段时原子重写记忆文件，边界：损坏或超大文件跳过。"""
        if not self._persist_enabled:
            return
        try:
            if not self.path.is_file() or self.path.stat().st_size > 8 * 1024 * 1024:
                return
        except OSError:
            return
        with self._write_transaction():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
                return
            changed = False
            apps = raw.get("apps") if isinstance(raw, dict) else None
            if isinstance(apps, dict):
                for app in apps.values():
                    if not isinstance(app, dict):
                        continue
                    for item in app.get("route_stats", []) or []:
                        if isinstance(item, dict) and "last_reason" in item:
                            changed = True
                    canvas = app.get("canvas_verification")
                    if isinstance(canvas, dict) and canvas.get("last_evidence"):
                        changed = True
            if not changed:
                return
            normalized = _normalize_state(raw)
            self._atomic_write_locked(normalized)
            self._state = normalized
            self._dirty = False

    def _load_state_locked(self) -> dict[str, Any]:
        """用途：在持锁状态下读取磁盘状态；输入无；输出为规范新字典；副作用：无；边界：损坏、缺失或不可读 JSON 安全回退为空状态。"""
        if self._dirty or not self._persist_enabled:
            return copy.deepcopy(self._state)
        try:
            raw_text = self.path.read_text(encoding="utf-8")
        except (FileNotFoundError, OSError, UnicodeError):
            return _empty_state()
        try:
            raw = json.loads(raw_text)
        except (json.JSONDecodeError, RecursionError, TypeError, ValueError):
            return _empty_state()
        return _normalize_state(raw)

    @contextmanager
    def _write_transaction(self):
        """跨线程/跨进程串行化读改写事务；输入无，输出上下文；副作用：短暂创建锁文件；不可写时退化为进程内锁。"""
        with self._lock:
            if not self._persist_enabled:
                yield
                return
            lock_path = self.path.with_name(self.path.name + ".lock")
            handle = None
            try:
                handle = open(lock_path, "a+b")
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0, os.SEEK_END)
                    if handle.tell() == 0:
                        handle.write(b"\0")
                        handle.flush()
                    handle.seek(0)
                    deadline = time.monotonic() + 5.0
                    while True:
                        try:
                            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                            break
                        except OSError:
                            if time.monotonic() >= deadline:
                                raise
                            time.sleep(0.05)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            except Exception:
                if handle is not None:
                    handle.close()
                raise
            try:
                yield
            finally:
                if handle is not None:
                    try:
                        if os.name == "nt":
                            import msvcrt

                            handle.seek(0)
                            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                        else:
                            import fcntl

                            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                    finally:
                        handle.close()

    def _atomic_write_locked(self, state: dict[str, Any]) -> None:
        """用途：原子写入状态文件；输入为规范状态；输出无；副作用：写同目录临时文件、fsync 并 os.replace；边界：目录须已存在，失败时清理临时文件并保留原文件。"""
        payload = json.dumps(
            state,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
            allow_nan=False,
        )
        fd = -1
        temp_name = ""
        try:
            fd, temp_name = tempfile.mkstemp(
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                dir=str(self.path.parent),
            )
            try:
                os.chmod(temp_name, 0o600)
            except OSError:
                pass
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                fd = -1
                handle.write(payload)
                handle.write("\n")
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
            os.replace(temp_name, self.path)
            temp_name = ""
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if temp_name:
                try:
                    os.unlink(temp_name)
                except OSError:
                    pass

    def _commit_locked(self, state: dict[str, Any]) -> None:
        """用途：提交内存状态并尽力持久化；输入为规范状态；输出无；副作用：更新内部状态并写盘；边界：写盘异常时保留进程内状态并标记待重试。"""
        self._state = state
        if not self._persist_enabled:
            self._dirty = True
            return
        try:
            self._atomic_write_locked(state)
            self._dirty = False
        except OSError:
            self._dirty = True

    def record_route(
        self,
        *,
        app_name: str,
        task_domain: str,
        success: bool,
        actions: list[str] | None = None,
        reason: str = "",
    ) -> None:
        """用途：记录并聚合一次 App 路由结果；输入为 App、任务域、成败、动作标签和原因；输出无；副作用：原子更新记忆文件；边界：未知 App 忽略，原因截断 160 字符并脱敏，单 App 最多 20 类路由、全局最多 30 个 App。"""
        name = _clean_app_name(app_name)
        if not name:
            return
        domain = (
            _clean_text(task_domain, _MAX_DOMAIN_CHARS, "general") or "general"
        )
        ok = bool(success)
        cleaned_actions = _clean_actions(actions)
        signature = _signature_for(cleaned_actions)
        # reason 参数仅为接口兼容保留，不落盘，避免模型自由文本或用户内容进入长期记忆。
        _ = reason
        now = time.time()
        with self._write_transaction():
            state = self._load_state_locked()
            apps = state["apps"]
            app_entry = _get_or_create_app_entry_locked(apps, name)
            stats = app_entry["route_stats"]
            match_index: int | None = None
            for index, item in enumerate(stats):
                if (
                    item.get("task_domain") == domain
                    and item.get("success") is ok
                    and item.get("signature") == signature
                ):
                    match_index = index
                    break
            if match_index is None:
                entry = {
                    "task_domain": domain,
                    "success": ok,
                    "signature": signature,
                    "actions": cleaned_actions,
                    "count": 1,
                    "last_at": now,
                }
            else:
                entry = stats.pop(match_index)
                entry["count"] = min(
                    _MAX_COUNT, _safe_count(entry.get("count"), 1) + 1
                )
                entry["actions"] = cleaned_actions
                entry["last_at"] = now
            stats.append(entry)
            if len(stats) > _MAX_ROUTE_STATS:
                del stats[:-_MAX_ROUTE_STATS]
            if ok:
                app_entry["route_success_count"] = min(
                    _MAX_COUNT,
                    _safe_count(app_entry.get("route_success_count")) + 1,
                )
                app_entry["last_success_at"] = now
            else:
                app_entry["route_failure_count"] = min(
                    _MAX_COUNT,
                    _safe_count(app_entry.get("route_failure_count")) + 1,
                )
                app_entry["last_failure_at"] = now
            app_entry["last_used_at"] = now
            _add_recent_pattern(
                app_entry["recent_patterns"],
                _canonical_route_pattern(domain, signature, ok),
            )
            apps[name] = app_entry
            state["updated_at"] = now
            self._commit_locked(state)

    def record_canvas_verification(
        self,
        *,
        app_name: str,
        passed: bool,
        used_real_brush: bool,
        persisted_after_reopen: bool | None = None,
        evidence: str = "",
    ) -> None:
        """用途：记录 App 内绘图真画笔与重开持久化验证；输入为 App、结果、画笔类型、重开状态和证据；输出无；副作用：原子更新记忆文件；边界：未知 App 忽略，证据截断 160 字符并脱敏，未提供重开状态时不计入重开检查。"""
        name = _clean_app_name(app_name)
        if not name:
            return
        ok = bool(passed)
        real_brush = bool(used_real_brush)
        persisted = (
            persisted_after_reopen
            if isinstance(persisted_after_reopen, bool)
            else None
        )
        # evidence 参数仅为接口兼容保留；只记录结构化布尔统计，不持久化自由文本。
        _ = evidence
        now = time.time()
        with self._write_transaction():
            state = self._load_state_locked()
            apps = state["apps"]
            app_entry = _get_or_create_app_entry_locked(apps, name)
            canvas = app_entry["canvas_verification"]
            canvas["attempts"] = min(
                _MAX_COUNT, _safe_count(canvas.get("attempts")) + 1
            )
            if ok:
                canvas["passed"] = min(
                    _MAX_COUNT, _safe_count(canvas.get("passed")) + 1
                )
                canvas["last_success_at"] = now
                app_entry["last_success_at"] = now
            else:
                canvas["failed"] = min(
                    _MAX_COUNT, _safe_count(canvas.get("failed")) + 1
                )
                canvas["last_failure_at"] = now
                app_entry["last_failure_at"] = now
            if real_brush:
                canvas["real_brush_attempts"] = min(
                    _MAX_COUNT,
                    _safe_count(canvas.get("real_brush_attempts")) + 1,
                )
                if ok:
                    canvas["real_brush_passed"] = min(
                        _MAX_COUNT,
                        _safe_count(canvas.get("real_brush_passed")) + 1,
                    )
            else:
                canvas["non_real_brush_attempts"] = min(
                    _MAX_COUNT,
                    _safe_count(canvas.get("non_real_brush_attempts")) + 1,
                )
                if ok:
                    canvas["non_real_brush_passed"] = min(
                        _MAX_COUNT,
                        _safe_count(canvas.get("non_real_brush_passed")) + 1,
                    )
            if persisted is not None:
                canvas["reopen_checks"] = min(
                    _MAX_COUNT, _safe_count(canvas.get("reopen_checks")) + 1
                )
                if persisted:
                    canvas["persisted_after_reopen"] = min(
                        _MAX_COUNT,
                        _safe_count(canvas.get("persisted_after_reopen")) + 1,
                    )
                else:
                    canvas["not_persisted_after_reopen"] = min(
                        _MAX_COUNT,
                        _safe_count(canvas.get("not_persisted_after_reopen")) + 1,
                    )
            canvas["last_passed"] = ok
            canvas["last_used_real_brush"] = real_brush
            canvas["last_persisted_after_reopen"] = persisted
            canvas["last_at"] = now
            canvas["last_evidence"] = ""
            app_entry["last_used_at"] = now
            _add_recent_pattern(
                app_entry["recent_patterns"],
                _canonical_canvas_pattern(ok, real_brush, persisted),
            )
            apps[name] = app_entry
            state["updated_at"] = now
            self._commit_locked(state)

    def summary_for(self, app_name: str, *, limit: int = 6) -> str:
        """用途：生成路由提示用的短记忆摘要；输入为 App 名和模式条数上限；输出为相关 App 的短文本或空串；副作用：只读磁盘；边界：不跨 App，最多 8 条模式且总长不超过 1800 字符，所有输出均已脱敏。"""
        requested = _clean_app_name(app_name)
        if not requested:
            return ""
        try:
            pattern_limit = int(limit)
        except (TypeError, ValueError, OverflowError):
            pattern_limit = 6
        pattern_limit = max(0, min(pattern_limit, _MAX_RECENT_PATTERNS))
        with self._lock:
            state = self._load_state_locked()
        apps = state["apps"]
        stored_name = requested
        app = apps.get(stored_name)
        if app is None:
            matches = [
                name for name in apps if name.casefold() == requested.casefold()
            ]
            if len(matches) != 1:
                return ""
            stored_name = matches[0]
            app = apps[stored_name]
        lines = [f"[App operation memory: {stored_name}]"]
        successes = app.get("route_success_count", 0)
        failures = app.get("route_failure_count", 0)
        last_success = _format_timestamp(app.get("last_success_at"))
        last_failure = _format_timestamp(app.get("last_failure_at"))
        if successes or failures or app.get("route_stats"):
            route_line = f"routes: success={successes} failure={failures}"
            if last_success:
                route_line += f"; last_success={last_success}"
            if last_failure:
                route_line += f"; last_failure={last_failure}"
            lines.append(route_line)
        elif last_success or last_failure:
            timing_line = "app:"
            if last_success:
                timing_line += f" last_success={last_success}"
            if last_failure:
                timing_line += f" last_failure={last_failure}"
            lines.append(timing_line)
        canvas = app.get("canvas_verification", {})
        if canvas.get("attempts", 0):
            canvas_line = (
                f"canvas: passed={canvas.get('passed', 0)}"
                f" failed={canvas.get('failed', 0)};"
                f" real brush used={canvas.get('real_brush_attempts', 0)}"
                f" passed={canvas.get('real_brush_passed', 0)};"
                " non-real/overlay used="
                f"{canvas.get('non_real_brush_attempts', 0)}"
                f" passed={canvas.get('non_real_brush_passed', 0)};"
                f" reopen persisted={canvas.get('persisted_after_reopen', 0)}"
                f"/{canvas.get('reopen_checks', 0)}"
            )
            lines.append(canvas_line)
            lessons = _canvas_lessons(canvas)
            evidence = canvas.get("last_evidence", "")
            if lessons or evidence:
                lesson_line = "canvas lesson:"
                if lessons:
                    lesson_line += " " + "; ".join(lessons)
                if evidence:
                    if lessons:
                        lesson_line += ";"
                    lesson_line += f" latest evidence: {evidence}"
                lines.append(lesson_line)
        if pattern_limit > 0:
            recent = list(app.get("recent_patterns", []))[-pattern_limit:]
            if not recent and app.get("route_stats"):
                for item in app["route_stats"][-pattern_limit:][::-1]:
                    recent.append(
                        _canonical_route_pattern(
                            item.get("task_domain", "general"),
                            item.get("signature", "no_actions"),
                            bool(item.get("success")),
                        )
                    )
            if recent:
                lines.append("recent patterns:")
                lines.extend(f"- {item}" for item in recent)
        summary = "\n".join(lines)
        if len(summary) > _MAX_SUMMARY_CHARS:
            summary = summary[: _MAX_SUMMARY_CHARS - 1] + "…"
        return summary

    def snapshot(self) -> dict[str, Any]:
        """用途：导出只读调试快照；输入无；输出为深拷贝状态字典；副作用：只读磁盘；边界：调用方修改返回值不会影响内部状态或文件。"""
        with self._lock:
            return copy.deepcopy(self._load_state_locked())
