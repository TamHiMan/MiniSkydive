"""面向长期桌面记忆的磁盘轮转：保留近期截图与文字，限制总占用。

持续看屏和持久记忆可以保持开启，但产品必须给自动生成的缓存设硬上限。
本模块只清理 `runs/` 下由 MiniSkydive 自动生成的截图、历史和事件，
不会触碰用户源文件、模型、配置或凭据。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import re
import time
from typing import Any

_MB = 1024 * 1024
_SHOT_FILE_RE = re.compile(r"^seq_\d+_.+\.(?:jpe?g|png)$", re.IGNORECASE)
_TIME_LINE_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?)\]")
_SHOT_REF_RE = re.compile(r"\[SCREENSHOT:[^\]]+\].*?\bfile=(\S+)")


@dataclass(frozen=True)
class StorageRetentionPolicy:
    """自动生成数据的保留上限；字节数和秒数用于内部精确计算。"""

    max_screenshot_bytes: int = 2048 * _MB
    max_screenshot_age_seconds: float = 7 * 86400
    max_history_bytes: int = 128 * _MB
    max_history_age_seconds: float = 30 * 86400
    prune_every_frames: int = 25

    @classmethod
    def defaults(cls) -> "StorageRetentionPolicy":
        """返回默认策略：截图 2 GB/7 天，文字历史 128 MB/30 天。"""
        return cls()

    @classmethod
    def from_context(cls, context: Any) -> "StorageRetentionPolicy":
        """从 AppConfig.context 读取 MB/小时/天配置并转换为精确单位；缺字段使用默认值。"""
        defaults = cls.defaults()
        screenshot_mb = float(getattr(context, "screenshot_max_mb", defaults.max_screenshot_bytes / _MB))
        screenshot_age_h = float(
            getattr(context, "screenshot_max_age_hours", defaults.max_screenshot_age_seconds / 3600)
        )
        history_mb = float(getattr(context, "history_max_mb", defaults.max_history_bytes / _MB))
        history_age_d = float(
            getattr(context, "history_max_age_days", defaults.max_history_age_seconds / 86400)
        )
        every = int(getattr(context, "storage_prune_every_frames", defaults.prune_every_frames))
        return cls(
            max_screenshot_bytes=max(8 * _MB, int(screenshot_mb * _MB)),
            max_screenshot_age_seconds=max(3600.0, screenshot_age_h * 3600.0),
            max_history_bytes=max(1 * _MB, int(history_mb * _MB)),
            max_history_age_seconds=max(3600.0, history_age_d * 86400.0),
            prune_every_frames=max(1, every),
        )

    @classmethod
    def from_env(cls) -> "StorageRetentionPolicy":
        """从 SKYDIVE_STORAGE_* 环境变量构造策略；解析失败时回退默认值，无副作用。"""
        defaults = cls.defaults()

        def _num(name: str, fallback: float) -> float:
            raw = os.environ.get(name, "").strip()
            if not raw:
                return fallback
            try:
                return float(raw)
            except ValueError:
                return fallback

        return cls(
            max_screenshot_bytes=max(8 * _MB, int(_num("SKYDIVE_STORAGE_SCREENSHOT_MB", defaults.max_screenshot_bytes / _MB) * _MB)),
            max_screenshot_age_seconds=max(3600.0, _num("SKYDIVE_STORAGE_SCREENSHOT_AGE_HOURS", defaults.max_screenshot_age_seconds / 3600) * 3600.0),
            max_history_bytes=max(1 * _MB, int(_num("SKYDIVE_STORAGE_HISTORY_MB", defaults.max_history_bytes / _MB) * _MB)),
            max_history_age_seconds=max(3600.0, _num("SKYDIVE_STORAGE_HISTORY_AGE_DAYS", defaults.max_history_age_seconds / 86400) * 86400.0),
            prune_every_frames=max(1, int(_num("SKYDIVE_STORAGE_PRUNE_EVERY_FRAMES", defaults.prune_every_frames))),
        )

    def public_dict(self) -> dict[str, Any]:
        """返回供 /health、界面和日志展示的可读策略摘要；无副作用。"""
        return {
            "screenshot_max_mb": round(self.max_screenshot_bytes / _MB, 2),
            "screenshot_max_age_hours": round(self.max_screenshot_age_seconds / 3600, 2),
            "history_max_mb": round(self.max_history_bytes / _MB, 2),
            "history_max_age_days": round(self.max_history_age_seconds / 86400, 2),
            "prune_every_frames": self.prune_every_frames,
        }


@dataclass
class StorageMaintenanceReport:
    """一次轮转的结果快照。"""

    removed_frames: int = 0
    freed_bytes: int = 0
    removed_history_lines: int = 0
    remaining_frames: int = 0
    remaining_bytes: int = 0
    policy: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        """转换为 JSON 可序列化字典，便于 API 与测试复用。"""
        return asdict(self)


def _parse_timestamp(raw: str) -> float | None:
    """解析 history 行首时间戳；失败返回 None，不修改文件。"""
    try:
        dt = datetime.strptime(raw[:26], "%Y-%m-%d %H:%M:%S.%f")
    except ValueError:
        try:
            dt = datetime.strptime(raw[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    return dt.timestamp()


def _atomic_write(path: Path, text: str) -> None:
    """通过同目录临时文件原子替换自动生成的历史文件；调用方必须持有存储锁。"""
    tmp = path.with_name(f".{path.name}.retention.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _compacted_history_text(session_dir: Path, *, cutoff: float, max_bytes: int) -> tuple[str, int]:
    """压缩单个 history.txt：输入会话目录、时间阈值和字节上限，返回新文本与删除行数；
    仅保留未过期且截图文件仍存在的记录，纯函数式读取，不直接写盘。"""
    path = session_dir / "history.txt"
    if not path.is_file():
        return "", 0
    raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    header: list[str] = []
    blocks: list[list[str]] = []
    current: list[str] | None = None
    for line in raw_lines:
        if _TIME_LINE_RE.match(line):
            current = [line]
            blocks.append(current)
        elif current is None:
            header.append(line)
        else:
            current.append(line)

    retained: list[list[str]] = []
    removed = 0
    for block in blocks:
        m = _TIME_LINE_RE.match(block[0])
        ts = _parse_timestamp(m.group(1)) if m else None
        shot = _SHOT_REF_RE.search(block[0])
        keep = ts is not None and ts >= cutoff
        if keep and shot:
            keep = (session_dir / shot.group(1)).is_file()
        if keep:
            retained.append(block)
        else:
            removed += len(block)

    def render(items: list[list[str]]) -> str:
        lines = header + [line for block in items for line in block]
        return "\n".join(lines).rstrip() + "\n"

    text = render(retained)
    while len(retained) > 1 and len(text.encode("utf-8")) > max_bytes:
        removed += len(retained.pop(0))
        text = render(retained)
    return text, removed


def _compacted_events_text(session_dir: Path, *, cutoff: float, max_bytes: int) -> tuple[str, int]:
    """压缩 events.jsonl：输入会话目录、时间阈值和字节上限，返回新文本与删除行数；
    移除过期事件及已删除截图的引用，超限时从最旧记录开始裁剪。"""
    path = session_dir / "events.jsonl"
    if not path.is_file():
        return "", 0
    raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    kept: list[str] = []
    removed = 0
    for raw in raw_lines:
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            removed += 1
            continue
        ts = float(obj.get("ts") or 0.0)
        keep = ts >= cutoff
        if keep and obj.get("kind") == "screenshot":
            rel = obj.get("file")
            keep = isinstance(rel, str) and (session_dir / rel).is_file()
        if keep:
            kept.append(raw)
        else:
            removed += 1
    text = "\n".join(kept) + ("\n" if kept else "")
    while len(kept) > 1 and len(text.encode("utf-8")) > max_bytes:
        kept.pop(0)
        removed += 1
        text = "\n".join(kept) + ("\n" if kept else "")
    return text, removed


def maintain_history_storage(
    runs_root: Path,
    *,
    policy: StorageRetentionPolicy | None = None,
    now: float | None = None,
) -> StorageMaintenanceReport:
    """对 runs/ 执行一次容量与年龄轮转：输入根目录和策略，返回清理报告；
    只删除自动生成的截图并压缩 history/events，不删除源码、模型、配置或凭据。"""
    policy = policy or StorageRetentionPolicy.defaults()
    now = time.time() if now is None else now
    runs_root = Path(runs_root)
    shot_cutoff = now - policy.max_screenshot_age_seconds
    history_cutoff = now - policy.max_history_age_seconds
    shots: list[tuple[float, Path, int]] = []
    if runs_root.is_dir():
        for path in runs_root.glob("*/frames/*"):
            if path.is_file() and _SHOT_FILE_RE.match(path.name):
                try:
                    st = path.stat()
                except OSError:
                    continue
                shots.append((st.st_mtime, path, st.st_size))
    shots.sort(key=lambda item: (item[0], str(item[1])))
    total = sum(size for _, _, size in shots)
    removed_frames = 0
    freed = 0
    for mtime, path, size in shots:
        if mtime >= shot_cutoff and total <= policy.max_screenshot_bytes:
            break
        try:
            path.unlink()
        except OSError:
            continue
        total -= size
        freed += size
        removed_frames += 1

    removed_history = 0
    if runs_root.is_dir():
        for session_dir in sorted(p for p in runs_root.iterdir() if p.is_dir()):
            for name, compactor in (
                ("history.txt", _compacted_history_text),
                ("events.jsonl", _compacted_events_text),
            ):
                path = session_dir / name
                if not path.is_file():
                    continue
                size_before = path.stat().st_size
                text, removed = compactor(
                    session_dir,
                    cutoff=history_cutoff,
                    max_bytes=policy.max_history_bytes,
                )
                if removed:
                    _atomic_write(path, text)
                    removed_history += removed
                elif size_before > policy.max_history_bytes:
                    _atomic_write(path, text)

    remaining_files = [p for p in runs_root.rglob("*") if p.is_file()] if runs_root.is_dir() else []
    remaining_frames = [p for p in remaining_files if p.parent.name == "frames" and _SHOT_FILE_RE.match(p.name)]
    return StorageMaintenanceReport(
        removed_frames=removed_frames,
        freed_bytes=freed,
        removed_history_lines=removed_history,
        remaining_frames=len(remaining_frames),
        remaining_bytes=sum(p.stat().st_size for p in remaining_files if p.exists()),
        policy=policy.public_dict(),
    )


def storage_usage(runs_root: Path) -> dict[str, Any]:
    """统计 runs/ 自动生成数据占用；只读，返回截图数、截图字节和总字节。"""
    runs_root = Path(runs_root)
    files = [p for p in runs_root.rglob("*") if p.is_file()] if runs_root.is_dir() else []
    frames = [p for p in files if p.parent.name == "frames" and _SHOT_FILE_RE.match(p.name)]
    frame_bytes = sum(p.stat().st_size for p in frames)
    total_bytes = sum(p.stat().st_size for p in files)
    return {
        "frames": len(frames),
        "screenshot_bytes": frame_bytes,
        "total_bytes": total_bytes,
        "screenshot_mb": round(frame_bytes / _MB, 2),
        "total_mb": round(total_bytes / _MB, 2),
    }
