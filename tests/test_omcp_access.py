"""OMCP access control (external technical acceptance of 0.50.0, condition C-3): local only by default, opt-in bearer token that
fails closed, never shown. Register PR-05 (PR-06: empty token, the HTTP-app helper, duplicate headers)."""

from __future__ import annotations

import asyncio
import sys
import types

import duckdb
import pytest

from omop_etl import omcp_server as om

TOKEN = "t" * 20 + "-secret-0123456789"  # 38 characters


def _call(app, headers=(), scope_type="http"):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        sent.append(msg)

    scope = {"type": scope_type, "path": "/mcp", "headers": list(headers)}
    asyncio.run(app(scope, receive, send))
    return sent


async def _ok_app(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


def test_token_middleware_lets_only_the_right_bearer_through():
    app = om.BearerTokenMiddleware(_ok_app, TOKEN)
    assert _call(app, [(b"authorization", f"Bearer {TOKEN}".encode())])[0]["status"] == 200
    for headers in ([], [(b"authorization", b"Bearer wrong")], [(b"authorization", TOKEN.encode())],
                    [(b"authorization", f"Bearer {TOKEN}x".encode())], [(b"authorization", f"Basic {TOKEN}".encode())]):
        sent = _call(app, headers)
        assert sent[0]["status"] == 401 and TOKEN.encode() not in sent[1]["body"]
        assert (b"www-authenticate", b'Bearer realm="omcp"') in sent[0]["headers"]
    assert _call(app, [], scope_type="websocket") == [{"type": "websocket.close", "code": 1008}]
    assert TOKEN not in repr(app) and "<hidden>" in repr(app)


def test_lifespan_passes_through_without_a_token():
    seen = []

    async def app(scope, receive, send):
        seen.append(scope["type"])

    asyncio.run(om.BearerTokenMiddleware(app, TOKEN)({"type": "lifespan"}, None, None))
    assert seen == ["lifespan"]


def test_short_or_padded_tokens_are_refused_not_ignored(monkeypatch):
    for bad in ("short", " " + TOKEN, TOKEN + "\n"):
        with pytest.raises(om.OmcpAuthError) as e:
            om.resolve_auth_token(bad)
        assert bad.strip() not in str(e.value)
    monkeypatch.setenv(om.AUTH_TOKEN_ENV, "tooshort")
    with pytest.raises(om.OmcpAuthError):
        om.resolve_auth_token()
    monkeypatch.setenv(om.AUTH_TOKEN_ENV, TOKEN)
    assert om.resolve_auth_token() == TOKEN
    monkeypatch.delenv(om.AUTH_TOKEN_ENV)
    assert om.resolve_auth_token() is None


@pytest.fixture
def fake_server(monkeypatch, tmp_path):
    """build_fastmcp_server without the mcp package; records how it is run."""
    calls = {}

    class Server:
        def run(self, transport):
            calls["run"] = transport

        def streamable_http_app(self, host="127.0.0.1"):
            calls["app_host"] = host
            return _ok_app

        def sse_app(self, host="127.0.0.1"):
            return _ok_app

    monkeypatch.setattr(om, "build_fastmcp_server", lambda db_path, min_cell_count=5: Server())
    fake_uvicorn = types.ModuleType("uvicorn")
    fake_uvicorn.run = lambda app, host, port, log_level: calls.update(app=app, host=host, port=port)
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)
    monkeypatch.delenv(om.AUTH_TOKEN_ENV, raising=False)
    return calls


def test_default_is_stdio_with_no_listener(fake_server, tmp_path):
    om.serve_omcp(tmp_path / "x.duckdb")
    assert fake_server == {"run": "stdio"}


def test_http_is_loopback_only_unless_remote_is_allowed_with_a_token(fake_server, tmp_path, monkeypatch):
    db = tmp_path / "x.duckdb"
    with pytest.raises(om.OmcpAuthError, match="local-only"):
        om.serve_omcp(db, transport="streamable-http", host="0.0.0.0")
    with pytest.raises(om.OmcpAuthError, match="needs a token"):
        om.serve_omcp(db, transport="streamable-http", host="0.0.0.0", allow_remote=True)
    assert "host" not in fake_server  # nothing listened

    om.serve_omcp(db, transport="streamable-http")  # loopback without a token: allowed, no wrapper
    assert fake_server["host"] == "127.0.0.1" and fake_server["app"] is _ok_app

    monkeypatch.setenv(om.AUTH_TOKEN_ENV, TOKEN)
    om.serve_omcp(db, transport="streamable-http", host="0.0.0.0", allow_remote=True, port=9001)
    app = fake_server["app"]
    assert isinstance(app, om.BearerTokenMiddleware) and fake_server["host"] == "0.0.0.0" and fake_server["port"] == 9001
    assert fake_server["app_host"] == "0.0.0.0"
    assert _call(app)[0]["status"] == 401
    assert _call(app, [(b"authorization", f"Bearer {TOKEN}".encode())])[0]["status"] == 200


def test_cli_reads_the_token_from_the_environment_only_and_never_prints_it(fake_server, tmp_path, capsys):
    db = str(tmp_path / "x.duckdb")
    assert om.main([db, "--transport", "streamable-http", "--host", "0.0.0.0", "--allow-remote"]) == 2
    assert "OMCP_AUTH_TOKEN" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        om.main([db, "--token", TOKEN])  # no such option


def test_stdio_with_a_token_says_it_is_not_used(fake_server, tmp_path):
    with pytest.warns(UserWarning, match="not used"):
        om.serve_omcp(tmp_path / "x.duckdb", auth_token=TOKEN)


def test_real_mcp_server_builds_and_its_http_app_is_guarded(tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    pytest.importorskip("starlette")
    path = tmp_path / "c.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE person AS SELECT range AS person_id FROM range(10)")
    server = om.build_fastmcp_server(path)
    app = om.omcp_http_app(server, auth_token=TOKEN)
    assert isinstance(app, om.BearerTokenMiddleware)
    sent = _call(app)
    assert sent[0]["status"] == 401


def test_an_empty_token_argument_is_refused_not_a_way_to_switch_the_check_off(monkeypatch):
    monkeypatch.setenv(om.AUTH_TOKEN_ENV, TOKEN)
    with pytest.raises(om.OmcpAuthError, match="not a token"):
        om.resolve_auth_token("")
    assert om.resolve_auth_token(None) == TOKEN  # None means: use the environment
    monkeypatch.setenv(om.AUTH_TOKEN_ENV, "")
    assert om.resolve_auth_token() is None  # an empty variable is not set, as in a shell


def test_empty_token_argument_stops_the_server_before_it_listens(fake_server, tmp_path, monkeypatch):
    monkeypatch.setenv(om.AUTH_TOKEN_ENV, TOKEN)
    with pytest.raises(om.OmcpAuthError):
        om.serve_omcp(tmp_path / "x.duckdb", transport="streamable-http", auth_token="")
    assert "host" not in fake_server


def test_duplicate_authorization_headers_are_refused_in_either_order():
    app = om.BearerTokenMiddleware(_ok_app, TOKEN)
    good, bad = (b"authorization", f"Bearer {TOKEN}".encode()), (b"authorization", b"Bearer wrong")
    for headers in ([good, bad], [bad, good], [good, good], [good, (b"Authorization", f"Bearer {TOKEN}".encode())]):
        assert _call(app, headers)[0]["status"] == 401


def test_http_app_helper_follows_the_same_listen_rules_as_serve_omcp(fake_server, tmp_path, monkeypatch):
    server = om.build_fastmcp_server(tmp_path / "x.duckdb")
    with pytest.raises(om.OmcpAuthError, match="local-only"):
        om.omcp_http_app(server, host="0.0.0.0")
    with pytest.raises(om.OmcpAuthError, match="needs a token"):
        om.omcp_http_app(server, host="0.0.0.0", allow_remote=True)
    assert om.omcp_http_app(server) is _ok_app  # loopback without a token: allowed, as serve_omcp
    app = om.omcp_http_app(server, host="0.0.0.0", allow_remote=True, auth_token=TOKEN)
    assert isinstance(app, om.BearerTokenMiddleware) and fake_server["app_host"] == "0.0.0.0"
