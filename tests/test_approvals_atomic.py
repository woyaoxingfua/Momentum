"""审批门禁原子消费：并发批准同一 approval_id 只能成功执行一次，且不丢待确认单。"""
from __future__ import annotations

import json
import pathlib
import tempfile
import threading
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from http.server import ThreadingHTTPServer

import pytest

from momentum_agent import approvals
from momentum_agent.models import TaskStatus
from momentum_agent.storage import SQLiteTaskStore
from momentum_agent.web.server import MomentumHandler, _store_cache


@pytest.fixture
def store():
    return SQLiteTaskStore(pathlib.Path(tempfile.mkdtemp()) / "approvals-atomic.sqlite3")


def _new_task(store, title="待审批任务", user_id="alice"):
    return store.create_task(title, user_id=user_id)


def test_concurrent_take_pending_only_one_wins(store):
    task = _new_task(store)
    pending = approvals.create_pending(
        store,
        tool="drop_task",
        arguments={"task_id": task.id},
        user_id="alice",
        summary=f"放弃任务 #{task.id}",
    )
    workers = 8
    barrier = threading.Barrier(workers)

    def take(_index):
        barrier.wait(timeout=5)
        return approvals.take_pending(store, "alice", pending["id"])

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(take, range(workers)))

    winners = [item for item in results if item is not None]
    assert len(winners) == 1, results
    assert winners[0]["id"] == pending["id"]
    assert approvals.list_pending(store, "alice") == []
    assert approvals.take_pending(store, "alice", pending["id"]) is None

    message = approvals.execute(store, winners[0], "alice")
    assert "已放弃" in message, message
    assert store.get_task_for_user(task.id, "alice").status == TaskStatus.DROPPED


def test_concurrent_take_pending_legacy_memory_only_one_wins(store):
    task = _new_task(store, "旧格式待审批")
    store.set_memory(
        approvals.PENDING_MEMORY_KEY,
        json.dumps([{
            "id": "legacy001",
            "tool": "drop_task",
            "arguments": {"task_id": task.id},
            "summary": f"放弃任务 #{task.id}",
            "created_at": "2026-10-08T00:00:00+00:00",
        }], ensure_ascii=False),
        user_id="alice",
    )
    workers = 8
    barrier = threading.Barrier(workers)

    def take(_index):
        barrier.wait(timeout=5)
        return approvals.take_pending(store, "alice", "legacy001")

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(take, range(workers)))

    winners = [item for item in results if item is not None]
    assert len(winners) == 1, results
    assert winners[0]["id"] == "legacy001"
    assert approvals.list_pending(store, "alice") == []
    assert store.get_task_for_user(task.id, "alice").status == TaskStatus.TODO


def test_concurrent_create_pending_does_not_lose_entries(store):
    workers = 8
    barrier = threading.Barrier(workers)

    def create(index):
        barrier.wait(timeout=5)
        return approvals.create_pending(
            store,
            tool="drop_task",
            arguments={"task_id": 1000 + index},
            user_id="alice",
            summary=f"放弃任务 #{1000 + index}",
        )

    with ThreadPoolExecutor(max_workers=workers) as pool:
        created = list(pool.map(create, range(workers)))

    assert len({item["id"] for item in created}) == workers
    pending = approvals.list_pending(store, "alice")
    assert len(pending) == workers
    assert {item["arguments"]["task_id"] for item in pending} == {1000 + i for i in range(workers)}


def test_concurrent_create_pending_same_arguments_reuses_one_entry(store):
    workers = 8
    barrier = threading.Barrier(workers)

    def create(_index):
        barrier.wait(timeout=5)
        return approvals.create_pending(
            store,
            tool="drop_task",
            arguments={"task_id": 42},
            user_id="alice",
            summary="放弃任务 #42",
        )

    with ThreadPoolExecutor(max_workers=workers) as pool:
        created = list(pool.map(create, range(workers)))

    assert len({item["id"] for item in created}) == 1, created
    assert len(approvals.list_pending(store, "alice")) == 1


def test_direct_store_consume_pending_is_atomic_without_process_lock(store):
    pending = store.create_pending_approval("alice", {
        "id": "direct-consume",
        "tool": "drop_task",
        "arguments": {"task_id": 7},
        "summary": "直接存储层原子消费",
        "created_at": "2026-10-08T00:00:00+00:00",
    })
    workers = 8
    barrier = threading.Barrier(workers)

    def consume(_index):
        barrier.wait(timeout=5)
        return store.consume_pending_approval("alice", pending["id"])

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(consume, range(workers)))
    assert len([item for item in results if item is not None]) == 1, results
    assert store.list_pending_approvals("alice") == []


def test_direct_store_create_pending_dedupes_across_connections(store):
    workers = 8
    barrier = threading.Barrier(workers)

    def create(index):
        barrier.wait(timeout=5)
        return store.create_pending_approval("alice", {
            "id": f"direct-create-{index}",
            "tool": "drop_task",
            "arguments": {"task_id": 99},
            "summary": "直接存储层去重",
            "created_at": f"2026-10-08T00:00:0{index}+00:00",
        })

    with ThreadPoolExecutor(max_workers=workers) as pool:
        created = list(pool.map(create, range(workers)))
    assert len({item["id"] for item in created}) == 1, created
    assert len(store.list_pending_approvals("alice")) == 1


def test_legacy_pending_migrates_to_atomic_table_before_consumption(store):
    store.set_memory(
        approvals.PENDING_MEMORY_KEY,
        json.dumps([{
            "id": "legacy-migrate",
            "tool": "drop_task",
            "arguments": {"task_id": 123},
            "summary": "迁移验证",
            "created_at": "2026-10-08T00:00:00+00:00",
        }], ensure_ascii=False),
        user_id="alice",
    )
    winner = approvals.take_pending(store, "alice", "legacy-migrate")
    assert winner is not None and winner["id"] == "legacy-migrate"
    with store._connect() as conn:
        row = conn.execute(
            "SELECT status, dedupe_key FROM pending_approvals "
            "WHERE user_id = ? AND id = ?",
            ("alice", "legacy-migrate"),
        ).fetchone()
    assert row is not None and row["status"] == "consumed"
    assert row["dedupe_key"] is None
    assert approvals.take_pending(store, "alice", "legacy-migrate") is None
    assert approvals._load(store, "alice") == []


def http_call(base_url, method, path, *, token=None, payload=None):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {}
    if token is not None:
        headers["Authorization"] = "Bearer " + token
    if payload is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(base_url + path, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return response.status, json.loads(response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as response:
        return response.code, json.loads(response.read().decode("utf-8", "replace") or "{}")


def test_concurrent_http_approve_executes_exactly_once(tmp_path, monkeypatch):
    monkeypatch.delenv("MOMENTUM_TEST_MYSQL_URL", raising=False)
    database_path = tmp_path / "approvals-http-concurrent.sqlite3"
    database_url = str(database_path)
    _store_cache.pop(database_url, None)
    store = SQLiteTaskStore(database_path)
    handler_type = type("ConcurrentApprovalHandler", (MomentumHandler,), {"database_url": database_url})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_type)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    try:
        user_id = f"approval-{uuid.uuid4().hex}"
        password = f"pw-{uuid.uuid4().hex}"
        status, payload = http_call(base_url, "POST", "/api/register",
                                    payload={"user_id": user_id, "display_name": user_id, "password": password})
        assert status == HTTPStatus.OK, payload
        status, payload = http_call(base_url, "POST", "/api/login",
                                    payload={"user_id": user_id, "password": password})
        assert status == HTTPStatus.OK, payload
        token = payload["token"]

        task = store.create_task("并发审批任务", user_id=user_id)
        pending = approvals.create_pending(
            store,
            tool="drop_task",
            arguments={"task_id": task.id},
            user_id=user_id,
            summary=f"放弃任务 #{task.id}",
        )
        workers = 8
        barrier = threading.Barrier(workers)

        def approve(_index):
            barrier.wait(timeout=5)
            return http_call(base_url, "POST", "/api/approvals/approve",
                             token=token, payload={"id": pending["id"]})

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(approve, range(workers)))

        success = [payload for status, payload in results if status == HTTPStatus.OK]
        assert len(success) == 1, results
        assert "已放弃" in success[0]["message"], success[0]
        assert all(status in (HTTPStatus.OK, HTTPStatus.NOT_FOUND) for status, _ in results), results
        assert sum(1 for status, _ in results if status == HTTPStatus.NOT_FOUND) == workers - 1
        assert store.get_task_for_user(task.id, user_id).status == TaskStatus.DROPPED
        assert approvals.list_pending(store, user_id) == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        _store_cache.pop(database_url, None)
