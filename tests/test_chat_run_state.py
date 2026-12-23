"""服务端 RunState：中断落库、GET 查询与幂等续跑。"""
from __future__ import annotations

import asyncio
import json
import os
import threading
import urllib.error
import urllib.request
import uuid
from http import HTTPStatus
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor

import pytest

from momentum_agent import agent_app
from momentum_agent.storage import SQLiteTaskStore
from momentum_agent.web.server import MomentumHandler, _store_cache
from stub_provider import stub_provider  # noqa: F401


def _configure_stub_provider(monkeypatch, stub_provider) -> None:
    for name in (
        "OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL",
        "MOMENTUM_BASE_URL", "MOMENTUM_MODEL", "MOMENTUM_PROVIDER",
        "MOMENTUM_THINKING", "MOMENTUM_REASONING_EFFORT",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MOMENTUM_API_KEY", "stub-key")
    monkeypatch.setenv("MOMENTUM_BASE_URL", stub_provider.base_url)
    monkeypatch.setenv("MOMENTUM_MODEL", "stub-model")
    monkeypatch.setenv("MOMENTUM_DISABLE_TRACING", "true")
    monkeypatch.setenv("MOMENTUM_PROVIDER", "openai")
    from momentum_agent.config import load_provider_config

    resolved = load_provider_config({})
    assert resolved.base_url and resolved.base_url.startswith(stub_provider.base_url)


def _task_titles(store, user_id: str) -> list[str]:
    return [task.title for task in store.list_tasks(status=None, user_id=user_id)]


def _fresh_store(tmp_path, filename: str):
    mysql_dsn = os.environ.get("MOMENTUM_TEST_MYSQL_URL")
    if mysql_dsn:
        from backend_fixtures import fresh_mysql_store

        store = fresh_mysql_store()
        return store, mysql_dsn, None
    db_path = tmp_path / filename
    store = SQLiteTaskStore(db_path)
    return store, f"sqlite:///{db_path}", db_path


def _collect_after_disconnect(env, trigger_type: str) -> tuple[list[dict], str]:
    async def scenario():
        control = agent_app.ChatRunControl()
        events: list[dict] = []
        async for event in agent_app.run_agent_message_stream(
            env.database_url,
            "请执行任务",
            user_id=env.user_id,
            control=control,
        ):
            events.append(event)
            if event.get("type") == trigger_type:
                control.disconnected = True
        return events

    events = asyncio.run(scenario())
    run_id = next(event["run_id"] for event in events if event.get("type") == "run")
    return events, run_id


def _resume(env, run_id: str) -> list[dict]:
    async def scenario():
        return [
            event
            async for event in agent_app.run_agent_message_stream_resume(
                env.database_url, run_id, user_id=env.user_id
            )
        ]

    return asyncio.run(scenario())


@pytest.fixture
def run_env(monkeypatch, stub_provider, tmp_path):
    _configure_stub_provider(monkeypatch, stub_provider)
    store, database_url, db_path = _fresh_store(tmp_path, "chat-runs.sqlite3")
    user_id = f"run-{uuid.uuid4().hex[:8]}"
    agent_app.clear_conversation_history(user_id, store=store)
    try:
        yield SimpleNamespace(
            database_url=database_url,
            db_path=db_path,
            user_id=user_id,
            store=store,
            server=stub_provider.server,
        )
    finally:
        agent_app.clear_conversation_history(user_id, store=store)


def test_chat_run_store_lifecycle_user_isolation_and_atomic_claim(tmp_path):
    store, _database_url, _db_path = _fresh_store(tmp_path, "run-store.sqlite3")
    created = store.create_chat_run(
        "run-1",
        "alice",
        "你好",
        [{"role": "user", "content": "旧问题"}],
        state_json="initial-state",
    )
    assert created["status"] == "running"
    assert store.get_chat_run("run-1", user_id="bob") is None

    store.checkpoint_chat_run(
        "run-1",
        "alice",
        state_json="checkpoint-1",
        partial_output="部分输出",
        tool_events_json='[{"name":"create_task","status":"done"}]',
    )
    store.finish_chat_run(
        "run-1",
        "alice",
        status="interrupted",
        partial_output="部分输出",
        state_json="checkpoint-1",
        tool_events_json='[{"name":"create_task","status":"done"}]',
        error="已停止生成，可继续。",
    )
    assert store.get_chat_run("run-1", user_id="alice")["status"] == "interrupted"

    first = store.claim_chat_run_for_resume("run-1", user_id="alice")
    assert first is not None and first["status"] == "resuming"
    assert store.claim_chat_run_for_resume("run-1", user_id="alice") is None

    store.finish_chat_run(
        "run-1",
        "alice",
        status="completed",
        partial_output="完整回答",
        clear_state=True,
    )
    completed = store.get_chat_run("run-1", user_id="alice")
    assert completed["status"] == "completed"
    assert completed["state_json"] is None
    assert completed["completed_at"]
    assert completed["error"] is None
    assert store.claim_chat_run_for_resume("run-1", user_id="alice") is None

    store.create_chat_run("run-clear", "alice", "待清空", [])
    store.clear_chat_runs("alice")
    assert store.get_chat_run("run-clear", user_id="alice") is None


def test_chat_run_claim_is_atomic_across_connections(tmp_path):
    store, _database_url, _db_path = _fresh_store(tmp_path, "run-claim.sqlite3")
    store.create_chat_run("race-run", "alice", "你好", [], state_json="state")
    store.finish_chat_run(
        "race-run",
        "alice",
        status="interrupted",
        partial_output="部分",
        state_json="state",
    )
    workers = 8
    barrier = threading.Barrier(workers)

    def claim(_index):
        barrier.wait(timeout=5)
        return store.claim_chat_run_for_resume("race-run", user_id="alice")

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(claim, range(workers)))
    winners = [item for item in results if item is not None]
    assert len(winners) == 1, results
    assert winners[0]["status"] == "resuming"


def test_interrupted_after_tool_resumes_without_repeating_side_effect(run_env):
    run_env.server.script = [
        {"tool": {"name": "create_task", "arguments": {"title": "续跑只建一次的任务"}}},
        {"text": "续跑后的回答"},
        {"text": "续跑后的回答"},
    ]
    first_events, run_id = _collect_after_disconnect(run_env, "tool_end")
    assert any(event.get("type") == "tool_start" for event in first_events)
    interrupted = run_env.store.get_chat_run(run_id, user_id=run_env.user_id)
    assert interrupted is not None
    assert interrupted["status"] == "interrupted"
    assert interrupted["state_json"]
    tool_events = json.loads(interrupted["tool_events_json"])
    assert tool_events and tool_events[-1]["name"] == "create_task"
    assert _task_titles(run_env.store, run_env.user_id).count("续跑只建一次的任务") == 1

    resumed_events = _resume(run_env, run_id)
    assert any(event.get("type") == "run" and event.get("resumed") for event in resumed_events)
    assert resumed_events[-1] == {"type": "done"}
    text = "".join(event.get("text", "") for event in resumed_events if event.get("type") == "chunk")
    assert "续跑后的回答" in text
    assert _task_titles(run_env.store, run_env.user_id).count("续跑只建一次的任务") == 1
    resume_request = run_env.server.requests[-1]
    assert any(
        message.get("role") == "tool"
        for message in resume_request.get("messages", [])
        if isinstance(message, dict)
    ), "恢复请求必须携带此前工具结果，而不是从新对话重来"

    completed = run_env.store.get_chat_run(run_id, user_id=run_env.user_id)
    assert completed["status"] == "completed"
    assert completed["state_json"] is None
    history = agent_app.plain_chat_history(run_env.user_id, store=run_env.store)
    assert history[-1]["role"] == "assistant"
    assert "续跑后的回答" in history[-1]["content"]


def test_interrupted_partial_text_is_preserved_and_resumed(run_env):
    run_env.server.script = [
        {
            "text": "初始部分回答",
            "pieces": ["初始部分", "回答"],
            "delay": 0.15,
        },
        {"text": "续写完成", "pieces": ["续写", "完成"]},
        {"text": "续写完成", "pieces": ["续写", "完成"]},
    ]
    first_events, run_id = _collect_after_disconnect(run_env, "chunk")
    partial_chunks = [event["text"] for event in first_events if event.get("type") == "chunk"]
    assert partial_chunks
    interrupted = run_env.store.get_chat_run(run_id, user_id=run_env.user_id)
    assert interrupted["status"] == "interrupted"
    assert interrupted["partial_output"].startswith(partial_chunks[0])

    resumed_events = _resume(run_env, run_id)
    resumed_text = "".join(
        event.get("text", "") for event in resumed_events if event.get("type") == "chunk"
    )
    assert "续写完成" in resumed_text
    completed = run_env.store.get_chat_run(run_id, user_id=run_env.user_id)
    assert completed["status"] == "completed"
    assert completed["partial_output"].startswith(interrupted["partial_output"])
    assert "续写完成" in completed["partial_output"]
    history = agent_app.plain_chat_history(run_env.user_id, store=run_env.store)
    assert history[-1]["content"] == completed["partial_output"]


def _http_call(base_url, method, path, *, token=None, payload=None, timeout=40):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if payload is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(base_url + path, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as response:
        return response.code, response.read().decode("utf-8", "replace")


def _parse_sse(raw: str) -> list[dict]:
    events = []
    for line in raw.splitlines():
        if line.startswith("data:"):
            chunk = line[5:].strip()
            if chunk:
                events.append(json.loads(chunk))
    return events


@pytest.fixture
def run_http(monkeypatch, stub_provider, tmp_path):
    _configure_stub_provider(monkeypatch, stub_provider)
    store, database_url, database_path = _fresh_store(tmp_path, "chat-run-http.sqlite3")
    _store_cache.pop(database_url, None)
    handler_type = type("ChatRunHttpHandler", (MomentumHandler,), {"database_url": database_url})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_type)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    try:
        user_id = f"run-http-{uuid.uuid4().hex}"
        password = f"pw-{uuid.uuid4().hex}"
        status, raw = _http_call(
            base_url, "POST", "/api/register",
            payload={"user_id": user_id, "display_name": user_id, "password": password},
        )
        assert status == HTTPStatus.OK, raw
        status, raw = _http_call(
            base_url, "POST", "/api/login",
            payload={"user_id": user_id, "password": password},
        )
        assert status == HTTPStatus.OK, raw
        token = json.loads(raw)["token"]
        yield SimpleNamespace(
            base_url=base_url,
            token=token,
            user_id=user_id,
            database_path=database_path,
            database_url=database_url,
            store=store,
            server=stub_provider.server,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        _store_cache.pop(database_url, None)


def test_http_get_and_resume_run_endpoints_are_authenticated_and_idempotent(run_http):
    run_http.server.script = [
        {"tool": {"name": "create_task", "arguments": {"title": "HTTP 续跑只建一次"}}},
        {"text": "HTTP 续跑完成"},
        {"text": "HTTP 续跑完成"},
    ]
    async def create_interrupted():
        control = agent_app.ChatRunControl()
        events = []
        async for event in agent_app.run_agent_message_stream(
            run_http.database_url,
            "建一个任务",
            user_id=run_http.user_id,
            control=control,
        ):
            events.append(event)
            if event.get("type") == "tool_end":
                control.disconnected = True
        return events

    direct_events = asyncio.run(create_interrupted())
    run_id = next(event["run_id"] for event in direct_events if event.get("type") == "run")

    status, raw = _http_call(
        run_http.base_url, "GET", f"/api/chat/runs/{run_id}", token=run_http.token
    )
    assert status == HTTPStatus.OK, raw
    payload = json.loads(raw)
    assert payload["run"]["id"] == run_id
    assert payload["run"]["status"] == "interrupted"
    assert payload["run"]["resumable"] is True
    assert payload["run"]["tool_events"][-1]["name"] == "create_task"

    other_user = f"other-{uuid.uuid4().hex}"
    other_password = f"pw-{uuid.uuid4().hex}"
    assert _http_call(
        run_http.base_url, "POST", "/api/register",
        payload={"user_id": other_user, "display_name": other_user, "password": other_password},
    )[0] == HTTPStatus.OK
    status, raw = _http_call(
        run_http.base_url, "POST", "/api/login",
        payload={"user_id": other_user, "password": other_password},
    )
    other_token = json.loads(raw)["token"]
    assert _http_call(
        run_http.base_url, "GET", f"/api/chat/runs/{run_id}", token=other_token
    )[0] == HTTPStatus.NOT_FOUND
    assert _http_call(
        run_http.base_url, "POST", f"/api/chat/runs/{run_id}/resume",
        token=other_token, payload={},
    )[0] == HTTPStatus.NOT_FOUND

    status, raw = _http_call(
        run_http.base_url, "POST", f"/api/chat/runs/{run_id}/resume",
        token=run_http.token, payload={},
    )
    assert status == HTTPStatus.OK, raw
    events = _parse_sse(raw)
    assert any(event.get("type") == "run" and event.get("resumed") for event in events)
    assert events[-1] == {"type": "done"}
    text = "".join(event.get("text", "") for event in events if event.get("type") == "chunk")
    assert "HTTP 续跑完成" in text
    assert _task_titles(run_http.store, run_http.user_id).count("HTTP 续跑只建一次") == 1

    completed = run_http.store.get_chat_run(run_id, user_id=run_http.user_id)
    assert completed["status"] == "completed"
    assert _http_call(
        run_http.base_url, "POST", f"/api/chat/runs/{run_id}/resume",
        token=run_http.token, payload={},
    )[0] == HTTPStatus.CONFLICT
