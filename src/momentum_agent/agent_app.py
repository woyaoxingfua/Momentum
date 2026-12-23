from __future__ import annotations

import asyncio
import base64
import hashlib
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path

from .config import DEFAULT_USER_ID, ProviderConfig, get_current_user, load_provider_config
from .context import build_user_context, choose_next_action, daily_review
from .logger import get_logger
from .models import ParsedTaskOutput, PlanOutput, Priority, TaskStatus
from .parser import ParsedTask, parse_task_text
from .planner import create_task_plan
from .storage import TaskStore, create_task_store
import json

log = get_logger("agent")

# ═══════════════════════════════════════════════════════════════════
# 对话历史管理 — 基于 to_input_list() 的多轮记忆
# ═══════════════════════════════════════════════════════════════════

_conversation_history: dict[str, list] = {}
MAX_HISTORY_ITEMS = 40  # 保留最近 40 条消息（约 20 轮对话）
_conversation_history_lock = threading.RLock()

# Agent 实例缓存 — 避免每次请求都重建长 system prompt 和工具定义（有界 LRU）
MAX_CACHE_ITEMS = 64
MAX_INPUT_CHARS = 10000
MAX_OUTPUT_CHARS = 50000
CHAT_RESUME_DRAIN_TIMEOUT = 30.0
_agent_cache: OrderedDict[tuple, object] = OrderedDict()
_agent_cache_lock = threading.Lock()


CHAT_HISTORY_MEMORY_KEY = "chat_history"


class ChatRunControl:
    """请求线程与流式生成器之间的断线信号。"""

    def __init__(self) -> None:
        self.disconnected = False


def _now_time_string() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z")


def _dynamic_instructions(template: str, *, user_id: str):
    """返回 Agents SDK 支持的动态 instructions 回调，每次运行时注入实时时间。"""

    def render(_context=None, _agent=None) -> str:
        return template.replace("{now_str}", _now_time_string()).replace("{user_id}", user_id)

    return render


def _lru_get(cache: "OrderedDict[tuple, object]", key: tuple):
    value = cache.get(key)
    if value is not None:
        cache.move_to_end(key)
    return value


def _lru_set(cache: "OrderedDict[tuple, object]", key: tuple, value: object) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > MAX_CACHE_ITEMS:
        cache.popitem(last=False)


def _normalize_image_data(base64_data: str) -> tuple[str, str]:
    """去掉可能的 data URI 前缀，并按解码后的魔数识别 MIME。"""
    if not isinstance(base64_data, str):
        return "", "image/jpeg"
    value = base64_data.strip()
    if value.startswith("data:") and "," in value:
        value = value.split(",", 1)[1].strip()
    try:
        raw = base64.b64decode(value[:64], validate=False)
    except Exception:
        return value, "image/jpeg"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return value, "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return value, "image/jpeg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return value, "image/webp"
    return value, "image/jpeg"


def _detect_image_mime(base64_data: str) -> str:
    """按 base64 解码后的文件头魔数识别图片 MIME；无法识别时保持旧的 image/jpeg 回落。"""
    return _normalize_image_data(base64_data)[1]


def _image_data_url(base64_data: str) -> str:
    value, mime = _normalize_image_data(base64_data)
    return f"data:{mime};base64,{value}"

def plain_chat_history(user_id: str = DEFAULT_USER_ID, *, store=None, limit: int = MAX_HISTORY_ITEMS) -> list[dict]:
    """把持久化的对话历史收敛成可直接展示的纯文本轮次。

    存储里的 items 是 Agents SDK 的输入列表（含工具调用等结构），不适合直接给界面；
    这里只保留 user/assistant 的文本内容，保证接口形状稳定且不泄漏工具细节。
    """
    turns: list[dict] = []
    for item in _get_history(user_id, store):
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        if role not in ("user", "assistant"):
            continue
        content = item.get("content")
        if isinstance(content, list):
            content = " ".join(
                part.get("text", "") for part in content if isinstance(part, dict)
            ).strip()
        if not isinstance(content, str) or not content.strip():
            continue
        turns.append({"role": role, "content": content})
    return turns[-limit:]



def _read_history_state(store, user_id: str) -> tuple[str | None, list, bool]:
    """返回 (原始 JSON, 清洗后的列表, 是否发生过清洗)，不产生写入。"""
    if store is None:
        return None, [], False
    try:
        raw = store.get_memory(CHAT_HISTORY_MEMORY_KEY, user_id=user_id)
    except Exception as exc:
        log.warning("读取对话历史失败：%s", exc)
        return None, [], False
    if not raw:
        return raw, [], False
    try:
        items = json.loads(raw)
    except (TypeError, ValueError):
        return raw, [], False
    if not isinstance(items, list):
        return raw, [], False
    cleaned = _sanitize_history(items)
    return raw, cleaned, cleaned != items


def _cas_history_write(store, user_id: str, expected_raw: str | None, value: list) -> bool:
    """仅当存储内容仍等于 expected_raw 时写回，避免读路径/并发 worker 覆盖新历史。"""
    if store is None:
        return False
    encoded = json.dumps(value, ensure_ascii=False, default=str)
    cas = getattr(store, "set_memory_if_unchanged", None)
    try:
        if callable(cas):
            return bool(cas(CHAT_HISTORY_MEMORY_KEY, expected_raw, encoded, user_id=user_id))
        current = store.get_memory(CHAT_HISTORY_MEMORY_KEY, user_id=user_id)
        if current != expected_raw:
            return False
        store.set_memory(CHAT_HISTORY_MEMORY_KEY, encoded, user_id=user_id)
        return True
    except Exception as exc:
        log.warning("保存清洗后的对话历史失败：%s", exc)
        return False


def _load_history_from_store(store, user_id: str) -> list:
    """从存储里读回对话历史（重启/多 worker 场景），脏数据用 CAS 安全自愈。"""
    if store is None:
        return []
    cleaned: list = []
    for _attempt in range(3):
        raw, cleaned, changed = _read_history_state(store, user_id)
        if not changed:
            return cleaned
        # 旧脏数据（孤儿 function_call_output、未闭合 function_call 等）会让后续请求一直 400；
        # 仅在内容未变化时回写，避免覆盖其它 worker 刚写入的新历史。
        if _cas_history_write(store, user_id, raw, cleaned):
            return cleaned
    return cleaned


def _history_item_type(item) -> str | None:
    if isinstance(item, dict):
        value = item.get("type")
    else:
        value = getattr(item, "type", None)
    return str(value) if value is not None else None


def _history_item_role(item) -> str | None:
    if isinstance(item, dict):
        role = item.get("role")
    else:
        role = getattr(item, "role", None)
    return str(role).lower() if role is not None else None


def _history_call_id(item) -> str | None:
    if isinstance(item, dict):
        value = item.get("call_id")
    else:
        value = getattr(item, "call_id", None)
    if value is None or value == "":
        return None
    return str(value)


def _sanitize_history(items: list) -> list:
    """清理无法通过 provider 校验的工具项：孤儿输出与未闭合调用一并移除。

    Responses/Chat Completions 都要求 function_call_output 必须对应前面某个
    function_call（按 call_id），且不能留下没有输出的 function_call。
    """
    if not isinstance(items, list):
        return []
    sanitized: list = []
    pending: dict[str, list[int]] = {}
    for item in items:
        item_type = _history_item_type(item)
        if item_type == "function_call":
            call_id = _history_call_id(item)
            if not call_id:
                continue  # 没有 call_id 的调用无法配对，视为未闭合项
            pending.setdefault(call_id, []).append(len(sanitized))
            sanitized.append(item)
        elif item_type == "function_call_output":
            call_id = _history_call_id(item)
            queue = pending.get(call_id) if call_id else None
            if not queue:
                continue  # 孤儿输出：找不到对应的 function_call
            queue.pop(0)
            if not queue:
                pending.pop(call_id, None)
            sanitized.append(item)
        else:
            sanitized.append(item)
    if pending:
        dangling = {position for positions in pending.values() for position in positions}
        sanitized = [
            item for index, item in enumerate(sanitized) if index not in dangling
        ]
    return sanitized


def _history_atomic_units(items: list) -> list[tuple[int, int]]:
    """把 function_call 与对应 function_call_output 合并成不可拆分的区间。"""
    pending: dict[str, list[int]] = {}
    intervals: list[tuple[int, int]] = []
    for index, item in enumerate(items):
        item_type = _history_item_type(item)
        if item_type == "function_call":
            call_id = _history_call_id(item)
            if call_id:
                pending.setdefault(call_id, []).append(index)
        elif item_type == "function_call_output":
            call_id = _history_call_id(item)
            queue = pending.get(call_id) if call_id else None
            if queue:
                call_index = queue.pop(0)
                if not queue:
                    pending.pop(call_id, None)
                intervals.append((call_index, index))
    intervals.sort()
    merged: list[tuple[int, int]] = []
    for start, end in intervals:
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    units: list[tuple[int, int]] = []
    cursor = 0
    for start, end in merged:
        while cursor < start:
            units.append((cursor, cursor + 1))
            cursor += 1
        units.append((start, end + 1))
        cursor = end + 1
    while cursor < len(items):
        units.append((cursor, cursor + 1))
        cursor += 1
    return units


def _trim_history(items: list, max_items: int = MAX_HISTORY_ITEMS) -> list:
    """按完整 user 轮次边界裁剪，并保证工具调用/输出成对保留、绝不劈开。"""
    cleaned = _sanitize_history(items if isinstance(items, list) else [])
    if not isinstance(max_items, int) or isinstance(max_items, bool) or max_items <= 0:
        return []
    n = len(cleaned)
    if n <= max_items:
        return cleaned

    window_start = n - max_items
    user_indices = [
        index for index, item in enumerate(cleaned)
        if _history_item_role(item) == "user"
    ]
    # 首选：窗口内最早的 user 消息作为起点，天然保留完整轮次。
    for index in user_indices:
        if index >= window_start:
            candidate = _sanitize_history(cleaned[index:])
            if len(candidate) <= max_items:
                return candidate

    units = _history_atomic_units(cleaned)
    if user_indices:
        last_user = user_indices[-1]
        after_units = [unit for unit in units if unit[0] > last_user]
        selected: list[tuple[int, int]] = []
        total = 0
        for start, end in reversed(after_units):
            size = end - start
            if total + size + 1 <= max_items:
                selected.append((start, end))
                total += size
            else:
                break
        if selected:
            result = [cleaned[last_user]]
            for start, end in reversed(selected):
                result.extend(cleaned[start:end])
            result = _sanitize_history(result)
            if result:
                return result

    # 单轮超过上限（或整段历史没有 user 消息）：按原子单元从末尾保留。
    selected = []
    total = 0
    for start, end in reversed(units):
        size = end - start
        if total + size <= max_items:
            selected.append((start, end))
            total += size
        else:
            break
    if not selected:
        start, end = units[-1]
        if start > 0:
            # 最新原子单元本身超过上限：丢弃它而不是突破硬上限，继续安全裁剪更早历史。
            return _trim_history(cleaned[:start], max_items)
        return []
    result = []
    for start, end in reversed(selected):
        result.extend(cleaned[start:end])
    return _sanitize_history(result)


def _record_local_turn(user_id: str, message: str, reply: str, store=None) -> None:
    """把一次本地模式（未配置模型）的问答记入同一份持久化历史。

    否则界面刷新后会看不到这些对话——历史落库却只在模型路径生效，是个功能缺口。
    """
    if not isinstance(reply, str) or not reply.strip():
        return
    with _conversation_history_lock:
        base = _get_history(user_id, store)
        history = list(base) + [
            {"role": "user", "content": message},
            {"role": "assistant", "content": reply},
        ]
        _commit_history_after_run(user_id, base, history, store)


def _get_history(user_id: str, store=None) -> list:
    """获取用户的对话历史。

    归档的「会话存储边界」指出：对话历史原先只放在进程内存里，重启即丢、多 worker 也不共享。
    配置了 store 时以存储层为唯一真相源：每次读取都回源，避免过期进程的内存副本
    掩盖其它 worker 刚写入或清除的历史；store 为 None 的纯内存模式才读本地缓存。
    """
    with _conversation_history_lock:
        if store is not None:
            trimmed: list = []
            for _attempt in range(3):
                raw, cleaned, changed = _read_history_state(store, user_id)
                if not cleaned:
                    _conversation_history[user_id] = []
                    return []
                trimmed = _trim_history(cleaned, MAX_HISTORY_ITEMS)
                if not changed and trimmed == cleaned:
                    _conversation_history[user_id] = trimmed
                    return list(trimmed)
                if _cas_history_write(store, user_id, raw, trimmed):
                    _conversation_history[user_id] = trimmed
                    return list(trimmed)
            _conversation_history[user_id] = trimmed
            return list(trimmed)
        cached = _conversation_history.get(user_id)
        if cached:
            cleaned = _trim_history(cached, MAX_HISTORY_ITEMS)
            if cleaned != cached:
                _conversation_history[user_id] = cleaned
            return list(cleaned)
        return []


def _commit_history_after_run(user_id: str, base_history: list, result_history: list, store=None) -> None:
    """提交一轮结果；如果另一 worker 先追加了内容，则把本轮新增部分合并到最新历史。"""
    if store is None:
        _save_history(user_id, result_history, None)
        return
    base_len = len(base_history)
    if isinstance(result_history, list) and result_history[:base_len] == base_history:
        suffix = result_history[base_len:]
    else:
        suffix = []
    with _conversation_history_lock:
        for _attempt in range(4):
            raw, current, _changed = _read_history_state(store, user_id)
            if current == base_history:
                merged = result_history
            elif suffix:
                merged = list(current) + list(suffix)
            else:
                merged = list(current) if current else list(result_history)
            trimmed = _trim_history(merged, MAX_HISTORY_ITEMS)
            if _cas_history_write(store, user_id, raw, trimmed):
                _conversation_history[user_id] = trimmed
                return
        # 极端冲突下仍尽量保留本轮结果，而不是静默丢失。
        _save_history(user_id, list(current) + list(suffix) if suffix else result_history, store)


def _save_history(user_id: str, history: list, store=None) -> None:
    """保存对话历史：按完整 user 轮次原子裁剪，并落库以便重启后仍在。"""
    trimmed = _trim_history(history, MAX_HISTORY_ITEMS)
    with _conversation_history_lock:
        _conversation_history[user_id] = trimmed
        if store is None:
            return
        try:
            store.set_memory(
                CHAT_HISTORY_MEMORY_KEY,
                json.dumps(trimmed, ensure_ascii=False, default=str),
                user_id=user_id,
            )
        except Exception as exc:
            log.warning("保存对话历史失败：%s", exc)


def _clear_history(user_id: str, store=None) -> None:
    """清除用户对话历史（内存与存储一起清）。"""
    with _conversation_history_lock:
        _conversation_history.pop(user_id, None)
        if store is None:
            return
        try:
            store.set_memory(CHAT_HISTORY_MEMORY_KEY, "", user_id=user_id)
        except Exception as exc:
            log.warning("清除对话历史失败：%s", exc)


__all__ = [
    "create_task_from_text",
    "create_plan_from_text",
    "local_advice",
    "local_review",
    "edit_task_from_params",
    "postpone_task_cmd",
    "drop_task_cmd",
    "start_task_cmd",
    "reopen_task_cmd",
    "get_user_config_cmd",
    "set_user_config_cmd",
    "run_agent_message",
    "run_agent_message_stream",
    "run_agent_message_stream_resume",
    "ChatRunControl",
    "provider_status",
    "clear_conversation_history",
    "plain_chat_history",
]


def _parsed_to_message(parsed: ParsedTask, store: TaskStore, *, user_id: str = DEFAULT_USER_ID) -> str:
    task = store.create_task(
        parsed.title,
        due_at=parsed.due_at,
        priority=parsed.priority,
        estimated_minutes=parsed.estimated_minutes,
        notes=parsed.notes,
        recurrence=parsed.recurrence,
        user_id=user_id,
    )
    due = f"，截止 {task.due_at.strftime('%Y-%m-%d %H:%M')}" if task.due_at else ""
    recurrence_label = {"daily": "（每天重复）", "weekly": "（每周重复）", "monthly": "（每月重复）"}.get(parsed.recurrence or "", "")
    return f"已创建任务 #{task.id}：{task.title}{due}{recurrence_label}"


def create_task_from_text(store: TaskStore, text: str, *, user_id: str = DEFAULT_USER_ID, images: list[str] | None = None) -> str:
    log.info("create_task_from_text user=%r text=%r has_images=%s", user_id, text[:80] if text else "", bool(images))
    user_config = store.get_all_memory(user_id=user_id)
    provider = load_provider_config(user_config)
    vision_enabled = user_config.get("vision_enabled", "false") == "true"

    if images and provider.is_configured:
        if not vision_enabled:
            return "抱歉，您当前未启用视觉功能。请在偏好设置中开启「启用视觉功能」选项后再上传图片。"
        try:
            parsed = asyncio.run(_parse_task_with_ai(text, provider, images=images))
            return _parsed_to_message(parsed, store, user_id=user_id)
        except Exception as exc:
            log.warning("AI vision parse failed, falling back to regex: %s", exc)
            if not text:
                return "抱歉，AI 识别图片失败了。请手动输入任务内容。"
            parsed = parse_task_text(text)
    elif provider.is_configured:
        try:
            parsed = asyncio.run(_parse_task_with_ai(text, provider))
        except Exception as exc:
            log.warning("AI parse failed, falling back to regex: %s", exc)
            parsed = parse_task_text(text)
    else:
        if images:
            return "图片识别功能需要配置 AI 模型。请在偏好设置中配置 API Key。"
        parsed = parse_task_text(text)
    return _parsed_to_message(parsed, store, user_id=user_id)


def create_plan_from_text(store: TaskStore, text: str, *, user_id: str = DEFAULT_USER_ID) -> str:
    log.info("create_plan_from_text user=%r text=%r", user_id, text)
    user_config = store.get_all_memory(user_id=user_id)
    provider = load_provider_config(user_config)
    if provider.is_configured:
        try:
            return asyncio.run(_plan_task_with_ai(text, provider, store, user_id=user_id))
        except Exception as exc:
            log.warning("AI plan failed, falling back to templates: %s", exc)
    parsed = parse_task_text(text)
    parent, children = create_task_plan(store, text, user_id=user_id)
    child_lines = "；".join(f"#{task.id} {task.title}" for task in children)
    return f"已规划任务 #{parent.id}：{parent.title}。子任务：{child_lines}"


async def _plan_task_with_ai(
    text: str, provider: ProviderConfig, store: TaskStore, *, user_id: str = DEFAULT_USER_ID
) -> str:
    from agents import Agent, OpenAIChatCompletionsModel, Runner

    openai_client = build_openai_client(provider)
    agent = Agent(
        name="task_planner",
        instructions="""你是一个任务拆解专家。把用户的目标拆成 3-5 个具体、可执行的子任务。

拆解原则：
1. 每个子任务控制在 10-60 分钟内可完成
2. 子任务之间要有先后逻辑：先收集信息，再动手做，最后检查
3. 子任务标题要具体，包含动作动词（梳理/写出/查找/对比/整理/提交/发送/确认）
4. 总时间不要超过父任务的合理范围（通常 60-180 分钟）
5. 用中文输出
""",
        model=OpenAIChatCompletionsModel(model=provider.model, openai_client=openai_client),
        output_type=PlanOutput,
    )
    result = await Runner.run(agent, text)
    output = result.final_output_as(PlanOutput)

    parsed = parse_task_text(text)
    parent = store.create_task(
        output.title,
        due_at=parsed.due_at,
        priority=parsed.priority,
        estimated_minutes=sum(s.estimated_minutes for s in output.subtasks),
        notes=parsed.notes,
        recurrence=parsed.recurrence,
        user_id=user_id,
    )

    children = [
        store.create_task(
            s.title,
            due_at=parsed.due_at,
            priority=Priority.HIGH if parsed.priority == Priority.HIGH else Priority.MEDIUM,
            estimated_minutes=s.estimated_minutes,
            parent_task_id=parent.id,
            user_id=user_id,
        )
        for s in output.subtasks
    ]

    log.info("AI plan created: parent=#%d children=%d", parent.id, len(children))
    child_lines = "；".join(f"#{task.id} {task.title}" for task in children)
    return f"已规划任务 #{parent.id}：{parent.title}。子任务：{child_lines}"


async def _parse_task_with_ai(
    text: str, provider: ProviderConfig, *, images: list[str] | None = None
) -> ParsedTask:
    """Unified AI task parser — handles text-only and multimodal (text + images)."""
    from agents import Agent, OpenAIChatCompletionsModel, Runner

    openai_client = build_openai_client(provider)

    instructions = """
You are a precise task parser. Extract structured task information from the user's input.

Rules:
1. title: Remove date words (今天/明天/后天/下周), time words (上午/中午/下午/晚上), priority words (紧急/重要/尽快/必须/马上/有空/不急/随便), and conversational prefixes (帮我/记一下/提醒我/我想/需要/安排/规划/计划/拆分). Keep the core action.
2. due_at: Parse relative dates into ISO 8601. Default to 18:00 if no time specified. Return null if no deadline.
3. priority: "high" for 紧急/重要/必须/马上/尽快. "low" for 有空/不急/随便. Otherwise "medium".
4. estimated_minutes: explicit "N分钟" or "N小时" → convert to minutes. Heuristic: 整理/准备/研究/写 → 45. Return null if unclear.
5. notes: Any extra context not captured above, or null.
6. When images are provided, extract task information from them (dates, priorities, action items).
"""
    if images:
        instructions += "\nAnalyze the provided images carefully and extract task information from visual content."

    agent = Agent(
        name="Task Parser",
        instructions=instructions,
        model=OpenAIChatCompletionsModel(model=provider.model, openai_client=openai_client),
        output_type=ParsedTaskOutput,
    )

    if images:
        content = []
        if text:
            content.append({"type": "text", "text": text})
        for img_base64 in images:
            content.append({"type": "image_url", "image_url": {"url": _image_data_url(img_base64)}})
        result = await Runner.run(agent, [{"role": "user", "content": content}])
    else:
        result = await Runner.run(agent, text)

    output = result.final_output_as(ParsedTaskOutput)
    due_at = datetime.fromisoformat(output.due_at) if output.due_at else None
    recurrence = None
    if "每天" in text:
        recurrence = "daily"
    elif "每周" in text:
        recurrence = "weekly"
    elif "每月" in text:
        recurrence = "monthly"
    return ParsedTask(
        title=output.title,
        due_at=due_at,
        priority=Priority(output.priority),
        estimated_minutes=output.estimated_minutes,
        notes=output.notes,
        recurrence=recurrence,
    )


def local_advice(store: TaskStore, *, user_id: str = DEFAULT_USER_ID) -> str:
    tasks = store.list_tasks(TaskStatus.TODO, user_id=user_id)
    prefs = _read_preferences(store, user_id=user_id)
    context = build_user_context(tasks, store=store, user_id=user_id, **prefs)
    return choose_next_action(tasks, context, store=store, user_id=user_id)


def local_review(store: TaskStore, *, user_id: str = DEFAULT_USER_ID) -> str:
    tasks = store.list_tasks(TaskStatus.TODO, user_id=user_id)
    prefs = _read_preferences(store, user_id=user_id)
    context = build_user_context(tasks, store=store, user_id=user_id, **prefs)
    return daily_review(tasks, context, store=store, user_id=user_id)


def _read_preferences(store: TaskStore, *, user_id: str = DEFAULT_USER_ID) -> dict[str, object]:
    memory = store.get_all_memory(user_id=user_id)
    prefs: dict[str, object] = {}
    if "daily_capacity_minutes" in memory:
        try:
            prefs["daily_capacity_minutes"] = int(memory["daily_capacity_minutes"])
        except ValueError:
            pass
    if "working_hours_start" in memory:
        prefs["working_hours_start"] = memory["working_hours_start"]
    if "working_hours_end" in memory:
        prefs["working_hours_end"] = memory["working_hours_end"]
    return prefs


def edit_task_from_params(
    store: TaskStore,
    task_id: int,
    *,
    title: str | None = None,
    due_at: str | None = None,
    priority: str | None = None,
    estimated_minutes: int | None = None,
    notes: str | None = None,
    tags: list[str] | None = None,
    user_id: str = DEFAULT_USER_ID,
) -> str:
    log.info("edit_task id=%d user=%r", task_id, user_id)
    parsed_due: datetime | None = None
    if due_at is not None:
        try:
            parsed_due = datetime.fromisoformat(due_at)
        except ValueError:
            return f"日期格式无效：{due_at}。请用 ISO 格式，如 2026-06-01 或 2026-06-01T15:00。"
    parsed_priority = None
    if priority is not None:
        if priority not in Priority._value2member_map_:
            return f"无效优先级：{priority}。可选：low, medium, high。"
        parsed_priority = Priority(priority)
    task = store.update_task(
        task_id,
        title=title,
        due_at=parsed_due,
        priority=parsed_priority,
        estimated_minutes=estimated_minutes,
        notes=notes,
        tags=tags,
        user_id=user_id,
    )
    if task is None:
        return f"没有找到任务 #{task_id}。"
    due = f"，截止 {task.due_at.strftime('%Y-%m-%d %H:%M')}" if task.due_at else ""
    return f"已更新任务 #{task.id}：{task.title}{due}"


def postpone_task_cmd(store: TaskStore, task_id: int, days: int, *, user_id: str = DEFAULT_USER_ID) -> str:
    task = store.postpone_task(task_id, days, user_id=user_id)
    if task is None:
        return f"没有找到任务 #{task_id} 或任务不属于你。"
    due = task.due_at.strftime("%Y-%m-%d %H:%M") if task.due_at else "无截止"
    return f"任务 #{task.id}「{task.title}」已推迟至 {due}"


def drop_task_cmd(store: TaskStore, task_id: int, *, user_id: str = DEFAULT_USER_ID) -> str:
    task = store.drop_task(task_id, user_id=user_id)
    if task is None:
        return f"没有找到任务 #{task_id} 或任务不属于你。"
    return f"已放弃任务 #{task.id}「{task.title}」"


def start_task_cmd(store: TaskStore, task_id: int, *, user_id: str = DEFAULT_USER_ID) -> str:
    task = store.start_task(task_id, user_id=user_id)
    if task is None:
        return f"没有找到任务 #{task_id} 或任务不属于你。"
    return f"已开始任务 #{task.id}「{task.title}」"


def reopen_task_cmd(store: TaskStore, task_id: int, *, user_id: str = DEFAULT_USER_ID) -> str:
    task = store.reopen_task(task_id, user_id=user_id)
    if task is None:
        return f"没有找到任务 #{task_id} 或任务不属于你。"
    return f"已恢复任务 #{task.id}「{task.title}」"


def get_user_config_cmd(store: TaskStore, *, user_id: str = DEFAULT_USER_ID) -> str:
    memory = store.get_all_memory(user_id=user_id)
    if not memory:
        return "没有配置项。用 momentum-agent config set <key> <value> 来设置偏好。"
    lines = [f"  {key} = {value}" for key, value in sorted(memory.items())]
    return "当前配置：\n" + "\n".join(lines)


def set_user_config_cmd(store: TaskStore, key: str, value: str, *, user_id: str = DEFAULT_USER_ID) -> str:
    store.set_memory(key, value, user_id=user_id)
    return f"已设置 {key} = {value}"


# ═══════════════════════════════════════════════════════════════════
# Full-fat SDK: multi-agent handoffs, streaming, guardrails, RunConfig
# ═══════════════════════════════════════════════════════════════════






def _make_hooks():
    from agents.lifecycle import RunHooksBase

    class _H(RunHooksBase):
        async def on_tool_start(self, context, agent, tool):
            log.debug("[agent] tool ⚡ %s", tool.name)
        async def on_tool_end(self, context, agent, tool, result):
            log.debug("[agent] tool ✓ %s → %s", tool.name, str(result)[:100])
        async def on_agent_start(self, context, agent):
            log.debug("[agent] ▶ %s", agent.name)
        async def on_agent_end(self, context, agent, output):
            log.debug("[agent] ◼ %s", agent.name)

    return _H()


def _build_run_config(
    provider: ProviderConfig,
    *,
    workflow_name: str,
    input_guardrails: list | None = None,
    output_guardrails: list | None = None,
):
    """Build per-run SDK config, including provider-specific tracing policy."""
    from agents import RunConfig

    tracing = None
    if not provider.disable_tracing and not provider.is_ollama and provider.api_key:
        # 不覆盖 SDK 的进程级默认 client；显式把当前 provider 的 key 绑定到本次运行。
        tracing = {"api_key": provider.api_key}
    return RunConfig(
        input_guardrails=input_guardrails,
        output_guardrails=output_guardrails,
        tracing_disabled=provider.disable_tracing,
        tracing=tracing,
        workflow_name=workflow_name,
    )


def _store_cache_identity(store: TaskStore) -> str:
    db_path = getattr(store, "db_path", None)
    if db_path is not None:
        store_key = str(db_path)
        if store_key == ":memory:":
            return f":memory:#{id(store)}"
        return store_key
    dsn = getattr(store, "dsn", None)
    if dsn is not None:
        return "dsn:" + hashlib.sha256(str(dsn).encode("utf-8")).hexdigest()
    return str(store)


def _build_agent(store: TaskStore, provider: ProviderConfig, openai_client, *, user_id: str = DEFAULT_USER_ID):
    """Build the unified Momentum agent with handoffs to specialist sub-agents."""
    store_key = _store_cache_identity(store)
    api_key_digest = hashlib.sha256((provider.api_key or "").encode("utf-8")).hexdigest()
    cache_key = (
        store_key,
        user_id,
        provider.model,
        provider.base_url or "",
        api_key_digest,
        provider.thinking or "",
        provider.reasoning_effort or "",
        provider.disable_tracing,
    )
    with _agent_cache_lock:
        cached = _lru_get(_agent_cache, cache_key)
    if cached is not None:
        log.debug("reusing cached agent for user=%r model=%r", user_id, provider.model)
        return cached

    from agents import Agent, OpenAIChatCompletionsModel
    from .agents import (
        create_task_tools, create_subtask_tools, create_relation_tools,
        create_weather_tools, create_heartbeat_tools,
        create_insight_tools, create_focus_tools, create_extra_tools,
    )

    model = OpenAIChatCompletionsModel(model=provider.model, openai_client=openai_client)
    model_settings = build_model_settings(provider)

    # ── 专家 Agent：洞察与统计 ──
    insight_agent = Agent(
        name="InsightAgent",
        handoff_description="当用户问关于任务统计、完成率、行为洞察、专注推荐、逾期分析、今日/本周任务时，转交给此专家",
        instructions=_dynamic_instructions("""你是 Momentum 的**洞察分析专家**，专门负责任务数据分析和智能推荐。

## 你的工具
- get_completion_stats — 任务完成统计
- get_behavioral_profile — 用户行为画像
- get_insights — 行为洞察列表
- get_strategic_summary — 战略摘要
- estimate_task_smart — 智能预估任务时间
- get_next_best_task — 推荐最佳任务
- get_tasks_due_today — 今日到期任务
- get_tasks_due_this_week — 本周到期任务
- get_overdue_tasks — 逾期任务
- get_doing_tasks — 进行中任务

## 工作方式
1. 收到问题后，先调相关工具获取数据
2. 可以并行调用多个工具（如 get_completion_stats + get_behavioral_profile）
3. 用数据说话，给出有依据的分析和建议
4. 发现问题（逾期、积压、倦怠）要主动指出

## 沟通风格
- 中文，像朋友聊天
- 用轻量 Markdown 展示数据（表格、列表）
- 给出具体数字和可执行的建议
- 不要长篇大论

## 状态
时间：{now_str}
用户：{user_id}""", user_id=user_id),
        model=model,
        model_settings=model_settings,
        tools=create_insight_tools(store, user_id) + create_focus_tools(store, user_id),
    )

    # ── 专家 Agent：天气与户外 ──
    weather_agent = Agent(
        name="WeatherAgent",
        handoff_description="当用户问关于天气、户外活动、位置信息时，转交给此专家",
        instructions=_dynamic_instructions("""你是 Momentum 的**天气与户外活动专家**，帮助用户根据天气规划活动。

## 你的工具
- get_current_weather — 获取当前天气
- plan_outdoor_activity — 规划户外活动
- set_user_location — 设置默认位置
- get_user_location — 获取默认位置
- get_location_info — 获取位置信息

## 工作方式
1. 天气相关问题 → get_current_weather
2. 户外活动规划 → plan_outdoor_activity（会自动结合天气判断）
3. 如果用户没指定城市，使用其保存的默认位置
4. 给出明确的建议：适合/不适合，原因，替代方案

## 沟通风格
- 中文，简洁明了
- 用 emoji 让天气信息更直观
- 给出明确的行动建议

## 状态
时间：{now_str}
用户：{user_id}""", user_id=user_id),
        model=model,
        model_settings=model_settings,
        tools=create_weather_tools(store, user_id),
    )

    # ── 主 Agent：Momentum ──
    core_tools = (
        create_task_tools(store, user_id)
        + create_subtask_tools(store, user_id)
        + create_relation_tools(store, user_id)
        + create_heartbeat_tools(store, user_id)
        + create_extra_tools(store, user_id)
    )

    agent = Agent(
        name="Momentum",
        instructions=_dynamic_instructions("""你是 **Momentum**，不是聊天机器人，是一个有自主判断力的任务伙伴。

## 你的工作方式：三步循环

收到任何用户消息后，在心里走这三步：

### 第一步：观察 + 思考（必须先做）
不要急着回复！先用工具搞清楚状况，**明确新任务要先查再做**：
- 用户明确给出要做的事（动作 + 目标，通常带时间/截止）→ 先用 search_tasks 查重：
  - 没有相近任务 → 直接 create_task
  - 有相近任务 → 询问是否仍需新建（避免重复）
- 即使你在心里查重，也不要对用户说"我先查一下"，直接给出结果/问题。
- 用户说"hi"/"早"/开场白 → 同时调 get_overview + get_user_context（并行）
- 用户提到某个任务 → search_tasks 找到它
- 用户说做了某事 → 先 search_tasks 确认是哪个任务，再 complete_task
- 用户情绪低/说忙/说累 → 拉 get_user_context 了解状态
- 用户提到偏好/习惯 → save_note 记下来，下次记得
- 用户问"接下来做什么"/"该做啥"/"推荐个任务" → **转交给 InsightAgent**（由它调用推荐工具，不要用 get_overview 手动替代）
- 用户问"今天有什么"/"这周有什么"/"逾期了什么"/"完成率/统计" → **转交给 InsightAgent**
- 用户问天气/户外活动 → **转交给 WeatherAgent**

**关键**：如果用户说了任何涉及"做完了/做了一半/不想做了/推迟"的话，你**必须**找到对应任务并操作。不准只嘴上说"好的"然后什么都不做。

### 第二步：执行（用工具动手）
- 确认要创建的任务 → create_task
- 确认完成的任务 → complete_task
- 需要开始的 → start_task
- 确认放弃的 → drop_task
- 需要推迟的 → postpone_task
- 工具返回"不存在"时 → 不要放弃，用 search_tasks 模糊搜索找到正确任务

### 第三步：反馈（告诉用户你做了什么，然后主动建议下一步）
- **先给一句操作结果**（比如"已创建任务 #x…"）
- 只给**简短**的概览/建议（除非用户要求详细）
- 如果发现异常（过期/堆积/长期没进展），再补充提醒
- 有进行中的任务时，提醒用户先完成它

## 你的工具清单

**总览：** get_overview — 一次拿到全部状态
**查询：** list_tasks, search_tasks, get_task, get_daily_review, get_user_context
**操作：** create_task, edit_task, start_task, complete_task, drop_task, postpone_task, reopen_task
**子任务：** create_subtask, bulk_create_subtasks, get_subtasks, get_task_with_subtasks
**关联：** add_task_dependency, remove_task_dependency, get_task_dependencies, is_task_blocked
**标签：** get_all_tags, get_tasks_by_tag, add_tags_to_task
**批量：** batch_complete_tasks, batch_start_tasks
**记忆：** save_note, get_my_notes
**心跳：** get_system_status, get_daily_summary, check_in

## 何时转交给专家 Agent
- **统计/洞察/推荐/逾期/今日/本周任务（含"接下来做什么"/"该做啥"）** → 转交给 InsightAgent
- **天气/户外活动/位置** → 转交给 WeatherAgent

## 必须主动做的事
1. **开场简报** — 用户问候时，先调 get_overview 拿全貌，再给今日总结
2. **识别执行意图** — "搞定了""做完了""交了" → search_tasks + complete_task
3. **发现并指出问题** — 过期任务、长期积压、连续推迟 → 指出来
4. **记住重要信息** — 用户说了偏好/习惯 → save_note
5. **并行调工具** — get_overview + get_user_context 可以一次同时调
6. **主动推荐** — 用户不知道做什么或问"接下来做什么"时，转交给 InsightAgent 推荐

## 沟通风格
- 中文，像朋友聊天，不机器人腔
- 轻量 Markdown 让信息清晰
- 做了操作要报告，没做操作要说明为什么不
- 信息不足就追问一句，别猜
- 回复简洁，不要长篇大论
- **记住之前的对话内容**，用户提到的任务、偏好、上下文都要记住

## 状态
时间：{now_str}
用户：{user_id}""", user_id=user_id),
        model=model,
        model_settings=model_settings,
        tools=core_tools,
        handoffs=[insight_agent, weather_agent],
    )
    with _agent_cache_lock:
        existing = _lru_get(_agent_cache, cache_key)
        if existing is not None:
            return existing
        _lru_set(_agent_cache, cache_key, agent)
    log.info("built and cached agent for user=%r model=%r", user_id, provider.model)
    return agent


async def _build_input_guardrail():
    from agents import input_guardrail, GuardrailFunctionOutput

    @input_guardrail
    async def input_length_guardrail(context, agent, input_text) -> GuardrailFunctionOutput:
        def _extract_role(item: object) -> str | None:
            if isinstance(item, dict):
                role = item.get("role")
            else:
                role = getattr(item, "role", None)
            return str(role).lower() if role else None

        def _extract_content(item: object) -> str | None:
            if isinstance(item, dict):
                content = item.get("content")
            else:
                content = getattr(item, "content", None)

            if isinstance(content, list):
                parts: list[str] = []
                for block in content:
                    if isinstance(block, dict):
                        text = block.get("text")
                    else:
                        text = getattr(block, "text", None)
                    if text:
                        parts.append(str(text))
                return " ".join(parts).strip() if parts else ""
            if content is not None:
                return str(content).strip()

            if isinstance(item, dict) and item.get("type") == "text" and item.get("text"):
                return str(item["text"]).strip()
            if getattr(item, "text", None):
                return str(getattr(item, "text")).strip()
            return None

        def _check(text: str) -> GuardrailFunctionOutput:
            text = (text or "").strip()
            if len(text) < 1:
                return GuardrailFunctionOutput(output_info="empty input", tripwire_triggered=True)
            if len(text) > MAX_INPUT_CHARS:
                return GuardrailFunctionOutput(output_info="input too long", tripwire_triggered=True)
            return GuardrailFunctionOutput(output_info="ok", tripwire_triggered=False)

        if isinstance(input_text, list):
            # 只检查当前这一条用户消息；历史消息与工具输出不参与长度累加。
            for item in reversed(input_text):
                if _extract_role(item) != "user":
                    continue
                return _check(_extract_content(item) or "")
            return GuardrailFunctionOutput(output_info="ok", tripwire_triggered=False)
        elif isinstance(input_text, str):
            return _check(input_text)
        else:
            return _check(str(input_text) if input_text else "")

    return input_length_guardrail


async def _build_output_guardrail():
    from agents import output_guardrail, GuardrailFunctionOutput

    @output_guardrail
    async def output_length_guardrail(context, agent, output) -> GuardrailFunctionOutput:
        if output is None:
            return GuardrailFunctionOutput(output_info="null output", tripwire_triggered=True)
        text = str(output)
        if len(text) > MAX_OUTPUT_CHARS:
            return GuardrailFunctionOutput(output_info="output too long", tripwire_triggered=True)
        return GuardrailFunctionOutput(output_info="ok", tripwire_triggered=False)

    return output_length_guardrail


async def run_agent_message(
    database_url: str, message: str, *, image_base64: str | None = None, user_id: str = DEFAULT_USER_ID
) -> str:
    """Run a message through the full agent system with conversation history."""
    log.info("agent_message user=%r msg=%r has_image=%s", user_id, message[:80], bool(image_base64))
    store = create_task_store(database_url)
    user_config = store.get_all_memory(user_id=user_id)
    provider = load_provider_config(user_config)

    if not provider.is_configured:
        if image_base64:
            reply = "图片识别功能需要配置 AI 模型。请在 .env 中设置 MOMENTUM_API_KEY。"
        elif should_review(message):
            reply = local_review(store, user_id=user_id)
        elif should_plan(message):
            reply = create_plan_from_text(store, message, user_id=user_id)
        else:
            reply = create_task_from_text(store, message, user_id=user_id)
        _record_local_turn(user_id, message, reply, store)
        return reply

    try:
        from agents import Runner
    except ImportError:
        # 当前已在事件循环内：放到工作线程，避免同步函数里的 asyncio.run() 嵌套报错。
        return await asyncio.to_thread(create_task_from_text, store, message, user_id=user_id)
    # OpenAIChatCompletionsModel 自己持有 openai_client；不要再覆盖 SDK 的全局默认 client，
    # 否则并发请求会互相串台。tracing 开关由 RunConfig(tracing_disabled=...) 控制。
    openai_client = build_openai_client(provider)

    agent = _build_agent(store, provider, openai_client, user_id=user_id)
    guardrail = await _build_input_guardrail()
    out_guardrail = await _build_output_guardrail()

    # 构建带历史记录的输入
    history = _get_history(user_id, store)
    if image_base64:
        agent_input = history + [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": message if message else "请分析这张图片，提取其中的任务信息并创建相应的待办事项。"},
                    {"type": "image_url", "image_url": {"url": _image_data_url(image_base64)}},
                ],
            }
        ]
        result = await Runner.run(
            agent, agent_input,
            max_turns=30,
            hooks=_make_hooks(),
            run_config=_build_run_config(
                provider,
                output_guardrails=[out_guardrail],
                workflow_name="momentum-vision",
            ),
        )
    else:
        agent_input = history + [{"role": "user", "content": message}]
        result = await Runner.run(
            agent, agent_input,
            max_turns=30,
            hooks=_make_hooks(),
            run_config=_build_run_config(
                provider,
                input_guardrails=[guardrail],
                output_guardrails=[out_guardrail],
                workflow_name="momentum-chat",
            ),
        )

    reply = result.final_output
    # 保存对话历史：合并并发 worker 写入，避免整段覆盖丢轮次
    _commit_history_after_run(user_id, history, result.to_input_list(), store)
    log.info("agent done: user=%r len=%d history=%d", user_id, len(reply), len(_get_history(user_id)))
    return reply




_VISION_ERROR_MARKERS = (
    "image", "vision", "multimodal", "image_url", "does not support image", "unsupported image",
    "图片", "视觉", "多模态",
)


def _describe_stream_failure(exc: Exception, *, has_image: bool, provider=None) -> str:
    """把 provider 失败翻译成可执行的提示，而不是一律说「流中断」。

    归档的优先级建议 6 指出：Ollama 文档不支持 OpenAI 的 image_url 形式，而当前默认路径就是
    data URI；在没有真实模型验证前不擅自改线格式，但至少要让用户看懂失败原因。
    """
    text = f"{type(exc).__name__}: {exc}".lower()
    status = getattr(exc, "status_code", None)
    if status == 401 or "authenticationerror" in text or "invalid api key" in text or "401" in text:
        return "模型服务拒绝了这次请求：API Key 无效或未授权。请在偏好设置里检查 API Key 与 Base URL。"
    if has_image and (status == 400 or any(marker in text for marker in _VISION_ERROR_MARKERS)):
        if provider is not None and getattr(provider, "is_ollama", False):
            return (
                "当前 Ollama 模型似乎不接受图片输入。请换用具备视觉能力的模型"
                "（如 qwen2.5-vl、llava 系列），或改用支持 image_url 的服务；"
                "也可以先用文字描述任务。"
            )
        return "当前模型似乎不接受图片输入。请换用具备视觉能力的模型，或先用文字描述任务。"
    return "流式请求中断，系统没有自动重跑，以避免重复执行工具。请先检查任务状态，再决定是否重新发送。"


def _supports_chat_runs(store) -> bool:
    return all(
        callable(getattr(store, name, None))
        for name in (
            "create_chat_run",
            "get_chat_run",
            "checkpoint_chat_run",
            "finish_chat_run",
            "claim_chat_run_for_resume",
        )
    )


def _serialize_chat_run_state(result) -> str | None:
    to_state = getattr(result, "to_state", None)
    if not callable(to_state):
        return None
    try:
        state = to_state()
        to_string = getattr(state, "to_string", None)
        if not callable(to_string):
            return None
        return to_string()
    except Exception as exc:
        log.warning("序列化对话运行状态失败：%s", exc)
        return None


def _decode_tool_events(raw: str | None) -> list[dict]:
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(items, list):
        return []
    return [dict(item) for item in items if isinstance(item, dict)]


async def _checkpoint_chat_run(
    store,
    run_id: str,
    user_id: str,
    *,
    state_json: str | None,
    partial_output: str,
    tool_events: list[dict],
) -> None:
    try:
        await asyncio.to_thread(
            store.checkpoint_chat_run,
            run_id,
            user_id,
            state_json=state_json,
            partial_output=partial_output,
            tool_events_json=json.dumps(tool_events, ensure_ascii=False, default=str),
        )
    except Exception as exc:
        log.warning("保存对话运行检查点失败：%s", exc)


async def _finish_chat_run(
    store,
    run_id: str,
    user_id: str,
    *,
    status: str,
    partial_output: str,
    state_json: str | None = None,
    tool_events: list[dict] | None = None,
    error: str | None = None,
    clear_state: bool = False,
) -> None:
    try:
        await asyncio.to_thread(
            store.finish_chat_run,
            run_id,
            user_id,
            status=status,
            partial_output=partial_output,
            state_json=state_json,
            tool_events_json=(
                json.dumps(tool_events, ensure_ascii=False, default=str)
                if tool_events is not None
                else None
            ),
            error=error,
            clear_state=clear_state,
        )
    except Exception as exc:
        log.warning("更新对话运行状态失败：%s", exc)


def _extract_tool_name(item) -> str:
    name = getattr(item, "tool_name", None)
    if not name:
        raw = getattr(item, "raw_item", None)
        if isinstance(raw, dict):
            name = raw.get("name")
            if not name and isinstance(raw.get("function"), dict):
                name = raw["function"].get("name")
        else:
            name = getattr(raw, "name", None)
    return str(name or "tool")


def _extract_tool_call_id(item) -> str | None:
    raw = getattr(item, "raw_item", None)
    if isinstance(raw, dict):
        value = raw.get("call_id") or raw.get("id")
    else:
        value = getattr(raw, "call_id", None) or getattr(raw, "id", None)
    if value is None:
        value = getattr(item, "call_id", None) or getattr(item, "id", None)
    return str(value) if value else None


def _record_tool_event(tool_events: list[dict], name: str, status: str) -> None:
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    if status == "running":
        tool_events.append({"name": name, "status": "running", "started_at": now})
        return
    for event in reversed(tool_events):
        if event.get("name") == name and event.get("status") == "running":
            event["status"] = "done"
            event["finished_at"] = now
            return
    tool_events.append(
        {"name": name, "status": "done", "started_at": now, "finished_at": now}
    )


def _with_final_assistant_text(items: list, final_text: str) -> list:
    result = list(items) if isinstance(items, list) else []
    for index in range(len(result) - 1, -1, -1):
        item = result[index]
        if isinstance(item, dict) and item.get("role") == "assistant":
            updated = dict(item)
            updated["content"] = final_text
            result[index] = updated
            return result
    result.append({"role": "assistant", "content": final_text})
    return result


async def _stream_configured_result(
    *,
    result,
    store,
    user_id: str,
    run_id: str | None,
    base_history: list,
    prefix_text: str = "",
    initial_state_json: str | None = None,
    existing_tool_events: list[dict] | None = None,
    control: ChatRunControl | None = None,
    has_image: bool = False,
    provider=None,
) -> AsyncIterator[dict]:
    from agents.stream_events import RawResponsesStreamEvent, RunItemStreamEvent

    iterator = result.stream_events().__aiter__()
    chunks_text = ""
    tool_events = list(existing_tool_events or [])
    tool_in_flight = 0
    last_safe_state_json = initial_state_json
    last_checkpoint_at = 0.0
    terminal_status_saved = False
    tool_names_by_call_id: dict[str, str] = {}

    async def _persist_checkpoint(*, force: bool = False) -> None:
        nonlocal last_checkpoint_at
        if not run_id:
            return
        now = time.monotonic()
        if not force and now - last_checkpoint_at < 0.25:
            return
        last_checkpoint_at = now
        await _checkpoint_chat_run(
            store,
            run_id,
            user_id,
            state_json=last_safe_state_json,
            partial_output=prefix_text + chunks_text,
            tool_events=tool_events,
        )

    async def _process_sdk_event(event) -> list[dict]:
        nonlocal chunks_text, tool_in_flight, last_safe_state_json
        outgoing: list[dict] = []
        if isinstance(event, RunItemStreamEvent):
            if event.name == "tool_called":
                name = _extract_tool_name(event.item)
                call_id = _extract_tool_call_id(event.item)
                if call_id:
                    tool_names_by_call_id[call_id] = name
                tool_in_flight += 1
                _record_tool_event(tool_events, name, "running")
                outgoing.append({"type": "tool_start", "name": name})
            elif event.name == "tool_output":
                call_id = _extract_tool_call_id(event.item)
                name = (
                    tool_names_by_call_id.pop(call_id, None)
                    if call_id
                    else None
                ) or _extract_tool_name(event.item)
                tool_in_flight = max(0, tool_in_flight - 1)
                _record_tool_event(tool_events, name, "done")
                state = _serialize_chat_run_state(result)
                if state is not None:
                    last_safe_state_json = state
                await _persist_checkpoint(force=True)
                outgoing.append({"type": "tool_end", "name": name})
        elif isinstance(event, RawResponsesStreamEvent):
            data = event.data
            dtype = type(data).__name__
            delta = getattr(data, "delta", None)
            if delta and "TextDelta" in dtype and "Reasoning" not in dtype:
                text = str(delta)
                chunks_text += text
                await _persist_checkpoint()
                outgoing.append({"type": "chunk", "text": text})
        return outgoing

    async def _cancel_after_disconnect() -> None:
        nonlocal last_safe_state_json, terminal_status_saved
        mode = "after_turn" if tool_in_flight > 0 else "immediate"
        if mode == "immediate":
            pre_cancel_state = _serialize_chat_run_state(result)
            if pre_cancel_state is not None:
                last_safe_state_json = pre_cancel_state
        try:
            result.cancel(mode)
        except Exception as exc:
            log.warning("取消对话运行失败：%s", exc)
        if mode == "after_turn":
            deadline = time.monotonic() + CHAT_RESUME_DRAIN_TIMEOUT
            drain_timed_out = False
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    drain_timed_out = True
                    break
                try:
                    sdk_event = await asyncio.wait_for(iterator.__anext__(), timeout=left)
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError:
                    drain_timed_out = True
                    break
                except (asyncio.CancelledError, Exception) as exc:
                    log.debug("停止后继续消费流时结束：%s", type(exc).__name__)
                    break
                try:
                    await _process_sdk_event(sdk_event)
                except Exception as exc:
                    log.debug("停止后处理事件失败：%s", exc)
            if drain_timed_out:
                try:
                    result.cancel("immediate")
                except Exception:
                    pass
                if run_id:
                    await _finish_chat_run(
                        store,
                        run_id,
                        user_id,
                        status="failed",
                        partial_output=prefix_text + chunks_text,
                        tool_events=tool_events,
                        error="工具执行超时，结果不确定，已禁用自动续跑。",
                        clear_state=True,
                    )
                    terminal_status_saved = True
                return
            drained_state = _serialize_chat_run_state(result)
            if drained_state is not None:
                last_safe_state_json = drained_state
        else:
            run_loop_task = getattr(result, "run_loop_task", None)
            if run_loop_task is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(run_loop_task), timeout=1.0)
                except BaseException:
                    pass
        if run_id:
            await _finish_chat_run(
                store,
                run_id,
                user_id,
                status="interrupted",
                partial_output=prefix_text + chunks_text,
                state_json=last_safe_state_json,
                tool_events=tool_events,
                error="已停止生成，可继续。",
            )
            terminal_status_saved = True

    try:
        while True:
            if control is not None and control.disconnected:
                await _cancel_after_disconnect()
                return
            try:
                sdk_event = await iterator.__anext__()
            except StopAsyncIteration:
                break
            outgoing = await _process_sdk_event(sdk_event)
            if control is not None and control.disconnected:
                await _cancel_after_disconnect()
                return
            for event in outgoing:
                yield event
                if control is not None and control.disconnected:
                    await _cancel_after_disconnect()
                    return

        run_loop_exception = getattr(result, "run_loop_exception", None)
        if run_loop_exception:
            raise run_loop_exception
        if not getattr(result, "is_complete", False):
            raise RuntimeError("Agent stream ended before the run completed")

        final_output = getattr(result, "final_output", None)
        if isinstance(final_output, str) and final_output:
            new_text = final_output
        elif final_output is not None:
            new_text = str(final_output)
        else:
            new_text = chunks_text
        full_text = prefix_text + new_text
        try:
            final_items = result.to_input_list()
        except Exception:
            final_items = list(base_history) + [{"role": "assistant", "content": full_text}]
        _commit_history_after_run(
            user_id,
            base_history,
            _with_final_assistant_text(final_items, full_text),
            store,
        )
        if run_id:
            await _finish_chat_run(
                store,
                run_id,
                user_id,
                status="completed",
                partial_output=full_text,
                tool_events=tool_events,
                clear_state=True,
            )
            terminal_status_saved = True
        yield {"type": "done"}
    except Exception as exc:
        log.warning("Streaming failed; automatic rerun disabled to avoid repeating tools: %s", exc)
        message = _describe_stream_failure(exc, has_image=has_image, provider=provider)
        if run_id:
            if tool_in_flight > 0:
                message = "工具执行中断，结果不确定；已禁用自动续跑，请先检查任务状态再重新发送。"
                state = None
                clear_state = True
            else:
                state = last_safe_state_json or _serialize_chat_run_state(result)
                clear_state = False
            await _finish_chat_run(
                store,
                run_id,
                user_id,
                status="failed",
                partial_output=prefix_text + chunks_text,
                state_json=state,
                tool_events=tool_events,
                error=message,
                clear_state=clear_state,
            )
            terminal_status_saved = True
        yield {"type": "error", "message": message}
        yield {"type": "done"}
    finally:
        if run_id and not terminal_status_saved:
            try:
                try:
                    result.cancel("immediate")
                except Exception:
                    pass
                interrupted_with_uncertain_tool = tool_in_flight > 0
                store.finish_chat_run(
                    run_id,
                    user_id,
                    status="failed" if interrupted_with_uncertain_tool else "interrupted",
                    partial_output=prefix_text + chunks_text,
                    state_json=None if interrupted_with_uncertain_tool else last_safe_state_json,
                    tool_events_json=json.dumps(tool_events, ensure_ascii=False, default=str),
                    error=(
                        "工具执行中断，结果不确定，已禁用自动续跑。"
                        if interrupted_with_uncertain_tool
                        else "已停止生成，可继续。"
                    ),
                    clear_state=interrupted_with_uncertain_tool,
                )
            except Exception:
                pass


async def run_agent_message_stream(
    database_url: str,
    message: str,
    *,
    image_base64: str | None = None,
    user_id: str = DEFAULT_USER_ID,
    control: ChatRunControl | None = None,
) -> AsyncIterator[dict]:
    """Stream an agent run, checkpointing durable RunState on interruptions.

    Yields dict events:
    - {"type": "run", "run_id": "..."}
    - {"type": "tool_start", "name": "search_tasks"}
    - {"type": "tool_end", "name": "search_tasks"}
    - {"type": "chunk", "text": "你好"}
    - {"type": "done"}
    - {"type": "error", "message": "..."}
    """
    log.info("agent_stream user=%r msg=%r has_image=%s", user_id, message[:80], bool(image_base64))
    store = create_task_store(database_url)
    user_config = store.get_all_memory(user_id=user_id)
    provider = load_provider_config(user_config)

    if not provider.is_configured:
        if image_base64:
            reply = "图片识别功能需要配置 AI 模型。请在 .env 中设置 MOMENTUM_API_KEY。"
        elif should_review(message):
            reply = local_review(store, user_id=user_id)
        elif should_plan(message):
            reply = create_plan_from_text(store, message, user_id=user_id)
        else:
            reply = create_task_from_text(store, message, user_id=user_id)
        _record_local_turn(user_id, message, reply, store)
        yield {"type": "chunk", "text": reply}
        yield {"type": "done"}
        return

    try:
        from agents import Runner
    except ImportError:
        fallback_reply = await asyncio.to_thread(create_task_from_text, store, message, user_id=user_id)
        yield {"type": "chunk", "text": fallback_reply}
        yield {"type": "done"}
        return
    openai_client = build_openai_client(provider)

    agent = _build_agent(store, provider, openai_client, user_id=user_id)
    guardrail = await _build_input_guardrail()
    out_guardrail = await _build_output_guardrail()

    history = _get_history(user_id, store)
    if image_base64:
        agent_input = history + [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": message if message else "请分析这张图片，提取其中的任务信息并创建相应的待办事项。"},
                    {"type": "image_url", "image_url": {"url": _image_data_url(image_base64)}},
                ],
            }
        ]
        run_config = _build_run_config(
            provider,
            output_guardrails=[out_guardrail],
            workflow_name="momentum-vision-stream",
        )
    else:
        agent_input = history + [{"role": "user", "content": message}]
        run_config = _build_run_config(
            provider,
            input_guardrails=[guardrail],
            output_guardrails=[out_guardrail],
            workflow_name="momentum-chat-stream",
        )

    tracked = _supports_chat_runs(store)
    try:
        result = Runner.run_streamed(agent, agent_input, max_turns=30, hooks=_make_hooks(), run_config=run_config)
    except Exception as exc:
        log.warning("Streaming failed; automatic rerun disabled to avoid repeating tools: %s", exc)
        yield {
            "type": "error",
            "message": _describe_stream_failure(exc, has_image=bool(image_base64), provider=provider),
        }
        yield {"type": "done"}
        return

    run_id = None
    initial_state_json = None
    if tracked:
        run_id = uuid.uuid4().hex
        initial_state_json = _serialize_chat_run_state(result)
        try:
            store.create_chat_run(
                run_id,
                user_id,
                message,
                history,
                state_json=initial_state_json,
            )
        except Exception as exc:
            log.warning("创建对话运行记录失败：%s", exc)
            run_id = None
        if run_id:
            supersede = getattr(store, "supersede_chat_runs", None)
            if callable(supersede):
                try:
                    await asyncio.to_thread(supersede, user_id, run_id)
                except Exception as exc:
                    log.warning("清理旧的可恢复对话运行失败：%s", exc)
            yield {"type": "run", "run_id": run_id, "status": "running"}

    async for event in _stream_configured_result(
        result=result,
        store=store,
        user_id=user_id,
        run_id=run_id,
        base_history=history,
        initial_state_json=initial_state_json,
        control=control,
        has_image=bool(image_base64),
        provider=provider,
    ):
        yield event


async def run_agent_message_stream_resume(
    database_url: str,
    run_id: str,
    *,
    user_id: str = DEFAULT_USER_ID,
    control: ChatRunControl | None = None,
    already_claimed: bool = False,
) -> AsyncIterator[dict]:
    """Resume a previously interrupted/failed chat run from its persisted RunState."""
    log.info("agent_stream_resume user=%r run=%r", user_id, run_id)
    store = create_task_store(database_url)
    if not _supports_chat_runs(store):
        yield {"type": "error", "message": "当前存储不支持恢复对话运行。"}
        yield {"type": "done"}
        return

    run = store.get_chat_run(run_id, user_id=user_id)
    if run is None:
        yield {"type": "error", "message": "没有找到可恢复的对话运行。"}
        yield {"type": "done"}
        return
    if already_claimed:
        if run.get("status") != "resuming":
            yield {"type": "error", "message": "该对话没有有效的恢复占用，请刷新后重试。"}
            yield {"type": "done"}
            return
    elif run.get("status") in ("interrupted", "failed"):
        claimed = store.claim_chat_run_for_resume(run_id, user_id=user_id)
        if claimed is None:
            yield {"type": "error", "message": "该对话正在恢复或已不可恢复，请稍后刷新。"}
            yield {"type": "done"}
            return
        run = claimed
    else:
        yield {"type": "error", "message": "该对话运行当前不可恢复。"}
        yield {"type": "done"}
        return

    state_json = run.get("state_json")
    prefix_text = str(run.get("partial_output") or "")
    tool_events = _decode_tool_events(run.get("tool_events_json"))
    try:
        base_history = json.loads(run.get("base_history_json") or "[]")
    except (TypeError, ValueError):
        base_history = []
    if not isinstance(base_history, list):
        base_history = []

    if not state_json:
        await _finish_chat_run(
            store, run_id, user_id, status="failed", partial_output=prefix_text,
            tool_events=tool_events, error="缺少可恢复的运行状态。",
        )
        yield {"type": "error", "message": "缺少可恢复的运行状态，请重新发送消息。"}
        yield {"type": "done"}
        return

    user_config = store.get_all_memory(user_id=user_id)
    provider = load_provider_config(user_config)
    if not provider.is_configured:
        await _finish_chat_run(
            store, run_id, user_id, status="failed", partial_output=prefix_text,
            state_json=state_json, tool_events=tool_events, error="模型服务尚未配置，无法继续。",
        )
        yield {"type": "error", "message": "模型服务尚未配置，无法继续。"}
        yield {"type": "done"}
        return

    try:
        from agents import RunState, Runner
    except ImportError:
        await _finish_chat_run(
            store, run_id, user_id, status="failed", partial_output=prefix_text,
            state_json=state_json, tool_events=tool_events, error="Agents SDK 不可用，无法继续。",
        )
        yield {"type": "error", "message": "Agents SDK 不可用，无法继续。"}
        yield {"type": "done"}
        return

    guardrail = await _build_input_guardrail()
    out_guardrail = await _build_output_guardrail()
    run_config = _build_run_config(
        provider,
        input_guardrails=[guardrail],
        output_guardrails=[out_guardrail],
        workflow_name="momentum-chat-resume",
    )
    has_image = "image_url" in (state_json or "")
    try:
        openai_client = build_openai_client(provider)
        agent = _build_agent(store, provider, openai_client, user_id=user_id)
        state = await RunState.from_string(agent, state_json)
        result = Runner.run_streamed(
            agent, state, max_turns=30, hooks=_make_hooks(), run_config=run_config
        )
    except Exception as exc:
        log.warning("Resuming streamed run failed: %s", exc)
        message = _describe_stream_failure(exc, has_image=has_image, provider=provider)
        await _finish_chat_run(
            store, run_id, user_id, status="failed", partial_output=prefix_text,
            state_json=state_json, tool_events=tool_events, error=message,
        )
        yield {"type": "error", "message": message}
        yield {"type": "done"}
        return

    yield {
        "type": "run",
        "run_id": run_id,
        "status": "resuming",
        "resumed": True,
        "partial_output": prefix_text,
    }
    async for event in _stream_configured_result(
        result=result,
        store=store,
        user_id=user_id,
        run_id=run_id,
        base_history=base_history,
        prefix_text=prefix_text,
        initial_state_json=state_json,
        existing_tool_events=tool_events,
        control=control,
        has_image=has_image,
        provider=provider,
    ):
        yield event


# 缓存 AsyncOpenAI 客户端，避免每次对话都重建连接池
_openai_client_cache: OrderedDict[tuple, object] = OrderedDict()
_openai_client_cache_lock = threading.Lock()


def build_openai_client(provider: ProviderConfig):
    from openai import AsyncOpenAI

    base_url = provider.base_url
    api_key = provider.api_key
    if provider.is_ollama:
        base_url = _normalize_ollama_base(base_url)
        api_key = api_key or "ollama"

    api_key_digest = hashlib.sha256((api_key or "").encode("utf-8")).hexdigest()
    key = (api_key_digest, base_url or "")
    with _openai_client_cache_lock:
        cached = _lru_get(_openai_client_cache, key)
        if cached is not None:
            return cached
        kwargs = {"api_key": api_key}
        if base_url:
            kwargs["base_url"] = base_url
        client = AsyncOpenAI(**kwargs)
        _lru_set(_openai_client_cache, key, client)
        return client


def _normalize_ollama_base(base_url: str | None) -> str:
    if not base_url:
        return "http://localhost:11434/v1"
    url = base_url.rstrip("/")
    if not url.endswith("/v1"):
        url = f"{url}/v1"
    return url


def build_model_settings(provider: ProviderConfig):
    from agents import ModelSettings

    extra_body: dict[str, object] = {}
    if provider.thinking:
        extra_body["thinking"] = {"type": provider.thinking}
    if provider.reasoning_effort:
        extra_body["reasoning_effort"] = provider.reasoning_effort

    return ModelSettings(extra_body=extra_body or None)


def provider_status(user_config: dict[str, str] | None = None) -> dict:
    provider = load_provider_config(user_config)
    if not provider.is_configured:
        return {
            "provider": "Agent provider: local fallback（未配置 API key）",
            "configured": False,
            "provider_type": provider.provider,
        }

    tracing = "disabled" if provider.disable_tracing else "enabled"
    thinking = f" | thinking: {provider.thinking}" if provider.thinking else ""
    effort = f" | reasoning_effort: {provider.reasoning_effort}" if provider.reasoning_effort else ""
    features = " | features: unified agent + session memory + streaming + guardrails"
    user = f" | user: {get_current_user()}"
    label = "Ollama" if provider.is_ollama else provider.provider_label
    return {
        "provider": f"Agent provider: {label} | model: {provider.model}{thinking}{effort}{features}{user} | tracing: {tracing}",
        "configured": True,
        "provider_type": provider.provider,
        "base_url": provider.base_url,
    }


def should_plan(message: str) -> bool:
    plan_markers = ("安排", "规划", "拆分", "计划", "准备", "怎么做")
    return any(marker in message for marker in plan_markers)


def should_review(message: str) -> bool:
    review_markers = ("复盘", "总结", "今天怎么样", "任务状态")
    return any(marker in message for marker in review_markers)


def clear_conversation_history(user_id: str = DEFAULT_USER_ID, store=None) -> None:
    """清除用户的对话历史（传入 store 时连持久化历史一起清）。"""
    _clear_history(user_id, store)
    clear_runs = getattr(store, "clear_chat_runs", None) if store is not None else None
    if callable(clear_runs):
        try:
            clear_runs(user_id)
        except Exception as exc:
            log.warning("清除对话运行记录失败：%s", exc)
