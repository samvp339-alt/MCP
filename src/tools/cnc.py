"""CNC 読み取りツール（現在の値・履歴・PMC 信号名の参照）。

- 現在の値 : cnc_read_status / cnc_read_alarms / cnc_read_spindle_speed / cnc_read_pmc
- 履歴     : cnc_read_alarm_history / cnc_read_spindle_history（収集ツールの SQLite）
- 参照     : cnc_find_pmc_signal（data/pmc_signals.csv）

まとめ（自動調査・日報・傾向）は summary.py、新人の教育は education.py、
収集処理の呼び出しとエラー変換は runtime.py にある。

すべて読み取り専用。CNC への書き込みを行うツールはここに置かない。
結果には、アラーム解説（data/alarm_guide.csv）と PMC 信号名（data/pmc_signals.csv）を付け、
notes に回答時の補足（ダミーデータである、アラームがない など）を入れる。
"""

from datetime import timedelta
from typing import Annotated, TypeVar

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from src.cnc.models import (
    NOTE_NO_ALARM,
    NOTE_NO_GUIDE,
    PMC_MAX_ADDRESS,
    Alarm,
    AlarmHistoryResult,
    AlarmResult,
    PmcAddress,
    PmcDataType,
    PmcResult,
    PmcSignal,
    PmcSignalSearchResult,
    PmcValue,
    Spindle,
    SpindleHistoryResult,
    SpindleResult,
    StatusResult,
)
from src.cnc.reference import get_reference
from src.tools.runtime import ToolSpec, base_notes, get_collector, run_cnc, set_collector, since_iso
from src.utils.logger import get_logger

__all__ = ["CNC_TOOLS", "get_collector", "set_collector"]  # set_collector はテストから使う

logger = get_logger(__name__)

A = TypeVar("A", bound=Alarm)

PMC_MAX_COUNT = 100


# ---------------------------------------------------------------------------
# 結果の補足
# ---------------------------------------------------------------------------


def _with_guides(alarms: list[A]) -> tuple[list[A], bool]:
    """アラームに解説を付ける。解説のないものがあれば 2 つ目が True。"""
    reference = get_reference()
    missing = False
    for a in alarms:
        a.guide = reference.alarm_guide(a.code)
        missing = missing or a.guide is None
    return alarms, missing


def _alarm_notes(source: str, alarms: list[Alarm]) -> tuple[list[Alarm], list[str]]:
    alarms, missing = _with_guides(alarms)
    notes = base_notes(source)
    if not alarms:
        notes.append(NOTE_NO_ALARM)
    elif missing:
        notes.append(NOTE_NO_GUIDE)
    return alarms, notes


def _to_spindles(speeds: list[tuple[str, int]]) -> list[Spindle]:
    return [Spindle(number=i, name=name, actual_rpm=rpm) for i, (name, rpm) in enumerate(speeds, start=1)]


def _summary(alarms: list[Alarm], spindles: list[Spindle]) -> str:
    if alarms:
        items = "、".join(f"{a.code} {a.message}" for a in alarms)
        alarm_text = f"アラームが {len(alarms)} 件発生しています（{items}）。"
    else:
        alarm_text = "アラームは発生していません。"
    if spindles:
        items = "、".join(
            f"{s.name} {s.actual_rpm} min^-1（{'回転中' if s.actual_rpm else '停止'}）" for s in spindles
        )
        spindle_text = f"主軸: {items}。"
    else:
        spindle_text = "主軸の情報はありません。"
    return alarm_text + spindle_text


# ---------------------------------------------------------------------------
# 現在の値
# ---------------------------------------------------------------------------


def cnc_read_status() -> StatusResult:
    """CNC の今の状態（発生中のアラームと、各主軸の実回転数）をまとめて読み取る。

    使う場面: 「機械の状態は？」「今どうなっている？」「動いている？」「異常はない？」など、
    何を見ればよいか決まっていない漠然とした質問のとき。1 回の呼び出しで答えられる。

    返す内容: summary（そのまま回答に使える要約文）、アラーム一覧（解説付き）、主軸ごとの回転数。

    使わない場面: アラームだけ・回転数だけを聞かれたときは cnc_read_alarms /
    cnc_read_spindle_speed、過去の様子は cnc_read_alarm_history / cnc_read_spindle_history、
    PMC 信号は cnc_read_pmc を使う。
    """
    (alarms, speeds), source = run_cnc("cnc_read_status", lambda c: (c.read_alarms(), c.read_spindle_speeds()))
    alarms, notes = _alarm_notes(source, alarms)
    spindles = _to_spindles(speeds)
    return StatusResult(
        source=source,
        summary=_summary(alarms, spindles),
        alarm_count=len(alarms),
        alarms=alarms,
        spindles=spindles,
        notes=notes,
    )


def cnc_read_alarms() -> AlarmResult:
    """CNC で今発生しているアラーム（alarm・エラー・異常）の一覧を、解説付きで読み取る。

    使う場面: 「アラームが出ている」「エラーの内容は」「アラームの原因と対処は」
    「機械が止まった理由は」など、今のアラームについて聞かれたとき。

    返す内容: アラームごとの種別（PS, SV, OT など）、番号、コード（例: PS0010）、
    メッセージ、関係する軸の番号、guide（登録されていれば内容・原因・対処）。
    アラームがなければ count=0。

    使わない場面: 過去のアラーム（cnc_read_alarm_history を使う）。
    漠然と状態を聞かれたときは cnc_read_status を使う。
    """
    alarms, source = run_cnc("cnc_read_alarms", lambda c: c.read_alarms())
    alarms, notes = _alarm_notes(source, alarms)
    return AlarmResult(source=source, count=len(alarms), alarms=alarms, notes=notes)


def cnc_read_spindle_speed() -> SpindleResult:
    """CNC の各主軸（スピンドル・spindle）の今の実回転数（rpm）を読み取る。

    使う場面: 「主軸は回っているか」「スピンドルの回転数は」「rpm を知りたい」
    「S 指令どおりに回っているか」など、主軸の今の回転状態を聞かれたとき。

    返す内容: 主軸ごとの番号、名前（S1 など）、実回転数 actual_rpm
    [min^-1 = rpm]。0 なら停止している。

    使わない場面: 過去の回転数や推移（cnc_read_spindle_history を使う）。
    注意: 返すのは実際の回転数で、プログラムの指令値（S コード）ではない。
    主軸負荷・送り速度・オーバライドは未対応。
    """
    speeds, source = run_cnc("cnc_read_spindle_speed", lambda c: c.read_spindle_speeds())
    return SpindleResult(source=source, spindles=_to_spindles(speeds), notes=base_notes(source))


def _signals_for(start: PmcAddress, size: int, value: int) -> list[PmcSignal]:
    """値を読んだアドレスに登録された信号名と、ビットごとの ON / OFF。"""
    reference = get_reference()
    signals = []
    for j in range(size):  # word / long は複数バイトにまたがる
        for s in reference.signals_at(PmcAddress(start.type, start.number + j)):
            state = None
            if s.bit is not None:
                state = "ON" if (value >> (8 * j + s.bit)) & 1 else "OFF"
            signals.append(s.model_copy(update={"state": state}))
    return signals


def cnc_read_pmc(
    address: Annotated[
        str,
        Field(
            description=(
                "先頭アドレス。種別 + 番号で指定する（例: R100, X8, D0）。"
                "対応種別: G F Y X A R T K C D E。"
                "ビット指定（X8.4）は不可。ビットを知りたいときは X8 を指定する"
            )
        ),
    ],
    count: Annotated[
        int,
        Field(ge=1, le=PMC_MAX_COUNT, description=f"読み取る個数（1〜{PMC_MAX_COUNT}）。1 つだけなら省略してよい"),
    ] = 1,
    data_type: Annotated[
        PmcDataType,
        Field(description="読み取り単位。byte=1バイト（信号・ビットを見るとき）, word=2バイト, long=4バイト（数値データ）"),
    ] = PmcDataType.BYTE,
) -> PmcResult:
    """CNC の PMC（ラダー・ladder・信号 signal）のアドレスの値を、指定した個数だけ連続して読み取る。

    使う場面: PMC 信号・ラダーの状態・内部リレーやデータテーブルの値を聞かれたとき
    （例: 「X8.4 は ON か」「R100 の値は」「D0 から 10 個見せて」）。

    返す内容: アドレスごとの値と 2 進表記（bits）。信号名が登録されているアドレスでは、
    signals に信号名とビットごとの ON / OFF も入る。

    ビットの読み方: X8.4 を知りたいときは address=X8 を byte で読み、
    signals の state を見る（未登録なら bits の右から 5 桁目 = ビット 4。1 なら ON）。

    word / long の場合、アドレスは 2 / 4 ずつ進む（R100 から word で 3 個 → R100, R102, R104）。

    使わない場面: 信号名しかわからず、アドレスがわからないとき。
    その場合は先に cnc_find_pmc_signal で信号名からアドレスを調べる。アドレスを推測で決めない。
    """
    try:
        start = PmcAddress.parse(address)
    except ValueError as e:
        raise ToolError(str(e)) from e

    last = start.number + count * data_type.size - 1
    if last > PMC_MAX_ADDRESS:
        raise ToolError(f"読み取り範囲がアドレスの上限（{PMC_MAX_ADDRESS}）を超えています: {start.type}{last}")

    raw, source = run_cnc("cnc_read_pmc", lambda c: c.read_pmc(start, data_type, count))

    width = data_type.size * 8
    values = []
    for i, v in enumerate(raw):
        adr = PmcAddress(start.type, start.number + i * data_type.size)
        values.append(
            PmcValue(address=str(adr), value=v, bits=format(v, f"0{width}b"), signals=_signals_for(adr, data_type.size, v))
        )
    return PmcResult(source=source, start=str(start), data_type=data_type, values=values, notes=base_notes(source))


# ---------------------------------------------------------------------------
# 参照（CNC にはアクセスしない）
# ---------------------------------------------------------------------------


def cnc_find_pmc_signal(
    keyword: Annotated[
        str,
        Field(min_length=1, description="信号名・説明・アドレスの一部（例: 非常停止、*ESP、クーラント、X8）"),
    ],
    limit: Annotated[int, Field(ge=1, le=100, description="最大件数")] = 20,
) -> PmcSignalSearchResult:
    """PMC 信号名表から、信号名や説明でアドレスを検索する（CNC にはアクセスしない）。

    使う場面: 「非常停止の信号は ON か」「クーラントの信号はどこ？」のように、
    信号名や機能名しかわからず PMC アドレスがわからないとき。
    見つかったアドレスを cnc_read_pmc（byte）で読めば状態がわかる。

    返す内容: 該当した信号のアドレス、ビット、信号名、説明。

    注意: 信号名表（data/pmc_signals.csv）に登録された信号だけが対象。
    見つからなければアドレスを推測せず、ユーザーに確認する。
    """
    hits = get_reference().search_signals(keyword, limit)
    notes = []
    if not hits:
        notes.append(
            "該当する信号は信号名表（data/pmc_signals.csv）に登録されていません。"
            "別の言い方で検索するか、アドレスをユーザーに確認してください。"
        )
    return PmcSignalSearchResult(keyword=keyword, count=len(hits), signals=hits, notes=notes)


# ---------------------------------------------------------------------------
# 履歴（収集ツールの SQLite）
# ---------------------------------------------------------------------------


def cnc_read_alarm_history(
    hours: Annotated[int, Field(ge=1, le=24 * 30, description="何時間前から調べるか（1〜720）。既定は 24 時間")] = 24,
    limit: Annotated[int, Field(ge=1, le=200, description="最大件数（新しい順）")] = 20,
) -> AlarmHistoryResult:
    """過去に発生したアラームの履歴（発生日時・解除日時）を、解説付きで読み取る。

    使う場面: 「昨日アラームは出た？」「最近よく出るアラームは」「さっき止まったのは何のアラーム」
    「同じアラームが繰り返していないか」など、過去のアラームを聞かれたとき。

    返す内容: アラームごとのコード・メッセージ・解説、発生日時 occurred_at、
    解除日時 cleared_at（発生中なら null で active=true）。新しい順。
    interrupted=true は CNC を読めなくなったため最後に読めた時刻で区切った記録（解除されたとは限らない）、
    continued=true は読めなかった時間の前からの続き（新しい発生として数えない）。

    使わない場面: 今のアラームだけを知りたいとき（cnc_read_alarms を使う）。
    注意: 記録は収集ツールの記録間隔（既定 10 秒）ごとなので、それより短いアラームは残らないことがある。
    """
    since = since_iso(timedelta(hours=hours))
    events, source = run_cnc("cnc_read_alarm_history", lambda c: c.read_alarm_history(since, limit))
    events, missing = _with_guides(events)
    notes = base_notes(source)
    if not events:
        notes.append(f"直近 {hours} 時間にアラームの記録はありません。")
    elif missing:
        notes.append(NOTE_NO_GUIDE)
    return AlarmHistoryResult(source=source, since=since, count=len(events), events=events, notes=notes)


def cnc_read_spindle_history(
    minutes: Annotated[
        int, Field(ge=1, le=60 * 24 * 7, description="何分前から調べるか（1〜10080 = 7 日）。既定は 60 分")
    ] = 60,
    spindle: Annotated[str | None, Field(description="主軸名（例: S1）。省略するとすべての主軸")] = None,
    limit: Annotated[int, Field(ge=1, le=500, description="samples に入れる最近の記録の最大件数")] = 60,
) -> SpindleHistoryResult:
    """過去の主軸（スピンドル）回転数の記録と、期間内の統計（最小・最大・平均）を読み取る。

    使う場面: 「さっきまで回っていた？」「この 1 時間の回転数の推移は」「最高回転数は」
    「いつから止まっている？」など、主軸の過去の様子や推移を聞かれたとき。

    返す内容: stats（主軸ごとの記録件数・最小・最大・平均・期間）と、
    samples（最近の記録。古い順。件数は limit まで）。

    使わない場面: 今の回転数だけを知りたいとき（cnc_read_spindle_speed を使う）。
    期間全体の傾向は stats を使い、samples は最近の推移の確認に使う。
    """
    since = since_iso(timedelta(minutes=minutes))
    (stats, samples), source = run_cnc(
        "cnc_read_spindle_history", lambda c: c.read_spindle_history(since, spindle, limit)
    )
    notes = base_notes(source)
    if not stats:
        notes.append(
            f"直近 {minutes} 分の主軸回転数の記録がありません。"
            "収集ツールの履歴記録が有効か（--record-interval）、期間を広げて確認してください。"
        )
    elif sum(s.samples for s in stats) > len(samples):
        notes.append(f"samples は最近の {len(samples)} 件だけです。期間全体の傾向は stats を使ってください。")
    return SpindleHistoryResult(source=source, since=since, stats=stats, samples=samples, notes=notes)


# ---------------------------------------------------------------------------
# 登録情報
# ---------------------------------------------------------------------------


CNC_TOOLS = [
    ToolSpec(cnc_read_status, "CNC 状態まとめ"),
    ToolSpec(cnc_read_alarms, "CNC アラーム読み取り"),
    ToolSpec(cnc_read_spindle_speed, "CNC 主軸回転数読み取り"),
    ToolSpec(cnc_read_pmc, "CNC PMC 読み取り"),
    ToolSpec(cnc_find_pmc_signal, "PMC 信号名検索", open_world=False),
    ToolSpec(cnc_read_alarm_history, "CNC アラーム履歴"),
    ToolSpec(cnc_read_spindle_history, "CNC 主軸回転数履歴"),
]
