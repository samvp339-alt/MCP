"""CNC データの履歴を SQLite に記録・検索する。

収集ツールが一定間隔で CNC を読み、次の 2 種類を記録する。
- alarm_events   : アラームの発生と解除（同じアラームが続いている間は 1 行）
- spindle_samples: 主軸の実回転数のサンプル

時刻はローカル時刻の ISO 8601（例: 2026-11-30T10:15:00+09:00）で保存する。
同じ PC 上の MCP サーバと時刻表現をそろえているので、文字列のまま大小比較できる。
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS alarm_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    code        TEXT    NOT NULL,
    type        TEXT    NOT NULL,
    number      INTEGER NOT NULL,
    message     TEXT    NOT NULL,
    axis        TEXT,
    occurred_at TEXT    NOT NULL,
    cleared_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_alarm_events_occurred ON alarm_events(occurred_at);
CREATE INDEX IF NOT EXISTS idx_alarm_events_active   ON alarm_events(cleared_at);

CREATE TABLE IF NOT EXISTS spindle_samples (
    recorded_at TEXT    NOT NULL,
    name        TEXT    NOT NULL,
    actual_rpm  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_spindle_samples_time ON spindle_samples(recorded_at);
"""


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _key(code: str, axis: str | None) -> tuple[str, str]:
    return (code, axis or "")


class HistoryStore:
    """SQLite への記録と検索。スレッドをまたいで呼ばれてもよいようロックで保護する。"""

    def __init__(self, path: str) -> None:
        self.path = path
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # --- 記録 -----------------------------------------------------------------

    def record_alarms(self, alarms: list[dict], at: str) -> None:
        """現在のアラーム一覧を記録する。新しく出たものは追加、消えたものは解除時刻を入れる。"""
        current = {_key(a["code"], a.get("axis")): a for a in alarms}
        with self._lock:
            active = self._conn.execute(
                "SELECT id, code, axis FROM alarm_events WHERE cleared_at IS NULL"
            ).fetchall()
            active_keys = set()
            for row in active:
                key = _key(row["code"], row["axis"])
                active_keys.add(key)
                if key not in current:
                    self._conn.execute("UPDATE alarm_events SET cleared_at = ? WHERE id = ?", (at, row["id"]))
            for key, a in current.items():
                if key not in active_keys:
                    self._conn.execute(
                        "INSERT INTO alarm_events (code, type, number, message, axis, occurred_at)"
                        " VALUES (?, ?, ?, ?, ?, ?)",
                        (a["code"], a["type"], a["number"], a["message"], a.get("axis"), at),
                    )
            self._conn.commit()

    def record_spindles(self, spindles: list[dict], at: str) -> None:
        with self._lock:
            self._conn.executemany(
                "INSERT INTO spindle_samples (recorded_at, name, actual_rpm) VALUES (?, ?, ?)",
                [(at, s["name"], int(s["actual_rpm"])) for s in spindles],
            )
            self._conn.commit()

    def purge(self, retention_days: int) -> None:
        """保存期間を過ぎたデータを消す（発生中のアラームは消さない）。"""
        cutoff = (datetime.now().astimezone() - timedelta(days=retention_days)).isoformat(timespec="seconds")
        with self._lock:
            self._conn.execute("DELETE FROM spindle_samples WHERE recorded_at < ?", (cutoff,))
            self._conn.execute("DELETE FROM alarm_events WHERE cleared_at IS NOT NULL AND cleared_at < ?", (cutoff,))
            self._conn.commit()

    # --- 検索 -----------------------------------------------------------------

    def alarm_events(self, since: str, limit: int) -> list[dict]:
        """since 以降に発生・解除されたもの、および発生中のものを新しい順に返す。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT code, type, number, message, axis, occurred_at, cleared_at FROM alarm_events"
                " WHERE occurred_at >= ? OR cleared_at IS NULL OR cleared_at >= ?"
                " ORDER BY occurred_at DESC, id DESC LIMIT ?",
                (since, since, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def spindle_history(self, since: str, name: str | None, limit: int, until: str | None = None) -> dict:
        """since 以降（until があればその前まで）の主軸ごとの統計と、新しいものから limit 件のサンプル（古い順）を返す。"""
        where = "recorded_at >= ?"
        params: list = [since]
        if until:
            where += " AND recorded_at < ?"
            params.append(until)
        if name:
            where += " AND name = ?"
            params.append(name)
        with self._lock:
            stats = self._conn.execute(
                f"SELECT name, COUNT(*) AS samples, MIN(actual_rpm) AS min_rpm, MAX(actual_rpm) AS max_rpm,"
                f" ROUND(AVG(actual_rpm), 1) AS avg_rpm, MIN(recorded_at) AS first_at, MAX(recorded_at) AS last_at,"
                f" SUM(actual_rpm <> 0) AS running_samples,"
                f" ROUND(AVG(CASE WHEN actual_rpm <> 0 THEN actual_rpm END), 1) AS avg_running_rpm"
                f" FROM spindle_samples WHERE {where} GROUP BY name ORDER BY name",
                params,
            ).fetchall()
            samples = self._conn.execute(
                f"SELECT recorded_at, name, actual_rpm FROM spindle_samples WHERE {where}"
                f" ORDER BY recorded_at DESC LIMIT ?",
                [*params, limit],
            ).fetchall()
        return {"stats": [dict(r) for r in stats], "samples": [dict(r) for r in reversed(samples)]}
