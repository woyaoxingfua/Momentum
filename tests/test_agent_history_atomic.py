"""对话历史的原子裁剪与旧脏数据自愈。"""
from __future__ import annotations

import json
import pathlib
import tempfile

import pytest

from momentum_agent import agent_app
from momentum_agent.storage import SQLiteTaskStore


@pytest.fixture
def store():
    return SQLiteTaskStore(pathlib.Path(tempfile.mkdtemp()) / "history-atomic.sqlite3")


@pytest.fixture(autouse=True)
def clean_cache():
    agent_app._conversation_history.clear()
    yield
    agent_app._conversation_history.clear()


def assert_balanced_history(history: list) -> None:
    pending: dict[str, int] = {}
    for item in history:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type == "function_call":
            call_id = item.get("call_id")
            assert call_id, f"function_call 缺少 call_id: {item!r}"
            pending[call_id] = pending.get(call_id, 0) + 1
        elif item_type == "function_call_output":
            call_id = item.get("call_id")
            assert call_id, f"function_call_output 缺少 call_id: {item!r}"
            assert pending.get(call_id, 0) > 0, f"出现孤儿 function_call_output: {item!r}"
            pending[call_id] -= 1
            if pending[call_id] == 0:
                pending.pop(call_id)
    assert not pending, f"存在未闭合的 function_call: {pending!r}"


def turn_items(index: int) -> list[dict]:
    return [
        {"role": "user", "content": f"问题 {index}"},
        {"type": "function_call", "call_id": f"call-{index}", "name": "create_task", "arguments": "{}"},
        {"type": "function_call_output", "call_id": f"call-{index}", "output": f"结果 {index}"},
        {"role": "assistant", "content": f"回答 {index}"},
    ]


def test_trim_keeps_complete_user_turns_and_function_pairs(store):
    history = []
    for index in range(15):
        history.extend(turn_items(index))
    assert len(history) > agent_app.MAX_HISTORY_ITEMS

    agent_app._save_history("alice", history, store)
    agent_app._conversation_history.clear()
    restored = agent_app._get_history("alice", store)

    assert len(restored) <= agent_app.MAX_HISTORY_ITEMS
    assert len(restored) == 40, "40 应正好由 10 个完整 4 条轮次组成"
    assert restored[0]["role"] == "user"
    assert restored[-1]["content"] == "回答 14"
    assert_balanced_history(restored)
    call_ids = [item["call_id"] for item in restored if item.get("type") == "function_call"]
    output_ids = [item["call_id"] for item in restored if item.get("type") == "function_call_output"]
    assert call_ids == output_ids
    assert len(call_ids) == 10


def test_oversized_single_turn_keeps_pairs_atomic_and_within_cap(store):
    history = [{"role": "user", "content": "大轮次"}]
    expected_ids = []
    for index in range(25):
        if index % 3 == 0:
            first, second = f"parallel-{index}-a", f"parallel-{index}-b"
            expected_ids.extend([first, second])
            history.extend([
                {"type": "function_call", "call_id": first, "name": "search_tasks", "arguments": "{}"},
                {"type": "function_call", "call_id": second, "name": "get_task", "arguments": "{}"},
                {"type": "function_call_output", "call_id": first, "output": "a"},
                {"type": "function_call_output", "call_id": second, "output": "b"},
            ])
        else:
            call_id = f"single-{index}"
            expected_ids.append(call_id)
            history.extend([
                {"type": "function_call", "call_id": call_id, "name": "create_task", "arguments": "{}"},
                {"type": "function_call_output", "call_id": call_id, "output": "ok"},
            ])
    history.append({"role": "assistant", "content": "最终回答"})
    assert len(history) > agent_app.MAX_HISTORY_ITEMS

    agent_app._save_history("alice", history, store)
    agent_app._conversation_history.clear()
    restored = agent_app._get_history("alice", store)

    assert 1 <= len(restored) <= agent_app.MAX_HISTORY_ITEMS
    assert restored[0]["role"] == "user"
    assert restored[-1]["content"] == "最终回答"
    assert_balanced_history(restored)
    call_ids = [item["call_id"] for item in restored if item.get("type") == "function_call"]
    output_ids = [item["call_id"] for item in restored if item.get("type") == "function_call_output"]
    assert sorted(call_ids) == sorted(output_ids)
    assert set(call_ids) <= set(expected_ids)


def test_dirty_persisted_history_is_cleaned_on_load_and_written_back(store):
    evil = "<img src=x onerror=alert(1)>"
    dirty = [
        {"role": "user", "content": "你好"},
        {"type": "function_call_output", "call_id": "orphan", "output": evil},
        {"type": "function_call", "call_id": "never-closed", "name": "drop_task", "arguments": "{}"},
        {"role": "user", "content": "继续"},
        {"type": "function_call", "call_id": "ok", "name": "create_task", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "ok", "output": "完成"},
        {"type": "function_call_output", "call_id": "unknown", "output": "孤儿"},
        {"role": "assistant", "content": "结束"},
    ]
    store.set_memory(agent_app.CHAT_HISTORY_MEMORY_KEY, json.dumps(dirty, ensure_ascii=False), user_id="alice")

    loaded = agent_app._load_history_from_store(store, "alice")
    assert_balanced_history(loaded)
    assert [item.get("role") for item in loaded if item.get("role")] == ["user", "user", "assistant"]
    assert [item.get("call_id") for item in loaded if item.get("type") == "function_call"] == ["ok"]
    assert [item.get("call_id") for item in loaded if item.get("type") == "function_call_output"] == ["ok"]
    assert all(item.get("call_id") not in {"orphan", "never-closed", "unknown"} for item in loaded)

    persisted = json.loads(store.get_memory(agent_app.CHAT_HISTORY_MEMORY_KEY, user_id="alice"))
    assert persisted == loaded, "加载时清洗后的结果应回写，避免其它 worker 再读到脏数据"

    # 再放回脏数据，验证 _get_history 路径同样自动恢复。
    store.set_memory(agent_app.CHAT_HISTORY_MEMORY_KEY, json.dumps(dirty, ensure_ascii=False), user_id="alice")
    agent_app._conversation_history.clear()
    restored = agent_app._get_history("alice", store)
    assert restored == loaded
    assert_balanced_history(restored)


def test_save_history_drops_orphans_and_never_returns_partial_pair(store):
    history = [
        {"type": "function_call_output", "call_id": "ghost-before", "output": "x"},
        {"role": "user", "content": "问"},
        {"type": "function_call", "call_id": "pair", "name": "create_task", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "pair", "output": "r"},
        {"type": "function_call", "call_id": "open", "name": "drop_task", "arguments": "{}"},
    ]
    agent_app._save_history("alice", history, store)
    restored = agent_app._get_history("alice", store)
    assert_balanced_history(restored)
    assert [item.get("call_id") for item in restored if item.get("type", "").startswith("function_call")] == [
        "pair",
        "pair",
    ]


def test_get_history_uses_store_as_truth_source_across_worker_copies(tmp_path):
    """两个 store 实例模拟两个 worker：过期进程缓存不得屏蔽另一个 worker 的写入/清空。"""
    db_path = tmp_path / "multi-worker-history.sqlite3"
    worker_a = SQLiteTaskStore(db_path)
    worker_b = SQLiteTaskStore(db_path)
    agent_app._conversation_history.clear()

    agent_app._save_history("alice", [{"role": "user", "content": "旧历史"}], worker_a)
    assert agent_app._conversation_history["alice"][0]["content"] == "旧历史"

    # 另一 worker 写入新历史并落库；worker_a 的进程缓存仍是旧的。
    worker_b.set_memory(
        agent_app.CHAT_HISTORY_MEMORY_KEY,
        json.dumps([
            {"role": "user", "content": "旧历史"},
            {"role": "assistant", "content": "另一 worker 的回答"},
        ], ensure_ascii=False),
        user_id="alice",
    )
    assert agent_app._get_history("alice", worker_a)[-1]["content"] == "另一 worker 的回答"
    assert agent_app._conversation_history["alice"][-1]["content"] == "另一 worker 的回答"

    # 另一 worker 清空历史后，worker_a 必须立刻看到空而不是返回过期缓存。
    worker_b.set_memory(agent_app.CHAT_HISTORY_MEMORY_KEY, "", user_id="alice")
    assert agent_app._get_history("alice", worker_a) == []

    # 纯内存模式（无 store）仍继续使用本地缓存。
    agent_app._save_history("mem-user", [{"role": "user", "content": "仅内存"}])
    assert agent_app._get_history("mem-user")[0]["content"] == "仅内存"


def test_giant_newest_tool_cluster_never_exceeds_hard_cap(store):
    history = [{"role": "user", "content": "超大工具轮次"}]
    for index in range(30):
        history.append({
            "type": "function_call",
            "call_id": f"huge-{index}",
            "name": "search_tasks",
            "arguments": "{}",
        })
    for index in range(30):
        history.append({
            "type": "function_call_output",
            "call_id": f"huge-{index}",
            "output": str(index),
        })
    agent_app._save_history("alice", history, store)
    agent_app._conversation_history.clear()
    restored = agent_app._get_history("alice", store)
    assert len(restored) <= agent_app.MAX_HISTORY_ITEMS
    assert_balanced_history(restored)
    assert restored == [{"role": "user", "content": "超大工具轮次"}]


def test_read_self_heal_cas_does_not_overwrite_newer_worker_write(tmp_path):
    real = SQLiteTaskStore(tmp_path / "cas-self-heal.sqlite3")
    dirty_value = json.dumps([
        {"role": "user", "content": "旧"},
        {"type": "function_call_output", "call_id": "orphan", "output": "坏"},
    ], ensure_ascii=False)
    newer = [
        {"role": "user", "content": "新问题"},
        {"role": "assistant", "content": "新回答"},
    ]
    newer_value = json.dumps(newer, ensure_ascii=False)

    class RacingStore:
        def __init__(self):
            self.calls = 0

        def get_memory(self, key, user_id="default"):
            self.calls += 1
            if self.calls == 1:
                real.set_memory(key, dirty_value, user_id=user_id)
                real.set_memory(key, newer_value, user_id=user_id)
                return dirty_value
            return real.get_memory(key, user_id=user_id)

        def set_memory(self, key, value, user_id="default"):
            return real.set_memory(key, value, user_id=user_id)

        def set_memory_if_unchanged(self, key, expected_old, value, user_id="default"):
            return real.set_memory_if_unchanged(
                key, expected_old, value, user_id=user_id
            )

    racing = RacingStore()
    restored = agent_app._get_history("alice", racing)
    assert restored == newer
    assert json.loads(real.get_memory(agent_app.CHAT_HISTORY_MEMORY_KEY, user_id="alice")) == newer
    assert racing.calls >= 2


def test_commit_merges_another_workers_new_turn_instead_of_overwriting(tmp_path):
    db_path = tmp_path / "merge-workers.sqlite3"
    worker_a = SQLiteTaskStore(db_path)
    worker_b = SQLiteTaskStore(db_path)
    agent_app._conversation_history.clear()
    base = [
        {"role": "user", "content": "旧问题"},
        {"role": "assistant", "content": "旧回答"},
    ]
    agent_app._save_history("alice", base, worker_a)
    turn_b = base + [
        {"role": "user", "content": "B 的问题"},
        {"role": "assistant", "content": "B 的回答"},
    ]
    turn_a = base + [
        {"role": "user", "content": "A 的问题"},
        {"role": "assistant", "content": "A 的回答"},
    ]

    agent_app._commit_history_after_run("alice", base, turn_b, worker_b)
    agent_app._commit_history_after_run("alice", base, turn_a, worker_a)

    persisted = json.loads(
        worker_a.get_memory(agent_app.CHAT_HISTORY_MEMORY_KEY, user_id="alice")
    )
    assert persisted == turn_b + turn_a[len(base):]
