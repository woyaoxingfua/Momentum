"""Next Best Action：阻塞降权/过滤、逾期衰减上限与 doing 任务按评分排序。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from momentum_agent.context import (
    build_user_context,
    choose_next_action,
    daily_review,
    heartbeat_suggestion,
    ranked_tasks,
    task_score,
)
from momentum_agent.models import Priority, TaskStatus
from momentum_agent.storage import SQLiteTaskStore


def test_blocked_task_is_downranked_and_not_recommended(tmp_path):
    store = SQLiteTaskStore(tmp_path / "blocked-context.sqlite3")
    now = datetime(2026, 10, 8, 10, 0, tzinfo=timezone.utc)
    blocked = store.create_task(
        "被阻塞的高优任务", priority=Priority.HIGH, due_at=now + timedelta(hours=2), user_id="alice"
    )
    blocker = store.create_task(
        "未完成的前置依赖", priority=Priority.LOW, user_id="alice"
    )
    ready = store.create_task(
        "可直接推进的任务", priority=Priority.MEDIUM, due_at=now + timedelta(days=5), user_id="alice"
    )
    assert store.add_dependency(blocked.id, blocker.id, user_id="alice") is not None

    tasks = [blocked, blocker, ready]
    context = build_user_context(tasks, now=now, store=store, user_id="alice")
    assert blocked.id in context.blocked_task_ids
    assert ready.id not in context.blocked_task_ids
    assert task_score(blocked, context) < task_score(ready, context)
    assert task_score(blocked, context) < task_score(blocker, context)
    ranked = ranked_tasks(tasks, context, store=store, user_id="alice")
    assert ranked[0].id == ready.id
    assert ranked[-1].id == blocked.id
    advice = choose_next_action(tasks, context, store=store, user_id="alice")
    assert "被阻塞的高优任务" not in advice
    assert "可直接推进的任务" in advice or "未完成的前置依赖" in advice


def test_explicit_blocked_task_ids_also_downrank_without_store(tmp_path):
    store = SQLiteTaskStore(tmp_path / "explicit-blocked.sqlite3")
    now = datetime(2026, 10, 8, 10, 0, tzinfo=timezone.utc)
    blocked = store.create_task("阻塞项", priority=Priority.HIGH, due_at=now + timedelta(hours=1))
    ready = store.create_task("可做项", priority=Priority.LOW, due_at=now + timedelta(days=6))
    context = build_user_context([blocked, ready], now=now, blocked_task_ids={blocked.id})
    assert blocked.id in context.blocked_task_ids
    assert ranked_tasks([blocked, ready], context)[0].id == ready.id
    assert task_score(blocked, context) < task_score(ready, context)


def test_ancient_low_priority_overdue_does_not_beat_high_priority_due_within_24h(tmp_path):
    store = SQLiteTaskStore(tmp_path / "overdue-decay.sqlite3")
    now = datetime(2026, 10, 8, 10, 0, tzinfo=timezone.utc)
    ancient_low = store.create_task(
        "陈年低优任务", priority=Priority.LOW, due_at=now - timedelta(days=45), user_id="alice"
    )
    due_soon_high = store.create_task(
        "24h 内高优 DDL", priority=Priority.HIGH, due_at=now + timedelta(hours=12), user_id="alice"
    )
    tasks = [ancient_low, due_soon_high]
    context = build_user_context(tasks, now=now)
    assert task_score(due_soon_high, context) > task_score(ancient_low, context)
    assert ranked_tasks(tasks, context)[0].id == due_soon_high.id
    advice = choose_next_action(tasks, context)
    assert "24h 内高优 DDL" in advice
    assert "陈年低优任务" not in advice

    recent_low = store.create_task(
        "刚逾期低优", priority=Priority.LOW, due_at=now - timedelta(hours=2), user_id="alice"
    )
    older_low = store.create_task(
        "长期逾期低优", priority=Priority.LOW, due_at=now - timedelta(days=12), user_id="alice"
    )
    context2 = build_user_context([recent_low, older_low], now=now)
    assert task_score(recent_low, context2) > task_score(older_low, context2)


def test_doing_tasks_are_recommended_by_task_score_not_input_order(tmp_path):
    store = SQLiteTaskStore(tmp_path / "doing-order.sqlite3")
    now = datetime(2026, 10, 8, 10, 0, tzinfo=timezone.utc)
    low = store.create_task(
        "低优进行中", priority=Priority.LOW, due_at=now + timedelta(days=5), user_id="alice"
    )
    high = store.create_task(
        "高优进行中", priority=Priority.HIGH, due_at=now + timedelta(hours=1), user_id="alice"
    )
    store.start_task(low.id, user_id="alice")
    store.start_task(high.id, user_id="alice")
    assert store.get_task_for_user(low.id, "alice").status == TaskStatus.DOING
    assert store.get_task_for_user(high.id, "alice").status == TaskStatus.DOING
    tasks = [low, high]  # 故意把低分任务放在前面
    context = build_user_context(tasks, now=now)
    assert ranked_tasks(tasks, context)[0].id == high.id
    action = choose_next_action(tasks, context)
    assert "高优进行中" in action
    assert "低优进行中" not in action


def test_heartbeat_and_daily_review_never_recommend_blocked_overdue_or_due_today(tmp_path):
    store = SQLiteTaskStore(tmp_path / "blocked-proactive.sqlite3")
    now = datetime(2026, 10, 8, 10, 0, tzinfo=timezone.utc)
    blocker = store.create_task(
        "唯一前置任务", priority=Priority.LOW, user_id="alice"
    )
    blocked_overdue = store.create_task(
        "被阻塞的过期任务",
        priority=Priority.HIGH,
        due_at=now - timedelta(days=1),
        user_id="alice",
    )
    blocked_today = store.create_task(
        "被阻塞的今日任务",
        priority=Priority.HIGH,
        due_at=now + timedelta(hours=2),
        user_id="alice",
    )
    ready_today = store.create_task(
        "可执行的今日任务",
        priority=Priority.MEDIUM,
        due_at=now + timedelta(hours=4),
        user_id="alice",
    )
    assert store.add_dependency(blocked_overdue.id, blocker.id, user_id="alice") is not None
    assert store.add_dependency(blocked_today.id, blocker.id, user_id="alice") is not None

    tasks = [blocked_overdue, blocked_today, blocker, ready_today]
    context = build_user_context(tasks, now=now, store=store, user_id="alice")
    heartbeat = heartbeat_suggestion(tasks, context, store=store, user_id="alice")
    assert "被阻塞的过期任务" not in heartbeat
    assert "被阻塞的今日任务" not in heartbeat
    assert "唯一前置任务" in heartbeat or "可执行的今日任务" in heartbeat

    only_today_tasks = [blocked_today, blocker, ready_today]
    today_context = build_user_context(
        only_today_tasks, now=now, store=store, user_id="alice"
    )
    today_heartbeat = heartbeat_suggestion(
        only_today_tasks, today_context, store=store, user_id="alice"
    )
    assert "被阻塞的今日任务" not in today_heartbeat
    assert "可执行的今日任务" in today_heartbeat

    review = daily_review(tasks, context, store=store, user_id="alice")
    focus_lines = [line for line in review.splitlines() if "今日重点" in line or "被阻塞" in line]
    assert any("今日重点" in line for line in focus_lines)
    assert "被阻塞的今日任务" not in "\n".join(focus_lines)
