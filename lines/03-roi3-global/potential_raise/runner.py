#!/usr/bin/env python3
"""CLI runner for organization-wide dual-line potential material radar -> reverse match -> same-drama merged card."""
from __future__ import annotations

import argparse, re, secrets
import hashlib
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import config as cfg
from . import ebp_guard
from .callback import (
    filter_dedup_materials_for_project,
    load_cooldowns,
    load_pending_batches,
    mark_drama_cooldown,
    save_pending_batches,
    should_push_drama_bundle,
    should_stop_existing_on_create,
)
from .cards import build_digest_summary_card, build_drama_batch_card, build_multi_drama_form_card
from .collector import (
    aggregate_and_detect_potential,
    beijing_now,
    check_9223_health,
    ensure_9223_ready,
    fetch_spending_accounts_9223,
    load_snapshots,
    read_primary_access_token,
    save_snapshots,
    scan_org_materials_gmv,
)
from .matcher import build_owner_inventory_for_dramas, check_active_raise_task_status, fetch_active_raise_tasks, has_active_raise_task, match_and_group_by_drama


def _send_dm_text(text: str, idem_key: str) -> dict[str, Any]:
    adapter_dir = str(cfg.REPO_ROOT / "adapters" / "feishu")
    if adapter_dir not in sys.path:
        sys.path.insert(0, adapter_dir)
    import card_gateway_client as gw
    return gw.send_text(
        text,
        chat="dm",
        receive_id=cfg.load_live_config()["cardReceiveId"],
        receive_id_type="chat_id",
        idem_key=idem_key[:50],
    )


def _send_drama_card(card: dict[str, Any], idem_key: str, live_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    c = live_cfg or cfg.load_live_config()
    receive_id = str(c.get("cardReceiveId") or cfg.DEFAULTS["cardReceiveId"]).strip()
    receive_id_type = str(c.get("cardReceiveIdType") or cfg.DEFAULTS["cardReceiveIdType"]).strip()
    chat_key = "roi3RaiseCard" if receive_id_type == "chat_id" else "dm"
    adapter_dir = str(cfg.REPO_ROOT / "adapters" / "feishu")
    if adapter_dir not in sys.path:
        sys.path.insert(0, adapter_dir)
    import card_gateway_client as gw
    return gw.send_card(
        card,
        chat=chat_key,
        receive_id=receive_id,
        receive_id_type=receive_id_type,
        idem_key=idem_key[:50],
    )


def _maybe_alert_9223_login(health: dict[str, Any], now: datetime, live_cfg: dict[str, Any], *, live: bool) -> dict[str, Any] | None:
    if not live or health.get("logged_in"):
        return None
    repeat_min = int(live_cfg.get("loginAlertRepeatMinutes") or 30)
    state_path = cfg.LOGIN_ALERT_STATE_PATH
    prev: dict[str, Any] = {}
    if state_path.exists():
        try:
            prev = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            prev = {}
    last_at = prev.get("last_sent_at")
    if last_at:
        try:
            if (now - datetime.fromisoformat(str(last_at))).total_seconds() < repeat_min * 60:
                return {"sent": False, "reason": "throttled"}
        except Exception:
            pass
    msg = (
        f"## ⚠ 19223 巨量后台登录态异常\n\n"
        f"- 时间：{now:%Y-%m-%d %H:%M}\n"
        f"- 状态：{health.get('status')}（{health.get('reason') or '需重新登录管理员账号'}）\n"
        f"- 处理：已尝试无头自愈拉起；若需重新扫码登录，请在独立版引导页登录巨量工作台（每 {repeat_min} 分钟最多提醒一次）。"
    )
    res = _send_dm_text(msg, f"oe9223login-{int(now.timestamp() // (repeat_min * 60))}")
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({"last_sent_at": now.isoformat(), "status": health.get("status")}, ensure_ascii=False), encoding="utf-8")
    return {"sent": True, "res": res}


def _collect_in_flight_project_ids(
    pending: dict[str, Any],
    now: datetime,
    *,
    retry_queue_path: Path | None = None,
    history_path: Path | None = None,
) -> tuple[set[str], set[str]]:
    """Collect project_ids that already have an active card/retry-queue item, plus recent in-window history fallback."""
    always_skip: set[str] = set()
    for entry in (pending.get("batches") or {}).values():
        if not isinstance(entry, dict):
            continue
        if str(entry.get("kind") or "") == "ended_relaunch":
            continue
        if str(entry.get("status") or "") not in ("pending", "processing"):
            continue
        exp_txt = str(entry.get("expires_at") or "").strip()
        if exp_txt:
            try:
                exp_dt = datetime.fromisoformat(exp_txt)
                if exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=now.tzinfo)
                if exp_dt <= now:
                    continue
            except Exception:
                pass
        sel = entry.get("selected_project_ids") or []
        if sel:
            for pid in sel:
                if str(pid or "").strip():
                    always_skip.add(str(pid).strip())
        else:
            for t in ((entry.get("bundle") or {}).get("targets") or []):
                pid = str(t.get("project_id") or "").strip()
                if pid:
                    always_skip.add(pid)

    rq_path = retry_queue_path or (cfg.GLOBAL_MONITOR_STATE_DIR / "retry_queue.json")
    if rq_path.exists():
        try:
            rq_data = json.loads(rq_path.read_text(encoding="utf-8"))
            for item in (rq_data.get("items") or {}).values():
                if isinstance(item, dict) and str(item.get("status") or "") == "pending":
                    pid = str(item.get("project_id") or "").strip()
                    if pid:
                        always_skip.add(pid)
        except Exception:
            pass

    fallback_recent: set[str] = set()
    h_path = history_path or cfg.HISTORY_LOG_PATH
    today_prefix = now.strftime("%Y-%m-%d")
    if h_path.exists():
        try:
            for line in h_path.read_text(encoding="utf-8").splitlines()[-120:]:
                if not line.strip().startswith("{"):
                    continue
                rec = json.loads(line)
                at_txt = str(rec.get("at") or "")
                if not at_txt.startswith(today_prefix):
                    continue
                try:
                    at_dt = datetime.fromisoformat(at_txt)
                    if at_dt.tzinfo is None:
                        at_dt = at_dt.replace(tzinfo=now.tzinfo)
                except Exception:
                    continue
                hrs = float(((rec.get("raise_options") or {}).get("hours")) or cfg.RAISE_HOURS)
                if at_dt + timedelta(hours=hrs) <= now:
                    continue
                for r in (rec.get("results") or []):
                    if isinstance(r, dict) and r.get("ok"):
                        pid = str(r.get("project_id") or "").strip()
                        if pid:
                            fallback_recent.add(pid)
        except Exception:
            pass

    return always_skip, fallback_recent


def record(name,data):
    path=cfg.RUNTIME_DIR/name
    path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data,ensure_ascii=False),"utf8")
    tmp.replace(path)

def progress(stage,failed=False):
    try:
        record("scan-progress.json",dict(stage=stage,failed=failed,at=beijing_now().isoformat()))
    except OSError:
        pass

def report_progress(label):
    return lambda done,total,failed: progress(f"{label}素材报表已处理 {done}/{total} 户，失败 {failed} 户")

def diagnose_reports(errors):
    groups = {}
    for row in errors:
        err = str(row["error"])
        line = "常规" if row["line"] == "normal" else "全域"
        key = (line, reason(err))
        if key not in groups:
            detail = err.split(" ", 2)[-1] if err.startswith("报表接口错误 code=") else ""
            tail = str(row["advertiser_id"])[-4:]
            groups[key] = dict(line=line, error=key[1], count=0, sample=tail if tail.isdigit() else "", detail=detail)
        groups[key]["count"] += 1
    return list(groups.values())


def account_scope(universal, normal, errors):
    # A failed request is scoped only when it belongs to a known account on that line.
    lines = {key:{str(a.get("advertiser_id") or "").strip() for a in rows}
             for key,rows in (("universal",universal),("normal",normal))}
    failed = {}
    for e in errors:
        aid = str(e.get("advertiser_id") or "").strip()
        line = e.get("line")
        if not aid or aid not in lines.get(line,set()):
            return None
        label = "全域" if line == "universal" else "常规"
        failed.setdefault(aid,[]).append(label+"报表失败")
    good = (lines["universal"] | lines["normal"]) - set(failed) - {""}
    return good,failed


def web_drafts(report, config, now):
    if (report["partial"] and not report.get("project_scoped")) or report["mode"] != "web":
        return []
    expiry = (now + timedelta(minutes=int(config["cardExpireMinutes"]))).isoformat()
    return [dict(ticket="web-"+secrets.token_hex(12), kind="web", status="pending",
                 created_at=now.isoformat(), expires_at=expiry, drama_name=b["drama_name"],
                 bundle=b, message_id="")
            for b in report["drama_bundles"] if b.get("push_eligible") and b.get("targets") and b.get("potential_materials")]


def reason(err):
    s=str(err)
    if type(err).__name__=="SourceError":return "外部文件不可用，请检查第 02 步授权状态与原看板续期"
    if "外部 Token 未更新" in s:return "外部 Token 未更新，已跳过请求，请检查原看板续期"
    if "40102" in s or "40103" in s:return "Token 已失效，请重新授权"
    codes=re.findall(r"(?:code=|HTTP |错误码[:： ]*)([0-9]{3,7})",s)
    if codes:return "接口返回 "+codes[0]
    if "超时" in s or "timed out" in s:return "请求超时"
    if "登录" in s or "鉴权" in s or "授权" in s:return "请检查对应的网页登录和访问权限"
    if "10061" in s:return "未连接到专用浏览器窗口"
    if "证书" in s or "SSL" in s:return "网络证书校验失败"
    return type(err).__name__ if isinstance(err,Exception) else "请求异常"

def imported(c):
    data=json.loads((cfg.RUNTIME_DIR/"account-input.json").read_text("utf8"))
    if not c["ebpId"] or data.get("orgHash")!=hashlib.sha256(str(c["ebpId"]).encode()).hexdigest():raise ValueError("清单与当前组织不一致")
    for key in ("universal","normal"):
        ids=data.get(key)
        if not isinstance(ids,list) or not 0<len(ids)<=500 or not all(isinstance(x,str) and re.fullmatch("[0-9]{5,24}",x) for x in ids):raise ValueError("清单格式错误")
    return data

def run_once(
    *,
    live: bool = False,
    confirmed: bool = False,
    skip_active_check: bool = False,
    refresh_active: bool = False,
    by_list: bool = False,
    web: bool = False,
) -> dict[str, Any]:
    record("web-drafts.json", {})
    record("report-diagnostics.json", {})
    if web and (live or by_list or skip_active_check):
        raise ValueError("网页扫描模式冲突")
    live_cfg = cfg.load_live_config()
    now = beijing_now()
    date_text = now.strftime("%Y-%m-%d")
    progress("读取账户清单" if by_list else "连接巨量工作台")
    if by_list:
        live=confirmed=refresh_active=False
        ids=imported(live_cfg)
        health_9223={"status":"list_only"}
        login_alert=None
    else:
        ebp_guard.check()
        health_9223 = ensure_9223_ready(int(live_cfg["oeCdpPort"]), ebp_id=str(live_cfg["ebpId"]), auto_launch=True)
        login_alert = _maybe_alert_9223_login(health_9223, now, live_cfg, live=(live and confirmed))

    progress("读取巨量 Token")
    token = read_primary_access_token()
    warnings: list[str] = []
    raw_rows: list[dict[str, Any]] = []
    scan_errors: list[dict[str, Any]] = []
    univ_accounts: list[dict[str, Any]] = []
    norm_accounts: list[dict[str, Any]] = []
    univ_source = "disabled"
    norm_source = "disabled"

    if live_cfg.get("enableUniversalLine", True):
        try:
            progress("获取全域账户列表")
            if by_list:
                u_res={"accounts":[{"advertiser_id":x} for x in dict.fromkeys(ids["universal"])],"source":"import"}
            else:
                u_res = fetch_spending_accounts_9223(
                    line="universal",
                    route_name=str(live_cfg["universalRouteName"]),
                    now=now,
                    min_cost=float(live_cfg["minAccountCost"]),
                    port=int(live_cfg["oeCdpPort"]),
                    ebp_id=str(live_cfg["ebpId"]),
                )
            univ_accounts = u_res.get("accounts") or []
            univ_source = str(u_res.get("source") or "unknown")
            progress("读取全域素材报表，共 "+str(len(u_res["accounts"]))+" 户")
            u_rows, u_errs = scan_org_materials_gmv(
                univ_accounts, date_text, token, line="universal", on_progress=report_progress("全域"), min_gmv=float(live_cfg["minMaterialMetricPerAccount"])
            )
            raw_rows.extend(u_rows)
            scan_errors.extend(u_errs)
        except ebp_guard.Limited:
            raise
        except Exception as exc:
            univ_source = "error"
            warnings.append(f"全域账户采集失败：{reason(exc)}")

    if live_cfg.get("enableNormalLine", True):
        try:
            progress("获取常规账户列表")
            if by_list:
                n_res={"accounts":[{"advertiser_id":x} for x in dict.fromkeys(ids["normal"])],"source":"import"}
            else:
                n_res = fetch_spending_accounts_9223(
                    line="normal",
                    route_name=str(live_cfg["normalRouteName"]),
                    now=now,
                    min_cost=float(live_cfg["minAccountCost"]),
                    port=int(live_cfg["oeCdpPort"]),
                    ebp_id=str(live_cfg["ebpId"]),
                )
            norm_accounts = n_res.get("accounts") or []
            norm_source = str(n_res.get("source") or "unknown")
            progress("读取常规素材报表，共 "+str(len(n_res["accounts"]))+" 户")
            n_rows, n_errs = scan_org_materials_gmv(
                norm_accounts, date_text, token, line="normal", on_progress=report_progress("常规"), min_gmv=float(live_cfg["minMaterialMetricPerAccount"])
            )
            raw_rows.extend(n_rows)
            scan_errors.extend(n_errs)
        except ebp_guard.Limited:
            raise
        except Exception as exc:
            norm_source = "degraded"
            warnings.append(f"常规账户采集失败：{reason(exc)}")

    if not live_cfg.get("enableUniversalLine",True) and not live_cfg.get("enableNormalLine",True):
        raise ValueError("请至少开启一条扫描线")
    failed=univ_source=="error" or norm_source=="degraded"
    cached="fallback" in (univ_source+norm_source)
    partial=bool(by_list or failed or cached or scan_errors)
    blocked = {}
    scoped = False
    good, bad = set(), {}
    if web and scan_errors and not (by_list or failed or cached or skip_active_check):
        scope = account_scope(univ_accounts,norm_accounts,scan_errors)
        if scope:
            good,bad = scope
            scoped = bool(good)
            if scoped:
                # Recompute signals from successful accounts only. Do not persist a partial baseline.
                raw_rows = [row for row in raw_rows if str(row.get("advertiser_id") or "") in good]
    if by_list:warnings.append("按导入清单读取当天报表，清单可能不含新增账户")
    if cached:warnings.append("部分账户列表来自同组织当日缓存")
    if scan_errors:
        groups = diagnose_reports(scan_errors)
        record("report-diagnostics.json", dict(at=now.isoformat(), groups=groups))
        warnings.append(str(len(scan_errors))+" 户报表失败，展开「报表诊断」查看分线错误码和请求号")
    if (failed or scan_errors) and len(univ_accounts)+len(norm_accounts)<=len(scan_errors):
        raise ValueError("；".join(warnings))
    progress("分析素材")
    prev_snaps = {} if partial else load_snapshots()
    potential, updated_snaps, org_by_drama = aggregate_and_detect_potential(
        raw_rows,
        prev_snaps,
        now=now,
        day_gmv_threshold=float(live_cfg["potentialDayThreshold"]),
        delta_1h_threshold=float(live_cfg["potential1hDeltaThreshold"]),
    )
    if not partial:save_snapshots(updated_snaps)
    progress("匹配投放后台项目，已识别 "+str(len(potential))+" 条潜力素材")

    owner_projects: list[dict[str, Any]] = []
    owner_inventory_source = "none"
    nodj_headers: dict[str, str] | None = None
    def block(project, why):
        pid=str(project.get("project_id") or "")
        blocked[pid]=dict(project_id=pid,project_name=project.get("project_name") or pid,
                          drama=project.get("origin_name") or "",reason=why)

    def check_project(project):
        aid=str(project.get("advertiser_id") or "")
        if scoped and aid not in good:
            block(project,"、".join(bad.get(aid,[])) or "本轮没有该账户的成功报表")
            return False
        return True

    inventory_checks = dict(project_check=check_project, on_problem=block) if web else {}
    if potential:
        stage="投放后台登录检查"
        try:
            dramas = sorted({str(p.get("drama_name") or "").strip() for p in potential if str(p.get("drama_name") or "").strip()})
            space_dir = str(cfg.REPO_ROOT / "lines" / "03-roi3-global")
            if space_dir not in sys.path:
                sys.path.insert(0, space_dir)
            import oe_global_monitor as mon
            from .matcher import get_cached_nodj_headers, is_auth_error
            nodj_headers, auth_cached = get_cached_nodj_headers(mon, now=now)
            stage="投放后台项目匹配"
            try:
                owner_projects = build_owner_inventory_for_dramas(
                    dramas,
                    nodj_headers,
                    token,
                    owner_keyword=str(live_cfg["ownerNoteKeyword"]), **inventory_checks,
                )
            except Exception as exc:
                if auth_cached and is_auth_error(exc):
                    blocked.clear()
                    nodj_headers, _ = get_cached_nodj_headers(mon, force_refresh=True, now=now)
                    owner_projects = build_owner_inventory_for_dramas(
                        dramas,
                        nodj_headers,
                        token,
                        owner_keyword=str(live_cfg["ownerNoteKeyword"]), **inventory_checks,
                    )
                else:
                    raise
            owner_inventory_source = "nodj_roi3_mt_project_page"

        except Exception as exc:
            partial=True
            scoped=False
            detail=reason(exc)
            if isinstance(exc,TypeError):
                import traceback
                last=traceback.extract_tb(exc.__traceback__)[-1]
                detail=f"程序参数错误（{Path(last.filename).name} 第 {last.lineno} 行）"
            warnings.append(stage+"失败："+detail)
            owner_projects=[]
    if scoped and owner_inventory_source=="none":
        scoped=False
    project_index = {str(item["project_id"]):item for item in owner_projects}
    pending = load_pending_batches()
    always_skip_pids, fallback_recent_pids = _collect_in_flight_project_ids(pending, now)
    default_stop_old = should_stop_existing_on_create(
        {
            "adjust_material_switch": str(live_cfg.get("raiseIntensitySwitch") or "OFF"),
            "existing_task_policy": str(live_cfg.get("existingTaskPolicy") or "auto"),
        },
        live_cfg,
    )

    def _active_checker(aid: str, pid: str) -> bool:
        p_str = str(pid or "").strip()
        return p_str in always_skip_pids

    def _active_materials_checker(aid: str, pid: str, selected_mats: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str], bool]:
        p_str = str(pid or "").strip()
        try:
            active_tasks, src = fetch_active_raise_tasks(
                aid, p_str, token, nodj_headers=nodj_headers, date_text=date_text, now=now,
            )
        except Exception:
            if not web:raise
            active_tasks,src=[],"error"
        if web and src == "error":
            block(project_index[p_str],"在跑任务查询失败")
            return [], [], True
        if src == "error" and p_str in fallback_recent_pids:
            return [], [], True
        if default_stop_old or not active_tasks:
            return selected_mats, [], False
        kept, skipped_ids, has_all = filter_dedup_materials_for_project(selected_mats, active_tasks, now=now)
        return kept, skipped_ids, bool(has_all or not kept)

    quota_map: dict[str, dict[str, Any]] = {}
    locked_skipped: list[dict[str, Any]] = []
    try:
        from .archive import fetch_project_delete_quota_map
        quota_map = fetch_project_delete_quota_map([str(p.get("project_id") or "") for p in owner_projects if p.get("project_id")])
    except Exception:
        quota_map = {}

    progress(f"核对 {len(owner_projects)} 个项目的同剧素材与在跑任务")
    bundles = match_and_group_by_drama(
        potential,
        owner_projects,
        org_by_drama=org_by_drama,
        top_k=int(live_cfg["orgDramaTopK"]),
        active_task_checker=(None if skip_active_check else _active_checker),
        active_materials_checker=(None if (skip_active_check or (default_stop_old and not web)) else _active_materials_checker),
        project_quota_map=quota_map,
        locked_skipped_out=locked_skipped,
    )
    if locked_skipped:
        warnings.append(f"已自动跳过 {len(locked_skipped)} 个巨量7日删任务锁死项目")

    if bundles:
        try:
            from .archive import fetch_drama_history_profiles
            hist_profiles = fetch_drama_history_profiles(days=7)
            for b in bundles:
                dname = str(b.get("drama_name") or "").strip()
                if dname and dname in hist_profiles:
                    b["history_profile"] = hist_profiles[dname]
        except Exception:
            pass

    cooldowns = load_cooldowns()
    sent_cards: list[dict[str, Any]] = []
    eligible_bundles: list[dict[str, Any]] = []

    for b in bundles:
        drama = b["drama_name"]
        ok_push, push_reason = should_push_drama_bundle(
            b,
            now,
            cooldowns=cooldowns,
            day_threshold=float(live_cfg["potentialDayThreshold"]),
            delta_1h_threshold=float(live_cfg["potential1hDeltaThreshold"]),
        )
        b["push_eligible"] = ok_push
        b["push_reason"] = push_reason
        if ok_push:
            eligible_bundles.append(b)
        elif live and confirmed:
            sent_cards.append({"drama": drama, "skipped": push_reason})

    if partial:
        warnings.append("仅开放通过校验的网页项目，未发卡。组织数据仅含成功账户。" if scoped else "仅供查看，未发起量卡。")
        eligible_bundles=[]
    if live and confirmed and eligible_bundles:
        progress(f"准备向飞书发送 {len(eligible_bundles)} 部剧的起量卡")
        dispatch_mode = str(live_cfg.get("cardDispatchMode") or "digest").strip().lower()
        if dispatch_mode == "digest" and len(eligible_bundles) >= 2:
            expires_at = now + timedelta(minutes=int(live_cfg["cardExpireMinutes"]))
            digest_ticket = hashlib.sha256(
                f"digest|{date_text}|{now.isoformat()}|{len(eligible_bundles)}".encode("utf-8")
            ).hexdigest()[:24]
            sub_tickets: list[str] = []
            for idx, b in enumerate(eligible_bundles):
                drama = str(b.get("drama_name") or "未知剧目")
                st = hashlib.sha256(
                    f"{drama}|{date_text}|{now.isoformat()}|{idx}".encode("utf-8")
                ).hexdigest()[:24]
                sub_tickets.append(st)
                b["ticket"] = st
                pending.setdefault("batches", {})[st] = {
                    "ticket": st,
                    "digest_ticket": digest_ticket,
                    "card_expanded": False,
                    "status": "pending",
                    "drama_name": drama,
                    "dramas": [drama],
                    "bundles": [b],
                    "bundle": b,
                    "message_id": "",
                    "created_at": now.isoformat(),
                    "expires_at": expires_at.isoformat(),
                }
            digest_card = build_digest_summary_card(eligible_bundles, sub_tickets, digest_ticket, expires_at, live_cfg)
            res = _send_drama_card(digest_card, f"potdigest-{digest_ticket[:16]}", live_cfg=live_cfg)
            if res.get("ok"):
                pending.setdefault("batches", {})[digest_ticket] = {
                    "ticket": digest_ticket,
                    "kind": "digest",
                    "status": "pending",
                    "child_tickets": sub_tickets,
                    "drama_name": f"汇总（{len(eligible_bundles)}部剧）",
                    "dramas": [str(b.get("drama_name") or "") for b in eligible_bundles],
                    "message_id": res.get("message_id") or "",
                    "created_at": now.isoformat(),
                    "expires_at": expires_at.isoformat(),
                }
                save_pending_batches(pending)
                for b in eligible_bundles:
                    drama = str(b.get("drama_name") or "未知剧目")
                    pot_ids = [str(p.get("material_id") or "") for p in (b.get("potential_materials") or []) if p.get("material_id")]
                    tgt_ids = [str(t.get("project_id") or "") for t in (b.get("targets") or []) if t.get("project_id")]
                    mark_drama_cooldown(
                        drama,
                        int(live_cfg["dramaCooldownMinutes"]),
                        potential_ids=pot_ids,
                        target_project_ids=tgt_ids,
                    )
            else:
                for st in sub_tickets:
                    pending.get("batches", {}).pop(st, None)
            sent_cards.append({
                "mode": "digest",
                "dramas": [str(b.get("drama_name") or "") for b in eligible_bundles],
                "ticket": digest_ticket,
                "child_tickets": sub_tickets,
                "send": res,
            })
        else:
            # 逐剧发卡或仅命中 1 部剧
            for idx, b in enumerate(eligible_bundles):
                drama = str(b.get("drama_name") or "未知剧目")
                ticket = hashlib.sha256(
                    f"{drama}|{date_text}|{now.isoformat()}|{idx}".encode("utf-8")
                ).hexdigest()[:24]
                expires_at = now + timedelta(minutes=int(live_cfg["cardExpireMinutes"]))

                card = build_drama_batch_card(b, ticket, expires_at, live_cfg)
                res = _send_drama_card(card, f"potraise-{ticket[:16]}", live_cfg=live_cfg)
                if res.get("ok"):
                    pending.setdefault("batches", {})[ticket] = {
                        "ticket": ticket,
                        "status": "pending",
                        "drama_name": drama,
                        "dramas": [drama],
                        "bundles": [b],
                        "bundle": b,
                        "message_id": res.get("message_id") or "",
                        "created_at": now.isoformat(),
                        "expires_at": expires_at.isoformat(),
                    }
                    save_pending_batches(pending)
                    pot_ids = [str(p.get("material_id") or "") for p in (b.get("potential_materials") or []) if p.get("material_id")]
                    tgt_ids = [str(t.get("project_id") or "") for t in (b.get("targets") or []) if t.get("project_id")]
                    mark_drama_cooldown(
                        drama,
                        int(live_cfg["dramaCooldownMinutes"]),
                        potential_ids=pot_ids,
                        target_project_ids=tgt_ids,
                    )
                    b["ticket"] = ticket
                sent_cards.append({
                    "drama": drama,
                    "dramas": [drama],
                    "ticket": ticket,
                    "reason": str(b.get("push_reason") or ""),
                    "send": res,
                })

    report = {
        "ok": True,
        "mode": "live" if (live and confirmed) else ("web" if web else "dry_run"),
        "generated_at": now.isoformat(),
        "date": date_text,
        "health_9223": health_9223,
        "login_alert": login_alert,
        "warnings": warnings,
        "universal_source": univ_source,
        "normal_source": norm_source,
        "universal_accounts_count": len(univ_accounts),
        "normal_accounts_count": len(norm_accounts),
        "raw_material_rows": len(raw_rows),
        "scan_errors_count": len(scan_errors),
        "potential_materials_count": len(potential),
        "potential_materials": potential[:200],
        "owner_inventory_source": owner_inventory_source,
        "owner_active_projects_count": len(owner_projects),
        "matched_drama_bundles_count": len(bundles),
        "locked_skipped_projects": locked_skipped,
        "drama_bundles": bundles,
        "sent_cards": sent_cards,
    }
    report["partial"]=partial
    report["project_scoped"]=scoped
    report["blocked_projects"]=list(blocked.values())
    if scoped:
        report["verified_accounts"]=sorted(good)
        report["failed_accounts"]=sorted(bad)
    if partial:
        record("preview.json",report)
    else:
        cfg.LATEST_REPORT_PATH.parent.mkdir(parents=True,exist_ok=True)
        cfg.LATEST_REPORT_PATH.write_text(json.dumps(report,ensure_ascii=False),"utf8")
        ebp_guard.complete()
    if web and (not partial or scoped):
        drafts = web_drafts(report, live_cfg, now)
        record("web-drafts.json", dict(at=report["generated_at"], drafts=drafts, scoped=scoped,
               org=str(live_cfg["ebpId"]), owner=live_cfg["ownerNoteKeyword"]))
        report["web_count"] = len(drafts)
    delivered=sum(1 for row in sent_cards if (row.get("send") or {}).get("ok"))
    if refresh_active and not partial:
        progress(f"已成功发送 {delivered} 张卡，正在刷新起量任务")
        try:
            from .active_monitor import refresh_active_raise_monitor
            active_res = refresh_active_raise_monitor(
                now=now,
                token=token,
                notify_ended=bool(live and confirmed and live_cfg.get("endNotifyEnabled", True) is not False),
                live_cfg=live_cfg,
            )
            report["active_raise_monitor"] = {
                "ok": active_res.get("ok"),
                "active_count": active_res.get("active_count", 0),
                "today_total_count": active_res.get("today_total_count", 0),
                "end_notify": active_res.get("end_notify"),
            }
        except Exception as exc:
            warnings.append(f"刷新素材起量中监控异常: {exc}")
        try:
            progress(f"已成功发送 {delivered} 张卡，正在检查归档与复盘表同步")
            from .archive import maybe_auto_finalize_and_sync
            maybe_auto_finalize_and_sync(now=now, live_cfg=live_cfg, token=token)
        except Exception as exc:
            warnings.append(f"24h 归档定稿维护异常: {exc}")
    progress("；".join(warnings) if partial else f"扫描完成，已成功发送 {delivered} 张卡")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="organization-wide dual-line potential material raise radar")
    parser.add_argument("--live", action="store_true", help="Send Feishu merged cards (requires --confirmed)")
    parser.add_argument("--confirmed", action="store_true", help="Safety gate for live notifications")
    parser.add_argument("--skip-active-check", action="store_true", help="Skip official active task check")
    parser.add_argument("--by-list", action="store_true")
    parser.add_argument("--web", action="store_true")
    args = parser.parse_args()
    report = run_once(
        live=args.live,
        confirmed=args.confirmed,
        skip_active_check=args.skip_active_check,
        refresh_active=True,by_list=args.by_list,web=args.web,
    )
    report.setdefault("web_count", 0)
    print(json.dumps({
        k: report[k] for k in (
            "ok", "mode", "generated_at", "health_9223", "warnings",
            "universal_source", "normal_source",
            "universal_accounts_count", "normal_accounts_count",
            "potential_materials_count", "matched_drama_bundles_count", "sent_cards", "scan_errors_count","partial","web_count","project_scoped",
        )
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    try:
        raise SystemExit(main())
    except ebp_guard.Limited as exc:
        print(json.dumps({"ok":False,"limited":True,"error":str(exc)},ensure_ascii=False))
        progress(str(exc),True)
        raise SystemExit(2)
    except Exception as exc:
        try:stage=json.loads((cfg.RUNTIME_DIR/"scan-progress.json").read_text("utf8"))["stage"]
        except Exception:stage="启动扫描"
        msg=stage+"失败："+(str(exc) if type(exc) is ValueError and str(exc).startswith(("清单","请至少","全域账户","常规账户","按导入","部分账户")) else reason(exc))
        if "户报表失败" in str(exc) and type(exc) is ValueError:msg=str(exc)
        progress(msg,True)
        print(json.dumps({"ok":False,"error":msg},ensure_ascii=False))
        raise SystemExit(1)
