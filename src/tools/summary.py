"""まとめのツール: アラームの自動調査・引き継ぎ/日報・繰り返しと傾向。

処理は src/cnc/analysis.py / trends.py にあり、通知プロセス（src/notifier.py）と共通。
"""

from typing import Annotated

from pydantic import Field

from src.cnc.analysis import investigate_alarms, make_shift_report
from src.cnc.models import InvestigationResult, ShiftReport, TrendResult
from src.cnc.trends import detect_trends
from src.tools.runtime import MachineArg, ToolSpec, run_cnc


def cnc_investigate_alarms(
    alarm_code: Annotated[
        str, Field(description="調べるアラームコード（例: PS0010）。空なら発生中のアラームすべて")
    ] = "",
    machine: MachineArg = None,
) -> InvestigationResult:
    """アラームの原因調査に必要な情報を 1 回でまとめて集める（自動調査）。

    使う場面: 「アラームの原因を調べて」「なぜ止まった？詳しく」「このアラームは前にも出た？」など、
    アラームについて解説だけでなく発生状況まで調べてほしいとき。

    返す内容: アラームごとの解説（guide）、発生日時と経過時間、同じコードの直近 24 時間・7 日間の
    発生回数と前回の発生日時、alarm_guide.csv で指定した関連 PMC 信号の ON / OFF、
    今と直前 10 分の主軸の様子、findings（データから分かったこと）、report（そのまま共有できる報告文）。

    使わない場面: 今のアラームの一覧だけでよいとき（cnc_read_alarms）。
    期間全体の振り返り・引き継ぎ・日報は cnc_shift_report を使う。
    """
    result, _, _ = run_cnc("cnc_investigate_alarms", lambda c: investigate_alarms(c, alarm_code), machine)
    return result


def cnc_shift_report(
    hours: Annotated[
        float, Field(gt=0, le=24 * 7, description="直近何時間を集計するか（シフトの長さ。日報なら 24）。既定は 8 時間")
    ] = 8,
    machine: MachineArg = None,
) -> ShiftReport:
    """直近の期間のアラームと主軸の稼働を集計し、引き継ぎ・日報をまとめる。

    使う場面: 「引き継ぎをまとめて」「今日の日報を作って」「このシフトで何があった？」
    「夜勤の間の様子は」など、ある期間をまとめて振り返りたいとき。

    返す内容: highlights（引き継ぎ事項）、作成時点で発生中のアラーム、アラームのコードごとの
    回数・発生時間、アラームが出ていた合計時間、主軸ごとの回転中の割合・最大回転数、
    report（そのまま共有できる本文。Markdown）。

    使わない場面: 個々のアラームの履歴を一覧で見たいとき（cnc_read_alarm_history）、
    回転数の推移を見たいとき（cnc_read_spindle_history）、今のアラームを調べるとき（cnc_investigate_alarms）。
    注意: 収集ツールの履歴（--db）が必要。
    """
    result, _, _ = run_cnc("cnc_shift_report", lambda c: make_shift_report(c, hours), machine)
    return result


def cnc_detect_trends(
    hours: Annotated[float, Field(gt=0, le=24 * 7, description="直近何時間を見るか。既定は 24 時間")] = 24,
    baseline_days: Annotated[int, Field(ge=1, le=29, description="比べる基準期間（直近の期間の前の何日間か）。既定は 7 日")] = 7,
    machine: MachineArg = None,
) -> TrendResult:
    """直近の期間を過去の基準期間と比べ、アラームの繰り返し・増加と、主軸のいつもと違う様子を見つける。

    使う場面: 「最近増えているアラームは？」「いつもと違うところはない？」「同じアラームが繰り返していない？」
    「主軸の動きがいつもと違わない？」「予兆はある？」など、傾向や変化を聞かれたとき。

    返す内容: alarms（増加 / 新規 / 繰り返し / 減少 と、直近の回数・基準期間の平均回数）、
    spindles（回転中の割合・回転中の平均回転数・最大回転数の比較と、いつもと違う点）、
    findings（見つかった傾向の文）、report（報告文）。

    使わない場面: 個々のアラームの履歴一覧（cnc_read_alarm_history）、期間の振り返り（cnc_shift_report）。
    注意: 判定は気づくきっかけで、故障の予兆と断定するものではない。収集ツールの履歴（--db）が必要。
    """
    result, _, _ = run_cnc("cnc_detect_trends", lambda c: detect_trends(c, hours, baseline_days), machine)
    return result


SUMMARY_TOOLS = [
    ToolSpec(cnc_investigate_alarms, "CNC アラーム自動調査"),
    ToolSpec(cnc_shift_report, "CNC 引き継ぎ・日報"),
    ToolSpec(cnc_detect_trends, "CNC 繰り返し・傾向の検出"),
]
