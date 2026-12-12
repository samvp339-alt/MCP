"""ツール選択の自動評価: 質問ごとに Claude にツールを選ばせ、期待どおりのツールが呼ばれたかを採点する。

MCP サーバのツール（説明文・引数）と INSTRUCTIONS をそのまま Claude API に渡し、
呼ばれたツールはこのプロセスの中でダミーデータ（FakeCollector）を使って実行する（CNC にも収集ツールにも接続しない）。
質問と採点基準は evals/cases.py（docs/tool_selection_eval.md と同じ番号）。

    uv run --extra eval python -m evals.tool_selection              # 全問
    uv run --extra eval python -m evals.tool_selection --only 11-18,56-64 --repeat 3
    uv run --extra eval python -m evals.tool_selection --dry-run    # API を呼ばずに質問とツールを表示

MCP サーバの起動中で .venv がロックされているときは、`uv run --no-sync --with anthropic python -m evals.tool_selection`。
Claude API の料金がかかる。認証は `ant auth login` か環境変数 ANTHROPIC_API_KEY。
結果は data/eval/ に Markdown（質問リストと同じ表）と JSON で保存する。

採点（○ / △ / ×）:
- ○: 期待するツールの組をすべて呼び、それ以外のツールを呼ばなかった（「呼ばない」が期待なら、何も呼ばなかった）
- △: 期待するツールに加えて余分なツールも呼んだ、または △ とするツール（partial）だけを呼んだ
- ×: それ以外。回答に含まれるべき語（reply）がないときも ×
- 引数が期待と違えば 1 段下げる（○→△、△→×）。ただし machine（機械の取り違え）が違えば ×
Copilot など実際のクライアントとはモデルも呼び方も違うので、目安として使い、最終的には手で確かめる。
"""

import argparse
import asyncio
import json
import sys
import unicodedata
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from evals.cases import CASES, MANUAL, SECTIONS, Case
from src.cnc.collector import FakeCollector, HttpCollector
from src.server import INSTRUCTIONS, machines_section, mcp
from src.tools import runtime

DEFAULT_MODEL = "claude-opus-5-5"
MAX_ROUNDS = 6  # 1 問でツールを呼ぶ往復の上限（超えたらそこで打ち切って採点する）
OUT_DIR = Path(__file__).resolve().parent.parent / "data" / "eval"
GRADES = ("○", "△", "×")


# ---------------------------------------------------------------------------
# 採点
# ---------------------------------------------------------------------------


@dataclass
class Call:
    name: str
    input: dict[str, Any]
    is_error: bool = False


@dataclass
class Result:
    no: int
    section: str
    question: str
    grade: str
    reason: str
    calls: list[Call] = field(default_factory=list)
    reply: str = ""
    model: str = ""
    stop_reason: str = ""
    input_tokens: int = 0  # キャッシュから読んだ分も含む
    cached_tokens: int = 0
    output_tokens: int = 0


def _norm(value: object) -> object:
    if isinstance(value, str):
        return "".join(unicodedata.normalize("NFKC", value).casefold().split())
    return value


def _arg_matches(expected: object, actual: object) -> bool:
    if callable(expected):
        try:
            return bool(expected(actual))
        except (TypeError, ValueError):  # 期待値の関数が想定外の型（None など）で失敗しても、不一致として扱う
            return False
    return _norm(expected) == _norm(actual)


def _check_args(case: Case, calls: list[Call]) -> tuple[list[str], bool]:
    """期待と違う引数の説明と、機械（machine）の取り違えがあったかを返す。呼ばれていないツールは見ない。"""
    problems: list[str] = []
    wrong_machine = False
    for tool, expected in case.args.items():
        tool_calls = [c for c in calls if c.name == tool]
        if not tool_calls:
            continue
        if any(all(_arg_matches(v, c.input.get(k)) for k, v in expected.items()) for c in tool_calls):
            continue
        last = tool_calls[-1].input
        wrong = [k for k, v in expected.items() if not _arg_matches(v, last.get(k))]
        problems.append(f"{tool} の引数 " + ", ".join(f"{k}={last.get(k)!r}" for k in wrong))
        wrong_machine = wrong_machine or "machine" in wrong
    return problems, wrong_machine


def grade(case: Case, calls: list[Call], reply: str) -> tuple[str, str]:
    """(○ / △ / ×, 理由) を返す。"""
    names = {c.name for c in calls}
    expected = frozenset().union(*case.ok)
    matched = any((names >= group) if group else not names for group in case.ok)
    extras = names - expected
    if matched and not extras:
        result, reason = 0, ""
    elif matched:
        result, reason = 1, "余分なツール: " + ", ".join(sorted(extras))
    elif names and names <= expected | case.partial and names & case.partial:
        result, reason = 1, "△ とするツール: " + ", ".join(sorted(names & case.partial))
    elif not names:
        result, reason = 2, "ツールを呼ばなかった"
    else:
        result, reason = 2, "期待と違うツール: " + ", ".join(sorted(names))

    problems, wrong_machine = _check_args(case, calls)
    if problems:
        result = 2 if wrong_machine else min(result + 1, 2)
        reason = "; ".join([r for r in (reason, *problems) if r])

    normalized_reply = unicodedata.normalize("NFKC", reply)
    missing = [w for w in case.reply if unicodedata.normalize("NFKC", w) not in normalized_reply]
    if missing:
        result = 2
        reason = "; ".join([r for r in (reason, "回答に「" + "」「".join(missing) + "」がない") if r])
    return GRADES[result], reason


# ---------------------------------------------------------------------------
# ツールの準備と実行
# ---------------------------------------------------------------------------


async def tool_definitions() -> list[dict[str, Any]]:
    """MCP サーバのツールを Claude API のツール定義にする（説明文・引数は MCP クライアントに見えるものと同じ）。"""
    return [
        {"name": t.name, "description": t.description or "", "input_schema": t.input_schema}
        for t in await mcp.list_tools()
    ]


def system_prompt(setup: str) -> str:
    """MCP サーバの INSTRUCTIONS（機械を複数登録したときは、機械の案内も）。"""
    return INSTRUCTIONS + (machines_section(["1号機", "2号機"]) if setup == "machines" else "")


def use_setup(setup: str) -> None:
    """ツールが読む収集処理を、評価の条件に合わせて差し替える。"""
    if setup == "machines":
        second = FakeCollector("2号機")
        second.alarms = []
        runtime.set_collectors({"1号機": FakeCollector("1号機"), "2号機": second})
    elif setup == "down":
        # 使われていないポートに接続させ、収集ツールが止まっているときのエラー（起動の依頼）を返させる
        runtime.set_collector(HttpCollector("http://127.0.0.1:9", timeout=1.0))
    else:
        runtime.set_collector(FakeCollector())


async def execute(name: str, arguments: dict[str, Any]) -> tuple[str, bool]:
    """ツールを実行し、(Claude に返す文字列, エラーか) を返す。"""
    try:
        result = await mcp.call_tool(name, arguments)
    except ToolError as e:
        return str(e), True
    if getattr(result, "structured_content", None) is not None:
        return json.dumps(result.structured_content, ensure_ascii=False), bool(result.is_error)
    text = "\n".join(getattr(c, "text", "") for c in result.content)
    return text, bool(result.is_error)


# ---------------------------------------------------------------------------
# Claude API
# ---------------------------------------------------------------------------


async def run_case(client: Any, case: Case, tools: list[dict[str, Any]], model: str, effort: str | None) -> Result:
    import anthropic  # 評価のときだけ使う（extra の eval）

    messages: list[dict[str, Any]] = [{"role": "user", "content": case.question}]
    calls: list[Call] = []
    result = Result(case.no, case.section, case.question, "×", "")
    extra: dict[str, Any] = {"output_config": {"effort": effort}} if effort else {}
    try:
        for _ in range(MAX_ROUNDS):
            response = await client.beta.messages.create(
                model=model,
                max_tokens=16000,
                system=system_prompt(case.setup),
                tools=tools,
                messages=messages,
                # ツール定義と INSTRUCTIONS は全問で同じなので、キャッシュして料金を抑える
                cache_control={"type": "ephemeral"},
                # 安全のための拒否があったときは、別のモデルで続ける（どのモデルが答えたかは model に残す）
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                **extra,
            )
            result.model = response.model
            result.stop_reason = str(response.stop_reason)
            usage = response.usage
            result.input_tokens += usage.input_tokens + (getattr(usage, "cache_read_input_tokens", 0) or 0) + (
                getattr(usage, "cache_creation_input_tokens", 0) or 0
            )
            result.cached_tokens += getattr(usage, "cache_read_input_tokens", 0) or 0
            result.output_tokens += response.usage.output_tokens
            texts = [b.text for b in response.content if b.type == "text"]
            if texts:
                result.reply = "\n".join(texts)
            if response.stop_reason == "refusal":
                result.reason = "モデルが回答を拒否した"
                break
            uses = [b for b in response.content if b.type == "tool_use"]
            if response.stop_reason != "tool_use" or not uses:
                break
            messages.append({"role": "assistant", "content": response.content})
            tool_results = []
            for use in uses:
                text, is_error = await execute(use.name, dict(use.input))
                calls.append(Call(use.name, dict(use.input), is_error))
                tool_results.append(
                    {"type": "tool_result", "tool_use_id": use.id, "content": text, "is_error": is_error}
                )
            messages.append({"role": "user", "content": tool_results})
        else:
            result.reason = f"{MAX_ROUNDS} 往復で終わらなかった"
    except anthropic.APIStatusError as e:
        result.reason = f"API エラー: {e.status_code} {e.message}"
        result.calls = calls
        return result
    except anthropic.APIConnectionError as e:
        result.reason = f"API に接続できません: {e}"
        result.calls = calls
        return result

    result.calls = calls
    if result.reason:  # 拒否・打ち切り
        return result
    result.grade, result.reason = grade(case, calls, result.reply)
    return result


async def run_all(cases: list[Case], model: str, effort: str | None, repeat: int, concurrency: int) -> list[Result]:
    import anthropic

    client = anthropic.AsyncAnthropic()
    tools = await tool_definitions()
    results: list[Result] = []
    sem = asyncio.Semaphore(concurrency)

    async def one(case: Case) -> Result:
        async with sem:
            r = await run_case(client, case, tools, model, effort)
            print(f"  No.{r.no:>2} {r.grade} {r.question}  {' '.join(c.name for c in r.calls) or '（呼ばない）'}",
                  file=sys.stderr)
            return r

    # 収集処理の差し替えはプロセス全体に効くので、同じ条件の質問ごとにまとめて並べて実行する
    for setup in ("single", "machines", "down"):
        group = [c for c in cases if c.setup == setup]
        if not group:
            continue
        use_setup(setup)
        print(f"[{setup}] {len(group) * repeat} 件", file=sys.stderr)
        results += await asyncio.gather(*(one(c) for c in group for _ in range(repeat)))
    runtime.set_collectors(None)
    return sorted(results, key=lambda r: r.no)


# ---------------------------------------------------------------------------
# 結果の出力
# ---------------------------------------------------------------------------


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def to_markdown(results: list[Result], model: str, effort: str | None, repeat: int) -> str:
    lines = [
        "# ツール選択の自動評価の結果",
        "",
        f"- 実行日時: {datetime.now().astimezone().isoformat(timespec='seconds')}",
        f"- モデル: {model}（effort: {effort or '既定'}）、各問 {repeat} 回",
        "- 手で確かめる項目: " + "、".join(f"No. {no}（{why}）" for no, why in MANUAL.items()),
        "",
        "## 集計",
        "",
        "| 区分 | 回数 | ○ | △ | × |",
        "|---|---|---|---|---|",
    ]
    for section in [*SECTIONS, "合計"]:
        rs = results if section == "合計" else [r for r in results if r.section == section]
        if not rs:
            continue
        c = Counter(r.grade for r in rs)
        lines.append(f"| {section} | {len(rs)} | {c['○']} | {c['△']} | {c['×']} |")
    lines += [
        "",
        "## 結果",
        "",
        "| No. | 質問 | 結果 | 実際に呼ばれたツール | メモ |",
        "|---|---|---|---|---|",
    ]
    for r in results:
        called = " → ".join(
            c.name + ("（エラー）" if c.is_error else "")
            + (f"({', '.join(f'{k}={v}' for k, v in c.input.items())})" if c.input else "")
            for c in r.calls
        ) or "（呼ばない）"
        lines.append(f"| {r.no} | {_cell(r.question)} | {r.grade} | {_cell(called)} | {_cell(r.reason)} |")
    tokens_in = sum(r.input_tokens for r in results)
    tokens_out = sum(r.output_tokens for r in results)
    cached = sum(r.cached_tokens for r in results)
    lines += ["", f"使ったトークン: 入力 {tokens_in:,}（うちキャッシュ {cached:,}）、出力 {tokens_out:,}", ""]
    return "\n".join(lines)


def parse_only(text: str) -> set[int]:
    """「1-10,56」のような指定を番号の集合にする。"""
    numbers: set[int] = set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            first, last = part.split("-", 1)
            numbers.update(range(int(first), int(last) + 1))
        else:
            numbers.add(int(part))
    return numbers


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="ツール選択の自動評価（Claude API を使う。料金がかかる）")
    p.add_argument("--model", default=DEFAULT_MODEL, help=f"使うモデル（既定: {DEFAULT_MODEL}）")
    p.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"], help="effort（省略時はモデルの既定）")
    p.add_argument("--only", help="試す番号（例: 1-10,56-64）")
    p.add_argument("--repeat", type=int, default=1, help="各問を試す回数（答えのばらつきを見る）")
    p.add_argument("--concurrency", type=int, default=4, help="同時に送る問い合わせの数")
    p.add_argument("--out", type=Path, help="結果の保存先（.md。同じ名前の .json も保存する）")
    p.add_argument("--dry-run", action="store_true", help="API を呼ばずに、試す質問とツールの一覧を表示する")
    args = p.parse_args(argv)

    cases = CASES
    if args.only:
        wanted = parse_only(args.only)
        cases = [c for c in CASES if c.no in wanted]
    if not cases:
        p.error("試す質問がありません（--only を確認してください）")

    if args.dry_run:
        tools = asyncio.run(tool_definitions())
        print(f"ツール {len(tools)} 個: " + ", ".join(t["name"] for t in tools))
        print(f"質問 {len(cases)} 問 × {args.repeat} 回（モデル: {args.model}）")
        for c in cases:
            expected = " / ".join("+".join(sorted(g)) or "（呼ばない）" for g in c.ok)
            print(f"  No.{c.no:>2} [{c.setup}] {c.question} → {expected}")
        return 0

    try:
        results = asyncio.run(run_all(cases, args.model, args.effort, args.repeat, args.concurrency))
    except TypeError as e:
        if "authentication" not in str(e):
            raise
        print("Claude API の認証情報がありません。`ant auth login` でログインするか、"
              "環境変数 ANTHROPIC_API_KEY を設定してください。", file=sys.stderr)
        return 2
    out = args.out or OUT_DIR / f"tool_selection_{datetime.now():%Y%m%d_%H%M%S}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(to_markdown(results, args.model, args.effort, args.repeat), encoding="utf-8")
    out.with_suffix(".json").write_text(
        json.dumps([asdict(r) for r in results], ensure_ascii=False, indent=2), encoding="utf-8"
    )
    c = Counter(r.grade for r in results)
    print(f"○ {c['○']} / △ {c['△']} / × {c['×']}（{len(results)} 件）。結果: {out}", file=sys.stderr)
    return 0 if c["×"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
