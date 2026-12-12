"""アラームの自動調査と、引き継ぎ・日報の集計。

LLM は使わず、収集ツールのデータ（今の値・履歴）と参照データ（CSV）だけを決まった手順でまとめる。
そのため、工場の外にデータを出さなくても動く（通知プロセス src/notifier.py が使う）。
MCP ツール（cnc_investigate_alarms / cnc_shift_report）からも同じ処理を呼ぶ。

収集処理（CncCollector）を直接受け取る。排他制御は呼び出し側で行う。
findings / highlights には、データから言えること（回数・時間・状態）だけを書き、原因の推測は書かない。
"""

from __future__ import annotations

from datetime import datetime, timedelta

from src.cnc.collector import CncCollector, CncError
from src.cnc.common import (
    DISCLAIMER,
    HISTORY_LIMIT,
    REPEAT_THRESHOLD,
    fmt_duration,
    fmt_time,
    iso,
    normalize_code,
    now_local,
    parse_ts,
)
from src.cnc.models import (
    NOTE_FAKE,
    NOTE_NO_ALARM,
    NOTE_NO_GUIDE,
    Alarm,
    AlarmEvent,
    AlarmInvestigation,
    AlarmSummary,
    InvestigationResult,
    PmcAddress,
    PmcDataType,
    RelatedSignal,
    ShiftReport,
    Spindle,
    SpindleRunSummary,
    SpindleStats,
)
from src.cnc.reference import get_reference
from src.cnc.trends import detect_trends

INVESTIGATE_DAYS = 7  # 調査で過去の発生状況を見る期間
SPINDLE_LOOKBACK_MIN = 10  # 調査で主軸の直前の様子を見る期間


# ---------------------------------------------------------------------------
# 共通
# ---------------------------------------------------------------------------


def _axis_key(a: Alarm) -> tuple[str, str]:
    return (a.code, a.axis or "")


def _alarm_label(a: Alarm) -> str:
    axis = f"（軸 {a.axis}）" if a.axis else ""
    return f"{a.code} {a.message}{axis}"


def _to_spindles(speeds: list[tuple[str, int]]) -> list[Spindle]:
    return [Spindle(number=i, name=name, actual_rpm=rpm) for i, (name, rpm) in enumerate(speeds, start=1)]


def _at(e: AlarmEvent) -> datetime:
    """発生日時（文字列のままだとオフセットが違うと正しく比べられないので datetime にする）。"""
    return parse_ts(e.occurred_at)


def event_chain(events: list[AlarmEvent], e: AlarmEvent) -> list[AlarmEvent]:
    """e が続き（continued）なら、CNC を読めなかった時間をはさんで続いている前の記録をさかのぼる。

    返すのは新しい順。最後の要素が本当の発生（見つからなければ continued のまま）。
    """
    chain = [e]
    while chain[-1].continued:
        prev = [
            x for x in events
            if _axis_key(x) == _axis_key(e) and x.interrupted and _at(x) < _at(chain[-1])
        ]
        if not prev:
            break
        chain.append(max(prev, key=_at))
    return chain


def observed_seconds(chain: list[AlarmEvent], now: datetime) -> int:
    """CNC を読めていた間に発生していた秒数（読めなかった時間は含まない）。"""
    total = 0.0
    for e in chain:
        end = parse_ts(e.cleared_at) if e.cleared_at else now
        total += max(0.0, (end - parse_ts(e.occurred_at)).total_seconds())
    return int(total)


def _with_guide(a: Alarm) -> Alarm:
    a = a.model_copy()
    a.guide = get_reference().alarm_guide(a.code)
    return a


# ---------------------------------------------------------------------------
# アラームの自動調査
# ---------------------------------------------------------------------------


def _read_signals(collector: CncCollector, targets: list[str]) -> list[RelatedSignal]:
    """alarm_guide.csv の signals 列に書かれた信号を読む。読めないものは error に理由を入れる。"""
    reference = get_reference()
    cache: dict[PmcAddress, int | str] = {}  # アドレス → 値 または エラー文

    def read(adr: PmcAddress) -> int | str:
        if adr not in cache:
            try:
                cache[adr] = collector.read_pmc(adr, PmcDataType.BYTE, 1)[0]
            except CncError as e:
                cache[adr] = str(e)
        return cache[adr]

    results: list[RelatedSignal] = []
    for target in targets:
        try:
            adr, bit = PmcAddress.parse_with_bit(target)
        except ValueError:
            named = reference.signals_named(target)
            if not named:
                results.append(RelatedSignal(target=target, name=target, error="信号名表（pmc_signals.csv）に登録されていません"))
                continue
            found = [(PmcAddress.parse(s.address), s.bit, s.name, s.comment) for s in named]
        else:
            registered = [s for s in reference.signals_at(adr) if s.bit == bit]
            found = [(adr, bit, s.name, s.comment) for s in registered] or [(adr, bit, "", "")]

        for adr, bit, name, comment in found:
            value = read(adr)
            signal = RelatedSignal(target=target, address=str(adr), bit=bit, name=name, comment=comment)
            if isinstance(value, str):
                signal.error = value
            else:
                signal.value = value
                if bit is not None:
                    signal.state = "ON" if (value >> bit) & 1 else "OFF"
            results.append(signal)
    return results


def _spindle_summary(spindles: list[Spindle], stats: list[SpindleStats] | None) -> str:
    if not spindles:
        return "主軸の情報はありません。"
    rotating = [s for s in spindles if s.actual_rpm]
    if rotating:
        text = "回転中: " + "、".join(f"{s.name} {s.actual_rpm} min^-1" for s in rotating) + "。"
        stopped = [s.name for s in spindles if not s.actual_rpm]
        if stopped:
            text += f"停止: {'、'.join(stopped)}。"
    else:
        text = "主軸はすべて停止しています。"
    if stats:
        ran = [s for s in stats if s.max_rpm or s.min_rpm]
        if ran:
            text += f"直前 {SPINDLE_LOOKBACK_MIN} 分間の最大: " + "、".join(f"{s.name} {s.max_rpm} min^-1" for s in ran) + "。"
        else:
            text += f"直前 {SPINDLE_LOOKBACK_MIN} 分間は回転していません。"
    return text


def _investigate_one(
    alarm: Alarm,
    active: bool,
    events: list[AlarmEvent] | None,
    collector: CncCollector,
    now: datetime,
    counts: tuple[dict[str, int], dict[str, int]] | None = None,
) -> AlarmInvestigation:
    """counts は (直近 7 日間, 直近 24 時間) のコードごとの発生回数（収集ツールが SQL で数えたもの）。

    None なら events から数える（events は件数の上限で古いものが欠けることがある）。
    """
    alarm = _with_guide(alarm)
    inv = AlarmInvestigation(alarm=alarm, active=active)

    gap = False  # CNC を読めなかった時間をはさんでいる
    if events is not None:
        same = sorted((e for e in events if e.code == alarm.code), key=_at, reverse=True)
        occurrences = [e for e in same if not e.continued]  # 続き（continued）は新しい発生として数えない
        if active:
            current = next((e for e in same if e.active and _axis_key(e) == _axis_key(alarm)), None)
        else:
            current = same[0] if same else None
        unrecorded = 0  # 履歴に発生の記録がない（記録前に出た・7 日より前から続いている）とき 1
        if current is not None:
            chain = event_chain(events, current)
            gap = len(chain) > 1 or chain[-1].continued
            first = chain[-1]
            inv.occurred_at = first.occurred_at
            inv.duration_seconds = observed_seconds(chain, now)
            previous = [e for e in occurrences if _at(e) < _at(first)]
            inv.previous_at = previous[0].occurred_at if previous else None
            unrecorded = int(first.continued)
        else:
            inv.previous_at = occurrences[0].occurred_at if occurrences else None
            unrecorded = int(active)
        if counts is not None:
            count_7d, count_24h = counts[0].get(alarm.code, 0), counts[1].get(alarm.code, 0)
        else:
            day_ago = now - timedelta(hours=24)
            count_7d = len(occurrences)
            count_24h = sum(1 for e in occurrences if parse_ts(e.occurred_at) >= day_ago)
        inv.count_7d = count_7d + unrecorded
        inv.count_24h = count_24h + unrecorded

    if alarm.guide and alarm.guide.signals:
        inv.signals = _read_signals(collector, alarm.guide.signals)

    findings = inv.findings
    if inv.occurred_at:
        state = "発生から" if active else "発生していた時間:"
        findings.append(f"{fmt_time(inv.occurred_at)} に発生。{state} {fmt_duration(inv.duration_seconds or 0)}。")
    if gap:
        findings.append("途中で CNC を読めなかった時間があります（その時間は発生時間に含めていません）。")
    if inv.count_24h is not None:
        if inv.count_24h >= REPEAT_THRESHOLD:
            findings.append(f"直近 24 時間で {inv.count_24h} 回発生しています（繰り返し発生）。")
        elif inv.count_7d and inv.count_7d > 1:
            findings.append(f"直近 {INVESTIGATE_DAYS} 日間で {inv.count_7d} 回発生しています。")
        else:
            findings.append(f"直近 {INVESTIGATE_DAYS} 日間では初めての発生です。")
    if inv.previous_at:
        findings.append(f"前回の発生: {fmt_time(inv.previous_at)}。")
    for s in inv.signals:
        if s.state is not None:
            findings.append(f"信号 {s.label} {s.name}: {s.state}。")
        elif s.value is not None:
            findings.append(f"{s.label} {s.name}: 値 {s.value}。")
        else:
            findings.append(f"信号 {s.label} を確認できませんでした（{s.error}）。")
    if alarm.guide is None:
        findings.append("解説が未登録です（data/alarm_guide.csv に追記できます）。")
    return inv


def investigate_alarms(collector: CncCollector, code: str = "", now: datetime | None = None) -> InvestigationResult:
    """発生中のアラーム（code を指定したらそのコード）を調べる。

    発生していないコードを指定した場合は、直近 7 日間の履歴で最後の発生を調べる。
    履歴や PMC が読めなくても、読めた範囲でまとめる（CNC 自体が読めなければ CncError）。
    """
    now = now or now_local()
    code = normalize_code(code)[0] if code.strip() else ""  # "PS10" も PS0010 として探す
    notes: list[str] = []

    current = collector.read_alarms()
    spindles = _to_spindles(collector.read_spindle_speeds())
    source = collector.source

    since = now - timedelta(days=INVESTIGATE_DAYS)
    events: list[AlarmEvent] | None
    try:
        events = [e for e in collector.read_alarm_history(iso(since), HISTORY_LIMIT) if parse_ts(e.occurred_at) >= since]
    except CncError as e:
        events = None
        notes.append(f"履歴を読めないため、過去の発生状況は調べていません: {e}")
    # 回数は収集ツールが SQL で数える（履歴 API の件数の上限で古い発生が欠けても少なく出ない）
    counts: tuple[dict[str, int], dict[str, int]] | None = None
    if events is not None:
        try:
            counts = (
                {c.code: c.count for c in collector.read_alarm_counts(iso(since))},
                {c.code: c.count for c in collector.read_alarm_counts(iso(now - timedelta(hours=24)))},
            )
        except CncError:
            if len(events) >= HISTORY_LIMIT:
                notes.append(
                    f"アラームの記録が {HISTORY_LIMIT} 件を超えたため、発生回数は実際より少ないことがあります。"
                )
    try:
        stats, _ = collector.read_spindle_history(iso(now - timedelta(minutes=SPINDLE_LOOKBACK_MIN)), None, 1)
    except CncError:
        stats = None

    targets: list[tuple[Alarm, bool]] = [(a, True) for a in current if not code or a.code == code]
    if code and not targets and events:
        past = sorted((e for e in events if e.code == code), key=_at, reverse=True)
        if past:
            targets = [(Alarm(**past[0].model_dump(exclude={"occurred_at", "cleared_at", "active", "guide"})), False)]
            notes.append(f"{code} は今は発生していません。直近 {INVESTIGATE_DAYS} 日間の最後の発生を調べました。")

    investigations = [_investigate_one(a, active, events, collector, now, counts) for a, active in targets]

    if source == "fake":
        notes.insert(0, NOTE_FAKE)
    if not targets:
        notes.append(
            f"{code} は発生しておらず、直近 {INVESTIGATE_DAYS} 日間の履歴にもありません。" if code else NOTE_NO_ALARM
        )
    if any(i.alarm.guide is None for i in investigations):
        notes.append(NOTE_NO_GUIDE)

    result = InvestigationResult(
        source=source,
        investigated_at=iso(now),
        count=len(investigations),
        investigations=investigations,
        spindles=spindles,
        spindle_summary=_spindle_summary(spindles, stats),
        report="",
        notes=notes,
    )
    result.report = render_investigation(result)
    return result


def render_investigation(result: InvestigationResult, title: str | None = None) -> str:
    """調査結果を Markdown の報告文にする。"""
    invs = result.investigations
    if title is None:
        if not invs:
            title = "アラーム調査: 発生中のアラームはありません"
        else:
            title = f"アラーム調査: {invs[0].alarm.code} {invs[0].alarm.message}"
            if len(invs) > 1:
                title += f" ほか {len(invs) - 1} 件"
    lines = [f"# {title}", ""]
    if result.source == "fake":
        lines += ["**ダミーデータです（実機の値ではありません）**", ""]
    lines += [f"調査日時: {fmt_time(result.investigated_at)}", ""]
    for inv in invs:
        a = inv.alarm
        lines.append(f"## {_alarm_label(a)}{'' if inv.active else '（解除済み）'}")
        if a.guide:
            lines += [f"- 内容: {a.guide.title}", f"- 主な原因: {a.guide.cause}", f"- 対処: {a.guide.action}"]
            if a.guide.steps:
                lines.append("- 確認手順: " + " → ".join(a.guide.steps))
            if a.guide.caution:
                lines.append(f"- **注意: {a.guide.caution}**")
            if a.guide.escalate:
                lines.append(f"- 連絡: {a.guide.escalate}")
        else:
            lines.append("- 解説: 未登録")
        lines += [f"- {f}" for f in inv.findings if not f.startswith("解説が未登録")]
        lines.append("")
    lines += ["## 主軸", result.spindle_summary, ""]
    other = [n for n in result.notes if n != NOTE_FAKE and n != NOTE_NO_GUIDE]
    if other:
        lines += [f"- {n}" for n in other] + [""]
    lines.append(DISCLAIMER)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 引き継ぎ・日報
# ---------------------------------------------------------------------------


def _merged_seconds(intervals: list[tuple[datetime, datetime]]) -> int:
    """重なりをまとめた合計秒数。"""
    total = 0.0
    cur_start: datetime | None = None
    cur_end: datetime | None = None
    for start, end in sorted(intervals):
        if cur_end is None or start > cur_end:
            if cur_end is not None:
                total += (cur_end - cur_start).total_seconds()
            cur_start, cur_end = start, end
        else:
            cur_end = max(cur_end, end)
    if cur_end is not None:
        total += (cur_end - cur_start).total_seconds()
    return int(total)


def make_shift_report(collector: CncCollector, hours: float, now: datetime | None = None) -> ShiftReport:
    """直近 hours 時間のアラームと主軸の様子を集計する（履歴が必要。読めなければ CncError）。"""
    now = now or now_local()
    start = now - timedelta(hours=hours)
    notes: list[str] = []

    current = [_with_guide(a) for a in collector.read_alarms()]
    raw_events = collector.read_alarm_history(iso(start), HISTORY_LIMIT)
    stats, _ = collector.read_spindle_history(iso(start), None, 1)
    source = collector.source
    if len(raw_events) >= HISTORY_LIMIT:
        notes.append(f"アラームの記録が {HISTORY_LIMIT} 件を超えたため、古いものは集計に入っていません。")
    gaps = sum(1 for e in raw_events if e.interrupted and e.cleared_at and parse_ts(e.cleared_at) >= start)
    if gaps:
        notes.append(
            "期間中に CNC を読めなかった時間があります。その間アラームが続いていたかは分からないため、"
            "発生時間には入れていません。"
        )

    # 期間と重なる記録だけ使い、期間外の部分は切り捨てる
    spans: list[tuple[AlarmEvent, datetime, datetime]] = []
    for e in raw_events:
        occurred = parse_ts(e.occurred_at)
        end = parse_ts(e.cleared_at) if e.cleared_at else now
        if occurred < now and end >= start:
            spans.append((e, max(occurred, start), min(end, now)))

    by_code: dict[str, AlarmSummary] = {}
    for e, s, t in spans:
        item = by_code.get(e.code)
        if item is None:
            guide = get_reference().alarm_guide(e.code)
            item = by_code[e.code] = AlarmSummary(
                code=e.code, message=e.message, title=guide.title if guide else None,
                count=0, total_seconds=0, last_at=e.occurred_at, active=False,
            )
        if parse_ts(e.occurred_at) >= start and not e.continued:
            item.count += 1
        item.total_seconds += int((t - s).total_seconds())
        item.last_at = max(item.last_at, e.occurred_at, key=parse_ts)
        item.active = item.active or e.active
    alarms = sorted(by_code.values(), key=lambda x: (-x.count, -x.total_seconds, x.code))
    occurrences = sum(a.count for a in alarms)
    alarm_seconds = _merged_seconds([(s, t) for _, s, t in spans])

    spindles = []
    for st in stats:
        ratio = None
        if st.running_samples is not None and st.samples:
            ratio = round(st.running_samples / st.samples, 3)
        spindles.append(
            SpindleRunSummary(
                name=st.name, samples=st.samples, running_ratio=ratio, max_rpm=st.max_rpm, avg_running_rpm=st.avg_running_rpm
            )
        )

    # 引き継ぎ事項
    highlights: list[str] = []
    events_in_spans = [e for e, _, _ in spans]
    active_since = {_axis_key(e): event_chain(raw_events, e)[-1].occurred_at for e in events_in_spans if e.active}
    active_seconds = {
        _axis_key(e): observed_seconds(event_chain(raw_events, e), now) for e in events_in_spans if e.active
    }
    for a in current:
        since = active_since.get(_axis_key(a))
        cont = f"（{fmt_time(since)} から {fmt_duration(active_seconds[_axis_key(a)])}）" if since else ""
        highlights.append(f"発生中のアラーム: {_alarm_label(a)}{cont}。")
    for item in alarms:
        if item.count >= REPEAT_THRESHOLD:
            highlights.append(f"{item.code} {item.message} が {item.count} 回発生しています（繰り返し発生）。")
    if alarms:
        longest = max(alarms, key=lambda x: x.total_seconds)
        highlights.append(
            f"アラーム発生は {occurrences} 回、アラームが出ていた時間は合計 {fmt_duration(alarm_seconds)}"
            f"（最も長いのは {longest.code} の {fmt_duration(longest.total_seconds)}）。"
        )
    else:
        highlights.append("期間中のアラームはありませんでした。")
    if spindles:
        for sp in spindles:
            if sp.running_ratio == 0:
                highlights.append(f"{sp.name} は期間中回転していません。")
            elif sp.running_ratio is not None:
                highlights.append(f"{sp.name} は記録の {sp.running_ratio:.0%} で回転していました（最大 {sp.max_rpm} min^-1）。")
            else:
                highlights.append(f"{sp.name} の最大回転数は {sp.max_rpm} min^-1 でした。")
        notes.append("主軸の回転割合は、収集ツールが CNC を読めた時間（記録がある時間）の中での割合です。")
    else:
        highlights.append("期間中の主軸回転数の記録がありません（収集ツールが止まっていた可能性があります）。")

    # 傾向（過去 7 日間との比較）。読めなくても日報は作る
    try:
        trends = detect_trends(collector, hours, now=now).findings
    except CncError as e:
        trends = []
        notes.append(f"傾向を調べられませんでした: {e}")

    if source == "fake":
        notes.insert(0, NOTE_FAKE)
    if any(a.guide is None for a in current) or any(a.title is None for a in alarms):
        notes.append(NOTE_NO_GUIDE)

    report = ShiftReport(
        source=source,
        period_start=iso(start),
        period_end=iso(now),
        alarm_occurrences=occurrences,
        alarm_seconds=alarm_seconds,
        active_alarms=current,
        alarms=alarms,
        spindles=spindles,
        highlights=highlights,
        trends=trends,
        report="",
        notes=notes,
    )
    report.report = render_shift_report(report)
    return report


def render_shift_report(r: ShiftReport) -> str:
    """集計結果を Markdown の引き継ぎ・日報にする。"""
    lines = [f"# 引き継ぎ・日報（{fmt_time(r.period_start)} 〜 {fmt_time(r.period_end)}）", ""]
    if r.source == "fake":
        lines += ["**ダミーデータです（実機の値ではありません）**", ""]
    lines += ["## 引き継ぎ事項"] + [f"- {h}" for h in r.highlights] + [""]

    if r.active_alarms:
        lines.append("## 発生中のアラーム")
        for a in r.active_alarms:
            lines.append(f"- {_alarm_label(a)}")
            if a.guide:
                lines.append(f"  - 対処: {a.guide.action}")
        lines.append("")

    if r.trends:
        lines += ["## 傾向（過去 7 日間と比べて）"] + [f"- {t}" for t in r.trends] + [""]

    if r.alarms:
        lines += ["## アラームの集計", "", "| コード | 内容 | 回数 | 発生時間 | 最後の発生 |", "|---|---|---|---|---|"]
        for a in r.alarms:
            state = "（発生中）" if a.active else ""
            lines.append(
                f"| {a.code} | {a.title or a.message} | {a.count} | {fmt_duration(a.total_seconds)} | {fmt_time(a.last_at)}{state} |"
            )
        lines.append("")

    if r.spindles:
        lines += ["## 主軸", "", "| 主軸 | 回転中の割合 | 最大 [min^-1] | 回転中の平均 [min^-1] |", "|---|---|---|---|"]
        for s in r.spindles:
            ratio = f"{s.running_ratio:.0%}" if s.running_ratio is not None else "-"
            avg = f"{s.avg_running_rpm:.0f}" if s.avg_running_rpm is not None else "-"
            lines.append(f"| {s.name} | {ratio} | {s.max_rpm} | {avg} |")
        lines.append("")

    other = [n for n in r.notes if n != NOTE_FAKE and n != NOTE_NO_GUIDE]
    lines += [f"- {n}" for n in other]
    if other:
        lines.append("")
    lines.append(DISCLAIMER)
    return "\n".join(lines)
