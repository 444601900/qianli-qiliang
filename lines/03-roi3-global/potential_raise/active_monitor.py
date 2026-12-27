#!/usr/bin/env python3
"""Real-time task-isolated monitor for active material raise tasks (UNI_PROJECT_DATA + nodj)."""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from . import config as cfg
from .collector import _is_video_material_mode, beijing_now, extract_drama_name, oe_api_get, read_primary_access_token
from .matcher import (
    TERMINAL_TASK_STATUSES,
    fetch_project_raise_tasks_official,
    get_cached_nodj_headers,
    is_auth_error,
    is_excluded_subject,
    normalize_official_raise_task_row,
)

_RATE_LOCK = threading.Lock()
_LAST_REQ_AT = 0.0

META_REFRESH_ACTIVE_INTERVAL_SEC = 600
META_END_BUFFER_SEC = 300
META_REFRESH_IDLE_INTERVAL_SEC = 1800
TASK_META_MIN_INTERVAL_SEC = 0.35
RANGE_HISTORY_CACHE_TTL_SEC = 1800
RANGE_INCLUDE_TODAY_CACHE_TTL_SEC = 300
RANGE_PARTIAL_CACHE_TTL_SEC = 60
RANGE_MAX_DAYS = 31


def _is_partial_range_payload(payload: Any) -> bool:
    """Detect whether a cached range payload is incomplete (e.g. truncated by 40110 rate limits)."""
    if not isinstance(payload, dict):
        return False
    if payload.get("partial"):
        return True
    if _to_int(payload.get("failed_accounts")) > 0 or _to_int(payload.get("rate_limited_accounts")) > 0:
        return True
    warns = payload.get("warnings")
    if isinstance(warns, list):
        for w in warns:
            txt = str(w or "")
            if any(tok in txt for tok in ("40100", "40110", "40130", "频控", "限流", "区间任务报表异常")):
                return True
    return False

_TASK_METRICS = [
    "all_stat_cost_trend",
    "all_show_cnt_trend",
    "all_click_cnt_trend",
    "all_billing_gmv_24h_trend",
]


def _rate_limit_wait(interval_sec: float) -> None:
    global _LAST_REQ_AT
    with _RATE_LOCK:
        now_t = time.monotonic()
        gap = now_t - _LAST_REQ_AT
        if gap < interval_sec:
            time.sleep(interval_sec - gap)
        _LAST_REQ_AT = time.monotonic()


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _read_json_safe(path: Path, fallback: Any = None) -> Any:
    if not path.exists():
        return fallback
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return fallback


def _to_float(val: Any) -> float:
    try:
        return float(val or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _to_int(val: Any) -> int:
    try:
        return int(float(val or 0))
    except (TypeError, ValueError):
        return 0


def _parse_dt(text: Any, tzinfo: Any) -> datetime | None:
    s = str(text or "").strip()
    if not s:
        return None
    for candidate in (s, s.replace(" ", "T")):
        try:
            dt = datetime.fromisoformat(candidate)
            if dt.tzinfo is None and tzinfo is not None:
                dt = dt.replace(tzinfo=tzinfo)
            return dt
        except Exception:
            continue
    return None


def _is_row_active(status_first: str, plan_end_time: str, real_end_time: str, now: datetime) -> bool:
    st = str(status_first or "").strip().upper()
    if real_end_time:
        return False
    if st in TERMINAL_TASK_STATUSES or st in {"STOP", "STOPPED"}:
        return False
    if st and st not in {"ADJUSTING", "ACTIVE", "RUNNING", "CREATING"}:
        return False
    end_dt = _parse_dt(plan_end_time, now.tzinfo)
    if end_dt is not None and end_dt <= now:
        return False
    return True


def _status_label(status_first: str, is_active: bool, raw_label: str = "") -> str:
    if raw_label:
        return raw_label
    st = str(status_first or "").strip().upper()
    if is_active:
        return "调控中"
    if st == "STOP":
        return "已手动关停"
    if st in {"FINISH", "FINISHED"}:
        return "已完成"
    if st == "DELETED":
        return "已删除"
    if st in {"TERMINAL", "TERMINATED"}:
        return "已终止"
    if st in {"FAILED"}:
        return "已失败"
    return status_first or "已结束"


def _load_mon_module() -> Any:
    space_dir = str(cfg.REPO_ROOT / "lines" / "03-roi3-global")
    if space_dir not in sys.path:
        sys.path.insert(0, space_dir)
    import oe_global_monitor as mon
    return mon


def fetch_owner_enabled_projects_nodj(
    nodj_headers: dict[str, str],
    date_text: str,
    *,
    end_date: str | None = None,
    enabled_only: bool = True,
    max_pages: int = 10,
    owner_keyword: str = cfg.OWNER_NOTE_KEYWORD,
    nodj_post_fn: Callable[[str, dict[str, Any], dict[str, str]], dict[str, Any]] | None = None,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Fetch owner's ROI3 projects via nodj pageProject (fast, stops early on zero-cost tail when enabled_only=False)."""
    eff_post = nodj_post_fn
    if eff_post is None:
        mon = _load_mon_module()
        eff_post = lambda p, b, h: mon.internal_post(p, b, h, attempts=1)

    project_map: dict[str, dict[str, Any]] = {}
    advertiser_ids: list[str] = []
    seen_aids: set[str] = set()
    eff_end = end_date or date_text

    for page in range(1, max(1, int(max_pages)) + 1):
        body: dict[str, Any] = {
            "page": page,
            "pageSize": 100,
            "putBeginDate": date_text,
            "putEndDate": eff_end,
        }
        if enabled_only:
            body["statusFirst"] = ["PROJECT_STATUS_ENABLE"]
        resp = eff_post(
            "/api/statistics/oe/roi3/project/manager/pageProject",
            body,
            nodj_headers,
        )
        data = resp.get("data") or {}
        rows = data.get("list") or data.get("records") or []
        pos_cost = 0
        for item in rows:
            p_cost = round(_to_float(item.get("allStatCostTrend")), 2)
            if p_cost > 0:
                pos_cost += 1
            pid = str(item.get("projectId") or item.get("project_id") or "").strip()
            aid = str(item.get("advertiserId") or item.get("advertiser_id") or "").strip()
            if not pid or not aid:
                continue
            comp = str(item.get("company") or item.get("companyName") or "").strip()
            if is_excluded_subject(comp):
                continue
            pname = str(item.get("name") or item.get("projectName") or "")
            put_name = str(item.get("putAccountName") or item.get("advertiserRemark") or "")
            aname = str(item.get("advertiserName") or "")
            if owner_keyword and not any(owner_keyword in s for s in (pname, put_name, aname) if s):
                continue
            origin_name = str(item.get("originName") or item.get("videoName") or "").strip()
            drama_name = origin_name or extract_drama_name("", project_name=pname)
            p_gmv = round(_to_float(item.get("allGmvTrend")), 2)
            p_roi_raw = _to_float(item.get("allRoiTrend"))
            p_roi = round(p_roi_raw if p_roi_raw > 0 else ((p_gmv / p_cost) if p_cost > 0 else 0.0), 2)
            project_map[pid] = {
                "project_id": pid,
                "project_name": pname or pid,
                "drama_name": drama_name or "未知剧目",
                "aweme_name": str(item.get("awemeName") or item.get("aweme_name") or "").strip(),
                "advertiser_id": aid,
                "advertiser_name": aname or aid,
                "company": comp,
                "project_cost_today": p_cost,
                "project_gmv_today": p_gmv,
                "project_roi_today": p_roi,
            }
            if aid not in seen_aids:
                seen_aids.add(aid)
                advertiser_ids.append(aid)
        if not rows or len(rows) < 100:
            break
        if (not enabled_only) and pos_cost == 0:
            break

    return project_map, advertiser_ids


def fetch_account_task_reports(
    advertiser_id: str,
    date_text: str,
    token: str,
    *,
    end_date: str | None = None,
    max_pages: int = 5,
    api_get_fn: Callable[..., dict[str, Any]] = oe_api_get,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Query UNI_PROJECT_DATA grouped by (cdp_project_id, material_adjustment_id)."""
    out: dict[tuple[str, str], dict[str, Any]] = {}
    eff_end = end_date or date_text
    for page in range(1, max(1, int(max_pages)) + 1):
        _rate_limit_wait(cfg.API_MIN_INTERVAL_SEC)
        payload = api_get_fn(
            "/open_api/v3.0/report/custom/get/",
            {
                "advertiser_id": str(advertiser_id),
                "data_topic": "UNI_PROJECT_DATA",
                "dimensions": json.dumps(["cdp_project_id", "material_adjustment_id", "material_adjustment_name"]),
                "metrics": json.dumps(_TASK_METRICS),
                "filters": json.dumps([]),
                "order_by": json.dumps([{"field": "all_stat_cost_trend", "type": "DESC"}]),
                "start_time": date_text,
                "end_time": eff_end,
                "page": page,
                "page_size": 100,
            },
            token,
        )
        if int(payload.get("code") or 0) != 0:
            raise RuntimeError(f"UNI_PROJECT_DATA({advertiser_id}) code={payload.get('code')}: {payload.get('message')}")
        data = payload.get("data") or {}
        rows = data.get("rows") or []
        for row in rows:
            dims = row.get("dimensions") or {}
            mets = row.get("metrics") or {}
            pid = str(dims.get("cdp_project_id") or "").strip()
            tid = str(dims.get("material_adjustment_id") or "").strip()
            if not pid or not tid or tid in {"-", "0", "None"}:
                continue
            cost = _to_float(mets.get("all_stat_cost_trend"))
            gmv = _to_float(mets.get("all_billing_gmv_24h_trend"))
            shows = _to_int(mets.get("all_show_cnt_trend"))
            clicks = _to_int(mets.get("all_click_cnt_trend"))
            out[(pid, tid)] = {
                "project_id": pid,
                "task_id": tid,
                "task_name": str(dims.get("material_adjustment_name") or "").strip(),
                "advertiser_id": str(advertiser_id),
                "stat_cost": round(cost, 2),
                "billing_gmv_24h": round(gmv, 2),
                "roi_24h": round((gmv / cost) if cost > 0 else 0.0, 2),
                "show_cnt": shows,
                "click_cnt": clicks,
                "ctr": round((clicks / shows) if shows > 0 else 0.0, 4),
            }
        page_info = data.get("page_info") or {}
        total_page = int(page_info.get("total_page") or 1)
        if not rows or page >= total_page:
            break
    return out


def fetch_account_task_material_reports(
    advertiser_id: str,
    date_text: str,
    token: str,
    *,
    end_date: str | None = None,
    max_pages: int = 5,
    api_get_fn: Callable[..., dict[str, Any]] = oe_api_get,
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Query UNI_PROJECT_MATERIAL_DATA grouped by task+material; degrades if material_name conflicts."""
    dim_sets = [
        ["cdp_project_id", "material_adjustment_id", "material_id", "ad_platform_material_name", "image_mode"],
        ["cdp_project_id", "material_adjustment_id", "material_id", "image_mode"],
        ["cdp_project_id", "material_adjustment_id", "material_id"],
    ]
    out: dict[tuple[str, str], list[dict[str, Any]]] = {}
    eff_end = end_date or date_text

    for idx, dims_list in enumerate(dim_sets):
        out.clear()
        conflict_retry = False
        has_name_dim = "ad_platform_material_name" in dims_list
        has_mode_dim = "image_mode" in dims_list
        for page in range(1, max(1, int(max_pages)) + 1):
            _rate_limit_wait(cfg.API_MIN_INTERVAL_SEC)
            payload = api_get_fn(
                "/open_api/v3.0/report/custom/get/",
                {
                    "advertiser_id": str(advertiser_id),
                    "data_topic": "UNI_PROJECT_MATERIAL_DATA",
                    "dimensions": json.dumps(dims_list),
                    "metrics": json.dumps(_TASK_METRICS),
                    "filters": json.dumps([]),
                    "order_by": json.dumps([{"field": "all_stat_cost_trend", "type": "DESC"}]),
                    "start_time": date_text,
                    "end_time": eff_end,
                    "page": page,
                    "page_size": 100,
                },
                token,
            )
            code = int(payload.get("code") or 0)
            msg = str(payload.get("message") or "")
            if code == 40000 and idx < (len(dim_sets) - 1) and any(tok in msg for tok in ("冲突", "ad_platform_material_name", "image_mode")):
                conflict_retry = True
                break
            if code != 0:
                raise RuntimeError(f"UNI_PROJECT_MATERIAL_DATA({advertiser_id}) code={code}: {msg}")
            data = payload.get("data") or {}
            rows = data.get("rows") or []
            for row in rows:
                dims = row.get("dimensions") or {}
                mets = row.get("metrics") or {}
                pid = str(dims.get("cdp_project_id") or "").strip()
                tid = str(dims.get("material_adjustment_id") or "").strip()
                mid = str(dims.get("material_id") or "").strip()
                if not pid or not tid or not mid or tid in {"-", "0"}:
                    continue
                raw_mode = dims.get("image_mode")
                if has_mode_dim and not _is_video_material_mode(raw_mode):
                    continue
                mname = str(dims.get("ad_platform_material_name") or "").strip()
                if has_name_dim and mname == "-" and not str(raw_mode or "").strip():
                    continue
                cost = _to_float(mets.get("all_stat_cost_trend"))
                gmv = _to_float(mets.get("all_billing_gmv_24h_trend"))
                shows = _to_int(mets.get("all_show_cnt_trend"))
                clicks = _to_int(mets.get("all_click_cnt_trend"))
                out.setdefault((pid, tid), []).append({
                    "material_id": mid,
                    "material_name": "" if mname == "-" else mname,
                    "stat_cost": round(cost, 2),
                    "billing_gmv_24h": round(gmv, 2),
                    "roi_24h": round((gmv / cost) if cost > 0 else 0.0, 2),
                    "show_cnt": shows,
                    "click_cnt": clicks,
                })
            page_info = data.get("page_info") or {}
            total_page = int(page_info.get("total_page") or 1)
            if not rows or page >= total_page:
                break
        if not conflict_retry:
            break

    return out


def _pick_rate(
    cur_cost: float,
    base_cost: float | None,
    elapsed_minutes: float,
    is_active: bool,
) -> tuple[float, str]:
    if base_cost is not None:
        return round(max(0.0, cur_cost - base_cost) * cfg.SNAPSHOT_MULTIPLIER, 2), "30m_x2"
    if elapsed_minutes >= 5.0 and cur_cost > 0:
        return round(cur_cost / (elapsed_minutes / 60.0), 2), "avg"
    if not is_active and elapsed_minutes > 0 and cur_cost > 0:
        return round(cur_cost / max(elapsed_minutes / 60.0, 0.1), 2), "avg"
    return 0.0, "warming"


def compute_cost_rate_with_snapshots(
    task_rows: list[dict[str, Any]],
    *,
    snapshots_path: Path = cfg.ACTIVE_RAISE_SNAPSHOTS_PATH,
    now: datetime | None = None,
    save: bool = True,
) -> list[dict[str, Any]]:
    """Compute estimated_hourly_cost (30m*2 -> avg -> warming) for tasks and their materials."""
    cur = now or beijing_now()
    cur_ts = cur.timestamp()
    date_text = cur.strftime("%Y-%m-%d")

    raw = _read_json_safe(snapshots_path, {})
    if not isinstance(raw, dict) or raw.get("date") != date_text:
        snaps: list[dict[str, Any]] = []
    else:
        snaps = [
            s for s in (raw.get("snapshots") or [])
            if isinstance(s, dict) and (cur_ts - float(s.get("ts") or 0)) <= cfg.SNAPSHOT_RETENTION_SECONDS
        ]

    # Pick snapshot closest to 1800s ago within [1500s, 2400s]
    base_snap: dict[str, Any] | None = None
    best_diff = 10**9
    for s in snaps:
        age = cur_ts - float(s.get("ts") or 0)
        if cfg.SNAPSHOT_MIN_AGE_SECONDS <= age <= cfg.SNAPSHOT_MAX_AGE_SECONDS:
            diff = abs(age - cfg.SNAPSHOT_WINDOW_SECONDS)
            if diff < best_diff:
                best_diff = diff
                base_snap = s

    base_task_cost = (base_snap or {}).get("task_cost") or {}
    base_mat_cost = (base_snap or {}).get("task_mat_cost") or {}

    cur_task_cost: dict[str, float] = {}
    cur_mat_cost: dict[str, float] = {}

    for t in task_rows:
        tid = str(t.get("task_id") or "")
        cost = _to_float(t.get("stat_cost"))
        elapsed_min = _to_float(t.get("elapsed_minutes"))
        is_act = bool(t.get("is_active"))
        if tid:
            cur_task_cost[tid] = cost
        base_t = _to_float(base_task_cost[tid]) if (tid and tid in base_task_cost) else None
        t_rate, t_mode = _pick_rate(cost, base_t, elapsed_min, is_act)
        t["estimated_hourly_cost"] = t_rate
        t["rate_mode"] = t_mode

        for m in (t.get("materials") or []):
            mid = str(m.get("material_id") or "")
            m_cost = _to_float(m.get("stat_cost"))
            m_key = f"{tid}|{mid}" if tid and mid else ""
            if m_key:
                cur_mat_cost[m_key] = m_cost
            base_m = _to_float(base_mat_cost[m_key]) if (m_key and m_key in base_mat_cost) else None
            m_rate, m_mode = _pick_rate(m_cost, base_m, elapsed_min, is_act)
            m["estimated_hourly_cost"] = m_rate
            m["rate_mode"] = m_mode

    if save:
        snaps.append({"ts": int(cur_ts), "task_cost": cur_task_cost, "task_mat_cost": cur_mat_cost})
        _atomic_write_json(snapshots_path, {"date": date_text, "snapshots": snaps[-60:]})

    return task_rows


def _load_today_history_context(
    date_text: str,
    history_path: Path = cfg.HISTORY_LOG_PATH,
    latest_path: Path = cfg.LATEST_REPORT_PATH,
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Return (history_by_pid, material_name_map) from today's batch_history and latest.json."""
    history_by_pid: dict[str, dict[str, Any]] = {}
    mat_names: dict[str, str] = {}

    latest = _read_json_safe(latest_path, {})
    if isinstance(latest, dict):
        for pm in (latest.get("potential_materials") or []):
            mid = str(pm.get("material_id") or "").strip()
            mname = str(pm.get("material_name") or "").strip()
            if mid and mname and mname != "-":
                mat_names[mid] = mname
        for b in (latest.get("drama_bundles") or []):
            for pm in (b.get("potential_materials") or []):
                mid = str(pm.get("material_id") or "").strip()
                mname = str(pm.get("material_name") or "").strip()
                if mid and mname and mname != "-":
                    mat_names.setdefault(mid, mname)
            for t in (b.get("targets") or []):
                for mm in (t.get("materials") or []):
                    mid = str(mm.get("material_id") or "").strip()
                    mname = str(mm.get("material_name") or "").strip()
                    if mid and mname and mname != "-":
                        mat_names.setdefault(mid, mname)

    if history_path.exists():
        try:
            for line in history_path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                rec = json.loads(line)
                at_txt = str(rec.get("at") or "")
                if not at_txt.startswith(date_text):
                    continue
                ro = rec.get("raise_options") or {}
                drama = str(rec.get("drama_name") or "").strip()
                for item in (rec.get("results") or []):
                    if str(item.get("status") or "") not in ("ok", "retried_ok", "created"):
                        continue
                    pid = str(item.get("project_id") or "").strip()
                    if not pid:
                        continue
                    for mm in (item.get("materials") or []):
                        if isinstance(mm, dict):
                            mid = str(mm.get("material_id") or "").strip()
                            mname = str(mm.get("material_name") or "").strip()
                            if mid and mname:
                                mat_names.setdefault(mid, mname)
                    history_by_pid[pid] = {
                        "project_id": pid,
                        "project_name": str(item.get("project_name") or pid),
                        "advertiser_id": str(item.get("advertiser_id") or ""),
                        "drama_name": drama or extract_drama_name("", project_name=str(item.get("project_name") or "")),
                        "task_id": str(item.get("task_id") or ""),
                        "material_ids": [str(x) for x in (item.get("material_ids") or []) if x],
                        "raise_options": ro,
                        "at": at_txt,
                    }
        except Exception:
            pass

    return history_by_pid, mat_names


def _extract_aweme_from_project_name(project_name: str) -> str:
    s = str(project_name or "")
    try:
        for kw in (cfg.load_live_config().get("awemePresets") or []):
            k = str(kw or "").strip()
            if k and k in s:
                return k
    except Exception:
        pass
    for kw in ("__RC7_LOCAL_0__", "__RC7_LOCAL_1__", "__RC7_LOCAL_2__", "__RC7_LOCAL_3__", "__RC7_LOCAL_4__"):
        if kw in s:
            return kw
    return ""


def _is_rate_limit_error(err: Any) -> bool:
    txt = str(err or "")
    return any(tok in txt for tok in ("40100", "40110", "40130", "频控", "限流"))


def _need_fetch_project_tasks(
    pid: str,
    prev_tasks: list[dict[str, Any]],
    rep_tids: set[str],
    rep_cost_by_tid: dict[str, float],
    hist_rec: dict[str, Any] | None,
    cur: datetime,
    *,
    force_meta_refresh: bool = False,
) -> tuple[bool, str]:
    if force_meta_refresh:
        return True, "forced"
    if not prev_tasks:
        return True, "no_cache"

    prev_tids = {str(pt.get("task_id") or "").strip() for pt in prev_tasks if str(pt.get("task_id") or "").strip()}
    if rep_tids - prev_tids:
        return True, "new_report_task"

    sync_dts = [
        dt for dt in (_parse_dt(pt.get("meta_synced_at"), cur.tzinfo) for pt in prev_tasks)
        if dt is not None
    ]
    last_sync_dt = max(sync_dts) if sync_dts else None

    if hist_rec:
        hist_tid = str(hist_rec.get("task_id") or "").strip()
        if hist_tid and hist_tid not in prev_tids:
            return True, "new_history_task"
        hist_dt = _parse_dt(hist_rec.get("at"), cur.tzinfo)
        if hist_dt is not None and (last_sync_dt is None or hist_dt > last_sync_dt):
            return True, "history_newer_than_sync"

    active_prev = [pt for pt in prev_tasks if pt.get("is_active")]
    if active_prev:
        for pt in active_prev:
            plan_dt = _parse_dt(pt.get("plan_end_time"), cur.tzinfo)
            if plan_dt is not None and (plan_dt - cur).total_seconds() <= META_END_BUFFER_SEC:
                return True, "near_plan_end"
            budget = _to_float(pt.get("raise_budget"))
            tid = str(pt.get("task_id") or "").strip()
            cur_cost = rep_cost_by_tid.get(tid, _to_float(pt.get("stat_cost")))
            if budget > 0 and cur_cost >= budget * 0.95:
                return True, "near_budget_cap"
        if last_sync_dt is None or (cur - last_sync_dt).total_seconds() >= META_REFRESH_ACTIVE_INTERVAL_SEC:
            return True, "active_ttl_expired"
        return False, "cache_active_fresh"

    if last_sync_dt is None or (cur - last_sync_dt).total_seconds() >= META_REFRESH_IDLE_INTERVAL_SEC:
        return True, "idle_ttl_expired"
    return False, "cache_idle_fresh"


def _build_task_materials(
    raw_mats: list[dict[str, Any]],
    specified_ids: list[str],
    mat_names: dict[str, str],
) -> list[dict[str, Any]]:
    by_mid: dict[str, dict[str, Any]] = {}
    for rm in raw_mats:
        mid = str(rm.get("material_id") or "").strip()
        if not mid:
            continue
        name = str(rm.get("material_name") or "").strip() or mat_names.get(mid, "")
        by_mid[mid] = {
            "material_id": mid,
            "material_name": name or mid,
            "stat_cost": round(_to_float(rm.get("stat_cost")), 2),
            "billing_gmv_24h": round(_to_float(rm.get("billing_gmv_24h")), 2),
            "roi_24h": round(_to_float(rm.get("roi_24h")), 2),
            "show_cnt": _to_int(rm.get("show_cnt")),
            "click_cnt": _to_int(rm.get("click_cnt")),
        }
    for sid in specified_ids:
        mid = str(sid or "").strip()
        if mid and mid not in by_mid:
            by_mid[mid] = {
                "material_id": mid,
                "material_name": mat_names.get(mid, mid),
                "stat_cost": 0.0,
                "billing_gmv_24h": 0.0,
                "roi_24h": 0.0,
                "show_cnt": 0,
                "click_cnt": 0,
            }
    mats = list(by_mid.values())
    mats.sort(key=lambda x: (-_to_float(x.get("stat_cost")), -_to_float(x.get("billing_gmv_24h")), str(x.get("material_id") or "")))
    return mats


def _collect_test_tier_task_ids(
    history_path: Path = cfg.HISTORY_LOG_PATH,
    pending_path: Path = cfg.PENDING_BATCHES_PATH,
    overrides_path: Path | None = None,
) -> set[str]:
    """Collect schedule/task IDs explicitly created with the test-tier switch enabled plus card overrides."""
    out: set[str] = set()

    def _absorb(rec: Any) -> None:
        if not isinstance(rec, dict):
            return
        ro = rec.get("raise_options") if isinstance(rec.get("raise_options"), dict) else {}
        mm = rec.get("manual_meta") if isinstance(rec.get("manual_meta"), dict) else {}
        is_tt = bool(
            rec.get("is_test_tier")
            or rec.get("isTestTier")
            or ro.get("is_test_tier")
            or ro.get("isTestTier")
            or mm.get("is_test_tier")
            or mm.get("isTestTier")
        )
        if not is_tt:
            return
        for item in (rec.get("results") or []):
            if not isinstance(item, dict):
                continue
            if not (item.get("ok") or str(item.get("status") or "") in ("ok", "retried_ok", "created")):
                continue
            tid = str(item.get("schedule_id") or item.get("task_id") or "").strip()
            if tid:
                out.add(tid)

    if history_path and history_path.exists():
        try:
            for line in history_path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    _absorb(json.loads(line))
                except Exception:
                    continue
        except Exception:
            pass

    if pending_path and pending_path.exists():
        try:
            pdata = _read_json_safe(pending_path, {})
            if isinstance(pdata, dict):
                for entry in (pdata.get("batches") or {}).values():
                    _absorb(entry)
        except Exception:
            pass

    eff_overrides = overrides_path or (history_path.parent / "test_tier_tasks.json")
    if eff_overrides and eff_overrides.exists():
        try:
            odata = _read_json_safe(eff_overrides, {})
            if isinstance(odata, dict):
                for tid in (odata.get("included") or []):
                    s = str(tid or "").strip()
                    if s:
                        out.add(s)
                for tid in (odata.get("excluded") or []):
                    s = str(tid or "").strip()
                    if s:
                        out.discard(s)
        except Exception:
            pass

    return out


def _resolve_end_notify_receiver(live_cfg: dict[str, Any] | None = None) -> tuple[str, str, str]:
    """Resolve (chat_key, receive_id, receive_id_type) for raise-task-ended Feishu cards (no hardcoded ID)."""
    c = live_cfg or cfg.load_live_config()
    custom_id = str(c.get("endNotifyReceiveId") or "").strip()
    if custom_id:
        if custom_id.startswith("oc_"):
            return ("roi3RaiseCard", custom_id, "chat_id")
        if custom_id.startswith("ou_"):
            return ("dm", custom_id, "open_id")
        return ("dm", custom_id, "union_id")

    target = str(c.get("endNotifyTarget") or "card_group").strip().lower()
    if target == "dm":
        notify_json = _read_json_safe(cfg.FEISHU_NOTIFY_JSON_PATH, {})
        if isinstance(notify_json, dict):
            dm_id = str(notify_json.get("defaultDmReceiver") or "").strip()
            if dm_id:
                if dm_id.startswith("oc_"):
                    return ("roi3RaiseCard", dm_id, "chat_id")
                if dm_id.startswith("ou_"):
                    return ("dm", dm_id, "open_id")
                return ("dm", dm_id, "union_id")

    receive_id = str(c.get("cardReceiveId") or cfg.DEFAULTS.get("cardReceiveId") or "").strip()
    rid_type = str(c.get("cardReceiveIdType") or cfg.DEFAULTS.get("cardReceiveIdType") or "chat_id").strip()
    chat_key = "roi3RaiseCard" if rid_type == "chat_id" else "dm"
    return (chat_key, receive_id, rid_type)


def register_ended_task_relaunch_batch(
    task: dict[str, Any],
    live_cfg: dict[str, Any] | None = None,
    *,
    now: datetime | None = None,
    pending_path: Path = cfg.PENDING_BATCHES_PATH,
    expire_hours: int = 24,
) -> tuple[str, datetime | None]:
    """Register a pending_batches ticket for one-click same-project same-material relaunch."""
    c = live_cfg or cfg.load_live_config()
    cur = now or beijing_now()
    pid = str(task.get("project_id") or "").strip()
    tid = str(task.get("task_id") or "").strip()
    if not pid:
        return "", None

    raw_mats = [m for m in (task.get("materials") or []) if isinstance(m, dict)]
    raw_mats.sort(key=lambda m: _to_float(m.get("stat_cost")), reverse=True)
    seen_mids: set[str] = set()
    mats: list[dict[str, Any]] = []
    for m in raw_mats:
        mid = str(m.get("material_id") or "").strip()
        if not mid or mid in seen_mids:
            continue
        seen_mids.add(mid)
        mats.append({
            "material_id": mid,
            "material_name": str(m.get("material_name") or "").strip(),
            "org_score_today": _to_float(m.get("stat_cost") or m.get("org_score_today")),
        })
    if not mats:
        return "", None

    sw = "ON" if str(task.get("adjust_material_switch") or "OFF").strip().upper() == "ON" else "OFF"
    raw_budget = _to_float(task.get("raise_budget"))
    raw_hours = _to_float(task.get("adjust_duration"))
    if sw == "ON":
        budget = raw_budget if raw_budget > 0 else _to_float(c.get("exploreRaiseBudget") or cfg.EXPLORE_RAISE_BUDGET)
        hours = raw_hours if raw_hours > 0 else _to_float(c.get("exploreRaiseHours") or cfg.EXPLORE_RAISE_HOURS)
        if hours < 3.0:
            hours = 3.0
    else:
        budget = raw_budget if raw_budget > 0 else _to_float(c.get("raiseBudget") or cfg.RAISE_BUDGET)
        hours = raw_hours if raw_hours > 0 else _to_float(c.get("raiseHours") or cfg.RAISE_HOURS)

    is_test_tier = bool(task.get("is_test_tier"))
    drama = str(task.get("drama_name") or "未知剧目").strip() or "未知剧目"
    orig_ro = {
        "adjust_material_switch": sw,
        "budget": budget,
        "hours": hours,
        "intensity_label": "放量探索：开启" if sw == "ON" else "放量探索：关闭",
        "existing_task_policy": "keep_and_coexist",
        "stop_existing_tasks": False,
        "is_test_tier": is_test_tier,
    }
    target = {
        "project_id": pid,
        "project_name": str(task.get("project_name") or pid),
        "advertiser_id": str(task.get("advertiser_id") or "").strip(),
        "aweme_name": str(task.get("aweme_name") or "").strip(),
        "company": str(task.get("company") or "").strip(),
        "materials": mats,
    }
    ticket = hashlib.sha256(f"relaunch|{tid}|{pid}|{cur.isoformat()}".encode("utf-8")).hexdigest()[:24]
    expires_at = cur + timedelta(hours=max(1, int(expire_hours or 24)))

    from . import callback as _cb

    with _cb._BATCH_LOCK:
        pending = _cb.load_pending_batches(pending_path)
        pending.setdefault("batches", {})[ticket] = {
            "ticket": ticket,
            "kind": "ended_relaunch",
            "manual": True,
            "status": "pending",
            "source": "ended_card",
            "origin_task_id": tid,
            "drama_name": drama,
            "dramas": [drama],
            "is_test_tier": is_test_tier,
            "raise_options": orig_ro,
            "bundle": {"drama_name": drama, "targets": [target]},
            "bundles": [{"drama_name": drama, "targets": [target]}],
            "ended_summary": {
                "aweme_name": str(task.get("aweme_name") or "").strip(),
                "stat_cost": round(_to_float(task.get("stat_cost")), 2),
                "billing_gmv_24h": round(_to_float(task.get("billing_gmv_24h")), 2),
                "roi_24h": round(_to_float(task.get("roi_24h")), 2),
                "raise_budget": round(budget, 2),
                "adjust_duration": round(hours, 2),
            },
            "message_id": "",
            "created_at": cur.isoformat(),
            "expires_at": expires_at.isoformat(),
        }
        _cb.save_pending_batches(pending, pending_path)
    return ticket, expires_at


def _finalize_relaunch_batch_after_send(
    ticket: str,
    send_res: dict[str, Any] | Any,
    *,
    pending_path: Path = cfg.PENDING_BATCHES_PATH,
) -> None:
    if not ticket:
        return
    from . import callback as _cb

    ok = isinstance(send_res, dict) and bool(send_res.get("ok") or send_res.get("dedup"))
    with _cb._BATCH_LOCK:
        pending = _cb.load_pending_batches(pending_path)
        batches = pending.get("batches")
        if not isinstance(batches, dict) or ticket not in batches:
            return
        if ok:
            msg_id = str(send_res.get("message_id") or "")
            if msg_id:
                batches[ticket]["message_id"] = msg_id
        else:
            batches.pop(ticket, None)
        _cb.save_pending_batches(pending, pending_path)


def _send_task_ended_card(
    task: dict[str, Any],
    live_cfg: dict[str, Any] | None = None,
    *,
    pending_path: Path = cfg.PENDING_BATCHES_PATH,
) -> dict[str, Any]:
    """Build and send a single raise-task-ended Feishu Card 2.0 via local gateway."""
    c = live_cfg or cfg.load_live_config()
    from .cards import build_raise_task_ended_card

    relaunch_ticket = ""
    relaunch_exp: datetime | None = None
    try:
        relaunch_ticket, relaunch_exp = register_ended_task_relaunch_batch(
            task, c, pending_path=pending_path,
        )
    except Exception:
        relaunch_ticket, relaunch_exp = "", None

    card = build_raise_task_ended_card(
        task,
        c,
        relaunch_ticket=relaunch_ticket,
        relaunch_expires_at=relaunch_exp,
    )
    chat_key, receive_id, receive_id_type = _resolve_end_notify_receiver(c)
    if not receive_id:
        return {"ok": False, "error": "未配置接收人/群 ID（endNotifyReceiveId 或 cardReceiveId）"}
    tid = str(task.get("task_id") or "").strip()
    pid = str(task.get("project_id") or "").strip()
    idem_key = f"pr_task_end_{tid or pid}"[:50]

    gw_dir = str(cfg.REPO_ROOT / "lines" / "03-roi3-global")
    if gw_dir not in sys.path:
        sys.path.insert(0, gw_dir)
    import card_gateway_client as gw

    res = gw.send_card(
        card,
        chat=chat_key,
        receive_id=receive_id,
        receive_id_type=receive_id_type,
        idem_key=idem_key,
    )
    if relaunch_ticket:
        try:
            _finalize_relaunch_batch_after_send(relaunch_ticket, res, pending_path=pending_path)
        except Exception:
            pass
    return res


def _prune_ended_card_state_map(mapping: dict[str, Any], cutoff_dt: datetime, ts_keys: tuple[str, ...]) -> None:
    for tid in list(mapping.keys()):
        rec = mapping.get(tid)
        if not isinstance(rec, dict):
            mapping.pop(tid, None)
            continue
        ts_val = None
        for k in ts_keys:
            ts_val = _parse_dt(rec.get(k), cutoff_dt.tzinfo)
            if ts_val is not None:
                break
        if ts_val is not None and ts_val < cutoff_dt:
            mapping.pop(tid, None)


def notify_ended_raise_tasks(
    tasks: list[dict[str, Any]],
    *,
    now: datetime | None = None,
    state_path: Path = cfg.ENDED_CARD_STATE_PATH,
    live_cfg: dict[str, Any] | None = None,
    send_fn: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None,
    max_per_run: int = 15,
    force_notify_task_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Detect newly ended raise tasks and send deduplicated Feishu summary cards."""
    c = live_cfg if isinstance(live_cfg, dict) else cfg.load_live_config()
    if not c.get("endNotifyEnabled", True):
        return {"ok": True, "skipped": "disabled", "sent": [], "sent_count": 0, "errors": []}

    cur = now or beijing_now()
    force_ids = {str(x).strip() for x in (force_notify_task_ids or set()) if str(x).strip()}
    scope = str(c.get("endNotifyScope") or "all").strip().lower()
    min_cost = _to_float(c.get("endNotifyMinCost") or 0.0)
    eff_send = send_fn or _send_task_ended_card

    is_first_init = not state_path.exists()
    raw_state = _read_json_safe(state_path, {}) if not is_first_init else {}
    if not isinstance(raw_state, dict):
        raw_state = {}
        is_first_init = True

    state: dict[str, Any] = {
        "version": 1,
        "initialized_at": str(raw_state.get("initialized_at") or cur.isoformat()),
        "notified": dict(raw_state.get("notified") or {}) if isinstance(raw_state.get("notified"), dict) else {},
        "seen_active": dict(raw_state.get("seen_active") or {}) if isinstance(raw_state.get("seen_active"), dict) else {},
    }
    notified: dict[str, Any] = state["notified"]
    seen_active: dict[str, Any] = state["seen_active"]

    baseline_skipped = 0
    if is_first_init:
        state["initialized_at"] = cur.isoformat()
        for t in (tasks or []):
            if not isinstance(t, dict):
                continue
            tid = str(t.get("task_id") or "").strip()
            if not tid:
                continue
            if t.get("is_active"):
                seen_active[tid] = {
                    "first_seen_at": cur.isoformat(),
                    "last_seen_at": cur.isoformat(),
                    "drama_name": str(t.get("drama_name") or ""),
                }
            elif tid not in force_ids:
                notified[tid] = {
                    "sent_at": cur.isoformat(),
                    "baseline_skip": True,
                    "drama_name": str(t.get("drama_name") or ""),
                }
                baseline_skipped += 1
        if not force_ids:
            _atomic_write_json(state_path, state)
            return {
                "ok": True,
                "initialized": True,
                "baseline_skipped": baseline_skipped,
                "sent": [],
                "sent_count": 0,
                "errors": [],
            }

    init_dt = _parse_dt(state.get("initialized_at"), cur.tzinfo)
    for t in (tasks or []):
        if not isinstance(t, dict):
            continue
        tid = str(t.get("task_id") or "").strip()
        if tid and t.get("is_active"):
            prev_seen = seen_active.get(tid) if isinstance(seen_active.get(tid), dict) else {}
            seen_active[tid] = {
                "first_seen_at": str(prev_seen.get("first_seen_at") or cur.isoformat()),
                "last_seen_at": cur.isoformat(),
                "drama_name": str(t.get("drama_name") or ""),
            }

    candidates: list[tuple[datetime, dict[str, Any]]] = []
    filtered_count = 0
    for t in (tasks or []):
        if not isinstance(t, dict) or t.get("is_active"):
            continue
        tid = str(t.get("task_id") or "").strip()
        if not tid or tid in notified:
            continue
        end_dt = _parse_dt(t.get("real_end_time"), cur.tzinfo) or _parse_dt(t.get("plan_end_time"), cur.tzinfo)
        is_forced = tid in force_ids
        if not is_forced:
            eligible = (tid in seen_active) or (end_dt is not None and init_dt is not None and end_dt >= init_dt)
            if not eligible:
                continue
            if end_dt is not None and (cur - end_dt).total_seconds() > 86400:
                notified[tid] = {
                    "sent_at": cur.isoformat(),
                    "filtered_reason": "stale_24h",
                    "drama_name": str(t.get("drama_name") or ""),
                }
                seen_active.pop(tid, None)
                filtered_count += 1
                continue

        if scope == "system_only" and str(t.get("source") or "") != "system":
            notified[tid] = {
                "sent_at": cur.isoformat(),
                "filtered_reason": "scope",
                "drama_name": str(t.get("drama_name") or ""),
            }
            seen_active.pop(tid, None)
            filtered_count += 1
            continue
        if scope == "test_tier_only" and not bool(t.get("is_test_tier")):
            notified[tid] = {
                "sent_at": cur.isoformat(),
                "filtered_reason": "scope",
                "drama_name": str(t.get("drama_name") or ""),
            }
            seen_active.pop(tid, None)
            filtered_count += 1
            continue

        cost = _to_float(t.get("stat_cost"))
        if cost < min_cost:
            ended_age_sec = (cur - end_dt).total_seconds() if end_dt is not None else 999999.0
            if ended_age_sec < 600:
                continue
            notified[tid] = {
                "sent_at": cur.isoformat(),
                "filtered_reason": "min_cost",
                "drama_name": str(t.get("drama_name") or ""),
            }
            seen_active.pop(tid, None)
            filtered_count += 1
            continue

        candidates.append((end_dt or cur, t))

    candidates.sort(key=lambda item: item[0])
    sent: list[dict[str, Any]] = []
    errors: list[str] = []
    for _end_dt, task in candidates[: max(1, int(max_per_run or 15))]:
        tid = str(task.get("task_id") or "").strip()
        try:
            res = eff_send(task, c)
        except Exception as exc:
            errors.append(f"{tid}: {exc}")
            continue
        if isinstance(res, dict) and (res.get("ok") or res.get("dedup")):
            notified[tid] = {
                "sent_at": cur.isoformat(),
                "drama_name": str(task.get("drama_name") or ""),
                "stat_cost": round(_to_float(task.get("stat_cost")), 2),
                "roi_24h": round(_to_float(task.get("roi_24h")), 2),
                "dedup": bool(res.get("dedup")),
                "message_id": str(res.get("message_id") or ""),
            }
            seen_active.pop(tid, None)
            sent.append({
                "task_id": tid,
                "drama_name": str(task.get("drama_name") or ""),
                "dedup": bool(res.get("dedup")),
            })
        else:
            err_msg = (res.get("error") if isinstance(res, dict) else str(res)) or "send failed"
            errors.append(f"{tid}: {err_msg}")

    cutoff_dt = cur - timedelta(days=7)
    _prune_ended_card_state_map(notified, cutoff_dt, ("sent_at",))
    _prune_ended_card_state_map(seen_active, cutoff_dt, ("last_seen_at", "first_seen_at"))
    _atomic_write_json(state_path, state)

    return {
        "ok": True,
        "initialized": is_first_init,
        "baseline_skipped": baseline_skipped,
        "filtered_count": filtered_count,
        "sent": sent,
        "sent_count": len(sent),
        "errors": errors[:10],
    }


def refresh_active_raise_monitor(
    *,
    now: datetime | None = None,
    cache_path: Path = cfg.ACTIVE_RAISE_CACHE_PATH,
    snapshots_path: Path = cfg.ACTIVE_RAISE_SNAPSHOTS_PATH,
    history_path: Path = cfg.HISTORY_LOG_PATH,
    latest_path: Path = cfg.LATEST_REPORT_PATH,
    nodj_headers: dict[str, str] | None = None,
    token: str | None = None,
    api_get_fn: Callable[..., dict[str, Any]] = oe_api_get,
    nodj_post_fn: Callable[[str, dict[str, Any], dict[str, str]], dict[str, Any]] | None = None,
    mon_module: Any = None,
    force_meta_refresh: bool = False,
    archive_fn: Callable[[list[dict[str, Any]]], Any] | None = None,
    notify_ended: bool = False,
    ended_state_path: Path = cfg.ENDED_CARD_STATE_PATH,
    notify_send_fn: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None,
    live_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Refresh task-isolated active material raise monitor and persist active_raise_cache.json."""
    cur = now or beijing_now()
    date_text = cur.strftime("%Y-%m-%d")
    warnings: list[str] = []

    eff_headers: dict[str, str] = dict(nodj_headers or {})
    eff_post = nodj_post_fn
    if nodj_headers is None and nodj_post_fn is None:
        try:
            mon = mon_module or _load_mon_module()
            eff_headers, _ = get_cached_nodj_headers(mon, now=cur)
            eff_post = lambda p, b, h: mon.internal_post(p, b, h, attempts=1)
        except Exception as exc:
            eff_headers = {}
            eff_post = None
            warnings.append(f"获取 19222 鉴权失败（改用巨量官方与缓存）: {exc}")
    elif eff_post is None:
        try:
            mon = mon_module or _load_mon_module()
            eff_post = lambda p, b, h: mon.internal_post(p, b, h, attempts=1)
        except Exception:
            eff_post = None

    eff_token = token or read_primary_access_token()

    # 1. Fetch owner enabled projects from nodj (gracefully degrade on 19222 outage)
    project_map: dict[str, dict[str, Any]] = {}
    advertiser_ids: list[str] = []
    if eff_post is not None and (nodj_post_fn is not None or eff_headers):
        try:
            project_map, advertiser_ids = fetch_owner_enabled_projects_nodj(
                eff_headers, date_text, nodj_post_fn=eff_post,
            )
        except Exception as exc:
            if nodj_post_fn is None and is_auth_error(exc):
                try:
                    mon = mon_module or _load_mon_module()
                    eff_headers, _ = get_cached_nodj_headers(mon, force_refresh=True, now=cur)
                    project_map, advertiser_ids = fetch_owner_enabled_projects_nodj(
                        eff_headers, date_text, nodj_post_fn=eff_post,
                    )
                except Exception as exc2:
                    project_map, advertiser_ids = {}, []
                    warnings.append(f"拉取在投项目失败: {exc2}")
            else:
                project_map, advertiser_ids = {}, []
                warnings.append(f"拉取在投项目失败: {exc}")

    # 2. Load today's history and previous same-day cache
    history_by_pid, mat_names = _load_today_history_context(date_text, history_path=history_path, latest_path=latest_path)
    prev_cache = _read_json_safe(cache_path, {})
    prev_tasks_by_pid: dict[str, list[dict[str, Any]]] = {}
    if isinstance(prev_cache, dict) and prev_cache.get("date") == date_text:
        for pt in (prev_cache.get("tasks") or []):
            pid = str(pt.get("project_id") or "").strip()
            if pid:
                prev_tasks_by_pid.setdefault(pid, []).append(pt)

    if not project_map and isinstance(prev_cache, dict):
        seen_aids = set(advertiser_ids)
        for pt in (prev_cache.get("tasks") or []):
            pid = str(pt.get("project_id") or "").strip()
            aid = str(pt.get("advertiser_id") or "").strip()
            if not pid or not aid:
                continue
            if pid not in project_map:
                project_map[pid] = {
                    "project_id": pid,
                    "project_name": str(pt.get("project_name") or pid),
                    "drama_name": str(pt.get("drama_name") or "未知剧目"),
                    "aweme_name": str(pt.get("aweme_name") or ""),
                    "advertiser_id": aid,
                    "advertiser_name": str(pt.get("advertiser_name") or aid),
                    "company": str(pt.get("company") or ""),
                    "project_cost_today": _to_float(pt.get("project_cost_today")),
                    "project_gmv_today": _to_float(pt.get("project_gmv_today")),
                    "project_roi_today": _to_float(pt.get("project_roi_today")),
                }
            if aid not in seen_aids:
                seen_aids.add(aid)
                advertiser_ids.append(aid)

    for pid, h in history_by_pid.items():
        aid = str(h.get("advertiser_id") or "").strip()
        if aid and aid not in advertiser_ids:
            advertiser_ids.append(aid)

    # 3. Query UNI_PROJECT_DATA (task-level) across owner's active accounts
    task_reports: dict[tuple[str, str], dict[str, Any]] = {}
    if advertiser_ids and eff_token:
        def _scan_acct(aid: str) -> dict[tuple[str, str], dict[str, Any]]:
            return fetch_account_task_reports(aid, date_text, eff_token, api_get_fn=api_get_fn)

        with concurrent.futures.ThreadPoolExecutor(max_workers=cfg.API_MAX_WORKERS) as ex:
            futs = {ex.submit(_scan_acct, aid): aid for aid in advertiser_ids}
            for fut in concurrent.futures.as_completed(futs):
                aid = futs[fut]
                try:
                    task_reports.update(fut.result())
                except Exception as exc:
                    warnings.append(f"账户 {aid} 任务报表异常: {exc}")

    # 4. Build Report-First candidate project union
    candidate_pids: list[str] = []
    seen_pids: set[str] = set()
    for (pid, _tid) in task_reports:
        if (pid in project_map or pid in history_by_pid) and pid not in seen_pids:
            seen_pids.add(pid)
            candidate_pids.append(pid)
    for pid in history_by_pid:
        if pid not in seen_pids:
            seen_pids.add(pid)
            candidate_pids.append(pid)
    for pid, ptasks in prev_tasks_by_pid.items():
        if any(pt.get("is_active") for pt in ptasks) and pid not in seen_pids:
            seen_pids.add(pid)
            candidate_pids.append(pid)

    # 5. Incremental split + Official OpenAPI first (nodj fallback only on non-rate-limit errors)
    rep_tids_by_pid: dict[str, set[str]] = {}
    rep_cost_by_pid: dict[str, dict[str, float]] = {}
    for (pid, tid), rep in task_reports.items():
        rep_tids_by_pid.setdefault(pid, set()).add(tid)
        rep_cost_by_pid.setdefault(pid, {})[tid] = _to_float(rep.get("stat_cost"))

    pids_to_fetch: list[str] = []
    cache_reused_pids: set[str] = set()
    eff_force_meta = bool(force_meta_refresh) or (
        isinstance(prev_cache, dict) and bool(prev_cache.get("tasks")) and str(prev_cache.get("query_status_scope") or "") != "ALL_INCLUDE_DELETED"
    )
    for pid in candidate_pids:
        need_fetch, _reason = _need_fetch_project_tasks(
            pid,
            prev_tasks_by_pid.get(pid, []),
            rep_tids_by_pid.get(pid, set()),
            rep_cost_by_pid.get(pid, {}),
            history_by_pid.get(pid),
            cur,
            force_meta_refresh=eff_force_meta,
        )
        if need_fetch:
            pids_to_fetch.append(pid)
        else:
            cache_reused_pids.add(pid)

    fetched_tasks_by_pid: dict[str, list[dict[str, Any]]] = {}
    failed_pids: set[str] = set()
    official_ok_count = 0
    nodj_fallback_count = 0
    if pids_to_fetch:
        meta_lock = threading.Lock()
        meta_last = [0.0]

        def _fetch_pid_tasks(pid: str) -> tuple[str, list[dict[str, Any]] | None, str, str | None]:
            with meta_lock:
                gap = time.monotonic() - meta_last[0]
                if gap < TASK_META_MIN_INTERVAL_SEC:
                    time.sleep(TASK_META_MIN_INTERVAL_SEC - gap)
                meta_last[0] = time.monotonic()

            prev_first = (prev_tasks_by_pid.get(pid) or [{}])[0]
            aid = str(
                (project_map.get(pid) or {}).get("advertiser_id")
                or (history_by_pid.get(pid) or {}).get("advertiser_id")
                or prev_first.get("advertiser_id")
                or ""
            ).strip()

            official_err: Exception | None = None
            if aid and eff_token:
                try:
                    rows = fetch_project_raise_tasks_official(
                        aid,
                        pid,
                        eff_token,
                        api_get_fn=api_get_fn,
                        attempts=2,
                        retry_base_delay=1.5,
                    )
                    return pid, rows, "official", None
                except Exception as exc:
                    official_err = exc
                    if _is_rate_limit_error(exc):
                        return pid, None, "error", str(exc)

            if eff_post is not None and (nodj_post_fn is not None or eff_headers):
                try:
                    resp = eff_post(
                        "/api/statistics/oe/roi3/project/manager/materialRaise/tasks",
                        {"projectId": pid, "putBeginDate": date_text, "putEndDate": date_text},
                        eff_headers,
                    )
                    data = resp.get("data") or []
                    raw_rows = data if isinstance(data, list) else (data.get("list") or [])
                    rows = [normalize_official_raise_task_row(r) for r in raw_rows]
                    return pid, rows, "nodj", None
                except Exception as exc:
                    err_msg = f"official={official_err}; nodj={exc}" if official_err else str(exc)
                    return pid, None, "error", err_msg

            return pid, None, "error", str(official_err or "缺少巨量官方与查询通道")

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            for pid, rows, src, err in ex.map(_fetch_pid_tasks, pids_to_fetch):
                if err is not None:
                    failed_pids.add(pid)
                    warnings.append(f"项目 {pid} 起量状态查询降级: {err[:120]}")
                elif rows is not None:
                    fetched_tasks_by_pid[pid] = rows
                    if src == "official":
                        official_ok_count += 1
                    elif src == "nodj":
                        nodj_fallback_count += 1

    # 6. Collect accounts that actually have tasks, query UNI_PROJECT_MATERIAL_DATA
    active_aids: list[str] = []
    seen_active_aids: set[str] = set()
    for pid in candidate_pids:
        pinfo = project_map.get(pid) or history_by_pid.get(pid) or {}
        aid = str(pinfo.get("advertiser_id") or "").strip()
        if aid and aid not in seen_active_aids:
            seen_active_aids.add(aid)
            active_aids.append(aid)

    task_mat_reports: dict[tuple[str, str], list[dict[str, Any]]] = {}
    if active_aids and eff_token:
        def _scan_mat(aid: str) -> dict[tuple[str, str], list[dict[str, Any]]]:
            return fetch_account_task_material_reports(aid, date_text, eff_token, api_get_fn=api_get_fn)

        with concurrent.futures.ThreadPoolExecutor(max_workers=cfg.API_MAX_WORKERS) as ex:
            futs = {ex.submit(_scan_mat, aid): aid for aid in active_aids}
            for fut in concurrent.futures.as_completed(futs):
                aid = futs[fut]
                try:
                    task_mat_reports.update(fut.result())
                except Exception as exc:
                    warnings.append(f"账户 {aid} 起量素材明细异常: {exc}")

    # 7. Merge nodj tasks + official task reports + fallback cache/history
    merged_tasks: list[dict[str, Any]] = []
    seen_task_keys: set[tuple[str, str]] = set()

    def _build_entry(
        pid: str,
        tid: str,
        task_meta: dict[str, Any],
        rep: dict[str, Any] | None,
        *,
        meta_synced_at: str = "",
    ) -> dict[str, Any]:
        pinfo = project_map.get(pid) or history_by_pid.get(pid) or {}
        pname = str(pinfo.get("project_name") or task_meta.get("project_name") or pid)
        drama_name = str(pinfo.get("drama_name") or task_meta.get("drama_name") or extract_drama_name("", project_name=pname) or "未知剧目")
        aweme_name = str(pinfo.get("aweme_name") or task_meta.get("aweme_name") or _extract_aweme_from_project_name(pname))
        aid = str(pinfo.get("advertiser_id") or (rep or {}).get("advertiser_id") or task_meta.get("advertiser_id") or "")

        st_first = str(task_meta.get("statusFirst") or task_meta.get("status") or "").strip()
        start_time = str(task_meta.get("startTime") or task_meta.get("start_time") or "").strip()
        plan_end_time = str(task_meta.get("planEndTime") or task_meta.get("plan_end_time") or "").strip()
        real_end_time = str(task_meta.get("realEndTime") or task_meta.get("real_end_time") or "").strip()
        is_act = _is_row_active(st_first, plan_end_time, real_end_time, cur)

        start_dt = _parse_dt(start_time, cur.tzinfo)
        end_ref_dt = _parse_dt(real_end_time, cur.tzinfo) or (cur if is_act else _parse_dt(plan_end_time, cur.tzinfo)) or cur
        elapsed_min = max(0.0, (end_ref_dt - start_dt).total_seconds() / 60.0) if start_dt else 0.0
        plan_dt = _parse_dt(plan_end_time, cur.tzinfo)
        rem_min = max(0.0, (plan_dt - cur).total_seconds() / 60.0) if (is_act and plan_dt) else 0.0

        budget = _to_float(task_meta.get("raiseBudget") or task_meta.get("raise_budget"))
        duration = _to_float(task_meta.get("adjustDuration") or task_meta.get("adjust_duration"))
        switch = str(task_meta.get("adjustMaterialSwitch") or task_meta.get("adjust_material_switch") or "OFF").upper()
        if switch not in ("ON", "OFF"):
            switch = "OFF"

        stat_cost = round(_to_float((rep or {}).get("stat_cost")), 2)
        gmv_24h = round(_to_float((rep or {}).get("billing_gmv_24h")), 2)
        roi_24h = round((gmv_24h / stat_cost) if stat_cost > 0 else 0.0, 2)
        shows = _to_int((rep or {}).get("show_cnt"))
        clicks = _to_int((rep or {}).get("click_cnt"))
        ctr = round((clicks / shows) if shows > 0 else 0.0, 4)
        progress_pct = round(min(100.0, (stat_cost / budget) * 100.0), 1) if budget > 0 else 0.0

        spec_mids = [str(x) for x in (task_meta.get("materialIds") or task_meta.get("material_ids") or []) if x]
        if not spec_mids and pid in history_by_pid and history_by_pid[pid].get("task_id") == tid:
            spec_mids = history_by_pid[pid].get("material_ids") or []
        mats = _build_task_materials(task_mat_reports.get((pid, tid), []), spec_mids, mat_names)

        hist_match = history_by_pid.get(pid)
        source = "system" if (hist_match and (not hist_match.get("task_id") or hist_match.get("task_id") == tid)) else "manual_backend"
        if not hist_match and str(task_meta.get("source") or "") == "system":
            source = "system"

        return {
            "task_id": tid,
            "task_name": str(task_meta.get("scheduleName") or task_meta.get("task_name") or (rep or {}).get("task_name") or f"起量任务 {tid}"),
            "project_id": pid,
            "project_name": pname,
            "drama_name": drama_name,
            "aweme_name": aweme_name,
            "advertiser_id": aid,
            "advertiser_name": str(pinfo.get("advertiser_name") or task_meta.get("advertiser_name") or aid),
            "company": str(pinfo.get("company") or task_meta.get("company") or ""),
            "project_cost_today": round(_to_float(pinfo.get("project_cost_today") or task_meta.get("project_cost_today")), 2),
            "project_gmv_today": round(_to_float(pinfo.get("project_gmv_today") or task_meta.get("project_gmv_today")), 2),
            "project_roi_today": round(_to_float(pinfo.get("project_roi_today") or task_meta.get("project_roi_today")), 2),
            "status": st_first or ("ADJUSTING" if is_act else "FINISH"),
            "status_label": _status_label(st_first, is_act, str(task_meta.get("statusFirstName") or "")),
            "is_active": is_act,
            "end_reasons": [str(x) for x in (task_meta.get("statusSecondNames") or task_meta.get("end_reasons") or []) if x],
            "adjust_material_switch": switch,
            "raise_budget": budget,
            "adjust_duration": duration,
            "start_time": start_time,
            "plan_end_time": plan_end_time,
            "real_end_time": real_end_time,
            "elapsed_minutes": round(elapsed_min, 1),
            "remaining_minutes": round(rem_min, 1),
            "source": source,
            "stat_cost": stat_cost,
            "billing_gmv_24h": gmv_24h,
            "roi_24h": roi_24h,
            "show_cnt": shows,
            "click_cnt": clicks,
            "ctr": ctr,
            "budget_progress_pct": progress_pct,
            "estimated_hourly_cost": 0.0,
            "rate_mode": "warming",
            "material_type": str(
                task_meta.get("materialsType")
                or task_meta.get("materials_type")
                or task_meta.get("materialType")
                or task_meta.get("material_type")
                or ""
            ).strip().upper(),
            "meta_synced_at": meta_synced_at or str(task_meta.get("meta_synced_at") or ""),
            **({"material_ids": spec_mids} if spec_mids else {}),
            "materials": mats,
        }

    for pid in candidate_pids:
        if pid in fetched_tasks_by_pid:
            sync_iso = cur.isoformat()
            for row in fetched_tasks_by_pid[pid]:
                tid = str(row.get("scheduleId") or row.get("schedule_id") or "").strip()
                if not tid or (pid, tid) in seen_task_keys:
                    continue
                seen_task_keys.add((pid, tid))
                merged_tasks.append(_build_entry(pid, tid, row, task_reports.get((pid, tid)), meta_synced_at=sync_iso))
        elif pid in cache_reused_pids:
            for pt in prev_tasks_by_pid.get(pid, []):
                tid = str(pt.get("task_id") or "").strip()
                if tid and (pid, tid) not in seen_task_keys:
                    seen_task_keys.add((pid, tid))
                    merged_tasks.append(_build_entry(pid, tid, pt, task_reports.get((pid, tid))))
        elif pid in failed_pids:
            # Fallback to previous cache or history when nodj returns 40100/error
            reused = False
            for pt in prev_tasks_by_pid.get(pid, []):
                tid = str(pt.get("task_id") or "").strip()
                if tid and (pid, tid) not in seen_task_keys:
                    seen_task_keys.add((pid, tid))
                    merged_tasks.append(_build_entry(pid, tid, pt, task_reports.get((pid, tid))))
                    reused = True
            if not reused and pid in history_by_pid:
                h = history_by_pid[pid]
                tid = str(h.get("task_id") or "").strip()
                if tid and (pid, tid) not in seen_task_keys:
                    ro = h.get("raise_options") or {}
                    start_dt = _parse_dt(h.get("at"), cur.tzinfo) or cur
                    hrs = _to_float(ro.get("hours") or 3.0)
                    plan_dt = start_dt + timedelta(hours=hrs)
                    seen_task_keys.add((pid, tid))
                    merged_tasks.append(_build_entry(pid, tid, {
                        "statusFirst": "ADJUSTING" if plan_dt > cur else "FINISH",
                        "adjustMaterialSwitch": ro.get("adjust_material_switch") or "OFF",
                        "raiseBudget": ro.get("budget") or 0,
                        "adjustDuration": hrs,
                        "startTime": start_dt.strftime("%Y-%m-%d %H:%M:%S"),
                        "planEndTime": plan_dt.strftime("%Y-%m-%d %H:%M:%S"),
                        "materialIds": h.get("material_ids") or [],
                        "source": "system",
                    }, task_reports.get((pid, tid))))

    # Also include any UNI_PROJECT_DATA task rows not already covered (e.g. project metadata missing)
    for (pid, tid), rep in task_reports.items():
        if (pid, tid) not in seen_task_keys and (pid in project_map or pid in history_by_pid):
            seen_task_keys.add((pid, tid))
            merged_tasks.append(_build_entry(pid, tid, {"statusFirst": "FINISH"}, rep))

    compute_cost_rate_with_snapshots(merged_tasks, snapshots_path=snapshots_path, now=cur, save=True)
    merged_tasks.sort(key=lambda t: (1 if t["is_active"] else 0, _to_float(t.get("stat_cost")), str(t.get("start_time") or "")), reverse=True)

    active_tasks = [t for t in merged_tasks if t["is_active"]]
    active_cost = round(sum(_to_float(t.get("stat_cost")) for t in active_tasks), 2)
    active_gmv = round(sum(_to_float(t.get("billing_gmv_24h")) for t in active_tasks), 2)
    active_roi = round((active_gmv / active_cost) if active_cost > 0 else 0.0, 2)
    today_cost = round(sum(_to_float(t.get("stat_cost")) for t in merged_tasks), 2)
    today_gmv = round(sum(_to_float(t.get("billing_gmv_24h")) for t in merged_tasks), 2)
    today_roi = round((today_gmv / today_cost) if today_cost > 0 else 0.0, 2)

    result = {
        "ok": True,
        "generated_at": cur.isoformat(),
        "date": date_text,
        "query_status_scope": "ALL_INCLUDE_DELETED",
        "active_count": len(active_tasks),
        "today_total_count": len(merged_tasks),
        "active_total_cost": active_cost,
        "active_total_gmv_24h": active_gmv,
        "active_avg_roi_24h": active_roi,
        "today_total_cost": today_cost,
        "today_total_gmv_24h": today_gmv,
        "today_avg_roi_24h": today_roi,
        "query_stats": {
            "candidate_projects": len(candidate_pids),
            "fetched_projects": len(pids_to_fetch),
            "cache_skipped_projects": len(cache_reused_pids),
            "official_ok_projects": official_ok_count,
            "nodj_fallback_projects": nodj_fallback_count,
            "failed_projects": len(failed_pids),
        },
        "tasks": merged_tasks,
        "warnings": warnings[:20],
    }
    _test_tier_ids = _collect_test_tier_task_ids(history_path=history_path)
    for t in merged_tasks:
        tid = str(t.get("task_id") or "").strip()
        t["is_test_tier"] = bool(tid and tid in _test_tier_ids)

    _atomic_write_json(cache_path, result)
    if merged_tasks and (archive_fn is not None or cache_path == cfg.ACTIVE_RAISE_CACHE_PATH):
        try:
            if archive_fn is not None:
                archive_fn(merged_tasks)
            else:
                from .archive import archive_tasks_to_core
                archive_tasks_to_core(merged_tasks, now=cur)
        except Exception:
            pass
    if notify_ended:
        try:
            result["end_notify"] = notify_ended_raise_tasks(
                merged_tasks,
                now=cur,
                state_path=ended_state_path,
                live_cfg=live_cfg,
                send_fn=notify_send_fn,
            )
        except Exception as exc:
            result["end_notify"] = {"ok": False, "error": str(exc), "sent_count": 0}
    return result


def _load_range_history_context(
    start_date: str,
    end_date: str,
    history_path: Path = cfg.HISTORY_LOG_PATH,
    latest_path: Path = cfg.LATEST_REPORT_PATH,
    active_cache_path: Path = cfg.ACTIVE_RAISE_CACHE_PATH,
) -> tuple[dict[str, dict[str, Any]], dict[str, str], list[str], dict[str, dict[str, Any]]]:
    """Load known task metadata, material names, advertiser IDs and project stubs for a date range."""
    known_meta_by_tid: dict[str, dict[str, Any]] = {}
    mat_names: dict[str, str] = {}
    extra_aids: list[str] = []
    seen_aids: set[str] = set()
    cached_projects: dict[str, dict[str, Any]] = {}

    # 为账户白名单计算 ±1 天缓冲窗口（防止跨天任务漏扫，同时避免把几周前已停投的老账户全拉进区间查询）
    pad_start = start_date
    pad_end = end_date
    try:
        s_dt = datetime.strptime(start_date, "%Y-%m-%d").date()
        e_dt = datetime.strptime(end_date, "%Y-%m-%d").date()
        pad_start = (s_dt - timedelta(days=1)).strftime("%Y-%m-%d")
        pad_end = (e_dt + timedelta(days=1)).strftime("%Y-%m-%d")
    except Exception:
        pass

    latest = _read_json_safe(latest_path, {})
    if isinstance(latest, dict):
        for pm in (latest.get("potential_materials") or []):
            mid = str(pm.get("material_id") or "").strip()
            mname = str(pm.get("material_name") or "").strip()
            if mid and mname and mname != "-":
                mat_names[mid] = mname
        for b in (latest.get("drama_bundles") or []):
            for pm in (b.get("potential_materials") or []):
                mid = str(pm.get("material_id") or "").strip()
                mname = str(pm.get("material_name") or "").strip()
                if mid and mname and mname != "-":
                    mat_names.setdefault(mid, mname)
            for t in (b.get("targets") or []):
                for mm in (t.get("materials") or []):
                    mid = str(mm.get("material_id") or "").strip()
                    mname = str(mm.get("material_name") or "").strip()
                    if mid and mname and mname != "-":
                        mat_names.setdefault(mid, mname)

    active_cache = _read_json_safe(active_cache_path, {})
    if isinstance(active_cache, dict):
        cache_date = str(active_cache.get("date") or "").strip()[:10]
        cache_in_window = bool(cache_date and pad_start <= cache_date <= pad_end)
        for t in (active_cache.get("tasks") or []):
            if not isinstance(t, dict):
                continue
            tid = str(t.get("task_id") or "").strip()
            pid = str(t.get("project_id") or "").strip()
            aid = str(t.get("advertiser_id") or "").strip()
            t_st = str(t.get("start_time") or "")[:10]
            t_ed = str(t.get("real_end_time") or t.get("plan_end_time") or t_st)[:10]
            task_overlaps_window = cache_in_window or (
                bool(t_st) and bool(t_ed) and t_st <= pad_end and t_ed >= pad_start
            ) or (not t_st and not cache_date)
            if aid and task_overlaps_window and aid not in seen_aids:
                seen_aids.add(aid)
                extra_aids.append(aid)
            if pid and pid not in cached_projects:
                cached_projects[pid] = {
                    "project_id": pid,
                    "project_name": str(t.get("project_name") or pid),
                    "drama_name": str(t.get("drama_name") or "未知剧目"),
                    "aweme_name": str(t.get("aweme_name") or ""),
                    "advertiser_id": aid,
                    "advertiser_name": str(t.get("advertiser_name") or aid),
                    "company": str(t.get("company") or ""),
                    "project_cost_today": _to_float(t.get("project_cost_today")),
                    "project_gmv_today": _to_float(t.get("project_gmv_today")),
                    "project_roi_today": _to_float(t.get("project_roi_today")),
                }
            for mm in (t.get("materials") or []):
                if isinstance(mm, dict):
                    mid = str(mm.get("material_id") or "").strip()
                    mname = str(mm.get("material_name") or "").strip()
                    if mid and mname and mname != mid:
                        mat_names.setdefault(mid, mname)
            if tid:
                known_meta_by_tid[tid] = dict(t)

    if history_path.exists():
        try:
            for line in history_path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                rec = json.loads(line)
                at_txt = str(rec.get("at") or "")
                at_date = at_txt[:10]
                in_range = bool(at_date and start_date <= at_date <= end_date)
                in_padded_range = bool(at_date and pad_start <= at_date <= pad_end) or (not at_date)
                ro = rec.get("raise_options") or {}
                drama = str(rec.get("drama_name") or "").strip()
                for item in (rec.get("results") or []):
                    if not isinstance(item, dict):
                        continue
                    for mm in (item.get("materials") or []):
                        if isinstance(mm, dict):
                            mid = str(mm.get("material_id") or "").strip()
                            mname = str(mm.get("material_name") or "").strip()
                            if mid and mname:
                                mat_names.setdefault(mid, mname)
                    if str(item.get("status") or "") not in ("ok", "retried_ok", "created") and not item.get("ok"):
                        continue
                    pid = str(item.get("project_id") or "").strip()
                    aid = str(item.get("advertiser_id") or "").strip()
                    tid = str(item.get("task_id") or item.get("schedule_id") or "").strip()
                    if aid and in_padded_range and aid not in seen_aids:
                        seen_aids.add(aid)
                        extra_aids.append(aid)
                    if pid and pid not in cached_projects:
                        pname = str(item.get("project_name") or pid)
                        cached_projects[pid] = {
                            "project_id": pid,
                            "project_name": pname,
                            "drama_name": drama or extract_drama_name("", project_name=pname),
                            "aweme_name": _extract_aweme_from_project_name(pname),
                            "advertiser_id": aid,
                            "advertiser_name": aid,
                            "company": "",
                            "project_cost_today": 0.0,
                            "project_gmv_today": 0.0,
                            "project_roi_today": 0.0,
                        }
                    if in_range and tid and tid not in known_meta_by_tid:
                        pname = str(item.get("project_name") or pid)
                        known_meta_by_tid[tid] = {
                            "task_id": tid,
                            "project_id": pid,
                            "project_name": pname,
                            "drama_name": drama or extract_drama_name("", project_name=pname),
                            "aweme_name": _extract_aweme_from_project_name(pname),
                            "advertiser_id": aid,
                            "raise_budget": _to_float(ro.get("budget")),
                            "adjust_duration": _to_float(ro.get("hours")),
                            "adjust_material_switch": str(ro.get("adjust_material_switch") or "OFF").upper(),
                            "start_time": at_txt[:19].replace("T", " "),
                            "material_ids": [str(x) for x in (item.get("material_ids") or []) if x],
                            "source": "system",
                            "is_active": False,
                            "status": "FINISH",
                            "status_label": "已完成",
                        }
        except Exception:
            pass

    return known_meta_by_tid, mat_names, extra_aids, cached_projects


def query_raise_tasks_range(
    start_date: str,
    end_date: str,
    *,
    now: datetime | None = None,
    active_cache_path: Path = cfg.ACTIVE_RAISE_CACHE_PATH,
    range_cache_dir: Path = cfg.ACTIVE_RAISE_RANGE_CACHE_DIR,
    history_path: Path = cfg.HISTORY_LOG_PATH,
    latest_path: Path = cfg.LATEST_REPORT_PATH,
    force: bool = False,
    nodj_headers: dict[str, str] | None = None,
    token: str | None = None,
    api_get_fn: Callable[..., dict[str, Any]] = oe_api_get,
    nodj_post_fn: Callable[[str, dict[str, Any], dict[str, str]], dict[str, Any]] | None = None,
    mon_module: Any = None,
) -> dict[str, Any]:
    """Query date-range raise tasks & summary via UNI_PROJECT_DATA + UNI_PROJECT_MATERIAL_DATA (zero 40100)."""
    s_txt = str(start_date or "").strip()
    e_txt = str(end_date or "").strip()
    try:
        s_dt = datetime.strptime(s_txt, "%Y-%m-%d").date()
        e_dt = datetime.strptime(e_txt, "%Y-%m-%d").date()
    except ValueError:
        return {"ok": False, "error": "日期格式须为 YYYY-MM-DD"}

    if s_dt > e_dt:
        return {"ok": False, "error": "开始日期不能晚于结束日期"}
    if (e_dt - s_dt).days + 1 > RANGE_MAX_DAYS:
        return {"ok": False, "error": f"单次查询跨度不能超过 {RANGE_MAX_DAYS} 天"}

    cur = now or beijing_now()
    today_text = cur.strftime("%Y-%m-%d")

    # Today shortcut
    if s_txt == today_text and e_txt == today_text:
        if not force:
            today_cache = _read_json_safe(active_cache_path, {})
            if isinstance(today_cache, dict) and today_cache.get("date") == today_text and isinstance(today_cache.get("tasks"), list):
                t_cost = round(_to_float(today_cache.get("today_total_cost")), 2)
                t_gmv = round(_to_float(today_cache.get("today_total_gmv_24h")), 2)
                t_roi = round(_to_float(today_cache.get("today_avg_roi_24h") or ((t_gmv / t_cost) if t_cost > 0 else 0.0)), 2)
                return {
                    **today_cache,
                    "ok": True,
                    "start_date": s_txt,
                    "end_date": e_txt,
                    "is_today": True,
                    "cache_hit": True,
                    "total_count": len(today_cache["tasks"]),
                    "total_cost": t_cost,
                    "total_gmv_24h": t_gmv,
                    "avg_roi_24h": t_roi,
                }
        res = refresh_active_raise_monitor(
            now=cur,
            cache_path=active_cache_path,
            history_path=history_path,
            latest_path=latest_path,
            nodj_headers=nodj_headers,
            token=token,
            api_get_fn=api_get_fn,
            nodj_post_fn=nodj_post_fn,
            mon_module=mon_module,
        )
        return {
            **res,
            "start_date": s_txt,
            "end_date": e_txt,
            "is_today": True,
            "cache_hit": False,
            "total_count": res["today_total_count"],
            "total_cost": res["today_total_cost"],
            "total_gmv_24h": res["today_total_gmv_24h"],
            "avg_roi_24h": res["today_avg_roi_24h"],
        }

    # Range cache check (partial / 40110-degraded caches use short 60s TTL instead of locking 30m)
    cache_file = range_cache_dir / f"{s_txt}_{e_txt}.json"
    ttl_sec = RANGE_HISTORY_CACHE_TTL_SEC if e_txt < today_text else RANGE_INCLUDE_TODAY_CACHE_TTL_SEC
    if not force:
        cached = _read_json_safe(cache_file, None)
        if isinstance(cached, dict) and cached.get("ok") and cached.get("start_date") == s_txt and cached.get("end_date") == e_txt:
            gen_dt = _parse_dt(cached.get("generated_at"), cur.tzinfo)
            eff_ttl = min(ttl_sec, RANGE_PARTIAL_CACHE_TTL_SEC) if _is_partial_range_payload(cached) else ttl_sec
            if gen_dt is not None and (cur - gen_dt).total_seconds() < eff_ttl:
                return {**cached, "cache_hit": True}

    warnings: list[str] = []
    eff_headers: dict[str, str] = dict(nodj_headers or {})
    eff_post = nodj_post_fn
    if nodj_headers is None and nodj_post_fn is None:
        try:
            mon = mon_module or _load_mon_module()
            eff_headers, _ = get_cached_nodj_headers(mon, now=cur)
            eff_post = lambda p, b, h: mon.internal_post(p, b, h, attempts=1)
        except Exception as exc:
            eff_headers = {}
            eff_post = None
            warnings.append(f"获取 19222 鉴权失败（改用巨量官方与本地缓存）: {exc}")
    elif eff_post is None:
        try:
            mon = mon_module or _load_mon_module()
            eff_post = lambda p, b, h: mon.internal_post(p, b, h, attempts=1)
        except Exception:
            eff_post = None

    eff_token = token or read_primary_access_token()

    project_map: dict[str, dict[str, Any]] = {}
    advertiser_ids: list[str] = []
    if eff_post is not None and (nodj_post_fn is not None or eff_headers):
        try:
            project_map, advertiser_ids = fetch_owner_enabled_projects_nodj(
                eff_headers,
                s_txt,
                end_date=e_txt,
                enabled_only=False,
                max_pages=10,
                nodj_post_fn=eff_post,
            )
        except Exception as exc:
            if nodj_post_fn is None and is_auth_error(exc):
                try:
                    mon = mon_module or _load_mon_module()
                    eff_headers, _ = get_cached_nodj_headers(mon, force_refresh=True, now=cur)
                    project_map, advertiser_ids = fetch_owner_enabled_projects_nodj(
                        eff_headers,
                        s_txt,
                        end_date=e_txt,
                        enabled_only=False,
                        max_pages=10,
                        nodj_post_fn=eff_post,
                    )
                except Exception as exc2:
                    project_map, advertiser_ids = {}, []
                    warnings.append(f"拉取区间项目失败: {exc2}")
            else:
                project_map, advertiser_ids = {}, []
                warnings.append(f"拉取区间项目失败: {exc}")

    known_meta_by_tid, mat_names, extra_aids, cached_projects = _load_range_history_context(
        s_txt,
        e_txt,
        history_path=history_path,
        latest_path=latest_path,
        active_cache_path=active_cache_path,
    )

    # 裁剪掉该区间内全部项目 0 消耗的僵尸/停投账户，防止大量无效请求顶爆巨量 40110 频控；
    # 若所有项目均无消耗字段（如零点刚过或单测 mock），则保守保留原列表。
    pruned_zero_cost_accounts = 0
    if advertiser_ids and project_map:
        pos_cost_aids = {
            str(p.get("advertiser_id") or "").strip()
            for p in project_map.values()
            if _to_float(p.get("project_cost_today")) > 0 and str(p.get("advertiser_id") or "").strip()
        }
        if pos_cost_aids:
            kept_aids = [aid for aid in advertiser_ids if aid in pos_cost_aids]
            pruned_zero_cost_accounts = len(advertiser_ids) - len(kept_aids)
            advertiser_ids = kept_aids

    seen_aids = set(advertiser_ids)
    for aid in extra_aids:
        if aid and aid not in seen_aids:
            seen_aids.add(aid)
            advertiser_ids.append(aid)
    for pid, stub in cached_projects.items():
        if pid not in project_map:
            project_map[pid] = stub

    range_workers = max(1, min(2, int(cfg.API_MAX_WORKERS)))
    failed_aids: set[str] = set()
    rate_limited_aids: set[str] = set()

    task_reports: dict[tuple[str, str], dict[str, Any]] = {}
    if advertiser_ids and eff_token:
        def _scan_range_acct(aid: str) -> dict[tuple[str, str], dict[str, Any]]:
            return fetch_account_task_reports(
                aid,
                s_txt,
                eff_token,
                end_date=e_txt,
                max_pages=10,
                api_get_fn=api_get_fn,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=range_workers) as ex:
            futs = {ex.submit(_scan_range_acct, aid): aid for aid in advertiser_ids}
            for fut in concurrent.futures.as_completed(futs):
                aid = futs[fut]
                try:
                    task_reports.update(fut.result())
                except Exception as exc:
                    failed_aids.add(aid)
                    if _is_rate_limit_error(exc):
                        rate_limited_aids.add(aid)
                    warnings.append(f"账户 {aid} 区间任务报表异常: {exc}")

    active_aids: list[str] = []
    seen_active_aids: set[str] = set()
    for (_pid, _tid), rep in task_reports.items():
        aid = str(rep.get("advertiser_id") or "").strip()
        if aid and aid not in seen_active_aids:
            seen_active_aids.add(aid)
            active_aids.append(aid)

    task_mat_reports: dict[tuple[str, str], list[dict[str, Any]]] = {}
    if active_aids and eff_token:
        def _scan_range_mat(aid: str) -> dict[tuple[str, str], list[dict[str, Any]]]:
            return fetch_account_task_material_reports(
                aid,
                s_txt,
                eff_token,
                end_date=e_txt,
                max_pages=10,
                api_get_fn=api_get_fn,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=range_workers) as ex:
            futs = {ex.submit(_scan_range_mat, aid): aid for aid in active_aids}
            for fut in concurrent.futures.as_completed(futs):
                aid = futs[fut]
                try:
                    task_mat_reports.update(fut.result())
                except Exception as exc:
                    failed_aids.add(aid)
                    if _is_rate_limit_error(exc):
                        rate_limited_aids.add(aid)
                    warnings.append(f"账户 {aid} 区间素材明细异常: {exc}")

    merged_tasks: list[dict[str, Any]] = []
    seen_tids: set[str] = set()
    has_proj_filter = bool(project_map)

    for (pid, tid), rep in task_reports.items():
        kmeta = known_meta_by_tid.get(tid)
        pinfo = project_map.get(pid)
        if has_proj_filter and not pinfo and not kmeta:
            continue
        if tid in seen_tids:
            continue
        seen_tids.add(tid)

        pinfo = pinfo or {}
        kmeta = kmeta or {}
        comp = str(pinfo.get("company") or kmeta.get("company") or "").strip()
        if is_excluded_subject(comp):
            continue

        pname = str(pinfo.get("project_name") or kmeta.get("project_name") or pid)
        drama_name = str(
            pinfo.get("drama_name")
            or kmeta.get("drama_name")
            or extract_drama_name("", project_name=pname)
            or "未知剧目"
        )
        aweme_name = str(
            pinfo.get("aweme_name")
            or kmeta.get("aweme_name")
            or _extract_aweme_from_project_name(pname)
        )
        aid = str(pinfo.get("advertiser_id") or rep.get("advertiser_id") or kmeta.get("advertiser_id") or "")

        is_act = False
        rem_min = 0.0
        if e_txt >= today_text and kmeta.get("is_active"):
            plan_dt = _parse_dt(kmeta.get("plan_end_time"), cur.tzinfo)
            if plan_dt is None or plan_dt > cur:
                is_act = True
                rem_min = max(0.0, (plan_dt - cur).total_seconds() / 60.0) if plan_dt else _to_float(kmeta.get("remaining_minutes"))

        budget = _to_float(kmeta.get("raise_budget"))
        duration = _to_float(kmeta.get("adjust_duration"))
        raw_sw = str(kmeta.get("adjust_material_switch") or "").strip().upper()
        switch = raw_sw if raw_sw in ("ON", "OFF") else ""

        stat_cost = round(_to_float(rep.get("stat_cost")), 2)
        gmv_24h = round(_to_float(rep.get("billing_gmv_24h")), 2)
        roi_24h = round((gmv_24h / stat_cost) if stat_cost > 0 else 0.0, 2)
        shows = _to_int(rep.get("show_cnt"))
        clicks = _to_int(rep.get("click_cnt"))
        ctr = round((clicks / shows) if shows > 0 else 0.0, 4)
        progress_pct = round(min(100.0, (stat_cost / budget) * 100.0), 1) if budget > 0 else 0.0

        spec_mids = [
            str(x) for x in (kmeta.get("material_ids") or [m.get("material_id") for m in (kmeta.get("materials") or []) if isinstance(m, dict)])
            if x
        ]
        mats = _build_task_materials(task_mat_reports.get((pid, tid), []), spec_mids, mat_names)

        start_t = str(kmeta.get("start_time") or "")
        has_task_meta = bool(kmeta) and (bool(start_t) or budget > 0 or duration > 0 or bool(kmeta.get("task_id")))
        verify_state = "verified" if has_task_meta else "unverified"
        derived_task_date = start_t[:10] if len(start_t) >= 10 else s_txt

        merged_tasks.append({
            "task_id": tid,
            "task_name": str(kmeta.get("task_name") or rep.get("task_name") or f"起量任务 {tid}"),
            "project_id": pid,
            "project_name": pname,
            "drama_name": drama_name,
            "aweme_name": aweme_name,
            "advertiser_id": aid,
            "advertiser_name": str(pinfo.get("advertiser_name") or kmeta.get("advertiser_name") or aid),
            "company": comp,
            "project_cost_today": round(_to_float(pinfo.get("project_cost_today")), 2),
            "project_gmv_today": round(_to_float(pinfo.get("project_gmv_today")), 2),
            "project_roi_today": round(_to_float(pinfo.get("project_roi_today")), 2),
            "status": str(kmeta.get("status") or ("ADJUSTING" if is_act else "FINISH")),
            "status_label": str(kmeta.get("status_label") or ("调控中" if is_act else "区间记录")),
            "is_active": is_act,
            "end_reasons": [str(x) for x in (kmeta.get("end_reasons") or []) if x],
            "adjust_material_switch": switch,
            "raise_budget": budget,
            "adjust_duration": duration,
            "task_date": derived_task_date,
            "report_date": s_txt,
            "verify_state": verify_state,
            "start_time": start_t,
            "plan_end_time": str(kmeta.get("plan_end_time") or ""),
            "real_end_time": str(kmeta.get("real_end_time") or ""),
            "elapsed_minutes": round(_to_float(kmeta.get("elapsed_minutes")), 1),
            "remaining_minutes": round(rem_min, 1),
            "source": str(kmeta.get("source") or "report"),
            "stat_cost": stat_cost,
            "billing_gmv_24h": gmv_24h,
            "roi_24h": roi_24h,
            "show_cnt": shows,
            "click_cnt": clicks,
            "ctr": ctr,
            "budget_progress_pct": progress_pct,
            "estimated_hourly_cost": round(_to_float(kmeta.get("estimated_hourly_cost")), 2),
            "rate_mode": str(kmeta.get("rate_mode") or "avg"),
            "materials": mats,
        })

    if e_txt >= today_text:
        for tid, kmeta in known_meta_by_tid.items():
            if tid in seen_tids or not kmeta.get("is_active"):
                continue
            plan_dt = _parse_dt(kmeta.get("plan_end_time"), cur.tzinfo)
            if plan_dt is not None and plan_dt <= cur:
                continue
            seen_tids.add(tid)
            entry = dict(kmeta)
            entry["stat_cost"] = 0.0
            entry["billing_gmv_24h"] = 0.0
            entry["roi_24h"] = 0.0
            entry["budget_progress_pct"] = 0.0
            merged_tasks.append(entry)

    merged_tasks.sort(
        key=lambda t: (1 if t.get("is_active") else 0, _to_float(t.get("stat_cost")), str(t.get("start_time") or "")),
        reverse=True,
    )

    active_tasks = [t for t in merged_tasks if t.get("is_active")]
    active_cost = round(sum(_to_float(t.get("stat_cost")) for t in active_tasks), 2)
    active_gmv = round(sum(_to_float(t.get("billing_gmv_24h")) for t in active_tasks), 2)
    active_roi = round((active_gmv / active_cost) if active_cost > 0 else 0.0, 2)

    total_cost = round(sum(_to_float(t.get("stat_cost")) for t in merged_tasks), 2)
    total_gmv = round(sum(_to_float(t.get("billing_gmv_24h")) for t in merged_tasks), 2)
    avg_roi = round((total_gmv / total_cost) if total_cost > 0 else 0.0, 2)

    is_partial = bool(failed_aids)
    result = {
        "ok": True,
        "generated_at": cur.isoformat(),
        "date": e_txt,
        "start_date": s_txt,
        "end_date": e_txt,
        "is_today": False,
        "cache_hit": False,
        "partial": is_partial,
        "scanned_accounts": len(advertiser_ids),
        "pruned_zero_cost_accounts": pruned_zero_cost_accounts,
        "failed_accounts": len(failed_aids),
        "rate_limited_accounts": len(rate_limited_aids),
        "cache_ttl_sec": RANGE_PARTIAL_CACHE_TTL_SEC if is_partial else ttl_sec,
        "active_count": len(active_tasks),
        "today_total_count": len(merged_tasks),
        "total_count": len(merged_tasks),
        "active_total_cost": active_cost,
        "active_total_gmv_24h": active_gmv,
        "active_avg_roi_24h": active_roi,
        "today_total_cost": total_cost,
        "today_total_gmv_24h": total_gmv,
        "today_avg_roi_24h": avg_roi,
        "total_cost": total_cost,
        "total_gmv_24h": total_gmv,
        "avg_roi_24h": avg_roi,
        "tasks": merged_tasks,
        "warnings": warnings[:20],
    }
    _atomic_write_json(cache_file, result)
    if merged_tasks and s_txt == e_txt and range_cache_dir == cfg.ACTIVE_RAISE_RANGE_CACHE_DIR:
        try:
            from .archive import archive_tasks_to_core
            is_settled = (cur.date() - s_dt).days >= 2
            archive_tasks_to_core(merged_tasks, now=cur, query_date=s_txt, force_finalized=is_settled)
        except Exception:
            pass
    return result


def stop_project_raise_task(
    project_id: str,
    *,
    task_id: str = "",
    cache_path: Path = cfg.ACTIVE_RAISE_CACHE_PATH,
    now: datetime | None = None,
    mon_module: Any = None,
    nodj_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Stop active material raise task(s) on a project and update active_raise_cache.json immediately."""
    pid = str(project_id or "").strip()
    if not pid or not pid.isdigit():
        return {"ok": False, "error": "project_id 必须为纯数字"}

    cur = now or beijing_now()
    from . import archive as _arc
    from .callback import _stop_project_active_raise_tasks

    cache = _read_json_safe(cache_path, {})
    aid = ""
    drama_name = ""
    if isinstance(cache, dict) and isinstance(cache.get("tasks"), list):
        for t in cache["tasks"]:
            if str(t.get("project_id") or "") == pid and str(t.get("advertiser_id") or "").strip():
                aid = str(t.get("advertiser_id") or "").strip()
                drama_name = str(t.get("drama_name") or "").strip()
                break

    quota_map = _arc.fetch_project_delete_quota_map([pid])
    mon = mon_module
    headers = nodj_headers if nodj_headers is not None else {}
    if not aid.isdigit():
        mon = mon or _load_mon_module()
        if nodj_headers is None:
            headers, _ = get_cached_nodj_headers(mon, now=cur)
    elif mon is None:
        class _OfficialOnlyMon:
            __name__ = "official_only"
        mon = _OfficialOnlyMon()

    res = _stop_project_active_raise_tasks(
        mon,
        headers,
        pid,
        advertiser_id=aid,
        target_schedule_id=str(task_id or "").strip(),
        drama_name=drama_name,
        source="active_stop",
        quota_info=quota_map.get(pid),
        enforce_quota_guard=False,
        allow_nodj_fallback=(not aid.isdigit()),
    )

    if not res.get("ok"):
        return {"ok": False, "project_id": pid, "task_id": task_id, "error": str(res.get("error") or "关停失败")}

    cache = _read_json_safe(cache_path, {})
    if isinstance(cache, dict) and isinstance(cache.get("tasks"), list):
        changed = False
        for t in cache["tasks"]:
            if str(t.get("project_id") or "") == pid and t.get("is_active"):
                if not task_id or str(t.get("task_id") or "") == str(task_id):
                    t["status"] = "STOP"
                    t["status_label"] = "已手动关停"
                    t["is_active"] = False
                    t["remaining_minutes"] = 0.0
                    t["real_end_time"] = cur.strftime("%Y-%m-%d %H:%M:%S")
                    changed = True
        if changed:
            active_tasks = [t for t in cache["tasks"] if t.get("is_active")]
            active_cost = round(sum(_to_float(t.get("stat_cost")) for t in active_tasks), 2)
            active_gmv = round(sum(_to_float(t.get("billing_gmv_24h")) for t in active_tasks), 2)
            cache["active_count"] = len(active_tasks)
            cache["active_total_cost"] = active_cost
            cache["active_total_gmv_24h"] = active_gmv
            cache["active_avg_roi_24h"] = round((active_gmv / active_cost) if active_cost > 0 else 0.0, 2)
            cache["tasks"].sort(key=lambda t: (1 if t.get("is_active") else 0, _to_float(t.get("stat_cost")), str(t.get("start_time") or "")), reverse=True)
            _atomic_write_json(cache_path, cache)

    return {
        "ok": True,
        "project_id": pid,
        "task_id": task_id,
        "channel": res.get("channel") or "official_openapi",
        "deleted_schedule_ids": res.get("deleted_schedule_ids") or [],
        "delete_count_7d": res.get("delete_count_7d"),
        "message": "已关停该项目在跑起量任务",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Active material raise monitor & stop CLI")
    parser.add_argument("--refresh", action="store_true", help="Refresh active material raise tasks cache")
    parser.add_argument("--force-meta", action="store_true", help="Bypass incremental metadata cache and force official query")
    parser.add_argument("--range", action="store_true", help="Query date-range raise tasks & summary")
    parser.add_argument("--start-date", default="", help="Range start date YYYY-MM-DD")
    parser.add_argument("--end-date", default="", help="Range end date YYYY-MM-DD")
    parser.add_argument("--force", action="store_true", help="Force bypass range cache")
    parser.add_argument("--stop", action="store_true", help="Stop active raise task on project")
    parser.add_argument("--project-id", default="", help="Project ID to stop")
    parser.add_argument("--task-id", default="", help="Optional task ID")
    parser.add_argument("--notify-ended", action="store_true", help="Send Feishu summary cards for newly ended tasks")
    args = parser.parse_args()

    if args.stop:
        res = stop_project_raise_task(args.project_id, task_id=args.task_id)
        if args.notify_ended and res.get("ok") and args.task_id:
            try:
                refresh_active_raise_monitor(force_meta_refresh=True, notify_ended=True)
            except Exception:
                pass
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    if args.range:
        res = query_raise_tasks_range(args.start_date, args.end_date, force=args.force)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    res = refresh_active_raise_monitor(force_meta_refresh=args.force_meta, notify_ended=args.notify_ended)
    print(json.dumps({
        "ok": res["ok"],
        "generated_at": res["generated_at"],
        "date": res["date"],
        "active_count": res["active_count"],
        "today_total_count": res["today_total_count"],
        "active_total_cost": res["active_total_cost"],
        "active_total_gmv_24h": res["active_total_gmv_24h"],
        "active_avg_roi_24h": res["active_avg_roi_24h"],
        "today_total_cost": res["today_total_cost"],
        "today_total_gmv_24h": res["today_total_gmv_24h"],
        "today_avg_roi_24h": res["today_avg_roi_24h"],
        "query_stats": res["query_stats"],
        "warnings": res["warnings"],
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    raise SystemExit(main())
