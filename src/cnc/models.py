"""CNC から読み取るデータのモデル。

MCP ツールの戻り値（structuredContent）にもそのまま使う。
"""

import re
from dataclasses import dataclass
from enum import Enum

from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# アラーム
# ---------------------------------------------------------------------------


class Alarm(BaseModel):
    """CNC の 1 件のアラーム。"""

    type: str = Field(description="アラーム種別（PS, SV, OT, SP, EX など）")
    number: int = Field(description="アラーム番号")
    code: str = Field(description="表示用のアラームコード（例: PS0010）")
    message: str = Field(description="アラームメッセージ")
    axis: str | None = Field(default=None, description="関係する軸名（軸に依存しない場合は null）")


class AlarmResult(BaseModel):
    """アラーム読み取りの結果。"""

    source: str = Field(description="データの取得元（fake / focas）")
    count: int = Field(description="発生中のアラーム件数")
    alarms: list[Alarm]


# ---------------------------------------------------------------------------
# 主軸回転数
# ---------------------------------------------------------------------------


class Spindle(BaseModel):
    """1 本の主軸の回転数。"""

    number: int = Field(description="主軸番号（1 始まり）")
    name: str = Field(description="主軸名（S1 など）")
    actual_rpm: int = Field(description="実回転数 [min^-1]")


class SpindleResult(BaseModel):
    """主軸回転数読み取りの結果。"""

    source: str = Field(description="データの取得元（fake / focas）")
    spindles: list[Spindle]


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

    def __str__(self) -> str:
        return f"{self.type}{self.number:04d}"


class PmcValue(BaseModel):
    """1 アドレス分の PMC 値。"""

    address: str = Field(description="アドレス（例: R0100）")
    value: int = Field(description="値（符号なし整数）")
    bits: str = Field(description="2 進表記（上位ビットが左。byte なら #7…#0）")


class PmcResult(BaseModel):
    """PMC 読み取りの結果。"""

    source: str = Field(description="データの取得元（fake / focas）")
    start: str = Field(description="先頭アドレス")
    data_type: PmcDataType
    values: list[PmcValue]
