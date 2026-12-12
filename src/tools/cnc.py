"""CNC 読み取りツール。

- 現在の値 : cnc_read_status / cnc_read_alarms / cnc_read_spindle_speed / cnc_read_pmc
- 履歴     : cnc_read_alarm_history / cnc_read_spindle_history（収集ツールの SQLite）
- 参照     : cnc_find_pmc_signal（data/pmc_signals.csv）
- まとめ   : cnc_investigate_alarms（アラームの自動調査）/ cnc_shift_report（引き継ぎ・日報）/
             cnc_detect_trends（繰り返しと傾向）
             処理は src/cnc/analysis.py / trends.py（通知プロセス src/notifier.py と共通）
- 教育     : cnc_explain_alarm（新人向けの説明）/ cnc_training_quiz（アラームのクイズ）
             処理は src/cnc/training.py

すべて読み取り専用。CNC への書き込みを行うツールはここに置かない。
ツール関数は同期関数で、SDK がワーカースレッドで実行する。
FOCAS のハンドルはスレッド間で共有できないため、ロックで呼び出しを直列化する。

結果には、アラーム解説（data/alarm_guide.csv）と PMC 信号名（data/pmc_signals.csv）を付け、
notes に回答時の補足（ダミーデータである、アラームがない など）を入れる。
"""

import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated, Any, TypeVar

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from config.settings import settings
from src.cnc.analysis import investigate_alarms, make_shift_report
from src.cnc.collector import CncCollector, CncError, create_collector
from src.cnc.training import explain_alarm, make_quiz
from src.cnc.trends import detect_trends
from src.cnc.models import (
    NOTE_FAKE,
    NOTE_NO_ALARM,
    NOTE_NO_GUIDE,
    PMC_MAX_ADDRESS,
    Alarm,
    AlarmHistoryResult,
    AlarmResult,
    ExplainResult,
    InvestigationResult,
    PmcAddress,
    PmcDataType,
    PmcResult,
    PmcSignal,
    PmcSignalSearchResult,
    PmcValue,
    QuizResult,
    ShiftReport,
    Spindle,
    SpindleHistoryResult,
    SpindleResult,
    StatusResult,
    TrendResult,
)
from src.cnc.reference import get_reference
from src.utils.logger import get_logger

logger = get_logger(__name__)

T = TypeVar("T")
A = TypeVar("A", bound=Alarm)

PMC_MAX_COUNT = 100


_lock = threading.Lock()
_collector: CncCollector | None = None


def get_collector() -> CncCollector:
    """収集処理を返す（初回呼び出し時に生成）。"""
    global _collector
    if _collector is None:
        _collector = create_collector()
        logger.info("CNC collector: %s (%s)", type(_collector).__name__, settings.collector_url)
    return _collector


def set_collector(collector: CncCollector | None) -> None:
    """収集処理を差し替える（テスト用）。None で次回呼び出し時に再生成。"""
    global _collector
    _collector = collector


def _run(name: str, fn: Callable[[CncCollector], T]) -> tuple[T, str]:
    """排他制御付きで収集処理を呼び、(結果, 取得元) を返す。CncError は ToolError に変換する。"""
    with _lock:
        try:
            collector = get_collector()
            result = fn(collector)
            source = collector.source  # ロック内で読む（HttpCollector は応答ごとに更新されるため）
        except CncError as e:
            logger.warning("%s failed: %s", name, e)
            raise ToolError(f"CNC からの読み取りに失敗しました: {e}") from e
    logger.info("%s ok (source=%s)", name, source)
    return result, source


# ---------------------------------------------------------------------------
# 結果の補足
# ---------------------------------------------------------------------------


def _base_notes(source: str) -> list[str]:
    return [NOTE_FAKE] if source == "fake" else []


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
    notes = _base_notes(source)
    if not alarms:
        notes.append(NOTE_NO_ALARM)
    elif missing:
        notes.append(NOTE_NO_GUIDE)
    return alarms, notes


def _to_spindles(speeds: list[tuple[str, int]]) -> list[Spindle]:
    return [Spindle(number=i, name=name, actual_rpm=rpm) for i, (name, rpm) in enumerate(speeds, start=1)]


def _since(delta: timedelta) -> str:
    return (datetime.now().astimezone() - delta).isoformat(timespec="seconds")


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
    (alarms, speeds), source = _run("cnc_read_status", lambda c: (c.read_alarms(), c.read_spindle_speeds()))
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
    alarms, source = _run("cnc_read_alarms", lambda c: c.read_alarms())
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
    speeds, source = _run("cnc_read_spindle_speed", lambda c: c.read_spindle_speeds())
    return SpindleResult(source=source, spindles=_to_spindles(speeds), notes=_base_notes(source))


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

    raw, source = _run("cnc_read_pmc", lambda c: c.read_pmc(start, data_type, count))

    width = data_type.size * 8
    values = []
    for i, v in enumerate(raw):
        adr = PmcAddress(start.type, start.number + i * data_type.size)
        values.append(
            PmcValue(address=str(adr), value=v, bits=format(v, f"0{width}b"), signals=_signals_for(adr, data_type.size, v))
        )
    return PmcResult(source=source, start=str(start), data_type=data_type, values=values, notes=_base_notes(source))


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
    since = _since(timedelta(hours=hours))
    events, source = _run("cnc_read_alarm_history", lambda c: c.read_alarm_history(since, limit))
    events, missing = _with_guides(events)
    notes = _base_notes(source)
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
    since = _since(timedelta(minutes=minutes))
    (stats, samples), source = _run(
        "cnc_read_spindle_history", lambda c: c.read_spindle_history(since, spindle, limit)
    )
    notes = _base_notes(source)
    if not stats:
        notes.append(
            f"直近 {minutes} 分の主軸回転数の記録がありません。"
            "収集ツールの履歴記録が有効か（--record-interval）、期間を広げて確認してください。"
        )
    elif sum(s.samples for s in stats) > len(samples):
        notes.append(f"samples は最近の {len(samples)} 件だけです。期間全体の傾向は stats を使ってください。")
    return SpindleHistoryResult(source=source, since=since, stats=stats, samples=samples, notes=notes)


# ---------------------------------------------------------------------------
# まとめ（今の値 + 履歴 + 参照データ）
# ---------------------------------------------------------------------------


def cnc_investigate_alarms(
    alarm_code: Annotated[
        str, Field(description="調べるアラームコード（例: PS0010）。空なら発生中のアラームすべて")
    ] = "",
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
    result, _ = _run("cnc_investigate_alarms", lambda c: investigate_alarms(c, alarm_code))
    return result


def cnc_shift_report(
    hours: Annotated[
        float, Field(gt=0, le=24 * 7, description="直近何時間を集計するか（シフトの長さ。日報なら 24）。既定は 8 時間")
    ] = 8,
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
    result, _ = _run("cnc_shift_report", lambda c: make_shift_report(c, hours))
    return result


def cnc_detect_trends(
    hours: Annotated[float, Field(gt=0, le=24 * 7, description="直近何時間を見るか。既定は 24 時間")] = 24,
    baseline_days: Annotated[int, Field(ge=1, le=29, description="比べる基準期間（直近の期間の前の何日間か）。既定は 7 日")] = 7,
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
    result, _ = _run("cnc_detect_trends", lambda c: detect_trends(c, hours, baseline_days))
    return result


# ---------------------------------------------------------------------------
# 新人の教育
# ---------------------------------------------------------------------------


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
) -> QuizResult:
    """新人の学習用に、アラームの原因・対処を問う選択式のクイズを作る。

    使う場面: 「アラームのクイズを出して」「新人の勉強用に問題を作って」「よく出るアラームを覚えたい」など。

    返す内容: questions（問題文・選択肢・正解の番号 answer・解説）。この機械で最近よく出たアラームを優先して出題する。
    出し方: 1 問ずつ問題文と選択肢だけを見せ、ユーザーが答えてから answer と explanation で正誤と解説を伝える。
    answer を先に見せない。

    使わない場面: アラームの説明だけでよいとき（cnc_explain_alarm）。
    注意: 問題は alarm_guide.csv に登録された内容から作る。収集ツールが止まっていても、履歴なしで作れる。
    """
    since = _since(timedelta(days=days))
    notes: list[str] = []
    frequent: list[str] = []
    source = None
    with _lock:
        try:
            collector = get_collector()
            events = collector.read_alarm_history(since, 1000)
            source = collector.source
        except CncError as e:
            events = []
            notes.append(f"履歴を読めないため、よく出るアラームを優先せずに出題しました: {e}")
    counts: dict[str, int] = {}
    for e in events:
        if not e.continued:
            counts[e.code] = counts.get(e.code, 0) + 1
    frequent = sorted(counts, key=lambda c: (-counts[c], c))
    questions, quiz_notes = make_quiz(get_reference().alarm_guides(), frequent, count, seed)
    if source == "fake":
        notes.insert(0, NOTE_FAKE)
    return QuizResult(
        source=source, count=len(questions), frequent_codes=frequent, questions=questions, notes=notes + quiz_notes
    )


# ---------------------------------------------------------------------------
# 登録情報
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ToolSpec:
    """登録するツールと、クライアントの画面に出す表示名。"""

    fn: Callable[..., Any]
    title: str
    open_world: bool = True  # CNC（外部機器）にアクセスするか


CNC_TOOLS = [
    ToolSpec(cnc_read_status, "CNC 状態まとめ"),
    ToolSpec(cnc_read_alarms, "CNC アラーム読み取り"),
    ToolSpec(cnc_read_spindle_speed, "CNC 主軸回転数読み取り"),
    ToolSpec(cnc_read_pmc, "CNC PMC 読み取り"),
    ToolSpec(cnc_find_pmc_signal, "PMC 信号名検索", open_world=False),
    ToolSpec(cnc_read_alarm_history, "CNC アラーム履歴"),
    ToolSpec(cnc_read_spindle_history, "CNC 主軸回転数履歴"),
    ToolSpec(cnc_investigate_alarms, "CNC アラーム自動調査"),
    ToolSpec(cnc_shift_report, "CNC 引き継ぎ・日報"),
    ToolSpec(cnc_detect_trends, "CNC 繰り返し・傾向の検出"),
    ToolSpec(cnc_explain_alarm, "アラームの新人向け説明", open_world=False),
    ToolSpec(cnc_training_quiz, "アラームのクイズ"),
]
