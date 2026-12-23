"""对话 Agent 的动态时间、有界缓存、提示词工具一致性、Guardrails 与异步回退回归。"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import re
from types import SimpleNamespace

import pytest

from momentum_agent import agent_app
from momentum_agent.config import ProviderConfig
from momentum_agent.storage import SQLiteTaskStore


def _provider(index: int = 0, *, api_key: str | None = None) -> ProviderConfig:
    return ProviderConfig(
        api_key=api_key if api_key is not None else f"key-{index}",
        base_url=f"https://provider-{index}.invalid/v1",
        model=f"model-{index}",
        disable_tracing=True,
        thinking=None,
        reasoning_effort=None,
        provider="openai",
    )


def _clear_caches():
    with agent_app._agent_cache_lock:
        agent_app._agent_cache.clear()
    with agent_app._openai_client_cache_lock:
        agent_app._openai_client_cache.clear()


def test_agent_instructions_are_dynamic_callbacks_with_live_time_and_user(monkeypatch, tmp_path):
    store = SQLiteTaskStore(tmp_path / "dynamic-instructions.sqlite3")
    ticks = iter(["2026-01-01 09:00 UTC"] + ["2030-12-31 23:59 UTC"] * 10)
    monkeypatch.setattr(agent_app, "_now_time_string", lambda: next(ticks))
    _clear_caches()
    try:
        agent = agent_app._build_agent(store, _provider(0), object(), user_id="alice")
        assert callable(agent.instructions), "instructions 必须是动态回调，而不是构建时冻结的字符串"
        first = agent.instructions(None, None)
        second = agent.instructions(None, None)
        assert "2026-01-01 09:00 UTC" in first and "用户：alice" in first
        assert "2030-12-31 23:59 UTC" in second and "2026-01-01" not in second
        assert "用户：alice" in second
        for handoff in agent.handoffs:
            target = getattr(handoff, "agent", handoff)
            assert callable(target.instructions)
            assert "用户：alice" in target.instructions(None, None)
    finally:
        _clear_caches()


def test_agent_cache_key_digests_api_key_and_is_lru_bounded_64(monkeypatch, tmp_path):
    import agents
    import momentum_agent.agents as tools_package

    class FakeAgent:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.name = kwargs.get("name")
            self.instructions = kwargs.get("instructions")
            self.tools = kwargs.get("tools") or []
            self.handoffs = kwargs.get("handoffs") or []

    monkeypatch.setattr(agents, "Agent", FakeAgent)
    for name in (
        "create_task_tools", "create_subtask_tools", "create_relation_tools",
        "create_weather_tools", "create_heartbeat_tools", "create_insight_tools",
        "create_focus_tools", "create_extra_tools",
    ):
        monkeypatch.setattr(tools_package, name, lambda _store, _user_id: [])

    store = SQLiteTaskStore(tmp_path / "lru-agent.sqlite3")
    _clear_caches()
    try:
        secret = "sk-raw-secret-value"
        agent_app._build_agent(store, _provider(0, api_key=secret), object(), user_id="u")
        key = next(iter(agent_app._agent_cache))
        assert secret not in repr(key), "缓存键不得保存明文 api_key"
        assert hashlib.sha256(secret.encode("utf-8")).hexdigest() in key

        for index in range(1, 70):
            agent_app._build_agent(store, _provider(index), object(), user_id="u")
        assert len(agent_app._agent_cache) == agent_app.MAX_CACHE_ITEMS == 64
        oldest = next(iter(agent_app._agent_cache))
        assert oldest == (
            str(store.db_path),
            "u", "model-6", "https://provider-6.invalid/v1",
            hashlib.sha256(b"key-6").hexdigest(), "", "", True,
        )
        # 访问最旧项把它提升为最近使用；再插入一个新配置只应淘汰原本第二旧的项。
        agent_app._build_agent(store, _provider(6), object(), user_id="u")
        agent_app._build_agent(store, _provider(70), object(), user_id="u")
        assert len(agent_app._agent_cache) == 64
        assert oldest in agent_app._agent_cache, "LRU 应保留刚访问过的条目"
        assert (
            str(store.db_path),
            "u", "model-7", "https://provider-7.invalid/v1",
            hashlib.sha256(b"key-7").hexdigest(), "", "", True,
        ) not in agent_app._agent_cache
    finally:
        _clear_caches()


def test_openai_client_cache_is_lru_bounded_64_and_hashes_key(monkeypatch):
    import openai

    class FakeClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.api_key = kwargs.get("api_key")
            self.base_url = kwargs.get("base_url")

    monkeypatch.setattr(openai, "AsyncOpenAI", FakeClient)
    _clear_caches()
    try:
        secret = "sk-client-secret"
        client = agent_app.build_openai_client(_provider(0, api_key=secret))
        assert isinstance(client, FakeClient)
        assert secret not in repr(tuple(agent_app._openai_client_cache.keys()))
        assert hashlib.sha256(secret.encode("utf-8")).hexdigest() in next(iter(agent_app._openai_client_cache))
        for index in range(1, 70):
            agent_app.build_openai_client(_provider(index))
        assert len(agent_app._openai_client_cache) == 64
        oldest_key = next(iter(agent_app._openai_client_cache))
        assert oldest_key[0] == hashlib.sha256(b"key-6").hexdigest()
        agent_app.build_openai_client(_provider(6))  # touch
        agent_app.build_openai_client(_provider(70))
        assert len(agent_app._openai_client_cache) == 64
        assert oldest_key in agent_app._openai_client_cache
        assert hashlib.sha256(b"key-7").hexdigest() not in {
            key[0] for key in agent_app._openai_client_cache
        }
    finally:
        _clear_caches()


def _resolved_instructions(agent) -> str:
    instructions = agent.instructions
    return instructions(None, None) if callable(instructions) else str(instructions or "")


def _prompt_tool_tokens(text: str) -> set[str]:
    return set(re.findall(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b", text))


def test_prompts_only_mention_registered_tools_and_route_next_action_consistently(tmp_path):
    store = SQLiteTaskStore(tmp_path / "prompt-tools.sqlite3")
    _clear_caches()
    try:
        agent = agent_app._build_agent(store, _provider(0), object(), user_id="prompt-user")
    finally:
        _clear_caches()

    main_prompt = _resolved_instructions(agent)
    main_tools = {tool.name for tool in agent.tools}
    assert "create_plan" not in main_prompt
    assert "generate_suggestion" not in main_prompt
    assert _prompt_tool_tokens(main_prompt) <= main_tools, (
        f"主提示词提到了未注册工具：{sorted(_prompt_tool_tokens(main_prompt) - main_tools)}"
    )
    assert "手动推荐" not in main_prompt and "没有 get_next_best_task" not in main_prompt
    assert "转交给 InsightAgent" in main_prompt
    for line in main_prompt.splitlines():
        if "接下来做什么" in line or "该做啥" in line:
            assert "InsightAgent" in line, line

    specialist_tools: set[str] = set()
    for handoff in agent.handoffs:
        target = getattr(handoff, "agent", handoff)
        tools = getattr(handoff, "tools", None)
        target_tools = {tool.name for tool in (tools if tools is not None else target.tools)}
        specialist_tools |= target_tools
        prompt = _resolved_instructions(target)
        assert _prompt_tool_tokens(prompt) <= target_tools, (
            f"{target.name} 提示词提到了未注册工具：{sorted(_prompt_tool_tokens(prompt) - target_tools)}"
        )
        assert "create_plan" not in prompt and "generate_suggestion" not in prompt
    assert specialist_tools, "专家 Agent 必须实际注册工具"


def test_input_guardrail_checks_only_the_current_user_message(monkeypatch):
    monkeypatch.setattr(agent_app, "MAX_INPUT_CHARS", 100)
    guard = asyncio.run(agent_app._build_input_guardrail())
    assert guard.name == "input_length_guardrail"
    assert guard.name != "relevance_check"

    async def run(text):
        return await guard.guardrail_function(None, None, text)

    # 历史中每条 user 消息都很长，合计远超上限；当前最后一条很短，必须放行。
    history = [
        {"role": "user", "content": "旧" * 80},
        {"role": "assistant", "content": "答" * 80},
        {"role": "user", "content": "旧" * 80},
        {"role": "user", "content": "现在这条很短"},
    ]
    result = asyncio.run(run(history))
    assert result.tripwire_triggered is False
    assert asyncio.run(run("短消息")).tripwire_triggered is False
    # 当前单条用户消息超长才触发。
    too_long = [*history, {"role": "user", "content": "新" * 101}]
    assert asyncio.run(run(too_long)).tripwire_triggered is True
    assert asyncio.run(run("新" * 101)).tripwire_triggered is True
    assert asyncio.run(run("   ")).tripwire_triggered is True
    # 含文本块的视觉用户消息按当前消息内文本合计判断。
    current_blocks = [{"role": "user", "content": [
        {"type": "input_text", "text": "长" * 60},
        {"type": "input_text", "text": "文" * 60},
    ]}]
    assert asyncio.run(run(current_blocks)).tripwire_triggered is True


def test_output_guardrail_allows_long_retrospective_and_has_clear_names():
    guard = asyncio.run(agent_app._build_output_guardrail())
    assert guard.name == "output_length_guardrail"
    assert guard.name != "sanitize_output"

    async def run(output):
        return await guard.guardrail_function(None, None, output)

    long_review = "复盘内容" * 2000  # 8000 字符，旧的 5000 字符硬拦截会误杀
    assert len(long_review) > 5000
    assert asyncio.run(run(long_review)).tripwire_triggered is False
    assert asyncio.run(run("x" * agent_app.MAX_OUTPUT_CHARS)).tripwire_triggered is False
    assert asyncio.run(run("x" * (agent_app.MAX_OUTPUT_CHARS + 1))).tripwire_triggered is True
    assert asyncio.run(run(None)).tripwire_triggered is True


def test_run_config_binds_provider_tracing_key_only_when_enabled():
    enabled = ProviderConfig(
        api_key="provider-trace-secret",
        base_url="https://provider.invalid/v1",
        model="model",
        disable_tracing=False,
        thinking=None,
        reasoning_effort=None,
        provider="openai",
    )
    config = agent_app._build_run_config(enabled, workflow_name="trace-test")
    assert config.tracing_disabled is False
    assert config.tracing == {"api_key": "provider-trace-secret"}

    disabled = ProviderConfig(
        api_key="provider-trace-secret",
        base_url="https://provider.invalid/v1",
        model="model",
        disable_tracing=True,
        thinking=None,
        reasoning_effort=None,
        provider="openai",
    )
    off_config = agent_app._build_run_config(disabled, workflow_name="trace-test")
    assert off_config.tracing_disabled is True
    assert off_config.tracing is None


def test_image_data_url_strips_existing_data_uri_instead_of_nesting():
    png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16).decode("ascii")
    data_uri = f"data:image/png;base64,{png}"
    assert agent_app._detect_image_mime(data_uri) == "image/png"
    assert agent_app._image_data_url(data_uri) == data_uri
    assert agent_app._image_data_url(f"  {data_uri}  ") == data_uri


def test_agent_cache_identity_hashes_mysql_dsn_without_credentials():
    class FakeMySQLStore:
        dsn = "mysql://user:super-secret@db.invalid:3306/momentum"

    identity = agent_app._store_cache_identity(FakeMySQLStore())
    assert "super-secret" not in identity
    assert "user" not in identity
    assert identity.startswith("dsn:")
    assert identity == "dsn:" + hashlib.sha256(FakeMySQLStore.dsn.encode("utf-8")).hexdigest()


class _FallbackStore:
    def __init__(self):
        self.memory = {}

    def get_all_memory(self, *, user_id=None):
        return {"api_key": "configured-key", "model": "m", "provider": "openai"}

    def get_memory(self, key, *, user_id=None):
        return None

    def set_memory(self, key, value, *, user_id=None):
        self.memory[(user_id, key)] = value


def test_async_import_fallback_never_calls_asyncio_run_inside_running_loop(monkeypatch):
    import agents

    monkeypatch.delattr(agents, "Runner", raising=False)
    monkeypatch.setattr(agent_app, "create_task_store", lambda _url: _FallbackStore())
    monkeypatch.setattr(agent_app, "load_provider_config", lambda _memory: _provider(0))
    observed = []

    def fake_create_task_from_text(store, message, *, user_id):
        try:
            asyncio.get_running_loop()
            in_loop = True
        except RuntimeError:
            in_loop = False
        observed.append((message, user_id, in_loop))
        return f"本地回退：{message}"

    monkeypatch.setattr(agent_app, "create_task_from_text", fake_create_task_from_text)

    reply = asyncio.run(agent_app.run_agent_message("sqlite:///unused", "你好", user_id="alice"))
    assert reply == "本地回退：你好"
    assert observed[-1] == ("你好", "alice", False)

    async def collect_stream():
        return [event async for event in agent_app.run_agent_message_stream(
            "sqlite:///unused", "流式回退", user_id="alice"
        )]

    events = asyncio.run(collect_stream())
    assert events == [
        {"type": "chunk", "text": "本地回退：流式回退"},
        {"type": "done"},
    ]
    assert observed[-1] == ("流式回退", "alice", False)
