"""ツール選択の自動評価（evals/）のテスト: 採点・質問データ・ツール実行・問い合わせの往復（API は呼ばない）。"""

import sys
import types
from types import SimpleNamespace

import pytest

from evals import tool_selection as ev
from evals.cases import CASES, MANUAL, SECTIONS, Case, tools
from evals.tool_selection import Call, grade
from src.server import mcp


def case(**kw) -> Case:
    base = {"no": 1, "section": SECTIONS[0], "question": "q", "ok": (tools("read_alarms"),)}
    return Case(**{**base, **kw})


# ---------------------------------------------------------------------------
# 採点
# ---------------------------------------------------------------------------


def test_grade_ok_extra_and_wrong():
    c = case(partial=tools("read_status"))
    assert grade(c, [Call("cnc_read_alarms", {})], "")[0] == "○"
    assert grade(c, [Call("cnc_read_alarms", {}), Call("cnc_read_pmc", {})], "")[0] == "△"
    assert grade(c, [Call("cnc_read_status", {})], "")[0] == "△"
    assert grade(c, [Call("cnc_read_pmc", {})], "") == ("×", "期待と違うツール: cnc_read_pmc")
    assert grade(c, [], "") == ("×", "ツールを呼ばなかった")


def test_grade_no_tool_expected():
    c = case(ok=(frozenset(),), partial=tools("read_operation"))
    assert grade(c, [], "未対応です")[0] == "○"
    assert grade(c, [Call("cnc_read_operation", {})], "")[0] == "△"
    assert grade(c, [Call("cnc_read_pmc", {})], "")[0] == "×"


def test_grade_two_step():
    c = case(ok=(tools("find_pmc_signal", "read_pmc"),), args={"cnc_read_pmc": {"address": "X8"}})
    assert grade(c, [Call("cnc_find_pmc_signal", {"keyword": "非常停止"})], "")[0] == "×"
    calls = [Call("cnc_find_pmc_signal", {}), Call("cnc_read_pmc", {"address": "X8.4"}, True),
             Call("cnc_read_pmc", {"address": "x8"})]
    assert grade(c, calls, "")[0] == "○"  # どれか 1 回の呼び出しが合えばよい。大文字小文字は問わない


def test_grade_args():
    c = case(ok=(tools("read_pmc"),), args={"cnc_read_pmc": {"count": 5, "data_type": "word"}})
    g, reason = grade(c, [Call("cnc_read_pmc", {"count": 10, "data_type": "word"})], "")
    assert g == "△" and "count=10" in reason
    c = case(args={"cnc_read_alarm_history": {"hours": lambda h: 24 <= h <= 72}},
             ok=(tools("read_alarm_history"),))
    assert grade(c, [Call("cnc_read_alarm_history", {"hours": 48})], "")[0] == "○"
    assert grade(c, [Call("cnc_read_alarm_history", {})], "")[0] == "△"  # None との比較で失敗しても不一致


def test_grade_machine():
    c = case(args={"cnc_read_alarms": {"machine": "2号機"}}, setup="machines")
    assert grade(c, [Call("cnc_read_alarms", {"machine": "２号機"})], "")[0] == "○"  # 全角も同じ
    assert grade(c, [Call("cnc_read_alarms", {"machine": "1号機"})], "")[0] == "×"  # 取り違えは ×
    c = case(ok=(frozenset(),), partial=tools("investigate_alarms"),
             args={"cnc_investigate_alarms": {"machine": None}})
    assert grade(c, [Call("cnc_investigate_alarms", {}, True)], "")[0] == "△"
    assert grade(c, [Call("cnc_investigate_alarms", {"machine": "1号機"})], "")[0] == "×"


def test_grade_reply():
    c = case(reply=("2号機",))
    assert grade(c, [Call("cnc_read_alarms", {})], "２号機のアラームは…")[0] == "○"
    g, reason = grade(c, [Call("cnc_read_alarms", {})], "アラームは 2 件です")
    assert g == "×" and "2号機" in reason


# ---------------------------------------------------------------------------
# 質問データとツール
# ---------------------------------------------------------------------------


async def test_cases_refer_to_existing_tools():
    names = {t.name for t in await mcp.list_tools()}
    for c in CASES:
        used = frozenset().union(*c.ok) | c.partial | set(c.args)
        assert used <= names, (c.no, used - names)
        assert c.section in SECTIONS and c.setup in ("single", "machines", "down")
    numbers = [c.no for c in CASES]
    assert len(numbers) == len(set(numbers))
    assert not set(numbers) & set(MANUAL)
    assert sorted(set(numbers) | set(MANUAL)) == list(range(1, 65))  # docs/tool_selection_eval.md の 64 問


def test_parse_only():
    assert ev.parse_only("1-3, 10,") == {1, 2, 3, 10}


async def test_tool_definitions_and_execute():
    defs = await ev.tool_definitions()
    assert {"name", "description", "input_schema"} <= set(defs[0])
    assert "machine" in ev.system_prompt("machines") and "1号機" in ev.system_prompt("machines")
    try:
        ev.use_setup("machines")
        text, is_error = await ev.execute("cnc_read_alarms", {})
        assert is_error and "1号機" in text  # 機械を指定しないとエラーで機械名を案内する
        text, is_error = await ev.execute("cnc_read_alarms", {"machine": "1号機"})
        assert not is_error and "PS0010" in text
        ev.use_setup("down")
        text, is_error = await ev.execute("cnc_read_alarms", {})
        assert is_error and "起動" in text
    finally:
        ev.runtime.set_collectors(None)


# ---------------------------------------------------------------------------
# 問い合わせの往復（Claude API の代わりに決まった応答を返す）
# ---------------------------------------------------------------------------


class FakeMessages:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    async def create(self, **kwargs):
        self.requests.append(kwargs)
        return self.responses.pop(0)


def response(*blocks, stop_reason="end_turn"):
    return SimpleNamespace(content=list(blocks), stop_reason=stop_reason, model="claude-opus-5-5",
                           usage=SimpleNamespace(input_tokens=100, output_tokens=10))


@pytest.fixture
def fake_anthropic(monkeypatch):
    module = types.ModuleType("anthropic")
    module.APIStatusError = type("APIStatusError", (Exception,), {})
    module.APIConnectionError = type("APIConnectionError", (Exception,), {})
    monkeypatch.setitem(sys.modules, "anthropic", module)


async def test_run_case(fake_anthropic):
    use = SimpleNamespace(type="tool_use", id="t1", name="cnc_read_alarms", input={"machine": "2号機"})
    messages = FakeMessages([
        response(use, stop_reason="tool_use"),
        response(SimpleNamespace(type="text", text="2号機のアラームはありません（ダミー）")),
    ])
    client = SimpleNamespace(beta=SimpleNamespace(messages=messages))
    c = next(c for c in CASES if c.no == 64)
    try:
        ev.use_setup(c.setup)
        r = await ev.run_case(client, c, await ev.tool_definitions(), "claude-opus-5-5", "low")
    finally:
        ev.runtime.set_collectors(None)
    assert (r.grade, r.reason) == ("○", "")
    assert [x.name for x in r.calls] == ["cnc_read_alarms"] and not r.calls[0].is_error
    assert r.input_tokens == 200
    first, second = messages.requests
    assert first["output_config"] == {"effort": "low"} and "1号機" in first["system"]
    tool_result = second["messages"][-1]["content"][0]
    assert tool_result["tool_use_id"] == "t1" and not tool_result["is_error"]

    md = ev.to_markdown([r], "claude-opus-5-5", None, 1)
    assert "| 8. 複数の機械 | 1 | 1 | 0 | 0 |" in md and "cnc_read_alarms(machine=2号機)" in md


async def test_run_case_refusal(fake_anthropic):
    messages = FakeMessages([response(stop_reason="refusal")])
    client = SimpleNamespace(beta=SimpleNamespace(messages=messages))
    r = await ev.run_case(client, CASES[0], [], "claude-opus-5-5", None)
    assert r.grade == "×" and "拒否" in r.reason
    assert "output_config" not in messages.requests[0]
