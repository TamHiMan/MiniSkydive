"""Pluggable action executors + native macOS Quartz execution & Retina screen capture."""
from __future__ import annotations

import asyncio
import io
import math
import re
import subprocess
import sys
import tempfile
from threading import Event
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol

from PIL import Image

from ..types import ActionCommand, ActionResult, ScreenFrame
from .calculator_adapter import calculate_with_calculator
from .esc_monitor import SYNTHETIC_EVENT_TAG

# Common Chinese/English macOS application aliases -> macOS .app bundle names
APP_ALIASES: dict[str, str] = {
    "微信": "WeChat",
    "wechat": "WeChat",
    "浏览器": "Google Chrome",
    "谷歌浏览器": "Google Chrome",
    "chrome": "Google Chrome",
    "google chrome": "Google Chrome",
    "safari": "Safari",
    "safari浏览器": "Safari",
    "访达": "Finder",
    "finder": "Finder",
    "终端": "Terminal",
    "terminal": "Terminal",
    "备忘录": "Notes",
    "notes": "Notes",
    "系统设置": "System Settings",
    "设置": "System Settings",
    "settings": "System Settings",
    "system settings": "System Settings",
    "system preferences": "System Settings",
    "计算器": "Calculator",
    "calculator": "Calculator",
    "日历": "Calendar",
    "calendar": "Calendar",
    "邮件": "Mail",
    "mail": "Mail",
    "音乐": "Music",
    "网易云音乐": "NeteaseMusic",
    "飞书": "Lark",
    "lark": "Lark",
    "feishu": "Lark",
    "钉钉": "DingTalk",
    "vscode": "Visual Studio Code",
    "vs code": "Visual Studio Code",
    "code": "Visual Studio Code",
    "预览": "Preview",
    "preview": "Preview",
    "活动监视器": "Activity Monitor",
    "信息": "Messages",
    "messages": "Messages",
    "wps": "wpsoffice",
    "wps office": "wpsoffice",
    "wpsoffice": "wpsoffice",
    "powerpoint": "wpsoffice",
    "ppt": "wpsoffice",
    "无边记": "Freeform",
    "freeform": "Freeform",
    "画板": "Freeform",
    "白板": "Freeform",
}

# macOS virtual keycodes (Carbon / HIToolbox Events.h)
MAC_KEYCODES: dict[str, int] = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9,
    "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17,
    "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "9": 25, "7": 26,
    "-": 27, "8": 28, "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35,
    "return": 36, "enter": 36, "l": 37, "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42,
    ",": 43, "/": 44, "n": 45, "m": 46, ".": 47, "tab": 48, "space": 49, "`": 50,
    "delete": 51, "backspace": 51, "escape": 53, "esc": 53,
    "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97,
    "f7": 98, "f8": 100, "f9": 101, "f10": 109, "f11": 103, "f12": 111,
    "home": 115, "pageup": 116, "page_up": 116, "forwarddelete": 117, "del": 117,
    "end": 119, "pagedown": 121, "page_down": 121,
    "left": 123, "right": 124, "down": 125, "up": 126,
}

MODIFIER_ALIASES = {
    "cmd": "cmd",
    "command": "cmd",
    "meta": "cmd",
    "super": "cmd",
    "ctrl": "ctrl",
    "control": "ctrl",
    "alt": "alt",
    "opt": "alt",
    "option": "alt",
    "shift": "shift",
}


class ActionExecutor(Protocol):
    async def execute(self, cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult: ...


_NON_PERSONAL_WECHAT = "__NON_PERSONAL_WECHAT__"


def _find_app_alias_matches(lowered: str) -> list[tuple[int, int, str]]:
    """在规范化短语中查找互不重叠的 App 别名；输入小写文本，返回(起点,终点,真实App名)列表，无副作用。"""
    matches: list[tuple[int, int, str]] = []
    for alias, target in sorted(APP_ALIASES.items(), key=lambda item: len(item[0]), reverse=True):
        key = alias.lower()
        if len(key) < 2:
            continue
        spans: list[tuple[int, int, str]] = []
        if key.isascii() and re.fullmatch(r"[a-z0-9 _.-]+", key):
            # 点、下划线和连字符也属于文件名/标识符，避免把 Code.exe 误认成 Code。
            for match in re.finditer(rf"(?<![a-z0-9_.-]){re.escape(key)}(?![a-z0-9_.-])", lowered):
                if key == "wechat" and re.match(
                    r"\s*[\(（]?\s*(?:work|business|web|pay|read|mini\s*program|official)",
                    lowered[match.end() :],
                ):
                    spans.append((match.start(), match.end(), _NON_PERSONAL_WECHAT))
                    continue
                spans.append((match.start(), match.end(), target))
        else:
            start = 0
            while True:
                pos = lowered.find(key, start)
                if pos < 0:
                    break
                # 微信读书/企业微信/微信工作等不是个人微信；不能把更长产品名截成微信。
                before = re.sub(r"[\s（(【\[]+$", "", lowered[max(0, pos - 10) : pos])
                after = re.sub(r"^[\s（(【\[]+", "", lowered[pos + len(key) : pos + len(key) + 10])
                if key == "微信" and (
                    re.search(r"(?:企业版?|网页版?|国际版|海外版|电脑版?|手机版?|mac|工作|公众号|小程序|视频号|支付|输入法)\s*$", before)
                    or re.match(r"(?:读书|企业|工作|小程序|网页版?|公众号|视频号|支付|输入法|电脑版|手机版)", after)
                ):
                    spans.append((pos, pos + len(key), _NON_PERSONAL_WECHAT))
                    start = pos + len(key)
                    continue
                spans.append((pos, pos + len(key), target))
                start = pos + len(key)
        for start, end, matched_target in spans:
            if any(start < existing_end and end > existing_start for existing_start, existing_end, _ in matches):
                continue
            matches.append((start, end, matched_target))
    return sorted(matches)


def resolve_app_name(raw_name: str) -> str:
    """把模型给出的应用名或描述短语解析为可启动 App 名；输入原始字符串，返回已知别名或清理后的原文，无副作用。

    仅在短语中恰好命中一个未被否定的 App 别名时替换；多应用、否定句或文件名歧义时保留原文，
    让后续启动失败显式暴露，而不是猜错目标。
    """
    cleaned = " ".join(raw_name.strip().strip('"').strip("'").split())
    if not cleaned:
        return cleaned
    if cleaned.lower().endswith(".app"):
        return cleaned
    exact = APP_ALIASES.get(cleaned.lower(), APP_ALIASES.get(cleaned))
    if exact:
        return exact
    lowered = cleaned.lower().replace("’", "'").replace("‘", "'")
    # 模型常把动词/系统描述一起塞进 open_app，如 “Open macOS Calculator app”；按最长别名识别真实目标。
    matches = _find_app_alias_matches(lowered)
    if len(matches) != 1:
        return cleaned
    start, _end, target = matches[0]
    if target == _NON_PERSONAL_WECHAT:
        return cleaned
    prefix = lowered[:start]
    clause = re.split(r"[，。,.!?；;：:\n]", prefix)[-1]
    if re.search(r"(?:不|别(?!特)|勿|无需|没有|不是|禁止)", clause):
        return cleaned
    if re.search(r"\b(?:not|don't|do\s+not|never|without|no|cannot|can't|won't)\b", clause, re.IGNORECASE):
        return cleaned
    return target


def _active_macos_display_id(explicit_display_id: int | None = None) -> int:
    """Return the display ID containing the current mouse cursor (multi-monitor aware), falling back to CGMainDisplayID."""
    import Quartz

    if explicit_display_id and explicit_display_id > 0:
        return int(explicit_display_id)
    try:
        ev = Quartz.CGEventCreate(None)
        if ev is not None:
            pt = Quartz.CGEventGetLocation(ev)
            err, displays, count = Quartz.CGGetDisplaysWithPoint(pt, 4, None, None)
            if err == 0 and count and displays:
                return int(displays[0])
    except Exception:
        pass
    return int(Quartz.CGMainDisplayID())


def get_macos_logical_bounds() -> tuple[float, float, float, float]:
    """Return `(origin_x, origin_y, logical_width, logical_height)` for the active cursor display."""
    if sys.platform != "darwin":
        return (0.0, 0.0, 1280.0, 720.0)
    try:
        import Quartz

        b = Quartz.CGDisplayBounds(_active_macos_display_id())
        return (float(b.origin.x), float(b.origin.y), float(b.size.width), float(b.size.height))
    except Exception:
        return (0.0, 0.0, 1440.0, 900.0)


def normalized_to_logical(x: int | float, y: int | float, bounds: tuple[float, float, float, float] | None = None) -> tuple[float, float]:
    """Map normalized 0..1000 coordinates to macOS logical display points (Retina-safe)."""
    ox, oy, lw, lh = bounds if bounds is not None else get_macos_logical_bounds()
    nx = max(0.0, min(1000.0, float(x))) / 1000.0
    ny = max(0.0, min(1000.0, float(y))) / 1000.0
    return (ox + nx * lw, oy + ny * lh)


def coords_to_logical(
    x: int | float,
    y: int | float,
    *,
    frame: ScreenFrame | None = None,
    bounds: tuple[float, float, float, float] | None = None,
    coord_space: str = "pixel",
) -> tuple[float, float]:
    """Map either native screenshot pixel coordinates (`0..W, 0..H`) or normalized `0..1000`
    coordinates to macOS logical display points (Retina-safe)."""
    ox, oy, lw, lh = bounds if bounds is not None else get_macos_logical_bounds()
    if coord_space == "pixel" and frame is not None and frame.width > 0 and frame.height > 0:
        fx = max(0.0, min(float(frame.width), float(x))) / float(frame.width)
        fy = max(0.0, min(float(frame.height), float(y))) / float(frame.height)
        return (ox + fx * lw, oy + fy * lh)
    if coord_space == "pixel":
        # No frame attached: treat directly as macOS logical screen points
        return (ox + max(0.0, min(lw, float(x))), oy + max(0.0, min(lh, float(y))))
    return normalized_to_logical(x, y, bounds=(ox, oy, lw, lh))


def check_macos_permissions() -> dict[str, Any]:
    """Check Screen Recording & Accessibility permissions and display geometry on macOS."""
    info: dict[str, Any] = {
        "platform": sys.platform,
        "quartz_available": False,
        "screen_recording": False,
        "accessibility": False,
        "logical_width": None,
        "logical_height": None,
    }
    if sys.platform != "darwin":
        return info
    try:
        import Quartz

        info["quartz_available"] = True
        b = Quartz.CGDisplayBounds(Quartz.CGMainDisplayID())
        info["logical_width"] = round(float(b.size.width), 1)
        info["logical_height"] = round(float(b.size.height), 1)
        if hasattr(Quartz, "CGPreflightScreenCaptureAccess"):
            info["screen_recording"] = bool(Quartz.CGPreflightScreenCaptureAccess())
    except Exception as exc:
        info["quartz_error"] = str(exc)

    try:
        import ApplicationServices as AS

        info["accessibility"] = bool(AS.AXIsProcessTrusted())
    except Exception as exc:
        info["accessibility_error"] = str(exc)
    return info


class DryRunExecutor:
    """Safe default executor: records commands with timestamps without injecting OS events."""

    def __init__(self) -> None:
        self.executed: list[ActionCommand] = []

    async def execute(self, cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
        """记录并模拟执行单条动作；输入命令与可选画面，返回 simulated=True 结果，不注入系统事件。"""
        t0 = time.perf_counter()
        self.executed.append(cmd)
        if cmd.verb == "wait":
            await asyncio.sleep(min(cmd.args.get("ms", 0), 50) / 1000.0)
        return ActionResult(
            command=cmd,
            ok=True,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            simulated=True,
        )


class CallbackExecutor:
    def __init__(self, fn: Callable[[ActionCommand, ScreenFrame | None], Awaitable[ActionResult]]):
        self._fn = fn

    async def execute(self, cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
        return await self._fn(cmd, frame)


class MacOSExecutor:
    """Real macOS Quartz + `open -a` computer-use executor (Retina-safe, Unicode/CJK-safe)."""

    def __init__(self, *, app_open_wait_ms: int = 120, coord_space: str = "pixel") -> None:
        self.app_open_wait_ms = app_open_wait_ms
        self.coord_space = coord_space

    async def execute(self, cmd: ActionCommand, frame: ScreenFrame | None) -> ActionResult:
        """执行单条 macOS 动作；输入命令与可选画面，返回成功/失败结果及耗时，不抛出普通执行异常。"""
        t0 = time.perf_counter()
        verb = cmd.verb.lower()
        if verb in ("noop", "done", "say", "escalate", "pen", "marker", "label", "caption", "clear"):
            return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)
        if sys.platform != "darwin":
            return ActionResult(
                command=cmd,
                ok=False,
                error="MacOSExecutor only runs on macOS",
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                simulated=False,
            )

        try:
            if verb == "wait":
                ms = max(0, min(2_000, int(cmd.args.get("ms", 200))))
                await asyncio.sleep(ms / 1000.0)
                return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)
            if verb == "open_app":
                await self._open_app(str(cmd.args.get("text", "")))
                return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)
            if verb == "open_url":
                await self._open_url(str(cmd.args.get("text", "")))
                return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0)

            # Input injection commands require Accessibility permission
            perms = check_macos_permissions()
            if not perms.get("quartz_available"):
                raise RuntimeError("PyObjC Quartz is not installed; run `pip install pyobjc-framework-Quartz`")
            if not perms.get("accessibility"):
                raise RuntimeError(
                    "macOS Accessibility permission is not granted for this process. "
                    "Enable your Terminal/Python in System Settings -> Privacy & Security -> Accessibility."
                )
            if verb == "calculator_eval":
                expression = str(cmd.args.get("text", "")).strip()
                cancel_event = Event()
                try:
                    calculated = await asyncio.wait_for(
                        asyncio.to_thread(
                            calculate_with_calculator,
                            expression,
                            cancel_event=cancel_event,
                        ),
                        timeout=25.0,
                    )
                except asyncio.TimeoutError as exc:
                    cancel_event.set()
                    raise RuntimeError("calculator adapter timed out before verification") from exc
                except asyncio.CancelledError:
                    cancel_event.set()
                    raise
                return ActionResult(
                    command=cmd,
                    ok=True,
                    output=f"计算器结果：{calculated['expression']} = {calculated['result']}",
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    simulated=False,
                )

            await asyncio.to_thread(self._exec_quartz_sync, verb, cmd.args, frame)
            return ActionResult(command=cmd, ok=True, elapsed_ms=(time.perf_counter() - t0) * 1000.0, simulated=False)
        except Exception as exc:
            return ActionResult(
                command=cmd,
                ok=False,
                error=str(exc),
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                simulated=False,
            )

    async def _open_app(self, raw_name: str) -> None:
        resolved = resolve_app_name(raw_name)
        if not resolved:
            raise ValueError("open_app requires a non-empty app name")
        candidates = [resolved]
        cleaned_raw = raw_name.strip().strip('"').strip("'")
        if cleaned_raw and cleaned_raw != resolved:
            candidates.append(cleaned_raw)

        last_err = ""
        opened_name: str | None = None
        for name in candidates:
            proc = await asyncio.create_subprocess_exec(
                "open",
                "-a",
                name,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await proc.communicate()
            if proc.returncode == 0:
                opened_name = name
                break
            last_err = stderr.decode("utf-8", errors="replace").strip()

        if opened_name is None:
            raise RuntimeError(f"Failed to open app {raw_name!r}: {last_err or 'not found'}")

        # Best-effort bring app window to foreground without blocking the fast/early pipeline for 2s
        try:
            escaped = opened_name.replace('"', '\\"')
            await asyncio.create_subprocess_exec(
                "osascript",
                "-e",
                f'tell application "{escaped}" to activate',
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except Exception:
            pass

        if self.app_open_wait_ms > 0:
            await asyncio.sleep(self.app_open_wait_ms / 1000.0)

    async def _open_url(self, raw_url: str) -> None:
        url = raw_url.strip().strip('"').strip("'")
        if not url:
            raise ValueError("open_url requires a non-empty URL")
        if "://" not in url:
            url = "https://" + url
        proc = await asyncio.create_subprocess_exec(
            "open",
            url,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(f"Failed to open URL {url!r}: {stderr.decode('utf-8', errors='replace').strip()}")
        if self.app_open_wait_ms > 0:
            await asyncio.sleep(self.app_open_wait_ms / 1000.0)

    def _exec_quartz_sync(self, verb: str, args: dict[str, Any], frame: ScreenFrame | None = None) -> None:
        import Quartz

        bounds = get_macos_logical_bounds()

        def _pt(x: Any, y: Any) -> tuple[float, float]:
            return coords_to_logical(x, y, frame=frame, bounds=bounds, coord_space=self.coord_space)

        def _post_mouse(ev_type: int, px: float, py: float, btn: int, click_state: int = 1) -> None:
            ev = Quartz.CGEventCreateMouseEvent(None, ev_type, (px, py), btn)
            Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGEventSourceUserData, SYNTHETIC_EVENT_TAG)
            if click_state > 1:
                Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGMouseEventClickState, click_state)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)

        if verb == "move":
            px, py = _pt(args["x"], args["y"])
            _post_mouse(Quartz.kCGEventMouseMoved, px, py, Quartz.kCGMouseButtonLeft)
            return

        if verb == "click":
            px, py = _pt(args["x"], args["y"])
            button = str(args.get("button", "left")).lower()
            _post_mouse(Quartz.kCGEventMouseMoved, px, py, Quartz.kCGMouseButtonLeft)
            time.sleep(0.015)
            if button == "right":
                _post_mouse(Quartz.kCGEventRightMouseDown, px, py, Quartz.kCGMouseButtonRight)
                time.sleep(0.025)
                _post_mouse(Quartz.kCGEventRightMouseUp, px, py, Quartz.kCGMouseButtonRight)
            elif button == "middle":
                _post_mouse(Quartz.kCGEventOtherMouseDown, px, py, Quartz.kCGMouseButtonCenter)
                time.sleep(0.025)
                _post_mouse(Quartz.kCGEventOtherMouseUp, px, py, Quartz.kCGMouseButtonCenter)
            else:
                _post_mouse(Quartz.kCGEventLeftMouseDown, px, py, Quartz.kCGMouseButtonLeft)
                time.sleep(0.025)
                _post_mouse(Quartz.kCGEventLeftMouseUp, px, py, Quartz.kCGMouseButtonLeft)
            return

        if verb == "right_click":
            px, py = _pt(args["x"], args["y"])
            _post_mouse(Quartz.kCGEventMouseMoved, px, py, Quartz.kCGMouseButtonLeft)
            time.sleep(0.015)
            _post_mouse(Quartz.kCGEventRightMouseDown, px, py, Quartz.kCGMouseButtonRight)
            time.sleep(0.025)
            _post_mouse(Quartz.kCGEventRightMouseUp, px, py, Quartz.kCGMouseButtonRight)
            return

        if verb == "double_click":
            px, py = _pt(args["x"], args["y"])
            _post_mouse(Quartz.kCGEventMouseMoved, px, py, Quartz.kCGMouseButtonLeft)
            time.sleep(0.015)
            _post_mouse(Quartz.kCGEventLeftMouseDown, px, py, Quartz.kCGMouseButtonLeft, click_state=1)
            _post_mouse(Quartz.kCGEventLeftMouseUp, px, py, Quartz.kCGMouseButtonLeft, click_state=1)
            time.sleep(0.04)
            _post_mouse(Quartz.kCGEventLeftMouseDown, px, py, Quartz.kCGMouseButtonLeft, click_state=2)
            _post_mouse(Quartz.kCGEventLeftMouseUp, px, py, Quartz.kCGMouseButtonLeft, click_state=2)
            return

        if verb == "drag":
            x1, y1 = _pt(args["x1"], args["y1"])
            x2, y2 = _pt(args["x2"], args["y2"])
            _post_mouse(Quartz.kCGEventMouseMoved, x1, y1, Quartz.kCGMouseButtonLeft)
            time.sleep(0.02)
            _post_mouse(Quartz.kCGEventLeftMouseDown, x1, y1, Quartz.kCGMouseButtonLeft)
            steps = 12
            for i in range(1, steps + 1):
                t = i / steps
                _post_mouse(
                    Quartz.kCGEventLeftMouseDragged,
                    x1 + (x2 - x1) * t,
                    y1 + (y2 - y1) * t,
                    Quartz.kCGMouseButtonLeft,
                )
                time.sleep(0.012)
            _post_mouse(Quartz.kCGEventLeftMouseUp, x2, y2, Quartz.kCGMouseButtonLeft)
            return

        if verb == "stroke":
            raw_pts = args.get("points") or []
            if len(raw_pts) < 2:
                return
            pts = [_pt(p[0], p[1]) for p in raw_pts]
            smooth = _catmull_rom_smooth(pts)
            x0, y0 = smooth[0]
            _post_mouse(Quartz.kCGEventMouseMoved, x0, y0, Quartz.kCGMouseButtonLeft)
            time.sleep(0.015)
            _post_mouse(Quartz.kCGEventLeftMouseDown, x0, y0, Quartz.kCGMouseButtonLeft)
            time.sleep(0.01)
            for bx, by in smooth[1:]:
                _post_mouse(Quartz.kCGEventLeftMouseDragged, bx, by, Quartz.kCGMouseButtonLeft)
                time.sleep(0.004)
            lx, ly = smooth[-1]
            _post_mouse(Quartz.kCGEventLeftMouseUp, lx, ly, Quartz.kCGMouseButtonLeft)
            return

        if verb == "ellipse":
            cx, cy = _pt(args["cx"], args["cy"])
            rx_pt, _ = _pt(float(args["cx"]) + float(args["rx"]), args["cy"])
            _, ry_pt = _pt(args["cx"], float(args["cy"]) + float(args["ry"]))
            rx = max(2.0, abs(rx_pt - cx))
            ry = max(2.0, abs(ry_pt - cy))
            rad = math.radians(float(args.get("angle", 0.0)))
            ca, sa = math.cos(rad), math.sin(rad)
            segs = max(12, min(72, int(args.get("segments", 36))))
            pts = []
            for i in range(segs + 1):
                theta = 2.0 * math.pi * (i / segs)
                lx = rx * math.cos(theta)
                ly = ry * math.sin(theta)
                pts.append((cx + lx * ca - ly * sa, cy + lx * sa + ly * ca))
            x0, y0 = pts[0]
            _post_mouse(Quartz.kCGEventMouseMoved, x0, y0, Quartz.kCGMouseButtonLeft)
            time.sleep(0.015)
            _post_mouse(Quartz.kCGEventLeftMouseDown, x0, y0, Quartz.kCGMouseButtonLeft)
            time.sleep(0.01)
            for px, py in pts[1:]:
                _post_mouse(Quartz.kCGEventLeftMouseDragged, px, py, Quartz.kCGMouseButtonLeft)
                time.sleep(0.005)
            _post_mouse(Quartz.kCGEventLeftMouseUp, x0, y0, Quartz.kCGMouseButtonLeft)
            return

        if verb == "circle":
            cx, cy = _pt(args["cx"], args["cy"])
            # Scale radius consistently with horizontal display scaling
            rx_pt, _ = _pt(float(args["cx"]) + float(args["r"]), args["cy"])
            r_px = max(2.0, abs(rx_pt - cx))
            segs = max(12, min(72, int(args.get("segments", 36))))
            x0, y0 = cx + r_px, cy
            _post_mouse(Quartz.kCGEventMouseMoved, x0, y0, Quartz.kCGMouseButtonLeft)
            time.sleep(0.015)
            _post_mouse(Quartz.kCGEventLeftMouseDown, x0, y0, Quartz.kCGMouseButtonLeft)
            time.sleep(0.01)
            for i in range(1, segs + 1):
                theta = 2.0 * math.pi * (i / segs)
                _post_mouse(
                    Quartz.kCGEventLeftMouseDragged,
                    cx + r_px * math.cos(theta),
                    cy + r_px * math.sin(theta),
                    Quartz.kCGMouseButtonLeft,
                )
                time.sleep(0.006)
            _post_mouse(Quartz.kCGEventLeftMouseUp, x0, y0, Quartz.kCGMouseButtonLeft)
            return

        if verb == "mouse_down":
            px, py = _pt(args["x"], args["y"])
            _post_mouse(Quartz.kCGEventMouseMoved, px, py, Quartz.kCGMouseButtonLeft)
            time.sleep(0.01)
            _post_mouse(Quartz.kCGEventLeftMouseDown, px, py, Quartz.kCGMouseButtonLeft)
            return

        if verb == "mouse_up":
            px, py = _pt(args["x"], args["y"])
            _post_mouse(Quartz.kCGEventLeftMouseUp, px, py, Quartz.kCGMouseButtonLeft)
            return

        if verb == "scroll":
            px, py = _pt(args["x"], args["y"])
            dx = int(args.get("dx", 0))
            dy = int(args.get("dy", 0))
            _post_mouse(Quartz.kCGEventMouseMoved, px, py, Quartz.kCGMouseButtonLeft)
            time.sleep(0.015)
            # Standard convention: dy > 0 scrolls down, dy < 0 scrolls up; Quartz pixel unit uses negative = down.
            ev = Quartz.CGEventCreateScrollWheelEvent(None, Quartz.kCGScrollEventUnitPixel, 2, -dy, -dx)
            Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGEventSourceUserData, SYNTHETIC_EVENT_TAG)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
            return

        if verb == "type":
            text = str(args.get("text", ""))
            if not text:
                return
            self._type_text_sync(text)
            return

        if verb in ("press", "hotkey"):
            keys = [str(k).strip().lower() for k in args.get("keys", []) if str(k).strip()]
            if not keys:
                raise ValueError(f"{verb} requires at least one key")
            self._press_keys_sync(keys)
            return

        raise ValueError(f"unsupported action verb: {verb!r}")

    def _type_text_sync(self, text: str) -> None:
        import Quartz

        # For non-ASCII (Chinese/emoji) or multi-line text, clipboard paste + restore is universally reliable
        if (not text.isascii()) or ("\n" in text) or len(text) > 48:
            old_clip: bytes | None = None
            try:
                old_clip = subprocess.check_output(["pbpaste"], timeout=1.5)
            except Exception:
                old_clip = None
            try:
                subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True, timeout=2.0)
                time.sleep(0.03)
                self._press_keys_sync(["cmd", "v"])
                time.sleep(0.08)
            finally:
                if old_clip is not None:
                    try:
                        subprocess.run(["pbcopy"], input=old_clip, check=False, timeout=1.5)
                    except Exception:
                        pass
            return

        # Fast direct Unicode injection for short ASCII strings
        for ch in text:
            down = Quartz.CGEventCreateKeyboardEvent(None, 0, True)
            Quartz.CGEventSetIntegerValueField(down, Quartz.kCGEventSourceUserData, SYNTHETIC_EVENT_TAG)
            Quartz.CGEventKeyboardSetUnicodeString(down, len(ch), ch)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, down)
            up = Quartz.CGEventCreateKeyboardEvent(None, 0, False)
            Quartz.CGEventSetIntegerValueField(up, Quartz.kCGEventSourceUserData, SYNTHETIC_EVENT_TAG)
            Quartz.CGEventKeyboardSetUnicodeString(up, len(ch), ch)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, up)
            time.sleep(0.008)

    def _press_keys_sync(self, keys: list[str]) -> None:
        """向 macOS 发送合成键盘事件；输入按键名列表，无返回，显式设置修饰 flags 并带合成事件标记。"""
        import Quartz

        flag_map = {
            "cmd": Quartz.kCGEventFlagMaskCommand,
            "ctrl": Quartz.kCGEventFlagMaskControl,
            "alt": Quartz.kCGEventFlagMaskAlternate,
            "shift": Quartz.kCGEventFlagMaskShift,
        }
        flags = 0
        main_keys: list[str] = []
        for k in keys:
            mod = MODIFIER_ALIASES.get(k)
            if mod is not None:
                flags |= flag_map[mod]
            else:
                main_keys.append(k)

        if not main_keys:
            return
        key = main_keys[-1]
        symbol_aliases = {
            "+": ("=", Quartz.kCGEventFlagMaskShift),
            "*": ("8", Quartz.kCGEventFlagMaskShift),
            "/": ("/", 0),
        }
        if key in symbol_aliases:
            key, extra_flags = symbol_aliases[key]
            flags |= extra_flags
        keycode = MAC_KEYCODES.get(key)
        if keycode is None:
            raise ValueError(f"unsupported macOS key name: {key!r}")

        down = Quartz.CGEventCreateKeyboardEvent(None, keycode, True)
        Quartz.CGEventSetIntegerValueField(down, Quartz.kCGEventSourceUserData, SYNTHETIC_EVENT_TAG)
        # 始终显式写入 flags（包括0），避免用户物理按住修饰键时污染合成事件。
        Quartz.CGEventSetFlags(down, flags)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, down)
        time.sleep(0.02)
        up = Quartz.CGEventCreateKeyboardEvent(None, keycode, False)
        Quartz.CGEventSetIntegerValueField(up, Quartz.kCGEventSourceUserData, SYNTHETIC_EVENT_TAG)
        Quartz.CGEventSetFlags(up, flags)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, up)


def _catmull_rom_smooth(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Interpolate a polyline with centripetal Catmull-Rom smoothing for natural brush curves."""
    if len(pts) < 3:
        if len(pts) == 2:
            (ax, ay), (bx, by) = pts
            n = max(2, min(24, int(math.hypot(bx - ax, by - ay) / 8.0)))
            return [(ax + (bx - ax) * i / n, ay + (by - ay) * i / n) for i in range(n + 1)]
        return pts
    closed = math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) < 4.0
    out: list[tuple[float, float]] = [pts[0]]
    m = len(pts)
    for i in range(m - 1):
        p0 = pts[(i - 1) % (m - 1)] if closed and i == 0 else pts[max(0, i - 1)]
        p1 = pts[i]
        p2 = pts[i + 1]
        p3 = pts[1] if closed and i == m - 2 else pts[min(m - 1, i + 2)]
        dist = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
        steps = max(3, min(18, int(dist / 8.0)))
        for s in range(1, steps + 1):
            t = s / steps
            t2 = t * t
            t3 = t2 * t
            x = 0.5 * (
                (2.0 * p1[0])
                + (-p0[0] + p2[0]) * t
                + (2.0 * p0[0] - 5.0 * p1[0] + 4.0 * p2[0] - p3[0]) * t2
                + (-p0[0] + 3.0 * p1[0] - 3.0 * p2[0] + p3[0]) * t3
            )
            y = 0.5 * (
                (2.0 * p1[1])
                + (-p0[1] + p2[1]) * t
                + (2.0 * p0[1] - 5.0 * p1[1] + 4.0 * p2[1] - p3[1]) * t2
                + (-p0[1] + 3.0 * p1[1] - 3.0 * p2[1] + p3[1]) * t3
            )
            out.append((x, y))
    return out


def _capture_via_quartz(*, max_edge: int, jpeg_quality: int, seq: int, display_id: int | None = None) -> ScreenFrame | None:
    try:
        import Quartz

        did = _active_macos_display_id(display_id)
        cg_img = Quartz.CGDisplayCreateImage(did)
        if cg_img is None:
            return None
        w = int(Quartz.CGImageGetWidth(cg_img))
        h = int(Quartz.CGImageGetHeight(cg_img))
        bpr = int(Quartz.CGImageGetBytesPerRow(cg_img))
        prov = Quartz.CGImageGetDataProvider(cg_img)
        raw = Quartz.CGDataProviderCopyData(prov)
        if raw is None or w <= 0 or h <= 0:
            return None
        # macOS CGDisplayCreateImage uses 32-bit little-endian premultiplied alpha first -> BGRX in memory
        im = Image.frombuffer("RGB", (w, h), bytes(raw), "raw", "BGRX", bpr, 1).copy()
        if max(w, h) > max_edge:
            scale = max_edge / float(max(w, h))
            im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=jpeg_quality)
        return ScreenFrame(jpeg_bytes=buf.getvalue(), width=im.width, height=im.height, seq=seq)
    except Exception:
        return None


def capture_macos_screen(*, max_edge: int = 896, jpeg_quality: int = 65, seq: int = 0) -> ScreenFrame:
    """Capture the current macOS main display into a downscaled JPEG ScreenFrame.

    Prefers native Quartz `CGDisplayCreateImage` (in-process, Retina-safe, no temp files)
    and falls back to `screencapture -x` if Quartz is unavailable.
    """
    if sys.platform != "darwin":
        raise RuntimeError("capture_macos_screen is only available on macOS")

    frame = _capture_via_quartz(max_edge=max_edge, jpeg_quality=jpeg_quality, seq=seq)
    if frame is not None:
        return frame

    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        subprocess.run(["screencapture", "-x", "-t", "png", str(tmp_path)], check=True, timeout=5)
        with Image.open(tmp_path) as im:
            im = im.convert("RGB")
            w, h = im.size
            if max(w, h) > max_edge:
                scale = max_edge / float(max(w, h))
                im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=jpeg_quality)
            return ScreenFrame(jpeg_bytes=buf.getvalue(), width=im.width, height=im.height, seq=seq)
    finally:
        tmp_path.unlink(missing_ok=True)


def normalize_device_target(target: str = "auto", *, platform_override: str | None = None) -> str:
    """Resolve configured target (`auto` | `macos` | `windows` | `android` | `phone`) to canonical backend."""
    t = (target or "auto").strip().lower()
    if t in ("android", "phone", "mobile", "adb"):
        return "android"
    if t in ("windows", "win", "win32"):
        return "windows"
    if t in ("macos", "mac", "darwin"):
        return "macos"
    plat = platform_override or sys.platform
    if plat == "win32":
        return "windows"
    return "macos"


def make_platform_executor(
    *,
    target: str = "auto",
    dry_run: bool = False,
    coord_space: str = "pixel",
    adb_serial: str = "",
    adb_path: str = "adb",
) -> ActionExecutor:
    """Instantiate the appropriate `ActionExecutor` for macOS, Windows, or Android Phone."""
    if dry_run:
        return DryRunExecutor()
    resolved = normalize_device_target(target)
    if resolved == "android":
        from .android_executor import AndroidExecutor

        return AndroidExecutor(serial=adb_serial, adb_path=adb_path, coord_space=coord_space)
    if resolved == "windows":
        from .windows_executor import WindowsExecutor

        return WindowsExecutor(coord_space=coord_space)
    return MacOSExecutor(coord_space=coord_space)


def capture_platform_screen(
    *,
    target: str = "auto",
    max_edge: int = 1280,
    jpeg_quality: int = 65,
    seq: int = 0,
    adb_serial: str = "",
    adb_path: str = "adb",
) -> ScreenFrame:
    """Capture a screenshot from the resolved target device (macOS, Windows, or Android Phone via ADB)."""
    resolved = normalize_device_target(target)
    if resolved == "android":
        from .android_executor import capture_android_screen

        return capture_android_screen(
            max_edge=max_edge,
            jpeg_quality=jpeg_quality,
            seq=seq,
            serial=adb_serial,
            adb_path=adb_path,
        )
    if resolved == "windows":
        from .windows_executor import capture_windows_screen

        return capture_windows_screen(max_edge=max_edge, jpeg_quality=jpeg_quality, seq=seq)
    return capture_macos_screen(max_edge=max_edge, jpeg_quality=jpeg_quality, seq=seq)


def check_platform_permissions(
    *,
    target: str = "auto",
    adb_serial: str = "",
    adb_path: str = "adb",
) -> dict[str, Any]:
    """Check screen/input permissions and display geometry for macOS, Windows, or Android Phone."""
    resolved = normalize_device_target(target)
    if resolved == "android":
        from .android_executor import check_android_permissions

        return check_android_permissions(serial=adb_serial, adb_path=adb_path)
    if resolved == "windows":
        from .windows_executor import check_windows_permissions

        return check_windows_permissions()
    return check_macos_permissions()
