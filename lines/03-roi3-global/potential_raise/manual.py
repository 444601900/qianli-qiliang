#!/usr/bin/env python3
"""Manual potential-raise preview & card/direct dispatch with selectable strategy, aweme filter, and explore switch."""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from . import callback, config as cfg, matcher
from .cards import build_multi_drama_form_card
from .collector import beijing_now, read_primary_access_token

STRATEGY_LABELS: dict[str, str] = {
    "org_top_k": "全组织同剧 Top K 交集",
    "project_gmv_top_k": "项目自身今日产出 Top K",
    "latest_k": "项目最新上传 Top K",
    "specified": "指定素材 ID / 名称关键词",
}

EXISTING_TASK_POLICY_LABELS: dict[str, str] = {
    "keep_and_coexist": "不停旧任务，冲突素材自动跳过（默认）",
    "stop_and_replace": "停旧开新（关停老任务，并开启新任务）",
    "skip": "跳过已有起量任务的项目",
    "auto": "不停旧任务，冲突素材自动跳过",
}

_AWEME_FROM_PROJ_RE = re.compile(r"_([^_#]+)#\d{8}$")


def _resolve_existing_task_policy(payload: dict[str, Any]) -> str:
    raw = str(payload.get("existing_task_policy") or payload.get("existingTaskPolicy") or "").strip()
    if raw in EXISTING_TASK_POLICY_LABELS:
        return raw
    ro = payload.get("raise_options") or payload.get("raiseOptions") or {}
    if isinstance(ro, dict) and ro.get("stop_existing_tasks") is True:
        return "stop_and_replace"
    if isinstance(ro, dict) and ro.get("stopExistingTasks") is True:
        return "stop_and_replace"
    if "skip_active_task" in payload or "skipActiveTask" in payload:
        skip_val = payload.get("skip_active_task", payload.get("skipActiveTask"))
        if skip_val is True:
            return "skip"
        if skip_val is False and isinstance(ro, dict) and ro.get("stop_existing_tasks") is False:
            return "keep_and_coexist"
    cfg_policy = str(cfg.load_live_config().get("existingTaskPolicy") or "keep_and_coexist").strip()
    return cfg_policy if cfg_policy in EXISTING_TASK_POLICY_LABELS else "keep_and_coexist"


def normalize_raise_options(raw_opts: dict[str, Any] | None = None, live_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Normalize raise options and enforce >= 3h rule when adjustMaterialSwitch is ON."""
    c = live_cfg or cfg.load_live_config()
    opts = raw_opts if isinstance(raw_opts, dict) else {}
    sw = str(opts.get("adjust_material_switch") or opts.get("adjustMaterialSwitch") or "OFF").strip().upper()
    if sw not in ("ON", "OFF"):
        sw = "OFF"

    raw_budget = opts.get("budget")
    if raw_budget is None or raw_budget == "":
        budget = float(c.get("exploreRaiseBudget") or cfg.EXPLORE_RAISE_BUDGET) if sw == "ON" else float(c.get("raiseBudget") or cfg.RAISE_BUDGET)
    else:
        budget = float(raw_budget)
    if budget < 50 or budget > 9999999:
        raise ValueError("起量预算须在 50 ~ 9999999 元之间")

    raw_hours = opts.get("hours")
    if raw_hours is None or raw_hours == "":
        hours = float(c.get("exploreRaiseHours") or cfg.EXPLORE_RAISE_HOURS) if sw == "ON" else float(c.get("raiseHours") or cfg.RAISE_HOURS)
    else:
        hours = float(raw_hours)
    if sw == "ON" and hours < 3.0:
        raise ValueError("开启放量探索版时，调控时长最低 3 小时")
    if hours <= 0 or hours > 168:
        raise ValueError("调控时长须在 0.5 ~ 168 小时之间")

    policy = str(opts.get("existing_task_policy") or opts.get("existingTaskPolicy") or c.get("existingTaskPolicy") or "keep_and_coexist").strip()
    if "stop_existing_tasks" in opts or "stopExistingTasks" in opts:
        stop_existing = bool(opts.get("stop_existing_tasks", opts.get("stopExistingTasks")))
    elif policy == "stop_and_replace":
        stop_existing = True
    else:
        stop_existing = False

    is_test_tier = bool(opts.get("is_test_tier") or opts.get("isTestTier"))
    return {
        "adjust_material_switch": sw,
        "budget": budget,
        "hours": hours,
        "intensity_label": "放量探索：开启" if sw == "ON" else "放量探索：关闭",
        "existing_task_policy": policy if policy in EXISTING_TASK_POLICY_LABELS else "keep_and_coexist",
        "stop_existing_tasks": stop_existing,
        "is_test_tier": is_test_tier,
    }


def extract_aweme_name(project: dict[str, Any]) -> str:
    direct = str(project.get("aweme_name") or project.get("awemeName") or "").strip()
    if direct:
        return direct
    pname = str(project.get("project_name") or project.get("projectName") or "").strip()
    m = _AWEME_FROM_PROJ_RE.search(pname)
    return m.group(1).strip() if m and m.group(1) else ""


def filter_projects_by_aweme(
    projects: list[dict[str, Any]],
    aweme_names: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Filter projects by selected aweme names/keywords while always enforcing excluded subject guard."""
    raw_filters = [str(x or "").strip() for x in (aweme_names or []) if str(x or "").strip()]
    use_all = not raw_filters or any(x.upper() == "ALL" or x == "全部" for x in raw_filters)

    out: list[dict[str, Any]] = []
    for p in projects or []:
        comp = str(p.get("company") or p.get("companyName") or "").strip()
        if matcher.is_excluded_subject(comp):
            continue
        aw = extract_aweme_name(p)
        if not use_all:
            if not aw or not any(kw in aw or aw == kw for kw in raw_filters):
                continue
        item = dict(p)
        if aw and not item.get("aweme_name"):
            item["aweme_name"] = aw
        out.append(item)
    return out


def _parse_specified_tokens(raw: Any) -> list[str]:
    if isinstance(raw, list):
        parts = [str(x or "").strip() for x in raw]
    else:
        parts = re.split(r"[,，、\s\n\r;；]+", str(raw or ""))
    seen: set[str] = set()
    tokens: list[str] = []
    for t in parts:
        if t and t not in seen:
            seen.add(t)
            tokens.append(t)
    return tokens


def select_materials_by_strategy(
    strategy: str,
    project_materials: list[dict[str, Any]],
    *,
    top_k: int = 5,
    org_ranked: list[dict[str, Any]] | None = None,
    project_gmv_map: dict[str, float] | None = None,
    specified_materials: Any = None,
) -> list[dict[str, Any]]:
    """Select materials for one project according to the chosen strategy."""
    st = str(strategy or "org_top_k").strip()
    k = max(1, min(20, int(top_k or 5)))
    mats = [dict(m) for m in (project_materials or []) if m and str(m.get("material_id") or "").strip()]
    if not mats:
        return []

    if st == "org_top_k":
        ranked = list(org_ranked or [])
        if not ranked:
            return []
        return matcher.select_org_drama_top5_materials(ranked, mats, top_k=k)

    if st == "project_gmv_top_k":
        gmap = project_gmv_map or {}
        scored = []
        has_positive = False
        for m in mats:
            mid = str(m.get("material_id") or "")
            gmv = float(gmap.get(mid) or m.get("gmv_today") or m.get("org_score_today") or 0.0)
            if gmv > 0:
                has_positive = True
            scored.append((gmv, str(m.get("create_time") or ""), m))
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        out = []
        for gmv, _, m in scored[:k]:
            out.append({
                "material_id": str(m["material_id"]),
                "material_name": str(m.get("material_name") or m["material_id"]),
                "source": "project_gmv_top_k" if has_positive else "latest_fallback",
                "org_gmv_today": gmv,
                "org_score_today": gmv,
                "gmv_1h_delta": 0.0,
                "hit_tags": [],
            })
        return out

    if st == "latest_k":
        ordered = sorted(mats, key=lambda m: str(m.get("create_time") or ""), reverse=True)
        return [
            {
                "material_id": str(m["material_id"]),
                "material_name": str(m.get("material_name") or m["material_id"]),
                "source": "latest_k",
                "org_gmv_today": float(m.get("gmv_today") or 0.0),
                "org_score_today": float(m.get("gmv_today") or 0.0),
                "gmv_1h_delta": 0.0,
                "hit_tags": [],
            }
            for m in ordered[:k]
        ]

    if st == "specified":
        tokens = _parse_specified_tokens(specified_materials)
        if not tokens:
            return []
        selected: list[dict[str, Any]] = []
        seen: set[str] = set()
        for tok in tokens:
            tok_lower = tok.lower()
            for m in mats:
                mid = str(m.get("material_id") or "")
                mname = str(m.get("material_name") or "")
                if mid in seen:
                    continue
                if mid == tok or (tok_lower and tok_lower in mname.lower()):
                    seen.add(mid)
                    selected.append({
                        "material_id": mid,
                        "material_name": mname or mid,
                        "source": "specified",
                        "org_gmv_today": float(m.get("gmv_today") or 0.0),
                        "org_score_today": float(m.get("gmv_today") or 0.0),
                        "gmv_1h_delta": 0.0,
                        "hit_tags": [],
                    })
                    if len(selected) >= 100:
                        return selected
        return selected

    raise ValueError(f"不支持的素材选用逻辑: {st}")


def _load_org_ranked_from_latest(drama_name: str, latest_path: Path = cfg.LATEST_REPORT_PATH) -> list[dict[str, Any]]:
    if not latest_path.exists():
        return []
    try:
        latest = json.loads(latest_path.read_text(encoding="utf-8"))
    except Exception:
        return []
    target_key = "".join(str(drama_name or "").split()).lower()
    ranked: list[dict[str, Any]] = []
    seen: set[str] = set()
    for b in latest.get("drama_bundles") or []:
        bkey = "".join(str(b.get("drama_name") or "").split()).lower()
        if bkey == target_key or (target_key and target_key in bkey):
            for m in (b.get("org_top5_materials") or []) + (b.get("potential_materials") or []):
                mid = str(m.get("material_id") or "").strip()
                if mid and mid not in seen:
                    seen.add(mid)
                    ranked.append(m)
    for m in latest.get("potential_materials") or []:
        dkey = "".join(str(m.get("drama_name") or "").split()).lower()
        if dkey == target_key or (target_key and target_key in dkey):
            mid = str(m.get("material_id") or "").strip()
            if mid and mid not in seen:
                seen.add(mid)
                ranked.append(m)
    ranked.sort(key=lambda x: (float(x.get("org_score_today") or x.get("org_gmv_today") or 0.0), float(x.get("gmv_1h_delta") or 0.0)), reverse=True)
    return ranked


def _fetch_project_gmv_map(mon: Any, headers: dict[str, str], project_id: str, date_str: str) -> dict[str, float]:
    out: dict[str, float] = {}
    try:
        resp = mon.internal_post(
            "/api/statistics/oe/roi3/project/manager/materialRaise/materials",
            {"projectId": str(project_id), "putBeginDate": date_str, "putEndDate": date_str, "page": 1, "pageSize": 100},
            headers,
            attempts=1,
        )
        data = resp.get("data")
        rows = data if isinstance(data, list) else ((data or {}).get("list") or (data or {}).get("records") or [])
        for r in rows:
            mid = str(r.get("materialId") or r.get("material_id") or "").strip()
            if not mid:
                continue
            val = float(r.get("gmv") or r.get("statCost") or r.get("cost") or r.get("payAmount") or 0.0)
            out[mid] = max(out.get(mid, 0.0), val)
    except Exception:
        pass
    return out


def preview_manual_raise(
    payload: dict[str, Any],
    *,
    latest_path: Path = cfg.LATEST_REPORT_PATH,
    live_cfg: dict[str, Any] | None = None,
    nodj_projects_fn: Callable[..., list[dict[str, Any]]] | None = None,
    project_materials_fn: Callable[..., list[dict[str, Any]]] | None = None,
    active_task_fn: Callable[..., bool] | None = None,
    project_gmv_fn: Callable[[str], dict[str, float]] | None = None,
    auth_cache_path: Path = cfg.NODJ_AUTH_CACHE_PATH,
    project_quota_map: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Read-only preview of matching projects & selected materials for manual potential raise."""
    t_start = time.monotonic()
    c = live_cfg or cfg.load_live_config()
    drama = str(payload.get("drama") or payload.get("drama_name") or "").strip()
    if not drama:
        return {"ok": False, "error": "请输入剧目名称"}

    strategy = str(payload.get("strategy") or "org_top_k").strip()
    if strategy not in STRATEGY_LABELS:
        return {"ok": False, "error": f"不支持的选材逻辑: {strategy}"}

    top_k = max(1, min(20, int(payload.get("top_k") or payload.get("topK") or 5)))
    specified_materials = payload.get("specified_materials") if payload.get("specified_materials") is not None else payload.get("specifiedMaterials")
    spec_tokens = _parse_specified_tokens(specified_materials)
    if strategy == "specified" and not spec_tokens:
        return {"ok": False, "error": "选择「指定素材」时请至少填写 1 个素材 ID 或名称关键词"}

    aweme_names = [str(x or "").strip() for x in (payload.get("aweme_names") or payload.get("awemeNames") or []) if str(x or "").strip()]
    subject_kw = str(payload.get("subject_keyword") or payload.get("subjectKeyword") or "").strip()
    policy = _resolve_existing_task_policy(payload)

    try:
        raise_opts = normalize_raise_options(payload.get("raise_options") or payload.get("raiseOptions") or payload, c)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    effective_stop_old = policy == "stop_and_replace"
    effective_dedup = policy in ("keep_and_coexist", "auto")
    raise_opts["stop_existing_tasks"] = effective_stop_old
    raise_opts["existing_task_policy"] = policy

    mon = None
    headers: dict[str, str] = {}
    token = ""
    auth_cached = False
    t_auth0 = time.monotonic()
    if nodj_projects_fn is None or project_materials_fn is None or active_task_fn is None:
        mon, _ = callback._import_global_monitor()
        headers, auth_cached = matcher.get_cached_nodj_headers(mon, cache_path=auth_cache_path)
        token = read_primary_access_token()
    auth_ms = int((time.monotonic() - t_auth0) * 1000)

    t_proj0 = time.monotonic()
    owner_kw = str(c.get("ownerNoteKeyword") or cfg.OWNER_NOTE_KEYWORD)
    if nodj_projects_fn:
        raw_projects = nodj_projects_fn(drama)
    else:
        try:
            raw_projects = matcher.fetch_nodj_roi3_projects_by_drama(drama, headers, owner_keyword=owner_kw)
        except Exception as exc:
            if auth_cached and matcher.is_auth_error(exc) and mon is not None:
                headers, auth_cached = matcher.get_cached_nodj_headers(mon, force_refresh=True, cache_path=auth_cache_path)
                raw_projects = matcher.fetch_nodj_roi3_projects_by_drama(drama, headers, owner_keyword=owner_kw)
            else:
                raise
    projects_ms = int((time.monotonic() - t_proj0) * 1000)

    filtered = filter_projects_by_aweme(raw_projects, aweme_names)
    if subject_kw:
        filtered = [p for p in filtered if subject_kw in str(p.get("company") or "")]

    org_ranked = _load_org_ranked_from_latest(drama, latest_path=latest_path) if strategy == "org_top_k" else []
    today_str = beijing_now().strftime("%Y-%m-%d")
    project_metrics_map: dict[str, dict[str, float]] = {}
    if filtered and nodj_projects_fn is None:
        try:
            project_metrics_map = matcher.fetch_nodj_project_metrics_map(headers, today_str, owner_keyword=owner_kw)
        except Exception:
            project_metrics_map = {}
    warnings: list[str] = []
    targets: list[dict[str, Any]] = []
    skipped_projects: list[dict[str, Any]] = []

    if strategy == "org_top_k" and not org_ranked:
        warnings.append(f"本组织 最近扫描缓存中暂无《{drama}》全组织素材信号，请先执行一次「立即扫描」或改用「项目最新上传 Top K / 项目今日产出 Top K」")

    stop_ids: set[str] | None = (
        set(spec_tokens)
        if strategy == "specified" and spec_tokens and all(t.isdigit() for t in spec_tokens)
        else None
    )

    quota_map: dict[str, dict[str, Any]] = dict(project_quota_map) if isinstance(project_quota_map, dict) else {}
    if project_quota_map is None and filtered:
        try:
            from .archive import fetch_project_delete_quota_map
            quota_map = fetch_project_delete_quota_map([str(p.get("project_id") or "") for p in filtered if p.get("project_id")])
        except Exception:
            quota_map = {}

    def _inspect_one(p: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        pid = str(p.get("project_id") or "")
        aid = str(p.get("advertiser_id") or "")
        aw_name = extract_aweme_name(p)
        q_info = quota_map.get(pid) or {}
        if q_info.get("locked"):
            exp_txt = str(q_info.get("expiresAt") or "")[:16].replace("T", " ")
            return ("skip", {
                "project_id": pid,
                "project_name": p.get("project_name") or pid,
                "aweme_name": aw_name,
                "locked": True,
                "delete_count_7d": int(q_info.get("effectiveDeleteCount") or 4),
                "expires_at": q_info.get("expiresAt") or "",
                "reason": (
                    f"🔒 巨量近7天已删 4/4 个在投起量任务，项目已被锁死暂不可新建"
                    + (f"（预计解封 {exp_txt}）" if exp_txt else "")
                ),
            })
        active_tasks: list[dict[str, Any]] = []
        if active_task_fn is not None:
            raw_act = active_task_fn(aid, pid)
            if isinstance(raw_act, list):
                active_tasks = raw_act
                has_act = bool(raw_act)
            else:
                has_act = bool(raw_act)
        else:
            active_tasks, _ = matcher.fetch_active_raise_tasks(
                aid, pid, token, nodj_headers=headers, date_text=today_str
            )
            has_act = bool(active_tasks)
        if policy == "skip" and has_act:
            return ("skip", {
                "project_id": pid,
                "project_name": p.get("project_name") or pid,
                "aweme_name": aw_name,
                "reason": "当前项目已有在跑起量任务，已跳过",
            })

        proj_mats = (
            project_materials_fn(aid, pid)
            if project_materials_fn
            else matcher.fetch_project_video_materials(
                aid,
                pid,
                token,
                stop_when_ids_found=stop_ids,
                nodj_headers=headers,
                date_text=today_str,
            )
        )
        if not proj_mats:
            return ("skip", {
                "project_id": pid,
                "project_name": p.get("project_name") or pid,
                "aweme_name": aw_name,
                "reason": "项目下暂无可用视频素材",
            })

        gmv_map: dict[str, float] = {}
        if strategy == "project_gmv_top_k":
            gmv_map = project_gmv_fn(pid) if project_gmv_fn else _fetch_project_gmv_map(mon, headers, pid, today_str)

        chosen = select_materials_by_strategy(
            strategy,
            proj_mats,
            top_k=top_k,
            org_ranked=org_ranked,
            project_gmv_map=gmv_map,
            specified_materials=specified_materials,
        )
        if not chosen:
            return ("skip", {
                "project_id": pid,
                "project_name": p.get("project_name") or pid,
                "aweme_name": aw_name,
                "reason": f"按「{STRATEGY_LABELS[strategy]}」未匹配到可用素材",
            })

        skipped_active_ids: list[str] = []
        if effective_dedup and active_tasks:
            kept, skipped_active_ids, has_all = callback.filter_dedup_materials_for_project(chosen, active_tasks)
            if has_all or not kept:
                return ("skip", {
                    "project_id": pid,
                    "project_name": p.get("project_name") or pid,
                    "aweme_name": aw_name,
                    "reason": "当前项目已有全部素材起量任务在跑，已跳过" if has_all else f"所选 {len(skipped_active_ids)} 条素材当前均有起量任务在跑，已跳过",
                })
            chosen = kept

        del_cnt_7d = int(q_info.get("effectiveDeleteCount") or q_info.get("deleteCount7d") or 0)
        pm = project_metrics_map.get(pid) or {}
        return ("target", {
            "project_id": pid,
            "project_name": p.get("project_name") or pid,
            "advertiser_id": aid,
            "advertiser_name": p.get("advertiser_name") or aid,
            "aweme_name": aw_name,
            "company": p.get("company") or "",
            "project_cost_today": round(float(pm.get("project_cost_today") or p.get("project_cost_today") or 0.0), 2),
            "project_gmv_today": round(float(pm.get("project_gmv_today") or p.get("project_gmv_today") or 0.0), 2),
            "project_roi_today": round(float(pm.get("project_roi_today") or p.get("project_roi_today") or 0.0), 2),
            "delete_count_7d": del_cnt_7d,
            "delete_quota_limit": 4,
            "stop_old_blocked": bool(del_cnt_7d >= 3),
            "has_active_task": has_act,
            "will_stop_old": bool(has_act and effective_stop_old),
            "skipped_active_material_ids": skipped_active_ids,
            "materials": chosen,
        })

    t_hyd0 = time.monotonic()
    if len(filtered) <= 1:
        inspected = [_inspect_one(p) for p in filtered]
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(filtered))) as pool:
            inspected = list(pool.map(_inspect_one, filtered))
    hydrate_ms = int((time.monotonic() - t_hyd0) * 1000)

    for kind, item in inspected:
        if kind == "target":
            targets.append(item)
        else:
            skipped_projects.append(item)

    if policy == "stop_and_replace":
        blocked_cnt = sum(1 for t in targets if int(t.get("delete_count_7d") or 0) >= 3)
        if blocked_cnt:
            warnings.append(f"命中项目中有 {blocked_cnt} 个近7天已删 ≥3 次，提交时将自动熔断拦截停旧操作以防项目锁死7天")

    total_ms = int((time.monotonic() - t_start) * 1000)
    return {
        "ok": True,
        "drama_name": drama,
        "strategy": strategy,
        "strategy_label": STRATEGY_LABELS[strategy],
        "top_k": top_k,
        "aweme_names": aweme_names,
        "existing_task_policy": policy,
        "existing_task_policy_label": EXISTING_TASK_POLICY_LABELS[policy],
        "raise_options": raise_opts,
        "targets": targets,
        "skipped_projects": skipped_projects,
        "warnings": warnings,
        "timing_ms": {
            "auth_ms": auth_ms,
            "projects_ms": projects_ms,
            "hydrate_ms": hydrate_ms,
            "total_ms": total_ms,
            "auth_cached": auth_cached,
        },
    }


def dispatch_manual_raise(
    payload: dict[str, Any],
    *,
    pending_path: Path = cfg.PENDING_BATCHES_PATH,
    history_path: Path = cfg.HISTORY_LOG_PATH,
    latest_path: Path = cfg.LATEST_REPORT_PATH,
    live_cfg: dict[str, Any] | None = None,
    send_card_fn: Callable[..., dict[str, Any]] | None = None,
    run_batch_fn: Callable[..., dict[str, Any]] | None = None,
    history_profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Dispatch manual raise either by sending a Feishu card or directly executing."""
    c = live_cfg or cfg.load_live_config()
    dispatch_mode = str(payload.get("dispatch_mode") or payload.get("dispatchMode") or "card").strip().lower()
    if dispatch_mode not in ("card", "direct"):
        return {"ok": False, "error": f"不支持的触发方式: {dispatch_mode}"}

    drama = str(payload.get("drama") or payload.get("drama_name") or "").strip()
    if not drama:
        return {"ok": False, "error": "请输入剧目名称"}

    strategy = str(payload.get("strategy") or "org_top_k").strip()
    if strategy not in STRATEGY_LABELS:
        return {"ok": False, "error": f"不支持的选材逻辑: {strategy}"}

    policy = _resolve_existing_task_policy(payload)
    try:
        raise_opts = normalize_raise_options(payload.get("raise_options") or payload.get("raiseOptions") or payload, c)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    effective_stop_old = policy == "stop_and_replace"
    raise_opts["stop_existing_tasks"] = effective_stop_old
    raise_opts["existing_task_policy"] = policy

    raw_targets = payload.get("targets")
    if isinstance(raw_targets, list) and raw_targets:
        targets = [t for t in raw_targets if isinstance(t, dict) and not matcher.is_excluded_subject(str(t.get("company") or ""))]
    else:
        prev = preview_manual_raise(payload, latest_path=latest_path, live_cfg=c)
        if not prev.get("ok"):
            return prev
        targets = prev.get("targets") or []

    sel_ids = {str(x or "").strip() for x in (payload.get("selected_project_ids") or payload.get("projectIds") or []) if str(x or "").strip()}
    if sel_ids:
        targets = [t for t in targets if str(t.get("project_id") or "") in sel_ids]

    if not targets:
        return {"ok": False, "error": "没有符合条件的可起量项目（请先预检并至少保留 1 个项目）"}

    now = beijing_now()
    ticket = "man_" + hashlib.sha256(f"{drama}|{strategy}|{now.isoformat()}".encode("utf-8")).hexdigest()[:20]
    expires_at = now + timedelta(minutes=int(c.get("cardExpireMinutes") or 30))
    aweme_names = [str(x or "").strip() for x in (payload.get("aweme_names") or payload.get("awemeNames") or []) if str(x or "").strip()]
    aweme_label = " / ".join(aweme_names) if aweme_names else "全部抖音号"

    pot_map: dict[str, dict[str, Any]] = {}
    for t in targets:
        for m in t.get("materials") or []:
            mid = str(m.get("material_id") or "")
            if mid and mid not in pot_map:
                pot_map[mid] = m

    eff_hp = history_profile
    if eff_hp is None and send_card_fn is None:
        try:
            from .archive import fetch_drama_history_profiles
            eff_hp = fetch_drama_history_profiles(days=7).get(drama)
        except Exception:
            eff_hp = None

    bundle = {
        "drama_name": drama,
        "potential_materials": list(pot_map.values())[:5],
        "targets": targets,
        "target_count": len(targets),
        "max_org_score": max((float(m.get("org_score_today") or 0.0) for m in pot_map.values()), default=0.0),
        "max_1h_delta": max((float(m.get("gmv_1h_delta") or 0.0) for m in pot_map.values()), default=0.0),
        **({"history_profile": eff_hp} if isinstance(eff_hp, dict) and eff_hp else {}),
    }

    manual_meta = {
        "strategy": strategy,
        "strategy_label": STRATEGY_LABELS[strategy],
        "aweme_names": aweme_names,
        "aweme_label": aweme_label,
        "existing_task_policy": policy,
        "existing_task_policy_label": EXISTING_TASK_POLICY_LABELS[policy],
        "is_test_tier": bool(raise_opts.get("is_test_tier") or payload.get("is_test_tier") or payload.get("isTestTier")),
    }

    if dispatch_mode == "card":
        card_cfg = dict(c)
        card_cfg["raiseBudget"] = raise_opts["budget"]
        card_cfg["raiseHours"] = raise_opts["hours"]
        card_cfg["raiseIntensitySwitch"] = raise_opts["adjust_material_switch"]
        card_cfg["raiseIntensityLabel"] = raise_opts["intensity_label"]
        card_cfg["cardPrefillBudget"] = f"{float(raise_opts['budget']):g}"
        card_cfg["cardPrefillHours"] = f"{float(raise_opts['hours']):g}"
        card_cfg["cardTagPrefix"] = "[手动发卡] "
        card_cfg["strategyLabel"] = STRATEGY_LABELS[strategy]
        card_cfg["awemeFilterLabel"] = aweme_label
        if policy == "stop_and_replace":
            card_cfg["stopOldNotice"] = "将先关停老起量任务，再开启新任务"
        else:
            card_cfg["stopOldNotice"] = "默认不停旧，对应素材在跑自动跳过（如需停旧请勾选「停旧开新」）"

        card = build_multi_drama_form_card([bundle], ticket, expires_at, card_cfg)
        if send_card_fn:
            res = send_card_fn(card, f"manraise-{ticket[:16]}", live_cfg=c)
        else:
            from . import runner
            res = runner._send_drama_card(card, f"manraise-{ticket[:16]}", live_cfg=c)
        if not res.get("ok"):
            return {"ok": False, "error": f"发送飞书起量卡失败: {res.get('error') or res}"}

        card_cfg_snapshot = {
            k: card_cfg[k]
            for k in (
                "raiseBudget", "raiseHours", "raiseIntensitySwitch",
                "cardPrefillBudget", "cardPrefillHours", "cardTagPrefix",
                "strategyLabel", "awemeFilterLabel", "stopOldNotice",
            )
            if k in card_cfg
        }
        pending = callback.load_pending_batches(pending_path)
        pending.setdefault("batches", {})[ticket] = {
            "ticket": ticket,
            "status": "pending",
            "manual": True,
            "source": "manual_console",
            "is_test_tier": bool(raise_opts.get("is_test_tier") or payload.get("is_test_tier") or payload.get("isTestTier")),
            "drama_name": drama,
            "dramas": [drama],
            "bundles": [bundle],
            "bundle": bundle,
            "raise_options": raise_opts,
            "manual_meta": manual_meta,
            "card_live_cfg": card_cfg_snapshot,
            "message_id": res.get("message_id") or "",
            "created_at": now.isoformat(),
            "expires_at": expires_at.isoformat(),
        }
        callback.save_pending_batches(pending, pending_path)
        return {
            "ok": True,
            "dispatch_mode": "card",
            "ticket": ticket,
            "message_id": res.get("message_id") or "",
            "target_count": len(targets),
            "drama_name": drama,
            "raise_options": raise_opts,
        }

    # direct mode
    pending = callback.load_pending_batches(pending_path)
    pending.setdefault("batches", {})[ticket] = {
        "ticket": ticket,
        "status": "processing",
        "manual": True,
        "source": "console_manual",
        "is_test_tier": bool(raise_opts.get("is_test_tier") or payload.get("is_test_tier") or payload.get("isTestTier")),
        "drama_name": drama,
        "dramas": [drama],
        "bundles": [bundle],
        "bundle": bundle,
        "raise_options": raise_opts,
        "manual_meta": manual_meta,
        "message_id": "",
        "created_at": now.isoformat(),
        "expires_at": expires_at.isoformat(),
    }
    callback.save_pending_batches(pending, pending_path)
    exec_fn = run_batch_fn or callback._run_batch_create
    exec_res = exec_fn(
        ticket,
        "",
        "",
        selected_project_ids=[str(t["project_id"]) for t in targets],
        source="console_manual",
        path=pending_path,
        history_path=history_path,
    )
    return {
        **exec_res,
        "dispatch_mode": "direct",
        "ticket": ticket,
        "drama_name": drama,
        "raise_options": raise_opts,
    }


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = argparse.ArgumentParser(description="Manual potential raise preview & dispatch CLI")
    parser.add_argument("--action", choices=["preview", "dispatch"], required=True)
    parser.add_argument("--payload-file", required=True)
    args = parser.parse_args(argv)

    pfile = Path(args.payload_file)
    payload = json.loads(pfile.read_text(encoding="utf-8-sig"))
    if args.action == "preview":
        res = preview_manual_raise(payload)
    else:
        res = dispatch_manual_raise(payload)
    out_bytes = (json.dumps(res, ensure_ascii=False) + "\n").encode("utf-8")
    if hasattr(sys.stdout, "buffer"):
        sys.stdout.buffer.write(out_bytes)
        sys.stdout.buffer.flush()
    else:
        sys.stdout.write(out_bytes.decode("utf-8"))
        sys.stdout.flush()
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
