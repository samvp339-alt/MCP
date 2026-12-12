"""CNC データ収集ツールの起動。

例（32bit Python で実行）:
  python -m cnc_collector --backend focas --dll C:\\FOCAS2\\Fwlib32.dll
  python -m cnc_collector --backend fake          # CNC なしで動作確認

各オプションは環境変数でも指定できる（括弧内）。
"""

from __future__ import annotations

import argparse
import logging
import os
import struct
import sys

from pathlib import Path

from cnc_collector.api import make_server
from cnc_collector.backends import FakeBackend, FocasBackend
from cnc_collector.history import HistoryStore

logger = logging.getLogger("cnc_collector")

LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")

# 既定の履歴 DB: リポジトリ直下の data/cnc_history.db（起動フォルダに依存しない）
DEFAULT_DB = str(Path(__file__).resolve().parent.parent / "data" / "cnc_history.db")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    env = os.environ.get
    p = argparse.ArgumentParser(prog="cnc_collector", description="FOCAS2 で CNC からデータを取得するローカル HTTP サーバ")
    p.add_argument("--host", default=env("COLLECTOR_HOST", "127.0.0.1"), help="待ち受けアドレス (COLLECTOR_HOST)")
    p.add_argument("--port", type=int, default=int(env("COLLECTOR_PORT", "8800")), help="待ち受けポート (COLLECTOR_PORT)")
    p.add_argument(
        "--backend",
        choices=["focas", "fake"],
        default=env("COLLECTOR_BACKEND", "focas"),
        help="データ取得方法 (COLLECTOR_BACKEND)",
    )
    p.add_argument("--dll", default=env("FOCAS_DLL_PATH", "Fwlib32.dll"), help="Fwlib32.dll のパス (FOCAS_DLL_PATH)")
    p.add_argument("--cnc-host", default=env("CNC_HOST", "127.0.0.1"), help="CNC の IP アドレス (CNC_HOST)")
    p.add_argument("--cnc-port", type=int, default=int(env("CNC_PORT", "8193")), help="CNC の FOCAS ポート (CNC_PORT)")
    p.add_argument("--cnc-timeout", type=int, default=int(env("CNC_TIMEOUT", "10")), help="CNC 通信タイムアウト[秒] (CNC_TIMEOUT)")
    p.add_argument(
        "--db",
        default=env("COLLECTOR_DB", DEFAULT_DB),
        help="履歴を記録する SQLite ファイル。空文字で履歴を無効化 (COLLECTOR_DB)",
    )
    p.add_argument(
        "--record-interval",
        type=float,
        default=float(env("COLLECTOR_RECORD_INTERVAL", "10")),
        help="履歴を記録する間隔[秒]。0 で記録しない（検索は可能） (COLLECTOR_RECORD_INTERVAL)",
    )
    p.add_argument(
        "--retention-days",
        type=int,
        default=int(env("COLLECTOR_RETENTION_DAYS", "30")),
        help="履歴の保存日数。0 で削除しない (COLLECTOR_RETENTION_DAYS)",
    )
    p.add_argument(
        "--token",
        default=env("COLLECTOR_TOKEN", ""),
        help="認証トークン。設定するとすべての要求に Authorization: Bearer <トークン> が必要。"
        "ローカル以外で待ち受けるときは必須 (COLLECTOR_TOKEN)",
    )
    p.add_argument("--log-level", default=env("LOG_LEVEL", "INFO"), help="ログレベル (LOG_LEVEL)")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    logging.basicConfig(
        level=args.log_level.upper(),
        stream=sys.stderr,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    if args.host not in LOCAL_HOSTS:
        if not args.token:
            logger.error(
                "ローカル以外 (%s) で待ち受けるには認証トークンが必要です（--token または COLLECTOR_TOKEN）", args.host
            )
            raise SystemExit(2)
        logger.warning("ローカル以外 (%s) で待ち受けます（トークン認証あり。通信は暗号化されません）", args.host)

    if args.backend == "fake":
        backend = FakeBackend()
    else:
        bits = struct.calcsize("P") * 8
        logger.info("Python %s (%dbit)", sys.version.split()[0], bits)
        backend = FocasBackend(args.dll, args.cnc_host, args.cnc_port, args.cnc_timeout)

    history = HistoryStore(args.db) if args.db else None
    server = make_server(
        backend, args.host, args.port, history, args.record_interval, args.retention_days, token=args.token or None
    )
    logger.info("listening on http://%s:%d (%s)", args.host, server.server_port, backend.describe())
    if history:
        logger.info("history: %s (every %ss, keep %d days)", args.db, args.record_interval, args.retention_days)
    else:
        logger.info("history: disabled")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("stopping")
    finally:
        server.server_close()
        backend.close()
        if history:
            history.close()


if __name__ == "__main__":
    main()
