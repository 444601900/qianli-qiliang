#!/usr/bin/env python3
"""Shared callback & console action handler for same-drama merged potential raise (Feishu <-> Console synced)."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import config as cfg
from .cards import build_drama_batch_status_card
from .collector import beijing_now

_BATCH_LOCK = threading.Lock()
_SPACE_DIR = cfg.REPO_ROOT / "lines" / "03-roi3-global"
_TERMINAL_RAISE_STATUSES = {
    "FINISHED",
    "END",
    "ENDED",
    "DELETED",
    "STOPPED",
    "STOP",
    "FAILED",
    "FAIL",
    "CANCELLED",
    "CANCELED",
    "EXPIRED",
    "MATERIAL_ADJUST_STATUS_END",
    "MATERIAL_ADJUST_STATUS_DELETED",
    "MATERIAL_ADJUST_STATUS_FAILED",
}


def extract_active_raised_material_ids(tasks: list[dict[str, Any]], now: datetime | None = None) -> tuple[set[str], bool]:
    """提取目标项目当前仍在跑的起量任务已占用的巨量素材 ID 集合（含其他 ¥300 测剧探索任务）。"""
    cur = now or beijing_now()
    active_ids: set[str] = set()
    has_all_task = False
    for task in tasks or []:
        if not isinstance(task, dict):
            continue
        st = str(
            task.get("statusFirst")
            or task.get("material_adjust_status_first")
            or task.get("status")
            or ""
        ).strip().upper()
        if st and st in _TERMINAL_RAISE_STATUSES:
            continue
        end_txt = str(
            task.get("planEndTime")
            or task.get("plan_end_time")
            or (task.get("raise_info") or {}).get("plan_end_time")
            or ""
        ).strip()
        if end_txt:
            try:
                end_dt = datetime.fromisoformat(end_txt.replace(" ", "T"))
                if end_dt.tzinfo is None:
                    end_dt = end_dt.replace(tzinfo=cur.tzinfo)
                if end_dt <= cur:
                    continue
            except Exception:
                pass
        mtype = str(
            task.get("materialsType")
            or task.get("materials_type")
            or (task.get("raise_info") or {}).get("materials_type")
            or ""
        ).strip().upper()
        if mtype in ("ALL_MATERIALS", "ALL"):
            has_all_task = True
        for field in (
            task.get("materialIds"),
            task.get("material_ids"),
            task.get("materials"),
            (task.get("raise_info") or {}).get("material_ids"),
        ):
            if isinstance(field, list):
                for item in field:
                    if isinstance(item, dict):
                        val = str(item.get("materialId") or item.get("material_id") or item.get("id") or "").strip()
                    else:
                        val = str(item or "").strip()
                    if val:
                        active_ids.add(val)
            elif isinstance(field, str) and field.strip():
                for part in field.replace(",", " ").split():
                    if part.strip():
                        active_ids.add(part.strip())
    return active_ids, has_all_task


def filter_dedup_materials_for_project(
    materials: list[dict[str, Any]],
    active_tasks: list[dict[str, Any]],
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], list[str], bool]:
    """在 本组织 起量建单前剔除目标项目已在跑起量任务占用的素材 ID，防止与其他放量探索撞素材。"""
    active_ids, has_all = extract_active_raised_material_ids(active_tasks, now=now)
    if has_all:
        skipped = [str(m.get("material_id") or "") for m in (materials or []) if m.get("material_id")]
        return [], skipped, True
    kept: list[dict[str, Any]] = []
    skipped: list[str] = []
    for m in materials or []:
        mid = str(m.get("material_id") or "").strip()
        if not mid:
            continue
        if mid in active_ids:
            skipped.append(mid)
        else:
            kept.append(m)
    return kept, skipped, False


def _import_global_monitor():
    s = str(_SPACE_DIR)
    if s not in sys.path:
        sys.path.insert(0, s)
    import oe_global_monitor as mon
    import oe_retry_queue as rq
    return mon, rq


PENDING_BATCHES_MAX_AGE_HOURS = 48
PENDING_BATCHES_MAX_ENTRIES = 80


def _parse_batch_dt(raw: Any, default_tz: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except Exception:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=default_tz)
    return dt


def prune_pending_batches(
    data: dict[str, Any],
    *,
    max_age_hours: float = PENDING_BATCHES_MAX_AGE_HOURS,
    max_entries: int = PENDING_BATCHES_MAX_ENTRIES,
    now: datetime | None = None,
) -> int:
    """Prune stale historical batch entries while keeping active/undated entries."""
    batches = data.get("batches")
    if not isinstance(batches, dict) or not batches:
        return 0
    cur_now = now or beijing_now()
    default_tz = cur_now.tzinfo
    cutoff = cur_now - timedelta(hours=float(max_age_hours))

    kept: dict[str, Any] = {}
    historical: list[tuple[datetime, str, Any]] = []
    for tk, entry in batches.items():
        if not isinstance(entry, dict):
            kept[tk] = entry
            continue
        status = str(entry.get("status") or "").strip().lower()
        if status == "processing":
            kept[tk] = entry
            continue
        exp_dt = _parse_batch_dt(entry.get("expires_at"), default_tz)
        if (status == "pending" or entry.get("kind") == "web") and exp_dt is not None and exp_dt > cur_now:
            kept[tk] = entry
            continue
        ref_dt: datetime | None = None
        for key in ("action_at", "finished_at", "created_at", "expires_at"):
            ref_dt = _parse_batch_dt(entry.get(key), default_tz)
            if ref_dt is not None:
                break
        if ref_dt is None:
            kept[tk] = entry
            continue
        if ref_dt < cutoff:
            continue
        historical.append((ref_dt, tk, entry))

    historical.sort(key=lambda item: item[0], reverse=True)
    limit = max(0, int(max_entries))
    for _ref_dt, tk, entry in historical[:limit]:
        kept[tk] = entry

    removed = len(batches) - len(kept)
    if removed > 0:
        data["batches"] = kept
    return removed


def load_pending_batches(path: Path = cfg.PENDING_BATCHES_PATH) -> dict[str, Any]:
    if not path.exists():
        return {"batches": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("batches", {})
            return data
    except Exception:
        pass
    return {"batches": {}}


def save_pending_batches(
    data: dict[str, Any],
    path: Path = cfg.PENDING_BATCHES_PATH,
    *,
    prune: bool = True,
) -> None:
    if prune and isinstance(data, dict):
        prune_pending_batches(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    try:
        for idx in range(4):
            try:
                tmp.replace(path)
                return
            except PermissionError:
                if idx >= 3:
                    raise
                time.sleep(0.02 * (idx + 1))
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def load_cooldowns(path: Path = cfg.COOLDOWN_PATH) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def mark_drama_cooldown(
    drama_name: str,
    minutes: int | None = None,
    *,
    potential_ids: list[str] | None = None,
    target_project_ids: list[str] | None = None,
    path: Path = cfg.COOLDOWN_PATH,
) -> None:
    now = beijing_now()
    eff_min = int(minutes if minutes is not None else cfg.load_live_config()["dramaCooldownMinutes"])
    data = load_cooldowns(path)
    prev = data.get(drama_name) or {}
    data[drama_name] = {
        "date": now.strftime("%Y-%m-%d"),
        "until": (now + timedelta(minutes=eff_min)).isoformat(),
        "updated_at": now.isoformat(),
        "potential_ids": sorted(set(potential_ids if potential_ids is not None else (prev.get("potential_ids") or []))),
        "target_project_ids": sorted(set(target_project_ids if target_project_ids is not None else (prev.get("target_project_ids") or []))),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def should_push_drama_bundle(
    bundle: dict[str, Any],
    now: datetime,
    *,
    cooldowns: dict[str, Any] | None = None,
    day_threshold: float = cfg.POTENTIAL_DAY_GMV_THRESHOLD,
    delta_1h_threshold: float = cfg.POTENTIAL_1H_DELTA_THRESHOLD,
) -> tuple[bool, str]:
    """冷却门禁 + 阈值复推：冷却内不推；过冷却（及2h起量结束）后，只要当日累计>设定值或预估时速>设定值即继续发卡。"""
    drama = str(bundle.get("drama_name") or "")
    cd_map = cooldowns if cooldowns is not None else load_cooldowns()
    rec = cd_map.get(drama)
    if not rec or rec.get("date") != now.strftime("%Y-%m-%d"):
        return True, "first_today"
    try:
        until = datetime.fromisoformat(str(rec.get("until") or ""))
        if until > now:
            return False, "in_cooldown"
    except Exception:
        pass

    prev_pots = set(rec.get("potential_ids") or [])
    cur_pots = {str(p.get("material_id") or "") for p in (bundle.get("potential_materials") or []) if p.get("material_id")}
    if cur_pots - prev_pots:
        return True, "new_potential_material"

    prev_targets = set(rec.get("target_project_ids") or [])
    cur_targets = {str(t.get("project_id") or "") for t in (bundle.get("targets") or []) if t.get("project_id")}
    if cur_targets - prev_targets:
        return True, "new_target_project"

    if float(bundle.get("max_1h_delta") or 0.0) > delta_1h_threshold:
        return True, "sustained_hourly_rate"

    if float(bundle.get("max_org_score") or 0.0) > day_threshold:
        return True, "sustained_day_score"

    return False, "below_threshold"


def append_history(record: dict[str, Any], path: Path = cfg.HISTORY_LOG_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def update_history_record(
    ticket: str,
    *,
    status: str,
    ok_count: int,
    queued_count: int,
    fail_count: int,
    results: list[dict[str, Any]],
    path: Path = cfg.HISTORY_LOG_PATH,
) -> bool:
    """原地更新 batch_history.jsonl 中对应 ticket 的执行结果，让看板历史表实时反映自动重试后的最终状态。"""
    if not path.exists():
        return False
    lines = path.read_text(encoding="utf-8").splitlines()
    updated = False
    out_lines: list[str] = []
    for raw in lines:
        s = raw.strip()
        if not s:
            continue
        try:
            rec = json.loads(s)
        except Exception:
            out_lines.append(raw)
            continue
        if str(rec.get("ticket") or "") == ticket:
            rec["status"] = status
            rec["ok_count"] = ok_count
            rec["queued_count"] = queued_count
            rec["fail_count"] = fail_count
            rec["results"] = results
            rec["updated_at"] = beijing_now().isoformat()
            out_lines.append(json.dumps(rec, ensure_ascii=False))
            updated = True
        else:
            out_lines.append(raw)
    if updated:
        tmp = path.with_suffix(".tmp")
        tmp.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
        tmp.replace(path)
    return updated


def _push_card_update(token: str, message_id: str, card: dict[str, Any]) -> dict[str, Any]:
    if not token and not message_id:
        return {"ok": False, "error": "missing_token_and_message_id"}
    try:
        adapter_dir = str(cfg.REPO_ROOT / "adapters" / "feishu")
        if adapter_dir not in sys.path:
            sys.path.insert(0, adapter_dir)
        import card_gateway_client as gw
        prefer = "message_id" if message_id else "token"
        res = gw.update_card(card, token=token or "", message_id=message_id or "", prefer=prefer)
        if not res.get("ok"):
            sys.stderr.write(f"[potential_raise] _push_card_update failed: {res}\n")
        return res
    except Exception as exc:
        sys.stderr.write(f"[potential_raise] _push_card_update exception: {exc}\n")
        return {"ok": False, "error": str(exc)}


def _is_retryable_raise_error(err: str, rq: Any = None) -> bool:
    txt = str(err or "")
    try:
        from . import archive as _arc
        if _arc.is_raise_delete_limit_lock_error(txt):
            return False
    except Exception:
        pass
    if rq is not None and hasattr(rq, "classify_error"):
        try:
            if rq.classify_error(txt) == "retryable":
                return True
        except Exception:
            pass
    lowered = txt.lower()
    return any(tok in lowered for tok in ("40100", "40110", "40130", "50000", "51010", "频控", "限流", "限额"))


def _is_bad_material_err(err: Any, mon: Any = None) -> bool:
    txt = str(err or "")
    if mon is not None and hasattr(mon, "is_bad_material_error"):
        try:
            if mon.is_bad_material_error(txt):
                return True
        except Exception:
            pass
    return any(tok in txt for tok in ("素材存在问题", "审核未通过", "审核不通过", "不可投放", "素材状态异常"))


def _official_create_material_raise(
    advertiser_id: str,
    project_id: str,
    material_ids: list[str],
    *,
    budget: float,
    hours: float,
    switch_val: str,
    schedule_name: str,
    token: str,
    api_post_fn: Any = None,
    fast: bool = False,
) -> dict[str, Any]:
    """直连巨量官方 OpenAPI v3.0 创建素材起量任务（彻底绕过 nodj 本地素材缓存 10005 拦单）。"""
    from . import collector

    post_fn = api_post_fn or collector.oe_api_post
    aid_val: int | str = int(advertiser_id) if str(advertiser_id).isdigit() else str(advertiser_id)
    pid_val: int | str = int(project_id) if str(project_id).isdigit() else str(project_id)
    mids_val = [int(x) if str(x).isdigit() else str(x) for x in material_ids]
    body = {
        "advertiser_id": aid_val,
        "project_id": pid_val,
        "materials_type": "SPECIFY_MATERIALS",
        "material_ids": mids_val,
        "raise_info": {
            "raise_budget": int(budget) if float(budget).is_integer() else float(budget),
            "adjust_duration": f"{float(hours):.1f}",
            "adjust_material_switch": switch_val,
            "schedule_name": schedule_name,
        },
    }
    resp = post_fn(
        "/open_api/v3.0/oc_project/tools_material_raise/create/",
        body,
        token,
        attempts=1 if fast else 2,
    )
    code = int(resp.get("code") or 0)
    data = resp.get("data") or {}
    if code == 0:
        sid = data.get("schedule_id") or data.get("scheduleId") or ""
        return {
            "success": True,
            "schedule_id": str(sid) if sid else "",
            "fail_reason": "",
            "schedule_name": schedule_name,
            "material_ids": [str(x) for x in material_ids],
            "channel": "official_openapi",
            "response": resp,
        }
    msg = str(resp.get("message") or resp.get("msg") or "未知错误").strip()
    err_txt = f"巨量官方接口失败 {code}: {msg}"
    return {
        "success": False,
        "schedule_id": "",
        "fail_reason": err_txt,
        "error": err_txt,
        "code": code,
        "schedule_name": schedule_name,
        "material_ids": [str(x) for x in material_ids],
        "channel": "official_openapi",
        "response": resp,
    }


def _execute_create_with_raise_options(
    mon: Any,
    headers: dict[str, str],
    candidate: dict[str, Any],
    *,
    schedule_name: str,
    raise_options: dict[str, Any] | None = None,
    fast: bool = False,
    token: str | None = None,
    api_post_fn: Any = None,
    prefer_official: bool = True,
) -> dict[str, Any]:
    """按批次级或热配置默认参数（预算/时长/放量探索开关）执行起量建单并剔除问题素材。"""
    live_cfg = cfg.load_live_config()
    eff_opts = raise_options if isinstance(raise_options, dict) and raise_options else {}
    budget = float(eff_opts.get("budget") or live_cfg.get("raiseBudget") or cfg.RAISE_BUDGET)
    hours = float(eff_opts.get("hours") or live_cfg.get("raiseHours") or cfg.RAISE_HOURS)
    raw_sw = eff_opts.get("adjust_material_switch") or live_cfg.get("raiseIntensitySwitch") or "OFF"
    switch_val = "ON" if str(raw_sw).strip().upper() == "ON" else "OFF"
    now = beijing_now()
    project_id = str(candidate.get("project_id") or "").strip()
    advertiser_id = str(candidate.get("advertiser_id") or "").strip()
    ordered = [str(item["material_id"]) for item in candidate.get("materials") or [] if item.get("material_id")]
    positive = [
        str(item["material_id"]) for item in candidate.get("materials") or []
        if item.get("material_id") and float(item.get("gmv_today") or 0) > 0
    ]
    blocked: list[str] = []
    attempts: list[dict[str, Any]] = []

    eff_token = str(token or "").strip()
    is_real_mon = getattr(mon, "__name__", "") == "oe_global_monitor"
    if not eff_token and prefer_official and is_real_mon:
        try:
            from . import collector
            eff_token = str(collector.read_primary_access_token() or "").strip()
        except Exception:
            eff_token = ""

    use_official = bool(
        api_post_fn is not None
        or (
            prefer_official
            and eff_token
            and advertiser_id.isdigit()
            and project_id.isdigit()
            and (is_real_mon or token is not None)
        )
    )

    def _run_ids(ids: list[str]) -> dict[str, Any]:
        if not ids:
            return {"success": False, "error": "没有素材可提交"}
        if use_official:
            res = _official_create_material_raise(
                advertiser_id,
                project_id,
                ids,
                budget=budget,
                hours=hours,
                switch_val=switch_val,
                schedule_name=schedule_name,
                token=eff_token,
                api_post_fn=api_post_fn,
                fast=fast,
            )
        else:
            body = {
                "projectIds": [project_id],
                "raiseBudget": budget,
                "adjustDuration": hours,
                "adjustMaterialSwitch": switch_val,
                "materialsType": "SPECIFY_MATERIALS",
                "materialIds": ids,
                "scheduleName": schedule_name,
            }
            resp = mon.internal_post(
                "/api/statistics/oe/roi3/project/manager/materialRaise/create",
                body,
                headers,
                attempts=1 if fast else 3,
            )
            proj = ((resp.get("data") or {}).get("projects") or [{}])[0]
            res = {
                "success": proj.get("success") is True,
                "schedule_id": proj.get("scheduleId"),
                "fail_reason": proj.get("failReason") or "",
                "schedule_name": schedule_name,
                "material_ids": ids,
                "channel": "nodj",
                "response": resp,
            }
        attempts.append({
            "material_ids": list(ids),
            "success": bool(res.get("success")),
            "fail_reason": str(res.get("fail_reason") or res.get("error") or "")[:200],
            "channel": res.get("channel") or "",
        })
        return res

    def _finish(result: dict[str, Any]) -> dict[str, Any]:
        return {**result, "skipped_bad_materials": blocked, "bad_material_attempts": attempts}

    if not ordered:
        return _finish({"success": False, "error": "没有素材可提交"})

    res = _run_ids(ordered)
    if res.get("success") or not _is_bad_material_err(res.get("fail_reason") or res.get("error"), mon):
        return _finish(res)

    if positive and positive != ordered:
        res = _run_ids(positive)
        if res.get("success") or not _is_bad_material_err(res.get("fail_reason") or res.get("error"), mon):
            return _finish(res)

    if len(positive) == 1 and _is_bad_material_err(res.get("fail_reason") or res.get("error"), mon):
        reason = str(res.get("fail_reason") or "素材存在问题")
        blocked.append(positive[0])
        if hasattr(mon, "block_material"):
            mon.block_material(project_id, positive[0], reason, now)

    for material in ordered:
        if material in blocked:
            continue
        res = _run_ids([material])
        if res.get("success"):
            return _finish(res)
        if not _is_bad_material_err(res.get("fail_reason") or res.get("error"), mon):
            return _finish(res)
        blocked.append(material)
        if hasattr(mon, "block_material"):
            mon.block_material(project_id, material, res.get("fail_reason") or "素材存在问题", now)

    return _finish({
        "success": False,
        "fail_reason": f"候选素材都存在审核问题，已全部跳过（{len(blocked)} 条）",
        "error": f"候选素材都存在审核问题，已全部跳过（{len(blocked)} 条）：{', '.join(blocked)}",
        "blocked_material_ids": list(blocked),
    })


def should_stop_existing_on_create(
    raise_options: dict[str, Any] | None = None,
    live_cfg: dict[str, Any] | None = None,
) -> bool:
    """判定本次建单是否先停旧再开新：停旧开新为显式可选项，默认一律不停旧（冲突素材自动剔除跳过）。"""
    c = live_cfg or cfg.load_live_config()
    ro = raise_options if isinstance(raise_options, dict) else {}
    if "stop_existing_tasks" in ro and ro.get("stop_existing_tasks") is not None:
        return bool(ro.get("stop_existing_tasks"))
    if "stopExistingTasks" in ro and ro.get("stopExistingTasks") is not None:
        return bool(ro.get("stopExistingTasks"))
    raw_policy = str(ro.get("existing_task_policy") or ro.get("existingTaskPolicy") or "").strip()
    if raw_policy == "stop_and_replace":
        return True
    if raw_policy in ("keep_and_coexist", "skip", "auto"):
        return False
    cfg_policy = str(c.get("existingTaskPolicy") or "").strip()
    if cfg_policy == "stop_and_replace":
        return True
    if not cfg_policy and c.get("stopExistingTasksOnCreate") is True:
        return True
    return False


def _select_conflicting_active_tasks(
    active_rows: list[dict[str, Any]],
    *,
    target_material_ids: list[str] | None = None,
    target_schedule_id: str = "",
) -> list[dict[str, Any]]:
    """精准筛选需要关停的在跑任务：优先按 schedule_id，否则仅选与目标素材冲突（或全素材模式）的任务。"""
    rows = [r for r in (active_rows or []) if isinstance(r, dict)]
    sid_target = str(target_schedule_id or "").strip()
    if sid_target:
        return [
            r for r in rows
            if str(r.get("schedule_id") or r.get("scheduleId") or r.get("task_id") or "").strip() == sid_target
        ]
    target_set = {str(x).strip() for x in (target_material_ids or []) if str(x or "").strip()}
    if not target_set:
        return rows
    matched: list[dict[str, Any]] = []
    for r in rows:
        mtype = str(r.get("materials_type") or r.get("materialsType") or "").upper()
        mids = {
            str(x).strip()
            for x in (r.get("material_ids") or r.get("materialIds") or [])
            if str(x or "").strip()
        }
        if mtype == "ALL_MATERIALS" or not mids or bool(mids & target_set):
            matched.append(r)
    return matched


def _stop_project_active_raise_tasks(
    mon: Any,
    headers: dict[str, str],
    project_id: str,
    *,
    advertiser_id: str = "",
    token: str | None = None,
    target_material_ids: list[str] | None = None,
    target_schedule_id: str = "",
    drama_name: str = "",
    source: str = "",
    quota_info: dict[str, Any] | None = None,
    enforce_quota_guard: bool = True,
    allow_nodj_fallback: bool = True,
    record_events_fn: Any = None,
    quota_fetch_fn: Any = None,
    api_get_fn: Any = None,
    api_post_fn: Any = None,
    sleep_fn: Any = time.sleep,
    max_attempts: int = 3,
) -> dict[str, Any]:
    """精准关停指定项目下冲突的在跑素材起量任务（巨量官方 OpenAPI 优先 + 近7天4次硬熔断 + 台账记账）。"""
    pid = str(project_id or "").strip()
    aid = str(advertiser_id or "").strip()
    if not pid:
        return {"ok": False, "error": "缺少 project_id"}
    last_err = ""

    from . import archive as _arc
    eff_quota = dict(quota_info) if isinstance(quota_info, dict) else {}
    if not eff_quota:
        if quota_fetch_fn is not None:
            try:
                eff_quota = dict((quota_fetch_fn([pid]) or {}).get(pid) or {})
            except Exception:
                eff_quota = {}
        elif enforce_quota_guard:
            eff_quota = dict((_arc.fetch_project_delete_quota_map([pid]) or {}).get(pid) or {})

    cur_del_cnt = int(eff_quota.get("effectiveDeleteCount") or eff_quota.get("deleteCount7d") or 0)
    is_locked = bool(eff_quota.get("locked"))

    def _record_deleted(sids: list[str], channel_name: str) -> None:
        if not sids:
            return
        now_iso = beijing_now().isoformat()
        evs = [
            {
                "project_id": pid,
                "advertiser_id": aid,
                "schedule_id": sid,
                "drama_name": drama_name,
                "source": source,
                "channel": channel_name,
                "reason": "单任务提前关停" if target_schedule_id else "停旧开新精准关停",
                "deleted_at": now_iso,
            }
            for sid in sids
        ]
        if record_events_fn is not None:
            try:
                record_events_fn(evs)
            except Exception:
                pass
        else:
            _arc.record_project_delete_events(evs)

    eff_token = str(token or "").strip()
    is_real_mon = getattr(mon, "__name__", "") == "oe_global_monitor"
    if not eff_token and aid.isdigit() and (is_real_mon or (api_get_fn is None and api_post_fn is None)):
        try:
            from . import collector
            eff_token = str(collector.read_primary_access_token() or "").strip()
        except Exception:
            eff_token = ""

    _retryable_oe_codes = {40100, 40110, 40130, 50000, 51010}
    target_sid = str(target_schedule_id or "").strip()
    can_official = bool(
        (eff_token and aid.isdigit() and pid.isdigit())
        or (api_get_fn is not None and api_post_fn is not None and pid.isdigit())
    )
    if can_official:
        try:
            from . import collector, matcher
            active_rows, src = matcher.fetch_active_raise_tasks(
                aid, pid, eff_token, api_get_fn=(api_get_fn or collector.oe_api_get)
            )
            if src == "error":
                if target_sid:
                    # 单任务精确关停：前置查询撞频控/超时时直接按 schedule_id 走官方 delete
                    to_delete = [{"schedule_id": target_sid}]
                else:
                    last_err = "巨量官方查询在跑起量任务失败（可能触发频控 40100/40110 或网络超时，请稍后重试）"
                    to_delete = None
            elif not active_rows:
                return {"ok": True, "channel": "official_openapi", "deleted": 0, "deleted_schedule_ids": []}
            else:
                to_delete = _select_conflicting_active_tasks(
                    active_rows,
                    target_material_ids=target_material_ids,
                    target_schedule_id=target_schedule_id,
                )
                if not to_delete:
                    return {
                        "ok": True,
                        "channel": "official_openapi",
                        "deleted": 0,
                        "deleted_schedule_ids": [],
                        "skipped_non_conflicting": len(active_rows),
                    }
            if to_delete is not None:
                if enforce_quota_guard and (
                    is_locked
                    or cur_del_cnt >= _arc.DELETE_QUOTA_BLOCK_THRESHOLD
                    or (cur_del_cnt + len(to_delete)) >= _arc.DELETE_QUOTA_LIMIT
                ):
                    return {
                        "ok": False,
                        "blocked_by_quota": True,
                        "delete_count_7d": cur_del_cnt,
                        "needed_deletes": len(to_delete),
                        "error": (
                            f"已熔断防封禁：该项目近7天已删 {cur_del_cnt}/4 个在投起量任务"
                            f"（本次还需删 {len(to_delete)} 个），继续删将触发巨量7天锁死，请取消「停旧开新」或更换项目"
                        ),
                    }

                post_fn = api_post_fn or collector.oe_api_post
                deleted_ids: list[str] = []
                del_attempts = max(1, int(max_attempts))
                for row in to_delete:
                    sid = str(row.get("schedule_id") or row.get("scheduleId") or row.get("task_id") or "").strip()
                    if not sid:
                        continue
                    sid_val: int | str = int(sid) if sid.isdigit() else sid
                    d_resp: dict[str, Any] = {}
                    d_code = 0
                    d_msg = ""
                    for att in range(1, del_attempts + 1):
                        d_resp = post_fn(
                            "/open_api/v3.0/oc_project/tools_material_raise/delete/",
                            {
                                "advertiser_id": int(aid) if aid.isdigit() else aid,
                                "project_id": int(pid) if pid.isdigit() else pid,
                                "schedule_ids": [sid_val],
                            },
                            eff_token,
                            attempts=1,
                        )
                        d_code = int(d_resp.get("code") or 0)
                        d_msg = str(d_resp.get("message") or d_resp.get("msg") or "")
                        if d_code == 0 and isinstance(d_resp.get("data"), dict):
                            d_data = d_resp["data"]
                            err_items = (
                                d_data.get("errors")
                                or d_data.get("error_list")
                                or d_data.get("fail_list")
                                or []
                            )
                            if isinstance(err_items, list) and err_items:
                                first_err = err_items[0] if isinstance(err_items[0], dict) else {}
                                err_msg = str(
                                    first_err.get("error_message")
                                    or first_err.get("message")
                                    or first_err.get("msg")
                                    or first_err.get("reason")
                                    or err_items[0]
                                ).strip()
                                if "已结束" not in err_msg and "不存在" not in err_msg:
                                    try:
                                        d_code = int(first_err.get("error_code") or first_err.get("code") or -1)
                                    except Exception:
                                        d_code = -1
                                    d_msg = err_msg
                        if d_code == 0 or "已结束" in d_msg or "不存在" in d_msg:
                            break
                        if d_code in _retryable_oe_codes and att < del_attempts:
                            sleep_fn(1.0 * att)
                            continue
                        break
                    if d_code != 0 and "已结束" not in d_msg and "不存在" not in d_msg:
                        last_err = f"巨量官方关停失败 {d_code}: {d_msg}"
                        _record_deleted(deleted_ids, "official_openapi")
                        return {"ok": False, "error": last_err, "deleted_schedule_ids": deleted_ids}
                    deleted_ids.append(sid)
                if deleted_ids:
                    _record_deleted(deleted_ids, "official_openapi")
                    sleep_fn(0.8)
                    return {
                        "ok": True,
                        "channel": "official_openapi",
                        "deleted": len(deleted_ids),
                        "deleted_schedule_ids": deleted_ids,
                        "delete_count_7d": cur_del_cnt + len(deleted_ids),
                    }
                return {"ok": True, "channel": "official_openapi", "deleted": 0, "deleted_schedule_ids": []}
        except Exception as exc:
            last_err = str(exc)

    if allow_nodj_fallback and headers and hasattr(mon, "internal_post"):
        if enforce_quota_guard and (is_locked or cur_del_cnt >= _arc.DELETE_QUOTA_BLOCK_THRESHOLD):
            return {
                "ok": False,
                "blocked_by_quota": True,
                "delete_count_7d": cur_del_cnt,
                "error": f"已熔断防封禁：该项目近7天已删 {cur_del_cnt}/4 个在投起量任务，请取消「停旧开新」或更换项目",
            }
        for att in range(1, max(1, int(max_attempts)) + 1):
            try:
                resp = mon.internal_post(
                    "/api/statistics/oe/roi3/project/manager/materialRaise/delete",
                    {"projectIds": [pid]},
                    headers,
                    attempts=1,
                )
                code = resp.get("code")
                msg = str(resp.get("msg") or resp.get("message") or "").strip()
                data_obj = resp.get("data") if isinstance(resp.get("data"), dict) else {}
                proj_list = data_obj.get("projects") if isinstance(data_obj.get("projects"), list) else []
                proj_fail = next((p for p in proj_list if isinstance(p, dict) and p.get("success") is False), None)
                inner_failed = (data_obj.get("success") is False) or (proj_fail is not None)
                inner_msg = ""
                if proj_fail is not None:
                    inner_msg = str(proj_fail.get("failReason") or proj_fail.get("msg") or proj_fail.get("message") or "").strip()
                elif data_obj.get("success") is False:
                    inner_msg = str(data_obj.get("failReason") or data_obj.get("msg") or data_obj.get("message") or "").strip()
                eff_msg = inner_msg or msg
                if code in (0, "0", None) and resp.get("success") is not False and not inner_failed:
                    _record_deleted([f"nodj:{pid}:{int(time.time())}"], "nodj")
                    sleep_fn(0.8)
                    return {"ok": True, "response": resp, "channel": "nodj", "deleted": 1}
                if any(tok in eff_msg for tok in ("暂无", "不存在", "已结束", "无在跑")):
                    return {"ok": True, "response": resp, "channel": "nodj", "deleted": 0}
                last_err = eff_msg or f"code={code}"
            except Exception as exc:
                last_err = str(exc)
            if att < max_attempts:
                sleep_fn(0.8)

    return {"ok": False, "error": last_err or "关停老起量任务失败（缺少巨量官方接口鉴权）"}


def _run_batch_create(
    ticket: str,
    token: str,
    message_id: str,
    *,
    selected_project_ids: list[str] | None = None,
    source: str = "feishu",
    path: Path = cfg.PENDING_BATCHES_PATH,
    history_path: Path = cfg.HISTORY_LOG_PATH,
    sleep_fn: Any = time.sleep,
) -> dict[str, Any]:
    with _BATCH_LOCK:
        pending = load_pending_batches(path)
        entry = (pending.get("batches") or {}).get(ticket)
        if not entry or entry.get("status") != "processing":
            return {"ok": False, "error": "not_processing"}
        bundle = entry.get("bundle") or {}
        sub_bundles = entry.get("bundles") or []
        skipped_dramas = list(entry.get("skipped_dramas") or [])
        raise_options = entry.get("raise_options") or None
        manual_meta = entry.get("manual_meta") or None
        is_manual = bool(entry.get("manual"))
    drama = str(bundle.get("drama_name") or "未知剧目")
    all_targets = bundle.get("targets") or []
    sel_set = {str(x).strip() for x in (selected_project_ids or []) if str(x).strip()}
    targets = [t for t in all_targets if str(t.get("project_id") or "") in sel_set] if sel_set else list(all_targets)
    mon, rq = _import_global_monitor()

    from . import collector, matcher
    oe_token = ""
    try:
        oe_token = str(collector.read_primary_access_token() or "").strip()
    except Exception:
        if collector.following_source():
            error = "外部授权文件异常或已过期，请检查 DramaRunOnly 续期后再提交"
            with _BATCH_LOCK:
                pending = load_pending_batches(path)
                if ticket in pending.get("batches", {}):
                    pending["batches"][ticket].update(status="failed", error=error)
                    save_pending_batches(pending, path)
            return {"ok": False, "error": error}
        oe_token = ""

    headers: dict[str, str] = {}
    nodj_err: Exception | None = None
    try:
        headers, _ = matcher.get_cached_nodj_headers(mon)
    except Exception as exc:
        nodj_err = exc

    if nodj_err is not None and not oe_token:
        with _BATCH_LOCK:
            pending = load_pending_batches(path)
            if ticket in pending.get("batches", {}):
                pending["batches"][ticket]["status"] = "failed"
                pending["batches"][ticket]["error"] = str(nodj_err)
                save_pending_batches(pending, path)
        _push_card_update(
            token, message_id,
            build_drama_batch_status_card(drama, "批量起量失败", f"获取 19222 投放后台鉴权失败：**{str(nodj_err)[:200]}**", "red"),
        )
        return {"ok": False, "error": str(nodj_err)}

    results: list[dict[str, Any]] = []
    now = beijing_now()
    today_str = now.strftime("%Y-%m-%d")
    live_cfg = cfg.load_live_config()
    eff_sw = str(
        (raise_options or {}).get("adjust_material_switch")
        or (raise_options or {}).get("adjustMaterialSwitch")
        or live_cfg.get("raiseIntensitySwitch")
        or "OFF"
    ).strip().upper()
    eff_sw = "ON" if eff_sw == "ON" else "OFF"
    eff_policy = str(
        (raise_options or {}).get("existing_task_policy")
        or (raise_options or {}).get("existingTaskPolicy")
        or live_cfg.get("existingTaskPolicy")
        or "auto"
    ).strip() or "auto"
    stop_existing = should_stop_existing_on_create(raise_options, live_cfg)
    eff_is_test_tier = bool(
        (raise_options or {}).get("is_test_tier")
        or (raise_options or {}).get("isTestTier")
        or (manual_meta or {}).get("is_test_tier")
    )
    eff_raise_options = {
        **(raise_options or {}),
        "adjust_material_switch": eff_sw,
        "existing_task_policy": eff_policy,
        "is_test_tier": eff_is_test_tier,
        "stop_existing_tasks": stop_existing,
    }
    from . import archive as _arc
    target_pids = [str(t.get("project_id") or "") for t in targets if t.get("project_id")]
    quota_map = _arc.fetch_project_delete_quota_map(target_pids) if target_pids else {}

    for t in targets:
        pid = str(t.get("project_id") or "")
        aid = str(t.get("advertiser_id") or "")
        pname = str(t.get("project_name") or pid)
        raw_materials = [
            {
                "material_id": str(m["material_id"]),
                "material_name": str(m.get("material_name") or ""),
                "gmv_today": float(m.get("org_score_today") or m.get("org_gmv_today") or 0.0),
            }
            for m in (t.get("materials") or [])
            if m.get("material_id")
        ]
        proj_quota = quota_map.get(pid) or {}
        if proj_quota.get("locked"):
            results.append({
                "project_id": pid,
                "project_name": pname,
                "advertiser_id": aid,
                "material_ids": [str(m["material_id"]) for m in raw_materials if m.get("material_id")],
                "ok": False,
                "locked": True,
                "error": "🔒 该项目近7天已删4个在投起量任务，已被巨量锁死暂不可新建",
            })
            continue
        skipped_active_ids: list[str] = []
        has_all_active = False
        stopped_old_tasks = False
        if stop_existing:
            mat_ids_for_stop = [str(m["material_id"]) for m in raw_materials if m.get("material_id")]
            stop_res = _stop_project_active_raise_tasks(
                mon,
                headers,
                pid,
                advertiser_id=aid,
                token=(oe_token if (getattr(mon, "__name__", "") == "oe_global_monitor" or not headers) else None),
                target_material_ids=mat_ids_for_stop,
                drama_name=drama,
                source=source,
                quota_info=proj_quota,
                enforce_quota_guard=True,
                sleep_fn=sleep_fn,
            )
            if not stop_res.get("ok"):
                results.append({
                    "project_id": pid,
                    "project_name": pname,
                    "advertiser_id": aid,
                    "material_ids": mat_ids_for_stop,
                    "ok": False,
                    "stopped_old_tasks": False,
                    "blocked_by_quota": bool(stop_res.get("blocked_by_quota")),
                    "error": (
                        str(stop_res.get("error") or "关停老起量任务失败")
                        if stop_res.get("blocked_by_quota")
                        else f"关停老起量任务失败: {stop_res.get('error') or '未知错误'}"
                    ),
                })
                continue
            stopped_old_tasks = bool(stop_res.get("deleted") or stop_res.get("deleted_schedule_ids"))
        else:
            active_tasks: list[dict[str, Any]] = []
            is_real_mon = getattr(mon, "__name__", "") == "oe_global_monitor"
            if oe_token and aid and pid and (is_real_mon or not headers or not hasattr(mon, "project_tasks")):
                try:
                    active_tasks, _ = matcher.fetch_active_raise_tasks(
                        aid,
                        pid,
                        oe_token,
                        nodj_headers=(headers or None),
                        date_text=today_str,
                        now=now,
                    )
                except Exception:
                    active_tasks = []
            else:
                if headers:
                    try:
                        if hasattr(mon, "project_tasks") and pid:
                            active_tasks = mon.project_tasks(headers, pid, today_str, attempts=1) or []
                    except Exception:
                        active_tasks = []
                if not active_tasks and aid and pid:
                    try:
                        if hasattr(mon, "official_project_tasks"):
                            active_tasks = mon.official_project_tasks(aid, pid, attempts=1) or []
                        elif oe_token:
                            active_tasks, _ = matcher.fetch_active_raise_tasks(aid, pid, oe_token, date_text=today_str, now=now)
                    except Exception:
                        active_tasks = []
            if active_tasks:
                raw_materials, skipped_active_ids, has_all_active = filter_dedup_materials_for_project(
                    raw_materials, active_tasks, now=now
                )
            if not raw_materials and (skipped_active_ids or has_all_active):
                msg = "当前项目已有全部素材起量任务在跑，已自动跳过" if has_all_active else f"所选 {len(skipped_active_ids)} 条素材当前均有起量任务在跑，已自动跳过"
                results.append({
                    "project_id": pid,
                    "project_name": pname,
                    "advertiser_id": aid,
                    "material_ids": [],
                    "skipped_active_material_ids": skipped_active_ids,
                    "skipped": True,
                    "ok": False,
                    "error": msg,
                })
                continue
        candidate = {
            "project_id": pid,
            "project_name": pname,
            "origin_name": drama,
            "advertiser_id": aid,
            "materials": raw_materials,
        }
        mat_ids = [str(m["material_id"]) for m in raw_materials if m.get("material_id")]
        sched_name = mon.build_schedule_name(beijing_now())
        try:
            r = _execute_create_with_raise_options(
                mon,
                headers,
                candidate,
                schedule_name=sched_name,
                raise_options=raise_options,
                token=(oe_token if (getattr(mon, "__name__", "") == "oe_global_monitor" or not headers) else None),
            )
            if r.get("success"):
                if proj_quota.get("locked"):
                    _arc.clear_project_raise_lock(pid)
                used_mids = [str(x) for x in (r.get("material_ids") or mat_ids)]
                results.append({
                    "project_id": pid,
                    "project_name": pname,
                    "advertiser_id": aid,
                    "material_ids": used_mids,
                    "skipped_active_material_ids": skipped_active_ids,
                    "stopped_old_tasks": stopped_old_tasks,
                    "ok": True,
                    "schedule_id": r.get("schedule_id"),
                })
            else:
                err = str(r.get("fail_reason") or r.get("error") or "创建返回失败")
                is_lock_err = _arc.is_raise_delete_limit_lock_error(err)
                if is_lock_err:
                    _arc.report_project_raise_lock(pid, advertiser_id=aid, drama_name=drama, lock_reason=err)
                    results.append({"project_id": pid, "project_name": pname, "advertiser_id": aid, "material_ids": mat_ids, "ok": False, "locked": True, "error": err[:120]})
                elif _is_retryable_raise_error(err, rq):
                    sub_ticket = f"{ticket[:12]}-{pid[-6:]}"
                    item = rq.build_item(sub_ticket, pid, aid, candidate, sched_name, err, now, True, "", card_message_id="")
                    item["batch_ticket"] = ticket
                    item["batch_message_id"] = message_id
                    item["raise_options"] = eff_raise_options
                    rq.enqueue(item)
                    results.append({"project_id": pid, "project_name": pname, "advertiser_id": aid, "material_ids": mat_ids, "ok": False, "queued": True, "error": err[:120]})
                else:
                    results.append({"project_id": pid, "project_name": pname, "advertiser_id": aid, "material_ids": mat_ids, "ok": False, "error": err[:120]})
        except Exception as exc:
            err = str(exc)
            is_lock_err = _arc.is_raise_delete_limit_lock_error(err)
            if is_lock_err:
                _arc.report_project_raise_lock(pid, advertiser_id=aid, drama_name=drama, lock_reason=err)
                results.append({"project_id": pid, "project_name": pname, "advertiser_id": aid, "material_ids": mat_ids, "ok": False, "locked": True, "error": err[:120]})
            elif _is_retryable_raise_error(err, rq):
                sub_ticket = f"{ticket[:12]}-{pid[-6:]}"
                item = rq.build_item(sub_ticket, pid, aid, candidate, sched_name, err, now, True, "", card_message_id="")
                item["batch_ticket"] = ticket
                item["batch_message_id"] = message_id
                item["raise_options"] = eff_raise_options
                rq.enqueue(item)
                results.append({"project_id": pid, "project_name": pname, "advertiser_id": aid, "material_ids": mat_ids, "ok": False, "queued": True, "error": err[:120]})
            else:
                results.append({"project_id": pid, "project_name": pname, "advertiser_id": aid, "material_ids": mat_ids, "ok": False, "error": err[:120]})

    ok_cnt = sum(1 for x in results if x.get("ok"))
    q_cnt = sum(1 for x in results if x.get("queued"))
    fail_cnt = len(results) - ok_cnt - q_cnt
    final_status = "confirmed" if (ok_cnt + q_cnt) > 0 else "failed"

    with _BATCH_LOCK:
        pending = load_pending_batches(path)
        if ticket in pending.get("batches", {}):
            pending["batches"][ticket]["status"] = final_status
            pending["batches"][ticket]["source"] = source
            pending["batches"][ticket]["results"] = results
            pending["batches"][ticket]["finished_at"] = beijing_now().isoformat()
            save_pending_batches(pending, path)

    if not is_manual:
        if sub_bundles:
            for sb in sub_bundles:
                sb_name = str(sb.get("drama_name") or "")
                if not sb_name:
                    continue
                pot_ids = [str(p.get("material_id") or "") for p in (sb.get("potential_materials") or []) if p.get("material_id")]
                tgt_ids = [str(t.get("project_id") or "") for t in (sb.get("targets") or []) if t.get("project_id")]
                mark_drama_cooldown(sb_name, potential_ids=pot_ids, target_project_ids=tgt_ids)
        else:
            pot_ids = [str(p.get("material_id") or "") for p in (bundle.get("potential_materials") or []) if p.get("material_id")]
            tgt_ids = [str(t.get("project_id") or "") for t in targets if t.get("project_id")]
            mark_drama_cooldown(drama, potential_ids=pot_ids, target_project_ids=tgt_ids)
    append_history({
        "at": beijing_now().isoformat(),
        "ticket": ticket,
        "drama_name": drama,
        "source": source,
        "manual": is_manual,
        "is_test_tier": eff_is_test_tier,
        "raise_options": eff_raise_options,
        "manual_meta": manual_meta,
        "status": final_status,
        "ok_count": ok_cnt,
        "queued_count": q_cnt,
        "fail_count": fail_cnt,
        "skipped_dramas": skipped_dramas,
        "results": results,
    }, path=history_path)

    card = _render_batch_result_card(drama, results, source, bundle=bundle, skipped_dramas=skipped_dramas, raise_options=raise_options)
    _push_card_update(token, message_id, card)
    return {"ok": True, "status": final_status, "ok_count": ok_cnt, "queued_count": q_cnt, "fail_count": fail_cnt, "results": results}


def _short_err_text(err: str) -> str:
    s = str(err or "")
    try:
        from . import archive as _arc
        if _arc.is_raise_delete_limit_lock_error(s):
            return "🔒 近7天已删4个在投起量任务，巨量已锁死暂不可新建"
    except Exception:
        pass
    if "已熔断防封禁" in s:
        return s[:120]
    if "40100" in s or "接口总频控" in s:
        return "触发 40100 接口频控，自动重试中…"
    if "已有全部素材起量任务" in s:
        return "当前项目下已有全部素材起量任务，暂不可新建"
    return s[:90]


def _render_batch_result_card(
    drama: str,
    results: list[dict[str, Any]],
    source: str,
    bundle: dict[str, Any] | None = None,
    skipped_dramas: list[str] | None = None,
    raise_options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    live_cfg = cfg.load_live_config()
    if raise_options:
        budget = float(raise_options.get("budget") or live_cfg.get("raiseBudget") or cfg.RAISE_BUDGET)
        hours = float(raise_options.get("hours") or live_cfg.get("raiseHours") or cfg.RAISE_HOURS)
        sw = str(raise_options.get("adjust_material_switch") or "OFF").strip().upper()
        intensity = "放量探索：开启" if sw == "ON" else "放量探索：关闭"
        if raise_options.get("stop_existing_tasks"):
            intensity += "（停旧开新）"
        else:
            intensity += "（在跑素材跳过）"
    else:
        budget = float(live_cfg.get("raiseBudget") or cfg.RAISE_BUDGET)
        hours = float(live_cfg.get("raiseHours") or cfg.RAISE_HOURS)
        intensity = str(live_cfg.get("raiseIntensityLabel") or cfg.RAISE_INTENSITY_LABEL)

    target_mat_map: dict[str, list[str]] = {}
    for t in ((bundle or {}).get("targets") or []):
        tid = str(t.get("project_id") or "")
        if tid:
            target_mat_map[tid] = [str(m.get("material_id")) for m in (t.get("materials") or []) if m.get("material_id")]

    ok_cnt = sum(1 for x in results if x.get("ok"))
    q_cnt = sum(1 for x in results if x.get("queued"))
    skipped_cnt = sum(1 for x in results if not x.get("ok") and not x.get("queued") and x.get("skipped"))
    fail_cnt = len(results) - ok_cnt - q_cnt - skipped_cnt
    any_retried = any(x.get("ok") and x.get("retried") for x in results)

    if fail_cnt == 0 and q_cnt == 0 and ok_cnt == 0 and skipped_cnt > 0:
        template = "grey"
        title = f"对应素材均已在起量中（已跳过 {skipped_cnt} 个项目）"
        heading = f"**所选素材当前均已有起量任务在跑，已跳过 {skipped_cnt} 个项目**"
    elif fail_cnt == 0 and q_cnt == 0:
        template = "green"
        if skipped_cnt > 0:
            title = f"素材起量已创建（成功 {ok_cnt} / 跳过 {skipped_cnt}）"
            heading = f"**已创建素材起量任务（成功 {ok_cnt} 个，已跳过 {skipped_cnt} 个）**"
        else:
            title = "素材起量已创建（自动重试成功）" if any_retried else "素材起量已创建"
            heading = f"**已创建素材起量任务（共 {ok_cnt} 个项目{'，含自动重试成功' if any_retried else ''}）**"
    elif (ok_cnt + q_cnt) > 0:
        template = "orange"
        title = f"素材起量处理中（成功 {ok_cnt} / 重试中 {q_cnt} / 跳过 {skipped_cnt} / 失败 {fail_cnt}）" if skipped_cnt else f"素材起量处理中（成功 {ok_cnt} / 重试中 {q_cnt} / 失败 {fail_cnt}）"
        heading = f"**素材起量任务执行中（成功 {ok_cnt} / 重试中 {q_cnt} / 跳过 {skipped_cnt} / 失败 {fail_cnt}）**" if skipped_cnt else f"**素材起量任务执行中（成功 {ok_cnt} / 重试中 {q_cnt} / 失败 {fail_cnt}）**"
    else:
        template = "red"
        title = f"素材起量创建失败（共 {fail_cnt} 个项目）"
        heading = f"**素材起量任务创建失败（共 {fail_cnt} 个项目）**"

    op_label = "总控台手动发卡" if source == "console_manual" else ("总控台看板" if source == "console" else "飞书群卡")
    elements: list[dict[str, Any]] = [
        {
            "tag": "markdown",
            "content": (
                f"{heading}\n\n"
                f"- 预算：¥{budget:.0f} / {hours:g} 小时 / {intensity}\n"
                f"- 操作端：{op_label}"
            ),
        }
    ]

    for idx, x in enumerate(results, 1):
        pid = str(x.get("project_id") or "")
        aid = str(x.get("advertiser_id") or "")
        pname = str(x.get("project_name") or pid)
        mids = [str(m) for m in (x.get("material_ids") or target_mat_map.get(pid) or []) if m]
        mat_txt = ", ".join(mids) if mids else "同剧 Top5 可用素材"

        bullet_lines = [f"**{idx}. {pname}**"]
        if x.get("ok"):
            bullet_lines.append(f"- 任务 ID：`{x.get('schedule_id')}`")
            if x.get("stopped_old_tasks"):
                bullet_lines.append("- 状态：已关停老任务并创建新任务")
            if x.get("retried"):
                att = int(x.get("attempts") or 0)
                bullet_lines.append(f"- 状态：自动重试成功{f'（第 {att} 次）' if att > 0 else ''}")
            skip_mids = [str(m) for m in (x.get("skipped_active_material_ids") or []) if m]
            if skip_mids:
                bullet_lines.append(f"- 已剔除在跑素材：{len(skip_mids)} 条（{', '.join(skip_mids)}）")
            bullet_lines.append(f"- 素材：{mat_txt}")
        elif x.get("queued"):
            bullet_lines.append(f"- 状态：⏳ {_short_err_text(str(x.get('error') or ''))}")
            bullet_lines.append(f"- 素材：{mat_txt}")
        elif x.get("skipped"):
            bullet_lines.append(f"- 状态：已跳过（{_short_err_text(str(x.get('error') or '对应素材已在起量中'))}）")
        else:
            bullet_lines.append(f"- 失败原因：{_short_err_text(str(x.get('error') or '创建失败'))}")

        elements.append({"tag": "hr"})
        elements.append({"tag": "markdown", "content": "\n".join(bullet_lines)})
        if pid or aid:
            elements.append({
                "tag": "div",
                "fields": [
                    {"is_short": True, "text": {"tag": "lark_md", "content": f"**项目 ID**\n{pid or '-'}"}},
                    {"is_short": True, "text": {"tag": "lark_md", "content": f"**投放账户**\n{aid or '-'}"}},
                ],
            })

    if skipped_dramas:
        elements.append({"tag": "hr"})
        elements.append({
            "tag": "markdown",
            "content": f"<font color='grey'>已跳过未勾选剧目（进入冷却）：{'、'.join(str(x) for x in skipped_dramas)}</font>",
        })

    return {
        "schema": "2.0",
        "config": {"update_multi": True, "wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "subtitle": {"tag": "plain_text", "content": drama},
            "template": template,
            "icon": {"tag": "standard_icon", "token": "todo_colorful"},
        },
        "body": {"direction": "vertical", "padding": "12px 12px 18px 12px", "elements": elements},
    }


def on_batch_retry_update(
    batch_ticket: str,
    project_id: str,
    *,
    ok: bool,
    schedule_id: str = "",
    error: str = "",
    attempts: int = 0,
    path: Path = cfg.PENDING_BATCHES_PATH,
    history_path: Path = cfg.HISTORY_LOG_PATH,
    push_fn: Any = None,
) -> dict[str, Any]:
    """原地更新同剧批次里某个项目的 40100 自动重试结果，并同步刷新原飞书卡片与看板历史表（不单发文本消息）。"""
    pid = str(project_id or "")
    with _BATCH_LOCK:
        pending = load_pending_batches(path)
        entry = (pending.get("batches") or {}).get(batch_ticket)
        if not entry:
            return {"ok": False, "error": "batch_not_found"}
        results = list(entry.get("results") or [])
        matched = False
        for row in results:
            if str(row.get("project_id") or "") == pid:
                matched = True
                row["queued"] = False
                row["retried"] = True
                row["attempts"] = int(attempts or 0)
                if ok:
                    row["ok"] = True
                    row["schedule_id"] = str(schedule_id or "")
                    row.pop("error", None)
                else:
                    row["ok"] = False
                    row["error"] = str(error or "重试最终失败")[:160]
                break
        if not matched:
            results.append({
                "project_id": pid,
                "ok": bool(ok),
                "queued": False,
                "retried": True,
                "attempts": int(attempts or 0),
                **({"schedule_id": str(schedule_id or "")} if ok else {"error": str(error or "重试最终失败")[:160]}),
            })
        entry["results"] = results
        ok_cnt = sum(1 for x in results if x.get("ok"))
        q_cnt = sum(1 for x in results if x.get("queued"))
        fail_cnt = len(results) - ok_cnt - q_cnt
        final_status = "confirmed" if (ok_cnt + q_cnt) > 0 else "failed"
        entry["status"] = final_status
        entry["updated_at"] = beijing_now().isoformat()
        save_pending_batches(pending, path)
        update_history_record(
            batch_ticket,
            status=final_status,
            ok_count=ok_cnt,
            queued_count=q_cnt,
            fail_count=fail_cnt,
            results=results,
            path=history_path,
        )
        drama = str((entry.get("bundle") or {}).get("drama_name") or "未知剧目")
        bundle = entry.get("bundle") or {}
        skipped_dramas = list(entry.get("skipped_dramas") or [])
        raise_options = entry.get("raise_options") or None
        source = str(entry.get("source") or "feishu")
        message_id = str(entry.get("message_id") or "")

    card = _render_batch_result_card(drama, results, source, bundle=bundle, skipped_dramas=skipped_dramas, raise_options=raise_options)
    if push_fn is not None:
        push_fn(message_id, card)
    elif message_id:
        _push_card_update("", message_id, card)
    return {
        "ok": True,
        "message_id": message_id,
        "ok_count": ok_cnt,
        "queued_count": q_cnt,
        "fail_count": fail_cnt,
    }


def _parse_num_str(raw: Any, strip_chars: str) -> str:
    txt = str(raw or "").strip()
    for ch in strip_chars:
        txt = txt.replace(ch, "")
    return txt.strip()


def _resolve_effective_raise_options(
    entry: dict[str, Any],
    *,
    form_value: dict[str, Any] | None = None,
    override_options: dict[str, Any] | None = None,
    live_cfg: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Resolve effective raise options from console override, Feishu form_value, or stored entry."""
    c = live_cfg or cfg.load_live_config()
    reg_budget = float(c.get("raiseBudget") or cfg.RAISE_BUDGET)
    reg_hours = float(c.get("raiseHours") or cfg.RAISE_HOURS)
    exp_budget = float(c.get("exploreRaiseBudget") or cfg.EXPLORE_RAISE_BUDGET)
    exp_hours = float(c.get("exploreRaiseHours") or cfg.EXPLORE_RAISE_HOURS)
    base_ro = entry.get("raise_options") if isinstance(entry.get("raise_options"), dict) else None
    base_is_test_tier = bool(
        entry.get("is_test_tier")
        or (base_ro or {}).get("is_test_tier")
        or (base_ro or {}).get("isTestTier")
        or (entry.get("manual_meta") or {}).get("is_test_tier")
    )
    base_policy = str(
        (base_ro or {}).get("existing_task_policy")
        or (base_ro or {}).get("existingTaskPolicy")
        or c.get("existingTaskPolicy")
        or "auto"
    ).strip() or "auto"
    base_sw = str((base_ro or {}).get("adjust_material_switch") or "OFF").strip().upper()
    if base_sw not in ("ON", "OFF"):
        base_sw = "OFF"

    if isinstance(override_options, dict) and override_options:
        sw_raw = str(
            override_options.get("adjust_material_switch")
            or override_options.get("adjustMaterialSwitch")
            or base_sw
        ).strip().upper()
        sw = "ON" if sw_raw == "ON" else "OFF"
        eff_policy = str(
            override_options.get("existing_task_policy")
            or override_options.get("existingTaskPolicy")
            or base_policy
        ).strip() or "auto"
        raw_b = override_options.get("budget")
        if raw_b is None or str(raw_b).strip() == "":
            budget = exp_budget if sw == "ON" else reg_budget
        else:
            try:
                budget = float(_parse_num_str(raw_b, "¥￥元,， "))
            except Exception:
                return None, "起量预算格式不正确，请输入数字（如 1000）"
        if budget < 50 or budget > 9999999:
            return None, "起量预算须在 50 ~ 9999999 元之间"

        raw_h = override_options.get("hours")
        if raw_h is None or str(raw_h).strip() == "":
            hours = exp_hours if sw == "ON" else reg_hours
        else:
            try:
                hours = float(_parse_num_str(raw_h, "hH小时 "))
            except Exception:
                return None, "调控时长格式不正确，请输入数字（如 3）"
        if hours < 0.5 or hours > 168:
            return None, "调控时长须在 0.5 ~ 168 小时之间"
        if sw == "ON" and hours < 3.0:
            return None, "开启放量探索时，调控时长最低 3 小时"
        if "stop_existing_tasks" in override_options and override_options.get("stop_existing_tasks") is not None:
            eff_stop = bool(override_options.get("stop_existing_tasks"))
            eff_policy = "stop_and_replace" if eff_stop else "keep_and_coexist"
        elif "stopExistingTasks" in override_options and override_options.get("stopExistingTasks") is not None:
            eff_stop = bool(override_options.get("stopExistingTasks"))
            eff_policy = "stop_and_replace" if eff_stop else "keep_and_coexist"
        else:
            eff_stop = should_stop_existing_on_create(
                {"adjust_material_switch": sw, "existing_task_policy": eff_policy},
                c,
            )
        return {
            "adjust_material_switch": sw,
            "budget": budget,
            "hours": hours,
            "intensity_label": "放量探索：开启" if sw == "ON" else "放量探索：关闭",
            "existing_task_policy": eff_policy,
            "stop_existing_tasks": eff_stop,
        }, None

    fv = form_value if isinstance(form_value, dict) else {}
    has_form_ctrl = any(k in fv for k in ("raise_preset", "enable_explore", "raise_budget", "raise_hours", "stop_existing"))
    if not has_form_ctrl:
        if isinstance(base_ro, dict):
            eff_stop = should_stop_existing_on_create({**base_ro, "existing_task_policy": base_policy}, c)
            return {**base_ro, "existing_task_policy": base_policy, "stop_existing_tasks": eff_stop, "is_test_tier": base_is_test_tier}, None
        return None, None

    b_txt = _parse_num_str(fv.get("raise_budget"), "¥￥元,， ")
    h_txt = _parse_num_str(fv.get("raise_hours"), "hH小时 ")
    is_ended_relaunch = str(entry.get("kind") or "") == "ended_relaunch"

    preset_budget: float | None = None
    preset_hours: float | None = None
    raw_preset = str(fv.get("raise_preset") or "").strip()
    if raw_preset:
        if raw_preset == "reg":
            sw = "OFF"
            preset_budget = reg_budget
            preset_hours = reg_hours
        else:
            m_exp = re.fullmatch(r"exp_(\d+(?:\.\d+)?)_(\d+(?:\.\d+)?)", raw_preset)
            if m_exp:
                sw = "ON"
                preset_budget = float(m_exp.group(1))
                preset_hours = float(m_exp.group(2))
            else:
                sw = base_sw
    elif "enable_explore" in fv:
        raw_sw = fv.get("enable_explore")
        sw = "ON" if (raw_sw is True or str(raw_sw).strip().lower() in ("true", "1", "on", "yes")) else "OFF"
    elif is_ended_relaunch and (b_txt or h_txt):
        sw = "ON"
    else:
        sw = base_sw

    if b_txt:
        try:
            budget = float(b_txt)
        except Exception:
            return None, "起量预算格式不正确，请输入数字（如 1000）"
    elif preset_budget is not None:
        budget = preset_budget
    else:
        if base_ro and base_sw == sw and base_ro.get("budget"):
            budget = float(base_ro["budget"])
        else:
            budget = exp_budget if sw == "ON" else reg_budget
    if budget < 50 or budget > 9999999:
        return None, "起量预算须在 50 ~ 9999999 元之间"

    if h_txt:
        try:
            hours = float(h_txt)
        except Exception:
            return None, "调控时长格式不正确，请输入数字（如 3）"
    elif preset_hours is not None:
        hours = preset_hours
    else:
        if base_ro and base_ro.get("hours") and (base_sw == sw or is_ended_relaunch):
            cand_h = float(base_ro["hours"])
            hours = cand_h if (sw != "ON" or cand_h >= 3.0) else exp_hours
        else:
            hours = exp_hours if sw == "ON" else reg_hours
    if hours < 0.5 or hours > 168:
        return None, "调控时长须在 0.5 ~ 168 小时之间"
    if sw == "ON" and hours < 3.0:
        return None, "开启放量探索时，调控时长最低 3 小时"

    if "stop_existing" in fv:
        raw_stop = fv.get("stop_existing")
        eff_stop = raw_stop is True or str(raw_stop).strip().lower() in ("true", "1", "on", "yes")
    else:
        eff_stop = should_stop_existing_on_create(
            {"adjust_material_switch": sw, "existing_task_policy": base_policy},
            c,
        )
    eff_policy = "stop_and_replace" if eff_stop else ("keep_and_coexist" if base_policy == "auto" else base_policy)
    return {
        "adjust_material_switch": sw,
        "budget": budget,
        "hours": hours,
        "intensity_label": "放量探索：开启" if sw == "ON" else "放量探索：关闭",
        "existing_task_policy": eff_policy,
        "stop_existing_tasks": eff_stop,
        "is_test_tier": base_is_test_tier,
    }, None


def resolve_web_draft(ticket, source, action, project_ids, material_ids, overrides):
    if source != "console":
        return None
    try:
        snapshot = json.loads((cfg.RUNTIME_DIR / "web-drafts.json").read_text("utf8"))
        preview_path = cfg.RUNTIME_DIR / "preview.json"
        full = json.loads(cfg.LATEST_REPORT_PATH.read_text("utf8")) if cfg.LATEST_REPORT_PATH.exists() else {}
        preview = json.loads(preview_path.read_text("utf8")) if preview_path.exists() else {}
        use_preview = bool(preview.get("partial") and preview.get("generated_at","") > full.get("generated_at",""))
        latest = preview if use_preview else full
        config = cfg.load_live_config()
        if use_preview:
            if (snapshot.get("scoped") is not True or latest.get("project_scoped") is not True
                    or not latest.get("scan_errors_count") or not latest.get("verified_accounts")
                    or not latest.get("failed_accounts") or latest.get("owner_inventory_source") != "nodj_roi3_mt_project_page"):
                return None
        elif latest.get("partial") is not False or latest.get("scan_errors_count") != 0 or snapshot.get("scoped"):
            return None
        if (not latest.get("ok") or latest.get("mode") != "web"
                or snapshot["at"] != latest["generated_at"]
                or snapshot["org"] != str(config["ebpId"]) or snapshot["owner"] != config["ownerNoteKeyword"]):
            return None
        entry = next(row for row in snapshot["drafts"] if row["ticket"] == ticket)
        if datetime.fromisoformat(entry["expires_at"]) <= beijing_now():
            return None
        b = entry["bundle"]
        if use_preview:
            verified = set(latest["verified_accounts"]) - set(latest["failed_accounts"])
            blocked = {x["project_id"] for x in latest.get("blocked_projects",[])}
            allowed = {(str(t["advertiser_id"]),str(t["project_id"])): t
                       for group in latest["drama_bundles"] if group.get("push_eligible") and group["drama_name"]==b["drama_name"]
                       for t in group["targets"]}
            for t in b["targets"]:
                aid,pid=str(t["advertiser_id"]),str(t["project_id"])
                if aid not in verified or pid in blocked or allowed.get((aid,pid)) != t:
                    return None
        if action == "potential_batch_confirm":
            if not project_ids or not material_ids or not overrides or not all(overrides.get(k) for k in ("budget","hours","adjust_material_switch")):
                return None
            targets = {str(t["project_id"]): {str(m["material_id"]) for m in t["materials"]} for t in b["targets"]}
            if not set(project_ids) <= targets.keys() or not set(material_ids) <= set().union(*targets.values()):
                return None
            if any(not targets[pid].intersection(material_ids) for pid in project_ids):
                return None
        entry.update(bundles=[b], dramas=[b["drama_name"]])
        return entry
    except (OSError, ValueError, KeyError, TypeError, StopIteration):
        return None


def handle_potential_batch_action(
    event: dict[str, Any],
    value: dict[str, Any],
    *,
    sync_mode: bool = True,
    selected_project_ids: list[str] | None = None,
    selected_material_ids: list[str] | None = None,
    raise_options_override: dict[str, Any] | None = None,
    source: str = "feishu",
    path: Path = cfg.PENDING_BATCHES_PATH,
    spawn_worker: bool = True,
    send_card_fn: Any = None,
    archive_list_fn: Any = None,
) -> dict[str, Any] | None:
    """Handle confirm/cancel/digest/flip-history actions from Feishu WS card or Console board."""
    action = str(value.get("action") or "")
    ticket = str(value.get("ticket") or "")
    token = str(event.get("token") or "")
    message_id = str(event.get("message_id") or "")
    if action not in {
        "potential_batch_confirm",
        "potential_batch_cancel",
        "potential_digest_expand",
        "potential_digest_skip_all",
        "potential_card_show_history",
        "potential_card_show_form",
    } or not ticket:
        return None

    if action == "potential_card_show_history":
        with _BATCH_LOCK:
            pending = load_pending_batches(path)
            entry = (pending.get("batches") or {}).get(ticket)
            if not entry:
                return {"ok": False, "toast": {"type": "warning", "content": "该起量卡片记录已失效"}} if sync_mode else None
            drama = str(entry.get("drama_name") or (entry.get("bundle") or {}).get("drama_name") or "未知剧目")
            exp_dt: datetime | None = None
            try:
                exp_dt = datetime.fromisoformat(str(entry.get("expires_at") or ""))
            except Exception:
                exp_dt = None
            can_return = (str(entry.get("status") or "") == "pending") and (exp_dt is None or exp_dt > beijing_now())

        cur = beijing_now()
        tasks: list[dict[str, Any]] = []
        if archive_list_fn is not None:
            tasks = list(archive_list_fn(drama) or [])
        else:
            try:
                from . import archive as arc
                start_d = (cur - timedelta(days=6)).strftime("%Y-%m-%d")
                end_d = cur.strftime("%Y-%m-%d")
                resp = arc._core_get("/api/potential-raise/archive", {"drama": drama, "startDate": start_d, "endDate": end_d, "limit": 80}, timeout=4.0)
                tasks = list(resp.get("tasks") or [])
            except Exception:
                tasks = []

        from .cards import build_drama_history_flip_card
        hist_card = build_drama_history_flip_card(
            drama,
            ticket,
            tasks,
            exp_dt,
            days=7,
            live_cfg=cfg.load_live_config(),
            can_return_form=can_return,
        )
        if not sync_mode:
            _push_card_update(token, message_id, hist_card)
            return None
        return {
            "ok": True,
            "view": "history",
            "toast": {"type": "info", "content": f"已翻面展示《{drama}》近7日历史"},
            "card": hist_card,
        }

    if action == "potential_card_show_form":
        with _BATCH_LOCK:
            pending = load_pending_batches(path)
            entry = (pending.get("batches") or {}).get(ticket)
            if not entry:
                return {"ok": False, "toast": {"type": "warning", "content": "该起量卡片记录已失效"}} if sync_mode else None
            drama = str(entry.get("drama_name") or (entry.get("bundle") or {}).get("drama_name") or "未知剧目")
            status = str(entry.get("status") or "")
            if status != "pending":
                s_card = build_drama_batch_status_card(drama, f"当前状态：{status}", "该批次已处理，不可再返回下单。", "blue")
                return {"ok": False, "status": status, "toast": {"type": "info", "content": f"当前状态：{status}"}, "card": s_card} if sync_mode else None
            exp_dt = datetime.fromisoformat(entry["expires_at"])
            if exp_dt <= beijing_now():
                entry["status"] = "expired"
                save_pending_batches(pending, path)
                exp_card = build_drama_batch_status_card(drama, "确认已过期", "卡片已超过有效期，本次不会创建任务。", "grey")
                return {"ok": False, "status": "expired", "toast": {"type": "warning", "content": "卡片已过期"}, "card": exp_card} if sync_mode else None
            bundle = dict(entry.get("bundle") or {})
            card_live_cfg = {**cfg.load_live_config(), **(entry.get("card_live_cfg") or {})}

        from .cards import build_drama_batch_card
        form_card = build_drama_batch_card(bundle, ticket, exp_dt, card_live_cfg)
        if not sync_mode:
            _push_card_update(token, message_id, form_card)
            return None
        return {
            "ok": True,
            "view": "form",
            "toast": {"type": "info", "content": "已返回起量下单"},
            "card": form_card,
        }

    if action == "potential_digest_expand":
        form_val = event.get("form_value") if isinstance(event.get("form_value"), dict) else {}
        sub_ticket = str(form_val.get("expand_ticket") or value.get("sub_ticket") or "").strip()
        with _BATCH_LOCK:
            pending = load_pending_batches(path)
            digest_entry = (pending.get("batches") or {}).get(ticket)
            if not digest_entry:
                return {"ok": False, "toast": {"type": "warning", "content": "该汇总卡片记录已失效"}} if sync_mode else None
            if not sub_ticket:
                children = digest_entry.get("child_tickets") or []
                sub_ticket = str(children[0] or "") if children else ""
            sub_entry = (pending.get("batches") or {}).get(sub_ticket)
            if not sub_entry:
                return {"ok": False, "toast": {"type": "warning", "content": "未找到所选剧目的待起量批次"}} if sync_mode else None
            sub_drama = str(sub_entry.get("drama_name") or (sub_entry.get("bundle") or {}).get("drama_name") or "未知剧目")
            sub_status = str(sub_entry.get("status") or "")
            if sub_status != "pending":
                return {"ok": False, "toast": {"type": "info", "content": f"《{sub_drama}》当前状态：{sub_status}"}} if sync_mode else None
            exp_dt = datetime.fromisoformat(sub_entry["expires_at"])
            if exp_dt <= beijing_now():
                sub_entry["status"] = "expired"
                save_pending_batches(pending, path)
                return {"ok": False, "toast": {"type": "warning", "content": f"《{sub_drama}》已过有效期"}} if sync_mode else None
            sub_bundle = dict(sub_entry.get("bundle") or {})

        from .cards import build_drama_batch_card
        live_cfg = cfg.load_live_config()
        single_card = build_drama_batch_card(sub_bundle, sub_ticket, exp_dt, live_cfg)
        if send_card_fn is not None:
            send_res = send_card_fn(single_card, f"potexpand-{sub_ticket[:16]}", live_cfg)
        else:
            from .runner import _send_drama_card
            send_res = _send_drama_card(single_card, f"potexpand-{sub_ticket[:16]}", live_cfg=live_cfg)
        if not send_res.get("ok"):
            err_msg = str(send_res.get("error") or "发送操作卡失败")[:80]
            return {"ok": False, "toast": {"type": "error", "content": f"展开《{sub_drama}》失败：{err_msg}"}} if sync_mode else None
        with _BATCH_LOCK:
            pending = load_pending_batches(path)
            if sub_ticket in pending.get("batches", {}):
                pending["batches"][sub_ticket]["message_id"] = send_res.get("message_id") or ""
                pending["batches"][sub_ticket]["card_expanded"] = True
                save_pending_batches(pending, path)
        return {
            "ok": True,
            "expanded_ticket": sub_ticket,
            "drama": sub_drama,
            "toast": {"type": "success", "content": f"已弹出《{sub_drama}》起量操作卡，请在下方新卡片确认"},
        } if sync_mode else None

    if action == "potential_digest_skip_all":
        with _BATCH_LOCK:
            pending = load_pending_batches(path)
            digest_entry = (pending.get("batches") or {}).get(ticket)
            if not digest_entry:
                return {"ok": False, "toast": {"type": "warning", "content": "该汇总卡片记录已失效"}} if sync_mode else None
            child_tickets = list(digest_entry.get("child_tickets") or [])
            skipped_names: list[str] = []
            for st in child_tickets:
                sub = (pending.get("batches") or {}).get(st)
                if not sub or str(sub.get("status") or "") != "pending":
                    continue
                sub["status"] = "cancelled"
                sub["source"] = source
                sb = sub.get("bundle") or {}
                s_drama = str(sub.get("drama_name") or sb.get("drama_name") or "")
                if s_drama:
                    skipped_names.append(s_drama)
                    pot_ids = [str(p.get("material_id") or "") for p in (sb.get("potential_materials") or []) if p.get("material_id")]
                    tgt_ids = [str(t.get("project_id") or "") for t in (sb.get("targets") or []) if t.get("project_id")]
                    mark_drama_cooldown(s_drama, potential_ids=pot_ids, target_project_ids=tgt_ids)
            digest_entry["status"] = "cancelled"
            digest_entry["source"] = source
            save_pending_batches(pending, path)
        d_title = f"汇总 {len(skipped_names)} 部剧" if skipped_names else "本轮汇总"
        c_card = build_drama_batch_status_card(d_title, "已全部跳过", f"已跳过本轮（{'、'.join(skipped_names[:6]) or '无'}），全部进入冷却。", "grey")
        if source == "console":
            _push_card_update(token, message_id, c_card)
        return {"ok": True, "status": "cancelled", "skipped_dramas": skipped_names, "toast": {"type": "info", "content": "已全部跳过并进入冷却"}, "card": c_card} if sync_mode else None

    with _BATCH_LOCK:
        pending = load_pending_batches(path)
        entry = (pending.get("batches") or {}).get(ticket)
        if ticket.startswith("web-"):
            if entry or source != "console":
                return {"ok": False, "error": "网页批次已处理或来源不符，请刷新看板"}
            entry = resolve_web_draft(ticket, source, action, selected_project_ids, selected_material_ids, raise_options_override)
            if not entry:
                return {"ok": False, "error": "批次已失效或所选项目没有匹配的勾选素材，请刷新并核对选择"}
            pending["batches"][ticket] = entry
        if not entry:
            return {"ok": False, "toast": {"type": "warning", "content": "该批量起量卡片记录已失效"}} if sync_mode else None
        bundle = entry.get("bundle") or {}
        drama = str(bundle.get("drama_name") or "未知剧目")
        status = str(entry.get("status") or "")
        if not message_id:
            message_id = str(entry.get("message_id") or "")
        if status != "pending":
            card = build_drama_batch_status_card(drama, f"当前状态：{status}", "该批次已处理，请勿重复点击。", "blue")
            return {"ok": False, "status": status, "toast": {"type": "info", "content": f"当前状态：{status}，请勿重复点击"}, "card": card} if sync_mode else None

        expires_at = datetime.fromisoformat(entry["expires_at"])
        if expires_at <= beijing_now():
            entry["status"] = "expired"
            save_pending_batches(pending, path)
            exp_card = build_drama_batch_status_card(drama, "确认已过期", "卡片已超过有效期，本次不会创建任务。", "grey")
            if source == "console":
                _push_card_update(token, message_id, exp_card)
            return {"ok": False, "status": "expired", "toast": {"type": "warning", "content": "卡片已过期，未创建任务"}, "card": exp_card} if sync_mode else None

        if action == "potential_batch_cancel":
            is_ended_relaunch = str(entry.get("kind") or "") == "ended_relaunch"
            entry["status"] = "cancelled"
            entry["source"] = source
            save_pending_batches(pending, path)
            if is_ended_relaunch:
                c_card = build_drama_batch_status_card(
                    drama,
                    "已忽略续拉",
                    f"已选择不对《{drama}》本条结束任务续拉起量（不计入剧目冷却）。",
                    "grey",
                )
                if source == "console":
                    _push_card_update(token, message_id, c_card)
                return {
                    "ok": True,
                    "status": "cancelled",
                    "toast": {"type": "info", "content": "已忽略本条任务续拉（不触发冷却）"},
                    "card": c_card,
                } if sync_mode else None
            sub_bundles = entry.get("bundles") or []
            if sub_bundles:
                for sb in sub_bundles:
                    sb_name = str(sb.get("drama_name") or "")
                    if not sb_name:
                        continue
                    pot_ids = [str(p.get("material_id") or "") for p in (sb.get("potential_materials") or []) if p.get("material_id")]
                    tgt_ids = [str(t.get("project_id") or "") for t in (sb.get("targets") or []) if t.get("project_id")]
                    mark_drama_cooldown(sb_name, potential_ids=pot_ids, target_project_ids=tgt_ids)
            else:
                pot_ids = [str(p.get("material_id") or "") for p in (bundle.get("potential_materials") or []) if p.get("material_id")]
                tgt_ids = [str(t.get("project_id") or "") for t in (bundle.get("targets") or []) if t.get("project_id")]
                mark_drama_cooldown(drama, potential_ids=pot_ids, target_project_ids=tgt_ids)
            c_card = build_drama_batch_status_card(drama, "已取消", f"已取消《{drama}》本轮批量起量，进入冷却。", "grey")
            if source == "console":
                _push_card_update(token, message_id, c_card)
            return {"ok": True, "status": "cancelled", "toast": {"type": "info", "content": "已取消并进入冷却"}, "card": c_card} if sync_mode else None

        # 解析飞书 Card 2.0 表单多选勾选状态（仅当存在 d_* 剧目勾选键时过滤）
        eff_selected = list(selected_project_ids or [])
        skipped_dramas: list[str] = []
        sub_bundles = entry.get("bundles") or []
        form_val = event.get("form_value") if isinstance(event.get("form_value"), dict) else {}
        has_drama_checkers = any(str(k).startswith("d_") for k in form_val.keys())
        if source == "feishu" and sub_bundles and has_drama_checkers and not eff_selected:
            checked_pids: list[str] = []
            for idx, sb in enumerate(sub_bundles):
                key = f"d_{idx}"
                raw_v = form_val.get(key)
                is_checked = raw_v is True or str(raw_v).strip().lower() == "true"
                if is_checked:
                    for t in (sb.get("targets") or []):
                        pid = str(t.get("project_id") or "").strip()
                        if pid:
                            checked_pids.append(pid)
                else:
                    sb_name = str(sb.get("drama_name") or "").strip()
                    if sb_name:
                        skipped_dramas.append(sb_name)
            if not checked_pids:
                return {
                    "ok": False,
                    "toast": {"type": "warning", "content": "请至少勾选 1 部剧，或点击「全部跳过」"},
                } if sync_mode else None
            eff_selected = checked_pids

        has_proj_checkers = any(re.fullmatch(r"p_[A-Za-z0-9_-]+", str(k)) for k in form_val.keys())
        if source == "feishu" and has_proj_checkers and not eff_selected:
            checked_pids = []
            seen_pids: set[str] = set()
            for t in (bundle.get("targets") or []):
                pid = str(t.get("project_id") or "").strip()
                if not pid or pid in seen_pids:
                    continue
                seen_pids.add(pid)
                key = f"p_{pid}"
                if key not in form_val:
                    continue
                raw_v = form_val.get(key)
                if raw_v is True or str(raw_v).strip().lower() == "true":
                    checked_pids.append(pid)
            if not checked_pids:
                return {
                    "ok": False,
                    "error": "请至少勾选 1 个项目，或点击「跳过」",
                    "toast": {"type": "warning", "content": "请至少勾选 1 个项目，或点击「跳过」"},
                } if sync_mode else None
            eff_selected = checked_pids

        sel_mat_ids_out: list[str] = []
        ext_mat_set = {str(x).strip() for x in (selected_material_ids or []) if str(x).strip()}
        has_mat_checkers = any(re.fullmatch(r"m_\d+", str(k)) for k in form_val.keys())
        if ext_mat_set:
            eff_targets = [
                t for t in (bundle.get("targets") or [])
                if (not eff_selected or str(t.get("project_id") or "").strip() in set(eff_selected))
            ]
            remaining_count = 0
            for t in (bundle.get("targets") or []):
                filtered = [
                    m for m in (t.get("materials") or [])
                    if str(m.get("material_id") or "").strip() in ext_mat_set
                ]
                t["materials"] = filtered
                if (not eff_selected or str(t.get("project_id") or "").strip() in set(eff_selected)) and filtered:
                    remaining_count += 1
            for sb in sub_bundles:
                for t in (sb.get("targets") or []):
                    t["materials"] = [
                        m for m in (t.get("materials") or [])
                        if str(m.get("material_id") or "").strip() in ext_mat_set
                    ]
            if eff_targets and remaining_count == 0:
                return {
                    "ok": False,
                    "error": "所选项目均不包含已勾选素材，请调整勾选",
                    "toast": {"type": "warning", "content": "所选项目均不包含已勾选素材"},
                } if sync_mode else None
            sel_mat_ids_out = sorted(ext_mat_set)
            entry["selected_material_ids"] = sel_mat_ids_out
            entry["explicit_material_selection"] = True
        elif source == "feishu" and has_mat_checkers:
            targets_list = bundle.get("targets") or []
            if targets_list:
                tgt0 = targets_list[0]
                orig_mats = list(tgt0.get("materials") or [])
                kept_mats: list[dict[str, Any]] = []
                for idx, m in enumerate(orig_mats):
                    key = f"m_{idx}"
                    if key not in form_val:
                        continue
                    raw_v = form_val.get(key)
                    if raw_v is True or str(raw_v).strip().lower() == "true":
                        kept_mats.append(m)
                if not kept_mats:
                    return {
                        "ok": False,
                        "error": "请至少勾选 1 条素材后再继续拉起量",
                        "toast": {"type": "warning", "content": "请至少勾选 1 条素材后再继续拉起量"},
                    } if sync_mode else None
                tgt0["materials"] = kept_mats
                if sub_bundles and (sub_bundles[0].get("targets") or []):
                    sub_bundles[0]["targets"][0]["materials"] = kept_mats
                sel_mat_ids_out = [
                    str(m.get("material_id") or "").strip()
                    for m in kept_mats
                    if str(m.get("material_id") or "").strip()
                ]
                entry["selected_material_ids"] = sel_mat_ids_out
                entry["explicit_material_selection"] = True

        eff_ro, ro_err = _resolve_effective_raise_options(
            entry,
            form_value=(form_val if source == "feishu" else None),
            override_options=raise_options_override,
        )
        if ro_err:
            return {
                "ok": False,
                "toast": {"type": "warning", "content": ro_err},
            } if sync_mode else None
        if eff_ro is not None:
            entry["raise_options"] = eff_ro

        entry["status"] = "processing"
        entry["source"] = source
        entry["selected_project_ids"] = eff_selected
        entry["skipped_dramas"] = skipped_dramas
        entry["action_at"] = beijing_now().isoformat()
        save_pending_batches(pending, path)

    sel_count = len(eff_selected) if eff_selected else len(bundle.get("targets") or [])
    selected_project_ids = eff_selected or None
    ro_summary = (
        f"参数：¥{float(eff_ro['budget']):.0f} / {float(eff_ro['hours']):g}h / {eff_ro['intensity_label']}。"
        if isinstance(eff_ro, dict)
        else ""
    )
    ack_card = build_drama_batch_status_card(
        drama,
        f"已收到，正在批量起量（{sel_count} 个项目）…",
        f"触发端：{'总控台看板' if source == 'console' else '飞书豆角卡片'}。{ro_summary}正在依次提交同剧起量任务，完成后结果会写回这张卡。",
        "blue",
    )
    if source == "console":
        _push_card_update(token, message_id, ack_card)

    if spawn_worker:
        if source == "console":
            # Console CLI call executes synchronously in subprocess and returns full result
            return _run_batch_create(ticket, token, message_id, selected_project_ids=selected_project_ids, source=source, path=path)
        threading.Thread(
            target=_run_batch_create,
            args=(ticket, token, message_id),
            kwargs={"selected_project_ids": selected_project_ids, "source": source, "path": path},
            name=f"pot-batch-{ticket[:8]}",
            daemon=True,
        ).start()

    if sync_mode:
        return {"ok": True, "status": "processing", "toast": {"type": "info", "content": "已收到，正在批量提交起量…"}, "card": ack_card}
    _push_card_update(token, message_id, ack_card)
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Execute potential raise batch action from Console")
    parser.add_argument("--action", required=True, choices=["confirm", "cancel"])
    parser.add_argument("--ticket", required=True)
    parser.add_argument("--project-ids", default="", help="Comma-separated selected project_ids (empty=all)")
    parser.add_argument("--material-ids", default="", help="Comma-separated selected material_ids (empty=all)")
    parser.add_argument("--explore", default="", help="Override adjustMaterialSwitch (ON/OFF)")
    parser.add_argument("--budget", default="", help="Override raiseBudget")
    parser.add_argument("--hours", default="", help="Override adjustDuration hours")
    parser.add_argument("--stop-existing", action="store_true", help="Stop existing active raise tasks before creating")
    parser.add_argument("--test-tier", action="store_true", help="Mark raised tasks as explicit test-tier tasks")
    args = parser.parse_args()
    sel = [x.strip() for x in args.project_ids.split(",") if x.strip()]
    sel_mats = [x.strip() for x in args.material_ids.split(",") if x.strip()]
    override_opts: dict[str, Any] = {}
    if args.explore:
        override_opts["adjust_material_switch"] = args.explore
    if args.budget:
        override_opts["budget"] = args.budget
    if args.hours:
        override_opts["hours"] = args.hours
    if args.stop_existing or args.ticket.startswith("web-"):
        override_opts["stop_existing_tasks"] = args.stop_existing
    if args.test_tier:
        override_opts["is_test_tier"] = True
    act = "potential_batch_confirm" if args.action == "confirm" else "potential_batch_cancel"
    res = handle_potential_batch_action(
        {"token": "", "message_id": ""},
        {"action": act, "ticket": args.ticket},
        sync_mode=True,
        selected_project_ids=sel or None,
        selected_material_ids=sel_mats or None,
        raise_options_override=(override_opts or None),
        source="console",
        spawn_worker=True,
    )
    print(json.dumps(res or {"ok": False}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    raise SystemExit(main())
