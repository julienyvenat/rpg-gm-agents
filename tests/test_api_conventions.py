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
        log_event("tool.call", status=200, authorization="Bearer SECRET-SENTINEL", prompt="SECRET-SENTINEL")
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


# ---------- logs : aucun message libre (rpg-kit 05) ----------
SENTINEL = "SECRET-SENTINEL"


def test_every_logged_event_has_a_fixed_message():
    from pathlib import Path
    from rpg_gm_agents.logging_utils import MESSAGES
    src = Path(__file__).resolve().parents[1] / "rpg_gm_agents"
    used = {m for f in src.rglob("*.py") for m in re.findall(r'log_event\(\s*"([^"]+)"', f.read_text(encoding="utf-8"))}
    assert used and used <= set(MESSAGES), used - set(MESSAGES)


def capture(fn):
    buf = io.StringIO()
    h = logging.StreamHandler(buf)
    h.setFormatter(JsonFormatter())
    log = get_logger()
    log.addHandler(h)
    lib = logging.getLogger("httpx")
    lib.addHandler(h)
    try:
        fn()
    finally:
        log.removeHandler(h)
        lib.removeHandler(h)
    return [json.loads(line) for line in buf.getvalue().splitlines()]


def test_log_messages_are_fixed_never_free_text():
    def emit():
        get_logger().warning("Bearer %s in a free message", SENTINEL)  # message libre : jamais écrit
        log_event("tool.call", tool="get_entity", ok=True, prompt=SENTINEL)
        logging.getLogger("httpx").warning("GET https://hub.test/?token=%s", SENTINEL)

    lines = capture(emit)
    assert len(lines) == 3 and SENTINEL not in json.dumps(lines)
    assert all(re_ts(l["timestamp"]) and {"level", "service", "event", "message"} <= set(l) for l in lines)
    free, tool, lib = lines
    assert tool["event"] == "tool.call" and tool["message"] == "Tool call completed" and tool["tool"] == "get_entity"
    assert free["event"] == lib["event"] == "library_event" and free["message"] == lib["message"] == "Library event"


def re_ts(value: str) -> bool:
    return re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", value) is not None
