"""新人の教育のツール: アラームの新人向け説明・アラームのクイズ。

処理は src/cnc/training.py。説明とクイズの中身は CSV に書かれた内容だけを使う。
"""

from datetime import timedelta
from typing import Annotated

from pydantic import Field

from src.cnc.collector import CncError
from src.cnc.models import ExplainResult, QuizResult
from src.cnc.reference import get_reference
from src.cnc.training import explain_alarm, make_quiz
from src.tools.runtime import ToolSpec, base_notes, get_collector, get_collectors, since_iso


def cnc_explain_alarm(
    alarm_code: Annotated[str, Field(min_length=1, description="説明するアラームコード（例: PS0010）")],
) -> ExplainResult:
    """アラームを新人向けにわかりやすく説明する（CNC にはアクセスしない）。

    使う場面: 「PS0010 ってどういう意味？」「新人に SV0401 を説明して」「このアラームが出たら何に気をつける？」
    「誰に連絡すればいい？」など、アラームの意味・確認手順・注意を知りたいとき。今出ていなくてもよい。

    返す内容: 種別（PS, SV など）の説明、内容、主な原因、現場での確認手順、対処、安全上の注意、
    自分で対応せず連絡する条件、text（新人向けの説明文。Markdown）。

    使わない場面: 今出ているアラームの一覧（cnc_read_alarms）、発生状況まで調べたいとき（cnc_investigate_alarms）。
    注意: 内容は alarm_guide.csv / alarm_types.csv に登録された範囲だけ。登録がなければ推測で補わない。
    """
    return explain_alarm(alarm_code)


def cnc_training_quiz(
    count: Annotated[int, Field(ge=1, le=20, description="問題数")] = 5,
    days: Annotated[int, Field(ge=1, le=30, description="よく出たアラームを調べる期間 [日]")] = 30,
    seed: Annotated[int | None, Field(description="同じ問題を作り直すときの乱数の種。省略すると毎回変わる")] = None,
    machine: Annotated[
        str | None, Field(description="よく出たアラームを調べる機械名（例: 1号機）。省略するとすべての機械を合わせて数える")
    ] = None,
) -> QuizResult:
    """新人の学習用に、アラームの原因・対処を問う選択式のクイズを作る。

    使う場面: 「アラームのクイズを出して」「新人の勉強用に問題を作って」「よく出るアラームを覚えたい」など。

    返す内容: questions（問題文・選択肢・正解の番号 answer・解説）。この機械で最近よく出たアラームを優先して出題する。
    出し方: 1 問ずつ問題文と選択肢だけを見せ、ユーザーが答えてから answer と explanation で正誤と解説を伝える。
    answer を先に見せない。

    使わない場面: アラームの説明だけでよいとき（cnc_explain_alarm）。
    注意: 問題は alarm_guide.csv に登録された内容から作る。収集ツールが止まっていても、履歴なしで作れる。
    """
    since = since_iso(timedelta(days=days))
    notes: list[str] = []
    source = None
    totals: dict[str, int] = {}
    try:
        collectors = [get_collector(machine)] if machine else list(get_collectors().values())
    except CncError as e:  # 設定（CNC_MACHINES など）の誤り
        collectors = []
        notes.append(f"機械の設定を読めないため、よく出るアラームを優先せずに出題しました: {e}")
    for collector in collectors:
        try:
            counts = collector.read_alarm_counts(since)
            source = collector.source
        except CncError as e:
            notes.append(f"履歴を読めないため、よく出るアラームを優先せずに出題しました: {e}")
            continue
        for c in counts:
            totals[c.code] = totals.get(c.code, 0) + c.count
    frequent = sorted(totals, key=lambda code: (-totals[code], code))  # 回数の多い順
    questions, quiz_notes = make_quiz(get_reference().alarm_guides(), frequent, count, seed)
    notes = base_notes(source) + notes
    return QuizResult(
        source=source, count=len(questions), frequent_codes=frequent, questions=questions, notes=notes + quiz_notes
    )


EDUCATION_TOOLS = [
    ToolSpec(cnc_explain_alarm, "アラームの新人向け説明", open_world=False),
    ToolSpec(cnc_training_quiz, "アラームのクイズ"),
]
