"""Workstream C：认证会话、Web 边界/安全头、MCP 协议鉴权、审批配置与视觉 MIME。"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import http.client
import json
import logging
import os
import socket
import threading
import time
from datetime import timedelta
from http import HTTPStatus
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from momentum_agent import agent_app, approvals, auth, mcp_server
from momentum_agent.storage import SQLiteTaskStore
from momentum_agent.storage.sqlite import encode_dt
from momentum_agent.web import handlers as web_handlers
from momentum_agent.web import server as web_server


class _FakeHandler:
    def __init__(self, *, headers=None, client_address=("127.0.0.1", 12345), payload=None):
        self.headers = headers if headers is not None else {}
        self.client_address = client_address
        self._payload = payload if payload is not None else {}
        self.store = SimpleNamespace()
        self.status = None
        self.payload = None

    def read_json(self):
        return self._payload

    def send_json(self, payload, status=HTTPStatus.OK):
        self.status = int(status)
        self.payload = payload


def test_new_password_hash_format_and_legacy_200k_compatibility(monkeypatch):
    password = "Correct-Horse-Battery-9"
    hashed = auth.hash_password(password)
    assert hashed.startswith(f"pbkdf2_sha256${auth.PBKDF2_ITERATIONS}$")
    parts = hashed.split("$")
    assert len(parts) == 4 and parts[0] == "pbkdf2_sha256" and parts[1] == "600000"
    assert len(parts[2]) == 64 and len(parts[3]) == 64
    assert auth.verify_password(password, hashed) is True
    assert auth.verify_password("wrong", hashed) is False
    replacement = "0" if hashed[-1] != "0" else "1"
    tampered = hashed[:-1] + replacement
    assert tampered != hashed
    assert auth.verify_password(password, tampered) is False

    salt = os.urandom(32)
    key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000)
    legacy = f"pbkdf2:{salt.hex()}:{key.hex()}"
    assert auth.verify_password(password, legacy) is True
    assert auth.verify_password("wrong", legacy) is False

    calls = []
    original = auth.hashlib.pbkdf2_hmac

    def spy(name, password_bytes, salt_bytes, iterations, *args, **kwargs):
        calls.append((name, iterations))
        return original(name, password_bytes, salt_bytes, iterations, *args, **kwargs)

    monkeypatch.setattr(auth.hashlib, "pbkdf2_hmac", spy)
    assert auth.dummy_verify_password("anything") is False
    assert calls == [("sha256", auth.PBKDF2_ITERATIONS)]


def test_default_user_creation_does_not_log_plaintext_password(tmp_path, caplog):
    with caplog.at_level(logging.INFO):
        SQLiteTaskStore(tmp_path / "fresh-default-user.sqlite3")
    assert "password: momentum" not in caplog.text
    assert "momentum)" not in caplog.text


def test_login_missing_user_runs_dummy_verification(monkeypatch, tmp_path):
    store = SQLiteTaskStore(tmp_path / "dummy-login.sqlite3")
    calls = []

    def fake_verify(password, stored):
        calls.append((password, stored))
        return False

    monkeypatch.setattr(auth, "verify_password", fake_verify)
    assert store.login_user("no-such-user", "wrong-password") is None
    assert len(calls) == 1
    assert calls[0][0] == "wrong-password"
    assert calls[0][1] == auth._DUMMY_PASSWORD_HASH


def test_sqlite_sessions_store_token_hash_and_cleanup_expired(tmp_path):
    store = SQLiteTaskStore(tmp_path / "session-hash.sqlite3")
    store.register_user("alice", "Alice", auth.hash_password("session-password-1"))
    token = store.login_user("alice", "session-password-1")
    assert token
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with store._connect() as conn:
        rows = [row["token"] for row in conn.execute("SELECT token FROM sessions WHERE user_id = ?", ("alice",))]
    assert rows == [digest]
    assert token not in rows
    assert store.validate_session(token) == "alice"
    assert store.validate_session("not-a-real-token") is None

    expired_plain = "e" * 64
    expired_hash = auth.hash_token(expired_plain)
    past = encode_dt(auth.utcnow() - timedelta(days=1))
    with store._connect() as conn:
        conn.execute(
            "INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (expired_hash, "alice", past, past),
        )
    second_token = store.login_user("alice", "session-password-1")
    assert second_token
    with store._connect() as conn:
        remaining = {row["token"] for row in conn.execute("SELECT token FROM sessions WHERE user_id = ?", ("alice",))}
    assert expired_hash not in remaining, "登录时应清理已过期会话"
    assert digest in remaining
    assert auth.hash_token(second_token) in remaining

    # validate_session 也会拒绝并删除过期的会话记录
    expired2_plain = "f" * 64
    expired2_hash = auth.hash_token(expired2_plain)
    with store._connect() as conn:
        conn.execute(
            "INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (expired2_hash, "alice", past, past),
        )
    assert store.validate_session(expired2_plain) is None
    with store._connect() as conn:
        assert conn.execute("SELECT 1 FROM sessions WHERE token = ?", (expired2_hash,)).fetchone() is None

    store.logout_user(token)
    assert store.validate_session(token) is None
    with store._connect() as conn:
        assert conn.execute("SELECT 1 FROM sessions WHERE token = ?", (digest,)).fetchone() is None


def test_legacy_password_hash_is_upgraded_on_successful_login(tmp_path):
    store = SQLiteTaskStore(tmp_path / "legacy-password-upgrade.sqlite3")
    password = "legacy-login-password"
    salt = os.urandom(32)
    key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000)
    legacy_hash = f"pbkdf2:{salt.hex()}:{key.hex()}"
    store.register_user("legacy", "Legacy", legacy_hash)

    assert store.login_user("legacy", "wrong-password") is None
    with store._connect() as conn:
        unchanged = conn.execute(
            "SELECT password_hash FROM users WHERE id = ?", ("legacy",)
        ).fetchone()["password_hash"]
    assert unchanged == legacy_hash

    assert store.login_user("legacy", password) is not None
    with store._connect() as conn:
        upgraded = conn.execute(
            "SELECT password_hash FROM users WHERE id = ?", ("legacy",)
        ).fetchone()["password_hash"]
    assert upgraded.startswith(f"pbkdf2_sha256${auth.PBKDF2_ITERATIONS}$")
    assert auth.verify_password(password, upgraded) is True


def test_login_and_register_preserve_password_whitespace(monkeypatch):
    monkeypatch.delenv("MOMENTUM_TRUSTED_PROXIES", raising=False)
    monkeypatch.delenv("TRUSTED_PROXIES", raising=False)
    web_handlers._login_attempts.clear()
    try:
        seen_login = []
        handler = _FakeHandler(payload={"user_id": " alice ", "password": "  keep spaces  "})
        handler.store = SimpleNamespace(login_user=lambda user_id, password: seen_login.append((user_id, password)) or "tok")
        web_handlers.handle_login(handler)
        assert handler.status == HTTPStatus.OK
        assert seen_login == [("alice", "  keep spaces  ")]

        seen_hash = []
        registered = []

        def fake_hash(password):
            seen_hash.append(password)
            return "hashed-password"

        monkeypatch.setattr(auth, "hash_password", fake_hash)
        register_handler = _FakeHandler(payload={"user_id": "bob", "password": "  register spaces  "})
        register_handler.store = SimpleNamespace(
            register_user=lambda user_id, display_name, password_hash: registered.append(
                (user_id, display_name, password_hash)
            )
        )
        web_handlers.handle_register(register_handler)
        assert register_handler.status == HTTPStatus.OK
        assert seen_hash == ["  register spaces  "]
        assert registered == [("bob", "bob", "hashed-password")]
    finally:
        web_handlers._login_attempts.clear()


def test_strict_bearer_authorization_prefix_and_case():
    seen = []

    def validate(token):
        seen.append(token)
        return "alice" if token == "valid-token" else None

    handler = SimpleNamespace(
        headers={"Authorization": "bEaReR valid-token"},
        store=SimpleNamespace(validate_session=validate),
    )
    assert web_server._get_user_id(handler) == "alice"
    assert seen == ["valid-token"]

    for malformed in (
        "valid-token",
        "Basic valid-token",
        "Token valid-token",
        "Bearer",
        "Bearer ",
        "Bearer valid-token extra",
        "BearerX valid-token",
    ):
        seen.clear()
        handler.headers = {"Authorization": malformed}
        assert web_server._get_user_id(handler) is None, malformed
        assert seen == [], f"格式错误的 Authorization 不应进入会话查询：{malformed!r}"

    logout_seen = []
    logout_handler = _FakeHandler(headers={"Authorization": "bearer valid-token"})
    logout_handler.store = SimpleNamespace(logout_user=lambda token: logout_seen.append(token))
    web_handlers.handle_logout(logout_handler)
    assert logout_seen == ["valid-token"]
    web_handlers.handle_logout(_FakeHandler(headers={"Authorization": "Token valid-token"}))
    assert logout_seen == ["valid-token"]


def test_login_rate_limit_uses_forwarded_ip_only_for_trusted_proxy(monkeypatch):
    monkeypatch.delenv("MOMENTUM_TRUSTED_PROXIES", raising=False)
    monkeypatch.delenv("TRUSTED_PROXIES", raising=False)
    web_handlers._login_attempts.clear()
    try:
        def make_attempt(forwarded_for):
            headers = {"X-Forwarded-For": forwarded_for} if forwarded_for else {}
            handler = _FakeHandler(
                headers=headers,
                client_address=("127.0.0.1", 12345),
                payload={"user_id": "alice", "password": "wrong"},
            )
            handler.store = SimpleNamespace(login_user=lambda _user, _password: None)
            return handler

        for _ in range(web_handlers.MAX_LOGIN_ATTEMPTS):
            web_handlers.handle_login(make_attempt("203.0.113.5"))
        assert "127.0.0.1" in web_handlers._login_attempts
        assert "203.0.113.5" not in web_handlers._login_attempts, "未配置受信任代理时不得信任转发头"

        web_handlers._login_attempts.clear()
        monkeypatch.setenv("MOMENTUM_TRUSTED_PROXIES", "127.0.0.1,10.0.0.0/8")
        for _ in range(web_handlers.MAX_LOGIN_ATTEMPTS):
            handler = make_attempt("203.0.113.5, 10.0.0.7")
            web_handlers.handle_login(handler)
        assert "203.0.113.5" in web_handlers._login_attempts
        assert "127.0.0.1" not in web_handlers._login_attempts
        assert "10.0.0.7" not in web_handlers._login_attempts
        assert handler.status == HTTPStatus.TOO_MANY_REQUESTS
    finally:
        web_handlers._login_attempts.clear()


def _http_call(port: int, method: str, path: str, *, token=None, payload=None, headers=None, body=None):
    request_headers = dict(headers or {})
    if token is not None:
        request_headers["Authorization"] = f"Bearer {token}"
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request_headers.setdefault("Content-Type", "application/json")
    if body is not None:
        request_headers.setdefault("Content-Length", str(len(body)))
        if isinstance(body, str):
            body = body.encode("utf-8")
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, path, body=body, headers=request_headers)
        response = conn.getresponse()
        data = response.read()
        return response.status, {k.lower(): v for k, v in response.getheaders()}, data
    finally:
        conn.close()


@pytest.fixture
def api_env(tmp_path, monkeypatch):
    monkeypatch.delenv("MOMENTUM_TEST_MYSQL_URL", raising=False)
    database_path = tmp_path / "workstream-c.sqlite3"
    database_url = str(database_path)
    web_server._store_cache.pop(database_url, None)
    store = SQLiteTaskStore(database_path)
    store.register_user("alice", "Alice", auth.hash_password("server-password-1"))
    token = store.login_user("alice", "server-password-1")
    assert token
    handler_type = type("WorkstreamCServer", (web_server.MomentumHandler,), {"database_url": database_url})
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_type)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield SimpleNamespace(port=httpd.server_port, store=store, token=token, database_url=database_url)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
        web_server._store_cache.pop(database_url, None)


def test_security_headers_and_options(api_env):
    status, headers, _body = _http_call(api_env.port, "GET", "/login.html")
    assert status == HTTPStatus.OK
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["x-frame-options"] == "DENY"
    assert headers["referrer-policy"] == "no-referrer"

    status, headers, body = _http_call(api_env.port, "OPTIONS", "/api/tasks")
    assert status == HTTPStatus.NO_CONTENT
    assert body == b""
    allow = headers["allow"].upper()
    assert {"GET", "POST", "PUT", "OPTIONS"} <= {part.strip() for part in allow.split(",")}
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["x-frame-options"] == "DENY"


def test_strict_task_route_segment_matching(api_env):
    task = api_env.store.create_task("边界任务", user_id="alice")
    status, _headers, _body = _http_call(
        api_env.port, "GET", f"/api/tasks/{task.id}/with-subtasks", token=api_env.token
    )
    assert status == HTTPStatus.OK
    status, _headers, _body = _http_call(api_env.port, "GET", "/api/tasks/frequent", token=api_env.token)
    assert status == HTTPStatus.OK

    for method, path in (
        ("GET", f"/api/tasks/{task.id}/with-subtasks/extra"),
        ("GET", f"/api/tasks/{task.id}/extra/with-subtasks"),
        ("GET", f"/api/tasks/{task.id}/frequent"),
        ("GET", f"/api/tasks/{task.id}/with-subtasks/"),
        ("POST", f"/api/tasks/{task.id}/done/extra"),
        ("POST", f"/api/tasks/{task.id}/extra/done"),
        ("POST", f"/api/tasks/{task.id}/done/"),
        ("POST", f"/api/tasks/{task.id}/frequent"),
        ("PUT", f"/api/tasks/{task.id}/extra"),
        ("PUT", f"/api/tasks/{task.id}/done"),
    ):
        status, _headers, _body = _http_call(api_env.port, method, path, token=api_env.token, payload={})
        assert status == HTTPStatus.NOT_FOUND, (method, path, status)

    status, _headers, _body = _http_call(
        api_env.port, "PUT", f"/api/tasks/{task.id}", token=api_env.token, payload={"title": "边界任务已编辑"}
    )
    assert status == HTTPStatus.OK
    assert api_env.store.get_task_for_user(task.id, "alice").title == "边界任务已编辑"


def test_read_json_rejects_bad_json_and_invalid_content_length(api_env):
    status, _headers, body = _http_call(
        api_env.port, "POST", "/api/tasks", token=api_env.token, body=b"{not-json",
        headers={"Content-Type": "application/json", "Content-Length": "9"},
    )
    assert status == HTTPStatus.BAD_REQUEST
    assert "JSON" in json.loads(body.decode("utf-8"))["error"]

    status, _headers, body = _http_call(
        api_env.port, "POST", "/api/tasks", token=api_env.token, body=b"[]",
        headers={"Content-Type": "application/json", "Content-Length": "2"},
    )
    assert status == HTTPStatus.BAD_REQUEST
    assert "JSON" in json.loads(body.decode("utf-8"))["error"]

    for bad_length in ("-1", "abc", "+5", "1_0", "1, 0"):
        raw = (
            f"POST /api/tasks HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{api_env.port}\r\n"
            f"Authorization: Bearer {api_env.token}\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {bad_length}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        with socket.create_connection(("127.0.0.1", api_env.port), timeout=10) as client:
            client.sendall(raw)
            received = b""
            while True:
                chunk = client.recv(4096)
                if not chunk:
                    break
                received += chunk
        assert received.startswith(b"HTTP/1.1 400 "), received[:200]
        assert b"Content-Length" in received

    duplicate_headers = (
        f"POST /api/tasks HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{api_env.port}\r\n"
        f"Authorization: Bearer {api_env.token}\r\n"
        "Content-Type: application/json\r\n"
        "Content-Length: 2\r\n"
        "Content-Length: 2\r\n"
        "Connection: close\r\n\r\n"
        "{}"
    ).encode("ascii")
    with socket.create_connection(("127.0.0.1", api_env.port), timeout=10) as client:
        client.sendall(duplicate_headers)
        received = b""
        while True:
            chunk = client.recv(4096)
            if not chunk:
                break
            received += chunk
    assert received.startswith(b"HTTP/1.1 400 "), received[:200]

    short_body = (
        f"POST /api/tasks HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{api_env.port}\r\n"
        f"Authorization: Bearer {api_env.token}\r\n"
        "Content-Type: application/json\r\n"
        "Content-Length: 10\r\n"
        "Connection: close\r\n\r\n"
        "{}"
    ).encode("ascii")
    with socket.create_connection(("127.0.0.1", api_env.port), timeout=10) as client:
        client.sendall(short_body)
        client.shutdown(socket.SHUT_WR)
        received = b""
        while True:
            chunk = client.recv(4096)
            if not chunk:
                break
            received += chunk
    assert received.startswith(b"HTTP/1.1 400 "), received[:200]


def test_500_response_is_sanitized_and_put_auth_errors_are_handled(api_env, monkeypatch):
    def boom(_handler, _user_id):
        raise RuntimeError("internal-secret-detail")

    monkeypatch.setitem(web_server.MomentumHandler.GET_EXACT_ROUTES, "/api/_boom_c_test", boom)
    status, _headers, body = _http_call(api_env.port, "GET", "/api/_boom_c_test", token=api_env.token)
    text = body.decode("utf-8")
    assert status == HTTPStatus.INTERNAL_SERVER_ERROR
    assert "服务器错误" in text
    assert "internal-secret-detail" not in text
    assert "RuntimeError" not in text

    task = api_env.store.create_task("PUT 鉴权异常", user_id="alice")
    monkeypatch.setattr(
        web_server,
        "_require_auth",
        lambda _handler: (_ for _ in ()).throw(RuntimeError("auth-secret-detail")),
    )
    status, headers, body = _http_call(
        api_env.port, "PUT", f"/api/tasks/{task.id}", token=api_env.token, payload={"title": "不应成功"}
    )
    text = body.decode("utf-8")
    assert status == HTTPStatus.INTERNAL_SERVER_ERROR
    assert "服务器错误" in text
    assert "auth-secret-detail" not in text
    assert headers["x-content-type-options"] == "nosniff"


def test_mcp_tool_errors_are_is_error_true_and_sanitized(monkeypatch, tmp_path):
    import mcp.types as types

    store = SQLiteTaskStore(tmp_path / "mcp-c-errors.sqlite3")
    server = mcp_server.create_mcp_server(store, "default")

    async def boom(_ft, _arguments):
        raise RuntimeError("secret-internal-stack-detail")

    monkeypatch.setattr(mcp_server, "_invoke_function_tool", boom)
    handler = server.request_handlers[types.CallToolRequest]

    def call(name, arguments):
        req = types.CallToolRequest(
            method="tools/call",
            params=types.CallToolRequestParams(name=name, arguments=arguments),
        )
        return asyncio.run(handler(req)).root

    failed = call("create_task", {"title": "会失败的任务"})
    assert failed.isError is True
    assert "secret-internal-stack-detail" not in failed.content[0].text
    assert "RuntimeError" not in failed.content[0].text
    assert "失败" in failed.content[0].text

    unknown = call("nonexistent_tool_c", {})
    assert unknown.isError is True
    assert "未知工具" in unknown.content[0].text


def test_mcp_check_api_key_is_fail_closed_unless_explicitly_allowed(monkeypatch):
    for name in (
        "MOMENTUM_MCP_API_KEY",
        "MOMENTUM_MCP_ALLOW_NO_AUTH",
        "MOMENTUM_MCP_ALLOW_UNAUTHENTICATED",
        "MOMENTUM_ALLOW_NO_AUTH",
    ):
        monkeypatch.delenv(name, raising=False)
    assert mcp_server._check_api_key(None) is False
    assert mcp_server._check_api_key("anything") is False
    assert mcp_server._check_api_key("anything", allow_unauthenticated=True) is True
    assert mcp_server._check_api_key("anything", allow_no_auth=True) is True
    monkeypatch.setenv("MOMENTUM_MCP_ALLOW_NO_AUTH", "true")
    assert mcp_server._check_api_key("anything") is True
    monkeypatch.delenv("MOMENTUM_MCP_ALLOW_NO_AUTH", raising=False)
    assert mcp_server._check_api_key("right", expected="right") is True
    assert mcp_server._check_api_key("wrong", expected="right") is False
    assert mcp_server._check_api_key(None, expected="right") is False


def test_mcp_http_apps_fail_closed_without_key_or_explicit_allow(monkeypatch, tmp_path):
    from starlette.testclient import TestClient

    for name in (
        "MOMENTUM_MCP_API_KEY",
        "MOMENTUM_MCP_ALLOW_NO_AUTH",
        "MOMENTUM_MCP_ALLOW_UNAUTHENTICATED",
        "MOMENTUM_ALLOW_NO_AUTH",
    ):
        monkeypatch.delenv(name, raising=False)
    store = SQLiteTaskStore(tmp_path / "mcp-c-apps.sqlite3")
    server = mcp_server.create_mcp_server(store, "default")
    streamable = mcp_server.create_streamable_http_app(server)
    with TestClient(streamable) as client:
        response = client.post(
            "/mcp",
            headers={"Accept": "application/json, text/event-stream", "Content-Type": "application/json"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert response.status_code == 401
    sse_app = mcp_server.create_sse_app(server)
    with TestClient(sse_app) as client:
        assert client.get("/sse").status_code == 401
        assert client.post("/messages/", json={"jsonrpc": "2.0"}).status_code == 401


def test_mcp_invocation_offloads_sync_work_from_event_loop(monkeypatch, tmp_path):
    from agents import function_tool

    store = SQLiteTaskStore(tmp_path / "mcp-c-async.sqlite3")
    tool = next(tool for tool in mcp_server.build_all_tools(store, "default") if tool.name == "get_overview")
    captured = {}
    original = mcp_server._build_tool_invocation

    def spy(ft, arguments):
        captured["thread"] = threading.get_ident()
        return original(ft, arguments)

    monkeypatch.setattr(mcp_server, "_build_tool_invocation", spy)
    result = asyncio.run(mcp_server._invoke_function_tool(tool, {}))
    assert isinstance(result, str)
    assert captured["thread"] != threading.get_ident()

    @function_tool
    def slow_probe() -> str:
        """模拟阻塞型同步工具。"""
        time.sleep(0.25)
        return "slow-ok"

    async def scenario():
        task = asyncio.create_task(mcp_server._invoke_function_tool(slow_probe, {}))
        await asyncio.sleep(0.03)
        ticked_before_finish = not task.done()
        value = await task
        return ticked_before_finish, value

    ticked_before_finish, value = asyncio.run(scenario())
    assert ticked_before_finish is True, "同步工具执行期间不得阻塞 MCP 事件循环"
    assert value == "slow-ok"


def test_approval_gate_none_case_insensitive_and_unknown_tools_raise(monkeypatch, caplog):
    monkeypatch.setenv("MOMENTUM_APPROVAL_REQUIRED_TOOLS", "NoNe")
    assert approvals.gated_tools() == ()
    monkeypatch.setenv("MOMENTUM_APPROVAL_REQUIRED_TOOLS", "drop_task")
    assert approvals.gated_tools() == ("drop_task",)
    monkeypatch.setenv("MOMENTUM_APPROVAL_REQUIRED_TOOLS", "drop_task,ghost_tool")
    with caplog.at_level(logging.ERROR):
        with pytest.raises(ValueError, match="ghost_tool"):
            approvals.gated_tools()
    assert "ghost_tool" in caplog.text


def test_visual_image_mime_detection_by_magic_headers():
    def encoded(raw: bytes) -> str:
        return base64.b64encode(raw).decode("ascii")

    png = encoded(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    jpeg = encoded(b"\xff\xd8\xff\xe0" + b"\x00" * 16)
    webp = encoded(b"RIFF" + (12).to_bytes(4, "little") + b"WEBP" + b"\x00" * 12)
    assert agent_app._detect_image_mime(png) == "image/png"
    assert agent_app._detect_image_mime(jpeg) == "image/jpeg"
    assert agent_app._detect_image_mime(webp) == "image/webp"
    assert agent_app._detect_image_mime(encoded(b"plain bytes")) == "image/jpeg"
    assert agent_app._detect_image_mime(f"data:image/png;base64,{png}") == "image/png"


def test_repo_hygiene_cleanup():
    root = Path(__file__).resolve().parents[1]
    assert not (root / "src" / "momentum_agent" / "web.py").exists(), "死代码 web.py 应已删除"
    handoff = (root / "docs" / "HANDOFF_20261008.md").read_text(encoding="utf-8")
    assert "C:\\Users\\Lenovo\\OneDrive\\文档\\Momentum" not in handoff
    assert "Users\\Lenovo" not in handoff
    assert "/home/tian" not in handoff
    assert "/mnt/c/Users/Lenovo" not in handoff
    gitignore = (root / ".gitignore").read_text(encoding="utf-8")
    assert "tests/frontend/artifacts/" in gitignore
