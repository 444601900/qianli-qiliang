#!/usr/bin/env python3
"""Sync SQLite raise_task_archive records to Feishu Bitable (多维表格) via lark-cli."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.parse
from pathlib import Path
from typing import Any, Callable

from . import archive as arc
from . import config as cfg
from .collector import beijing_now

BITABLE_SCHEMA_FIELDS: list[dict[str, Any]] = [
    {"name": "任务ID", "type": "text"},
    {"name": "起量日期", "type": "text"},
    {"name": "剧目名称", "type": "text"},
    {"name": "抖音号", "type": "text"},
    {"name": "主体", "type": "text"},
    {"name": "项目ID", "type": "text"},
    {"name": "项目名称", "type": "text"},
    {"name": "起量模式", "type": "select", "options": [{"name": "放量探索"}, {"name": "常规起量"}, {"name": "未知"}]},
    {"name": "档位标签", "type": "text"},
    {"name": "预算(元)", "type": "number"},
    {"name": "时长(h)", "type": "number"},
    {"name": "实际消耗(元)", "type": "number"},
    {"name": "24h GMV(元)", "type": "number"},
    {"name": "24h ROI", "type": "number"},
    {"name": "预算消化率(%)", "type": "number"},
    {"name": "数据状态", "type": "select", "options": [{"name": "24h终版"}, {"name": "待24h回刷"}, {"name": "进行中"}]},
    {"name": "结束原因", "type": "text"},
    {"name": "来源端", "type": "text"},
    {"name": "Top素材摘要", "type": "text"},
]


def parse_bitable_url(url_or_token: str) -> tuple[str, str]:
    """Extract (app_token, table_id) from a Feishu Bitable URL or bare app_token."""
    s = str(url_or_token or "").strip()
    if not s:
        return "", ""
    m_base = re.search(r"/base/([A-Za-z0-9_-]+)", s)
    app_token = m_base.group(1) if m_base else (s if re.fullmatch(r"[A-Za-z0-9_-]{12,}", s) else "")
    table_id = ""
    try:
        parsed = urllib.parse.urlparse(s)
        qs = urllib.parse.parse_qs(parsed.query)
        cand = (qs.get("table") or [""])[0].strip()
        if cand:
            table_id = cand
    except Exception:
        pass
    if not table_id:
        m_tbl = re.search(r"(tbl[A-Za-z0-9]+)", s)
        if m_tbl:
            table_id = m_tbl.group(1)
    return app_token, table_id


def task_to_bitable_fields(task: dict[str, Any]) -> dict[str, Any]:
    sw = str(task.get("adjust_switch") or "OFF").strip().upper()
    mode_txt = "放量探索" if sw == "ON" else ("常规起量" if sw == "OFF" else "未知")
    fin = str(task.get("finalize_state") or "ended_wait_24h")
    state_txt = {"finalized": "24h终版", "ended_wait_24h": "待24h回刷", "running": "进行中"}.get(fin, "待24h回刷")
    tier_lbl = str(task.get("tier_label") or "") or arc.format_tier_label(
        str(task.get("tier_key") or ""),
        sw,
        float(task.get("raise_budget") or 0),
        float(task.get("adjust_duration") or 0),
    )
    end_reasons = task.get("end_reasons") or []
    reasons_txt = "；".join(str(x) for x in end_reasons if x)
    mats = task.get("materials") or []
    mat_parts = []
    for m in mats[:3]:
        if not isinstance(m, dict):
            continue
        mname = str(m.get("material_name") or m.get("material_id") or "")[:24]
        mc = float(m.get("stat_cost") or 0)
        mr = float(m.get("roi_24h") or 0)
        mat_parts.append(f"{mname}(¥{mc:.0f}/ROI {mr:.2f})")

    return {
        "任务ID": str(task.get("task_id") or ""),
        "起量日期": str(task.get("task_date") or ""),
        "剧目名称": str(task.get("drama_name") or "未知剧目"),
        "抖音号": str(task.get("aweme_name") or ""),
        "主体": str(task.get("company") or ""),
        "项目ID": str(task.get("project_id") or ""),
        "项目名称": str(task.get("project_name") or ""),
        "起量模式": mode_txt,
        "档位标签": tier_lbl,
        "预算(元)": round(float(task.get("raise_budget") or 0), 2),
        "时长(h)": round(float(task.get("adjust_duration") or 0), 2),
        "实际消耗(元)": round(float(task.get("stat_cost") or 0), 2),
        "24h GMV(元)": round(float(task.get("billing_gmv_24h") or 0), 2),
        "24h ROI": round(float(task.get("roi_24h") or 0), 2),
        "预算消化率(%)": round(float(task.get("budget_progress_pct") or 0), 1),
        "数据状态": state_txt,
        "结束原因": reasons_txt,
        "来源端": str(task.get("source") or ""),
        "Top素材摘要": " | ".join(mat_parts),
    }


def _run_lark_cli(args: list[str], *, timeout: int = 45) -> dict[str, Any]:
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    from vault import load,profile_env
    env,_ = profile_env(load())
    proc = subprocess.run([str(cfg.REPO_ROOT / "runtime/lark-cli.exe"), "--profile", "raise-kit", *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, env=env, **kwargs)
    out = str(proc.stdout or "").strip()
    idx = out.find("{")
    parsed: dict[str, Any] = {}
    if idx >= 0:
        try:
            parsed = json.loads(out[idx:])
        except Exception:
            parsed = {}
    if proc.returncode != 0 and not parsed:
        return {"ok": False, "code": proc.returncode, "error": (proc.stderr or out)[:300]}
    return parsed if parsed else {"ok": proc.returncode == 0, "raw": out[:300]}


def init_bitable_base(
    *,
    name: str = "本组织 潜力素材起量历史复盘",
    table_name: str = "起量任务复盘",
    identity: str = "user",
    save_config: bool = True,
    config_path: Path | None = None,
    cli_runner: Callable[[list[str]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    runner = cli_runner or _run_lark_cli
    res = runner([
        "base", "+base-create",
        "--as", str(identity or "user"),
        "--name", name,
        "--table-name", table_name,
        "--time-zone", "Asia/Shanghai",
        "--fields", json.dumps(BITABLE_SCHEMA_FIELDS, ensure_ascii=False),
        "--format", "json",
    ])
    data = res.get("data") if isinstance(res.get("data"), dict) else res
    app_info = data.get("app") if isinstance(data.get("app"), dict) else (data.get("base") if isinstance(data.get("base"), dict) else data)
    tbl_info = data.get("table") if isinstance(data.get("table"), dict) else {}
    app_token = str(
        (app_info or {}).get("app_token")
        or (app_info or {}).get("base_token")
        or data.get("app_token")
        or data.get("base_token")
        or ""
    ).strip()
    table_id = str(
        (tbl_info or {}).get("table_id")
        or (tbl_info or {}).get("id")
        or data.get("table_id")
        or (data.get("default_table_id") or "")
        or ((app_info or {}).get("default_table_id") or "")
    ).strip()
    url = str((app_info or {}).get("url") or data.get("url") or "").strip()
    if not url and app_token:
        url = f"https://feishu.cn/base/{app_token}" + (f"?table={table_id}" if table_id else "")

    if not app_token or not table_id:
        return {"ok": False, "error": f"创建飞书多维表格未返回完整 app_token/table_id: {json.dumps(res, ensure_ascii=False)[:260]}"}

    if save_config:
        cpath = config_path or cfg.CONFIG_JSON_PATH
        cur_cfg: dict[str, Any] = {}
        if cpath.exists():
            try:
                cur_cfg = json.loads(cpath.read_text(encoding="utf-8"))
            except Exception:
                cur_cfg = {}
        cur_cfg.update({
            "bitableEnabled": True,
            "bitableAppToken": app_token,
            "bitableTableId": table_id,
            "bitableUrl": url,
            "bitableSyncIdentity": str(identity or "user"),
        })
        cpath.parent.mkdir(parents=True, exist_ok=True)
        tmp = cpath.with_suffix(".tmp")
        tmp.write_text(json.dumps(cur_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(cpath)

    return {
        "ok": True,
        "app_token": app_token,
        "table_id": table_id,
        "url": url,
        "saved_config": save_config,
    }


def _extract_batch_records(resp: dict[str, Any]) -> list[dict[str, Any]]:
    data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
    recs = (data or {}).get("records")
    return recs if isinstance(recs, list) else []


def sync_archive_to_bitable(
    *,
    days: int = 30,
    only_finalized: bool = False,
    dry_run: bool = False,
    force_all: bool = False,
    live_cfg: dict[str, Any] | None = None,
    core_url: str = arc.DEFAULT_CORE_URL,
    http_get_fn: Callable[[str, dict[str, Any] | None], dict[str, Any]] | None = None,
    http_post_fn: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    cli_runner: Callable[[list[str]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    c = live_cfg or cfg.load_live_config()
    app_token = str(c.get("bitableAppToken") or "").strip()
    table_id = str(c.get("bitableTableId") or "").strip()
    if (not app_token or not table_id) and c.get("bitableUrl"):
        p_app, p_tbl = parse_bitable_url(str(c.get("bitableUrl") or ""))
        app_token = app_token or p_app
        table_id = table_id or p_tbl
    if not app_token or not table_id:
        return {"ok": False, "error": "尚未配置飞书多维表格 bitableAppToken / bitableTableId（请先一键建表或粘贴多维表格链接）"}

    cur = beijing_now()
    eff_days = min(max(1, int(days or 30)), 90)
    start_date = (cur.date() - __import__("datetime").timedelta(days=eff_days - 1)).strftime("%Y-%m-%d")
    end_date = cur.strftime("%Y-%m-%d")

    get_fn = http_get_fn or (lambda p, q: arc._core_get(p, q, core_url=core_url))
    post_fn = http_post_fn or (lambda p, b: arc._core_post(p, b, core_url=core_url))
    runner = cli_runner or _run_lark_cli

    query_params: dict[str, Any] = {"startDate": start_date, "endDate": end_date, "limit": 1000}
    if only_finalized:
        query_params["finalizeState"] = "finalized"
    arch_resp = get_fn("/api/potential-raise/archive", query_params)
    rows = list(arch_resp.get("tasks") or [])

    to_create: list[dict[str, Any]] = []
    to_update: list[dict[str, Any]] = []
    for r in rows:
        if not isinstance(r, dict) or not r.get("task_id"):
            continue
        if str(r.get("verify_state") or "verified").strip().lower() == "unverified":
            continue
        rid = str(r.get("bitable_record_id") or "").strip()
        synced_at = str(r.get("bitable_synced_at") or "").strip()
        updated_at = str(r.get("updated_at") or "").strip()
        if not rid:
            to_create.append(r)
        elif force_all or not synced_at or (updated_at and updated_at > synced_at):
            to_update.append(r)

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "total_rows": len(rows),
            "to_create": len(to_create),
            "to_update": len(to_update),
            "app_token": app_token,
            "table_id": table_id,
        }

    identity = str(c.get("bitableSyncIdentity") or "user").strip() or "user"
    synced_ts = cur.isoformat()
    mark_updates: list[dict[str, Any]] = []
    warnings: list[str] = []
    created_cnt = 0
    updated_cnt = 0

    for i in range(0, len(to_create), 25):
        batch = to_create[i:i + 25]
        payload = {"records": [{"fields": task_to_bitable_fields(item)} for item in batch]}
        resp = runner([
            "api", "POST",
            f"/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/records/batch_create",
            "--as", identity,
            "--data", json.dumps(payload, ensure_ascii=False),
        ])
        recs = _extract_batch_records(resp)
        if not recs:
            warnings.append(f"batch_create 失败: {json.dumps(resp, ensure_ascii=False)[:200]}")
            continue
        for item, rec in zip(batch, recs):
            rid = str((rec or {}).get("record_id") or "").strip()
            if rid:
                created_cnt += 1
                mark_updates.append({
                    "task_id": item["task_id"],
                    "bitable_record_id": rid,
                    "bitable_synced_at": synced_ts,
                })

    for i in range(0, len(to_update), 25):
        batch = to_update[i:i + 25]
        payload = {
            "records": [
                {"record_id": str(item["bitable_record_id"]), "fields": task_to_bitable_fields(item)}
                for item in batch
            ]
        }
        resp = runner([
            "api", "POST",
            f"/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/records/batch_update",
            "--as", identity,
            "--data", json.dumps(payload, ensure_ascii=False),
        ])
        recs = _extract_batch_records(resp)
        if recs:
            for item, rec in zip(batch, recs):
                rid = str((rec or {}).get("record_id") or item["bitable_record_id"]).strip()
                updated_cnt += 1
                mark_updates.append({
                    "task_id": item["task_id"],
                    "bitable_record_id": rid,
                    "bitable_synced_at": synced_ts,
                })
        else:
            # 远端记录可能被人为删除，逐条回退重创建
            for item in batch:
                c_resp = runner([
                    "api", "POST",
                    f"/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/records",
                    "--as", identity,
                    "--data", json.dumps({"fields": task_to_bitable_fields(item)}, ensure_ascii=False),
                ])
                c_data = c_resp.get("data") if isinstance(c_resp.get("data"), dict) else c_resp
                rec = (c_data or {}).get("record") if isinstance((c_data or {}).get("record"), dict) else c_data
                new_rid = str((rec or {}).get("record_id") or "").strip()
                if new_rid:
                    created_cnt += 1
                    mark_updates.append({
                        "task_id": item["task_id"],
                        "bitable_record_id": new_rid,
                        "bitable_synced_at": synced_ts,
                    })
                else:
                    warnings.append(f"更新/重建任务 {item.get('task_id')} 失败")

    if mark_updates:
        post_fn("/api/potential-raise/archive/mark-bitable", {"updates": mark_updates})

    return {
        "ok": len(warnings) == 0,
        "created": created_cnt,
        "updated": updated_cnt,
        "total_rows": len(rows),
        "app_token": app_token,
        "table_id": table_id,
        "url": str(c.get("bitableUrl") or f"https://feishu.cn/base/{app_token}?table={table_id}"),
        "warnings": warnings[:10],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync potential raise SQLite archive to Feishu Bitable")
    parser.add_argument("--init-base", action="store_true", help="Create new Feishu Bitable base and save config")
    parser.add_argument("--name", default="本组织 潜力素材起量历史复盘")
    parser.add_argument("--identity", default="user", choices=["user", "bot"])
    parser.add_argument("--sync", action="store_true", help="Sync SQLite archive rows to Feishu Bitable")
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--only-finalized", action="store_true")
    parser.add_argument("--force-all", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if args.init_base:
        res = init_bitable_base(name=args.name, identity=args.identity)
    elif args.sync:
        res = sync_archive_to_bitable(
            days=args.days,
            only_finalized=args.only_finalized,
            dry_run=args.dry_run,
            force_all=args.force_all,
        )
    else:
        res = {"ok": False, "error": "请指定 --init-base 或 --sync"}
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    raise SystemExit(main())
