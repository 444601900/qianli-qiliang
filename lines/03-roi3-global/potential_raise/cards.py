#!/usr/bin/env python3
"""Feishu Card 2.0 builders for same-drama merged potential material raise (org-wide Top-5)."""
from __future__ import annotations

import os
from datetime import datetime
from typing import Any
from urllib.parse import quote

from . import config as cfg


def _short_subject_label(company: str) -> str:
    txt = str(company or "").strip()
    return txt[:8] if len(txt) > 8 else txt


EXPLORE_PRESET_TIERS: tuple[tuple[str, int, int], ...] = (
    ("exp_300_3", 300, 3),
    ("exp_500_3", 500, 3),
    ("exp_1000_3", 1000, 3),
    ("exp_2000_3", 2000, 3),
    ("exp_3000_3", 3000, 3),
    ("exp_5000_3", 5000, 3),
    ("exp_1000_6", 1000, 6),
    ("exp_2000_6", 2000, 6),
)


def _build_raise_controls_elements(c: dict[str, Any]) -> list[dict[str, Any]]:
    """Build Feishu Card 2.0 form elements: 9-tier select_static preset + custom budget/hours fallback."""
    reg_budget = float(c.get("raiseBudget") or cfg.RAISE_BUDGET)
    reg_hours = float(c.get("raiseHours") or cfg.RAISE_HOURS)
    exp_budget = float(c.get("exploreRaiseBudget") or cfg.EXPLORE_RAISE_BUDGET)
    exp_hours = float(c.get("exploreRaiseHours") or cfg.EXPLORE_RAISE_HOURS)
    sw_raw = str(c.get("raiseIntensitySwitch") or "OFF").strip().upper()
    is_explore_on = sw_raw == "ON"

    preset_options: list[dict[str, Any]] = [
        {
            "text": {"tag": "plain_text", "content": f"常规起量 · ¥{reg_budget:,.0f} / {reg_hours:g}h"},
            "value": "reg",
        },
        *[
            {
                "text": {"tag": "plain_text", "content": f"放量探索 · ¥{b:,} / {h}h"},
                "value": val,
            }
            for val, b, h in EXPLORE_PRESET_TIERS
        ],
    ]

    prefill_budget = str(c.get("cardPrefillBudget") or "").strip()
    prefill_hours = str(c.get("cardPrefillHours") or "").strip()
    try:
        chk_b = float(prefill_budget) if prefill_budget else (exp_budget if is_explore_on else reg_budget)
    except Exception:
        chk_b = None
    try:
        chk_h = float(prefill_hours) if prefill_hours else (exp_hours if is_explore_on else reg_hours)
    except Exception:
        chk_h = None

    initial_opt = "reg"
    keep_prefill = bool(prefill_budget or prefill_hours)
    if not is_explore_on:
        initial_opt = "reg"
        if chk_b is not None and chk_h is not None and abs(chk_b - reg_budget) < 1e-6 and abs(chk_h - reg_hours) < 1e-6:
            keep_prefill = False
    else:
        matched_val = ""
        if chk_b is not None and chk_h is not None:
            for val, b, h in EXPLORE_PRESET_TIERS:
                if abs(chk_b - b) < 1e-6 and abs(chk_h - h) < 1e-6:
                    matched_val = val
                    break
        if matched_val:
            initial_opt = matched_val
            keep_prefill = False
        else:
            initial_opt = "exp_1000_3"

    preset_el: dict[str, Any] = {
        "tag": "select_static",
        "name": "raise_preset",
        "width": "fill",
        "required": False,
        "placeholder": {"tag": "plain_text", "content": "选择起量档位"},
        "initial_option": initial_opt,
        "options": preset_options,
    }

    budget_el: dict[str, Any] = {
        "tag": "input",
        "name": "raise_budget",
        "input_type": "text",
        "max_length": 12,
        "width": "fill",
        "required": False,
        "label": {"tag": "plain_text", "content": "自定义预算（元）"},
        "label_position": "left",
        "placeholder": {
            "tag": "plain_text",
            "content": "留空按上方所选档位，手填优先",
        },
    }
    if keep_prefill and prefill_budget:
        budget_el["default_value"] = prefill_budget

    hours_el: dict[str, Any] = {
        "tag": "input",
        "name": "raise_hours",
        "input_type": "text",
        "max_length": 8,
        "width": "fill",
        "required": False,
        "label": {"tag": "plain_text", "content": "自定义时长（小时）"},
        "label_position": "left",
        "placeholder": {
            "tag": "plain_text",
            "content": "留空按上方所选档位（探索最低 3h）",
        },
    }
    if keep_prefill and prefill_hours:
        hours_el["default_value"] = prefill_hours

    stop_old_el: dict[str, Any] = {
        "tag": "checker",
        "name": "stop_existing",
        "checked": False,
        "text": {
            "tag": "lark_md",
            "content": "停旧开新 <font color='red'>（慎用：单项目近7天删满4次锁死，≥3次自动熔断；默认关闭）</font>",
        },
    }

    return [
        {
            "tag": "markdown",
            "content": "**起量档位** <font color='grey'>（点选即用；默认不停旧，冲突素材自动跳过）</font>",
        },
        preset_el,
        budget_el,
        hours_el,
        stop_old_el,
    ]


def _fmt_material_metrics(p: dict[str, Any], *, bold_cost: bool = True) -> str:
    cost = float(p.get("org_cost_today") or p.get("org_score_today") or 0)
    gmv = float(p.get("org_gmv_today") or 0)
    roi = float(p.get("org_roi_today") or 0)
    has_univ = ("universal" in (p.get("lines") or [])) or gmv > 0 or roi > 0
    cost_str = f"本组织消耗 **¥{cost:.0f}**" if bold_cost else f"本组织消耗 ¥{cost:.0f}"
    if has_univ:
        return f"{cost_str} · GMV ¥{gmv:.0f} · ROI {roi:.2f}"
    return cost_str


def _fmt_project_metrics(t: dict[str, Any], *, bold_cost: bool = True) -> str:
    has_key = any(k in t for k in ("project_cost_today", "project_gmv_today", "project_roi_today"))
    cost = float(t.get("project_cost_today") or 0)
    gmv = float(t.get("project_gmv_today") or 0)
    roi = float(t.get("project_roi_today") or 0)
    if not has_key and cost <= 0 and gmv <= 0 and roi <= 0:
        return ""
    cost_str = f"项目今日消耗 **¥{cost:.0f}**" if bold_cost else f"项目今日消耗 ¥{cost:.0f}"
    return f"{cost_str} · GMV ¥{gmv:.0f} · ROI {roi:.2f}"


def _fmt_roi_md(roi: float, *, has_value: bool = True, prefix: str = "") -> str:
    if not has_value:
        return f"<font color='grey'>{prefix}—</font>"
    txt = f"{prefix}{roi:.2f}"
    if roi >= 1.0:
        return f"<font color='green'>**{txt}**</font>"
    if roi >= 0.85:
        return f"<font color='orange'>**{txt}**</font>"
    return f"<font color='red'>**{txt}**</font>"


def _short_material_label(name: str, drama: str, max_len: int = 24) -> str:
    s = str(name or "").strip()
    d = str(drama or "").strip()
    if d and d != "未知剧目":
        for sep in ("-", "_", "｜", "|", " "):
            prefix = f"{d}{sep}"
            if s.startswith(prefix) and len(s) > len(prefix) + 2:
                s = s[len(prefix):].strip()
                break
    if len(s) > max_len:
        return s[: max_len - 1] + "…"
    return s


def _extract_aweme_short(t: dict[str, Any]) -> str:
    aw = str(t.get("aweme_name") or "").strip()
    if aw:
        return aw
    pname = str(t.get("project_name") or "")
    import re
    m = re.search(r"_([^_#]+)#\d{8}$", pname)
    if m and m.group(1):
        return m.group(1)
    return str(t.get("project_id") or "")[-8:]


def _build_grid_table(
    headers: list[str],
    rows: list[list[str]],
    weights: list[int],
    aligns: list[str],
) -> list[dict[str, Any]]:
    """Render a crisp borderless data table via Card 2.0 column_set (no horizontal scroll or 2-line truncation)."""
    elements: list[dict[str, Any]] = [
        {
            "tag": "column_set",
            "flex_mode": "none",
            "horizontal_spacing": "small",
            "background_style": "grey",
            "margin": "0px 0px 0px 0px",
            "columns": [
                {
                    "tag": "column",
                    "width": "weighted",
                    "weight": w,
                    "vertical_align": "center",
                    "padding": "3px 2px 3px 2px",
                    "elements": [{
                        "tag": "markdown",
                        "content": f"<font color='grey'>**{title}**</font>",
                        "text_size": "notation",
                        "text_align": align,
                    }],
                }
                for title, w, align in zip(headers, weights, aligns)
            ],
        }
    ]
    for r in rows:
        elements.append({
            "tag": "column_set",
            "flex_mode": "none",
            "horizontal_spacing": "small",
            "background_style": "default",
            "margin": "0px 0px 0px 0px",
            "columns": [
                {
                    "tag": "column",
                    "width": "weighted",
                    "weight": w,
                    "vertical_align": "center",
                    "padding": "2px 2px 2px 2px",
                    "elements": [{
                        "tag": "markdown",
                        "content": cell,
                        "text_align": align,
                    }],
                }
                for cell, w, align in zip(r, weights, aligns)
            ],
        })
        elements.append({"tag": "hr"})
    return elements


def build_drama_batch_card(bundle: dict[str, Any], ticket: str, expires_at: datetime, live_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    c = live_cfg or cfg.load_live_config()
    drama = str(bundle.get("drama_name") or "未知剧目")
    pots = bundle.get("potential_materials") or []
    targets = bundle.get("targets") or []
    tag_prefix = str(c.get("cardTagPrefix") or "")
    strategy_label = str(c.get("strategyLabel") or "").strip()
    aweme_filter_label = str(c.get("awemeFilterLabel") or "").strip()
    stop_old_notice = str(c.get("stopOldNotice") or "").strip()
    reg_budget = float(c.get("raiseBudget") or cfg.RAISE_BUDGET)
    reg_hours = float(c.get("raiseHours") or cfg.RAISE_HOURS)
    exp_budget = float(c.get("exploreRaiseBudget") or cfg.EXPLORE_RAISE_BUDGET)
    exp_hours = float(c.get("exploreRaiseHours") or cfg.EXPLORE_RAISE_HOURS)
    sw_raw = str(c.get("raiseIntensitySwitch") or "OFF").strip().upper()
    prefill_budget = str(c.get("cardPrefillBudget") or "").strip()
    prefill_hours = str(c.get("cardPrefillHours") or "").strip()

    if prefill_budget or prefill_hours:
        mode_txt = "放量探索：开启" if sw_raw == "ON" else "放量探索：关闭"
        subtitle_txt = f"命中 {len(targets)} 项 · 预填 ¥{prefill_budget or f'{reg_budget:.0f}'}/{prefill_hours or f'{reg_hours:g}'}h · {mode_txt}"
    else:
        subtitle_txt = f"命中 {len(targets)} 项 · 常规 ¥{reg_budget:.0f}/{reg_hours:g}h · 探索 ¥{exp_budget:.0f}/{exp_hours:g}h"

    body_top_elements: list[dict[str, Any]] = []

    hint_parts = []
    if strategy_label:
        hint_parts.append(f"选材：{strategy_label}")
    if aweme_filter_label:
        hint_parts.append(f"抖音号：{aweme_filter_label}")
    if stop_old_notice:
        hint_parts.append(f"⚠ {stop_old_notice}")
    if hint_parts:
        body_top_elements.append({
            "tag": "markdown",
            "margin": "0px 0px 6px 0px",
            "content": f"<font color='grey'>{' · '.join(hint_parts)}</font>",
        })

    hist_line = _fmt_history_profile_line(bundle.get("history_profile"))
    if hist_line:
        body_top_elements.append({
            "tag": "markdown",
            "margin": "0px 0px 6px 0px",
            "content": hist_line,
        })

    # 表 1：本组织潜力素材仿表（3 列双行 5:3:3，PC 与手机 280px 双端零溢屏）
    if pots:
        mat_rows: list[list[str]] = []
        for idx, p in enumerate(pots[:5], 1):
            cost = float(p.get("org_cost_today") or p.get("org_score_today") or 0)
            gmv = float(p.get("org_gmv_today") or 0)
            roi = float(p.get("org_roi_today") or 0)
            has_univ = ("universal" in (p.get("lines") or [])) or gmv > 0 or roi > 0
            delta = float(p.get("gmv_1h_delta") or 0)
            tags = "/".join(p.get("hit_tags") or []) or "潜力"
            short_m = _short_material_label(str(p.get("material_name") or p.get("material_id")), drama, max_len=18)
            gmv_txt = f"GMV ¥{gmv:,.0f}" if has_univ else "常规线"
            rate_md = f"<font color='orange'>¥{delta:,.0f}/h</font>" if delta > 0 else "<font color='grey'>¥0/h</font>"
            mat_rows.append([
                f"**{idx}. {short_m}**\n<font color='grey'>{p.get('account_count') or 1}户 · {tags}</font>",
                f"**¥{cost:,.0f}**\n<font color='grey'>{gmv_txt}</font>",
                f"{_fmt_roi_md(roi, has_value=has_univ, prefix='ROI ')}\n{rate_md}",
            ])
        mat_title = f"**本组织潜力素材信号（双线 Top{len(mat_rows)}）**"
        if len(pots) > 5:
            mat_title += f" <font color='grey'>共 {len(pots)} 条</font>"
        body_top_elements.append({"tag": "markdown", "margin": "0px 0px 4px 0px", "content": mat_title})
        body_top_elements.extend(_build_grid_table(
            ["素材 / 标签", "消耗 / GMV", "ROI / 时速"],
            mat_rows,
            [5, 3, 3],
            ["left", "right", "right"],
        ))
    else:
        body_top_elements.append({
            "tag": "markdown",
            "margin": "0px 0px 6px 0px",
            "content": "**本组织潜力素材信号**：<font color='grey'>同剧王牌选材</font>",
        })

    # 表 2：命中你的目标项目仿表（3 列双行 5:3:3）
    proj_rows: list[list[str]] = []
    for t in targets[:8]:
        pid = str(t.get("project_id") or "")
        mats = t.get("materials") or []
        p_cost = float(t.get("project_cost_today") or 0)
        p_gmv = float(t.get("project_gmv_today") or 0)
        p_roi = float(t.get("project_roi_today") or 0)
        has_p_met = any(k in t for k in ("project_cost_today", "project_gmv_today", "project_roi_today")) or p_cost > 0 or p_gmv > 0
        aweme = _extract_aweme_short(t)
        del_cnt = int(t.get("delete_count_7d") or 0)
        del_badge = ""
        if del_cnt >= 3:
            del_badge = f" · <font color='red'>⚠近7日删{del_cnt}/4(禁停旧)</font>"
        elif del_cnt > 0:
            del_badge = f" · <font color='orange'>近7日删{del_cnt}/4</font>"
        conflict_ids = {str(x) for x in (t.get("active_conflict_material_ids") or []) if x}
        conf_cnt = sum(1 for m in mats if str(m.get("material_id") or "") in conflict_ids)
        new_cnt = max(0, len(mats) - conf_cnt)
        if conf_cnt > 0:
            del_badge += f" · <font color='orange'>已有{conf_cnt}条素材在跑</font>"
        cost_col = f"**¥{p_cost:,.0f}**\n<font color='grey'>GMV ¥{p_gmv:,.0f}</font>" if has_p_met else "<font color='grey'>—</font>"
        roi_md = _fmt_roi_md(p_roi, has_value=has_p_met and (p_cost > 0 or p_gmv > 0 or p_roi > 0), prefix="ROI ")
        mat_tag = (
            f"<text_tag color='orange'>新起{new_cnt}/在跑{conf_cnt}</text_tag>"
            if conf_cnt > 0
            else f"<text_tag color='blue'>Top{len(mats)}</text_tag>"
        )
        proj_rows.append([
            f"**{aweme}**\n<font color='grey'>…{pid[-8:]}</font>{del_badge}",
            cost_col,
            f"{roi_md}\n{mat_tag}",
        ])
    proj_title = f"**命中你的目标项目（共 {len(targets)} 个）**"
    if len(targets) > 8:
        proj_title += f" <font color='grey'>展示前 8 个</font>"
    body_top_elements.append({"tag": "markdown", "margin": "10px 0px 4px 0px", "content": proj_title})
    body_top_elements.extend(_build_grid_table(
        ["抖音号 / 项目", "消耗 / GMV", "ROI / 选材"],
        proj_rows,
        [5, 3, 3],
        ["left", "right", "right"],
    ))

    # 折叠 ID 明细面板
    id_lines: list[str] = []
    if pots:
        id_lines.append("**潜力素材 ID**")
        for idx, p in enumerate(pots[:5], 1):
            id_lines.append(f"- {idx}. `{p.get('material_id')}` {str(p.get('material_name') or p.get('material_id'))[:44]}")
    if targets:
        id_lines.append("**目标项目 / 账户 ID**")
        for idx, t in enumerate(targets[:8], 1):
            id_lines.append(f"- {idx}. 项目 `{t.get('project_id')}` · 账户 `{t.get('advertiser_id')}` · {str(t.get('project_name') or '')[:42]}")
    if id_lines:
        body_top_elements.append({
            "tag": "collapsible_panel",
            "expanded": False,
            "margin": "6px 0px 2px 0px",
            "border": {"color": "grey", "corner_radius": "6px"},
            "padding": "6px 10px 6px 10px",
            "header": {
                "title": {"tag": "markdown", "content": "<font color='grey'>展开 19 位项目 / 账户 / 素材 ID</font>"},
                "vertical_align": "center",
                "icon": {"tag": "standard_icon", "token": "down-small-ccm_outlined", "size": "16px 16px"},
                "icon_position": "right",
                "icon_expanded_angle": -180,
            },
            "elements": [{"tag": "markdown", "content": "\n".join(id_lines)}],
        })

    body_top_elements.append({"tag": "hr"})

    proj_checker_elements: list[dict[str, Any]] = []
    if len(targets) > 1:
        proj_hdr = f"**勾选要起量的项目** <font color='grey'>（共 {len(targets)} 个；默认勾选无冲突项目，取消勾选将跳过）</font>"
        if len(targets) > 10:
            proj_hdr += " <font color='grey'>展示前 10 个供勾选</font>"
        proj_checker_elements.append({
            "tag": "markdown",
            "margin": "0px 0px 4px 0px",
            "content": proj_hdr,
        })
        for t in targets[:10]:
            pid = str(t.get("project_id") or "").strip()
            if not pid:
                continue
            mats = t.get("materials") or []
            p_cost = float(t.get("project_cost_today") or 0)
            aweme = _extract_aweme_short(t)
            del_cnt = int(t.get("delete_count_7d") or 0)
            conflict_ids = {str(x) for x in (t.get("active_conflict_material_ids") or []) if x}
            conf_cnt = sum(1 for m in mats if str(m.get("material_id") or "") in conflict_ids)
            new_cnt = max(0, len(mats) - conf_cnt)
            has_all_active = bool(t.get("active_all_materials"))
            default_checked = (del_cnt < 4) and (not has_all_active) and (conf_cnt == 0)
            strong_mark = " <font color='green'>★</font>" if t.get("is_strong_subject") else ""
            if del_cnt >= 4:
                status_md = "<font color='red'>🔒已锁死(4/4)</font>"
            elif has_all_active:
                status_md = "<font color='orange'>全量在跑</font>"
            elif conf_cnt > 0 and new_cnt == 0:
                status_md = "<font color='orange'>所选均在跑</font>"
            elif conf_cnt > 0:
                status_md = f"<font color='orange'>新起{new_cnt}/在跑{conf_cnt}</font>"
            elif p_cost > 0:
                status_md = f"<font color='grey'>…{pid[-8:]} · 耗¥{p_cost:,.0f} · Top{len(mats)}</font>"
            else:
                status_md = f"<font color='grey'>…{pid[-8:]} · Top{len(mats)}</font>"
            proj_checker_elements.append({
                "tag": "checker",
                "name": f"p_{pid}",
                "checked": default_checked,
                "text": {
                    "tag": "lark_md",
                    "content": f"**{aweme}**{strong_mark} · {status_md}",
                },
            })
        proj_checker_elements.append({"tag": "hr"})

    submit_btn_txt = "确认起量（已勾选项目）" if len(targets) > 1 else f"确认起量（{len(targets)}个项目）"

    form_elements: list[dict[str, Any]] = [
        *proj_checker_elements,
        *_build_raise_controls_elements(c),
        {"tag": "hr"},
        {
            "tag": "column_set",
            "flex_mode": "none",
            "horizontal_spacing": "8px",
            "margin": "4px 0px 0px 0px",
            "columns": [
                {
                    "tag": "column",
                    "width": "weighted",
                    "weight": 1,
                    "elements": [{
                        "tag": "button",
                        "name": "btn_submit_batch",
                        "text": {"tag": "plain_text", "content": submit_btn_txt},
                        "type": "primary_filled",
                        "width": "fill",
                        "form_action_type": "submit",
                        "behaviors": [{
                            "type": "callback",
                            "value": {"action": "potential_batch_confirm", "ticket": ticket},
                        }],
                    }],
                },
                {
                    "tag": "column",
                    "width": "weighted",
                    "weight": 1,
                    "elements": [{
                        "tag": "button",
                        "name": "btn_cancel_batch",
                        "text": {"tag": "plain_text", "content": f"跳过（冷却{int(c['dramaCooldownMinutes'])}分钟）"},
                        "type": "default",
                        "width": "fill",
                        "behaviors": [{
                            "type": "callback",
                            "value": {"action": "potential_batch_cancel", "ticket": ticket},
                        }],
                    }],
                },
            ],
        },
    ]

    footer_txt = (
        f"<font color='grey'>{int(c['cardExpireMinutes'])} 分钟内有效，至 {expires_at:%H:%M}。"
        + (f"选材：{strategy_label}。" if strategy_label else f"起量素材 = 同剧 全组织前 {int(c['orgDramaTopK'])} 王牌素材 ∩ 项目可用素材。")
        + (f"抖音号：{aweme_filter_label}。" if aweme_filter_label else "")
        + (f"⚠ {stop_old_notice}。" if stop_old_notice else "默认不停旧，对应素材在跑自动跳过；如需关停老任务请勾选「停旧开新」。")
        + "也可在总控台 /p/potential-raise/ 精细勾选单个项目或调参。</font>"
    )

    return {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "width_mode": "default",
            "summary": {"content": f"{tag_prefix}本组织潜力素材同剧起量：{drama}（{len(targets)}个项目）"},
        },
        "header": {
            "title": {"tag": "plain_text", "content": f"📊 {tag_prefix}本组织潜力起量｜{drama}"},
            "subtitle": {"tag": "plain_text", "content": subtitle_txt},
            "template": "blue",
            "icon": {"tag": "standard_icon", "token": "todo_colorful"},
        },
        "body": {
            "direction": "vertical",
            "padding": "12px 12px 16px 12px",
            "elements": [
                *body_top_elements,
                {
                    "tag": "form",
                    "name": "potential_raise_form",
                    "elements": form_elements,
                },
                {
                    "tag": "button",
                    "name": "btn_flip_history",
                    "margin": "6px 0px 0px 0px",
                    "text": {"tag": "plain_text", "content": "📊 翻面查看该剧近7日历史明细"},
                    "type": "default",
                    "width": "fill",
                    "behaviors": [{
                        "type": "callback",
                        "value": {"action": "potential_card_show_history", "ticket": ticket},
                    }],
                },
                {
                    "tag": "markdown",
                    "margin": "8px 0px 0px 0px",
                    "content": footer_txt,
                },
            ],
        },
    }


def _short_proj_tag(t: dict[str, Any]) -> str:
    pname = str(t.get("project_name") or "")
    import re
    m = re.search(r"_([^_#]+)#\d{8}$", pname)
    base = m.group(1) if (m and m.group(1)) else str(t.get("project_id") or "")[-6:]
    if "project_cost_today" in t and float(t.get("project_cost_today") or 0) > 0:
        c = float(t.get("project_cost_today") or 0)
        g = float(t.get("project_gmv_today") or 0)
        r = float(t.get("project_roi_today") or 0)
        return f"{base}(消耗¥{c:.0f}/GMV¥{g:.0f}/ROI {r:.2f})"
    return base


def build_multi_drama_form_card(
    bundles: list[dict[str, Any]],
    ticket: str,
    expires_at: datetime,
    live_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """同批次多部剧合并为 1 张飞书 Card 2.0 表单勾选卡（单剧时直接委托单剧独立表单卡）。"""
    c = live_cfg or cfg.load_live_config()
    if len(bundles) == 1:
        return build_drama_batch_card(bundles[0], ticket, expires_at, c)
    total_dramas = len(bundles)
    total_targets = sum(len(b.get("targets") or []) for b in bundles)
    first_name = str((bundles[0].get("drama_name") if bundles else "") or "未知剧目")
    tag_prefix = str(c.get("cardTagPrefix") or "")
    strategy_label = str(c.get("strategyLabel") or "").strip()
    aweme_filter_label = str(c.get("awemeFilterLabel") or "").strip()
    stop_old_notice = str(c.get("stopOldNotice") or "").strip()
    sw_raw = str(c.get("raiseIntensitySwitch") or "").strip().upper()
    intensity_txt = "放量探索：开启" if sw_raw == "ON" else ("放量探索：关闭" if sw_raw == "OFF" else str(c.get("raiseIntensityLabel") or "关闭"))
    title = (
        f"🔥 {tag_prefix}本组织潜力起量待确认｜{first_name}"
        if total_dramas == 1
        else f"🔥 {tag_prefix}本组织潜力起量待确认｜共 {total_dramas} 部剧 · {total_targets} 个项目"
    )
    summary_txt = f"{tag_prefix}本组织潜力起量：{first_name}" if total_dramas == 1 else f"{tag_prefix}本组织潜力起量：{first_name}等{total_dramas}部剧（{total_targets}个项目）"

    form_elements: list[dict[str, Any]] = []
    for idx, b in enumerate(bundles):
        drama = str(b.get("drama_name") or "未知剧目")
        targets = b.get("targets") or []
        pots = b.get("potential_materials") or []
        max_score = float(b.get("max_org_score") or 0)
        max_rate = float(b.get("max_1h_delta") or 0)
        rate_txt = f"消耗时速 ¥{max_rate:.0f}/h" if max_rate > 0 else "当日达标"

        if idx > 0:
            form_elements.append({"tag": "hr"})

        form_elements.append({
            "tag": "checker",
            "name": f"d_{idx}",
            "checked": True,
            "text": {
                "tag": "lark_md",
                "content": f"**{idx + 1}. {drama}**（本组织消耗 ¥{max_score:.0f} · {rate_txt} · {len(targets)}个项目）",
            },
        })

        # 紧凑摘要：Top 2 视频素材 + 命中抖音号
        top_mats = []
        for p in pots[:2]:
            mname = str(p.get("material_name") or p.get("material_id"))[:36]
            tags = "/".join(p.get("hit_tags") or [])
            top_mats.append(f"`{p.get('material_id')}` {mname}（{_fmt_material_metrics(p, bold_cost=False)} · {tags}）")
        proj_tags = " / ".join(_short_proj_tag(t) for t in targets[:6])
        if len(targets) > 6:
            proj_tags += f" 等{len(targets)}个"
        detail_md = f"<font color='grey'>素材：{'；'.join(top_mats) or '同剧Top5'}\n项目：{proj_tags}</font>"
        form_elements.append({"tag": "markdown", "margin": "0px 0px 4px 22px", "content": detail_md})

    form_elements.append({"tag": "hr"})
    form_elements.extend(_build_raise_controls_elements(c))
    form_elements.append({"tag": "hr"})
    form_elements.append({
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "8px",
        "margin": "4px 0px 0px 0px",
        "columns": [
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "elements": [{
                    "tag": "button",
                    "name": "btn_submit_batch",
                    "text": {"tag": "plain_text", "content": f"确认起量已勾选项（默认全选 {total_dramas} 部）"},
                    "type": "primary_filled",
                    "width": "fill",
                    "form_action_type": "submit",
                    "behaviors": [{
                        "type": "callback",
                        "value": {"action": "potential_batch_confirm", "ticket": ticket},
                    }],
                }],
            },
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "elements": [{
                    "tag": "button",
                    "name": "btn_cancel_batch",
                    "text": {"tag": "plain_text", "content": f"全部跳过（冷却{int(c['dramaCooldownMinutes'])}分钟）"},
                    "type": "default",
                    "width": "fill",
                    "behaviors": [{
                        "type": "callback",
                        "value": {"action": "potential_batch_cancel", "ticket": ticket},
                    }],
                }],
            },
        ],
    })

    return {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "width_mode": "default",
            "summary": {"content": summary_txt},
        },
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "subtitle": {
                "tag": "plain_text",
                "content": f"默认全选，取消不需要的剧后点确认 · 预算 ¥{float(c['raiseBudget']):.0f} / {float(c['raiseHours']):g}h / {intensity_txt}",
            },
            "template": "orange",
            "icon": {"tag": "standard_icon", "token": "todo_colorful"},
        },
        "body": {
            "direction": "vertical",
            "padding": "12px 12px 16px 12px",
            "elements": [
                {
                    "tag": "form",
                    "name": "potential_raise_form",
                    "elements": form_elements,
                },
                {
                    "tag": "markdown",
                    "margin": "8px 0px 0px 0px",
                    "content": (
                        f"<font color='grey'>{int(c['cardExpireMinutes'])} 分钟内有效，至 {expires_at:%H:%M}。"
                        + (f"选材：{strategy_label}。" if strategy_label else f"每部剧选用 全组织前 {int(c['orgDramaTopK'])} 王牌视频素材 ∩ 项目可用素材。")
                        + (f"抖音号：{aweme_filter_label}。" if aweme_filter_label else "")
                        + (f"⚠ {stop_old_notice}。" if stop_old_notice else "默认不停旧，对应素材在跑自动跳过；如需关停老任务请勾选「停旧开新」。")
                        + "也可在总控台 /p/potential-raise/ 精细勾选单个项目。</font>"
                    ),
                },
            ],
        },
    }


def _fmt_history_profile_line(profile: dict[str, Any] | None) -> str:
    if not isinstance(profile, dict) or int(profile.get("taskCount") or 0) <= 0:
        return ""
    cnt = int(profile.get("taskCount") or 0)
    cost = float(profile.get("totalCost") or 0)
    roi = float(profile.get("roi24h") or 0)
    best_parts = []
    best_aw = str(profile.get("bestAweme") or "").strip()
    if best_aw:
        best_r = float(profile.get("bestAwemeRoi") or 0)
        best_parts.append(f"{best_aw} {best_r:.2f}" if best_r > 0 else best_aw)
    best_tier = str(profile.get("bestTierLabel") or "").strip()
    if best_tier:
        best_parts.append(best_tier)
    best_txt = f"（最佳：{' · '.join(best_parts)}）" if best_parts else ""
    return f"📊 **近7日起量战绩**：{cnt} 次 · 消耗 ¥{cost:,.0f} · 24h {_fmt_roi_md(roi, prefix='ROI ')}{best_txt}"


def _fmt_history_cell(profile: dict[str, Any] | None) -> str:
    if not isinstance(profile, dict) or int(profile.get("taskCount") or 0) <= 0:
        return "<font color='grey'>近7日无起量\n新机会</font>"
    cnt = int(profile.get("taskCount") or 0)
    roi = float(profile.get("roi24h") or 0)
    best_aw = str(profile.get("bestAweme") or "").strip()
    sub = best_aw.replace("漫剧屋", "").replace("漫剧社", "") if best_aw else f"胜率{float(profile.get('winRate') or 0):.0f}%"
    return f"{cnt}次 · {_fmt_roi_md(roi, prefix='ROI ')}\n<font color='grey'>{sub}</font>"


def build_digest_summary_card(
    bundles: list[dict[str, Any]],
    sub_tickets: list[str],
    digest_ticket: str,
    expires_at: datetime,
    live_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build 1 compact Feishu Card 2.0 digest for all matched dramas in one round."""
    c = live_cfg or cfg.load_live_config()
    if len(bundles) == 1 and sub_tickets:
        return build_drama_batch_card(bundles[0], sub_tickets[0], expires_at, c)

    tag_prefix = str(c.get("cardTagPrefix") or "")
    fold_th = float(c.get("digestLowRoiFoldThreshold") if c.get("digestLowRoiFoldThreshold") is not None else 0.6)
    console_base = str(os.environ.get("RAISE_CONSOLE_ORIGIN") or c.get("consoleBaseUrl") or "http://127.0.0.1:19971").rstrip("/")
    cooldown_min = int(c.get("dramaCooldownMinutes") or cfg.DRAMA_COOLDOWN_MINUTES)

    items = [
        (b, sub_tickets[idx] if idx < len(sub_tickets) else f"{digest_ticket}_{idx}")
        for idx, b in enumerate(bundles)
    ]
    items.sort(key=lambda pair: (float(pair[0].get("max_1h_delta") or 0), float(pair[0].get("max_org_score") or 0)), reverse=True)

    primary_items: list[tuple[dict[str, Any], str]] = []
    low_roi_items: list[tuple[dict[str, Any], str]] = []
    for b, st in items:
        hp = b.get("history_profile") if isinstance(b.get("history_profile"), dict) else None
        if hp and int(hp.get("taskCount") or 0) >= 2 and float(hp.get("totalCost") or 0) > 0 and float(hp.get("roi24h") or 0) < fold_th:
            low_roi_items.append((b, st))
        else:
            primary_items.append((b, st))

    if not primary_items and low_roi_items:
        primary_items = low_roi_items
        low_roi_items = []

    def _extract_bundle_mat_metrics(b: dict[str, Any]) -> tuple[float, float, float, float, bool]:
        pots = b.get("potential_materials") or []
        top_p = pots[0] if pots and isinstance(pots[0], dict) else {}
        cost = float(top_p.get("org_cost_today") or b.get("max_org_cost") or b.get("max_org_score") or 0)
        gmv = float(top_p.get("org_gmv_today") or b.get("max_org_gmv") or 0)
        roi = float(top_p.get("org_roi_today") or b.get("top_org_roi") or 0)
        if roi <= 0 and cost > 0 and gmv > 0:
            roi = gmv / cost
        has_univ = ("universal" in (top_p.get("lines") or [])) or gmv > 0 or roi > 0
        rate = float(b.get("max_1h_delta") or 0)
        return cost, gmv, roi, rate, has_univ

    def _to_row(b: dict[str, Any]) -> list[str]:
        drama = str(b.get("drama_name") or "未知剧目")
        targets = b.get("targets") or []
        aw_list = []
        for t in targets:
            aw = _extract_aweme_short(t)
            if aw and aw not in aw_list:
                aw_list.append(aw)
        aw_txt = "/".join(a.replace("漫剧屋", "").replace("漫剧社", "") for a in aw_list[:3])
        if len(aw_list) > 3:
            aw_txt += f"+{len(aw_list) - 3}"
        cost, gmv, roi, rate, has_univ = _extract_bundle_mat_metrics(b)
        rate_md = f"<font color='orange'>¥{rate:,.0f}/h</font>" if rate > 0 else "<font color='grey'>当日达标</font>"
        line1 = f"耗 **¥{cost:,.0f}** · {rate_md}"
        line2 = (
            f"<font color='grey'>GMV ¥{gmv:,.0f}</font> · {_fmt_roi_md(roi, prefix='ROI ')}"
            if has_univ
            else "<font color='grey'>常规线 · 无全域GMV</font>"
        )
        return [
            f"**{drama}**\n<font color='grey'>{len(targets)}项 · {aw_txt or '—'}</font>",
            f"{line1}\n{line2}",
            _fmt_history_cell(b.get("history_profile")),
        ]

    total_dramas = len(items)
    total_targets = sum(len(b.get("targets") or []) for b, _ in items)
    first_name = str(items[0][0].get("drama_name") or "未知剧目") if items else "未知剧目"

    body_elements: list[dict[str, Any]] = [
        {
            "tag": "markdown",
            "margin": "0px 0px 6px 0px",
            "content": (
                f"本轮共命中 **{total_dramas} 部剧 · {total_targets} 个在投项目**（按消耗时速排序）。"
                f"<font color='grey'>电脑端建议点下方去总控台批量勾选，手机端可直接在下拉框挑剧展开单卡。</font>"
            ),
        },
        *_build_grid_table(
            ["剧名 / 命中项目", "本组织 潜力素材", "近7日起量战绩"],
            [_to_row(b) for b, _ in primary_items],
            [5, 4, 3],
            ["left", "right", "right"],
        ),
    ]

    if low_roi_items:
        body_elements.append({
            "tag": "collapsible_panel",
            "expanded": False,
            "margin": "6px 0px 4px 0px",
            "border": {"color": "grey", "corner_radius": "6px"},
            "padding": "6px 10px 6px 10px",
            "header": {
                "title": {"tag": "markdown", "content": f"<font color='grey'>已折叠 {len(low_roi_items)} 部近7日 ROI &lt; {fold_th:.2f} 剧目（点击展开）</font>"},
                "vertical_align": "center",
                "icon": {"tag": "standard_icon", "token": "down-small-ccm_outlined", "size": "16px 16px"},
                "icon_position": "right",
                "icon_expanded_angle": -180,
            },
            "elements": _build_grid_table(
                ["剧名 / 命中项目", "本组织 潜力素材", "近7日起量战绩"],
                [_to_row(b) for b, _ in low_roi_items],
                [5, 4, 3],
                ["left", "right", "right"],
            ),
        })

    ordered_for_select = [*primary_items, *low_roi_items]
    select_options = []
    for b, st in ordered_for_select:
        cost, gmv, roi, rate, has_univ = _extract_bundle_mat_metrics(b)
        opt_txt = (
            f"{b.get('drama_name')}（{len(b.get('targets') or [])}项 · 耗¥{cost:,.0f} · GMV¥{gmv:,.0f} · ROI {roi:.2f}）"
            if has_univ
            else f"{b.get('drama_name')}（{len(b.get('targets') or [])}项 · 耗¥{cost:,.0f} · 时速¥{rate:,.0f}/h）"
        )
        select_options.append({
            "text": {"tag": "plain_text", "content": opt_txt},
            "value": st,
        })

    body_elements.append({
        "tag": "form",
        "name": "potential_digest_form",
        "elements": [
            {
                "tag": "markdown",
                "margin": "4px 0px 4px 0px",
                "content": "**手机端按需挑剧下单** <font color='grey'>（选中 1 部剧后点展开，仅吐出该剧操作卡）</font>",
            },
            {
                "tag": "select_static",
                "name": "expand_ticket",
                "width": "fill",
                "required": False,
                "initial_option": select_options[0]["value"] if select_options else "",
                "placeholder": {"tag": "plain_text", "content": "选择要展开操作卡的剧目"},
                "options": select_options,
            },
            {
                "tag": "column_set",
                "flex_mode": "none",
                "horizontal_spacing": "8px",
                "margin": "6px 0px 0px 0px",
                "columns": [
                    {
                        "tag": "column",
                        "width": "weighted",
                        "weight": 1,
                        "elements": [{
                            "tag": "button",
                            "name": "btn_digest_expand",
                            "text": {"tag": "plain_text", "content": "展开所选剧操作卡"},
                            "type": "primary_filled",
                            "width": "fill",
                            "form_action_type": "submit",
                            "behaviors": [{
                                "type": "callback",
                                "value": {"action": "potential_digest_expand", "ticket": digest_ticket},
                            }],
                        }],
                    },
                    {
                        "tag": "column",
                        "width": "weighted",
                        "weight": 1,
                        "elements": [{
                            "tag": "button",
                            "name": "btn_digest_skip",
                            "text": {"tag": "plain_text", "content": f"全部跳过（冷却{cooldown_min}m）"},
                            "type": "default",
                            "width": "fill",
                            "behaviors": [{
                                "type": "callback",
                                "value": {"action": "potential_digest_skip_all", "ticket": digest_ticket},
                            }],
                        }],
                    },
                ],
            },
        ],
    })

    body_elements.append({
        "tag": "button",
        "name": "btn_open_console",
        "margin": "6px 0px 0px 0px",
        "text": {"tag": "plain_text", "content": "打开总控台批量勾选与复盘 ↗"},
        "type": "default",
        "width": "fill",
        "behaviors": [{
            "type": "open_url",
            "default_url": f"{console_base}/p/potential-raise/",
        }],
    })

    body_elements.append({
        "tag": "markdown",
        "margin": "6px 0px 0px 0px",
        "content": f"<font color='grey'>{int(c['cardExpireMinutes'])} 分钟内有效，至 {expires_at:%H:%M}。本轮汇总模式已合并 {total_dramas} 部剧为 1 张总览卡。</font>",
    })

    return {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "width_mode": "default",
            "summary": {"content": f"{tag_prefix}本组织潜力起量汇总：{first_name}等{total_dramas}部剧（{total_targets}个项目）"},
        },
        "header": {
            "title": {"tag": "plain_text", "content": f"📋 {tag_prefix}本组织潜力起量汇总｜{total_dramas} 部剧 · {total_targets} 项"},
            "subtitle": {"tag": "plain_text", "content": f"按需挑剧展开或前往总控台批量处理 · 有效期至 {expires_at:%H:%M}"},
            "template": "blue",
            "icon": {"tag": "standard_icon", "token": "todo_colorful"},
        },
        "body": {
            "direction": "vertical",
            "padding": "12px 12px 16px 12px",
            "elements": body_elements,
        },
    }


def build_drama_history_flip_card(
    drama_name: str,
    ticket: str,
    tasks: list[dict[str, Any]],
    expires_at: datetime | None,
    *,
    days: int = 7,
    live_cfg: dict[str, Any] | None = None,
    can_return_form: bool = True,
) -> dict[str, Any]:
    """Build the back-side Feishu Card 2.0 view showing per-aweme/tier/recent raise history."""
    c = live_cfg or cfg.load_live_config()
    drama = str(drama_name or "未知剧目")
    valid = [t for t in (tasks or []) if isinstance(t, dict)]

    total_cost = 0.0
    total_gmv = 0.0
    fin_cnt = 0
    win_cnt = 0
    costed_cnt = 0
    aw_map: dict[str, dict[str, Any]] = {}
    tier_map: dict[str, dict[str, Any]] = {}

    for t in valid:
        cost = float(t.get("stat_cost") or 0)
        gmv = float(t.get("billing_gmv_24h") or 0)
        roi = (gmv / cost) if cost > 0 else float(t.get("roi_24h") or 0)
        total_cost += cost
        total_gmv += gmv
        if str(t.get("finalize_state") or "") == "finalized":
            fin_cnt += 1
        if cost > 0:
            costed_cnt += 1
            if roi >= 0.8:
                win_cnt += 1
        aw = str(t.get("aweme_name") or "未识别").strip() or "未识别"
        ab = aw_map.setdefault(aw, {"label": aw, "count": 0, "cost": 0.0, "gmv": 0.0})
        ab["count"] += 1
        ab["cost"] += cost
        ab["gmv"] += gmv
        tl = str(t.get("tier_label") or "未知档位").strip() or "未知档位"
        tb = tier_map.setdefault(tl, {"label": tl, "count": 0, "cost": 0.0, "gmv": 0.0})
        tb["count"] += 1
        tb["cost"] += cost
        tb["gmv"] += gmv

    avg_roi = (total_gmv / total_cost) if total_cost > 0 else 0.0
    win_rate = (win_cnt / costed_cnt * 100.0) if costed_cnt > 0 else 0.0

    elements: list[dict[str, Any]] = []
    if not valid:
        elements.append({
            "tag": "markdown",
            "margin": "0px 0px 8px 0px",
            "content": f"《**{drama}**》近 {days} 日暂无历史起量记录（属于新机会）。",
        })
    else:
        aw_sorted = sorted(aw_map.values(), key=lambda x: x["cost"], reverse=True)[:4]
        tier_sorted = sorted(tier_map.values(), key=lambda x: x["cost"], reverse=True)[:4]
        aw_txt = " · ".join(
            f"{a['label']}({a['count']}次/{_fmt_roi_md((a['gmv'] / a['cost']) if a['cost'] > 0 else 0.0, prefix='ROI ')})"
            for a in aw_sorted
        )
        tier_txt = " · ".join(
            f"{tb['label']}({tb['count']}次/{_fmt_roi_md((tb['gmv'] / tb['cost']) if tb['cost'] > 0 else 0.0, prefix='ROI ')})"
            for tb in tier_sorted
        )
        elements.append({
            "tag": "markdown",
            "margin": "0px 0px 6px 0px",
            "content": (
                f"**汇总**：共 **{len(valid)}** 次（24h终版 {fin_cnt}） · 消耗 **¥{total_cost:,.0f}** · 24h GMV **¥{total_gmv:,.0f}** · {_fmt_roi_md(avg_roi, prefix='ROI ')} · 胜率 **{win_rate:.0f}%**\n"
                f"**分抖音号**：{aw_txt}\n"
                f"**分档位**：{tier_txt}"
            ),
        })
        rows: list[list[str]] = []
        for t in valid[:8]:
            d_txt = str(t.get("task_date") or "")[5:] or "-"
            aw_short = str(t.get("aweme_name") or "—").replace("漫剧屋", "").replace("漫剧社", "")
            tl = str(t.get("tier_label") or "未知")
            sc = float(t.get("stat_cost") or 0)
            gmv = float(t.get("billing_gmv_24h") or 0)
            rr = float(t.get("roi_24h") or ((gmv / sc) if sc > 0 else 0.0))
            st_map = {"finalized": "<font color='green'>终版</font>", "running": "<font color='blue'>在跑</font>", "ended_wait_24h": "<font color='grey'>待回刷</font>"}
            st_txt = st_map.get(str(t.get("finalize_state") or ""), "<font color='grey'>待回刷</font>")
            rows.append([
                f"**{d_txt} · {aw_short}**\n<font color='grey'>{tl}</font>",
                f"**¥{sc:,.0f}**\n<font color='grey'>GMV ¥{gmv:,.0f}</font>",
                f"{_fmt_roi_md(rr, has_value=(sc > 0 or gmv > 0), prefix='ROI ')}\n{st_txt}",
            ])
        elements.append({"tag": "markdown", "margin": "4px 0px 4px 0px", "content": f"**最近 {len(rows)} 笔起量明细**"})
        elements.extend(_build_grid_table(
            ["日期 / 抖音号·档位", "消耗 / GMV", "24h ROI / 状态"],
            rows,
            [5, 3, 3],
            ["left", "right", "right"],
        ))

    bitable_url = str(c.get("bitableUrl") or "").strip()
    if not bitable_url and c.get("bitableAppToken"):
        tbl = str(c.get("bitableTableId") or "").strip()
        bitable_url = f"https://feishu.cn/base/{c.get('bitableAppToken')}" + (f"?table={tbl}" if tbl else "")

    btn_cols: list[dict[str, Any]] = []
    if can_return_form:
        btn_cols.append({
            "tag": "column",
            "width": "weighted",
            "weight": 1,
            "elements": [{
                "tag": "button",
                "name": "btn_return_form",
                "text": {"tag": "plain_text", "content": "← 返回起量下单"},
                "type": "primary_filled",
                "width": "fill",
                "behaviors": [{
                    "type": "callback",
                    "value": {"action": "potential_card_show_form", "ticket": ticket},
                }],
            }],
        })
    if bitable_url:
        btn_cols.append({
            "tag": "column",
            "width": "weighted",
            "weight": 1,
            "elements": [{
                "tag": "button",
                "name": "btn_open_bitable",
                "text": {"tag": "plain_text", "content": "多维表格复盘 ↗"},
                "type": "default",
                "width": "fill",
                "behaviors": [{
                    "type": "open_url",
                    "default_url": bitable_url,
                }],
            }],
        })
    if len(btn_cols) == 1:
        elements.append({**btn_cols[0]["elements"][0], "margin": "6px 0px 0px 0px"})
    elif len(btn_cols) >= 2:
        elements.append({
            "tag": "column_set",
            "flex_mode": "none",
            "horizontal_spacing": "8px",
            "margin": "6px 0px 0px 0px",
            "columns": btn_cols,
        })

    exp_txt = f"操作卡有效期至 {expires_at:%H:%M}，点「返回起量下单」可继续提交。" if (can_return_form and expires_at) else "当前批次已处理或已过下单有效期，仅作复盘参考。"
    elements.append({"tag": "markdown", "margin": "6px 0px 0px 0px", "content": f"<font color='grey'>{exp_txt}</font>"})

    return {
        "schema": "2.0",
        "config": {"update_multi": True, "width_mode": "default"},
        "header": {
            "title": {"tag": "plain_text", "content": f"📊 近{days}日历史起量复盘｜{drama}"},
            "subtitle": {"tag": "plain_text", "content": f"共 {len(valid)} 次起量 · 消耗 ¥{total_cost:,.0f} · 24h ROI {avg_roi:.2f}"},
            "template": "indigo",
            "icon": {"tag": "standard_icon", "token": "todo_colorful"},
        },
        "body": {
            "direction": "vertical",
            "padding": "12px 12px 16px 12px",
            "elements": elements,
        },
    }


def build_raise_task_ended_card(
    task: dict[str, Any],
    live_cfg: dict[str, Any] | None = None,
    *,
    relaunch_ticket: str = "",
    relaunch_expires_at: datetime | None = None,
) -> dict[str, Any]:
    """Build Feishu Card 2.0 summary card when a material raise task finishes/stops."""
    c = live_cfg or cfg.load_live_config()
    console_base = str(os.environ.get("RAISE_CONSOLE_ORIGIN") or c.get("consoleBaseUrl") or "http://127.0.0.1:19971").rstrip("/")

    drama = str(task.get("drama_name") or "未知剧目").strip() or "未知剧目"
    pid = str(task.get("project_id") or "").strip()
    tid = str(task.get("task_id") or "").strip()
    pname = str(task.get("project_name") or pid or "-").strip()
    aweme = _extract_aweme_short(task)
    short_comp = _short_subject_label(str(task.get("company") or ""))
    short_comp_txt = f"（{short_comp}）" if short_comp else ""
    is_test_tier = bool(task.get("is_test_tier"))
    status_label = str(task.get("status_label") or "已结束").strip() or "已结束"

    cost = float(task.get("stat_cost") or 0.0)
    gmv = float(task.get("billing_gmv_24h") or 0.0)
    roi = float(task.get("roi_24h") or ((gmv / cost) if cost > 0 else 0.0))
    budget = float(task.get("raise_budget") or 0.0)
    duration = float(task.get("adjust_duration") or 0.0)
    raw_sw = str(task.get("adjust_material_switch") or "OFF").strip().upper()
    mode_base = "放量探索" if raw_sw == "ON" else "常规起量"
    mode_txt = f"{mode_base} ¥{budget:,.0f}/{duration:g}h" if budget > 0 else mode_base
    prog_pct = max(0.0, min(100.0, float(task.get("budget_progress_pct") or ((cost / budget * 100.0) if budget > 0 else 0.0))))

    show_cnt = int(task.get("show_cnt") or 0)
    click_cnt = int(task.get("click_cnt") or 0)
    ctr = float(task.get("ctr") or ((click_cnt / show_cnt) if show_cnt > 0 else 0.0))
    elapsed_min = float(task.get("elapsed_minutes") or 0.0)
    avg_hourly = (cost / (elapsed_min / 60.0)) if elapsed_min > 0 else 0.0

    start_raw = str(task.get("start_time") or "").strip()[:16]
    end_raw = str(task.get("real_end_time") or task.get("plan_end_time") or "").strip()[:16]
    start_short = start_raw[5:] if len(start_raw) >= 16 else (start_raw or "—")
    if end_raw and start_raw and len(end_raw) >= 16 and end_raw[:10] == start_raw[:10]:
        end_short = end_raw[11:16]
    else:
        end_short = end_raw[5:] if len(end_raw) >= 16 else (end_raw or "—")
    elapsed_txt = f"实跑 {elapsed_min / 60.0:.1f}h" if elapsed_min > 0 else "实跑 —"
    plan_txt = f" / 计划 {duration:g}h" if duration > 0 else ""
    end_reasons = [str(x).strip() for x in (task.get("end_reasons") or []) if str(x).strip()]
    reason_txt = f" · {' / '.join(end_reasons)}" if end_reasons else ""

    proj_cost = float(task.get("project_cost_today") or 0.0)
    proj_gmv = float(task.get("project_gmv_24h") or task.get("project_gmv_today") or 0.0)
    proj_roi = float(task.get("project_roi_today") or ((proj_gmv / proj_cost) if proj_cost > 0 else 0.0))

    if cost <= 0:
        template = "grey"
    elif roi >= 1.0:
        template = "green"
    elif roi >= 0.7:
        template = "orange"
    else:
        template = "red"

    title = f"🏁 [测剧档] 起量结束｜{drama}" if is_test_tier else f"🏁 起量任务结束｜{drama}"
    subtitle = f"{aweme}{short_comp_txt} · {mode_txt} · {status_label}"

    budget_sub = f"消化 {prog_pct:.0f}%（预算 ¥{budget:,.0f}）" if budget > 0 else "预算未记录"
    elements: list[dict[str, Any]] = [
        {
            "tag": "column_set",
            "flex_mode": "none",
            "horizontal_spacing": "small",
            "background_style": "grey",
            "margin": "0px 0px 8px 0px",
            "columns": [
                {
                    "tag": "column",
                    "width": "weighted",
                    "weight": 1,
                    "padding": "6px 6px 6px 6px",
                    "elements": [{
                        "tag": "markdown",
                        "content": f"**任务消耗**\n**¥{cost:,.0f}**\n<font color='grey'>{budget_sub}</font>",
                    }],
                },
                {
                    "tag": "column",
                    "width": "weighted",
                    "weight": 1,
                    "padding": "6px 6px 6px 6px",
                    "elements": [{
                        "tag": "markdown",
                        "content": f"**24h 全域 GMV**\n**¥{gmv:,.0f}**\n<font color='grey'>展示 {show_cnt:,} · 点击 {click_cnt:,} ({ctr * 100:.1f}%)</font>",
                    }],
                },
                {
                    "tag": "column",
                    "width": "weighted",
                    "weight": 1,
                    "padding": "6px 6px 6px 6px",
                    "elements": [{
                        "tag": "markdown",
                        "content": f"**任务 24h ROI**\n{_fmt_roi_md(roi, has_value=(cost > 0 or gmv > 0))}\n<font color='grey'>均速 ¥{avg_hourly:,.0f}/h</font>",
                    }],
                },
            ],
        },
        {
            "tag": "markdown",
            "margin": "0px 0px 8px 0px",
            "content": (
                f"**调控时间**：开始 {start_short} → 结束 {end_short}（{elapsed_txt}{plan_txt}{reason_txt}）\n"
                f"**项目当日大盘**：消耗 ¥{proj_cost:,.0f} · 24h GMV ¥{proj_gmv:,.0f} · {_fmt_roi_md(proj_roi, has_value=(proj_cost > 0 or proj_gmv > 0), prefix='ROI ')}\n"
                f"**所属项目**：{pname}（项目 `{pid[-8:] if pid else '-'}`）"
            ),
        },
    ]

    raw_mats = [m for m in (task.get("materials") or []) if isinstance(m, dict)]
    raw_mats.sort(key=lambda m: float(m.get("stat_cost") or 0.0), reverse=True)
    dedup_mats: list[dict[str, Any]] = []
    seen_mids: set[str] = set()
    for m in raw_mats:
        mid = str(m.get("material_id") or "").strip()
        if not mid or mid in seen_mids:
            continue
        seen_mids.add(mid)
        dedup_mats.append(m)

    review_url = f"{console_base}/p/potential-raise/?tab=review&drama={quote(drama)}"
    monitor_tab = "test-active" if is_test_tier else "active"
    monitor_url = f"{console_base}/p/potential-raise/?tab={monitor_tab}"
    valid_mat_cnt = len(dedup_mats)
    has_relaunch_form = bool(relaunch_ticket and pid and valid_mat_cnt > 0)

    if has_relaunch_form:
        tier_prefix = "测剧档 " if is_test_tier else ""
        if budget > 0 and duration > 0:
            orig_tier_label = f"{tier_prefix}{mode_base} ¥{budget:,.0f} / {duration:g}h"
        elif budget > 0:
            orig_tier_label = f"{tier_prefix}{mode_base} ¥{budget:,.0f}"
        else:
            orig_tier_label = f"{tier_prefix}{mode_base}"
        mat_title = (
            f"**本次起量素材（{valid_mat_cnt} 条，勾选保留要续拉的素材）**"
            if valid_mat_cnt > 1
            else "**本次起量素材（1 条，默认勾选）**"
        )
        form_elements: list[dict[str, Any]] = [
            {"tag": "markdown", "margin": "0px 0px 4px 0px", "content": mat_title},
        ]
        for idx, m in enumerate(dedup_mats[:5]):
            mid = str(m.get("material_id") or "").strip()
            mname = _short_material_label(str(m.get("material_name") or mid or "未命名素材"), drama, max_len=24)
            m_cost = float(m.get("stat_cost") or 0.0)
            m_rate = float(m.get("estimated_hourly_cost") or 0.0)
            m_gmv = float(m.get("billing_gmv_24h") or 0.0)
            m_roi = float(m.get("roi_24h") or ((m_gmv / m_cost) if m_cost > 0 else 0.0))
            form_elements.append({
                "tag": "checker",
                "name": f"m_{idx}",
                "checked": True,
                "text": {
                    "tag": "lark_md",
                    "content": f"**{mname}** <font color='grey'>`{mid[-8:]}`</font>",
                },
            })
            form_elements.append({
                "tag": "markdown",
                "margin": "0px 0px 4px 22px",
                "content": (
                    f"消耗 **¥{m_cost:,.0f}** · 24h GMV ¥{m_gmv:,.0f} · "
                    f"{_fmt_roi_md(m_roi, has_value=(m_cost > 0 or m_gmv > 0), prefix='ROI ')} · "
                    f"<font color='grey'>时速 ¥{m_rate:,.0f}/h</font>"
                ),
            })
        if valid_mat_cnt > 5:
            form_elements.append({
                "tag": "markdown",
                "margin": "0px 0px 4px 0px",
                "content": f"<font color='grey'>…共 {valid_mat_cnt} 条素材，卡片内展示消耗 Top 5 供勾选筛选</font>",
            })
        btn_text = (
            "继续拉起量（同项目 · 已勾选素材）"
            if valid_mat_cnt > 1
            else "继续拉起量（同项目 · 1 条素材）"
        )
        form_elements.extend([
            {"tag": "hr"},
            {
                "tag": "markdown",
                "margin": "2px 0px 4px 0px",
                "content": "**同项目同素材续拉起量** <font color='grey'>（留空直接点按钮保持原样；填预算/时长则按自定义放量探索续拉）</font>",
            },
            {
                "tag": "input",
                "name": "raise_budget",
                "input_type": "text",
                "max_length": 12,
                "width": "fill",
                "required": False,
                "label": {"tag": "plain_text", "content": "自定义预算（元）"},
                "label_position": "left",
                "placeholder": {
                    "tag": "plain_text",
                    "content": f"留空保持原样（{orig_tier_label}）",
                },
            },
            {
                "tag": "input",
                "name": "raise_hours",
                "input_type": "text",
                "max_length": 8,
                "width": "fill",
                "required": False,
                "label": {"tag": "plain_text", "content": "自定义时长（小时）"},
                "label_position": "left",
                "placeholder": {
                    "tag": "plain_text",
                    "content": "留空保持原样（自定义默认放量探索，最低 3h）",
                },
            },
            {
                "tag": "column_set",
                "flex_mode": "none",
                "horizontal_spacing": "small",
                "margin": "6px 0px 0px 0px",
                "columns": [
                    {
                        "tag": "column",
                        "width": "weighted",
                        "weight": 3,
                        "elements": [{
                            "tag": "button",
                            "name": "btn_relaunch_same_task",
                            "text": {"tag": "plain_text", "content": btn_text},
                            "type": "primary_filled",
                            "width": "fill",
                            "form_action_type": "submit",
                            "behaviors": [{
                                "type": "callback",
                                "value": {"action": "potential_batch_confirm", "ticket": relaunch_ticket},
                            }],
                        }],
                    },
                    {
                        "tag": "column",
                        "width": "weighted",
                        "weight": 2,
                        "elements": [{
                            "tag": "button",
                            "name": "btn_ignore_ended_relaunch",
                            "text": {"tag": "plain_text", "content": "不续拉 / 忽略"},
                            "type": "default",
                            "width": "fill",
                            "behaviors": [{
                                "type": "callback",
                                "value": {"action": "potential_batch_cancel", "ticket": relaunch_ticket},
                            }],
                        }],
                    },
                ],
            },
        ])
        elements.append({
            "tag": "form",
            "name": "ended_relaunch_form",
            "elements": form_elements,
        })
    elif raw_mats:
        rows: list[list[str]] = []
        for m in raw_mats[:5]:
            mid = str(m.get("material_id") or "").strip()
            mname = _short_material_label(str(m.get("material_name") or mid or "未命名素材"), drama, max_len=20)
            m_cost = float(m.get("stat_cost") or 0.0)
            m_rate = float(m.get("estimated_hourly_cost") or 0.0)
            m_gmv = float(m.get("billing_gmv_24h") or 0.0)
            m_roi = float(m.get("roi_24h") or ((m_gmv / m_cost) if m_cost > 0 else 0.0))
            rows.append([
                f"**{mname}**\n<font color='grey'>{mid[-8:] if mid else '-'}</font>",
                f"**¥{m_cost:,.0f}**\n<font color='grey'>时速 ¥{m_rate:,.0f}/h</font>",
                f"¥{m_gmv:,.0f}\n{_fmt_roi_md(m_roi, has_value=(m_cost > 0 or m_gmv > 0), prefix='ROI ')}",
            ])
        elements.append({"tag": "markdown", "margin": "0px 0px 4px 0px", "content": f"**本次起量素材明细（Top {len(rows)}）**"})
        elements.extend(_build_grid_table(
            ["起量素材", "消耗 / 时速", "24h GMV / ROI"],
            rows,
            [5, 3, 3],
            ["left", "right", "right"],
        ))
        if len(raw_mats) > 5:
            elements.append({
                "tag": "markdown",
                "margin": "0px 0px 4px 0px",
                "content": f"<font color='grey'>…共 {len(raw_mats)} 条素材，余下明细可在总控台查看</font>",
            })
    else:
        elements.append({
            "tag": "markdown",
            "margin": "0px 0px 6px 0px",
            "content": "<font color='grey'>暂无素材级消耗明细（可能 0 消耗或报表回传延迟）</font>",
        })

    elements.append({
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "8px",
        "margin": "6px 0px 0px 0px",
        "columns": [
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "elements": [{
                    "tag": "button",
                    "name": "btn_open_drama_review",
                    "text": {"tag": "plain_text", "content": "查看该剧复盘 ↗"},
                    "type": "default" if has_relaunch_form else "primary_filled",
                    "width": "fill",
                    "behaviors": [{"type": "open_url", "default_url": review_url}],
                }],
            },
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "elements": [{
                    "tag": "button",
                    "name": "btn_open_active_monitor",
                    "text": {"tag": "plain_text", "content": "打开起量监控 ↗"},
                    "type": "default",
                    "width": "fill",
                    "behaviors": [{"type": "open_url", "default_url": monitor_url}],
                }],
            },
        ],
    })
    relaunch_note = (
        f" · 续拉按钮有效至 {relaunch_expires_at:%m-%d %H:%M}（不停旧，冲突素材自动跳过）"
        if (has_relaunch_form and relaunch_expires_at is not None)
        else ""
    )
    elements.append({
        "tag": "markdown",
        "margin": "8px 0px 0px 0px",
        "content": f"<font color='grey'>任务 {tid or '-'} · 结束即时数据（24h 终版将在结束后满 24h 自动归档回刷）{relaunch_note}</font>",
    })

    return {
        "schema": "2.0",
        "config": {"update_multi": True, "width_mode": "default"},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "subtitle": {"tag": "plain_text", "content": subtitle},
            "template": template,
            "icon": {"tag": "standard_icon", "token": "todo_colorful"},
        },
        "body": {
            "direction": "vertical",
            "padding": "12px 12px 16px 12px",
            "elements": elements,
        },
    }


def build_drama_batch_status_card(drama_name: str, title: str, detail: str, template: str = "blue") -> dict[str, Any]:
    return {
        "schema": "2.0",
        "config": {"update_multi": True, "width_mode": "default"},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "subtitle": {"tag": "plain_text", "content": drama_name},
            "template": template,
            "icon": {"tag": "standard_icon", "token": "todo_colorful"},
        },
        "body": {
            "direction": "vertical",
            "padding": "12px 12px 18px 12px",
            "elements": [{"tag": "markdown", "content": detail}],
        },
    }
