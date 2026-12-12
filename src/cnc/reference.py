"""アラーム解説・PMC 信号名の参照データ（CSV）。

- data/alarm_guide.csv : code,title,cause,action[,signals,steps,caution,escalate]
                         signals  : 調査で確認する PMC 信号（X8.4 や信号名を ; 区切り）
                         steps    : 現場での確認手順（; 区切り。順番どおり）
                         caution  : 安全上の注意・やってはいけないこと
                         escalate : 自分で対応せず連絡する条件と連絡先
                         （signals 以降の列は省略可）
- data/alarm_types.csv : type,name,description（PS, SV などの種別の説明。新人向けの説明に使う）
- data/pmc_signals.csv : address,bit,name,comment（bit は 0〜7。空ならアドレス全体の名前）

CSV は Excel で編集されることを想定し、UTF-8（BOM あり/なし）と Shift_JIS（cp932）の
どちらでも読める。ファイルが更新されたら次の参照時に読み直す（サーバの再起動は不要）。
不正な行は読み飛ばしてログに出す。
"""

import csv
import io
import threading
from pathlib import Path
from typing import TypeVar

from config.settings import settings
from src.cnc.models import Alarm, AlarmGuide, AlarmTypeInfo, PmcAddress, PmcSignal
from src.utils.logger import get_logger

logger = get_logger(__name__)

A = TypeVar("A", bound=Alarm)

ALARM_COLUMNS = ("code", "title", "cause", "action")
PMC_COLUMNS = ("address", "bit", "name", "comment")


def read_csv_rows(path: Path) -> list[dict[str, str]]:
    """CSV を読み、列名を小文字にした dict のリストを返す。文字コードは自動判定。"""
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "cp932"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ValueError(f"{path} の文字コードを判定できません（UTF-8 か Shift_JIS で保存してください）")
    reader = csv.DictReader(io.StringIO(text))
    rows = []
    for row in reader:
        rows.append({(k or "").strip().lower(): (v or "").strip() for k, v in row.items()})
    return rows


class _CsvTable:
    """更新時刻を見て必要なときだけ読み直す CSV。"""

    def __init__(self, path: Path, parse) -> None:
        self.path = path
        self._parse = parse
        self._mtime: float | None = None
        self._data = None
        self._lock = threading.Lock()

    def get(self):
        with self._lock:
            try:
                mtime = self.path.stat().st_mtime
            except FileNotFoundError:
                if self._mtime is not None or self._data is None:
                    logger.info("参照データがありません: %s", self.path)
                self._mtime, self._data = None, self._parse([])
                return self._data
            if mtime != self._mtime:
                try:
                    rows = read_csv_rows(self.path)
                except (OSError, ValueError, csv.Error) as e:
                    logger.warning("参照データを読めません: %s: %s", self.path, e)
                    rows = []
                self._data = self._parse(rows)
                self._mtime = mtime
                logger.info("参照データを読み込みました: %s", self.path)
            return self._data


def _split_list(text: str) -> list[str]:
    """「a;b;c」→ ["a", "b", "c"]（全角の ； も区切りにする）。"""
    return [x.strip() for x in text.replace("；", ";").split(";") if x.strip()]


def _parse_types(rows: list[dict[str, str]]) -> dict[str, AlarmTypeInfo]:
    types: dict[str, AlarmTypeInfo] = {}
    for row in rows:
        t = row.get("type", "").upper().strip()
        if t and row.get("name"):
            types[t] = AlarmTypeInfo(type=t, name=row["name"], description=row.get("description", ""))
    return types


def _parse_alarms(rows: list[dict[str, str]]) -> dict[str, AlarmGuide]:
    guides: dict[str, AlarmGuide] = {}
    for i, row in enumerate(rows, start=2):  # 1 行目は見出し
        code = row.get("code", "").upper().replace(" ", "")
        if not code:
            continue
        if not row.get("title"):
            logger.warning("alarm_guide.csv %d 行目: title が空なので読み飛ばします", i)
            continue
        guides[code] = AlarmGuide(
            title=row["title"],
            cause=row.get("cause", ""),
            action=row.get("action", ""),
            signals=_split_list(row.get("signals", "").replace("、", ";")),
            steps=_split_list(row.get("steps", "")),
            caution=row.get("caution", ""),
            escalate=row.get("escalate", ""),
        )
    return guides


class _SignalTable:
    """PMC 信号名表。アドレスと信号名で引けるように索引を持つ（読み込みのときに 1 回だけ作る）。"""

    def __init__(self, signals: list[PmcSignal]) -> None:
        self.all = signals
        self.by_address: dict[str, list[PmcSignal]] = {}
        self.by_name: dict[str, list[PmcSignal]] = {}
        # アドレスごとにビット順（アドレス全体の名前が先）
        for s in sorted(signals, key=lambda s: -1 if s.bit is None else s.bit):
            self.by_address.setdefault(s.address, []).append(s)
        for s in signals:
            self.by_name.setdefault(s.name.lower(), []).append(s)


def _parse_signals(rows: list[dict[str, str]]) -> _SignalTable:
    signals: list[PmcSignal] = []
    for i, row in enumerate(rows, start=2):
        address, bit_text, name = row.get("address", ""), row.get("bit", ""), row.get("name", "")
        if not address or not name:
            continue
        try:
            adr, bit = PmcAddress.parse_with_bit(address)  # "X8.4" の形式も受け付ける
            if bit_text != "":
                bit = int(bit_text)
            if bit is not None and not 0 <= bit <= 7:
                raise ValueError(f"bit は 0〜7 です: {bit}")
        except ValueError as e:
            logger.warning("pmc_signals.csv %d 行目を読み飛ばします: %s", i, e)
            continue
        signals.append(PmcSignal(address=str(adr), bit=bit, name=name, comment=row.get("comment", "")))
    return _SignalTable(signals)


class ReferenceData:
    """アラーム解説と PMC 信号名。"""

    def __init__(self, alarm_guide_path: Path, pmc_signals_path: Path, alarm_types_path: Path | None = None) -> None:
        self._alarms = _CsvTable(alarm_guide_path, _parse_alarms)
        self._signals = _CsvTable(pmc_signals_path, _parse_signals)
        self._types = _CsvTable(alarm_types_path, _parse_types) if alarm_types_path else None

    def alarm_guide(self, code: str) -> AlarmGuide | None:
        return self._alarms.get().get(code.upper())

    def alarm_guides(self) -> dict[str, AlarmGuide]:
        """登録されているすべてのアラーム解説（コード → 解説）。"""
        return dict(self._alarms.get())

    def attach_guides(self, alarms: list[A]) -> bool:
        """アラームの guide に解説を入れる（その場で書き換える）。解説のないものがあれば True。"""
        guides = self._alarms.get()
        for a in alarms:
            a.guide = guides.get(a.code.upper())
        return any(a.guide is None for a in alarms)

    def alarm_type(self, alarm_type: str) -> AlarmTypeInfo | None:
        if self._types is None:
            return None
        return self._types.get().get(alarm_type.upper())

    def signals_named(self, name: str) -> list[PmcSignal]:
        """信号名が完全に一致するもの（大文字小文字は区別しない）。"""
        return list(self._signals.get().by_name.get(name.strip().lower(), []))

    def signals_at(self, address: PmcAddress) -> list[PmcSignal]:
        """指定したバイトアドレスに登録された信号（ビット順。アドレス全体の名前が先）。"""
        return list(self._signals.get().by_address.get(str(address), []))

    def search_signals(self, keyword: str, limit: int) -> list[PmcSignal]:
        """信号名・説明・アドレスに keyword を含むもの（大文字小文字は区別しない）。"""
        kw = keyword.strip().lower()
        if not kw:
            return []
        hits = [
            s
            for s in self._signals.get().all
            if kw in s.name.lower() or kw in s.comment.lower() or kw in s.label.lower()
        ]
        return hits[:limit]


_reference: ReferenceData | None = None


def get_reference() -> ReferenceData:
    global _reference
    if _reference is None:
        _reference = ReferenceData(
            Path(settings.alarm_guide_path), Path(settings.pmc_signals_path), Path(settings.alarm_types_path)
        )
    return _reference


def set_reference(reference: ReferenceData | None) -> None:
    """参照データを差し替える（テスト用）。None で次回呼び出し時に設定から再生成。"""
    global _reference
    _reference = reference
