#!/usr/bin/env python3
"""Persistent retry queue for material-raise confirmations that hit retryable API errors."""
from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state" / "global_monitor"
QUEUE_PATH = STATE / "retry_queue.json"
_LOCK = threading.RLock()

BACKOFF_SECONDS = (1, 1, 1)  # 用户要求：请求固定 1 秒一次，不做指数退避
RETRY_INTERVAL_SECONDS = 1
CARD_UPDATE_SECONDS = 2
MAX_AGE_SECONDS = 2 * 60 * 60  # 2 小时；只按时间封顶，不按次数
SCAN_SECONDS = 1

_FATAL_TOKENS = ("40102", "40103", "10002", "项目已删除", "项目不存在", "参数错误", "参数不合法", "权限不足", "无权限")
_FATAL_EN = ("not authorized", "forbidden", "invalid")
_RETRYABLE_TOKENS = ("40100", "系统请求频率超限", "系统级限流", "频率超限", "限流", "超时")
_RETRYABLE_EN = ("timeout", "timed out", "bad gateway", "service unavailable", "too many requests")


def classify_error(message: str) -> str:
    """返回 retryable / fatal。未知错误按 fatal 处理，避免死循环。"""
    text = str(message or "")
    low = text.lower()
    if any(token in text for token in _FATAL_TOKENS):
        return "fatal"
    if any(token in low for token in _FATAL_EN):
        return "fatal"
    if any(token in text for token in _RETRYABLE_TOKENS):
        return "retryable"
    if any(token in low for token in _RETRYABLE_EN):
        return "retryable"
    if re.search(r'"code"\s*:\s*(429|50[0-4])', text):
        return "retryable"
    if re.search(r"\bHTTP\s*(429|50[0-4])\b", text, re.IGNORECASE):
        return "retryable"
    return "fatal"


def next_delay(attempts: int) -> int:
    """第 attempts 次尝试失败后的等待秒数。"""
    index = min(max(int(attempts), 1) - 1, len(BACKOFF_SECONDS) - 1)
    return BACKOFF_SECONDS[index]


def load() -> dict[str, Any]:
    with _LOCK:
        if not QUEUE_PATH.exists():
            return {"items": {}}
        try:
            data = json.loads(QUEUE_PATH.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {"items": {}}
        if not isinstance(data, dict):
            return {"items": {}}
        data.setdefault("items", {})
        return data


def save(data: dict[str, Any]) -> None:
    with _LOCK:
        STATE.mkdir(parents=True, exist_ok=True)
        tmp = QUEUE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(QUEUE_PATH)


def enqueue(item: dict[str, Any]) -> dict[str, Any]:
    with _LOCK:
        data = load()
        data["items"][item["ticket"]] = item
        save(data)
    return item


def save_item(item: dict[str, Any]) -> None:
    with _LOCK:
        data = load()
        data["items"][item["ticket"]] = item
        save(data)


def remove(ticket: str) -> None:
    with _LOCK:
        data = load()
        data["items"].pop(ticket, None)
        save(data)


def build_item(
    ticket: str,
    project_id: str,
    advertiser_id: str,
    candidate: dict[str, Any],
    schedule_name: str,
    error: str,
    now: datetime,
    force: bool = False,
    card_token: str = "",
    card_message_id: str = "",
) -> dict[str, Any]:
    return {
        "ticket": ticket,
        "status": "pending",
        "project_id": str(project_id),
        "advertiser_id": str(advertiser_id),
        "candidate": candidate,
        "schedule_name": schedule_name,
        "force": bool(force),
        "card_token": card_token,
        "card_message_id": card_message_id,
        "created_at": now.isoformat(),
        "first_attempt_at": now.isoformat(),
        "attempts": 1,
        "last_error": str(error)[:1000],
        "last_error_at": now.isoformat(),
        "next_attempt_at": (now + timedelta(seconds=next_delay(1))).isoformat(),
        "last_card_update_at": None,
        "last_verify_at": now.isoformat(),
        "history": [{"at": now.isoformat(), "attempt": 1, "result": "retryable", "error": str(error)[:500]}],
    }


def mark_retry(item: dict[str, Any], error: str, now: datetime) -> dict[str, Any]:
    item["attempts"] = int(item.get("attempts") or 0) + 1
    item["last_error"] = str(error)[:1000]
    item["last_error_at"] = now.isoformat()
    item["next_attempt_at"] = (now + timedelta(seconds=next_delay(item["attempts"]))).isoformat()
    history = item.setdefault("history", [])
    history.append({"at": now.isoformat(), "attempt": item["attempts"], "result": "retryable", "error": str(error)[:500]})
    del history[:-40]
    return item


def exhausted(item: dict[str, Any], now: datetime) -> bool:
    """只按时间封顶：满 2 小时停，不限制尝试次数。"""
    try:
        first = datetime.fromisoformat(item["first_attempt_at"])
    except (KeyError, ValueError):
        return False
    return (now - first).total_seconds() >= MAX_AGE_SECONDS
