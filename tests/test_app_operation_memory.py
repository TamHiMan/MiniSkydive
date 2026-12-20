"""AppOperationMemory 的持久化、聚合、脱敏、并发与边界测试。"""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
import stat
import sys
import types
from pathlib import Path

import skydive_agent.config as config_module
import skydive_agent.context.app_memory as app_memory_module
from skydive_agent.context.app_memory import AppOperationMemory


def _process_worker(runs_root: str, count: int) -> None:
    """用途：在多进程子进程中写入记忆；输入为目录与次数；输出无；副作用：更新共享记忆文件；边界：仅用于并发回归。"""
    memory = AppOperationMemory(runs_root)
    for _ in range(count):
        memory.record_route(
            app_name="Safari",
            task_domain="navigation",
            success=True,
            actions=["open_url"],
        )


class _AdvancingClock:
    """提供严格递增的时间戳，避免快速测试中出现同值排序抖动。"""

    def __init__(self, start: float = 1_000.0) -> None:
        """用途：初始化时钟；输入为起始值；输出为实例；副作用：保存内部计数；边界：仅用于测试。"""
        self.value = start

    def __call__(self) -> float:
        """用途：推进并返回时间；输入无；输出为递增时间戳；副作用：修改内部计数；边界：每次调用固定增加 1 秒。"""
        self.value += 1.0
        return self.value


def test_nonexistent_file_initializes_empty_state(tmp_path: Path) -> None:
    """用途：验证不存在的记忆文件可安全初始化；输入为临时目录；输出无；副作用：创建运行目录；边界：首次读取不强制生成 JSON 文件。"""
    runs_root = tmp_path / "not-yet" / "runs"
    memory = AppOperationMemory(runs_root)

    assert memory.path == runs_root / "app_operation_memory.json"
    assert not memory.path.exists()
    assert memory.snapshot() == {
        "version": 1,
        "updated_at": None,
        "apps": {},
    }
    assert memory.summary_for("Safari") == ""


def test_route_records_aggregate_success_failure_and_last_success(
    tmp_path: Path,
) -> None:
    """用途：验证成功/失败路由记录、签名聚合和最后成功时间；输入为临时目录；输出无；副作用：写入并重读 JSON；边界：同键合并、异键分离。"""
    memory = AppOperationMemory(tmp_path / "runs")
    actions = ["click", "type_text", "press_key"]

    memory.record_route(
        app_name="Safari",
        task_domain="navigation",
        success=True,
        actions=actions,
        reason="address bar workflow worked",
    )
    memory.record_route(
        app_name="Safari",
        task_domain="navigation",
        success=True,
        actions=actions,
        reason="second success",
    )
    memory.record_route(
        app_name="Safari",
        task_domain="navigation",
        success=False,
        actions=actions,
        reason="page not ready",
    )
    memory.record_route(
        app_name="Safari",
        task_domain="navigation",
        success=True,
        actions=["open_url"],
        reason="direct URL worked",
    )

    snapshot = memory.snapshot()
    app = snapshot["apps"]["Safari"]
    assert app["route_success_count"] == 3
    assert app["route_failure_count"] == 1
    assert app["last_success_at"] is not None
    assert app["last_failure_at"] is not None
    assert len(app["route_stats"]) == 3

    same_pattern_success = [
        item
        for item in app["route_stats"]
        if item["success"] and item["signature"] == "click > type_text > press_key"
    ]
    assert len(same_pattern_success) == 1
    assert same_pattern_success[0]["count"] == 2
    assert same_pattern_success[0]["actions"] == actions
    assert "last_reason" not in same_pattern_success[0]
    assert any(
        not item["success"] and item["signature"] == "click > type_text > press_key"
        for item in app["route_stats"]
    )
    assert len(app["recent_patterns"]) == 3

    on_disk = json.loads(memory.path.read_text(encoding="utf-8"))
    assert on_disk["apps"]["Safari"]["route_success_count"] == 3


def test_canvas_verification_stats_and_summary_lesson(tmp_path: Path) -> None:
    """用途：验证绘图能力统计和路由摘要包含关键经验；输入为临时目录；输出无；副作用：写入记忆；边界：只展示目标 App 的通用结论。"""
    memory = AppOperationMemory(tmp_path / "runs")

    memory.record_canvas_verification(
        app_name="Freeform",
        passed=True,
        used_real_brush=True,
        persisted_after_reopen=True,
        evidence="real brush strokes persisted after reopen",
    )
    memory.record_canvas_verification(
        app_name="Freeform",
        passed=False,
        used_real_brush=False,
        persisted_after_reopen=False,
        evidence="overlay cannot save; use the real brush",
    )
    memory.record_route(
        app_name="Safari",
        task_domain="navigation",
        success=True,
        actions=["open_url"],
    )

    canvas = memory.snapshot()["apps"]["Freeform"]["canvas_verification"]
    assert canvas["attempts"] == 2
    assert canvas["passed"] == 1
    assert canvas["failed"] == 1
    assert canvas["real_brush_attempts"] == 1
    assert canvas["real_brush_passed"] == 1
    assert canvas["non_real_brush_attempts"] == 1
    assert canvas["non_real_brush_passed"] == 0
    assert canvas["reopen_checks"] == 2
    assert canvas["persisted_after_reopen"] == 1
    assert canvas["not_persisted_after_reopen"] == 1
    assert canvas["last_passed"] is False
    assert canvas["last_used_real_brush"] is False
    assert canvas["last_persisted_after_reopen"] is False

    summary = memory.summary_for("Freeform")
    lowered = summary.lower()
    assert "freeform" in lowered
    assert "real brush" in lowered
    assert "overlay" in lowered
    assert "passed=no" in lowered
    assert "persisted after reopen" in lowered
    assert "last_success=" in lowered
    assert "Safari" not in summary
    assert sum(1 for line in summary.splitlines() if line.startswith("- ")) <= 6


def test_sensitive_values_are_redacted_and_free_text_is_truncated(
    tmp_path: Path,
) -> None:
    """用途：验证 token 脱敏和 160 字符截断；输入为临时目录；输出无；副作用：写入记忆；边界：脱敏先于截断且磁盘与摘要均不泄漏原值。"""
    memory = AppOperationMemory(tmp_path / "runs")
    secrets = [
        "sk-live-verysecret1234567890",
        "ghp_abcdefghijklmnopqrstuvwx123456",
        "supersecretpassword",
        "BearerValue1234567890",
        "A1b2C3d4E5f6G7h8I9j0K1l2M3n4P5q6",
        "idsess123456",
    ]
    reason = (
        f"api_key={secrets[0]} Authorization: Bearer {secrets[3]} "
        f"id_token={secrets[5]} password={secrets[2]} {secrets[4]} "
        + "操" * 400
    )
    evidence = (
        f"token={secrets[1]} standalone {secrets[4]} "
        + "证" * 400
    )

    memory.record_route(
        app_name="Safari",
        task_domain="login",
        success=False,
        actions=["click", "type_text"],
        reason=reason,
    )
    memory.record_canvas_verification(
        app_name="Safari",
        passed=False,
        used_real_brush=False,
        persisted_after_reopen=False,
        evidence=evidence,
    )

    snapshot = memory.snapshot()
    app = snapshot["apps"]["Safari"]
    stored_evidence = app["canvas_verification"]["last_evidence"]
    serialized = json.dumps(snapshot, ensure_ascii=False)
    summary = memory.summary_for("Safari")

    assert stored_evidence == ""
    assert "last_reason" not in app["route_stats"][0]
    for secret in secrets:
        assert secret not in serialized
        assert secret not in summary
    assert "[REDACTED]" not in summary
    assert memory.path.read_text(encoding="utf-8").count("sk-live-") == 0


def test_atomic_replace_and_private_permissions(
    tmp_path: Path, monkeypatch
) -> None:
    """用途：验证 tmp 加 os.replace 的原子写和 0600 权限；输入为临时目录与 monkeypatch；输出无；副作用：替换真实文件一次；边界：替换前临时文件位于同目录且可解析。"""
    memory = AppOperationMemory(tmp_path / "runs")
    replace_calls: list[tuple[Path, Path]] = []
    real_replace = app_memory_module.os.replace

    def spy_replace(source: str | Path, destination: str | Path) -> None:
        """用途：观察原子替换参数；输入为源/目标路径；输出无；副作用：记录调用并执行真实替换；边界：仅测试中替换 os.replace。"""
        source_path = Path(source)
        destination_path = Path(destination)
        assert source_path.exists()
        assert source_path != destination_path
        assert source_path.parent == destination_path.parent
        assert stat.S_IMODE(source_path.stat().st_mode) == 0o600
        json.loads(source_path.read_text(encoding="utf-8"))
        replace_calls.append((source_path, destination_path))
        real_replace(source_path, destination_path)

    monkeypatch.setattr(app_memory_module.os, "replace", spy_replace)
    memory.record_route(
        app_name="Notes",
        task_domain="capture",
        success=True,
        actions=["new_note", "type_text"],
    )

    assert len(replace_calls) == 1
    assert replace_calls[0][1] == memory.path
    assert stat.S_IMODE(memory.path.stat().st_mode) == 0o600
    assert not [item for item in memory.path.parent.iterdir() if item.suffix == ".tmp"]
    assert json.loads(memory.path.read_text(encoding="utf-8"))["apps"]["Notes"][
        "route_success_count"
    ] == 1


def test_unknown_and_empty_app_names_are_ignored(tmp_path: Path) -> None:
    """用途：验证非法/未知 App 名被安全忽略；输入为临时目录；输出无；副作用：不应写入文件；边界：None、空白、数字和 unknown 哨兵均无效。"""
    memory = AppOperationMemory(tmp_path / "runs")
    bad_names = [None, "", "   ", "unknown", "Unknown", "未知", 123]

    for bad_name in bad_names:
        memory.record_route(
            app_name=bad_name,
            task_domain="general",
            success=True,
            actions=["click"],
        )
        memory.record_canvas_verification(
            app_name=bad_name,
            passed=False,
            used_real_brush=False,
        )
        assert memory.summary_for(bad_name) == ""

    assert memory.snapshot()["apps"] == {}
    assert not memory.path.exists()


def test_corrupt_json_recovers_safely(tmp_path: Path) -> None:
    """用途：验证损坏 JSON 的只读恢复与后续覆写；输入为临时目录；输出无；副作用：修复时原子替换损坏文件；边界：读取阶段不崩溃、不修改原文件。"""
    runs_root = tmp_path / "runs"
    runs_root.mkdir()
    path = runs_root / "app_operation_memory.json"
    corrupt = '{"apps": {"Safari": '
    path.write_text(corrupt, encoding="utf-8")

    memory = AppOperationMemory(runs_root)
    assert memory.snapshot() == {
        "version": 1,
        "updated_at": None,
        "apps": {},
    }
    assert memory.summary_for("Safari") == ""
    assert path.read_text(encoding="utf-8") == corrupt

    memory.record_route(
        app_name="Safari",
        task_domain="navigation",
        success=True,
        actions=["open_url"],
    )
    recovered = json.loads(path.read_text(encoding="utf-8"))
    assert recovered["apps"]["Safari"]["route_success_count"] == 1


def test_data_bounds_and_recent_pattern_deduplication(
    tmp_path: Path, monkeypatch
) -> None:
    """用途：验证 App、路由和模式上限及去重；输入为临时目录与递增时钟；输出无；副作用：写入多轮记忆；边界：30 个 App、每 App 20 条路由、8 条唯一模式。"""
    clock = _AdvancingClock()
    monkeypatch.setattr(app_memory_module.time, "time", clock)
    memory = AppOperationMemory(tmp_path / "runs")

    for index in range(35):
        memory.record_route(
            app_name=f"App {index}",
            task_domain="generic",
            success=True,
            actions=["click"],
        )
    snapshot = memory.snapshot()
    assert len(snapshot["apps"]) == 30
    assert "App 0" not in snapshot["apps"]
    assert "App 34" in snapshot["apps"]

    for index in range(25):
        memory.record_route(
            app_name="Safari",
            task_domain=f"domain-{index}",
            success=True,
            actions=["click", "type_text"],
        )
    app = memory.snapshot()["apps"]["Safari"]
    assert len(app["route_stats"]) == 20
    assert app["route_stats"][0]["task_domain"] == "domain-5"
    assert len(app["recent_patterns"]) == 8
    assert len(set(app["recent_patterns"])) == 8
    assert "domain-24" in app["recent_patterns"][-1]

    memory.record_route(
        app_name="Safari",
        task_domain="domain-24",
        success=True,
        actions=["click", "type_text"],
    )
    app = memory.snapshot()["apps"]["Safari"]
    assert len(app["route_stats"]) == 20
    matching = [
        item for item in app["route_stats"] if item["task_domain"] == "domain-24"
    ]
    assert len(matching) == 1
    assert matching[0]["count"] == 2
    assert len(app["recent_patterns"]) == 8
    assert len(set(app["recent_patterns"])) == 8
    assert "domain-24" in app["recent_patterns"][-1]


def test_snapshot_is_a_deep_copy(tmp_path: Path) -> None:
    """用途：验证 snapshot 不泄漏内部可变引用；输入为临时目录；输出无；副作用：写入后修改副本；边界：嵌套列表、字典和文件均不受影响。"""
    memory = AppOperationMemory(tmp_path / "runs")
    memory.record_route(
        app_name="Safari",
        task_domain="navigation",
        success=True,
        actions=["click", "type_text"],
    )
    memory.record_canvas_verification(
        app_name="Safari",
        passed=False,
        used_real_brush=False,
        persisted_after_reopen=False,
        evidence="overlay cannot save",
    )
    before_file = memory.path.read_text(encoding="utf-8")

    first = memory.snapshot()
    first["apps"]["Safari"]["route_stats"][0]["actions"].append("mutated")
    first["apps"]["Safari"]["recent_patterns"].clear()
    first["apps"]["Safari"]["canvas_verification"]["passed"] = 999
    first["apps"]["Injected"] = {}

    second = memory.snapshot()
    assert second["apps"]["Safari"]["route_stats"][0]["actions"] == [
        "click",
        "type_text",
    ]
    assert second["apps"]["Safari"]["recent_patterns"]
    assert second["apps"]["Safari"]["canvas_verification"]["passed"] == 0
    assert "Injected" not in second["apps"]
    assert memory.path.read_text(encoding="utf-8") == before_file


def test_async_and_threaded_concurrent_records_are_lossless(
    tmp_path: Path,
) -> None:
    """用途：验证并发写入不损坏且不丢计数；输入为临时目录；输出无；副作用：多线程原子更新同一文件；边界：多个独立实例经由共享路径锁串行合并。"""
    runs_root = tmp_path / "runs"

    def worker(_: int) -> None:
        """用途：在并发线程中多次写入；输入为工作编号（忽略）；输出无；副作用：创建独立实例并记录路由；边界：每次测试固定 4 条。"""
        instance = AppOperationMemory(runs_root)
        for _index in range(4):
            instance.record_route(
                app_name="Safari",
                task_domain="navigation",
                success=True,
                actions=["open_url"],
                reason="concurrent",
            )

    async def run_concurrently() -> None:
        """用途：通过异步任务调度线程写入；输入无；输出无；副作用：并发执行 8 个工作线程；边界：仅测试线程/异步混合入口。"""
        await asyncio.gather(*(asyncio.to_thread(worker, index) for index in range(8)))

    asyncio.run(run_concurrently())

    raw = json.loads(
        (runs_root / "app_operation_memory.json").read_text(encoding="utf-8")
    )
    entry = raw["apps"]["Safari"]
    assert entry["route_success_count"] == 32
    assert len(entry["route_stats"]) == 1
    assert entry["route_stats"][0]["count"] == 32
    assert stat.S_IMODE(
        AppOperationMemory(runs_root).path.stat().st_mode
    ) == 0o600


def test_unusable_primary_directory_falls_back_to_user_data_dir(
    tmp_path: Path, monkeypatch
) -> None:
    """用途：验证主目录不可用时回退用户数据目录；输入为临时目录与 monkeypatch；输出无；副作用：在回退目录写入记忆；边界：主路径被普通文件占用时仍可用。"""
    blocked_root = tmp_path / "primary-is-file"
    blocked_root.write_text("not a directory", encoding="utf-8")
    fallback_dir = tmp_path / "user-data"

    def fake_user_data_dir() -> Path:
        """用途：提供隔离的回退目录；输入无；输出为临时路径；副作用：无；边界：仅用于测试 monkeypatch。"""
        return fallback_dir

    monkeypatch.setattr(
        config_module, "_default_user_data_dir", fake_user_data_dir
    )
    memory = AppOperationMemory(blocked_root)

    assert memory.path == fallback_dir / "app_operation_memory.json"
    memory.record_route(
        app_name="Preview",
        task_domain="view",
        success=True,
        actions=["open_file"],
    )
    assert memory.path.exists()
    assert stat.S_IMODE(memory.path.stat().st_mode) == 0o600
    assert "Preview" in json.loads(
        memory.path.read_text(encoding="utf-8")
    )["apps"]


def test_free_text_reason_and_evidence_are_never_persisted(tmp_path: Path) -> None:
    """用途：验证即使调用方传入敏感自由文本也不会落盘；输入为临时目录；输出无；副作用：写记忆；边界：只允许结构化枚举与统计。"""
    memory = AppOperationMemory(tmp_path / "runs")
    secrets = (
        "密码是hunter2",
        "pin是482916",
        "Cookie: sid=1234567890abcdef",
        "患者张三的未发表诊断",
    )
    for text in secrets:
        memory.record_route(
            app_name="Safari",
            task_domain="login",
            success=True,
            actions=["click"],
            reason=text,
        )
        memory.record_canvas_verification(
            app_name="Freeform",
            passed=False,
            used_real_brush=True,
            evidence=text,
        )

    raw_text = memory.path.read_text(encoding="utf-8")
    snapshot = memory.snapshot()
    for text in secrets:
        assert text not in raw_text
        assert text not in json.dumps(snapshot, ensure_ascii=False)
    assert "last_reason" not in snapshot["apps"]["Safari"]["route_stats"][0]
    assert snapshot["apps"]["Freeform"]["canvas_verification"]["last_evidence"] == ""


def test_multiprocess_records_are_serialized_without_lost_updates(tmp_path: Path) -> None:
    """用途：验证跨进程读改写不丢计数；输入为临时目录；输出无；副作用：启动 4 个子进程；边界：每个进程写 50 次。"""
    runs_root = tmp_path / "runs"
    context = multiprocessing.get_context("spawn")
    workers = [
        context.Process(target=_process_worker, args=(str(runs_root), 50))
        for _ in range(4)
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(30)
        assert worker.exitcode == 0

    raw = json.loads((runs_root / "app_operation_memory.json").read_text(encoding="utf-8"))
    entry = raw["apps"]["Safari"]
    assert entry["route_success_count"] == 200
    assert entry["route_stats"][0]["count"] == 200


def test_windows_lock_path_locks_and_unlocks_same_zero_byte_offset(
    tmp_path: Path, monkeypatch
) -> None:
    """用途：验证 Windows 文件锁始终锁解锁偏移 0；输入为临时目录；输出无；副作用：写记忆；边界：用假 msvcrt 记录位置，不在 macOS 真正调用 Windows API。"""
    runs_root = tmp_path / "runs"
    memory = AppOperationMemory(runs_root)
    calls: list[tuple[int, int, int]] = []

    fake_msvcrt = types.SimpleNamespace(
        LK_LOCK=1,
        LK_UNLCK=2,
        locking=lambda fd, mode, count: calls.append(
            (mode, os.lseek(fd, 0, os.SEEK_CUR), count)
        ),
    )
    monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)
    monkeypatch.setattr(app_memory_module.os, "name", "nt")

    memory.record_route(
        app_name="Safari",
        task_domain="navigation",
        success=True,
        actions=["open_url"],
    )

    assert calls == [(1, 0, 1), (2, 0, 1)]
    assert memory.path.with_name(memory.path.name + ".lock").stat().st_size == 1


def test_initialization_scrubs_legacy_free_text_reason_and_evidence(tmp_path: Path) -> None:
    """用途：验证升级后会立即清除旧文件中的自由文本字段；输入为临时目录；输出无；副作用：重写旧记忆；边界：结构化统计保留。"""
    runs_root = tmp_path / "runs"
    runs_root.mkdir()
    legacy = {
        "version": 1,
        "updated_at": 100.0,
        "apps": {
            "Safari": {
                "route_stats": [{
                    "task_domain": "login",
                    "success": True,
                    "actions": ["click"],
                    "count": 1,
                    "last_at": 100.0,
                    "last_reason": "患者张三的未发表诊断",
                }],
                "route_success_count": 1,
                "route_failure_count": 0,
                "recent_patterns": [],
                "canvas_verification": {
                    "attempts": 1,
                    "passed": 1,
                    "failed": 0,
                    "last_evidence": "密码是hunter2",
                },
            },
        },
    }
    path = runs_root / "app_operation_memory.json"
    path.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")

    memory = AppOperationMemory(runs_root)

    raw_text = path.read_text(encoding="utf-8")
    assert "未发表诊断" not in raw_text
    assert "hunter2" not in raw_text
    snapshot = memory.snapshot()
    assert "last_reason" not in snapshot["apps"]["Safari"]["route_stats"][0]
    assert snapshot["apps"]["Safari"]["canvas_verification"]["last_evidence"] == ""
    assert snapshot["apps"]["Safari"]["route_success_count"] == 1
