#!/usr/bin/env python3
"""Historical raise task archive (:8890 SQLite), 24h finalization refresh, and backfill."""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from . import config as cfg
from .collector import beijing_now, oe_api_get, read_primary_access_token

DEFAULT_CORE_URL = os.environ.get("DRAMA_OS_CORE_URL", "http://127.0.0.1:19972").rstrip("/")
DELETE_QUOTA_LIMIT = 4
DELETE_QUOTA_BLOCK_THRESHOLD = 3


def is_raise_delete_limit_lock_error(err: Any) -> bool:
    """判定报错是否属于巨量引擎「单项目近7天已删4个在投素材起量任务，暂不可新建」锁死错误。"""
    txt = str(err or "")
    if "已删除" in txt and "素材起量任务" in txt:
        return ("暂不可新建" in txt) or ("40000" in txt) or ("7 天" in txt) or ("7天" in txt)
    return False


def _core_get(path: str, params: dict[str, Any] | None = None, *, core_url: str = DEFAULT_CORE_URL, timeout: float = 8.0) -> dict[str, Any]:
    qs = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v is not None and v != ""})
    url = f"{core_url.rstrip('/')}{path}" + (f"?{qs}" if qs else "")
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip().startswith("{") else {}


def _core_post(path: str, payload: dict[str, Any], *, core_url: str = DEFAULT_CORE_URL, timeout: float = 12.0) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{core_url.rstrip('/')}{path}",
        data=data,
        method="POST",
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip().startswith("{") else {}
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        try:
            parsed = json.loads(raw) if raw.strip().startswith("{") else {}
        except Exception:
            parsed = {}
        parsed.setdefault("ok", False)
        parsed.setdefault("error", raw[:240] or str(exc))
        return parsed


def build_tier_key(adjust_switch: str, raise_budget: float, adjust_duration: float) -> str:
    sw = str(adjust_switch or "OFF").strip().upper()
    b = float(raise_budget or 0)
    h = float(adjust_duration or 0)
    if b <= 0:
        return "unknown"
    b_str = str(int(b)) if b.is_integer() else str(round(b))
    h_str = f"{int(h)}h" if (h > 0 and h.is_integer()) else (f"{h:.1f}h" if h > 0 else "0h")
    return f"explore_{b_str}_{h_str}" if sw == "ON" else f"regular_{b_str}_{h_str}"


def format_tier_label(tier_key: str, adjust_switch: str = "", raise_budget: float = 0.0, adjust_duration: float = 0.0) -> str:
    k = str(tier_key or "").strip()
    if k.startswith("explore_") or k.startswith("regular_"):
        parts = k.split("_", 2)
        if len(parts) == 3:
            mode = "探索" if parts[0] == "explore" else "常规"
            try:
                b_txt = f"¥{int(float(parts[1])):,}"
            except Exception:
                b_txt = f"¥{parts[1]}"
            return f"{mode} {b_txt}/{parts[2]}"
    b = float(raise_budget or 0)
    if b > 0:
        mode = "探索" if str(adjust_switch or "").strip().upper() == "ON" else "常规"
        h = float(adjust_duration or 0)
        h_txt = f"{h:g}h" if h > 0 else "?h"
        return f"{mode} ¥{int(round(b)):,}/{h_txt}"
    return "未知档位"


def normalize_task_for_archive(
    task: dict[str, Any],
    *,
    now: datetime | None = None,
    query_date: str | None = None,
    force_finalized: bool = False,
) -> dict[str, Any]:
    cur = now or beijing_now()
    tid = str(task.get("task_id") or task.get("schedule_id") or "").strip()
    pid = str(task.get("project_id") or "").strip()
    start_time = str(task.get("start_time") or "").strip()
    plan_end_time = str(task.get("plan_end_time") or "").strip()
    real_end_time = str(task.get("real_end_time") or "").strip()
    q_date = str(query_date or "").strip()
    report_date = str(task.get("report_date") or q_date or (start_time[:10] if len(start_time) >= 10 else "")).strip()
    task_date = str(
        task.get("task_date")
        or task.get("date")
        or (start_time[:10] if len(start_time) >= 10 else "")
        or report_date
        or cur.strftime("%Y-%m-%d")
    ).strip()

    sw = str(task.get("adjust_material_switch") or task.get("adjust_switch") or "OFF").strip().upper()
    sw = "ON" if sw == "ON" else "OFF"
    budget = float(task.get("raise_budget") or 0)
    duration = float(task.get("adjust_duration") or 0)
    tier_key = str(task.get("tier_key") or "").strip() or build_tier_key(sw, budget, duration)

    source = str(task.get("source") or "").strip()
    raw_vs = str(task.get("verify_state") or "").strip().lower()
    if raw_vs in ("verified", "unverified"):
        verify_state = raw_vs
    elif source == "report" or (not start_time and budget <= 0 and tier_key == "unknown"):
        verify_state = "unverified"
    else:
        verify_state = "verified"

    has_time_anchor = bool(start_time or real_end_time or plan_end_time)
    if force_finalized and verify_state == "verified" and has_time_anchor:
        fin_state = "finalized"
    elif task.get("is_active"):
        fin_state = "running"
    else:
        raw_fin = str(task.get("finalize_state") or "ended_wait_24h").strip()
        if raw_fin == "finalized" and (verify_state != "verified" or not has_time_anchor):
            fin_state = "ended_wait_24h"
        else:
            fin_state = raw_fin or "ended_wait_24h"

    mats_raw = task.get("materials") if isinstance(task.get("materials"), list) else []
    mats = [
        {
            "material_id": str(m.get("material_id") or ""),
            "material_name": str(m.get("material_name") or ""),
            "stat_cost": round(float(m.get("stat_cost") or 0), 2),
            "billing_gmv_24h": round(float(m.get("billing_gmv_24h") or 0), 2),
            "roi_24h": round(float(m.get("roi_24h") or 0), 2),
        }
        for m in mats_raw[:20]
        if isinstance(m, dict) and str(m.get("material_id") or "").strip()
    ]

    stat_cost = round(float(task.get("stat_cost") or 0), 2)
    gmv_24h = round(float(task.get("billing_gmv_24h") or 0), 2)
    roi_24h = round(float(task.get("roi_24h") or ((gmv_24h / stat_cost) if stat_cost > 0 else 0)), 2)

    # 仅在同日快照（task_date == 当前北京时间日期）时允许从当日大盘 project_cost_today 自动回填，
    # 防止跨天同步时把新一天的项目消耗覆盖到前一天任务上，造成虚假基准值。
    cur_date_txt = cur.strftime("%Y-%m-%d")
    allow_today_snapshot = (task_date == cur_date_txt)
    explicit_entry_cost = float(task.get("entry_proj_cost") or 0)
    explicit_entry_gmv = float(task.get("entry_proj_gmv") or 0)
    explicit_entry_roi = float(task.get("entry_proj_roi") or 0)
    today_proj_cost = float(task.get("project_cost_today") or 0) if allow_today_snapshot else 0.0
    today_proj_gmv = float(task.get("project_gmv_today") or 0) if allow_today_snapshot else 0.0
    today_proj_roi = float(task.get("project_roi_today") or 0) if allow_today_snapshot else 0.0

    return {
        "task_id": tid,
        "project_id": pid,
        "project_name": str(task.get("project_name") or pid),
        "drama_name": str(task.get("drama_name") or "未知剧目"),
        "aweme_name": str(task.get("aweme_name") or ""),
        "advertiser_id": str(task.get("advertiser_id") or ""),
        "advertiser_name": str(task.get("advertiser_name") or ""),
        "company": str(task.get("company") or ""),
        "task_date": task_date,
        "start_time": start_time,
        "plan_end_time": str(task.get("plan_end_time") or ""),
        "real_end_time": str(task.get("real_end_time") or ""),
        "status": str(task.get("status") or ""),
        "status_label": str(task.get("status_label") or ""),
        "end_reasons": list(task.get("end_reasons") or []),
        "adjust_switch": sw,
        "raise_budget": budget,
        "adjust_duration": duration,
        "tier_key": tier_key,
        "source": str(task.get("source") or ""),
        "trigger_channel": str(task.get("trigger_channel") or ""),
        "entry_proj_cost": round(explicit_entry_cost if explicit_entry_cost > 0 else today_proj_cost, 2),
        "entry_proj_gmv": round(explicit_entry_gmv if explicit_entry_gmv > 0 else today_proj_gmv, 2),
        "entry_proj_roi": round(explicit_entry_roi if explicit_entry_roi > 0 else today_proj_roi, 2),
        "stat_cost": stat_cost,
        "billing_gmv_24h": gmv_24h,
        "roi_24h": roi_24h,
        "show_cnt": int(task.get("show_cnt") or 0),
        "click_cnt": int(task.get("click_cnt") or 0),
        "ctr": round(float(task.get("ctr") or 0), 4),
        "budget_progress_pct": round(float(task.get("budget_progress_pct") or 0), 1),
        "materials": mats,
        "report_date": report_date,
        "verify_state": verify_state,
        "finalize_state": fin_state,
        "finalized_at": (cur.isoformat() if fin_state == "finalized" else str(task.get("finalized_at") or "")),
    }


def archive_tasks_to_core(
    tasks: list[dict[str, Any]],
    *,
    core_url: str = DEFAULT_CORE_URL,
    now: datetime | None = None,
    query_date: str | None = None,
    force_finalized: bool = False,
    http_post_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    cur = now or beijing_now()
    normalized = [
        normalize_task_for_archive(t, now=cur, query_date=query_date, force_finalized=force_finalized)
        for t in (tasks or [])
        if isinstance(t, dict) and str(t.get("task_id") or t.get("schedule_id") or "").strip() and str(t.get("project_id") or "").strip()
    ]
    if not normalized:
        return {"ok": True, "upserted": 0, "created": 0, "updated": 0}
    post = http_post_fn or (lambda p, b: _core_post(p, b, core_url=core_url))
    return post("/api/potential-raise/archive/upsert", {"tasks": normalized})


def finalize_due_raise_tasks(
    *,
    now: datetime | None = None,
    token: str | None = None,
    core_url: str = DEFAULT_CORE_URL,
    limit: int = 60,
    api_get_fn: Callable[..., dict[str, Any]] = oe_api_get,
    http_get_fn: Callable[[str, dict[str, Any] | None], dict[str, Any]] | None = None,
    http_post_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Refresh 24h settled cost/GMV/ROI for tasks whose end time is >= 24 hours ago."""
    from .active_monitor import _build_task_materials, fetch_account_task_material_reports, fetch_account_task_reports

    cur = now or beijing_now()
    due_dt = cur - timedelta(hours=24)
    before_iso = due_dt.strftime("%Y-%m-%d %H:%M:%S")
    before_date = due_dt.strftime("%Y-%m-%d")

    get_fn = http_get_fn or (lambda p, q: _core_get(p, q, core_url=core_url))
    post_fn = http_post_fn or (lambda p, b: _core_post(p, b, core_url=core_url))

    pending_resp = get_fn(
        "/api/potential-raise/archive/pending-finalize",
        {"beforeIso": before_iso, "beforeDate": before_date, "limit": limit},
    )
    due_tasks = list(pending_resp.get("tasks") or [])
    if not due_tasks:
        return {"ok": True, "checked": 0, "finalized": 0, "warnings": []}

    eff_token = token or read_primary_access_token()
    today_txt = cur.strftime("%Y-%m-%d")
    grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for t in due_tasks:
        aid = str(t.get("advertiser_id") or "").strip()
        t_date = str(t.get("task_date") or "").strip() or before_date
        try:
            end_dt = min(cur.date(), datetime.strptime(t_date, "%Y-%m-%d").date() + timedelta(days=1))
            q_end = end_dt.strftime("%Y-%m-%d")
        except Exception:
            q_end = today_txt
        grouped.setdefault((aid, t_date, q_end), []).append(t)

    warnings: list[str] = []
    updates: list[dict[str, Any]] = []
    for (aid, q_start, q_end), items in grouped.items():
        task_reports: dict[tuple[str, str], dict[str, Any]] = {}
        mat_reports: dict[tuple[str, str], list[dict[str, Any]]] = {}
        if aid and eff_token:
            try:
                task_reports = fetch_account_task_reports(
                    aid, q_start, eff_token, end_date=q_end, api_get_fn=api_get_fn,
                )
            except Exception as exc:
                warnings.append(f"24h回刷账户 {aid}({q_start}~{q_end}) 报表失败: {exc}")
                continue
            try:
                mat_reports = fetch_account_task_material_reports(
                    aid, q_start, eff_token, end_date=q_end, api_get_fn=api_get_fn,
                )
            except Exception as exc:
                warnings.append(f"24h回刷账户 {aid}({q_start}~{q_end}) 素材明细降级: {exc}")

        for t in items:
            pid = str(t.get("project_id") or "").strip()
            tid = str(t.get("task_id") or "").strip()
            vs = str(t.get("verify_state") or "verified").strip().lower()
            if vs == "unverified":
                warnings.append(f"跳过待核验任务 {tid}（缺少任务元数据，不锁终版）")
                continue
            end_anchor = str(t.get("real_end_time") or t.get("plan_end_time") or "").strip()
            if not end_anchor and not str(t.get("start_time") or "").strip():
                warnings.append(f"跳过无起止时间任务 {tid}（不锁终版）")
                continue

            rep = task_reports.get((pid, tid))
            updated = dict(t)
            if rep is not None:
                sc = round(float(rep.get("stat_cost") or 0), 2)
                gmv = round(float(rep.get("billing_gmv_24h") or 0), 2)
                shows = int(rep.get("show_cnt") or 0)
                clicks = int(rep.get("click_cnt") or 0)
                budget = float(t.get("raise_budget") or 0)
                updated["stat_cost"] = sc
                updated["billing_gmv_24h"] = gmv
                updated["roi_24h"] = round((gmv / sc) if sc > 0 else 0.0, 2)
                updated["show_cnt"] = shows
                updated["click_cnt"] = clicks
                updated["ctr"] = round((clicks / shows) if shows > 0 else 0.0, 4)
                if budget > 0:
                    updated["budget_progress_pct"] = round(min(100.0, (sc / budget) * 100.0), 1)
                else:
                    updated["budget_progress_pct"] = 0.0
            else:
                # 区分：空报表 / 原已有消耗却未命中 -> 不可锁终版；仅同户报表非空且原消耗为0时确认为真实零值
                old_cost = float(t.get("stat_cost") or 0)
                if (not task_reports) or old_cost > 0 or (not aid) or (not eff_token):
                    warnings.append(f"24h回刷未命中任务 {tid}(户 {aid})，保留待回刷状态")
                    continue
                updated["stat_cost"] = 0.0
                updated["billing_gmv_24h"] = 0.0
                updated["roi_24h"] = 0.0
                updated["budget_progress_pct"] = 0.0

            raw_mats = mat_reports.get((pid, tid))
            if raw_mats:
                old_names = {
                    str(m.get("material_id") or ""): str(m.get("material_name") or "")
                    for m in (t.get("materials") or [])
                    if isinstance(m, dict) and m.get("material_id") and m.get("material_name")
                }
                updated["materials"] = _build_task_materials(raw_mats, list(old_names.keys()), old_names)[:20]
            updated["finalize_state"] = "finalized"
            updated["finalized_at"] = cur.isoformat()
            updates.append(normalize_task_for_archive(updated, now=cur, force_finalized=True))

    if not updates:
        return {"ok": len(warnings) == 0, "checked": len(due_tasks), "finalized": 0, "warnings": warnings}

    res = post_fn("/api/potential-raise/archive/upsert", {"tasks": updates})
    return {
        "ok": bool(res.get("ok", True)),
        "checked": len(due_tasks),
        "finalized": len(updates),
        "upserted": int(res.get("upserted") or len(updates)),
        "warnings": warnings,
    }


def backfill_archive_days(
    days: int = 7,
    *,
    now: datetime | None = None,
    token: str | None = None,
    core_url: str = DEFAULT_CORE_URL,
    query_range_fn: Callable[..., dict[str, Any]] | None = None,
    http_post_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Backfill past N days of raise tasks into :8890 SQLite archive (auto-finalizing >=2 days old)."""
    from .active_monitor import query_raise_tasks_range

    cur = now or beijing_now()
    eff_days = min(max(1, int(days or 7)), 31)
    q_fn = query_range_fn or query_raise_tasks_range
    eff_token = token or read_primary_access_token()

    archived_count = 0
    finalized_count = 0
    warnings: list[str] = []
    today_date = cur.date()

    for offset in range(eff_days - 1, -1, -1):
        d = today_date - timedelta(days=offset)
        d_txt = d.strftime("%Y-%m-%d")
        try:
            res = q_fn(d_txt, d_txt, now=cur, token=eff_token)
        except Exception as exc:
            warnings.append(f"{d_txt} 拉取异常: {exc}")
            continue
        for w in (res.get("warnings") or []):
            warnings.append(f"[{d_txt}] {w}")
        tasks = list(res.get("tasks") or [])
        if not tasks:
            continue
        is_settled = offset >= 2
        up_res = archive_tasks_to_core(
            tasks,
            core_url=core_url,
            now=cur,
            query_date=d_txt,
            force_finalized=is_settled,
            http_post_fn=http_post_fn,
        )
        cnt = int(up_res.get("upserted") or len(tasks))
        archived_count += cnt
        if is_settled:
            finalized_count += sum(
                1 for t in tasks
                if isinstance(t, dict)
                and str(t.get("verify_state") or "").lower() != "unverified"
                and (t.get("start_time") or t.get("real_end_time") or t.get("plan_end_time"))
            )

    return {
        "ok": True,
        "days": eff_days,
        "archived_count": archived_count,
        "finalized_count": finalized_count,
        "warnings": warnings[:20],
    }


def fetch_drama_history_profiles(
    *,
    days: int = 7,
    core_url: str = DEFAULT_CORE_URL,
    http_get_fn: Callable[[str, dict[str, Any] | None], dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Fetch per-drama 7-day raise profiles from :8890 (gracefully returns {} on core outage)."""
    try:
        get_fn = http_get_fn or (lambda p, q: _core_get(p, q, core_url=core_url, timeout=3.0))
        res = get_fn("/api/potential-raise/archive/stats", {"days": int(days or 7)})
        profiles = res.get("dramaProfiles")
        return profiles if isinstance(profiles, dict) else {}
    except Exception:
        return {}


def maybe_auto_finalize_and_sync(
    *,
    now: datetime | None = None,
    live_cfg: dict[str, Any] | None = None,
    token: str | None = None,
    core_url: str = DEFAULT_CORE_URL,
    state_path: Path = cfg.ARCHIVE_FINALIZE_STATE_PATH,
) -> dict[str, Any]:
    """Throttled background maintenance: finalize 24h-matured tasks and optionally sync Bitable."""
    cur = now or beijing_now()
    c = live_cfg or cfg.load_live_config()
    interval_min = max(15, int(c.get("archiveAutoFinalizeIntervalMin") or 60))
    if state_path.exists():
        try:
            prev = json.loads(state_path.read_text(encoding="utf-8"))
            last_at = datetime.fromisoformat(str(prev.get("last_run_at") or ""))
            if last_at.tzinfo is None:
                last_at = last_at.replace(tzinfo=cur.tzinfo)
            if (cur - last_at).total_seconds() < interval_min * 60:
                return {"ok": True, "skipped": True, "reason": "throttled"}
        except Exception:
            pass

    fin_res = finalize_due_raise_tasks(now=cur, token=token, core_url=core_url)
    bitable_res: dict[str, Any] | None = None
    if (
        c.get("bitableEnabled")
        and c.get("bitableAutoSync")
        and str(c.get("bitableAppToken") or "").strip()
        and str(c.get("bitableTableId") or "").strip()
    ):
        try:
            from . import bitable_sync
            bitable_res = bitable_sync.sync_archive_to_bitable(
                days=30,
                only_finalized=False,
                live_cfg=c,
                core_url=core_url,
            )
        except Exception as exc:
            bitable_res = {"ok": False, "error": str(exc)}

    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"last_run_at": cur.isoformat()}, ensure_ascii=False), encoding="utf-8")
        tmp.replace(state_path)
    except Exception:
        pass
    return {"ok": True, "skipped": False, "finalize": fin_res, "bitable": bitable_res}


def fetch_project_delete_quota_map(
    project_ids: list[str] | None = None,
    *,
    days: int = 7,
    core_url: str = DEFAULT_CORE_URL,
    get_fn: Callable[[str, dict[str, Any] | None], dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Query core SQLite for per-project 7-day delete quota & lock status (safe {} on error)."""
    try:
        fn = get_fn or (lambda p, q: _core_get(p, q, core_url=core_url, timeout=3.0))
        params: dict[str, Any] = {"days": max(1, int(days or 7))}
        clean_ids = sorted({str(x or "").strip() for x in (project_ids or []) if str(x or "").strip()})
        if clean_ids:
            params["projectIds"] = ",".join(clean_ids)
        resp = fn("/api/potential-raise/delete-quota", params)
        projs = resp.get("projects")
        return projs if isinstance(projs, dict) else {}
    except Exception:
        return {}


def record_project_delete_events(
    events: list[dict[str, Any]],
    *,
    core_url: str = DEFAULT_CORE_URL,
    post_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Record deleted in-flight raise task event(s) to core SQLite."""
    clean = [dict(ev) for ev in (events or []) if isinstance(ev, dict) and str(ev.get("project_id") or ev.get("projectId") or "").strip()]
    if not clean:
        return {"ok": True, "inserted": 0, "skipped": 0}
    try:
        fn = post_fn or (lambda p, b: _core_post(p, b, core_url=core_url, timeout=3.0))
        return fn("/api/potential-raise/delete-events", {"events": clean})
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def report_project_raise_lock(
    project_id: str,
    *,
    advertiser_id: str = "",
    drama_name: str = "",
    lock_reason: str = "",
    reported_delete_count: int = DELETE_QUOTA_LIMIT,
    locked_at: str = "",
    core_url: str = DEFAULT_CORE_URL,
    post_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Persist platform 7-day delete-limit lock on a project into core SQLite."""
    pid = str(project_id or "").strip()
    if not pid:
        return {"ok": False, "error": "missing project_id"}
    try:
        fn = post_fn or (lambda p, b: _core_post(p, b, core_url=core_url, timeout=3.0))
        payload: dict[str, Any] = {
            "action": "lock",
            "projectId": pid,
            "advertiserId": str(advertiser_id or "").strip(),
            "dramaName": str(drama_name or "").strip(),
            "lockReason": str(lock_reason or "").strip(),
            "reportedDeleteCount": max(DELETE_QUOTA_LIMIT, int(reported_delete_count or DELETE_QUOTA_LIMIT)),
        }
        if locked_at:
            payload["lockedAt"] = str(locked_at)
        return fn("/api/potential-raise/project-lock", payload)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def clear_project_raise_lock(
    project_id: str,
    *,
    core_url: str = DEFAULT_CORE_URL,
    post_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Clear project delete-limit lock after a real create succeeds."""
    pid = str(project_id or "").strip()
    if not pid:
        return {"ok": False, "error": "missing project_id"}
    try:
        fn = post_fn or (lambda p, b: _core_post(p, b, core_url=core_url, timeout=3.0))
        return fn("/api/potential-raise/project-lock", {"action": "clear", "projectId": pid})
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def backfill_delete_quota_from_history(
    history_path: Path = cfg.HISTORY_LOG_PATH,
    *,
    days: int = 7,
    now: datetime | None = None,
    core_url: str = DEFAULT_CORE_URL,
    post_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Backfill recent N-day stop_existing_tasks deletions and 40000 lock errors from batch_history.jsonl."""
    cur = now or beijing_now()
    cutoff = cur - timedelta(days=max(1, int(days or 7)))
    if not history_path.exists():
        return {"ok": True, "events_found": 0, "locks_found": 0, "inserted": 0}

    events: list[dict[str, Any]] = []
    locks: dict[str, dict[str, Any]] = {}
    for raw in history_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = raw.strip()
        if not s:
            continue
        try:
            row = json.loads(s)
        except Exception:
            continue
        at_str = str(row.get("at") or "").strip()
        if not at_str:
            continue
        try:
            at_dt = datetime.fromisoformat(at_str)
            if at_dt.tzinfo is None and cur.tzinfo is not None:
                at_dt = at_dt.replace(tzinfo=cur.tzinfo)
            if at_dt < cutoff:
                continue
        except Exception:
            continue
        drama = str(row.get("drama_name") or "").strip()
        source = str(row.get("source") or "").strip()
        for item in (row.get("results") or []):
            if not isinstance(item, dict):
                continue
            pid = str(item.get("project_id") or "").strip()
            aid = str(item.get("advertiser_id") or "").strip()
            if not pid:
                continue
            err = str(item.get("error") or "")
            if is_raise_delete_limit_lock_error(err):
                prev = locks.get(pid)
                if not prev or at_str > prev["locked_at"]:
                    locks[pid] = {
                        "project_id": pid,
                        "advertiser_id": aid,
                        "drama_name": drama,
                        "lock_reason": err,
                        "locked_at": at_str,
                    }
            if item.get("stopped_old_tasks") is True:
                events.append({
                    "project_id": pid,
                    "advertiser_id": aid,
                    "schedule_id": f"hist_stop:{pid}:{at_str[:19]}",
                    "drama_name": drama,
                    "source": source or "history_backfill",
                    "channel": "legacy",
                    "reason": "历史停旧开新记录回填",
                    "deleted_at": at_str,
                })

    ev_res = record_project_delete_events(events, core_url=core_url, post_fn=post_fn) if events else {"ok": True, "inserted": 0, "skipped": 0}
    lock_results: list[dict[str, Any]] = []
    for lk in locks.values():
        lock_results.append(report_project_raise_lock(
            lk["project_id"],
            advertiser_id=lk["advertiser_id"],
            drama_name=lk["drama_name"],
            lock_reason=lk["lock_reason"],
            locked_at=lk["locked_at"],
            core_url=core_url,
            post_fn=post_fn,
        ))
    return {
        "ok": True,
        "events_found": len(events),
        "locks_found": len(locks),
        "inserted": int(ev_res.get("inserted") or 0),
        "skipped": int(ev_res.get("skipped") or 0),
        "locked_project_ids": sorted(locks.keys()),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Potential raise SQLite archive & 24h finalization CLI")
    parser.add_argument("--finalize", action="store_true", help="Finalize tasks ended >= 24h ago")
    parser.add_argument("--backfill-days", type=int, default=0, help="Backfill past N days into SQLite archive")
    parser.add_argument("--backfill-delete-quota", action="store_true", help="Backfill 7d delete events and 40000 locks from batch_history")
    parser.add_argument("--stats", action="store_true", help="Query aggregated stats from core")
    parser.add_argument("--days", type=int, default=7)
    args = parser.parse_args()

    if args.backfill_delete_quota:
        res = backfill_delete_quota_from_history(days=args.days)
    elif args.backfill_days > 0:
        res = backfill_archive_days(args.backfill_days)
    elif args.finalize:
        res = finalize_due_raise_tasks()
    elif args.stats:
        res = _core_get("/api/potential-raise/archive/stats", {"days": args.days})
    else:
        res = {"ok": False, "error": "请指定 --finalize、--backfill-days N、--backfill-delete-quota 或 --stats"}
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok", True) else 1


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    raise SystemExit(main())
