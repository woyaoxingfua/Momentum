"""Provider 模型探测的 SSRF 防护与错误响应。"""
from __future__ import annotations

import json
import socket
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from momentum_agent.web import handlers


class _Store:
    def __init__(self, memory: dict[str, str]) -> None:
        self.memory = dict(memory)

    def get_all_memory(self, *, user_id=None) -> dict[str, str]:
        return dict(self.memory)


class _Handler:
    def __init__(self, base_url: str, *, server_address=None) -> None:
        self.store = _Store({"provider": "ollama", "api_base": base_url})
        self.status: int | None = None
        self.payload: dict | None = None
        if server_address is not None:
            self.server = SimpleNamespace(server_address=server_address)

    def send_json(self, payload, status=HTTPStatus.OK) -> None:
        self.status = int(status)
        self.payload = payload


@pytest.fixture(autouse=True)
def _isolate_provider_env(monkeypatch):
    from momentum_agent import config as config_module

    monkeypatch.setattr(config_module, "load_dotenv", lambda *args, **kwargs: False)
    for name in (
        "MOMENTUM_API_KEY", "OPENAI_API_KEY", "MOMENTUM_BASE_URL", "OPENAI_BASE_URL",
        "MOMENTUM_MODEL", "OPENAI_MODEL", "MOMENTUM_PROVIDER", "MOMENTUM_ALLOW_LOCAL_PROVIDER",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize(
    "base_url",
    [
        "file:///etc/passwd",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.8:11434",
        "http://10.255.255.1:11434",
        "http://192.168.1.20:11434",
        "http://172.16.5.4:11434",
        "http://127.0.0.1:11434",
        "http://localhost:11434",
        "http://[::1]:11434",
        "http://[::ffff:127.0.0.1]:11434",
        "http://169.254.169.254",
        "http://224.0.0.1:11434",
        "http://0.0.0.0:11434",
        "ftp://example.com/v1",
        "not a url",
        "http://",
    ],
)
def test_provider_models_rejects_blocked_targets_with_non_200(base_url, monkeypatch):
    def unexpected_connect(*args, **kwargs):
        raise AssertionError("被拒绝的目标不应发起任何网络连接")

    monkeypatch.setattr(socket, "create_connection", unexpected_connect)
    handler = _Handler(base_url)
    handlers.handle_provider_models(handler, "alice")
    assert handler.status == HTTPStatus.BAD_REQUEST, (base_url, handler.status, handler.payload)
    assert handler.payload is not None
    assert handler.payload["models"] == []
    assert handler.payload["error"]
    assert "Traceback" not in json.dumps(handler.payload, ensure_ascii=False)


def test_private_target_stays_blocked_even_with_local_whitelist(monkeypatch):
    monkeypatch.setenv("MOMENTUM_ALLOW_LOCAL_PROVIDER", "1")
    handler = _Handler("http://192.168.1.20:11434", server_address=("127.0.0.1", 8765))
    handlers.handle_provider_models(handler, "alice")
    assert handler.status == HTTPStatus.BAD_REQUEST
    assert handler.payload["models"] == []


def test_loopback_blocked_unless_env_whitelist_or_loopback_binding(monkeypatch):
    # 服务监听 0.0.0.0 且无白名单：127.0.0.1 必须拦截
    handler = _Handler("http://127.0.0.1:11434", server_address=("0.0.0.0", 8765))
    handlers.handle_provider_models(handler, "alice")
    assert handler.status == HTTPStatus.BAD_REQUEST

    # 服务仅绑定 loopback：允许回环目标，探测结果正常返回
    captured = {}

    def fake_fetch(url, timeout=5):
        captured["url"] = url
        return json.dumps({"models": [{"name": "llama3.2"}]}).encode("utf-8")

    monkeypatch.setattr(handlers, "_fetch_provider_probe_bytes", fake_fetch)
    handler = _Handler("http://127.0.0.1:11434/v1", server_address=("127.0.0.1", 8765))
    handlers.handle_provider_models(handler, "alice")
    assert handler.status == HTTPStatus.OK, handler.payload
    assert captured["url"] == "http://127.0.0.1:11434/api/tags"
    assert handler.payload == {"models": ["llama3.2"]}

    # 显式 env 白名单也允许回环（例如反代部署在同机）
    monkeypatch.setenv("MOMENTUM_ALLOW_LOCAL_PROVIDER", "1")
    captured.clear()
    handler = _Handler("http://127.0.0.1:11434", server_address=("0.0.0.0", 8765))
    handlers.handle_provider_models(handler, "alice")
    assert handler.status == HTTPStatus.OK, handler.payload
    assert captured["url"] == "http://127.0.0.1:11434/api/tags"


def test_hostname_resolving_to_loopback_or_private_is_blocked(monkeypatch):
    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    monkeypatch.setattr(handlers.socket, "getaddrinfo", fake_getaddrinfo)
    valid, reason = handlers._validate_provider_probe_base("http://evil.example", allow_loopback=False)
    assert not valid and reason

    def fake_private(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.1.2.3", port))]

    monkeypatch.setattr(handlers.socket, "getaddrinfo", fake_private)
    valid, reason = handlers._validate_provider_probe_base("http://evil.example", allow_loopback=True)
    assert not valid and reason


def test_upstream_failure_is_generic_non_200_without_internal_details(monkeypatch):
    def boom(url, timeout=5):
        raise RuntimeError("boom at C:\\secret\\internal.py")

    monkeypatch.setattr(handlers, "_fetch_provider_probe_bytes", boom)
    monkeypatch.setenv("MOMENTUM_ALLOW_LOCAL_PROVIDER", "1")
    handler = _Handler("http://127.0.0.1:11434")
    handlers.handle_provider_models(handler, "alice")
    assert handler.status == HTTPStatus.BAD_GATEWAY
    body = json.dumps(handler.payload, ensure_ascii=False)
    assert handler.payload["models"] == []
    assert "boom" not in body and "secret" not in body and "Traceback" not in body


def test_invalid_upstream_json_returns_502(monkeypatch):
    monkeypatch.setenv("MOMENTUM_ALLOW_LOCAL_PROVIDER", "1")
    monkeypatch.setattr(handlers, "_fetch_provider_probe_bytes", lambda url, timeout=5: b"not-json")
    handler = _Handler("http://127.0.0.1:11434")
    handlers.handle_provider_models(handler, "alice")
    assert handler.status == HTTPStatus.BAD_GATEWAY
    assert handler.payload["models"] == []


def _serve(handler_cls):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def test_real_local_probe_success_and_redirects_are_blocked(monkeypatch):
    class ModelsEndpoint(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            return

        def do_GET(self):
            if self.path == "/api/tags":
                body = json.dumps({"models": [{"name": "llama3.2"}, {"name": "qwen2.5"}]}).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(HTTPStatus.NOT_FOUND)
                self.send_header("Content-Length", "0")
                self.end_headers()

    class RedirectEndpoint(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            return

        def do_GET(self):
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
            self.send_header("Content-Length", "0")
            self.end_headers()

    monkeypatch.setenv("MOMENTUM_ALLOW_LOCAL_PROVIDER", "1")
    server, thread = _serve(ModelsEndpoint)
    try:
        handler = _Handler(f"http://127.0.0.1:{server.server_port}")
        handlers.handle_provider_models(handler, "alice")
        assert handler.status == HTTPStatus.OK, handler.payload
        assert handler.payload == {"models": ["llama3.2", "qwen2.5"]}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    redirect_server, redirect_thread = _serve(RedirectEndpoint)
    try:
        handler = _Handler(f"http://127.0.0.1:{redirect_server.server_port}")
        handlers.handle_provider_models(handler, "alice")
        assert handler.status == HTTPStatus.BAD_GATEWAY, handler.payload
        assert handler.payload["models"] == []
        assert "重定向" in handler.payload["error"]
    finally:
        redirect_server.shutdown()
        redirect_server.server_close()
        redirect_thread.join(timeout=5)


def test_dns_rebinding_after_validation_is_rejected_without_connecting(monkeypatch):
    answers = iter(["93.184.216.34", "127.0.0.1"])

    def rebinding_getaddrinfo(host, port, *args, **kwargs):
        address = next(answers)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]

    def unexpected_connect(*args, **kwargs):
        raise AssertionError("DNS 重绑定到回环地址后不得发起连接")

    monkeypatch.setattr(handlers.socket, "getaddrinfo", rebinding_getaddrinfo)
    monkeypatch.setattr(socket, "create_connection", unexpected_connect)
    handler = _Handler("http://rebind.example:11434")
    handlers.handle_provider_models(handler, "alice")
    assert handler.status == HTTPStatus.BAD_GATEWAY, handler.payload
    assert handler.payload["models"] == []


def test_pinned_probe_connects_validated_ip_and_preserves_host_header(monkeypatch):
    seen_host = {}
    real_getaddrinfo = socket.getaddrinfo

    class ModelsEndpoint(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            return

        def do_GET(self):
            seen_host["value"] = self.headers.get("Host")
            body = json.dumps({"models": [{"name": "pinned-model"}]}).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    def pinned_getaddrinfo(host, port, *args, **kwargs):
        if host == "provider.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setenv("MOMENTUM_ALLOW_LOCAL_PROVIDER", "1")
    monkeypatch.setattr(handlers.socket, "getaddrinfo", pinned_getaddrinfo)
    server, thread = _serve(ModelsEndpoint)
    try:
        handler = _Handler(f"http://provider.test:{server.server_port}")
        handlers.handle_provider_models(handler, "alice")
        assert handler.status == HTTPStatus.OK, handler.payload
        assert handler.payload == {"models": ["pinned-model"]}
        assert seen_host["value"] == f"provider.test:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
