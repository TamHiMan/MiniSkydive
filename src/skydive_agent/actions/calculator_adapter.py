"""macOS Calculator 的后台 Accessibility 适配器。

直接按计算器 AX 控件并读取当前显示值，不抢前台、不注入全局键鼠、不依赖截图。
仅支持基础四则运算；表达式解析与求值使用 AST 白名单，不执行任意代码。
"""
from __future__ import annotations

import ast
import operator
import re
import subprocess
import time
from collections.abc import Callable
from decimal import Decimal, InvalidOperation, DivisionByZero, ROUND_HALF_UP, localcontext
from threading import Event
from typing import Any

_EXPRESSION_RE = re.compile(
    r"(?<![\d.])(-?\d+(?:\.\d+)?(?:\s*[+\-*/×÷−]\s*-?\d+(?:\.\d+)?)+)"
)
_CONTEXT_RE = re.compile(
    r"(?:计算器|calculator|计算|算一下|算一算|算算|(?<![打预结清核运估划])算|"
    r"calculate|evaluate|compute|what\s+is|how\s+much\s+is|what's|等于多少|多少)",
    re.IGNORECASE,
)
_STRONG_CALC_CONTEXT_RE = re.compile(
    r"(?:计算器|calculator|计算|(?<![打预结清核运估划])算|calculate|evaluate|compute)",
    re.IGNORECASE,
)
_ISO_DATE_RE = re.compile(r"\b\d{4}[-/.]\d{1,2}[-/.]\d{1,2}\b")
_REPEAT_RE = re.compile(r"(?:再算一次|重新算|重算|再算一遍|再计算一次|again|recalculate|redo)", re.IGNORECASE)
_CALC_NEGATION_ZH_RE = re.compile(r"(?:不要|别(?!特)|不用|不需要|勿|无需|没有|不是|禁止|先别)")
_CALC_NEGATION_EN_RE = re.compile(r"\b(?:not|don't|do\s+not|never|without|no)\b", re.IGNORECASE)
_CALC_ALLOWED_ZH = tuple(
    sorted(
        {
            "计算器", "计算一下", "计算出来", "计算出", "计算", "算一下", "算一算", "算算", "算出来", "算出的",
            "算出", "算完", "重算", "重新算", "再算", "再计算", "算", "帮我", "帮忙", "请", "麻烦",
            "给我", "告诉我", "告诉", "报一下", "报", "读一下", "念一下", "说一下", "说", "我看看",
            "看看", "看一下", "看", "我", "你", "一下", "下", "用", "使用", "打开", "启动", "调出",
            "系统", "自带", "的", "应用", "程序", "里", "中", "上", "把", "将", "结果", "答案",
            "数值", "得数", "显示", "输出", "呈现", "给出", "告知", "回", "出来", "给", "并",
            "然后", "之后", "后", "再", "一次", "一遍", "那", "这个", "那个", "它", "呢", "吗",
            "吧", "啊", "等于", "多少", "是", "几", "谢谢", "可以", "能不能", "能否", "好",
            "好的", "就", "只", "需要", "要", "想", "想要", "当前", "现在", "一下", "算一遍",
        },
        key=len,
        reverse=True,
    )
)
_CALC_ALLOWED_EN = (
    "calculator", "calculate", "calculating", "calculation", "evaluate", "compute", "math",
    "please", "could", "would", "can", "you", "help", "me", "my", "i", "want", "need", "to",
    "know", "what", "is", "are", "the", "of", "a", "an", "open", "launch", "start", "using",
    "use", "with", "on", "in", "and", "then", "show", "tell", "give", "display", "output",
    "say", "reply", "back", "again", "redo", "recalculate", "once", "more", "thanks", "thank",
    "this", "that", "it", "equals", "equal", "how", "much", "result", "results", "answer",
    "value", "for", "about", "read", "out",
)
_DEFAULT_TIMEOUT_S = 20.0

_BUTTON_IDENTIFIERS = {
    "0": "Zero",
    "1": "One",
    "2": "Two",
    "3": "Three",
    "4": "Four",
    "5": "Five",
    "6": "Six",
    "7": "Seven",
    "8": "Eight",
    "9": "Nine",
    ".": "Decimal",
    "+": "Add",
    "-": "Subtract",
    "*": "Multiply",
    "/": "Divide",
    "=": "Equals",
}


def _normalize_expression(text: str) -> str:
    """规范计算器表达式符号与空白；输入原始文本，返回仅含数字/小数点/四则运算符的字符串。"""
    table = str.maketrans({"×": "*", "÷": "/", "−": "-", "＋": "+", "－": "-", "＊": "*", "／": "/"})
    return re.sub(r"\s+", "", text.translate(table))


def extract_calculator_expression(text: str, *, require_context: bool = True) -> str | None:
    """从用户目标中提取基础四则表达式；输入中文/英文句子，返回规范表达式或 None，无副作用。"""
    raw = str(text or "")
    normalized = _normalize_expression(raw)
    if require_context and not _CONTEXT_RE.search(raw):
        return None
    if any(char in raw for char in "()（）"):
        return None
    if re.fullmatch(r"-?\d+(?:\.\d+)?(?:[+\-*/]-?\d+(?:\.\d+)?)+", normalized):
        return normalized
    matches = [_normalize_expression(match.group(1)) for match in _EXPRESSION_RE.finditer(raw)]
    candidates = [item for item in matches if re.fullmatch(r"-?\d+(?:\.\d+)?(?:[+\-*/]-?\d+(?:\.\d+)?)+", item)]
    return candidates[-1] if candidates else None


def _is_pure_calculator_request(text: str) -> bool:
    """判断目标是否只有计算并口头返回结果；输入原句，返回布尔值，无副作用。

    先移除算式和计算器专用词汇，若仍残留其他应用/动作词（写到、备忘录、发送、截图、保存等），
    则判定为复合任务并返回 False，交给通用规划器，避免直达分支把后续步骤截断成假完成。
    """
    raw = str(text or "")
    # “What is 2026-12-20?” 这类裸日期即使能被四则正则切开，也不是计算器请求。
    if _ISO_DATE_RE.search(raw) and not _STRONG_CALC_CONTEXT_RE.search(raw):
        return False
    for clause in re.split(r"[，。,.!?；;：:\n]", raw):
        if (
            (_CALC_NEGATION_ZH_RE.search(clause) or _CALC_NEGATION_EN_RE.search(clause))
            and (_CONTEXT_RE.search(clause) or _EXPRESSION_RE.search(clause) or "算" in clause)
        ):
            return False
    translated = raw.translate(str.maketrans({"×": "*", "÷": "/", "−": "-", "＋": "+", "－": "-", "＊": "*", "／": "/"}))
    residue = _EXPRESSION_RE.sub(" ", translated)
    for phrase in _CALC_ALLOWED_ZH:
        residue = residue.replace(phrase, " ")
    for word in sorted(_CALC_ALLOWED_EN, key=len, reverse=True):
        residue = re.sub(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])", " ", residue, flags=re.IGNORECASE)
    residue = re.sub(r"[^A-Za-z\u3400-\u9fff]+", "", residue)
    return not residue


def resolve_calculator_expression(goal: str, prior_dialogue: list[dict[str, Any]]) -> str | None:
    """解析当前轮应交给后台计算器的表达式；输入目标与历史对话，返回表达式或 None，无副作用。

    当前轮有新表达式时优先用新表达式；只有“再算一次”等明确重算意图才复用上一轮算式，
    避免“那 8*7 呢”被历史里的旧表达式覆盖。
    """
    if not _is_pure_calculator_request(goal):
        return None
    explicit = extract_calculator_expression(goal)
    if explicit:
        return explicit
    if len(str(goal).strip()) > 24:
        return None
    prior_expression: str | None = None
    for entry in reversed(prior_dialogue):
        prior_expression = extract_calculator_expression(str(entry.get("text", "")))
        if prior_expression:
            break
    if not prior_expression:
        return None
    current = extract_calculator_expression(goal, require_context=False)
    if current:
        return current
    if _REPEAT_RE.search(str(goal)):
        return prior_expression
    return None


def _parse_calculator_display(text: str) -> tuple[Decimal, bool]:
    """解析 Calculator 当前显示文本；返回(数值, 是否为省略号截断显示)，非数字时抛 InvalidOperation。

    macOS Calculator 对 1/3 等循环小数显示为 `0.33333333…`，末尾省略号是显示截断标记，
    不能当普通字符丢弃，也不能直接交给 Decimal。
    """
    normalized = text.replace(",", "").strip().replace("−", "-")
    truncated = bool(re.search(r"(?:…|\.\.\.)$", normalized))
    if truncated:
        normalized = re.sub(r"(?:…|\.\.\.)$", "", normalized).rstrip()
    if not normalized:
        raise InvalidOperation
    value = Decimal(normalized)
    if not value.is_finite():
        raise InvalidOperation
    return value, truncated


def _calculator_display_matches(actual: Decimal, expected: Decimal, *, truncated: bool = False) -> bool:
    """按计算器显示精度比对结果；输入当前显示值与理论值，返回是否一致，不修改状态。

    非省略号显示必须与理论值完全相等；带省略号的循环/长小数按显示末位以 Calculator 的
    ROUND_HALF_UP 舍入规则比对，拒绝错误末位、过低精度及非有限值。
    """
    try:
        if not actual.is_finite() or not expected.is_finite():
            return False
        if actual == expected:
            return True
        if expected == 0 or not truncated:
            return False
        # 省略号结果至少应有 6 位有效数字；拒绝“0.33…”这种明显失真精度。
        if len(actual.as_tuple().digits) < 6:
            return False
        quantum = Decimal(1).scaleb(actual.as_tuple().exponent)
        return actual == expected.quantize(quantum, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return False


def evaluate_basic_expression(expression: str) -> Decimal:
    """安全求值基础四则表达式；输入规范表达式，返回 Decimal，非法语法/除零/超范围时抛出 ValueError。"""
    if not re.fullmatch(r"-?\d+(?:\.\d+)?(?:[+\-*/]-?\d+(?:\.\d+)?)+", expression):
        raise ValueError("unsupported calculator expression")
    tree = ast.parse(expression, mode="eval")
    binary = {
        ast.Add: operator.add,
        ast.Sub: operator.sub,
        ast.Mult: operator.mul,
        ast.Div: operator.truediv,
    }
    unary = {ast.UAdd: operator.pos, ast.USub: operator.neg}

    def visit(node: ast.AST) -> Decimal:
        """递归求值AST白名单节点；输入语法节点，返回Decimal，非法节点抛ValueError。"""
        if isinstance(node, ast.Expression):
            return visit(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            # 直接取源码字面量转 Decimal，避免长小数先经过二进制 float 丢精度。
            segment = ast.get_source_segment(expression, node)
            if segment is None:
                raise ValueError("calculator literal source unavailable")
            return Decimal(segment)
        if isinstance(node, ast.BinOp) and type(node.op) in binary:
            left, right = visit(node.left), visit(node.right)
            try:
                return binary[type(node.op)](left, right)
            except (DivisionByZero, InvalidOperation) as exc:
                raise ValueError("division by zero") from exc
        if isinstance(node, ast.UnaryOp) and type(node.op) in unary:
            return unary[type(node.op)](visit(node.operand))
        raise ValueError("unsupported calculator expression")

    with localcontext() as context:
        context.prec = 80
        value = visit(tree)
    if not value.is_finite() or abs(value) > Decimal("1e15"):
        raise ValueError("calculator result out of range")
    return value


def format_decimal_result(value: Decimal) -> str:
    """把 Decimal 结果格式化为计算器显示样式；输入有限数值，返回去掉无意义尾零的字符串。"""
    text = format(value, "f").rstrip("0").rstrip(".") if "." in format(value, "f") else format(value, "f")
    return "0" if text in {"", "-0"} else text


def _walk_ax(element: Any, *, max_depth: int = 10) -> list[Any]:
    """深度优先遍历 AX 子树；输入根元素，返回前 600 个元素，防止异常树无限展开。"""
    from ApplicationServices import AXUIElementCopyAttributeValue, kAXChildrenAttribute

    out: list[Any] = []

    def visit(item: Any, depth: int) -> None:
        """深度优先收集AX元素；输入当前元素与深度，无返回，最多收集600个并受max_depth限制。"""
        if depth > max_depth or len(out) >= 600:
            return
        out.append(item)
        try:
            error, children = AXUIElementCopyAttributeValue(item, kAXChildrenAttribute, None)
        except Exception:
            return
        if error != 0 or not children:
            return
        for child in children:
            visit(child, depth + 1)

    visit(element, 0)
    return out


def _ax_attr(element: Any, attribute: str) -> Any:
    """读取单个 AX 属性；输入元素与属性名，返回值或 None，不修改界面。"""
    from ApplicationServices import AXUIElementCopyAttributeValue

    try:
        error, value = AXUIElementCopyAttributeValue(element, attribute, None)
        return value if error == 0 else None
    except Exception:
        return None


class CalculatorAccessibilityAdapter:
    """后台控制 macOS Calculator 的结构化适配器，可注入依赖做离线测试。"""

    def __init__(
        self,
        *,
        ensure_running: Callable[[], int] | None = None,
        press_button: Callable[[str], None] | None = None,
        read_display: Callable[[], str] | None = None,
        foreground_pid: Callable[[], int | None] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        timeout_s: float = _DEFAULT_TIMEOUT_S,
        cancel_event: Event | None = None,
    ) -> None:
        """绑定真实 macOS AX 依赖或测试替身；不立即启动应用或修改界面。"""
        self._ensure_running = ensure_running or _ensure_calculator_running
        self._press_button = press_button or _press_calculator_button
        self._read_display = read_display or _read_calculator_display
        self._foreground_pid = foreground_pid or _frontmost_pid
        self.sleep = sleep
        self._clock = clock
        self.timeout_s = timeout_s
        self.cancel_event = cancel_event

    def _remaining_seconds(self, deadline: float) -> float:
        """返回距总截止时间的剩余秒数；取消或耗尽时抛错，避免 AX 流程继续按键拖住任务。"""
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise RuntimeError("calculator adapter cancelled")
        remaining = deadline - self._clock()
        if remaining <= 0:
            raise TimeoutError("calculator adapter timed out")
        return remaining

    def _press_with_retry(self, identifier: str, *, deadline: float, attempts: int = 4) -> None:
        """带短重试地按下一个 AX 控件；输入控件 ID 与截止时间，成功无返回，持续失败抛 RuntimeError。

        计算器刚被后台唤起的瞬间 AXPress 可能返回 -25204(cannotComplete) 等瞬态错误；
        每次重试前检查总截止时间，避免无限重试或吞掉真正不可用的权限错误。
        """
        last_error: RuntimeError | None = None
        for attempt in range(attempts):
            self._remaining_seconds(deadline)
            try:
                self._press_button(identifier)
                return
            except RuntimeError as exc:
                if self.cancel_event is not None and self.cancel_event.is_set():
                    raise RuntimeError("calculator adapter cancelled") from exc
                last_error = exc
                if attempt + 1 < attempts:
                    self.sleep(0.25)
        assert last_error is not None
        raise RuntimeError(f"{last_error} (after {attempts} attempts)") from last_error

    def _poll_display(
        self,
        *,
        deadline: float,
        predicate: Callable[[Decimal, bool], bool],
    ) -> tuple[str, Decimal, bool]:
        """在总截止时间内轮询当前显示值；返回最后一次原始文本、Decimal 与省略号截断标记。"""
        last_text = ""
        last_value: Decimal | None = None
        last_truncated = False
        last_error = ""
        for _ in range(12):
            self._remaining_seconds(deadline)
            try:
                last_text = str(self._read_display() or "").strip()
            except RuntimeError as exc:
                last_text = ""
                last_error = str(exc)
            if last_text:
                try:
                    value, truncated = _parse_calculator_display(last_text)
                except InvalidOperation:
                    last_error = f"calculator display was not numeric: {last_text!r}"
                else:
                    if predicate(value, truncated):
                        return last_text, value, truncated
                    last_value = value
                    last_truncated = truncated
            self.sleep(0.1)
        if last_value is not None:
            return last_text, last_value, last_truncated
        raise RuntimeError(last_error or "calculator display was not readable")

    def calculate(self, expression: str) -> dict[str, Any]:
        """按键计算表达式并校验当前显示值；输入规范表达式，返回表达式/结果/前台保持信息，异常时不宣称成功。"""
        canonical = _normalize_expression(expression)
        if not re.fullmatch(r"-?\d+(?:\.\d+)?(?:[+\-*/]-?\d+(?:\.\d+)?)+", canonical):
            raise ValueError("unsupported calculator expression")
        if len(canonical) > 64:
            raise ValueError("calculator expression is too long")
        expected = evaluate_basic_expression(canonical)
        deadline = self._clock() + max(0.1, float(self.timeout_s))
        before_pid = self._foreground_pid()
        self._remaining_seconds(deadline)
        self._ensure_running()
        self._remaining_seconds(deadline)
        self.sleep(0.25)
        self._press_with_retry("AllClear", deadline=deadline)
        # 先确认当前显示确实回到 0，防止旧结果 42 与本次结果偶然相同或按键完全无效时假成功。
        clear_text, clear_value, _clear_truncated = self._poll_display(
            deadline=deadline,
            predicate=lambda value, _truncated: value == 0,
        )
        if clear_value != 0:
            raise RuntimeError(f"calculator clear verification failed: display shows {clear_text}")
        for char in canonical + "=":
            self._remaining_seconds(deadline)
            identifier = _BUTTON_IDENTIFIERS.get(char)
            if identifier is None:
                raise ValueError(f"unsupported calculator character: {char!r}")
            self._press_with_retry(identifier, deadline=deadline)
            self.sleep(0.06)
        actual, actual_value, actual_truncated = self._poll_display(
            deadline=deadline,
            predicate=lambda value, truncated: _calculator_display_matches(value, expected, truncated=truncated),
        )
        if not _calculator_display_matches(actual_value, expected, truncated=actual_truncated):
            raise RuntimeError(
                f"calculator verification failed: expected {format_decimal_result(expected)}, display shows {actual}"
            )
        shown_result = actual.replace(",", "").strip() if actual_truncated else format_decimal_result(actual_value)
        return {
            "expression": canonical,
            "result": shown_result,
            "background_preserved": before_pid == self._foreground_pid(),
        }


def _frontmost_pid() -> int | None:
    """返回当前前台应用 PID；输入无，输出整数或 None，不改变前台。"""
    from AppKit import NSWorkspace

    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    return int(app.processIdentifier()) if app is not None else None


def _ensure_calculator_running() -> int:
    """确保 Calculator 在后台运行并返回 PID；必要时用 open -g 启动，不抢前台，失败抛 RuntimeError。"""
    from AppKit import NSRunningApplication

    def find_pid() -> int | None:
        """查找正在运行的 Calculator 进程 PID；无输入，返回整数或 None，无副作用。"""
        apps = NSRunningApplication.runningApplicationsWithBundleIdentifier_("com.apple.calculator")
        return int(apps[0].processIdentifier()) if apps else None

    pid = find_pid()
    if pid is None:
        result = subprocess.run(
            ["open", "-g", "-a", "Calculator"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3.0,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError("failed to launch Calculator in background")
        for _ in range(30):
            time.sleep(0.1)
            pid = find_pid()
            if pid is not None:
                break
    if pid is None:
        raise RuntimeError("Calculator process did not become available")
    return pid


def _calculator_ax_elements() -> list[Any]:
    """读取 Calculator 全部窗口的 AX 元素；输入无，返回元素列表，失败抛 RuntimeError。"""
    from ApplicationServices import AXUIElementCreateApplication, kAXWindowsAttribute

    pid = _ensure_calculator_running()
    app = AXUIElementCreateApplication(pid)
    windows = _ax_attr(app, kAXWindowsAttribute) or []
    elements: list[Any] = []
    for window in windows:
        elements.extend(_walk_ax(window))
    if not elements:
        raise RuntimeError("Calculator Accessibility tree is empty")
    return elements


def _press_calculator_button(identifier: str) -> None:
    """按 Calculator 的 AXIdentifier 触发按钮；输入控件 ID，无返回，只修改计算器当前计算状态。"""
    from ApplicationServices import AXUIElementPerformAction, kAXPressAction

    for element in _calculator_ax_elements():
        if str(_ax_attr(element, "AXIdentifier") or "") == identifier:
            error = AXUIElementPerformAction(element, kAXPressAction)
            if error != 0:
                raise RuntimeError(f"Calculator AXPress failed for {identifier}: {error}")
            return
    raise RuntimeError(f"Calculator button not found: {identifier}")


def _read_calculator_display() -> str:
    """读取 Calculator 当前 StandardInputView 显示值；输入无，返回字符串，不修改状态。"""
    from ApplicationServices import kAXDescriptionAttribute, kAXRoleAttribute, kAXValueAttribute

    for element in _calculator_ax_elements():
        role = str(_ax_attr(element, kAXRoleAttribute) or "")
        description = str(_ax_attr(element, kAXDescriptionAttribute) or "")
        if role == "AXStaticText" and description == "Edit field":
            return str(_ax_attr(element, kAXValueAttribute) or "")
    raise RuntimeError("Calculator display field not found")


def calculate_with_calculator(expression: str, *, cancel_event: Event | None = None) -> dict[str, Any]:
    """同步调用后台 Calculator 适配器；输入四则表达式与可选取消事件，返回结果字典，不抢前台或发送全局键鼠。"""
    return CalculatorAccessibilityAdapter(cancel_event=cancel_event).calculate(expression)
