import threading

import pytest

from cnc_collector.api import make_server
from cnc_collector.backends import FakeBackend


@pytest.fixture
def collector_service():
    """FakeBackend で CNC データ収集ツールを空きポートに起動し、(base_url, backend) を返す。"""
    backend = FakeBackend()
    server = make_server(backend, "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", backend
    finally:
        server.shutdown()
        server.server_close()
