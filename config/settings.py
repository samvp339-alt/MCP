"""アプリケーション設定。

環境変数（およびプロジェクト直下の .env）から値を読み込む。
"""

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# .env があれば読み込む（既に設定済みの環境変数は上書きしない）
load_dotenv(PROJECT_ROOT / ".env")


@dataclass(frozen=True)
class Settings:
    server_name: str = os.getenv("MCP_SERVER_NAME", "my-mcp-server")
    version: str = "0.1.0"
    log_level: str = os.getenv("LOG_LEVEL", "INFO").upper()
    transport: str = os.getenv("MCP_TRANSPORT", "stdio")
    example_api_key: str | None = os.getenv("EXAMPLE_API_KEY") or None

    # CNC データ収集ツール
    cnc_collector: str = os.getenv("CNC_COLLECTOR", "http").lower()  # http / fake
    collector_url: str = os.getenv("COLLECTOR_URL", "http://127.0.0.1:8800")
    collector_timeout: float = float(os.getenv("COLLECTOR_TIMEOUT", "15"))
    collector_token: str | None = os.getenv("COLLECTOR_TOKEN") or None  # 収集ツールの認証トークン
    # 複数の機械を見るとき: 「機械名=収集ツールの URL」をカンマ区切り（例: 1号機=http://127.0.0.1:8800,2号機=http://127.0.0.1:8801）
    # 空なら COLLECTOR_URL の 1 台だけ（機械名なし）
    cnc_machines: str = os.getenv("CNC_MACHINES", "")

    # streamable-http で動かすときの待ち受けと認証（stdio では使わない）
    mcp_http_host: str = os.getenv("MCP_HTTP_HOST", "127.0.0.1")
    mcp_http_port: int = int(os.getenv("MCP_HTTP_PORT", "8000"))
    mcp_auth_token: str | None = os.getenv("MCP_AUTH_TOKEN") or None  # ローカル以外で待ち受けるときは必須

    # 参照データ（CSV）。結果にアラーム解説や PMC 信号名を付けるのに使う
    alarm_guide_path: str = os.getenv("ALARM_GUIDE_PATH", str(PROJECT_ROOT / "data" / "alarm_guide.csv"))
    pmc_signals_path: str = os.getenv("PMC_SIGNALS_PATH", str(PROJECT_ROOT / "data" / "pmc_signals.csv"))
    alarm_types_path: str = os.getenv("ALARM_TYPES_PATH", str(PROJECT_ROOT / "data" / "alarm_types.csv"))

    # 通知プロセス（my-mcp-notifier）
    notify_poll_interval: float = float(os.getenv("NOTIFY_POLL_INTERVAL", "10"))  # アラームを確認する間隔 [秒]
    notify_cooldown: float = float(os.getenv("NOTIFY_COOLDOWN", "300"))  # 同じコードを再通知しない時間 [秒]
    notify_down_after: float = float(os.getenv("NOTIFY_DOWN_AFTER", "300"))  # この秒数読めなければ監視停止を通知（0 で無効）
    notify_dir: str = os.getenv("NOTIFY_DIR", str(PROJECT_ROOT / "data" / "reports"))  # 空ならファイルに保存しない
    notify_webhook_url: str | None = os.getenv("NOTIFY_WEBHOOK_URL") or None
    notify_webhook_format: str = os.getenv("NOTIFY_WEBHOOK_FORMAT", "text").lower()  # text / teams
    notify_report_times: str = os.getenv("NOTIFY_REPORT_TIMES", "")  # 例: 08:00,20:00（空なら送らない）
    # 引き継ぎ・日報を最後に送った時刻（定時を逃したことの検出に使う。空なら記録しない）
    notify_state_path: str = os.getenv("NOTIFY_STATE_PATH", str(PROJECT_ROOT / "data" / "notifier_state.json"))


settings = Settings()
