"""破坏性操作的审批门禁（human-in-the-loop 的应用层实现）。

归档 review/Momentum_REVIEW_archive_20261007.md 的「未贸然接入的能力 / tool approval」写道：
「当前任务创建/编辑/完成/放弃等工具会直接执行。若产品要求高风险操作确认，应设计显式审批流
与可恢复状态」。这里落地最小可用版本：被保护的工具不再直接执行，而是写一条待确认记录并
告诉模型「等待用户确认」；用户通过 API / CLI / 界面批准后，才真正执行。

为什么做在应用层而不是用 SDK 的 needs_approval：SDK 的中断恢复需要贯穿流式协议的
RunState 管理与前端状态机，改动面大；应用层门禁可以立刻交付同样的安全价值，
且待确认记录本身是可恢复状态（写在 user_memory 里，重启不丢）。

配置：MOMENTUM_APPROVAL_REQUIRED_TOOLS 逗号分隔的工具名，默认 "drop_task"（最不可逆的操作）；
设为 "none" 关闭全部门禁。
"""
from __future__ import annotations

import json
import os
import secrets
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from .logger import get_logger

if TYPE_CHECKING:
    from .storage import TaskStore

log = get_logger("approvals")

PENDING_MEMORY_KEY = "pending_approvals"
DEFAULT_GATED_TOOLS: tuple[str, ...] = ("drop_task",)

# 兼容旧版把待确认项塞在 user_memory JSON 里的接口：同一 (store, user) 的
# 读改写必须先拿到同一把锁；新版独立表则额外依靠数据库条件 UPDATE 原子消费。
_store_locks: dict[tuple[str, str], threading.RLock] = {}
_store_locks_guard = threading.Lock()


def _store_key(store: "TaskStore") -> str:
    db_path = getattr(store, "db_path", None)
    if db_path is not None:
        path_text = str(db_path)
        if path_text == ":memory:" or path_text.startswith("file:"):
            return f"{path_text}#{id(store)}"
        try:
            return str(Path(path_text).resolve())
        except OSError:
            return path_text
    dsn = getattr(store, "dsn", None)
    if dsn is not None:
        return str(dsn)
    return f"{type(store).__module__}.{type(store).__qualname__}#{id(store)}"


def _store_lock(store: "TaskStore", user_id: str) -> threading.RLock:
    key = (_store_key(store), str(user_id))
    with _store_locks_guard:
        lock = _store_locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _store_locks[key] = lock
        return lock


def _supports_pending_table(store: "TaskStore") -> bool:
    return all(
        callable(getattr(store, name, None))
        for name in ("list_pending_approvals", "create_pending_approval", "consume_pending_approval")
    )


def gated_tools() -> tuple[str, ...]:
    """当前需要审批的工具名。默认只保护最不可逆的 drop_task。"""
    raw = os.environ.get("MOMENTUM_APPROVAL_REQUIRED_TOOLS")
    if raw is None:
        return DEFAULT_GATED_TOOLS
    items = tuple(part.strip() for part in raw.split(",") if part.strip())
    if len(items) == 1 and items[0].lower() == "none":
        return ()
    unknown = [item for item in items if item not in EXECUTORS]
    if unknown:
        message = (
            f"审批门禁配置了不支持的工具：{', '.join(unknown)}"
            f"（已注册执行器：{', '.join(sorted(EXECUTORS))}）"
        )
        log.error(message)
        raise ValueError(message)
    return items


def is_gated(tool: str) -> bool:
    return tool in gated_tools()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load(store: "TaskStore", user_id: str) -> list[dict]:
    raw = store.get_memory(PENDING_MEMORY_KEY, user_id=user_id)
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict) and item.get("id")]


def _save(store: "TaskStore", user_id: str, items: list[dict]) -> None:
    store.set_memory(PENDING_MEMORY_KEY, json.dumps(items, ensure_ascii=False), user_id=user_id)


def _migrate_legacy_pending(store: "TaskStore", user_id: str) -> None:
    """把旧 user_memory 中的待确认项迁入原子表，失败项保留以便下次重试。"""
    legacy = _load(store, user_id)
    if not legacy:
        return
    remaining: list[dict] = []
    for item in legacy:
        try:
            store.create_pending_approval(user_id, item)
        except Exception as exc:
            log.warning("迁移旧待确认项失败 id=%r: %s", item.get("id"), exc)
            remaining.append(item)
    _save(store, user_id, remaining)


def list_pending(store: "TaskStore", user_id: str = "default") -> list[dict]:
    with _store_lock(store, user_id):
        merged: list[dict] = []
        if _supports_pending_table(store):
            _migrate_legacy_pending(store, user_id)
            table_items = store.list_pending_approvals(user_id=user_id)
            if isinstance(table_items, list):
                for item in table_items:
                    if isinstance(item, dict) and item.get("id"):
                        merged.append(item)
        seen = {str(item.get("id")) for item in merged}
        for item in _load(store, user_id):
            item_id = str(item.get("id"))
            if item_id in seen:
                continue
            seen.add(item_id)
            merged.append(item)
        return merged


def create_pending(
    store: "TaskStore",
    *,
    tool: str,
    arguments: dict[str, Any],
    user_id: str = "default",
    summary: str,
) -> dict:
    """登记一条待确认操作并返回它。同工具同参数若已存在待确认项则复用（避免刷屏）。"""
    with _store_lock(store, user_id):
        for item in list_pending(store, user_id):
            if item.get("tool") == tool and item.get("arguments") == arguments:
                return item
        pending = {
            "id": secrets.token_hex(6),
            "tool": tool,
            "arguments": arguments,
            "summary": summary,
            "created_at": _now(),
        }
        if _supports_pending_table(store):
            created = store.create_pending_approval(user_id, pending)
            if isinstance(created, dict):
                return created
            return pending
        items = _load(store, user_id)
        items.append(pending)
        _save(store, user_id, items)
        return pending


def take_pending(store: "TaskStore", user_id: str, approval_id: str) -> dict | None:
    """取出并移除一条待确认操作（批准/取消都算消费掉，避免重复执行）。"""
    with _store_lock(store, user_id):
        if _supports_pending_table(store):
            _migrate_legacy_pending(store, user_id)
            found = store.consume_pending_approval(user_id, str(approval_id))
            if found is not None:
                return found
        # 兼容旧数据：仍写在 user_memory JSON 里的待确认项。进程内按
        # (store_key, user_id) 锁串行读改写，避免并发重复消费或丢单。
        items = _load(store, user_id)
        found = None
        remaining = []
        for item in items:
            if found is None and str(item.get("id")) == str(approval_id):
                found = item
                continue
            remaining.append(item)
        if found is None:
            return None
        _save(store, user_id, remaining)
        return found


def _execute_drop_task(store: "TaskStore", arguments: dict, user_id: str) -> str:
    task_id = int(arguments.get("task_id"))
    task = store.drop_task(task_id, user_id=user_id)
    if not task:
        return f"任务 #{task_id} 不存在或不属于你"
    return f"已放弃 #{task.id}：{task.title}"


EXECUTORS: dict[str, Callable[["TaskStore", dict, str], str]] = {
    "drop_task": _execute_drop_task,
}


def execute(store: "TaskStore", approval: dict, user_id: str = "default") -> str:
    """执行一条已批准的待确认操作。"""
    tool = str(approval.get("tool") or "")
    executor = EXECUTORS.get(tool)
    if executor is None:
        return f"不支持的操作：{tool}"
    arguments = approval.get("arguments") or {}
    if not isinstance(arguments, dict):
        return f"操作参数损坏，未执行：{tool}"
    return executor(store, arguments, user_id)

