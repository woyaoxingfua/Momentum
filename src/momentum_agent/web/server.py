"""Web 服务器 — 轻量级 HTTP handler，路由分发到 handlers 模块。"""
from __future__ import annotations

import json
import re
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from ..logger import get_logger, init_from_env, request_context, log_api_request
from .utils import header_value, parse_bearer_token

log = get_logger("web")

# 按 database_url 缓存 store 实例，避免每次请求都新建数据库连接
_store_cache: dict[str, object] = {}
_store_cache_lock = threading.Lock()


def _get_user_id(handler: MomentumHandler) -> str | None:
    token = parse_bearer_token(header_value(getattr(handler, "headers", None), "Authorization"))
    if not token:
        return None
    return handler.store.validate_session(token)


def _require_auth(handler: MomentumHandler):
    user_id = _get_user_id(handler)
    if user_id is None:
        handler.send_json({"error": "请先登录"}, HTTPStatus.UNAUTHORIZED)
        return None
    return user_id


MAX_REQUEST_BODY = 2 * 1024 * 1024  # 2MB
MAX_BACKUP_SIZE_BYTES = 16 * 1024 * 1024  # 16 MiB for /api/import and /api/export


class _RequestBodyTooLarge(Exception):
    """Raised when a request exceeds the configured body limit."""

    def __init__(self, max_bytes: int) -> None:
        super().__init__(max_bytes)
        self.max_bytes = max_bytes


class _InvalidRequestBody(ValueError):
    """Raised when Content-Length or JSON body is malformed."""


class MomentumHandler(BaseHTTPRequestHandler):
    database_url: str
    _last_status: int = 200
    protocol_version = "HTTP/1.1"  # SSE 流式输出需要 HTTP/1.1
    BODY_DRAIN_TIMEOUT = 1.0
    MAX_BODY_DRAIN_BYTES = 32 * 1024 * 1024

    @property
    def store(self):
        with _store_cache_lock:
            store = _store_cache.get(self.database_url)
            if store is None:
                from ..storage import create_task_store
                store = create_task_store(self.database_url)
                _store_cache[self.database_url] = store
            return store

    def send_json(self, payload: dict[str, object], status: HTTPStatus = HTTPStatus.OK) -> None:
        self._last_status = status.value
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    SECURITY_HEADERS = (
        ("X-Content-Type-Options", "nosniff"),
        ("X-Frame-Options", "DENY"),
        ("Referrer-Policy", "no-referrer"),
        ("Permissions-Policy", "camera=(), microphone=(), geolocation=()"),
    )

    def end_headers(self) -> None:
        for name, value in self.SECURITY_HEADERS:
            self.send_header(name, value)
        super().end_headers()

    def send_error(self, status: HTTPStatus) -> None:
        self._last_status = status.value
        super().send_error(status)

    def do_OPTIONS(self) -> None:
        self._last_status = int(HTTPStatus.NO_CONTENT)
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Allow", "GET, POST, PUT, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def read_json(self, *, max_body_size: int = MAX_REQUEST_BODY) -> dict[str, object]:
        length_values = self.headers.get_all("Content-Length")
        if not length_values:
            length = 0
        else:
            if len(length_values) != 1:
                raise _InvalidRequestBody("Content-Length 无效。")
            raw_length = str(length_values[0]).strip()
            if not re.fullmatch(r"[0-9]+", raw_length, flags=re.ASCII):
                raise _InvalidRequestBody("Content-Length 无效。")
            try:
                length = int(raw_length)
            except (TypeError, ValueError):
                raise _InvalidRequestBody("Content-Length 无效。") from None
        if length == 0:
            return {}
        if length > max_body_size:
            raise _RequestBodyTooLarge(max_body_size)
        raw_bytes = self.rfile.read(length)
        if len(raw_bytes) != length:
            raise _InvalidRequestBody("请求体不是合法的 JSON。")
        try:
            raw = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            raise _InvalidRequestBody("请求体不是合法的 UTF-8 JSON。") from None
        try:
            value = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            raise _InvalidRequestBody("请求体不是合法的 JSON。") from None
        if not isinstance(value, dict):
            raise _InvalidRequestBody("请求体必须是 JSON 对象。")
        return value

    def _drain_unread_body(self) -> None:
        """在返回 413 后尽量读完未消费的请求体，避免 Windows 关闭带未读数据
        的套接字时触发 RST，导致客户端还没读到 413 响应就收到连接中止。"""
        length_values = (
            self.headers.get_all("Content-Length")
            if hasattr(self.headers, "get_all")
            else None
        )
        if not length_values:
            return
        if len(length_values) != 1:
            return
        raw_length = str(length_values[0]).strip()
        if not re.fullmatch(r"[0-9]+", raw_length, flags=re.ASCII):
            return
        try:
            remaining = int(raw_length)
        except (TypeError, ValueError):
            return
        remaining = min(remaining, self.MAX_BODY_DRAIN_BYTES)
        if remaining <= 0:
            return
        deadline = time.monotonic() + self.BODY_DRAIN_TIMEOUT
        try:
            while remaining > 0:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self.connection.settimeout(max(0.01, min(left, self.BODY_DRAIN_TIMEOUT)))
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass

    def log_message(self, format: str, *args: object) -> None:
        log.debug("http: " + format % args)

    # ── GET ──────────────────────────────────────────────────────

    # ── 静态文件路由表 ─────────────────────────────────────────────
    STATIC_MAP = {
        "/": ("landing.html", "text/html; charset=utf-8"),
        "/landing.html": ("landing.html", "text/html; charset=utf-8"),
        "/app": ("index.html", "text/html; charset=utf-8"),
        "/login.html": ("login.html", "text/html; charset=utf-8"),
        "/stats.html": ("stats.html", "text/html; charset=utf-8"),
        "/app.css": ("app.css", "text/css; charset=utf-8"),
        "/manifest.json": ("manifest.json", "application/manifest+json; charset=utf-8"),
        "/icon.svg": ("icon.svg", "image/svg+xml"),
        "/sw.js": ("sw.js", "application/javascript; charset=utf-8"),
    }

    def _send_static_or_none(self, path: str) -> bool:
        from . import handlers
        import os
        if path in self.STATIC_MAP:
            name, ct = self.STATIC_MAP[path]
            handlers.send_static(self, name, ct)
            return True
        if path.startswith("/js/"):
            filename = os.path.basename(path)
            if not filename or ".." in filename or filename.startswith("."):
                return False
            if not filename.endswith((".js", ".mjs")):
                return False
            handlers.send_static(self, f"js/{filename}", "text/javascript; charset=utf-8")
            return True
        return False

    # 类级别路由表，避免每次请求都重建字典
    from . import handlers as _handlers

    GET_EXACT_ROUTES = {
        "/api/tags": _handlers.handle_get_all_tags,
        "/api/heartbeat/config": _handlers.handle_get_heartbeat_config,
        "/api/heartbeat/suggestion": _handlers.handle_get_heartbeat_suggestion,
        "/api/user/location": _handlers.handle_get_user_location,
        "/api/preferences": _handlers.handle_get_preferences,
        "/api/export": _handlers.handle_export,
        "/api/advice": _handlers.handle_advice,
        "/api/review": _handlers.handle_review,
        "/api/provider/models": _handlers.handle_provider_models,
        "/api/config": _handlers.handle_get_config,
        "/api/stats": _handlers.handle_get_stats,
        "/api/notifications/upcoming": _handlers.handle_get_upcoming_notifications,
        "/api/focus/stats": _handlers.handle_get_focus_stats,
        "/api/approvals": _handlers.handle_list_approvals,
        "/api/chat/history": _handlers.handle_chat_history,
    }

    GET_PREFIX_ROUTES = {
        "subtasks": _handlers.handle_get_subtasks,
        "with-subtasks": _handlers.handle_get_task_with_subtasks,
        "dependencies": _handlers.handle_get_dependencies,
        "dependents": _handlers.handle_get_dependents,
        "relations": _handlers.handle_get_task_relations,
        "is-blocked": _handlers.handle_is_task_blocked,
        "frequent": _handlers.handle_frequent_tasks,
    }

    POST_PUBLIC_ROUTES = {
        "/api/register": _handlers.handle_register,
        "/api/login": _handlers.handle_login,
        "/api/logout": _handlers.handle_logout,
    }

    POST_EXACT_ROUTES = {
        "/api/tasks": _handlers.handle_create_task,
        "/api/plan": _handlers.handle_create_plan,
        "/api/change-password": _handlers.handle_change_password,
        "/api/batch/update-status": _handlers.handle_batch_update_status,
        "/api/batch/add-tags": _handlers.handle_batch_add_tags,
        "/api/heartbeat/config": _handlers.handle_set_heartbeat_config,
        "/api/user/location": _handlers.handle_set_user_location,
        "/api/preferences": _handlers.handle_set_preferences,
        "/api/chat": _handlers.handle_chat,
        "/api/chat/stream": _handlers.handle_chat_stream,
        "/api/chat/clear": _handlers.handle_chat_clear,
        "/api/config": _handlers.handle_set_config,
        "/api/import": _handlers.handle_import,
        "/api/focus/start": _handlers.handle_start_focus,
        "/api/frequent/recreate": _handlers.handle_recreate_frequent_task,
        "/api/focus/finish": _handlers.handle_finish_focus,
        "/api/approvals/approve": _handlers.handle_approve_approval,
        "/api/approvals/reject": _handlers.handle_reject_approval,
    }

    POST_PREFIX_ROUTES = {
        "done": _handlers.handle_done_task,
        "postpone": _handlers.handle_postpone_task,
        "drop": _handlers.handle_drop_task,
        "start": _handlers.handle_start_task,
        "reopen": _handlers.handle_reopen_task,
        "subtasks": _handlers.handle_create_subtask,
        "bulk-subtasks": _handlers.handle_bulk_create_subtasks,
        "dependencies": _handlers.handle_add_dependency,
        "relations": _handlers.handle_add_task_relation,
    }

    @staticmethod
    def _task_id_path(path: str) -> bool:
        parts = path.split("/")
        return len(parts) == 4 and parts[0] == "" and parts[1] == "api" and parts[2] == "tasks" and bool(parts[3])

    @staticmethod
    def _task_action_route(path: str):
        parts = path.split("/")
        if len(parts) == 5 and parts[0] == "" and parts[1] == "api" and parts[2] == "tasks" and parts[3] and parts[4]:
            return parts[4]
        return None

    @staticmethod
    def _chat_run_id_route(path: str):
        parts = path.split("/")
        if (
            len(parts) == 5
            and parts[:4] == ["", "api", "chat", "runs"]
            and parts[4]
        ):
            return parts[4]
        return None

    @staticmethod
    def _chat_run_resume_route(path: str):
        parts = path.split("/")
        if (
            len(parts) == 6
            and parts[:4] == ["", "api", "chat", "runs"]
            and parts[4]
            and parts[5] == "resume"
        ):
            return parts[4]
        return None

    def do_GET(self):
        t0 = time.time()
        parsed = urlparse(self.path)
        path = parsed.path
        with request_context():
            try:
                # 静态文件 — 无需认证
                if self._send_static_or_none(path):
                    return

                # API — 需要认证
                user_id = _require_auth(self)
                if user_id is None:
                    return

                query = parse_qs(parsed.query)

                if path == "/api/tasks":
                    if "q" in query:
                        self._handlers.handle_search_tasks(self, query["q"][0], user_id)
                    elif "tag" in query:
                        self._handlers.handle_get_tasks_by_tag(self, query["tag"][0], user_id)
                    else:
                        self._handlers.handle_list_tasks(
                            self,
                            query.get("status", ["todo"])[0],
                            user_id,
                            sort=query.get("sort", ["default"])[0],
                        )
                elif path == "/api/weather":
                    self._handlers.handle_get_weather(self, user_id, parsed)
                elif path == "/api/location":
                    self._handlers.handle_get_location(self, user_id, parsed)
                elif path == "/api/cities/search":
                    self._handlers.handle_search_cities(self, parsed)
                elif path == "/api/me":
                    self.send_json({"user_id": user_id})
                elif path == "/api/provider":
                    self._handlers.handle_provider(self, user_id)
                elif path == "/api/tasks/frequent":
                    self._handlers.handle_frequent_tasks(self, path, user_id)
                elif self._chat_run_id_route(path) is not None:
                    self._handlers.handle_get_chat_run(
                        self, self._chat_run_id_route(path), user_id
                    )
                elif path in self.GET_EXACT_ROUTES:
                    self.GET_EXACT_ROUTES[path](self, user_id)
                else:
                    action = self._task_action_route(path)
                    if action is not None and action in self.GET_PREFIX_ROUTES and action != "frequent":
                        self.GET_PREFIX_ROUTES[action](self, path, user_id)
                    else:
                        self.send_error(HTTPStatus.NOT_FOUND)
            except _InvalidRequestBody as exc:
                try:
                    self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                except Exception:
                    pass
            except Exception:
                log.exception("GET %s failed", parsed.path)
                try:
                    self.send_json({"error": "服务器错误：请稍后重试。"}, HTTPStatus.INTERNAL_SERVER_ERROR)
                except Exception:
                    pass
            finally:
                log_api_request("GET", parsed.path, self._last_status or 200, (time.time() - t0) * 1000)

    # ── POST ──────────────────────────────────────────────────────

    def do_POST(self) -> None:
        t0 = time.time()
        parsed = urlparse(self.path)
        with request_context():
            try:
                path = parsed.path

                # 认证端点 — 无需认证
                if path in self.POST_PUBLIC_ROUTES:
                    self.POST_PUBLIC_ROUTES[path](self)
                    return

                # 其他端点 — 需要认证
                user_id = _require_auth(self)
                if user_id is None:
                    return

                if path in self.POST_EXACT_ROUTES:
                    self.POST_EXACT_ROUTES[path](self, user_id)
                elif self._chat_run_resume_route(path) is not None:
                    self._handlers.handle_resume_chat_run(
                        self, self._chat_run_resume_route(path), user_id
                    )
                else:
                    action = self._task_action_route(path)
                    if action is not None and action in self.POST_PREFIX_ROUTES:
                        self.POST_PREFIX_ROUTES[action](self, path, user_id)
                    else:
                        self.send_error(HTTPStatus.NOT_FOUND)
            except _RequestBodyTooLarge as exc:
                self.close_connection = True
                try:
                    self.send_json(
                        {"error": f"请求体过大，最大 {exc.max_bytes // 1024 // 1024} MiB ({exc.max_bytes:,} bytes)"},
                        HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    )
                finally:
                    self._drain_unread_body()
            except _InvalidRequestBody as exc:
                try:
                    self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                except Exception:
                    pass
            except Exception:
                log.exception("POST %s failed", parsed.path)
                try:
                    self.send_json({"error": "服务器错误：请稍后重试。"}, HTTPStatus.INTERNAL_SERVER_ERROR)
                except Exception:
                    pass
            finally:
                log_api_request("POST", parsed.path, self._last_status or 200, (time.time() - t0) * 1000)

    # ── PUT ──────────────────────────────────────────────────────

    def do_PUT(self) -> None:
        from . import handlers
        t0 = time.time()
        parsed = urlparse(self.path)
        with request_context():
            try:
                user_id = _require_auth(self)
                if user_id is None:
                    return
                path = parsed.path
                # PUT /api/tasks/<id> 编辑任务；需排除 POST 专用的 action 后缀
                if self._task_id_path(path) and path.split("/")[3] not in self.POST_PREFIX_ROUTES:
                    handlers.handle_edit_task(self, path, user_id)
                else:
                    self.send_error(HTTPStatus.NOT_FOUND)
            except _RequestBodyTooLarge as exc:
                self.close_connection = True
                try:
                    self.send_json(
                        {"error": f"请求体过大，最大 {exc.max_bytes // 1024 // 1024} MiB ({exc.max_bytes:,} bytes)"},
                        HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    )
                finally:
                    self._drain_unread_body()
            except _InvalidRequestBody as exc:
                try:
                    self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                except Exception:
                    pass
            except Exception:
                log.exception("PUT %s failed", parsed.path)
                try:
                    self.send_json({"error": "服务器错误：请稍后重试。"}, HTTPStatus.INTERNAL_SERVER_ERROR)
                except Exception:
                    pass
            finally:
                log_api_request("PUT", parsed.path, self._last_status or 200, (time.time() - t0) * 1000)


def run_server(database_url: str, *, host: str = "127.0.0.1", port: int = 8765) -> None:
    init_from_env()
    from ..storage import create_task_store
    create_task_store(database_url)
    handler = type("ConfiguredMomentumHandler", (MomentumHandler,), {"database_url": database_url})
    server = ThreadingHTTPServer((host, port), handler)
    log.info("server listening at http://%s:%s", host, port)
    print(f"Momentum Task Agent running at http://{host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("server stopped by user")
        print("\nServer stopped.")
    finally:
        server.server_close()
