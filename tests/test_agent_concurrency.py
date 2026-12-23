"""全局 client 移除与共享缓存/状态的多线程安全回归。"""
from __future__ import annotations

import asyncio
import inspect
import threading
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace

import pytest

from momentum_agent import agent_app
from momentum_agent.config import ProviderConfig
from momentum_agent.storage import SQLiteTaskStore
from momentum_agent.web import handlers as web_handlers
from momentum_agent.web.server import MomentumHandler, _store_cache


def _provider(index: int = 0, *, disable_tracing: bool = True) -> ProviderConfig:
    return ProviderConfig(
        api_key=f"key-{index}",
        base_url=f"https://provider-{index}.invalid/v1",
        model=f"model-{index}",
        disable_tracing=disable_tracing,
        thinking=None,
        reasoning_effort=None,
        provider="openai",
    )


def test_openai_chat_model_holds_client_and_run_never_sets_global_client(monkeypatch):
    import agents

    assert "set_default_openai_client" not in inspect.getsource(agent_app)
    from agents import OpenAIChatCompletionsModel
    assert "self._client = openai_client" in inspect.getsource(OpenAIChatCompletionsModel.__init__)

    class MemStore:
        def __init__(self):
            self.memory: dict[str, str] = {}

        def get_all_memory(self, *, user_id=None):
            return {"api_key": "key", "api_base": "https://provider.invalid/v1", "model": "m", "provider": "openai"}

        def get_memory(self, key, *, user_id=None):
            return self.memory.get((user_id, key))

        def set_memory(self, key, value, *, user_id=None):
            self.memory[(user_id, key)] = value

    def forbidden(*args, **kwargs):
        raise AssertionError("不允许再覆盖全局 OpenAI client")

    monkeypatch.setattr(agents, "set_default_openai_client", forbidden)
    run_configs = []

    class FakeRunner:
        @staticmethod
        async def run(_agent, _agent_input, **kwargs):
            run_configs.append(kwargs.get("run_config"))
            return SimpleNamespace(
                final_output="ok",
                to_input_list=lambda: [
                    {"role": "user", "content": "hi"},
                    {"role": "assistant", "content": "ok"},
                ],
            )

    monkeypatch.setattr(agents, "Runner", FakeRunner)
    monkeypatch.setattr(agent_app, "create_task_store", lambda _url: MemStore())
    monkeypatch.setattr(agent_app, "load_provider_config", lambda _memory: _provider(0))
    monkeypatch.setattr(agent_app, "build_openai_client", lambda _provider: object())
    monkeypatch.setattr(agent_app, "_build_agent", lambda *args, **kwargs: object())

    async def fake_guardrail():
        return object()

    monkeypatch.setattr(agent_app, "_build_input_guardrail", fake_guardrail)
    monkeypatch.setattr(agent_app, "_build_output_guardrail", fake_guardrail)
    monkeypatch.setattr(agent_app, "_make_hooks", lambda: object())
    agent_app._conversation_history.clear()
    try:
        reply = asyncio.run(agent_app.run_agent_message("sqlite:///unused", "hi", user_id="concurrent-user"))
    finally:
        agent_app._conversation_history.clear()
    assert reply == "ok"
    assert run_configs and run_configs[0].tracing_disabled is True


def test_openai_client_cache_is_thread_safe_and_isolated(monkeypatch):
    import openai

    class FakeAsyncOpenAI:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.api_key = kwargs.get("api_key")
            self.base_url = kwargs.get("base_url")

    monkeypatch.setattr(openai, "AsyncOpenAI", FakeAsyncOpenAI)
    with agent_app._openai_client_cache_lock:
        agent_app._openai_client_cache.clear()
    providers = [_provider(i) for i in range(4)]
    barrier = threading.Barrier(8)

    def build(index):
        barrier.wait(timeout=5)
        return index % 4, agent_app.build_openai_client(providers[index % 4])

    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(build, range(16)))
        by_index: dict[int, list] = {}
        for index, client in results:
            by_index.setdefault(index, []).append(client)
        for index, clients in by_index.items():
            assert len(clients) == 4
            assert all(client is clients[0] for client in clients), "同一配置必须复用同一个客户端"
            assert clients[0].api_key == f"key-{index}"
            assert clients[0].base_url == f"https://provider-{index}.invalid/v1"
        assert len({id(clients[0]) for clients in by_index.values()}) == 4
        assert len(agent_app._openai_client_cache) == 4
    finally:
        with agent_app._openai_client_cache_lock:
            agent_app._openai_client_cache.clear()


def test_agent_cache_is_thread_safe_and_isolated(monkeypatch, tmp_path):
    with agent_app._agent_cache_lock:
        agent_app._agent_cache.clear()
    store = SQLiteTaskStore(tmp_path / "agent-cache.sqlite3")
    providers = [_provider(i) for i in range(4)]
    clients = [object() for _ in range(4)]
    barrier = threading.Barrier(8)

    def build(index):
        index %= 4
        barrier.wait(timeout=5)
        return index, agent_app._build_agent(store, providers[index], clients[index], user_id="cache-user")

    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(build, range(16)))
        by_index: dict[int, list] = {}
        for index, agent in results:
            by_index.setdefault(index, []).append(agent)
        cached_agents = []
        for index, agents in by_index.items():
            assert len(agents) == 4
            assert all(agent is agents[0] for agent in agents), "同一配置应返回缓存中的同一个 agent"
            assert agents[0].model.model == f"model-{index}"
            assert agents[0].model._client is clients[index], "不同配置的请求不能串用 client"
            cached_agents.append(agents[0])
        assert len({id(agent) for agent in cached_agents}) == 4
        assert len(agent_app._agent_cache) == 4
    finally:
        with agent_app._agent_cache_lock:
            agent_app._agent_cache.clear()


def test_conversation_history_concurrent_local_turns_do_not_lose_updates():
    agent_app._conversation_history.clear()
    user = "concurrent-history"
    workers = 10
    turns_per_worker = 2
    barrier = threading.Barrier(workers)

    def record(index):
        barrier.wait(timeout=5)
        for step in range(turns_per_worker):
            agent_app._record_local_turn(
                user,
                f"question-{index}-{step}",
                f"answer-{index}-{step}",
            )

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(record, range(workers)))
        history = agent_app._get_history(user)
        assert len(history) == workers * turns_per_worker * 2
        questions = sorted(item["content"] for item in history if item.get("role") == "user")
        answers = sorted(item["content"] for item in history if item.get("role") == "assistant")
        expected_q = sorted(f"question-{i}-{s}" for i in range(workers) for s in range(turns_per_worker))
        expected_a = sorted(f"answer-{i}-{s}" for i in range(workers) for s in range(turns_per_worker))
        assert questions == expected_q
        assert answers == expected_a
    finally:
        agent_app._conversation_history.clear()


def test_conversation_history_reads_and_writes_are_isolated_per_user():
    agent_app._conversation_history.clear()
    users = [f"history-user-{i}" for i in range(4)]
    barrier = threading.Barrier(8)

    def exercise(index):
        user = users[index % len(users)]
        barrier.wait(timeout=5)
        for step in range(25):
            agent_app._save_history(user, [{"role": "user", "content": f"{user}:{index}:{step}"}])
            snapshot = agent_app._get_history(user)
            assert snapshot
            assert all(item["content"].startswith(user + ":") for item in snapshot)

    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(exercise, range(8)))
        for user in users:
            snapshot = agent_app._get_history(user)
            assert snapshot
            assert all(item["content"].startswith(user + ":") for item in snapshot)
    finally:
        agent_app._conversation_history.clear()


def test_store_cache_is_thread_safe_and_isolated(tmp_path):
    _store_cache.clear()
    paths = [tmp_path / f"store-cache-{index}.sqlite3" for index in range(4)]
    handlers_for_url = [SimpleNamespace(database_url=f"sqlite:///{path.as_posix()}") for path in paths]
    barrier = threading.Barrier(8)

    def get_store(index):
        index %= 4
        barrier.wait(timeout=5)
        return index, MomentumHandler.store.fget(handlers_for_url[index])

    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(get_store, range(16)))
        by_index: dict[int, list] = {}
        for index, store in results:
            by_index.setdefault(index, []).append(store)
            assert Path(store.db_path).resolve() == paths[index].resolve()
        for index, stores in by_index.items():
            assert len(stores) == 4
            assert all(store is stores[0] for store in stores)
        assert len(_store_cache) == 4
    finally:
        _store_cache.clear()


class _LoginHandler:
    def __init__(self, client_ip: str) -> None:
        self.client_address = (client_ip, 12345)
        self.store = SimpleNamespace(login_user=lambda _user, _password: None)
        self.status: int | None = None
        self.payload: dict | None = None

    def read_json(self):
        return {"user_id": "user", "password": "wrong"}

    def send_json(self, payload, status=HTTPStatus.OK):
        self.status = int(status)
        self.payload = payload


def test_login_attempts_lock_keeps_concurrent_failures_consistent():
    web_handlers._login_attempts.clear()
    client_ip = "203.0.113.77"
    workers = 8
    barrier = threading.Barrier(workers)

    def attempt(_index):
        barrier.wait(timeout=5)
        handler = _LoginHandler(client_ip)
        web_handlers.handle_login(handler)
        return handler.status

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            statuses = list(pool.map(attempt, range(workers)))
        assert all(status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.TOO_MANY_REQUESTS) for status in statuses)
        assert HTTPStatus.TOO_MANY_REQUESTS in statuses
        with web_handlers._login_attempts_lock:
            attempts, lockout_until, _seen = web_handlers._login_attempts[client_ip]
        assert attempts >= web_handlers.MAX_LOGIN_ATTEMPTS
        assert lockout_until > 0
    finally:
        web_handlers._login_attempts.clear()
