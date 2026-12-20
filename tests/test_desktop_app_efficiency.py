import pytest

from skydive_agent.actions.executor import coords_to_logical, resolve_app_name
from skydive_agent.actions.parser import parse_action_line
from skydive_agent.agent.prompts import SHARED_SYSTEM_PROMPT
from skydive_agent.config import AgentConfig


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Calculator", "Calculator"),
        ("Open macOS Calculator app", "Calculator"),
        ("请打开系统自带的计算器应用", "Calculator"),
        ("launch Visual Studio Code please", "Visual Studio Code"),
        ("打开微信", "WeChat"),
        ("  Safari  ", "Safari"),
    ],
)
def test_resolve_app_name_accepts_real_descriptive_model_arguments(raw, expected):
    """验证 open_app 的描述性参数可解析为真实应用名，避免模型因整句参数多耗一轮纠错。"""
    assert resolve_app_name(raw) == expected


@pytest.mark.parametrize(
    "ambiguous",
    [
        "不要打开微信，打开邮件",
        "不要打开微信",
        "open Mail then Calculator",
        "Code.exe",
        "微信读书",
        "企业微信",
        "网页版微信",
        "微信网页版",
        "WeChat Work",
        "WeChat Web",
        "WeChat (Work)",
        "企业微信和微信",
        "网页版微信和微信",
        "WeChat Work and WeChat",
        "微信读书和微信",
        "企业版微信",
        "微信（网页版）",
        "不打开微信",
        "我不想打开微信",
        "这次真的不打算打开微信，听懂了吗",
        "please don’t open WeChat",
        "不要在这个任务里面帮我打开微信",
    ],
)
def test_resolve_app_name_refuses_ambiguous_negated_or_filename_matches(ambiguous):
    """验证否定句、多应用、可执行文件名与微信读书不会被最长别名误猜成错误 App。"""
    assert resolve_app_name(ambiguous) == ambiguous


def test_symbol_key_plus_and_star_are_single_keys_not_empty_hotkey_chords():
    """验证 press '+' / '*' 保留为单键，不再被 chord 拆分逻辑误判为空键列表。"""
    plus = parse_action_line('press "+"')
    star = parse_action_line('press "*"')
    assert plus is not None and plus.verb == "press" and plus.args["keys"] == ["+"]
    assert star is not None and star.verb == "press" and star.args["keys"] == ["*"]


def test_shared_prompt_prefers_calculator_keyboard_and_clean_open_app_name():
    """验证快/慢模型共享规则明确要求计算器优先键盘输入，并禁止把整句描述塞给 open_app。"""
    lowered = SHARED_SYSTEM_PROMPT.lower()
    assert 'open_app "calculator"' in lowered
    assert 'type "12+30"' in lowered
    assert 'press return' in lowered
    assert "never a sentence" in lowered


def test_1680_logical_frame_is_one_to_one_for_pointer_coordinates():
    """验证 1680×1050 全尺寸帧与同尺寸逻辑屏之间坐标一一对应，不再二次缩放导致点偏。"""
    class _Frame:
        width = 1680
        height = 1050

    x, y = coords_to_logical(
        833,
        420,
        frame=_Frame(),
        bounds=(0.0, 0.0, 1680.0, 1050.0),
        coord_space="pixel",
    )
    assert (x, y) == (833.0, 420.0)


def test_agent_defaults_use_full_size_frames_and_earlier_reflection():
    """验证默认帧边长为1680且盲执行最多6步就反思，避免低质量点击跑满十几步。"""
    cfg = AgentConfig()
    assert cfg.watch_max_edge >= 1680
    assert cfg.fast_burst_max_steps <= 6
