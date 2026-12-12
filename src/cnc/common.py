"""調査・日報・傾向・教育で共通に使う時刻の扱いと定数。

時刻はすべてタイムゾーン付き（aware）の datetime で扱う。
収集ツールの履歴は UTC で保存されているが、API はローカル時刻（オフセット付き）で返すので、
ここではオフセット付きの ISO 8601 文字列を datetime に戻して比較する（文字列のままでは比較しない）。
"""

from __future__ import annotations

import re
from datetime import datetime

HISTORY_LIMIT = 1000  # 収集ツールの履歴 API の上限
REPEAT_THRESHOLD = 3  # この回数以上を「繰り返し発生」とする（調査は 24 時間、日報・傾向は期間内）

_CODE_RE = re.compile(r"^([A-Z]+)0*(\d+)$")

DISCLAIMER = "※ 収集データから自動でまとめた参考情報です。原因の特定と対処は、機械の状態を確認したうえで行ってください。"


def machine_of(collector: object) -> str:
    """収集処理の機械名（1 台だけで名前がなければ空）。"""
    return getattr(collector, "machine", "") or ""


def on_machine(machine: str) -> str:
    """見出しに付ける機械名（「 1号機」。名前がなければ空）。"""
    return f" {machine}" if machine else ""


def now_local() -> datetime:
    """今のローカル時刻（タイムゾーン付き）。"""
    return datetime.now().astimezone()


def iso(dt: datetime) -> str:
    """API に渡す ISO 8601 文字列（秒まで、オフセット付き）。"""
    return dt.isoformat(timespec="seconds")


def parse_ts(ts: str) -> datetime:
    """ISO 8601 文字列を datetime にする。オフセットのない古い形式はローカル時刻とみなす。"""
    dt = datetime.fromisoformat(ts)
    return dt if dt.tzinfo is not None else dt.astimezone()


def fmt_time(ts: str | datetime | None) -> str:
    """報告文用の短い日時（ローカル時刻で 12/12 10:15）。ISO 8601 文字列でも datetime でもよい。"""
    if not ts:
        return "-"
    dt = parse_ts(ts) if isinstance(ts, str) else ts
    return dt.astimezone().strftime("%m/%d %H:%M")


def fmt_duration(seconds: int) -> str:
    """報告文用の時間（5 秒 / 12 分 / 1 時間 2 分）。"""
    if seconds < 60:
        return f"{seconds} 秒"
    hours, minutes = divmod(seconds // 60, 60)
    return f"{hours} 時間 {minutes} 分" if hours else f"{minutes} 分"


def normalize_code(code: str) -> tuple[str, str]:
    """アラームコードを収集ツールの表記（種別 + 4 桁）にそろえる。"ps 10" → ("PS0010", "PS")。

    形式が違えばそのまま大文字にして、種別は空にする。
    """
    text = code.strip().upper().replace(" ", "")
    m = _CODE_RE.match(text)
    if not m:
        return text, ""
    return f"{m.group(1)}{int(m.group(2)):04d}", m.group(1)
