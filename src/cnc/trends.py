"""繰り返しと傾向の検出。

直近の期間（既定 24 時間）を、その前の基準期間（既定 7 日間）と比べ、
- アラーム: 新しく出始めた / 増えている / 繰り返している / 出なくなった
- 主軸    : 回転中の割合・回転中の平均回転数・最大回転数がいつもと違う
を見つける。

基準期間の値は「直近の期間と同じ長さあたり」にならして比べる（24 時間なら 1 日あたりの平均）。
LLM は使わず、収集ツールの履歴だけで決まった手順で判定する。判定は気づくきっかけであり、
故障の予兆と断定するものではない。
"""

from __future__ import annotations

from datetime import datetime, timedelta

from src.cnc.analysis import DISCLAIMER, HISTORY_LIMIT, _iso, _parse, fmt_time, now_local
from src.cnc.collector import CncCollector
from src.cnc.models import NOTE_FAKE, AlarmTrend, SpindleStats, SpindleTrend, TrendResult
from src.cnc.reference import get_reference

REPEAT_MIN = 3  # 直近の期間でこの回数以上なら「繰り返し」
INCREASE_RATIO = 2.0  # 基準の平均のこの倍以上なら「増加」
DECREASE_MIN_AVG = 1.0  # 基準の平均がこれ以上で、直近 0 回なら「減少」
MIN_SAMPLES = 30  # 主軸の比較に必要な記録件数（直近・基準のそれぞれ）
RATIO_CHANGE = 0.2  # 回転中の割合がこれ以上（20 ポイント）変わったら知らせる
RPM_CHANGE = 0.2  # 回転中の平均回転数がこれ以上（20%）変わったら知らせる

KIND_ORDER = {"増加": 0, "新規": 1, "繰り返し": 2, "減少": 3}


def _alarm_trends(
    events, start: datetime, base_start: datetime, windows: float, hours: float, days: int, has_baseline: bool
) -> list[AlarmTrend]:
    """has_baseline=False（基準期間の記録がない）なら、繰り返しだけを判定する。"""
    recent: dict[str, int] = {}
    base: dict[str, int] = {}
    messages: dict[str, str] = {}
    for e in events:
        if e.continued:  # CNC を読めなかった時間の前からの続きは、新しい発生として数えない
            continue
        occurred = _parse(e.occurred_at)
        if occurred >= start:
            recent[e.code] = recent.get(e.code, 0) + 1
        elif occurred >= base_start:
            base[e.code] = base.get(e.code, 0) + 1
        else:
            continue
        messages.setdefault(e.code, e.message)

    period = f"直近 {hours:g} 時間"
    trends: list[AlarmTrend] = []
    for code in sorted(set(recent) | set(base)):
        n, b = recent.get(code, 0), base.get(code, 0)
        avg = b / windows if windows else 0.0
        msg = messages[code]
        if not has_baseline:
            if n < REPEAT_MIN:
                continue
            kind = "繰り返し"
            text = f"{code} {msg}: {period}で {n} 回出ています（繰り返し発生）。"
        elif n and b == 0:
            kind = "新規"
            text = f"{code} {msg}: 過去 {days} 日間は出ていなかったアラームが、{period}で {n} 回出ています。"
        elif n >= REPEAT_MIN and n >= INCREASE_RATIO * avg:
            kind = "増加"
            text = f"{code} {msg}: {period}で {n} 回（過去 {days} 日間の平均 {avg:.1f} 回の {n / avg:.1f} 倍）。増えています。"
        elif n >= REPEAT_MIN:
            kind = "繰り返し"
            text = f"{code} {msg}: {period}で {n} 回。過去 {days} 日間も平均 {avg:.1f} 回出ており、繰り返し発生しています。"
        elif n == 0 and avg >= DECREASE_MIN_AVG:
            kind = "減少"
            text = f"{code} {msg}: 過去 {days} 日間は平均 {avg:.1f} 回出ていましたが、{period}は出ていません。"
        else:
            continue
        guide = get_reference().alarm_guide(code)
        trends.append(
            AlarmTrend(
                code=code, message=msg, title=guide.title if guide else None, kind=kind,
                recent_count=n, baseline_count=b, baseline_avg=round(avg, 2), description=text,
            )
        )
    trends.sort(key=lambda t: (KIND_ORDER[t.kind], -t.recent_count, t.code))
    return trends


def _ratio(s: SpindleStats) -> float | None:
    if s.running_samples is None or not s.samples:
        return None
    return s.running_samples / s.samples


def _spindle_trends(recent: list[SpindleStats], base: list[SpindleStats], days: int) -> tuple[list[SpindleTrend], list[str]]:
    base_by_name = {s.name: s for s in base}
    trends: list[SpindleTrend] = []
    skipped: list[str] = []
    for r in recent:
        b = base_by_name.get(r.name)
        if b is None or r.samples < MIN_SAMPLES or b.samples < MIN_SAMPLES:
            skipped.append(r.name)
            continue
        t = SpindleTrend(
            name=r.name,
            recent_running_ratio=_ratio(r),
            baseline_running_ratio=_ratio(b),
            recent_avg_running_rpm=r.avg_running_rpm,
            baseline_avg_running_rpm=b.avg_running_rpm,
            recent_max_rpm=r.max_rpm,
            baseline_max_rpm=b.max_rpm,
        )
        rr, br = t.recent_running_ratio, t.baseline_running_ratio
        if rr is not None and br is not None and abs(rr - br) >= RATIO_CHANGE:
            word = "下がって" if rr < br else "上がって"
            t.changes.append(f"{r.name} の回転中の割合が、過去 {days} 日間の {br:.0%} から {rr:.0%} に{word}います。")
        ra, ba = t.recent_avg_running_rpm, t.baseline_avg_running_rpm
        if ra is not None and ba:
            change = (ra - ba) / ba
            if abs(change) >= RPM_CHANGE:
                t.changes.append(
                    f"{r.name} の回転中の平均回転数が、過去 {days} 日間の {ba:.0f} から {ra:.0f} min^-1（{change:+.0%}）に変わっています。"
                )
        if b.max_rpm and r.max_rpm > b.max_rpm * 1.1:
            t.changes.append(f"{r.name} の最大回転数 {r.max_rpm} min^-1 は、過去 {days} 日間の最大 {b.max_rpm} min^-1 を超えています。")
        trends.append(t)
    return trends, skipped


def detect_trends(
    collector: CncCollector, hours: float = 24, baseline_days: int = 7, now: datetime | None = None
) -> TrendResult:
    """直近 hours 時間を、その前の baseline_days 日間と比べる（履歴が必要。読めなければ CncError）。"""
    now = now or now_local()
    start = now - timedelta(hours=hours)
    base_start = start - timedelta(days=baseline_days)
    windows = baseline_days * 24 / hours  # 基準期間が直近の期間の何個分か
    notes: list[str] = []

    events = collector.read_alarm_history(_iso(base_start), HISTORY_LIMIT)
    recent_stats, _ = collector.read_spindle_history(_iso(start), None, 1)
    base_stats, _ = collector.read_spindle_history(_iso(base_start), None, 1, until=_iso(start))
    source = collector.source
    if len(events) >= HISTORY_LIMIT:
        notes.append(f"アラームの記録が {HISTORY_LIMIT} 件を超えたため、古いものは比較に入っていません。")
    # 記録がいつからあるかは、一定間隔で記録している主軸の記録で判断する
    has_baseline = bool(base_stats)
    if not has_baseline:
        notes.append(
            f"基準期間（{fmt_time(_iso(base_start))} 〜 {fmt_time(_iso(start))}）の記録がないため、"
            "過去との比較はしていません（繰り返しだけを見ています）。"
        )
    else:
        oldest = min(_parse(s.first_at) for s in base_stats)
        if oldest > base_start + timedelta(days=1):
            notes.append(
                f"記録は {fmt_time(_iso(oldest))} からしかないため、基準期間（{baseline_days} 日間）の平均は少なめに出ています。"
            )

    alarms = _alarm_trends(events, start, base_start, windows, hours, baseline_days, has_baseline)
    spindles, skipped = _spindle_trends(recent_stats, base_stats, baseline_days)
    if skipped:
        notes.append(f"{'、'.join(skipped)} は記録が少ないため（{MIN_SAMPLES} 件未満）、主軸の比較をしていません。")

    findings = [t.description for t in alarms] + [c for s in spindles for c in s.changes]
    if not findings:
        findings.append(f"直近 {hours:g} 時間に、過去 {baseline_days} 日間と比べて目立つ変化はありません。")
    if source == "fake":
        notes.insert(0, NOTE_FAKE)

    result = TrendResult(
        source=source,
        period_start=_iso(start),
        period_end=_iso(now),
        baseline_start=_iso(base_start),
        alarms=alarms,
        spindles=spindles,
        findings=findings,
        report="",
        notes=notes,
    )
    result.report = render_trends(result, baseline_days)
    return result


def render_trends(r: TrendResult, baseline_days: int, heading: str = "#") -> str:
    lines = [f"{heading} 傾向（{fmt_time(r.period_start)} 〜 {fmt_time(r.period_end)}、過去 {baseline_days} 日間と比較）", ""]
    if r.source == "fake" and heading == "#":
        lines += ["**ダミーデータです（実機の値ではありません）**", ""]
    lines += [f"- {f}" for f in r.findings] + [""]
    other = [n for n in r.notes if n != NOTE_FAKE]
    if other:
        lines += [f"- {n}" for n in other] + [""]
    if heading == "#":
        lines.append(DISCLAIMER)
    return "\n".join(lines).rstrip()
