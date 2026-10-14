import io
import json
import logging
import re
import uuid

from fastapi.testclient import TestClient

from rpg_gm_agents.api.app import create_app
from rpg_gm_agents.logging_utils import JsonFormatter, get_logger, log_event


def test_404_envelope_and_request_id():
    with TestClient(create_app()) as c:
        r = c.get("/api/v1/nothing")
        assert r.status_code == 404
        body = r.json()
        assert body["error"]["code"] == "not_found" and body["error"]["details"] == []
        assert body["request_id"] == r.headers["X-Request-ID"]
        uuid.UUID(body["request_id"])


def test_incoming_request_id_kept_only_if_uuid():
    with TestClient(create_app()) as c:
        good = str(uuid.uuid4())
        assert c.get("/healthz", headers={"X-Request-ID": good}).headers["X-Request-ID"] == good
        assert c.get("/healthz", headers={"X-Request-ID": "evil\nvalue"}).headers["X-Request-ID"] != "evil\nvalue"


def test_422_and_500_do_not_leak():
    app = create_app()

    @app.get("/api/v1/_q")
    def q(limit: int):
        return {}

    @app.get("/api/v1/_boom")
    def boom():
        raise RuntimeError("SECRET-SENTINEL /etc/passwd SELECT *")

    with TestClient(app, raise_server_exceptions=False) as c:
        r = c.get("/api/v1/_q", params={"limit": "SECRET-SENTINEL"})
        assert r.status_code == 422 and "SECRET-SENTINEL" not in r.text
        assert r.json()["error"]["details"][0]["field"] == "query.limit"
        r = c.get("/api/v1/_boom")
        assert r.status_code == 500 and r.json()["error"]["code"] == "internal_error"
        assert "SECRET" not in r.text and "passwd" not in r.text and "SELECT" not in r.text


def test_logs_are_json_utc_and_allowlisted():
    log = get_logger()
    buf = io.StringIO()
    h = logging.StreamHandler(buf)
    h.setFormatter(JsonFormatter())
    log.addHandler(h)
    try:
        log_event("x.y", "hello", status=200, authorization="Bearer SECRET-SENTINEL", prompt="SECRET-SENTINEL")
        with TestClient(create_app()) as c:
            c.get("/healthz", headers={"Authorization": "Bearer SECRET-SENTINEL"})
    finally:
        log.removeHandler(h)
    lines = [json.loads(line) for line in buf.getvalue().splitlines()]
    assert lines and all(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", l["timestamp"]) for l in lines)
    assert all({"level", "service", "event", "message"} <= set(l) for l in lines)
    assert "SECRET-SENTINEL" not in buf.getvalue()
    assert any(l["event"] == "http.request" and l["route"] == "/healthz" for l in lines)


def test_unknown_host_is_refused_with_the_common_error_envelope(monkeypatch):
    monkeypatch.setenv("GM_AGENTS_ALLOWED_HOSTS", "gm-agents.jdr.yvenat.eu,gm-agents.jdr.yvenat.eu:*")
    with TestClient(create_app(), base_url="http://127.0.0.1") as c:
        assert c.get("/healthz").status_code == 200
        assert c.get("/healthz", headers={"Host": "127.0.0.1:8000"}).status_code == 200
        assert c.get("/healthz", headers={"Host": "gm-agents.jdr.yvenat.eu"}).status_code == 200
        assert c.get("/healthz", headers={"Host": "gm-agents.jdr.yvenat.eu:443"}).status_code == 200
        for bad in ("evil.example", "gm-agents.jdr.yvenat.eu.evil.example", "localhost.evil.example", "evil.example:8000", ""):
            r = c.get("/healthz", headers={"Host": bad})
            assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request" and r.json()["request_id"], bad
