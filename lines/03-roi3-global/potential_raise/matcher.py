#!/usr/bin/env python3
"""Reverse-match organization-wide potential materials to owner's active ROI3 projects using org-wide drama Top-5 materials."""
from __future__ import annotations

import concurrent.futures
import json
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from . import config as cfg
from .collector import beijing_now, extract_drama_name, oe_api_get

_AUTH_CACHE_LOCK = threading.Lock()


def is_auth_error(exc: Exception | str) -> bool:
    s = str(exc or "").lower()
    return any(tok in s for tok in ("401", "403", "未登录", "登录失效", "token", "unauthorized", "鉴权"))


def _has_authorization_header(headers: Any) -> bool:
    if not isinstance(headers, dict):
        return False
    for k, v in headers.items():
        if str(k).lower() == "authorization" and str(v or "").strip():
            return True
    return False


def get_cached_nodj_headers(
    mon: Any,
    *,
    ttl_seconds: int = cfg.NODJ_AUTH_CACHE_TTL_SECONDS,
    force_refresh: bool = False,
    cache_path: Path = cfg.NODJ_AUTH_CACHE_PATH,
    now: datetime | None = None,
) -> tuple[dict[str, str], bool]:
    """Reuse cached 19222 nodj headers within TTL; refresh via mon.capture_auth() on miss or force_refresh."""
    cur = now or beijing_now()
    with _AUTH_CACHE_LOCK:
        from vault import dp
        if not force_refresh and cache_path.exists():
            try:
                raw = json.loads(dp(cache_path.read_bytes(),False))
                cap_txt = str(raw.get("captured_at") or "").strip()
                hdrs = raw.get("headers")
                if cap_txt and _has_authorization_header(hdrs):
                    cap_dt = datetime.fromisoformat(cap_txt)
                    if cap_dt.tzinfo is None:
                        cap_dt = cap_dt.replace(tzinfo=cur.tzinfo)
                    if (cur - cap_dt).total_seconds() < ttl_seconds:
                        return {str(k): str(v) for k, v in hdrs.items()}, True
            except Exception:
                pass
        headers = mon.capture_auth()
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache_path.with_suffix(".tmp")
            tmp.write_bytes(dp(json.dumps({"captured_at":cur.isoformat(),"headers":headers}).encode(),True))
            tmp.replace(cache_path)
        except Exception:
            pass
        return headers, False

TERMINAL_TASK_STATUSES = {"FINISH", "FINISHED", "TERMINAL", "TERMINATED", "DELETED", "UNADJUSTED", "FAILED"}
ENABLED_STATUS_TOKENS = {"PROJECT_STATUS_ENABLE", "ENABLE", "DELIVERY_OK", "PROJECT_STATUS_BUDGET_EXCEED", "启用中", "投放中"}


def normalize_material_name(name: str) -> str:
    return " ".join(str(name or "").strip().lower().split())


def is_excluded_subject(company: str, exclude_substrs: list[str] | None = None) -> bool:
    comp = str(company or "").strip()
    if not comp or not exclude_substrs:
        return False
    return any(bool(sub) and str(sub) in comp for sub in exclude_substrs)


def fetch_nodj_project_metrics_map(
    nodj_headers: dict[str, str],
    date_text: str | None = None,
    *,
    owner_keyword: str = cfg.OWNER_NOTE_KEYWORD,
    include_disabled: bool = False,
    nodj_post_fn: Callable[[str, dict[str, Any], dict[str, str]], dict[str, Any]] | None = None,
) -> dict[str, dict[str, float]]:
    """Fetch today's cost/GMV/ROI map by project_id from nodj pageProject (zero 40100)."""
    eff_post = nodj_post_fn
    if eff_post is None:
        try:
            import sys
            space_dir = str(cfg.REPO_ROOT / "lines" / "03-roi3-global")
            if space_dir not in sys.path:
                sys.path.insert(0, space_dir)
            import oe_global_monitor as mon
            eff_post = lambda p, b, h: mon.internal_post(p, b, h, attempts=1)
        except Exception:
            return {}

    dtxt = str(date_text or beijing_now().strftime("%Y-%m-%d"))
    out: dict[str, dict[str, float]] = {}
    for page in range(1, 11):
        body: dict[str, Any] = {
            "page": page,
            "pageSize": 100,
            "putBeginDate": dtxt,
            "putEndDate": dtxt,
        }
        # nodj pageProject 传双元素 statusFirst 数组会返回 total=0，包含暂停项目时不传 statusFirst
        if not include_disabled:
            body["statusFirst"] = ["PROJECT_STATUS_ENABLE"]
        try:
            resp = eff_post(
                "/api/statistics/oe/roi3/project/manager/pageProject",
                body,
                nodj_headers or {},
            )
        except Exception:
            break
        data = resp.get("data") if isinstance(resp, dict) else None
        rows = (data or {}).get("list") or (data or {}).get("records") or []
        if not rows:
            break
        for item in rows:
            pid = str(item.get("projectId") or item.get("project_id") or "").strip()
            if not pid:
                continue
            comp = str(item.get("company") or item.get("companyName") or "").strip()
            if is_excluded_subject(comp):
                continue
            pname = str(item.get("name") or item.get("projectName") or "")
            put_name = str(item.get("putAccountName") or item.get("advertiserRemark") or "")
            aname = str(item.get("advertiserName") or "")
            if owner_keyword and not any(owner_keyword in s for s in (pname, put_name, aname) if s):
                continue
            cost = round(float(item.get("allStatCostTrend") or 0.0), 2)
            gmv = round(float(item.get("allGmvTrend") or 0.0), 2)
            roi_raw = float(item.get("allRoiTrend") or 0.0)
            roi = round(roi_raw if roi_raw > 0 else ((gmv / cost) if cost > 0 else 0.0), 2)
            out[pid] = {
                "project_cost_today": cost,
                "project_gmv_today": gmv,
                "project_roi_today": roi,
            }
        if len(rows) < 100:
            break
    return out


def fetch_nodj_roi3_projects_by_drama(
    drama_name: str,
    nodj_headers: dict[str, str],
    *,
    owner_keyword: str = cfg.OWNER_NOTE_KEYWORD,
    nodj_post_fn: Callable[[str, dict[str, Any], dict[str, str]], dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Query nodj /api/auto/roi3/mt/project/page by drama name to get ALL owner's enabled ROI3 projects."""
    if nodj_post_fn is None:
        import sys
        space_dir = str(cfg.REPO_ROOT / "lines" / "03-roi3-global")
        if space_dir not in sys.path:
            sys.path.insert(0, space_dir)
        import oe_global_monitor as mon
        nodj_post_fn = mon.internal_post

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for page in range(1, 11):
        body = {
            "page": page,
            "pageSize": 100,
            "batchVideoNameExact": False,
            "batchVideoNameList": [str(drama_name)],
            "originName": str(drama_name),
        }
        payload = nodj_post_fn("/api/auto/roi3/mt/project/page", body, nodj_headers)
        data = payload.get("data")
        items = data if isinstance(data, list) else ((data or {}).get("list") or (data or {}).get("records") or [])
        total = int((data or {}).get("total") or payload.get("total") or len(items)) if isinstance(data, dict) else len(items)
        for item in items:
            pid = str(item.get("projectId") or item.get("project_id") or "").strip()
            aid = str(item.get("advertiserId") or item.get("advertiser_id") or "").strip()
            if not pid or not aid or pid in seen:
                continue
            st = str(item.get("statusFirst") or item.get("status_first") or item.get("status") or "").strip()
            st_upper = st.upper()
            if st and (st not in ENABLED_STATUS_TOKENS) and not ("ENABLE" in st_upper and "DISABLE" not in st_upper and "DELETE" not in st_upper):
                continue
            comp = str(item.get("company") or item.get("companyName") or "").strip()
            if is_excluded_subject(comp):
                continue
            pname = str(item.get("projectName") or item.get("name") or "")
            aname = str(item.get("advertiserName") or item.get("accountName") or "")
            remark = str(item.get("advertiserRemark") or item.get("remark") or item.get("userName") or "")
            if owner_keyword and not any(owner_keyword in s for s in (pname, remark, aname) if s):
                continue
            seen.add(pid)
            out.append({
                "project_id": pid,
                "project_name": pname or pid,
                "advertiser_id": aid,
                "advertiser_name": aname or aid,
                "advertiser_remark": remark,
                "aweme_name": str(item.get("awemeName") or item.get("aweme_name") or "").strip(),
                "origin_name": str(item.get("originName") or item.get("videoName") or drama_name),
                "company": comp,
                "status": st or "PROJECT_STATUS_ENABLE",
            })
        if not items or len(out) >= total or len(items) < 100:
            break
    return out


def _call_oe_api_get(
    api_get_fn: Callable[..., dict[str, Any]],
    path: str,
    params: dict[str, Any],
    token: str,
    *,
    attempts: int | None = None,
    retry_base_delay: float | None = None,
) -> dict[str, Any]:
    if api_get_fn is oe_api_get:
        kwargs: dict[str, Any] = {}
        if attempts is not None:
            kwargs["attempts"] = attempts
        if retry_base_delay is not None:
            kwargs["retry_base_delay"] = retry_base_delay
        if kwargs:
            return api_get_fn(path, params, token, **kwargs)
    return api_get_fn(path, params, token)


_EBP_MAT_NAME_CACHE: dict[str, tuple[str, str]] = {}


def fetch_ebp_material_names(
    material_ids: list[str],
    token: str,
    *,
    ebp_id: str = "",
    api_get_fn: Callable[..., dict[str, Any]] = oe_api_get,
    batch_size: int = 50,
) -> dict[str, tuple[str, str]]:
    """Batch-resolve material_id -> (material_name, create_time) via official OceanEngine EBP material list API."""
    tok = str(token or "").strip()
    clean_ids: list[str] = []
    seen_id: set[str] = set()
    for raw in (material_ids or []):
        s = str(raw or "").strip()
        if s.isdigit() and s not in seen_id:
            seen_id.add(s)
            clean_ids.append(s)
    if not tok or not clean_ids:
        return {}

    use_cache = api_get_fn is oe_api_get
    out: dict[str, tuple[str, str]] = {}
    to_query: list[str] = []
    for mid in clean_ids:
        if use_cache and mid in _EBP_MAT_NAME_CACHE:
            out[mid] = _EBP_MAT_NAME_CACHE[mid]
        else:
            to_query.append(mid)
    if not to_query:
        return out

    eff_ebp = str(ebp_id or "").strip()
    if not eff_ebp:
        try:
            eff_ebp = str(cfg.load_live_config().get("ebpId") or cfg.DEFAULTS.get("ebpId") or "").strip()
        except Exception:
            eff_ebp = ""
    if not eff_ebp:
        return out

    step = max(1, min(100, int(batch_size or 50)))
    for i in range(0, len(to_query), step):
        chunk = to_query[i:i + step]
        try:
            payload = _call_oe_api_get(
                api_get_fn,
                "/open_api/v3.0/tools/ebp/material/list/",
                {
                    "account_id": eff_ebp,
                    "account_type": "EBP",
                    "filtering": json.dumps({"material_ids": [int(x) for x in chunk]}),
                    "page": 1,
                    "page_size": len(chunk),
                },
                tok,
                attempts=2,
            )
        except Exception:
            continue
        if int(payload.get("code") or 0) != 0:
            continue
        d = payload.get("data") or {}
        inner = d.get("data") if isinstance(d.get("data"), dict) else d
        rows = inner.get("videos") or inner.get("list") or []
        for row in rows:
            if not isinstance(row, dict):
                continue
            mid = str(row.get("material_id") or "").strip()
            mname = str(row.get("material_name") or row.get("filename") or row.get("title") or "").strip()
            ctime = str(row.get("create_time") or "").strip()
            if mid and mname:
                pair = (mname, ctime)
                out[mid] = pair
                if use_cache:
                    _EBP_MAT_NAME_CACHE[mid] = pair
    return out


def fetch_project_video_materials(
    advertiser_id: str,
    project_id: str,
    token: str,
    *,
    api_get_fn: Callable[..., dict[str, Any]] = oe_api_get,
    stop_when_ids_found: set[str] | None = None,
    nodj_headers: dict[str, str] | None = None,
    date_text: str | None = None,
    nodj_post_fn: Callable[[str, dict[str, Any], dict[str, str]], dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Fetch video materials bound to one ROI3 project via oc_project/material/get, with early-stop & nodj fallback."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    target_ids = {str(x).strip() for x in (stop_when_ids_found or set()) if str(x or "").strip()}
    for page in range(1, 11):
        try:
            payload = _call_oe_api_get(
                api_get_fn,
                "/open_api/v3.0/oc_project/material/get/",
                {
                    "advertiser_id": str(advertiser_id),
                    "project_id": str(project_id),
                    "filtering": json.dumps({}),
                    "page": page,
                    "page_size": 100,
                },
                token,
                attempts=2,
            )
        except Exception:
            if out:raise RuntimeError("项目素材分页未完成")
            break
        if int(payload.get("code") or 0) != 0:
            if out:raise RuntimeError("项目素材分页未完成")
            break
        data = payload.get("data") or {}
        vlist = data.get("video_material_list") or []
        for v in vlist:
            mid = str(v.get("material_id") or "").strip()
            opt = str(v.get("material_opt_status") or "").upper()
            st_first = str(v.get("material_status_frist") or v.get("material_status_first") or "").upper()
            st_second = [str(x).upper() for x in (v.get("material_status_second") or [])]
            if not mid or mid in seen or "DELETE" in opt or "DISABLE" in opt:
                continue
            if "DISABLE" in st_first or "DELETE" in st_first:
                continue
            if any(tok in s for s in st_second for tok in ("OFFLINE_AUDIT", "REJECT", "DISABLE", "DELETE")):
                continue
            seen.add(mid)
            out.append({
                "material_id": mid,
                "material_name": str(v.get("material_name") or v.get("title") or ""),
                "create_time": str(v.get("material_create_time") or ""),
                "status": opt,
            })
        if target_ids and target_ids.issubset(seen):
            break
        page_info = data.get("page_info") or {}
        if not vlist or page >= int(page_info.get("total_page") or 1):
            break

    missing_ids = [
        str(m.get("material_id") or "").strip()
        for m in out
        if not str(m.get("material_name") or "").strip() and str(m.get("material_id") or "").strip().isdigit()
    ]
    if missing_ids and token:
        ebp_map = fetch_ebp_material_names(missing_ids, token, api_get_fn=api_get_fn)
        if ebp_map:
            for item in out:
                if not str(item.get("material_name") or "").strip():
                    item_mid = str(item.get("material_id") or "").strip()
                    if item_mid in ebp_map:
                        item["material_name"] = ebp_map[item_mid][0]
                        if not item.get("create_time") and ebp_map[item_mid][1]:
                            item["create_time"] = ebp_map[item_mid][1]

    need_names = bool(out) and any(not str(m.get("material_name") or "").strip() for m in out)
    if (not out or need_names) and (nodj_headers or nodj_post_fn is not None):
        eff_post = nodj_post_fn
        if eff_post is None and nodj_headers:
            try:
                import sys
                space_dir = str(cfg.REPO_ROOT / "lines" / "03-roi3-global")
                if space_dir not in sys.path:
                    sys.path.insert(0, space_dir)
                import oe_global_monitor as mon
                eff_post = lambda p, b, h: mon.internal_post(p, b, h, attempts=1)
            except Exception:
                eff_post = None
        if eff_post is not None:
            dtxt = str(date_text or beijing_now().strftime("%Y-%m-%d"))
            name_by_mid: dict[str, str] = {}
            ctime_by_mid: dict[str, str] = {}
            for page in range(1, 6):
                try:
                    resp = eff_post(
                        "/api/statistics/oe/roi3/project/manager/materialRaise/materials",
                        {"projectId": str(project_id), "page": page, "pageSize": 100, "putBeginDate": dtxt, "putEndDate": dtxt},
                        nodj_headers or {},
                    )
                    data = resp.get("data") or []
                    rows = data if isinstance(data, list) else (data.get("list") or [])
                    for row in rows:
                        mid = str(row.get("materialId") or row.get("material_id") or "").strip()
                        if not mid:
                            continue
                        mname = str(row.get("materialName") or row.get("material_name") or "").strip()
                        ctime = str(row.get("createTime") or row.get("material_create_time") or "").strip()
                        if need_names:
                            if mname:
                                name_by_mid[mid] = mname
                            if ctime:
                                ctime_by_mid[mid] = ctime
                        elif mid not in seen:
                            seen.add(mid)
                            out.append({
                                "material_id": mid,
                                "material_name": mname,
                                "create_time": ctime,
                                "status": "",
                            })
                    if need_names:
                        for item in out:
                            if not str(item.get("material_name") or "").strip():
                                item_mid = str(item.get("material_id") or "")
                                if item_mid in name_by_mid:
                                    item["material_name"] = name_by_mid[item_mid]
                                if not item.get("create_time") and item_mid in ctime_by_mid:
                                    item["create_time"] = ctime_by_mid[item_mid]
                        if all(str(item.get("material_name") or "").strip() for item in out) or len(rows) < 100:
                            break
                    elif (target_ids and target_ids.issubset(seen)) or len(rows) < 100:
                        break
                except Exception:
                    if out and not need_names:raise RuntimeError("投放项目素材分页未完成")
                    break
    return out


_STATUS_SECOND_LABEL_MAP: dict[str, str] = {
    "TASK_REACHED_REGULATION_DURATION": "任务已达调控时长",
    "TASK_REACHED_BUDGET": "任务已达起量预算",
    "REACH_RAISE_BUDGET": "任务已达起量预算",
    "TASK_REACHED_RAISE_BUDGET": "任务已达起量预算",
    "MANUAL_STOP": "手动终止",
    "USER_STOP": "手动终止",
    "MANUAL_TERMINATE": "手动终止",
    "ADJUST_DELETED": "任务已删除",
    "TASK_DELETED": "任务已删除",
    "PROJECT_STOP": "项目暂停",
    "PROJECT_DISABLE": "项目已暂停",
    "PROJECT_DELETED": "项目已删除",
    "MATERIAL_DISABLE": "素材不可投",
    "MATERIAL_REJECT": "素材审核不通过",
    "NO_AVAILABLE_MATERIAL": "无可用素材",
}


def normalize_official_raise_task_row(row: dict[str, Any]) -> dict[str, Any]:
    """Normalize official nested raise_info rows and nodj flat rows into unified task dicts."""
    if not isinstance(row, dict):
        return {}
    ri = row.get("raise_info") if isinstance(row.get("raise_info"), dict) else {}

    sid = str(row.get("scheduleId") or row.get("schedule_id") or "").strip()
    sname = str(ri.get("schedule_name") or row.get("scheduleName") or row.get("schedule_name") or row.get("task_name") or "").strip()
    st_first = str(row.get("material_adjust_status_first") or row.get("statusFirst") or row.get("status") or "").strip()
    st_first_name = str(row.get("statusFirstName") or "").strip()

    raw_sec_names = row.get("statusSecondNames")
    if isinstance(raw_sec_names, list) and raw_sec_names:
        sec_names = [str(x).strip() for x in raw_sec_names if str(x or "").strip()]
    else:
        raw_sec_codes = row.get("material_adjust_status_second") or row.get("end_reasons") or []
        sec_names = []
        if isinstance(raw_sec_codes, list):
            for c in raw_sec_codes:
                code_str = str(c or "").strip()
                if code_str:
                    sec_names.append(_STATUS_SECOND_LABEL_MAP.get(code_str.upper(), code_str))

    mtype = str(row.get("materials_type") or row.get("materialsType") or ri.get("materials_type") or "").strip()
    raw_mids = row.get("material_ids") or row.get("materialIds") or ri.get("material_ids") or []
    mids: list[str] = []
    if isinstance(raw_mids, list):
        for item in raw_mids:
            if isinstance(item, dict):
                val = str(item.get("materialId") or item.get("material_id") or item.get("id") or "").strip()
            else:
                val = str(item or "").strip()
            if val:
                mids.append(val)

    budget_val = ri.get("raise_budget") if ri.get("raise_budget") is not None else (
        row.get("raiseBudget") if row.get("raiseBudget") is not None else row.get("raise_budget")
    )
    dur_val = ri.get("adjust_duration") if ri.get("adjust_duration") is not None else (
        row.get("adjustDuration") if row.get("adjustDuration") is not None else row.get("adjust_duration")
    )
    sw_raw = ri.get("adjust_material_switch") or row.get("adjustMaterialSwitch") or row.get("adjust_material_switch") or "OFF"
    switch_val = "ON" if str(sw_raw).strip().upper() == "ON" else "OFF"

    start_t = str(ri.get("start_time") or row.get("startTime") or row.get("start_time") or "").strip()
    plan_end = str(ri.get("plan_end_time") or row.get("planEndTime") or row.get("plan_end_time") or "").strip()
    real_end_raw = ri.get("real_end_time") if ri.get("real_end_time") is not None else (
        row.get("realEndTime") if row.get("realEndTime") is not None else row.get("real_end_time")
    )
    real_end = "" if real_end_raw is None else str(real_end_raw).strip()

    out = dict(row)
    out.update({
        "scheduleId": sid,
        "schedule_id": sid,
        "scheduleName": sname,
        "schedule_name": sname,
        "statusFirst": st_first,
        "material_adjust_status_first": st_first,
        "statusFirstName": st_first_name,
        "statusSecondNames": sec_names,
        "materialsType": mtype,
        "materials_type": mtype,
        "materialIds": mids,
        "material_ids": mids,
        "raiseBudget": budget_val,
        "raise_budget": budget_val,
        "adjustDuration": dur_val,
        "adjust_duration": dur_val,
        "adjustMaterialSwitch": switch_val,
        "adjust_material_switch": switch_val,
        "startTime": start_t,
        "start_time": start_t,
        "planEndTime": plan_end,
        "plan_end_time": plan_end,
        "realEndTime": real_end,
        "real_end_time": real_end,
    })
    if "project_id" in row and row.get("project_id") is not None:
        out["project_id"] = str(row.get("project_id")).strip()
    return out


def fetch_project_raise_tasks_official(
    advertiser_id: str,
    project_id: str,
    token: str,
    *,
    include_deleted: bool = True,
    api_get_fn: Callable[..., dict[str, Any]] = oe_api_get,
    attempts: int = 2,
    page_size: int = 100,
    retry_base_delay: float = 1.5,
) -> list[dict[str, Any]]:
    """Query project's material raise tasks via official OpenAPI (ALL_INCLUDE_DELETED by default)."""
    aid = str(advertiser_id or "").strip()
    pid = str(project_id or "").strip()
    tok = str(token or "").strip()
    if not aid or not pid or not tok:
        raise RuntimeError("缺少巨量官方查询必要参数")

    filtering: dict[str, Any] = {"project_id": int(pid) if pid.isdigit() else pid}
    if include_deleted:
        filtering["material_adjust_status_first"] = "ALL_INCLUDE_DELETED"

    def _query_page(page_num: int) -> dict[str, Any]:
        payload = _call_oe_api_get(
            api_get_fn,
            "/open_api/v3.0/oc_project/tools_material_raise/get/",
            {
                "advertiser_id": aid,
                "filtering": json.dumps(filtering),
                "page": page_num,
                "page_size": page_size,
            },
            tok,
            attempts=attempts,
            retry_base_delay=retry_base_delay,
        )
        code = int(payload.get("code") or 0)
        if code != 0:
            raise RuntimeError(f"巨量官方起量查询失败 {code}: {payload.get('message')}")
        data = payload.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("list"), list):
            raise RuntimeError("巨量官方起量查询返回结构缺少 list")
        return data

    first_data = _query_page(1)
    all_rows: list[dict[str, Any]] = list(first_data.get("list") or [])
    total_page = int((first_data.get("page_info") or {}).get("total_page") or 1)
    if total_page > 1:
        tail_pages = [p for p in (total_page - 1, total_page) if p > 1]
        for pno in tail_pages:
            p_data = _query_page(pno)
            all_rows.extend(p_data.get("list") or [])

    out: list[dict[str, Any]] = []
    seen_sids: set[str] = set()
    for raw in all_rows:
        norm = normalize_official_raise_task_row(raw)
        sid = str(norm.get("schedule_id") or "").strip()
        if sid:
            if sid in seen_sids:
                continue
            seen_sids.add(sid)
        out.append(norm)
    return out


def _is_task_row_active(row: dict[str, Any], now: datetime) -> bool:
    if not isinstance(row, dict):
        return False
    real_end = str(
        row.get("realEndTime")
        or row.get("real_end_time")
        or (row.get("raise_info") or {}).get("real_end_time")
        or ""
    ).strip()
    if real_end:
        return False
    status = str(
        row.get("material_adjust_status_first")
        or row.get("statusFirst")
        or row.get("status")
        or ""
    ).strip().upper()
    if status in TERMINAL_TASK_STATUSES or status in {"STOP", "STOPPED"}:
        return False
    end_txt = str(
        row.get("planEndTime")
        or row.get("plan_end_time")
        or (row.get("raise_info") or {}).get("plan_end_time")
        or ""
    ).strip()
    if end_txt:
        try:
            end_dt = datetime.fromisoformat(end_txt.replace(" ", "T"))
            if end_dt.tzinfo is None:
                end_dt = end_dt.replace(tzinfo=now.tzinfo)
            if end_dt <= now:
                return False
        except Exception:
            pass
    return bool(status or row.get("raise_info") or row.get("scheduleId") or row.get("schedule_id"))


def fetch_active_raise_tasks(
    advertiser_id: str,
    project_id: str,
    token: str,
    *,
    nodj_headers: dict[str, str] | None = None,
    date_text: str | None = None,
    api_get_fn: Callable[..., dict[str, Any]] = oe_api_get,
    nodj_post_fn: Callable[[str, dict[str, Any], dict[str, str]], dict[str, Any]] | None = None,
    now: datetime | None = None,
    prefer_official: bool = True,
    attempts: int = 2,
) -> tuple[list[dict[str, Any]], str]:
    """Fetch currently active/ADJUSTING material raise tasks (official OpenAPI first, nodj fallback)."""
    cur = now or beijing_now()
    pid = str(project_id or "").strip()
    aid = str(advertiser_id or "").strip()
    tok = str(token or "").strip()
    dtxt = str(date_text or cur.strftime("%Y-%m-%d"))

    def _try_official() -> tuple[list[dict[str, Any]], str] | None:
        if not (aid and pid and tok):
            return None
        try:
            filtering = {
                "project_id": int(pid) if pid.isdigit() else pid,
                "material_adjust_status_first": "ADJUSTING",
            }
            payload = _call_oe_api_get(
                api_get_fn,
                "/open_api/v3.0/oc_project/tools_material_raise/get/",
                {
                    "advertiser_id": aid,
                    "filtering": json.dumps(filtering),
                    "page": 1,
                    "page_size": 50,
                },
                tok,
                attempts=attempts,
                retry_base_delay=1.5,
            )
            data = payload.get("data")
            if int(payload.get("code") or 0) == 0 and isinstance(data, dict) and isinstance(data.get("list"), list):
                rows = [normalize_official_raise_task_row(r) for r in (data.get("list") or [])]
                return [row for row in rows if _is_task_row_active(row, cur)], "official"
        except Exception:
            pass
        return None

    def _try_nodj() -> tuple[list[dict[str, Any]], str] | None:
        eff_nodj_post = nodj_post_fn
        if eff_nodj_post is None and nodj_headers:
            try:
                import sys
                space_dir = str(cfg.REPO_ROOT / "lines" / "03-roi3-global")
                if space_dir not in sys.path:
                    sys.path.insert(0, space_dir)
                import oe_global_monitor as mon
                eff_nodj_post = lambda p, b, h: mon.internal_post(p, b, h, attempts=1)
            except Exception:
                eff_nodj_post = None
        if eff_nodj_post is not None and pid:
            try:
                resp = eff_nodj_post(
                    "/api/statistics/oe/roi3/project/manager/materialRaise/tasks",
                    {"projectId": pid, "putBeginDate": dtxt, "putEndDate": dtxt},
                    nodj_headers or {},
                )
                if int(resp.get("code") or 0) == 0:
                    data = resp.get("data") or []
                    raw_rows = data if isinstance(data, list) else (data.get("list") or [])
                    rows = [normalize_official_raise_task_row(r) for r in raw_rows]
                    return [row for row in rows if _is_task_row_active(row, cur)], "nodj"
            except Exception:
                pass
        return None

    order = (_try_official, _try_nodj) if prefer_official else (_try_nodj, _try_official)
    for fn in order:
        res = fn()
        if res is not None:
            return res

    return [], "error"


def check_active_raise_task_status(
    advertiser_id: str,
    project_id: str,
    token: str,
    *,
    nodj_headers: dict[str, str] | None = None,
    date_text: str | None = None,
    api_get_fn: Callable[..., dict[str, Any]] = oe_api_get,
    nodj_post_fn: Callable[[str, dict[str, Any], dict[str, str]], dict[str, Any]] | None = None,
    now: datetime | None = None,
    prefer_official: bool = True,
) -> tuple[bool, str]:
    """Check if project has an active raise task (official OpenAPI first, nodj fallback)."""
    rows, src = fetch_active_raise_tasks(
        advertiser_id,
        project_id,
        token,
        nodj_headers=nodj_headers,
        date_text=date_text,
        api_get_fn=api_get_fn,
        nodj_post_fn=nodj_post_fn,
        now=now,
        prefer_official=prefer_official,
    )
    return bool(rows), src


def has_active_raise_task(
    advertiser_id: str,
    project_id: str,
    token: str,
    *,
    nodj_headers: dict[str, str] | None = None,
    date_text: str | None = None,
    api_get_fn: Callable[..., dict[str, Any]] = oe_api_get,
    nodj_post_fn: Callable[[str, dict[str, Any], dict[str, str]], dict[str, Any]] | None = None,
    now: datetime | None = None,
    prefer_official: bool = True,
) -> bool:
    """Return True if project currently has an active/ADJUSTING material raise task."""
    active, _ = check_active_raise_task_status(
        advertiser_id,
        project_id,
        token,
        nodj_headers=nodj_headers,
        date_text=date_text,
        api_get_fn=api_get_fn,
        nodj_post_fn=nodj_post_fn,
        now=now,
        prefer_official=prefer_official,
    )
    return active


def build_owner_inventory_for_dramas(
    dramas: list[str],
    nodj_headers: dict[str, str],
    token: str,
    *,
    owner_keyword: str = cfg.OWNER_NOTE_KEYWORD,
    max_workers: int = cfg.API_MAX_WORKERS,
    nodj_post_fn: Callable[[str, dict[str, Any], dict[str, str]], dict[str, Any]] | None = None,
    api_get_fn: Callable[..., dict[str, Any]] = oe_api_get,
    project_check=None,
    on_problem=None,
) -> list[dict[str, Any]]:
    """Query nodj ROI3 global projects by drama name, then fetch bound video materials via OE OpenAPI."""
    raw_projects: list[dict[str, Any]] = []
    seen_pid: set[str] = set()
    for d in sorted({str(x).strip() for x in dramas if str(x).strip() and str(x).strip() != "未知剧目"}):
        for p in fetch_nodj_roi3_projects_by_drama(d, nodj_headers, owner_keyword=owner_keyword, nodj_post_fn=nodj_post_fn):
            if p["project_id"] not in seen_pid:
                seen_pid.add(p["project_id"])
                if project_check is None or project_check(p):
                    raw_projects.append(p)
    if not raw_projects:
        return []

    metrics_map = fetch_nodj_project_metrics_map(
        nodj_headers,
        owner_keyword=owner_keyword,
        nodj_post_fn=nodj_post_fn,
    )
    for rp in raw_projects:
        m = metrics_map.get(str(rp.get("project_id") or ""))
        if m:
            if not float(rp.get("project_cost_today") or 0):
                rp["project_cost_today"] = m["project_cost_today"]
            if not float(rp.get("project_gmv_today") or 0):
                rp["project_gmv_today"] = m["project_gmv_today"]
            if not float(rp.get("project_roi_today") or 0):
                rp["project_roi_today"] = m["project_roi_today"]

    def _hydrate_project(p: dict[str, Any]) -> dict[str, Any] | None:
        aid, pid = p["advertiser_id"], p["project_id"]
        try:
            mats = fetch_project_video_materials(
                aid, pid, token,
                api_get_fn=api_get_fn,
                nodj_headers=nodj_headers,
                nodj_post_fn=nodj_post_fn,
            )
        except Exception:
            if on_problem is None:raise
            on_problem(p,"项目素材查询失败")
            return None
        if not mats:
            if on_problem:on_problem(p,"未读取到可用的项目素材")
            return None
        hydrated = dict(p)
        hydrated["materials"] = mats
        return hydrated

    projects: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
        for res in pool.map(_hydrate_project, raw_projects):
            if res:
                projects.append(res)
    return projects


def select_org_drama_top5_materials(
    org_drama_ranked: list[dict[str, Any]],
    project_materials: list[dict[str, Any]],
    *,
    top_k: int = cfg.ORG_DRAMA_TOP_K,
    bad_material_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Select top-K materials of the same drama across the organization that are bound in target project."""
    bad = bad_material_ids or set()
    avail_by_mid = {str(m["material_id"]): m for m in project_materials if str(m.get("material_id") or "") not in bad}
    avail_by_name = {
        normalize_material_name(m.get("material_name") or ""): m
        for m in avail_by_mid.values()
        if normalize_material_name(m.get("material_name") or "")
    }

    selected: list[dict[str, Any]] = []
    seen: set[str] = set()
    for org_m in org_drama_ranked:
        if len(selected) >= top_k:
            break
        mid = str(org_m.get("material_id") or "")
        proj_m = avail_by_mid.get(mid)
        if not proj_m:
            norm = normalize_material_name(org_m.get("material_name") or "")
            if norm and norm in avail_by_name:
                proj_m = avail_by_name[norm]
                mid = str(proj_m["material_id"])
        if not proj_m or mid in seen:
            continue
        seen.add(mid)
        selected.append({
            "material_id": mid,
            "material_name": org_m.get("material_name") or proj_m.get("material_name") or mid,
            "source": "potential" if org_m.get("hit_tags") else "org_drama_top5",
            "lines": org_m.get("lines") or [],
            "org_gmv_today": float(org_m.get("org_gmv_today") or 0.0),
            "org_cost_today": float(org_m.get("org_cost_today") or 0.0),
            "org_univ_cost_today": float(org_m.get("org_univ_cost_today") or 0.0),
            "org_roi_today": float(org_m.get("org_roi_today") or 0.0),
            "org_score_today": float(org_m.get("org_score_today") or org_m.get("org_gmv_today") or 0.0),
            "gmv_1h_delta": float(org_m.get("gmv_1h_delta") or 0.0),
            "hit_tags": org_m.get("hit_tags") or [],
        })
    return selected


def match_and_group_by_drama(
    potential_materials: list[dict[str, Any]],
    owner_projects: list[dict[str, Any]],
    *,
    org_by_drama: dict[str, list[dict[str, Any]]] | None = None,
    top_k: int = cfg.ORG_DRAMA_TOP_K,
    bad_materials_by_project: dict[str, set[str]] | None = None,
    active_task_checker: Callable[[str, str], bool] | None = None,
    active_materials_checker: Callable[[str, str, list[dict[str, Any]]], tuple[list[dict[str, Any]], list[str], bool]] | None = None,
    project_quota_map: dict[str, dict[str, Any]] | None = None,
    locked_skipped_out: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Reverse-match potential materials to owner's active ROI3 projects and select org-wide drama Top-5 materials."""
    pot_by_mid = {str(p["material_id"]): p for p in potential_materials}
    pot_by_name = {
        normalize_material_name(p.get("material_name") or ""): p
        for p in potential_materials
        if normalize_material_name(p.get("material_name") or "") and str(p.get("material_name") or "").strip() != "-"
    }
    bad_map = bad_materials_by_project or {}
    org_drama_map = org_by_drama or {}
    bundles: dict[str, dict[str, Any]] = {}

    quota_map = project_quota_map or {}
    for proj in owner_projects:
        pid = str(proj["project_id"])
        aid = str(proj["advertiser_id"])
        q_info = quota_map.get(pid) or {}
        if q_info.get("locked"):
            if locked_skipped_out is not None:
                locked_skipped_out.append({
                    "project_id": pid,
                    "project_name": proj.get("project_name") or pid,
                    "advertiser_id": aid,
                    "aweme_name": str(proj.get("aweme_name") or ""),
                    "lock_reason": q_info.get("lockReason") or "近7天已删除4个在投素材起量任务",
                    "expires_at": q_info.get("expiresAt") or "",
                    "delete_count_7d": int(q_info.get("effectiveDeleteCount") or 4),
                })
            continue
        bad_set = bad_map.get(pid) or set()
        proj_mats = proj.get("materials") or []

        matched_pots: list[dict[str, Any]] = []
        matched_mids: set[str] = set()
        for pm in proj_mats:
            mid = str(pm.get("material_id") or "")
            if not mid or mid in bad_set:
                continue
            hit = pot_by_mid.get(mid)
            if not hit:
                norm = normalize_material_name(pm.get("material_name") or "")
                if norm and norm in pot_by_name:
                    hit = dict(pot_by_name[norm])
                    hit["material_id"] = mid
            if hit and mid not in matched_mids:
                matched_mids.add(mid)
                matched_pots.append(hit)

        if not matched_pots:
            continue
        if active_task_checker and active_task_checker(aid, pid):
            continue

        # Build org-wide same-drama candidate pool (all materials of this drama ranked desc)
        pot_drama_key = str(matched_pots[0].get("drama_name") or "")
        org_ranked = list(org_drama_map.get(pot_drama_key) or [])
        if not org_ranked:
            org_ranked = sorted(
                matched_pots,
                key=lambda x: (float(x.get("org_score_today") or x.get("org_gmv_today") or 0), float(x.get("gmv_1h_delta") or 0)),
                reverse=True,
            )
        selected_mats = select_org_drama_top5_materials(org_ranked, proj_mats, top_k=top_k, bad_material_ids=bad_set)
        if not selected_mats:
            continue
        active_conflict_ids: list[str] = []
        if active_materials_checker:
            kept_mats, active_conflict_ids, skip_whole = active_materials_checker(aid, pid, selected_mats)
            if skip_whole or not kept_mats:
                continue
            selected_mats = kept_mats

        drama = str(proj.get("origin_name") or "").strip() or extract_drama_name(
            matched_pots[0].get("material_name") or "",
            project_name=proj.get("project_name") or matched_pots[0].get("project_name") or "",
        )
        bundle = bundles.setdefault(drama, {
            "drama_name": drama,
            "potential_materials": {},
            "org_top5_materials": org_ranked[:top_k],
            "targets": [],
        })
        for mp in matched_pots:
            bundle["potential_materials"][str(mp["material_id"])] = mp
        del_cnt_7d = int(q_info.get("effectiveDeleteCount") or q_info.get("deleteCount7d") or 0)
        bundle["targets"].append({
            "project_id": pid,
            "project_name": proj.get("project_name") or pid,
            "advertiser_id": aid,
            "advertiser_name": proj.get("advertiser_name") or aid,
            "aweme_name": str(proj.get("aweme_name") or ""),
            "project_cost_today": round(float(proj.get("project_cost_today") or 0.0), 2),
            "project_gmv_today": round(float(proj.get("project_gmv_today") or 0.0), 2),
            "project_roi_today": round(float(proj.get("project_roi_today") or 0.0), 2),
            "delete_count_7d": del_cnt_7d,
            "delete_quota_limit": 4,
            "matched_potential_ids": [str(x["material_id"]) for x in matched_pots],
            "active_conflict_material_ids": active_conflict_ids,
            "materials": selected_mats,
        })

    result: list[dict[str, Any]] = []
    for drama, b in bundles.items():
        pots = sorted(
            b["potential_materials"].values(),
            key=lambda x: (float(x.get("org_score_today") or x.get("org_gmv_today") or 0), float(x.get("gmv_1h_delta") or 0)),
            reverse=True,
        )
        result.append({
            "drama_name": drama,
            "potential_materials": pots,
            "org_top5_materials": b["org_top5_materials"],
            "targets": b["targets"],
            "target_count": len(b["targets"]),
            "max_org_score": max((float(x.get("org_score_today") or x.get("org_gmv_today") or 0) for x in pots), default=0.0),
            "max_org_cost": max((float(x.get("org_cost_today") or x.get("org_score_today") or 0) for x in pots), default=0.0),
            "max_org_gmv": max((float(x.get("org_gmv_today") or 0) for x in pots), default=0.0),
            "top_org_roi": float((pots[0].get("org_roi_today") if pots else 0.0) or 0.0),
            "max_1h_delta": max((float(x.get("gmv_1h_delta") or 0) for x in pots), default=0.0),
        })
    result.sort(key=lambda x: (x["max_org_score"], x["max_1h_delta"]), reverse=True)
    return result
