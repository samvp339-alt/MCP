import threading

import pytest

from cnc_collector.api import make_server
from cnc_collector.backends import FakeBackend
from cnc_collector.history import HistoryStore
from src.cnc.reference import ReferenceData, set_reference


@pytest.fixture(autouse=True)
def empty_reference(tmp_path):
    """テストが data/ の CSV の内容に左右されないよう、既定は空の参照データにする。"""
    set_reference(ReferenceData(tmp_path / "no_alarm_guide.csv", tmp_path / "no_pmc_signals.csv"))
    yield
    set_reference(None)


@pytest.fixture
def reference_files(tmp_path):
    """CSV を書いて参照データに設定する。write(alarms_csv, signals_csv) で使う。"""

    def write(
        alarms: str = "code,title,cause,action\n",
        signals: str = "address,bit,name,comment\n",
        encoding="utf-8",
        types: str = "type,name,description\n",
    ):
        alarm_path = tmp_path / "alarm_guide.csv"
        signal_path = tmp_path / "pmc_signals.csv"
        types_path = tmp_path / "alarm_types.csv"
        alarm_path.write_text(alarms, encoding=encoding)
        signal_path.write_text(signals, encoding=encoding)
        types_path.write_text(types, encoding=encoding)
        set_reference(ReferenceData(alarm_path, signal_path, types_path))
        return alarm_path, signal_path

    return write


def _serve(server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


@pytest.fixture
def collector_service():
    """FakeBackend で CNC データ収集ツールを空きポートに起動し、(base_url, backend) を返す。"""
    backend = FakeBackend()
    server = _serve(make_server(backend, "127.0.0.1", 0))
    try:
        yield f"http://127.0.0.1:{server.server_port}", backend
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def collector_with_history():
    """履歴（メモリ上の SQLite）付きで収集ツールを起動し、(base_url, backend, server) を返す。

    自動記録はしない（record_interval=0）。記録は server.record_once() で行う。
    """
    backend = FakeBackend()
    history = HistoryStore(":memory:")
    server = _serve(make_server(backend, "127.0.0.1", 0, history=history))
    try:
        yield f"http://127.0.0.1:{server.server_port}", backend, server
    finally:
        server.shutdown()
        server.server_close()
        history.close()
