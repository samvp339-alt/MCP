"""ツール・Prompt の登録内容と、LLM がツールを選ぶための説明のテスト。"""

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from src.server import INSTRUCTIONS, mcp
from src.tools import ALL_TOOLS

EXPECTED_TOOLS = {
    "cnc_list_machines": "CNC 機械の一覧と様子",
    "cnc_read_status": "CNC 状態まとめ",
    "cnc_read_operation": "CNC 運転状態読み取り",
    "cnc_read_positions": "CNC 現在位置読み取り",
    "cnc_read_alarms": "CNC アラーム読み取り",
    "cnc_read_spindle_speed": "CNC 主軸回転数読み取り",
    "cnc_read_pmc": "CNC PMC 読み取り",
    "cnc_find_pmc_signal": "PMC 信号名検索",
    "cnc_read_alarm_history": "CNC アラーム履歴",
    "cnc_read_spindle_history": "CNC 主軸回転数履歴",
    "cnc_investigate_alarms": "CNC アラーム自動調査",
    "cnc_shift_report": "CNC 引き継ぎ・日報",
    "cnc_detect_trends": "CNC 繰り返し・傾向の検出",
    "cnc_explain_alarm": "アラームの新人向け説明",
    "cnc_training_quiz": "アラームのクイズ",
}

EXPECTED_PROMPTS = {
    "check_machine_status": "機械の状態確認",
    "investigate_alarms": "アラームの原因調査",
    "check_pmc_signal": "PMC 信号の状態確認",
    "make_shift_report": "引き継ぎ・日報の作成",
    "check_trends": "傾向の確認",
    "training_quiz": "新人向けアラームクイズ",
}


async def test_tools_registered_with_titles():
    tools = {t.name: t for t in await mcp.list_tools()}
    assert set(tools) == set(EXPECTED_TOOLS)
    for name, title in EXPECTED_TOOLS.items():
        assert tools[name].title == title
        assert tools[name].annotations.read_only_hint is True
        assert tools[name].annotations.destructive_hint is False
    # 信号名検索は CNC にアクセスしない
    assert tools["cnc_find_pmc_signal"].annotations.open_world_hint is False
    assert tools["cnc_explain_alarm"].annotations.open_world_hint is False
    assert tools["cnc_read_alarms"].annotations.open_world_hint is True


async def test_prompts_registered():
    prompts = {p.name: p for p in await mcp.list_prompts()}
    assert {n: p.title for n, p in prompts.items()} == EXPECTED_PROMPTS
    assert await mcp.list_resources() == []


async def test_descriptions_explain_when_to_use():
    tools = {t.name: t for t in await mcp.list_tools()}
    for name, tool in tools.items():
        assert "使う場面" in tool.description, name
        assert "使わない場面" in tool.description or "注意" in tool.description, name
        # 引数にはすべて説明がある
        for arg, prop in tool.input_schema.get("properties", {}).items():
            assert prop.get("description"), f"{name}.{arg}"


def test_instructions_mention_every_tool():
    for spec in ALL_TOOLS:
        assert spec.fn.__name__ in INSTRUCTIONS
    assert "fake" in INSTRUCTIONS  # ダミーデータの扱い
    assert "notes" in INSTRUCTIONS
    assert "できないこと" in INSTRUCTIONS


async def test_prompt_steps_use_existing_tools():
    tool_names = {t.name for t in await mcp.list_tools()}
    for name in EXPECTED_PROMPTS:
        args = {"signal": "非常停止"} if name == "check_pmc_signal" else {}
        result = await mcp.get_prompt(name, args)
        text = result.messages[0].content.text
        used = {t for t in tool_names if t in text}
        assert used, name  # 少なくとも 1 つのツールを指示している
        assert "notes" in text


async def test_investigate_alarms_prompt_with_code():
    result = await mcp.get_prompt("investigate_alarms", {"alarm_code": "PS0010"})
    assert "アラーム PS0010" in result.messages[0].content.text


async def test_bit_address_error_explains_how_to_read_bit():
    # 入力チェックで止まるので収集処理は呼ばれない
    with pytest.raises(ToolError, match=r"address=X8 を byte で読み.*右から 5 桁目"):
        await mcp.call_tool("cnc_read_pmc", {"address": "X8.4"})
