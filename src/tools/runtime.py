"""ツール共通の実行基盤: 収集処理の生成・機械の選択・エラー変換・ツールの登録情報。

ツール関数は同期関数で、SDK がワーカースレッドで実行する。
収集処理（HttpCollector）は複数のスレッドから同時に呼んでよいので、呼び出しは直列化しない
（1 人の調査が終わるまでほかの人のツール呼び出しが待たされないように）。
FOCAS のハンドルは収集ツール（別プロセス・シングルスレッド）の中だけで使う。

複数の機械（CNC_MACHINES）を登録したときは、ツールの machine 引数で機械を選ぶ。
機械が 1 台だけなら machine は省略できる。
"""

import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated, Any, TypeVar

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from src.cnc.collector import CncCollector, CncError, create_collectors, normalize_machine
from src.cnc.common import iso, now_local
from src.cnc.models import NOTE_FAKE
from src.utils.logger import get_logger

logger = get_logger(__name__)

T = TypeVar("T")

# CNC を読むツールの machine 引数
MachineArg = Annotated[
    str | None,
    Field(
        description=(
            "対象の機械名（例: 1号機）。機械が 1 台だけなら省略する。"
            "複数あるのにどの機械か分からないときは、推測せず cnc_list_machines で一覧を見るかユーザーに確認する"
        )
    ),
]

_create_lock = threading.Lock()  # 収集処理を 1 回だけ生成するためのロック
_collectors: dict[str, CncCollector] | None = None


def get_collectors() -> dict[str, CncCollector]:
    """登録されているすべての機械の収集処理（機械名 → 収集処理。初回呼び出し時に生成）。"""
    global _collectors
    if _collectors is None:
        with _create_lock:
            if _collectors is None:
                collectors = create_collectors()
                for name, c in collectors.items():
                    logger.info("CNC collector: %s %s", name or "(名前なし)", type(c).__name__)
                _collectors = collectors
    return _collectors


def machine_names() -> list[str]:
    """登録されている機械名（1 台だけで名前がなければ空のリスト）。"""
    return [name for name in get_collectors() if name]


def get_collector(machine: str | None = None) -> CncCollector:
    """machine の収集処理。機械が 1 台なら machine は省略できる。

    見つからない・複数あるのに省略された場合は、登録されている機械名と次にすることを書いた ToolError。
    """
    collectors = get_collectors()
    if machine is None or not machine.strip():
        if len(collectors) == 1:
            return next(iter(collectors.values()))
        raise ToolError(
            f"機械が {len(collectors)} 台登録されています（{_names(collectors)}）。machine で機械を指定してください。"
            "どの機械か分からなければ、推測せずユーザーに確認するか、cnc_list_machines で全体の様子を見てください"
        )
    key = normalize_machine(machine)
    for name, collector in collectors.items():
        if normalize_machine(name) == key:
            return collector
    raise ToolError(
        f"機械「{machine}」は登録されていません。登録されている機械: {_names(collectors)}。"
        "名前が違う場合はユーザーに確認してください"
    )


def _names(collectors: dict[str, CncCollector]) -> str:
    return "、".join(name or "(名前なし)" for name in collectors)


def set_collector(collector: CncCollector | None) -> None:
    """1 台の収集処理に差し替える（テスト用）。None で次回呼び出し時に設定から再生成。"""
    set_collectors(None if collector is None else {getattr(collector, "machine", ""): collector})


def set_collectors(collectors: dict[str, CncCollector] | None) -> None:
    """機械名 → 収集処理 で差し替える（テスト用）。None で次回呼び出し時に設定から再生成。"""
    global _collectors
    _collectors = collectors


def run_cnc(name: str, fn: Callable[[CncCollector], T], machine: str | None = None) -> tuple[T, str, str]:
    """machine の収集処理を呼び、(結果, 取得元, 機械名) を返す。CncError は ToolError に変換する。"""
    try:
        collector = get_collector(machine)  # 設定の誤り（CNC_MACHINES など）も CncError
        result = fn(collector)
        source = collector.source  # 同じスレッドで読む（HttpCollector はスレッドごとに持つ）
    except CncError as e:
        logger.warning("%s failed: %s", name, e)
        raise ToolError(f"CNC からの読み取りに失敗しました: {e}") from e
    logger.info("%s ok (machine=%s, source=%s)", name, collector.machine, source)
    return result, source, collector.machine


def base_notes(source: str | None) -> list[str]:
    """取得元に応じた共通の補足（ダミーデータなら NOTE_FAKE）。"""
    return [NOTE_FAKE] if source == "fake" else []


def since_iso(delta: timedelta) -> str:
    """今から delta 前の ISO 8601 文字列（ローカル時刻）。"""
    return iso(now_local() - delta)


@dataclass(frozen=True)
class ToolSpec:
    """登録するツールと、クライアントの画面に出す表示名。"""

    fn: Callable[..., Any]
    title: str
    open_world: bool = True  # CNC（外部機器）にアクセスするか
