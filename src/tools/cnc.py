"""CNC 読み取りツール（現在の値・履歴・PMC 信号名の参照）。

- 機械の一覧: cnc_list_machines（登録されているすべての機械の様子）
- 現在の値 : cnc_read_status / cnc_read_operation / cnc_read_positions / cnc_read_alarms /
             cnc_read_spindle_speed / cnc_read_pmc
- 履歴     : cnc_read_alarm_history / cnc_read_spindle_history（収集ツールの SQLite）
- 参照     : cnc_find_pmc_signal（data/pmc_signals.csv）

まとめ（自動調査・日報・傾向）は summary.py、新人の教育は education.py、
収集処理の呼び出しとエラー変換は runtime.py にある。

すべて読み取り専用。CNC への書き込みを行うツールはここに置かない。
結果には、アラーム解説（data/alarm_guide.csv）と PMC 信号名（data/pmc_signals.csv）を付け、
notes に回答時の補足（ダミーデータである、アラームがない など）を入れる。
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Annotated

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from src.cnc.collector import CncCollector, CncError
from src.cnc.models import (
    NOTE_NO_ALARM,
    NOTE_NO_GUIDE,
    PMC_MAX_ADDRESS,
    Alarm,
    AlarmHistoryResult,
    AlarmResult,
    MachineListResult,
    MachineSummary,
    Operation,
    OperationResult,
    PmcAddress,
    PmcDataType,
    PmcResult,
    PmcSignal,
    PmcSignalSearchResult,
    PmcValue,
    PositionResult,
    Spindle,
    SpindleHistoryResult,
    SpindleResult,
    StatusResult,
    to_spindles,
)
from src.cnc.reference import get_reference
from src.tools.runtime import (
    MachineArg,
    ToolSpec,
    base_notes,
    get_collector,
    get_collectors,
    run_cnc,
    set_collector,
    set_collectors,
    since_iso,
)
from src.utils.logger import get_logger

# set_collector / set_collectors はテストから使う
__all__ = ["CNC_TOOLS", "get_collector", "set_collector", "set_collectors"]

logger = get_logger(__name__)

PMC_MAX_COUNT = 100


# ---------------------------------------------------------------------------
# 結果の補足
# ---------------------------------------------------------------------------


def _alarm_notes(source: str, alarms: list[Alarm]) -> list[str]:
    """アラームに解説を付け（その場で書き換える）、回答時の補足を返す。"""
    missing = get_reference().attach_guides(alarms)
    notes = base_notes(source)
    if not alarms:
        notes.append(NOTE_NO_ALARM)
    elif missing:
        notes.append(NOTE_NO_GUIDE)
    return notes


UNAVAILABLE_NAMES = {"program_number": "プログラム番号", "feed_rate": "送り速度", "spindle_loads": "主軸負荷"}


def _operation_notes(op: Operation | None, error: str | None = None) -> list[str]:
    """運転状態について回答時に伝える補足。"""
    if op is None:
        return [f"運転状態（モード・プログラム番号・送り・主軸負荷）を読めませんでした: {error}"] if error else []
    if op.unavailable:
        names = "、".join(UNAVAILABLE_NAMES.get(n, n) for n in op.unavailable)
        return [f"この CNC では読めない項目があります（{names}。機種・オプションによる）。null の項目は推測で答えないでください。"]
    return []


def _read_operation_or_none(collector: CncCollector) -> tuple[Operation | None, str | None]:
    """運転状態を読む。読めなくても（古い収集ツール・未対応の機種）ほかの結果は返せるよう、エラーは文字列で返す。"""
    try:
        return collector.read_operation(), None
    except CncError as e:
        return None, str(e)


def _summary(alarms: list[Alarm], spindles: list[Spindle], op: Operation | None = None) -> str:
    op_text = op.describe() if op else ""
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
    return op_text + alarm_text + spindle_text


# ---------------------------------------------------------------------------
# 現在の値
# ---------------------------------------------------------------------------


def cnc_read_status(machine: MachineArg = None) -> StatusResult:
    """1 台の CNC の今の状態（運転状態、発生中のアラーム、各主軸の実回転数）をまとめて読み取る。

    使う場面: 「機械の状態は？」「今どうなっている？」「動いている？」「異常はない？」など、
    何を見ればよいか決まっていない漠然とした質問のとき。1 回の呼び出しで答えられる。

    返す内容: summary（そのまま回答に使える要約文）、operation（運転モード・自動運転中か・プログラム番号・
    送り・主軸負荷）、アラーム一覧（解説付き）、主軸ごとの回転数。

    使わない場面: アラームだけ・回転数だけ・運転状態だけを聞かれたときは cnc_read_alarms /
    cnc_read_spindle_speed / cnc_read_operation、過去の様子は cnc_read_alarm_history / cnc_read_spindle_history、
    PMC 信号は cnc_read_pmc を使う。機械が複数あり、全体の様子やどの機械かを聞かれたときは cnc_list_machines。
    """

    def read(c: CncCollector):
        return c.read_alarms(), c.read_spindle_speeds(), *_read_operation_or_none(c)

    (alarms, speeds, op, op_error), source, name = run_cnc("cnc_read_status", read, machine)
    notes = _alarm_notes(source, alarms) + _operation_notes(op, op_error)
    spindles = to_spindles(speeds)
    return StatusResult(
        source=source,
        machine=name,
        summary=_summary(alarms, spindles, op),
        alarm_count=len(alarms),
        alarms=alarms,
        spindles=spindles,
        operation=op,
        notes=notes,
    )


def cnc_read_operation(machine: MachineArg = None) -> OperationResult:
    """CNC の運転状態（運転モード・自動運転中か・実行中のプログラム番号・実際の送り速度・主軸負荷）を読み取る。

    使う場面: 「自動運転中？」「何のプログラムを流している？」「プログラム番号は」「今のモードは」
    「送り速度は」「主軸の負荷は何 %？」「一時停止（フィードホールド）している？」「非常停止になっている？」など。

    返す内容: mode（MEM=自動運転・MDI・EDIT・JOG など）、run（STRT=自動運転中・HOLD=一時停止・STOP=停止・
    ****=リセット）、emergency（EMG=非常停止中）、program_number（O 番号）、feed_rate（実際の送り [mm/min]）、
    spindle_loads（主軸ごとの負荷 [%]）、summary（要約文）。読めない項目は null で、unavailable に名前が入る。

    使わない場面: 漠然と状態を聞かれたときは cnc_read_status（運転状態も含む）。主軸の回転数は cnc_read_spindle_speed。
    注意: プログラムの中身・送りの指令値（F コード）・オーバライドは読めない。
    """
    op, source, name = run_cnc("cnc_read_operation", lambda c: c.read_operation(), machine)
    return OperationResult(
        source=source, machine=name, operation=op, summary=op.describe(),
        notes=base_notes(source) + _operation_notes(op),
    )


def cnc_read_positions(machine: MachineArg = None) -> PositionResult:
    """CNC の各軸の今の位置（絶対座標・機械座標・相対座標・残移動量）を読み取る。

    使う場面: 「X 軸の現在位置は？」「今どこにいる？」「機械座標を見せて」「残りの移動量は？」など、軸の位置を聞かれたとき。

    返す内容: 軸ごとの名前（X, Y, Z など）、absolute（絶対座標＝ワーク座標系）、machine（機械座標）、
    relative（相対座標）、distance（残移動量）、unit（mm / inch / deg）。

    使わない場面: 運転状態やプログラム番号は cnc_read_operation。
    注意: 読んだ瞬間の値で、軸が動いている間は変わり続ける。位置の履歴は記録していない。
    """
    axes, source, name = run_cnc("cnc_read_positions", lambda c: c.read_positions(), machine)
    notes = base_notes(source)
    if not axes:
        notes.append("軸の位置を読めませんでした（軸が 0 本と返されました）。")
    return PositionResult(source=source, machine=name, axes=axes, notes=notes)


def _machine_summary(name: str, collector: CncCollector) -> MachineSummary:
    """1 台の様子を読む（読めなければ error に理由を入れる。例外は出さない）。"""
    try:
        alarms = collector.read_alarms()
        spindles = to_spindles(collector.read_spindle_speeds())
        op, _ = _read_operation_or_none(collector)
        source = collector.source  # 読んだのと同じスレッドで取得する
    except CncError as e:
        return MachineSummary(machine=name, reachable=False, error=str(e), summary="状態を読めませんでした。")
    return MachineSummary(
        machine=name,
        source=source,
        reachable=True,
        alarm_count=len(alarms),
        alarms=[a.label for a in alarms],
        spindles=spindles,
        run=op.run if op else None,
        summary=_summary(alarms, spindles, op),
    )


def cnc_list_machines() -> MachineListResult:
    """登録されているすべての機械の様子（読めるか・アラームの有無・主軸の回転）を一覧で読み取る。

    使う場面: 機械が複数あるときに「全体の様子は？」「どの機械でアラームが出ている？」「止まっている機械は？」
    「機械の一覧は？」など、機械を決めずに聞かれたとき。どの機械のことか分からない質問の最初にも使う。

    返す内容: 機械ごとの名前、読めたか（読めなければ理由）、アラームの件数と一覧、主軸の回転数、要約。

    使わない場面: 機械が決まっているときは、その機械を machine に指定して cnc_read_status などを使う。
    アラームの原因まで調べるときは cnc_investigate_alarms。
    """
    try:
        collectors = get_collectors()
    except CncError as e:  # 設定（CNC_MACHINES など）の誤り
        raise ToolError(f"機械の設定を読めません: {e}") from e
    # 止まっている機械のタイムアウト待ちが重ならないよう、機械ごとに並行して読む
    with ThreadPoolExecutor(max_workers=min(8, len(collectors))) as pool:
        machines = list(pool.map(lambda item: _machine_summary(*item), collectors.items()))

    down = [m for m in machines if not m.reachable]
    with_alarms = [m for m in machines if m.alarm_count]
    running = [m for m in machines if m.run and m.run.name == "STRT"]
    parts = [f"{len(machines)} 台中、アラームが出ているのは {len(with_alarms)} 台"]
    if with_alarms:
        parts[-1] += "（" + "、".join(f"{m.machine or '(名前なし)'}: {len(m.alarms)} 件" for m in with_alarms) + "）"
    if any(m.run for m in machines):
        parts.append(f"自動運転中は {len(running)} 台")
        if running:
            parts[-1] += f"（{'、'.join(m.machine or '(名前なし)' for m in running)}）"
    if down:
        parts.append(f"読めない機械が {len(down)} 台（{'、'.join(m.machine or '(名前なし)' for m in down)}）")
    notes = base_notes("fake") if any(m.source == "fake" for m in machines) else []
    if down:
        notes.append("読めない機械は error に理由と次にすることがあります。ユーザーに伝えてください。")
    for m in machines:
        logger.info("cnc_list_machines: %s %s", m.machine, "ok" if m.reachable else m.error)
    return MachineListResult(count=len(machines), machines=machines, summary="。".join(parts) + "。", notes=notes)


def cnc_read_alarms(machine: MachineArg = None) -> AlarmResult:
    """CNC で今発生しているアラーム（alarm・エラー・異常）の一覧を、解説付きで読み取る。

    使う場面: 「アラームが出ている」「エラーの内容は」「アラームの原因と対処は」
    「機械が止まった理由は」など、今のアラームについて聞かれたとき。

    返す内容: アラームごとの種別（PS, SV, OT など）、番号、コード（例: PS0010）、
    メッセージ、関係する軸の番号、guide（登録されていれば内容・原因・対処）。
    アラームがなければ count=0。

    使わない場面: 過去のアラーム（cnc_read_alarm_history を使う）。
    漠然と状態を聞かれたときは cnc_read_status を使う。
    """
    alarms, source, name = run_cnc("cnc_read_alarms", lambda c: c.read_alarms(), machine)
    notes = _alarm_notes(source, alarms)
    return AlarmResult(source=source, machine=name, count=len(alarms), alarms=alarms, notes=notes)


def cnc_read_spindle_speed(machine: MachineArg = None) -> SpindleResult:
    """CNC の各主軸（スピンドル・spindle）の今の実回転数（rpm）を読み取る。

    使う場面: 「主軸は回っているか」「スピンドルの回転数は」「rpm を知りたい」
    「S 指令どおりに回っているか」など、主軸の今の回転状態を聞かれたとき。

    返す内容: 主軸ごとの番号、名前（S1 など）、実回転数 actual_rpm
    [min^-1 = rpm]。0 なら停止している。

    使わない場面: 過去の回転数や推移（cnc_read_spindle_history を使う）。主軸負荷は cnc_read_operation。
    注意: 返すのは実際の回転数で、プログラムの指令値（S コード）ではない。オーバライドは未対応。
    """
    speeds, source, name = run_cnc("cnc_read_spindle_speed", lambda c: c.read_spindle_speeds(), machine)
    return SpindleResult(source=source, machine=name, spindles=to_spindles(speeds), notes=base_notes(source))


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
    machine: MachineArg = None,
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

    raw, source, name = run_cnc("cnc_read_pmc", lambda c: c.read_pmc(start, data_type, count), machine)

    width = data_type.size * 8
    values = []
    for i, v in enumerate(raw):
        adr = PmcAddress(start.type, start.number + i * data_type.size)
        values.append(
            PmcValue(address=str(adr), value=v, bits=format(v, f"0{width}b"), signals=_signals_for(adr, data_type.size, v))
        )
    return PmcResult(source=source, machine=name, start=str(start), data_type=data_type, values=values, notes=base_notes(source))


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
    machine: MachineArg = None,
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
    events, source, name = run_cnc("cnc_read_alarm_history", lambda c: c.read_alarm_history(since, limit), machine)
    missing = get_reference().attach_guides(events)
    notes = base_notes(source)
    if not events:
        notes.append(f"直近 {hours} 時間にアラームの記録はありません。")
    elif missing:
        notes.append(NOTE_NO_GUIDE)
    return AlarmHistoryResult(source=source, machine=name, since=since, count=len(events), events=events, notes=notes)


def cnc_read_spindle_history(
    minutes: Annotated[
        int, Field(ge=1, le=60 * 24 * 7, description="何分前から調べるか（1〜10080 = 7 日）。既定は 60 分")
    ] = 60,
    spindle: Annotated[str | None, Field(description="主軸名（例: S1）。省略するとすべての主軸")] = None,
    limit: Annotated[int, Field(ge=1, le=500, description="samples に入れる最近の記録の最大件数")] = 60,
    machine: MachineArg = None,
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
    (stats, samples), source, name = run_cnc(
        "cnc_read_spindle_history", lambda c: c.read_spindle_history(since, spindle, limit), machine
    )
    notes = base_notes(source)
    if not stats:
        notes.append(
            f"直近 {minutes} 分の主軸回転数の記録がありません。"
            "収集ツールの履歴記録が有効か（--record-interval）、期間を広げて確認してください。"
        )
    elif sum(s.samples for s in stats) > len(samples):
        notes.append(f"samples は最近の {len(samples)} 件だけです。期間全体の傾向は stats を使ってください。")
    return SpindleHistoryResult(source=source, machine=name, since=since, stats=stats, samples=samples, notes=notes)


# ---------------------------------------------------------------------------
# 登録情報
# ---------------------------------------------------------------------------


CNC_TOOLS = [
    ToolSpec(cnc_list_machines, "CNC 機械の一覧と様子"),
    ToolSpec(cnc_read_status, "CNC 状態まとめ"),
    ToolSpec(cnc_read_operation, "CNC 運転状態読み取り"),
    ToolSpec(cnc_read_positions, "CNC 現在位置読み取り"),
    ToolSpec(cnc_read_alarms, "CNC アラーム読み取り"),
    ToolSpec(cnc_read_spindle_speed, "CNC 主軸回転数読み取り"),
    ToolSpec(cnc_read_pmc, "CNC PMC 読み取り"),
    ToolSpec(cnc_find_pmc_signal, "PMC 信号名検索", open_world=False),
    ToolSpec(cnc_read_alarm_history, "CNC アラーム履歴"),
    ToolSpec(cnc_read_spindle_history, "CNC 主軸回転数履歴"),
]
