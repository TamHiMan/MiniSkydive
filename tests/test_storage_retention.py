import os
from pathlib import Path

from skydive_agent.config import ContextConfig
from skydive_agent.context.history_store import HistoryStore
from skydive_agent.context.storage_retention import (
    StorageRetentionPolicy,
    maintain_history_storage,
)
from skydive_agent.types import ScreenFrame


def _frame(seq: int, payload: bytes = b"x" * 100) -> ScreenFrame:
    return ScreenFrame(jpeg_bytes=payload, width=100, height=100, seq=seq, ts=1_800_000_000 + seq)


def test_defaults_keep_persistent_memory_and_continuous_watch_enabled():
    cfg = ContextConfig()
    assert cfg.persistent_desktop_memory is True
    assert cfg.restore_recent_memory is True
    assert cfg.screenshot_max_mb == 2048
    assert cfg.screenshot_max_age_hours == 168.0
    assert cfg.history_max_mb == 128
    assert cfg.history_max_age_days == 30.0


def test_capacity_prunes_oldest_screenshots_and_removes_dangling_history_refs(tmp_path):
    policy = StorageRetentionPolicy(
        max_screenshot_bytes=250,
        max_screenshot_age_seconds=365 * 86400,
        max_history_bytes=10_000,
        max_history_age_seconds=365 * 86400,
        prune_every_frames=100,
    )
    store = HistoryStore(tmp_path, session_id="desktop", retention_policy=policy)
    for seq in range(1, 5):
        store.save_frame(_frame(seq), label="watch")

    report = store.ensure_storage_capacity(force=True)

    assert report["removed_frames"] == 2
    remaining = sorted(p.name for p in (tmp_path / "desktop" / "frames").iterdir())
    assert len(remaining) == 2
    history = (tmp_path / "desktop" / "history.txt").read_text(encoding="utf-8")
    events = (tmp_path / "desktop" / "events.jsonl").read_text(encoding="utf-8")
    assert "seq=1 " not in history and "seq=2 " not in history
    assert "seq=3 " in history and "seq=4 " in history
    assert "seq_0001_" not in events and "seq_0002_" not in events
    assert store.storage_stats()["frames"] == 2


def test_age_pruning_removes_expired_frames_only(tmp_path):
    policy = StorageRetentionPolicy(
        max_screenshot_bytes=10_000,
        max_screenshot_age_seconds=3600,
        max_history_bytes=10_000,
        max_history_age_seconds=10_000,
        prune_every_frames=100,
    )
    store = HistoryStore(tmp_path, session_id="desktop", retention_policy=policy)
    old_path = store.save_frame(_frame(1), label="watch").saved_path
    new_path = store.save_frame(_frame(2), label="watch").saved_path
    now = 2_000_000_000.0
    os.utime(old_path, (now - 7200, now - 7200))
    os.utime(new_path, (now - 60, now - 60))

    report = maintain_history_storage(tmp_path, policy=policy, now=now)

    assert report.removed_frames == 1
    assert not Path(old_path).exists()
    assert Path(new_path).exists()


def test_text_history_and_events_are_compacted_to_byte_budget(tmp_path):
    policy = StorageRetentionPolicy(
        max_screenshot_bytes=10_000,
        max_screenshot_age_seconds=10_000,
        max_history_bytes=700,
        max_history_age_seconds=365 * 86400,
        prune_every_frames=100,
    )
    store = HistoryStore(tmp_path, session_id="desktop", retention_policy=policy)
    for i in range(20):
        store.log_user_input(f"important-memory-{i:02d} " + "x" * 80, source="text")

    report = maintain_history_storage(tmp_path, policy=policy, now=1_800_000_100)

    history_path = tmp_path / "desktop" / "history.txt"
    events_path = tmp_path / "desktop" / "events.jsonl"
    assert report.removed_history_lines > 0
    assert history_path.stat().st_size <= 700
    assert events_path.stat().st_size <= 700
    assert "important-memory-19" in history_path.read_text(encoding="utf-8")
    assert "important-memory-00" not in history_path.read_text(encoding="utf-8")
