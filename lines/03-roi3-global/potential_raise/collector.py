#!/usr/bin/env python3
"""Dual-line (ROI3 universal GMV + normal/test cost) collector for organization-wide potential material radar."""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from . import config as cfg
from . import ebp_guard

BJ_TZ = timezone(timedelta(hours=8))
_LOCAL_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_RATE_LOCK = threading.Lock()
_LAST_REQ_TS = 0.0
_COOLDOWN_UNTIL = 0.0


def _reset_rate_limit_state() -> None:
    """Reset process-wide OpenAPI throttle & cooldown timestamps (mainly for tests)."""
    global _LAST_REQ_TS, _COOLDOWN_UNTIL
    with _RATE_LOCK:
        _LAST_REQ_TS = 0.0
        _COOLDOWN_UNTIL = 0.0


def _trigger_rate_cooldown(delay_sec: float) -> None:
    """Extend shared cooldown window across all worker threads when hitting OE rate limits (40100/40110/40130)."""
    global _COOLDOWN_UNTIL
    d = max(0.0, float(delay_sec or 0.0))
    if d <= 0:
        return
    with _RATE_LOCK:
        until = time.monotonic() + d
        if until > _COOLDOWN_UNTIL:
            _COOLDOWN_UNTIL = until


def beijing_now() -> datetime:
    return datetime.now(BJ_TZ)


def parse_number(val: Any) -> float:
    if val is None:
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    text = str(val).strip().replace(",", "").replace("¥", "").replace("%", "")
    if not text or text in {"-", "--", "null", "None"}:
        return 0.0
    try:
        return float(text)
    except ValueError:
        return 0.0


def parse_uni_project_name(name: str) -> dict[str, Any]:
    """按 uni-project-name-parser 规范解析全域项目名：用户#内部剧目ID#任务号_剧名_抖音号#日期。"""
    raw = str(name or "").strip()
    if not raw:
        return {"parsed_ok": False, "raw": raw}
    parts = raw.split("#")
    if len(parts) < 4:
        return {"parsed_ok": False, "raw": raw}
    user_name = parts[0].strip()
    internal_drama_id = parts[1].strip()
    create_date_raw = parts[-1].strip()
    middle = "#".join(parts[2:-1]).strip()
    first_idx = middle.find("_")
    last_idx = middle.rfind("_")
    if first_idx == -1 or last_idx <= first_idx:
        return {"parsed_ok": False, "raw": raw}
    task_no = middle[:first_idx].strip()
    drama_name = middle[first_idx + 1 : last_idx].strip()
    aweme_name = middle[last_idx + 1 :].strip()
    if not drama_name:
        return {"parsed_ok": False, "raw": raw}
    m_date = re.match(r"^(20\d{2})(\d{2})(\d{2})", create_date_raw)
    create_date = m_date.group(0) if m_date else create_date_raw
    return {
        "parsed_ok": True,
        "user_name": user_name,
        "internal_drama_id": internal_drama_id,
        "task_no": task_no,
        "drama_name": drama_name,
        "aweme_name": aweme_name,
        "create_date": create_date,
        "raw": raw,
    }


def _clean_drama_query(text: str) -> str:
    """清理剧名尾部的闭合或被截断的方括号/圆括号标签（如 [番茄漫剧]、[番茄、[、【漫剧）与截断标点。"""
    s = str(text or "").strip()
    while True:
        nxt = re.sub(r"[\[\(（【][^\[\]\(\)（）【】]*[\]\)）】]?$", "", s).strip()
        if nxt == s:
            break
        s = nxt
    s = s.rstrip("，,、：:；; ")
    return s.strip()


def parse_normal_project_name(project_name: str) -> dict[str, Any]:
    """解析常规/测试线项目名：用户-剧目ID-策略...-系数:x.xx-剧名[标签]-YYYYMMDD_HH:MM:SS..."""
    raw = str(project_name or "").strip()
    if not raw or "#" in raw:
        return {"parsed_ok": False, "raw": raw}
    trimmed = re.sub(r"-20\d{6}(?:[_-].*)?$", "", raw).strip()
    m = re.match(r"^([^-]+)-(\d{4,8})-(.+)$", trimmed)
    if not m:
        return {"parsed_ok": False, "raw": raw}
    user_name, internal_drama_id, rest = m.group(1).strip(), m.group(2).strip(), m.group(3).strip()
    m_coef = re.search(r"系数[:：][^-]+-(.+)$", rest)
    if m_coef:
        drama_raw = m_coef.group(1).strip()
    else:
        tokens = [t.strip() for t in rest.split("-") if t.strip()]
        skip_words = {"自动", "手动", "稳定", "最大", "最优", "常规", "测试", "竞价", "成本"}
        while len(tokens) > 1 and (tokens[0] in skip_words or tokens[0].startswith("系数")):
            tokens.pop(0)
        drama_raw = "-".join(tokens).strip()
    drama_name = _clean_drama_query(drama_raw)
    if not drama_name:
        return {"parsed_ok": False, "raw": raw}
    return {
        "parsed_ok": True,
        "user_name": user_name,
        "internal_drama_id": internal_drama_id,
        "drama_name": drama_name,
        "raw": raw,
    }


def extract_drama_name(material_name: str, fallback: str = "", project_name: str = "") -> str:
    """优先从全域/常规项目名提取剧目名，失败时再用素材名兜底。"""
    for cand_proj in (project_name, fallback):
        for parser in (parse_uni_project_name, parse_normal_project_name):
            parsed = parser(cand_proj)
            if parsed.get("parsed_ok"):
                cleaned = _clean_drama_query(parsed["drama_name"])
                if cleaned:
                    return cleaned
    text = str(material_name or "").strip()
    if text and text != "-":
        head = re.split(r"[-—_\|]", text, maxsplit=1)[0].strip()
        cleaned = _clean_drama_query(head)
        if cleaned:
            return cleaned
    fb = str(fallback or "").strip()
    if fb:
        return _clean_drama_query(fb) or fb
    return "未知剧目"


_follow_source = None
_rejected_token = None

def read_primary_access_token(token_path: Path | None = None) -> str:
    global _follow_source
    from vault import load, read_follow
    data = load() if token_path is None else json.loads(token_path.read_text(encoding="utf-8-sig"))
    if token_path is None:
        _follow_source = data.get("oeFollow")
        if _follow_source:
            return read_follow(_follow_source)[0]
    token = str(data.get("accessToken") or data.get("access_token") or "").strip()
    if not token:
        raise RuntimeError("巨量 Access Token 为空，请在第 02 步配置授权")
    return token


def following_source():
    return bool(_follow_source)


def invalid_token_response(code,payload):
    # An account-specific denial must not disable the same token for other advertisers.
    if code in (40102,40103):return True
    message=str(payload.get("message") or payload.get("msg") or "")
    return code==40105 and bool(re.search(r"token|令牌",message,re.I) and
        re.search(r"最新|无效|失效|过期|invalid|expired",message,re.I))

def request_token(token):
    if not _follow_source:return token
    from vault import read_follow
    current = read_follow(_follow_source)[0]
    if _rejected_token and current == _rejected_token[0]:
        raise RuntimeError(f"外部 Token 未更新，暂停请求 code={_rejected_token[1]}，请检查原看板续期")
    return current


def _throttle(min_interval: float = cfg.API_MIN_INTERVAL_SEC) -> None:
    global _LAST_REQ_TS
    interval = max(0.0, float(min_interval or 0.0))
    while True:
        with _RATE_LOCK:
            now = time.monotonic()
            target = max(_COOLDOWN_UNTIL, _LAST_REQ_TS + interval)
            wait = target - now
            if wait <= 0:
                _LAST_REQ_TS = now
                return
        time.sleep(min(wait, 1.0) if wait > 1.0 else wait)


def oe_api_get(
    path: str,
    params: dict[str, Any],
    token: str,
    *,
    attempts: int = 3,
    timeout: float = 25.0,
    retry_base_delay: float = 3.0,
    _rotated: bool = False,
) -> dict[str, Any]:
    """Read-only Ocean Engine OpenAPI GET with rate-limit throttling and transient backoff."""
    global _rejected_token
    url = "https://api.oceanengine.com" + path + "?" + urllib.parse.urlencode(params)
    last_payload: dict[str, Any] = {}
    for attempt in range(max(1, attempts)):
        if _follow_source and _rejected_token:request_token(token)
        _throttle()
        sent = request_token(token)
        req = urllib.request.Request(url, headers={"Access-Token": sent})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                last_payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code in {500, 502, 503, 504} and attempt < attempts - 1:
                time.sleep(2.0 * (attempt + 1))
                continue
            raise RuntimeError(f"巨量接口 HTTP {exc.code}: {path}") from exc
        except Exception as exc:
            if attempt < attempts - 1:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise RuntimeError(f"巨量接口请求异常 {path}: {exc}") from exc

        code = int(last_payload.get("code") or 0)
        if code in (40102, 40103, 40105) and _follow_source:
            from vault import read_follow
            if not _rotated and read_follow(_follow_source)[0] != sent:
                return oe_api_get(path,params,token,attempts=1,timeout=timeout,_rotated=True)
            if invalid_token_response(code,last_payload):
                _rejected_token = (sent,code)
                raise RuntimeError(f"巨量授权返回 code={code}，请检查 DramaRunOnly 续期及授权范围")
        if code in (40102, 40103):
            raise RuntimeError(f"巨量 access_token 失效（{code}）")
        if code in (40100, 40110, 40130):
            delay = max(0.1, float(retry_base_delay)) * (attempt + 1)
            # 触发全局共享冷却，阻止同进程其他工作线程继续顶撞频控导致雪崩
            _trigger_rate_cooldown(min(delay, 4.0))
            if attempt < attempts - 1:
                time.sleep(delay)
                continue
            return last_payload
        if code in (50000, 51010) and attempt < attempts - 1:
            time.sleep(max(0.1, float(retry_base_delay)) * (attempt + 1))
            continue
        return last_payload
    return last_payload


def oe_api_post(
    path: str,
    body: dict[str, Any],
    token: str,
    *,
    attempts: int = 2,
    timeout: float = 25.0,
    retry_base_delay: float = 3.0,
) -> dict[str, Any]:
    """Ocean Engine OpenAPI POST with rate-limit throttling and transient backoff."""
    global _rejected_token
    url = "https://api.oceanengine.com" + path
    payload_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
    last_payload: dict[str, Any] = {}
    for attempt in range(max(1, attempts)):
        if _follow_source and _rejected_token:request_token(token)
        _throttle()
        sent = request_token(token)
        req = urllib.request.Request(
            url,
            data=payload_bytes,
            headers={"Access-Token": sent, "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                last_payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code in {500, 502, 503, 504} and attempt < attempts - 1:
                time.sleep(2.0 * (attempt + 1))
                continue
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:200]
            except Exception:
                pass
            raise RuntimeError(f"巨量接口 HTTP {exc.code}: {path} {err_body}".strip()) from exc
        except Exception as exc:
            if attempt < attempts - 1:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise RuntimeError(f"巨量接口请求异常 {path}: {exc}") from exc

        code = int(last_payload.get("code") or 0)
        if code in (40102, 40103, 40105) and _follow_source:
            if invalid_token_response(code,last_payload):
                _rejected_token = (sent,code)
                raise RuntimeError(f"巨量授权返回 code={code}，请检查 DramaRunOnly 续期及授权范围")
        if code in (40102, 40103):
            raise RuntimeError(f"巨量 access_token 失效（{code}）")
        if code in (40100, 40110, 40130):
            delay = max(0.1, float(retry_base_delay)) * (attempt + 1)
            # 触发全局共享冷却，阻止同进程其他工作线程继续顶撞频控导致雪崩
            _trigger_rate_cooldown(min(delay, 4.0))
            if attempt < attempts - 1:
                time.sleep(delay)
                continue
            return last_payload
        if code in (50000, 51010) and attempt < attempts - 1:
            time.sleep(max(0.1, float(retry_base_delay)) * (attempt + 1))
            continue
        return last_payload
    return last_payload


import os
OE_9223_CHROME_EXE = Path(os.environ.get("RAISE_BROWSER","missing.exe"))
OE_9223_PROFILE_DIR = cfg.REPO_ROOT / "data" / "oe-profile"


def _ebp_home_url(ebp_id: str = cfg.EBP_ID) -> str:
    return f"https://business.oceanengine.com/ebp/account-manage/smart/ad/bidding/universe/product?ebpid={ebp_id}"


def _cdp_list_pages(port: int = cfg.OE_CDP_PORT, timeout: float = 5.0) -> list[dict[str, Any]]:
    with _LOCAL_NO_PROXY.open(f"http://127.0.0.1:{port}/json/list", timeout=timeout) as r:
        pages = json.loads(r.read().decode("utf-8"))
    return [p for p in pages if p.get("type") == "page"]


def _cdp_close_tab(port: int, tab_id: str) -> bool:
    if not tab_id:
        return False
    try:
        with _LOCAL_NO_PROXY.open(f"http://127.0.0.1:{port}/json/close/{tab_id}", timeout=5) as r:
            r.read()
        return True
    except Exception:
        return False


def _cdp_new_tab(port: int, url: str) -> dict[str, Any] | None:
    encoded = urllib.parse.quote(url, safe=":/?=&")
    endpoint = f"http://127.0.0.1:{port}/json/new?{encoded}"
    for method in ("PUT", "GET"):
        try:
            req = urllib.request.Request(endpoint, method=method)
            with _LOCAL_NO_PROXY.open(req, timeout=8) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception:
            continue
    return None


def launch_9223_headless(
    port: int = cfg.OE_CDP_PORT,
    ebp_id: str = cfg.EBP_ID,
    *,
    wait_sec: float = 15.0,
) -> bool:
    """Launch dedicated 19223 Chrome in --headless=new detached mode (never touches 19222/9224/9227)."""
    if not OE_9223_CHROME_EXE.exists():
        return False
    OE_9223_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    cmd = [
        str(OE_9223_CHROME_EXE),
        "--headless=new",
        "--disable-gpu",
        f"--remote-debugging-port={port}",
        f"--user-data-dir={OE_9223_PROFILE_DIR}",
        "--no-first-run",
        "--no-default-browser-check",
        "--window-size=1440,900",
        _ebp_home_url(ebp_id),
    ]
    creationflags = 0
    if hasattr(subprocess, "DETACHED_PROCESS"):
        creationflags |= subprocess.DETACHED_PROCESS
    if hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
        creationflags |= subprocess.CREATE_NEW_PROCESS_GROUP
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        creationflags |= subprocess.CREATE_NO_WINDOW
    subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=creationflags,
    )
    deadline = time.monotonic() + max(3.0, wait_sec)
    while time.monotonic() < deadline:
        try:
            pages = _cdp_list_pages(port, timeout=2.0)
            if pages:
                time.sleep(3.5)
                return True
        except Exception:
            pass
        time.sleep(0.8)
    return False


def sanitize_9223_tabs(
    port: int = cfg.OE_CDP_PORT,
    ebp_id: str = cfg.EBP_ID,
    *,
    force_reopen: bool = False,
    list_fn: Callable[[int], list[dict[str, Any]]] | None = None,
    close_fn: Callable[[int, str], bool] | None = None,
    new_fn: Callable[[int, str], dict[str, Any] | None] | None = None,
    wait_after_new_sec: float = 4.0,
) -> dict[str, Any]:
    """Keep exactly 1 healthy EBP tab on 19223; close duplicate/blank/stale tabs; reopen on crash."""
    lfn = list_fn or (lambda p: _cdp_list_pages(p, timeout=5.0))
    cfn = close_fn or _cdp_close_tab
    nfn = new_fn or _cdp_new_tab
    home_url = _ebp_home_url(ebp_id)
    pages = lfn(port)
    closed_ids: list[str] = []
    reopened = False
    keeper: dict[str, Any] | None = None

    if force_reopen:
        fresh = nfn(port, home_url)
        reopened = fresh is not None
        keeper = fresh
        for p in pages:
            tid = str(p.get("id") or "")
            if tid and (not keeper or tid != str(keeper.get("id") or "")):
                if cfn(port, tid):
                    closed_ids.append(tid)
        if reopened and wait_after_new_sec > 0:
            time.sleep(wait_after_new_sec)
        return {"keeper": keeper, "closed_count": len(closed_ids), "closed_ids": closed_ids, "reopened": reopened}

    def _score(p: dict[str, Any]) -> int:
        url = str(p.get("url") or "").lower()
        if "business.oceanengine.com" not in url:
            return 0
        if "/login" in url:
            return 1
        if "account-manage" in url:
            return 4
        if "org-select" in url:
            return 2
        return 3

    ranked = sorted(pages, key=_score, reverse=True)
    if ranked and _score(ranked[0]) >= 3:
        keeper = ranked[0]
    elif ranked and _score(ranked[0]) >= 1:
        keeper = ranked[0]
    else:
        fresh = nfn(port, home_url)
        reopened = fresh is not None
        keeper = fresh
        if reopened and wait_after_new_sec > 0:
            time.sleep(wait_after_new_sec)

    keeper_id = str((keeper or {}).get("id") or "")
    for p in pages:
        tid = str(p.get("id") or "")
        if tid and tid != keeper_id:
            if cfn(port, tid):
                closed_ids.append(tid)
    return {"keeper": keeper, "closed_count": len(closed_ids), "closed_ids": closed_ids, "reopened": reopened}


def check_9223_health(port: int = cfg.OE_CDP_PORT) -> dict[str, Any]:
    """Check whether 19223 OceanEngine EBP Chrome is reachable and logged in."""
    try:
        pages = _cdp_list_pages(port, timeout=5.0)
    except Exception as exc:
        return {"ok": False, "logged_in": False, "port": port, "status": "offline", "reason": f"无法连接 {port} 端口：{exc}"}

    oe_tabs = [p for p in pages if "business.oceanengine.com" in str(p.get("url") or "")]
    if not oe_tabs:
        return {"ok": True, "logged_in": False, "port": port, "status": "no_tab", "tab_count": len(pages), "reason": f"{port} 浏览器未打开巨量工作台页面"}
    logged_tabs = [p for p in oe_tabs if "/login" not in str(p.get("url") or "").lower()]
    if not logged_tabs:
        return {"ok": True, "logged_in": False, "port": port, "status": "login_required", "tab_count": len(pages), "reason": f"{port} 巨量工作台登录态已失效，需扫码登录管理员账号"}
    best = next((p for p in logged_tabs if "account-manage" in str(p.get("url") or "")), logged_tabs[0])
    return {
        "ok": True,
        "logged_in": True,
        "port": port,
        "status": "ready",
        "tab_count": len(pages),
        "url": str(best.get("url") or "")[:160],
        "title": str(best.get("title") or ""),
    }


def ensure_9223_ready(
    port: int = cfg.OE_CDP_PORT,
    ebp_id: str = cfg.EBP_ID,
    *,
    auto_launch: bool = True,
) -> dict[str, Any]:
    """Ensure 19223 headless Chrome is alive, auto-relaunch if offline, and prune stale tabs."""
    health = check_9223_health(port)
    auto_launched = False
    if not health.get("ok") and auto_launch:
        auto_launched = launch_9223_headless(port, ebp_id)
        health = check_9223_health(port)
    closed_count = 0
    if health.get("ok"):
        try:
            san = sanitize_9223_tabs(port, ebp_id, force_reopen=(health.get("status") == "no_tab"))
            closed_count = int(san.get("closed_count") or 0)
            if san.get("reopened") or closed_count > 0:
                health = check_9223_health(port)
        except Exception:
            pass
    health["auto_launched"] = auto_launched
    health["pruned_tabs"] = closed_count
    return health


def parse_ebp_list_query_rows(payload: dict[str, Any], *, cost_field: str = "all_stat_cost_trend") -> list[dict[str, Any]]:
    """Parse business.oceanengine.com /api/ebp/promotion/common/list_query response rows."""
    rows: list[dict[str, Any]] = []
    items = ((payload.get("data") or {}).get("list")) or []
    for item in items:
        fmap: dict[str, Any] = {}
        for f in item.get("fields") or []:
            code = str(f.get("fieldCode") or "")
            val_obj = f.get("value") or {}
            if "stringValue" in val_obj:
                fmap[code] = val_obj.get("stringValue")
            elif "numberValue" in val_obj:
                fmap[code] = val_obj.get("numberValue")
        adv_id = str(fmap.get("advertiser_id") or "").strip()
        if not adv_id:
            continue
        cost_val = parse_number(fmap.get(cost_field) if cost_field in fmap else (fmap.get("all_stat_cost_trend") or fmap.get("stat_cost")))
        rows.append({
            "advertiser_id": adv_id,
            "advertiser_name": str(fmap.get("advertiser_name") or ""),
            "advertiser_remark": str(fmap.get("advertiser_remark") or ""),
            "cost_today": cost_val,
            "gmv_today": parse_number(fmap.get("all_gmv_trend")),
            "roi_today": parse_number(fmap.get("all_roi_trend")),
            "status_name": str(fmap.get("advertiser_status_name") or ""),
        })
    return rows


def _find_9223_ebp_tab(port: int = cfg.OE_CDP_PORT) -> dict[str, Any]:
    with _LOCAL_NO_PROXY.open(f"http://127.0.0.1:{port}/json/list", timeout=10) as r:
        pages = json.loads(r.read().decode("utf-8"))
    for p in pages:
        url = str(p.get("url") or "")
        if p.get("type") == "page" and "business.oceanengine.com" in url and "/login" not in url.lower():
            if "account-manage" in url:
                return p
    for p in pages:
        url = str(p.get("url") or "")
        if p.get("type") == "page" and "business.oceanengine.com" in url and "/login" not in url.lower():
            return p
    raise RuntimeError(f"19223 巨量后台未找到已登录标签页（请确认 {port} 已登录管理员账号）")


async def _cdp_post_ebp(ws_url: str, path: str, body: dict[str, Any], timeout: float = 20.0) -> dict[str, Any]:
    import websockets

    js = (
        "(async () => {"
        f"  const r = await fetch({json.dumps(path)}, {{"
        "    method: 'POST',"
        "    headers: {'Content-Type': 'application/json'},"
        f"    body: JSON.stringify({json.dumps(body, ensure_ascii=False)}),"
        "    credentials: 'include'"
        "  });"
        "  if(r.status===429) return JSON.stringify({code:429,retryAfter:r.headers.get('Retry-After')});"
        "  return await r.text();"
        "})()"
    )
    async with websockets.connect(ws_url, max_size=2**25) as ws:
        await ws.send(json.dumps({
            "id": 1,
            "method": "Runtime.evaluate",
            "params": {"expression": js, "awaitPromise": True, "returnByValue": True},
        }))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=timeout))
            if msg.get("id") == 1:
                text = ((msg.get("result") or {}).get("result") or {}).get("value") or ""
                if not text:
                    raise RuntimeError("19223 EBP 接口返回空内容")
                return json.loads(text)
    raise RuntimeError("19223 EBP 接口请求超时")


def fetch_spending_accounts_9223(
    *,
    line: str = "universal",
    route_name: str | None = None,
    now: datetime | None = None,
    min_cost: float = cfg.MIN_ACCOUNT_COST,
    port: int = cfg.OE_CDP_PORT,
    ebp_id: str = cfg.EBP_ID,
    cache_path: Path | None = None,
) -> dict[str, Any]:
    """Fetch organization-wide spending accounts (> min_cost) for universal or normal line via 19223 EBP list_query."""
    now = now or beijing_now()
    start_ts = int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    end_ts = start_ts + 86400
    is_normal = line == "normal"
    eff_route = route_name or (cfg.DEFAULTS["normalRouteName"] if is_normal else cfg.DEFAULTS["universalRouteName"])
    cost_field = "stat_cost" if is_normal else "all_stat_cost_trend"
    metrics = ["stat_cost", "convert_cnt"] if is_normal else ["all_stat_cost_trend", "all_gmv_trend", "all_roi_trend"]
    eff_cache = cache_path or (cfg.NORMAL_ACCOUNTS_CACHE_PATH if is_normal else cfg.ACCOUNTS_CACHE_PATH)

    ebp_guard.check()
    try:
        tab = _find_9223_ebp_tab(port)
        ws_url = tab["webSocketDebuggerUrl"]
        accounts: list[dict[str, Any]] = []
        seen: set[str] = set()

        for page in range(1, cfg.LIST_QUERY_MAX_PAGES + 1):
            body = {
                "routeName": eff_route,
                "startTime": str(start_ts),
                "endTime": str(end_ts),
                "metrics": metrics,
                "dimensions": ["advertiser_name", "advertiser_id", "advertiser_remark"],
                "filters": [{"field": "is_active", "values": ["true"]}],
                "orderBy": [{"field": cost_field, "direction": 2}],
                "offset": (page - 1) * cfg.LIST_QUERY_PAGE_SIZE,
                "limit": cfg.LIST_QUERY_PAGE_SIZE,
            }
            time.sleep(5)
            payload = asyncio.run(
                _cdp_post_ebp(ws_url, f"/api/ebp/promotion/common/list_query?ebpid={ebp_id}", body)
            )
            code = int(payload.get("code") or 0)
            msg = str(payload.get("message") or payload.get("msg") or "")
            if code in (429,40100,40110,40130) or re.search("频率|频繁|限流|too many requests|rate limit",msg,re.I):
                retry=str(payload.get("retryAfter") or "")
                ebp_guard.limited(line,page,int(retry) if retry.isdigit() else 0)
            if code != 0:
                raise RuntimeError(f"EBP list_query({line}) 失败 code={code}: {payload.get('msg') or payload.get('message')}")
            rows = parse_ebp_list_query_rows(payload, cost_field=cost_field)
            if not rows:
                break
            hit_zero = False
            for row in rows:
                if row["cost_today"] <= min_cost:
                    hit_zero = True
                    break
                if row["advertiser_id"] not in seen:
                    seen.add(row["advertiser_id"])
                    row["line"] = line
                    accounts.append(row)
            if hit_zero or len(rows) < cfg.LIST_QUERY_PAGE_SIZE:
                break
        else:
            raise RuntimeError("已到分页上限，账户列表可能不完整")

        result = {
            "line": line,
            "org": str(ebp_id),
            "route": eff_route,
            "min_cost": min_cost,
            "source": f"ebp_9223_{line}_live",
            "fetched_at": now.isoformat(),
            "date": now.strftime("%Y-%m-%d"),
            "rate_limited_partial": False,
            "accounts": accounts,
        }
        if eff_cache and accounts:
            eff_cache.parent.mkdir(parents=True, exist_ok=True)
            tmp = eff_cache.with_suffix(".tmp")
            tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(eff_cache)
        return result
    except ebp_guard.Limited:
        raise
    except Exception as exc:
        if eff_cache and eff_cache.exists():
            cached = json.loads(eff_cache.read_text(encoding="utf-8"))
            if (cached.get("date") == now.strftime("%Y-%m-%d") and cached.get("accounts")
                and cached.get("org")==str(ebp_id) and cached.get("route")==eff_route
                and cached.get("min_cost")==min_cost and not cached.get("rate_limited_partial")):
                cached["source"] = f"ebp_9223_{line}_cache_fallback"
                cached["fallback_error"] = str(exc)
                return cached
        raise


def _is_video_material_mode(image_mode: Any) -> bool:
    """只保留视频素材（横版视频/竖版视频等），过滤掉标题、图片等非视频素材。"""
    s = str(image_mode or "").strip()
    if not s or s == "-":
        return True
    return ("视频" in s) or ("VIDEO" in s.upper())


def report_error(payload):
    # Only keep a redacted platform message and a trace identifier, never the response body.
    msg = str(payload.get("message") or payload.get("msg") or "")
    msg = re.sub(r"https?://\S+|[A-Za-z0-9_.+/=-]{8,}", "…", msg)
    msg = re.sub(r"(?i)(token|authorization|cookie|secret|bearer).*", "…", msg)
    msg = " ".join(msg.split())[:96]
    rid = str(payload.get("request_id") or "")
    trace = rid if re.fullmatch(r"[A-Za-z0-9_-]{6,80}", rid) else ""
    return RuntimeError(f"报表接口错误 code={int(payload['code'])} {msg}" + (f" 请求号 {trace}" if trace else ""))


def fetch_account_materials_gmv(
    advertiser_id: str,
    date_text: str,
    token: str,
    *,
    min_gmv: float = cfg.MIN_MATERIAL_GMV_PER_ACCOUNT,
    page_size: int = 50,
    api_get_fn: Callable[..., dict[str, Any]] = oe_api_get,
) -> list[dict[str, Any]]:
    """Query UNI_PROJECT_MATERIAL_DATA (ROI3 universal line) for one advertiser by cost (with GMV + ROI)."""
    filters = []
    if min_gmv > 0:
        filters.append({"field": "all_stat_cost_trend", "type": 3, "operator": 5, "values": [str(min_gmv)]})
    payload = api_get_fn(
        "/open_api/v3.0/report/custom/get/",
        {
            "advertiser_id": str(advertiser_id),
            "data_topic": "UNI_PROJECT_MATERIAL_DATA",
            "dimensions": json.dumps(["cdp_project_id", "cdp_project_name", "material_id", "ad_platform_material_name", "image_mode"]),
            "metrics": json.dumps(["all_stat_cost_trend", "all_gmv_trend", "all_roi_trend", "all_billing_gmv_0day_trend", "all_show_cnt_trend", "all_gpm_trend"]),
            "filters": json.dumps(filters),
            "start_time": date_text,
            "end_time": date_text,
            "order_by": json.dumps([{"field": "all_stat_cost_trend", "type": "DESC"}]),
            "page": 1,
            "page_size": page_size,
        },
        token,
    )
    if int(payload.get("code") or 0) != 0:
        raise report_error(payload)
    if "code" not in payload or not isinstance((payload.get("data") or {}).get("rows"),list):
        raise RuntimeError("账户素材报表缺少 rows")
    out: list[dict[str, Any]] = []
    for row in (payload.get("data") or {}).get("rows") or []:
        dims = row.get("dimensions") or {}
        mets = row.get("metrics") or {}
        mid = str(dims.get("material_id") or "").strip()
        if not mid:
            continue
        if not _is_video_material_mode(dims.get("image_mode")):
            continue
        cost = parse_number(mets.get("all_stat_cost_trend"))
        gmv = parse_number(mets.get("all_gmv_trend"))
        roi = round(gmv / cost, 4) if cost > 0 else parse_number(mets.get("all_roi_trend"))
        out.append({
            "line": "universal",
            "advertiser_id": str(advertiser_id),
            "project_id": str(dims.get("cdp_project_id") or ""),
            "project_name": str(dims.get("cdp_project_name") or ""),
            "material_id": mid,
            "material_name": str(dims.get("ad_platform_material_name") or ""),
            "image_mode": str(dims.get("image_mode") or ""),
            "metric_value": cost,
            "cost_today": cost,
            "gmv_today": gmv,
            "roi_today": roi,
            "gmv_billing_0d": parse_number(mets.get("all_billing_gmv_0day_trend")),
            "show_cnt": int(parse_number(mets.get("all_show_cnt_trend"))),
            "gpm": parse_number(mets.get("all_gpm_trend")),
        })
    return out


def fetch_account_materials_normal_cost(
    advertiser_id: str,
    date_text: str,
    token: str,
    *,
    min_cost: float = cfg.MIN_MATERIAL_GMV_PER_ACCOUNT,
    page_size: int = 50,
    api_get_fn: Callable[..., dict[str, Any]] = oe_api_get,
) -> list[dict[str, Any]]:
    """Query MATERIAL_DATA (normal/test bidding line) for one advertiser by stat_cost (video materials only)."""
    filters = []
    if min_cost > 0:
        filters.append({"field": "stat_cost", "type": 3, "operator": 5, "values": [str(min_cost)]})
    payload = api_get_fn(
        "/open_api/v3.0/report/custom/get/",
        {
            "advertiser_id": str(advertiser_id),
            "data_topic": "MATERIAL_DATA",
            "dimensions": json.dumps(["cdp_project_id", "cdp_project_name", "material_id", "ad_platform_material_name", "image_mode"]),
            "metrics": json.dumps(["stat_cost", "show_cnt", "convert_cnt"]),
            "filters": json.dumps(filters),
            "start_time": date_text,
            "end_time": date_text,
            "order_by": json.dumps([{"field": "stat_cost", "type": "DESC"}]),
            "page": 1,
            "page_size": page_size,
        },
        token,
    )
    if int(payload.get("code") or 0) != 0:
        raise report_error(payload)
    if "code" not in payload or not isinstance((payload.get("data") or {}).get("rows"),list):
        raise RuntimeError("账户素材报表缺少 rows")
    out: list[dict[str, Any]] = []
    for row in (payload.get("data") or {}).get("rows") or []:
        dims = row.get("dimensions") or {}
        mets = row.get("metrics") or {}
        mid = str(dims.get("material_id") or "").strip()
        if not mid:
            continue
        if not _is_video_material_mode(dims.get("image_mode")):
            continue
        cost = parse_number(mets.get("stat_cost"))
        out.append({
            "line": "normal",
            "advertiser_id": str(advertiser_id),
            "project_id": str(dims.get("cdp_project_id") or ""),
            "project_name": str(dims.get("cdp_project_name") or ""),
            "material_id": mid,
            "material_name": str(dims.get("ad_platform_material_name") or ""),
            "image_mode": str(dims.get("image_mode") or ""),
            "metric_value": cost,
            "gmv_today": 0.0,
            "cost_today": cost,
            "gmv_billing_0d": 0.0,
            "show_cnt": int(parse_number(mets.get("show_cnt"))),
            "gpm": 0.0,
        })
    return out


def scan_org_materials_gmv(
    accounts: list[dict[str, Any]],
    date_text: str,
    token: str,
    *,
    line: str = "universal",
    min_gmv: float = cfg.MIN_MATERIAL_GMV_PER_ACCOUNT,
    max_workers: int = cfg.API_MAX_WORKERS,
    on_progress=None,
    api_get_fn: Callable[..., dict[str, Any]] = oe_api_get,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Concurrently scan material metrics across spending accounts for universal or normal line."""
    all_rows: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    fetch_fn = fetch_account_materials_normal_cost if line == "normal" else fetch_account_materials_gmv

    def _one(acc: dict[str, Any]) -> tuple[str, list[dict[str, Any]], str]:
        aid = str(acc.get("advertiser_id") or "")
        try:
            if line == "normal":
                rows = fetch_fn(aid, date_text, token, min_cost=min_gmv, api_get_fn=api_get_fn)
            else:
                rows = fetch_fn(aid, date_text, token, min_gmv=min_gmv, api_get_fn=api_get_fn)
            for r in rows:
                r["advertiser_name"] = acc.get("advertiser_name") or ""
                r["advertiser_remark"] = acc.get("advertiser_remark") or ""
            return aid, rows, ""
        except Exception as exc:
            return aid, [], str(exc)

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
        futures=[pool.submit(_one,acc) for acc in accounts]
        last=0
        failures=0
        for done,f in enumerate(concurrent.futures.as_completed(futures),1):
            failures+=int(bool(f.result()[2]))
            if on_progress and (time.monotonic()-last>=1 or done==len(futures)):
                on_progress(done,len(futures),failures)
                last=time.monotonic()
        for future in futures:
            aid,rows,err=future.result()
            if err:
                errors.append({"advertiser_id": aid, "line": line, "error": err})
            else:
                all_rows.extend(rows)
    return all_rows, errors


def load_snapshots(path: Path = cfg.SNAPSHOTS_PATH) -> dict[str, Any]:
    if not path.exists():
        return {"date": "", "points": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("points"), list):
            return data
    except Exception:
        pass
    return {"date": "", "points": []}


def save_snapshots(data: dict[str, Any], path: Path = cfg.SNAPSHOTS_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def aggregate_and_detect_potential(
    raw_rows: list[dict[str, Any]],
    snapshots: dict[str, Any],
    *,
    now: datetime | None = None,
    day_gmv_threshold: float = cfg.POTENTIAL_DAY_GMV_THRESHOLD,
    delta_1h_threshold: float = cfg.POTENTIAL_1H_DELTA_THRESHOLD,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, list[dict[str, Any]]]]:
    """Aggregate dual-line metrics across the organization, compute 1h delta, return (potential, snapshots, org_by_drama)."""
    now = now or beijing_now()
    date_text = now.strftime("%Y-%m-%d")
    now_ts = int(now.timestamp())

    by_mid: dict[str, dict[str, Any]] = {}
    for row in raw_rows:
        mid = str(row.get("material_id") or "").strip()
        if not mid:
            continue
        line = str(row.get("line") or "universal")
        rec = by_mid.setdefault(mid, {
            "material_id": mid,
            "material_name": "",
            "project_name": "",
            "internal_drama_id": "",
            "drama_name": "",
            "lines": set(),
            "org_gmv_today": 0.0,
            "org_cost_today": 0.0,
            "org_univ_cost_today": 0.0,
            "org_normal_cost_today": 0.0,
            "org_roi_today": 0.0,
            "org_score_today": 0.0,
            "org_gmv_billing_0d": 0.0,
            "org_show_cnt": 0,
            "accounts": {},
        })
        rec["lines"].add(line)
        mname = str(row.get("material_name") or "").strip()
        if mname and mname != "-" and not rec["material_name"]:
            rec["material_name"] = mname
        pname = str(row.get("project_name") or "").strip()
        if pname and (not rec["project_name"] or not rec["internal_drama_id"]):
            parsed_p = parse_uni_project_name(pname)
            if not parsed_p.get("parsed_ok"):
                parsed_p = parse_normal_project_name(pname)
            if parsed_p.get("parsed_ok"):
                rec["project_name"] = pname
                rec["internal_drama_id"] = parsed_p.get("internal_drama_id") or ""
            elif not rec["project_name"]:
                rec["project_name"] = pname

        gmv = float(row.get("gmv_today") or 0.0)
        cost = float(row.get("cost_today") or 0.0)
        if line == "universal":
            rec["org_univ_cost_today"] += cost
        else:
            rec["org_normal_cost_today"] += cost
        val = cost if cost > 0 else gmv
        rec["org_gmv_today"] += gmv
        rec["org_cost_today"] += cost
        rec["org_gmv_billing_0d"] += float(row.get("gmv_billing_0d") or 0.0)
        rec["org_show_cnt"] += int(row.get("show_cnt") or 0)
        aid = str(row.get("advertiser_id") or "")
        if aid:
            rec["accounts"][aid] = round(rec["accounts"].get(aid, 0.0) + val, 2)

    points = snapshots.get("points") or [] if snapshots.get("date") == date_text else []
    baseline_map: dict[str, float] = {}
    baseline_lines: set[str] | None = None
    baseline_age_sec = 0
    best_point = None
    best_diff = 10**9
    for pt in points:
        age = now_ts - int(pt.get("ts") or 0)
        if cfg.SNAPSHOT_MIN_AGE_SECONDS <= age <= cfg.SNAPSHOT_MAX_AGE_SECONDS:
            diff = abs(age - cfg.SNAPSHOT_WINDOW_SECONDS)
            if diff < best_diff:
                best_diff = diff
                best_point = pt
                baseline_age_sec = age
    has_any_univ_cost = any(r["org_univ_cost_today"] > 0 for r in by_mid.values())
    has_any_cost = any(r["org_cost_today"] > 0 for r in by_mid.values())
    if best_point:
        if isinstance(best_point.get("cost_by_mid"), dict):
            baseline_map = {str(k): float(v) for k, v in (best_point.get("cost_by_mid") or {}).items()}
        elif best_point.get("metric_kind") != "cost" and has_any_univ_cost:
            baseline_map = {}
        else:
            baseline_map = {str(k): float(v) for k, v in (best_point.get("gmv_by_mid") or {}).items()}
        if isinstance(best_point.get("active_lines"), list):
            baseline_lines = {str(x) for x in best_point.get("active_lines") or []}

    potential: list[dict[str, Any]] = []
    org_by_drama: dict[str, list[dict[str, Any]]] = {}
    cur_active_lines = sorted({str(r.get("line") or "universal") for r in raw_rows})

    for mid, rec in by_mid.items():
        rec["lines"] = sorted(rec["lines"])
        rec["org_gmv_today"] = round(rec["org_gmv_today"], 2)
        rec["org_cost_today"] = round(rec["org_cost_today"], 2)
        rec["org_univ_cost_today"] = round(rec["org_univ_cost_today"], 2)
        rec["org_normal_cost_today"] = round(rec["org_normal_cost_today"], 2)
        rec["org_roi_today"] = (
            round(rec["org_gmv_today"] / rec["org_univ_cost_today"], 2)
            if rec["org_univ_cost_today"] > 0
            else 0.0
        )
        rec["org_score_today"] = rec["org_cost_today"] if has_any_cost else rec["org_gmv_today"]
        rec["org_gmv_billing_0d"] = round(rec["org_gmv_billing_0d"], 2)
        rec["account_count"] = len(rec["accounts"])
        rec["drama_name"] = extract_drama_name(rec["material_name"], project_name=rec["project_name"])

        can_compare = bool(baseline_map) and (
            baseline_lines is None or any(ln in baseline_lines for ln in rec["lines"])
        )
        if can_compare:
            prev_val = baseline_map.get(mid, 0.0)
            delta_30m = max(0.0, rec["org_score_today"] - prev_val)
            est_hourly = round(delta_30m * cfg.SNAPSHOT_MULTIPLIER, 2)
            rec["delta_30m"] = round(delta_30m, 2)
            rec["gmv_1h_delta"] = est_hourly
            rec["cost_1h_delta"] = est_hourly
            rec["delta_window_min"] = round(baseline_age_sec / 60.0, 1)
        else:
            rec["delta_30m"] = 0.0
            rec["gmv_1h_delta"] = 0.0
            rec["cost_1h_delta"] = 0.0
            rec["delta_window_min"] = 0.0

        org_by_drama.setdefault(rec["drama_name"], []).append(rec)

        hit_day = rec["org_score_today"] > day_gmv_threshold
        hit_1h = rec["gmv_1h_delta"] > delta_1h_threshold
        if hit_day or hit_1h:
            tags = []
            if "universal" in rec["lines"] and "normal" in rec["lines"]:
                tags.append("双线共振")
            elif "normal" in rec["lines"]:
                tags.append("常规/测试")
            else:
                tags.append("全域")
            if hit_day:
                tags.append(f"当日>{int(day_gmv_threshold)}")
            if hit_1h:
                tags.append(f"预估时速>{int(delta_1h_threshold)}")
            rec["hit_tags"] = tags
            potential.append(rec)

    potential.sort(key=lambda x: (x["org_score_today"], x["gmv_1h_delta"]), reverse=True)
    for dname, lst in org_by_drama.items():
        lst.sort(key=lambda x: (x["org_score_today"], x["gmv_1h_delta"]), reverse=True)

    new_points = [pt for pt in points if now_ts - int(pt.get("ts") or 0) <= cfg.SNAPSHOT_RETENTION_SECONDS]
    new_points.append({
        "ts": now_ts,
        "at": now.isoformat(),
        "metric_kind": "cost" if has_any_cost else "gmv",
        "active_lines": cur_active_lines,
        "cost_by_mid": {mid: rec["org_cost_today"] for mid, rec in by_mid.items()},
        "gmv_by_mid": {mid: rec["org_score_today"] for mid, rec in by_mid.items()},
    })
    updated_snapshots = {"date": date_text, "points": new_points}
    return potential, updated_snapshots, org_by_drama
