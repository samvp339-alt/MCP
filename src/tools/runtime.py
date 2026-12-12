"""ツール共通の実行基盤: 収集処理の生成・エラー変換・ツールの登録情報。

ツール関数は同期関数で、SDK がワーカースレッドで実行する。
収集処理（HttpCollector）は複数のスレッドから同時に呼んでよいので、呼び出しは直列化しない
（1 人の調査が終わるまでほかの人のツール呼び出しが待たされないように）。
FOCAS のハンドルは収集ツール（別プロセス・シングルスレッド）の中だけで使う。
"""

import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, TypeVar

from mcp.server.mcpserver.exceptions import ToolError

from config.settings import settings
from src.cnc.collector import CncCollector, CncError, create_collector
from src.cnc.models import NOTE_FAKE
from src.utils.logger import get_logger

logger = get_logger(__name__)

T = TypeVar("T")

_create_lock = threading.Lock()  # 収集処理を 1 回だけ生成するためのロック
_collector: CncCollector | None = None


def get_collector() -> CncCollector:
    """収集処理を返す（初回呼び出し時に生成）。"""
    global _collector
    if _collector is None:
        with _create_lock:
            if _collector is None:
                _collector = create_collector()
                logger.info("CNC collector: %s (%s)", type(_collector).__name__, settings.collector_url)
    return _collector


def set_collector(collector: CncCollector | None) -> None:
    """収集処理を差し替える（テスト用）。None で次回呼び出し時に再生成。"""
    global _collector
    _collector = collector


def run_cnc(name: str, fn: Callable[[CncCollector], T]) -> tuple[T, str]:
    """収集処理を呼び、(結果, 取得元) を返す。CncError は ToolError に変換する。"""
    try:
        collector = get_collector()
        result = fn(collector)
        source = collector.source  # 同じスレッドで読む（HttpCollector はスレッドごとに持つ）
    except CncError as e:
        logger.warning("%s failed: %s", name, e)
        raise ToolError(f"CNC からの読み取りに失敗しました: {e}") from e
    logger.info("%s ok (source=%s)", name, source)
    return result, source


def base_notes(source: str | None) -> list[str]:
    """取得元に応じた共通の補足（ダミーデータなら NOTE_FAKE）。"""
    return [NOTE_FAKE] if source == "fake" else []


def since_iso(delta: timedelta) -> str:
    """今から delta 前の ISO 8601 文字列（ローカル時刻）。"""
    return (datetime.now().astimezone() - delta).isoformat(timespec="seconds")


@dataclass(frozen=True)
class ToolSpec:
    """登録するツールと、クライアントの画面に出す表示名。"""

    fn: Callable[..., Any]
    title: str
    open_world: bool = True  # CNC（外部機器）にアクセスするか
