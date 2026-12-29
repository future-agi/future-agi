"""Thread-local ClickHouse client lifecycle for session label reads."""

import threading
from unittest.mock import Mock


def test_session_reader_reuses_client_per_thread_and_isolates_threads(monkeypatch):
    from tracer.services.clickhouse.v2 import trace_session_dict_reader as reader

    cfg = {
        "server_enforced_readonly": False,
        "host": "clickhouse",
        "http_port": 8123,
        "tcp_port": 9000,
        "user": "default",
        "password": "",
        "database": "default",
    }
    clients = []

    def create_client(**kwargs):
        client = Mock()
        clients.append(client)
        return client

    monkeypatch.setattr(reader, "get_v2_config", lambda: cfg)
    monkeypatch.setattr(reader, "current_settings", lambda: {})
    monkeypatch.setattr(
        "tracer.services.clickhouse.application_read_transport.create_application_read_http_client",
        create_client,
    )
    reader._reset_client()

    main_client = reader._get_client()
    assert reader._get_client() is main_client

    result = []

    def worker():
        first = reader._get_client()
        result.extend((first, reader._get_client()))

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join(timeout=5)

    assert not thread.is_alive()
    assert result[0] is result[1]
    assert result[0] is not main_client
    assert len(clients) == 2
    reader._reset_client()
