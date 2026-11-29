"""CNC から読み取るデータのモデル。

MCP ツールの戻り値（structuredContent）にもそのまま使う。
各結果の notes には、LLM が回答するときに伝えるべき補足（ダミーデータである、
アラームがない、履歴がない など）を入れる。
"""

import re
from dataclasses import dataclass
from enum import Enum

from pydantic import BaseModel, Field

SOURCE_DESC = "データの取得元（focas = CNC から取得 / fake = ダミーデータ）"
NOTES_DESC = "回答するときにユーザーへ伝えるべき補足"

# ---------------------------------------------------------------------------
# アラーム
# ---------------------------------------------------------------------------


class AlarmGuide(BaseModel):
    """アラームの解説（data/alarm_guide.csv から読み込む）。"""

    title: str = Field(description="アラームの内容（短い説明）")
    cause: str = Field(description="主な原因")
    action: str = Field(description="対処方法")


class Alarm(BaseModel):
    """CNC の 1 件のアラーム。"""

    type: str = Field(description="アラーム種別（PS, SV, OT, SP, EX など）")
    number: int = Field(description="アラーム番号")
    code: str = Field(description="表示用のアラームコード（例: PS0010）")
    message: str = Field(description="CNC が表示するアラームメッセージ")
    axis: str | None = Field(default=None, description="関係する軸の番号（軸に依存しない場合は null）")
    guide: AlarmGuide | None = Field(default=None, description="解説（登録がないアラームは null）")


class AlarmResult(BaseModel):
    """アラーム読み取りの結果。"""

    source: str = Field(description=SOURCE_DESC)
    count: int = Field(description="発生中のアラーム件数")
    alarms: list[Alarm]
    notes: list[str] = Field(default_factory=list, description=NOTES_DESC)


class AlarmEvent(Alarm):
    """アラームの発生から解除までの記録。"""

    occurred_at: str = Field(description="発生を検出した日時（ISO 8601）")
    cleared_at: str | None = Field(default=None, description="解除を検出した日時（発生中なら null）")
    active: bool = Field(description="今も発生中なら true")


class AlarmHistoryResult(BaseModel):
    """アラーム履歴の結果。"""

    source: str = Field(description=SOURCE_DESC)
    since: str = Field(description="検索の開始日時（ISO 8601）")
    count: int = Field(description="該当した件数")
    events: list[AlarmEvent] = Field(description="新しい順")
    notes: list[str] = Field(default_factory=list, description=NOTES_DESC)


# ---------------------------------------------------------------------------
# 主軸回転数
# ---------------------------------------------------------------------------


class Spindle(BaseModel):
    """1 本の主軸の回転数。"""

    number: int = Field(description="主軸番号（1 始まり）")
    name: str = Field(description="主軸名（S1 など）")
    actual_rpm: int = Field(description="実回転数 [min^-1]。0 なら停止")


class SpindleResult(BaseModel):
    """主軸回転数読み取りの結果。"""

    source: str = Field(description=SOURCE_DESC)
    spindles: list[Spindle]
    notes: list[str] = Field(default_factory=list, description=NOTES_DESC)


class SpindleStats(BaseModel):
    """期間内の主軸回転数の統計。"""

    name: str = Field(description="主軸名")
    samples: int = Field(description="記録件数")
    min_rpm: int = Field(description="最小 [min^-1]")
    max_rpm: int = Field(description="最大 [min^-1]")
    avg_rpm: float = Field(description="平均 [min^-1]")
    first_at: str = Field(description="最初の記録日時")
    last_at: str = Field(description="最後の記録日時")


class SpindleSample(BaseModel):
    """主軸回転数の 1 件の記録。"""

    recorded_at: str = Field(description="記録日時（ISO 8601）")
    name: str = Field(description="主軸名")
    actual_rpm: int = Field(description="実回転数 [min^-1]")


class SpindleHistoryResult(BaseModel):
    """主軸回転数の履歴の結果。"""

    source: str = Field(description=SOURCE_DESC)
    since: str = Field(description="検索の開始日時（ISO 8601）")
    stats: list[SpindleStats] = Field(description="主軸ごとの統計")
    samples: list[SpindleSample] = Field(description="最近の記録（古い順。件数は上限あり）")
    notes: list[str] = Field(default_factory=list, description=NOTES_DESC)


# ---------------------------------------------------------------------------
# 状態まとめ
# ---------------------------------------------------------------------------


class StatusResult(BaseModel):
    """CNC の状態まとめ（アラーム + 主軸回転数）。"""

    source: str = Field(description=SOURCE_DESC)
    summary: str = Field(description="状態の要約（そのまま回答に使える文）")
    alarm_count: int = Field(description="発生中のアラーム件数")
    alarms: list[Alarm]
    spindles: list[Spindle]
    notes: list[str] = Field(default_factory=list, description=NOTES_DESC)


# ---------------------------------------------------------------------------
# PMC
# ---------------------------------------------------------------------------


class PmcDataType(str, Enum):
    """PMC の読み取り単位。値は FOCAS の data_type に対応する。"""

    BYTE = "byte"
    WORD = "word"
    LONG = "long"

    @property
    def size(self) -> int:
        return {"byte": 1, "word": 2, "long": 4}[self.value]


# PMC アドレス種別と FOCAS の adr_type の対応（読み取り可能なもののみ）
PMC_ADDRESS_TYPES: dict[str, int] = {
    "G": 0,  # PMC → CNC
    "F": 1,  # CNC → PMC
    "Y": 2,
    "X": 3,
    "A": 4,
    "R": 5,
    "T": 6,
    "K": 7,
    "C": 8,
    "D": 9,
    "E": 12,
}

PMC_MAX_ADDRESS = 65535  # FOCAS の pmc_rdpmcrng はアドレスが unsigned short

_ADDRESS_RE = re.compile(r"^\s*([A-Za-z])\s*(\d{1,5})\s*$")
_BIT_ADDRESS_RE = re.compile(r"^\s*([A-Za-z])\s*(\d{1,5})\.([0-7])\s*$")


@dataclass(frozen=True)
class PmcAddress:
    """PMC アドレス（例: R100 → type="R", number=100）。"""

    type: str
    number: int

    @classmethod
    def parse(cls, text: str) -> "PmcAddress":
        """"R100" のような文字列を解析する。不正なら ValueError。"""
        m = _ADDRESS_RE.match(text)
        bit = _BIT_ADDRESS_RE.match(text)
        if bit:
            byte_adr = f"{bit.group(1).upper()}{bit.group(2)}"
            n = int(bit.group(3))
            raise ValueError(
                f"ビット単位の指定（{text.strip()}）には対応していません。"
                f"address={byte_adr} を byte で読み、bits の右から {n + 1} 桁目（ビット {n}）を見てください"
            )
        if not m:
            raise ValueError(f"PMC アドレスの形式が不正です: {text!r}（例: R100, X8, D0）")
        adr_type = m.group(1).upper()
        if adr_type not in PMC_ADDRESS_TYPES:
            allowed = ", ".join(PMC_ADDRESS_TYPES)
            raise ValueError(f"未対応の PMC アドレス種別です: {adr_type}（対応: {allowed}）")
        return cls(adr_type, int(m.group(2)))

    @classmethod
    def parse_with_bit(cls, text: str) -> tuple["PmcAddress", int | None]:
        """"X8.4" / "X8" を (アドレス, ビット) に分ける（信号名表の読み込み用）。"""
        bit = _BIT_ADDRESS_RE.match(text)
        if bit:
            return cls.parse(f"{bit.group(1)}{bit.group(2)}"), int(bit.group(3))
        return cls.parse(text), None

    def __str__(self) -> str:
        return f"{self.type}{self.number:04d}"


class PmcSignal(BaseModel):
    """PMC 信号名表（data/pmc_signals.csv）の 1 行。"""

    address: str = Field(description="アドレス（例: X0008）")
    bit: int | None = Field(default=None, description="ビット番号 0〜7（アドレス全体の名前なら null）")
    name: str = Field(description="信号名")
    comment: str = Field(default="", description="説明")
    state: str | None = Field(default=None, description="読み取った状態（ON / OFF）。検索結果では null")

    @property
    def label(self) -> str:
        return self.address if self.bit is None else f"{self.address}.{self.bit}"


class PmcValue(BaseModel):
    """1 アドレス分の PMC 値。"""

    address: str = Field(description="アドレス（例: R0100）")
    value: int = Field(description="値（符号なし整数）")
    bits: str = Field(description="2 進表記（上位ビットが左。byte なら #7…#0）")
    signals: list[PmcSignal] = Field(
        default_factory=list, description="このアドレスに登録された信号名と、ビットごとの ON / OFF"
    )


class PmcResult(BaseModel):
    """PMC 読み取りの結果。"""

    source: str = Field(description=SOURCE_DESC)
    start: str = Field(description="先頭アドレス")
    data_type: PmcDataType
    values: list[PmcValue]
    notes: list[str] = Field(default_factory=list, description=NOTES_DESC)


class PmcSignalSearchResult(BaseModel):
    """PMC 信号名の検索結果。"""

    keyword: str = Field(description="検索したキーワード")
    count: int = Field(description="見つかった件数")
    signals: list[PmcSignal] = Field(description="該当した信号（アドレス・ビット・信号名・説明）")
    notes: list[str] = Field(default_factory=list, description=NOTES_DESC)
