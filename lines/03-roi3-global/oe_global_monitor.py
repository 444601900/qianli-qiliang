from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import websockets
ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state" / "global_monitor"
PROJECT_URL = "https://nodj.youmanvideo.com/#/index/ocean-module/ocean-project-management/roi3-project"
CDP_PORT = 19222
LOGIN_URL_MARKERS = ("accounts.feishu.cn", "business.oceanengine.com/login")
OPEN_TAB_TIMEOUT = 20.0
# [2026-11-24] nodj 页面首屏慢：实测 DOMContentLoaded 约 22 秒、load 约 27 秒，
# 首个带 Authorization 的 /api 请求约在 22 秒后才出现。原 25 秒窗口只差 3 秒余量，
# 后端一忙就会抓不到鉴权头（5 分钟一轮频繁告警）。放宽到 45 秒留出约 2 倍余量。
CAPTURE_TIMEOUT = 45.0
OFFICIAL_RAISE_URL = "https://api.oceanengine.com/open_api/v3.0/oc_project/tools_material_raise/get/"
OFFICIAL_RETRY_DELAYS = (5.0, 10.0)  # 40100 为全体开发者共享配额，退避后重试
BAD_MATERIAL_TOKENS = ("素材存在问题",)
BAD_MATERIAL_TTL_HOURS = 24.0
def beijing_now() -> datetime:
    return datetime.now(timezone(timedelta(hours=8)))


# 本地 127.0.0.1 调试接口禁止走系统/环境变量代理（缺少 NO_PROXY 时会经代理返回 502）。
_LOCAL_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# [2026-12-03] 连 nodj（投放后台）走国内直连：绑定真实网卡，不经过代理软件的虚拟网卡。
# 原因是本机 Clash 处于「全局 + 虚拟网卡」时，国内请求也被送去境外节点，握手 1–4 秒且随机被掐断。
# 实现和开关都在 oe_direct_net.py（DIRECT_ENABLED）。
def nodj_open(request: urllib.request.Request, timeout: float):
    return _LOCAL_NO_PROXY_OPENER.open(request, timeout=timeout)


def cdp_pages() -> list[dict[str, Any]]:
    with _LOCAL_NO_PROXY_OPENER.open(f"http://127.0.0.1:{CDP_PORT}/json/list", timeout=10) as response:
        return json.loads(response.read().decode("utf-8"))


class LoginRequiredError(RuntimeError):
    """19222 登录态失效，新标签落到了登录页。"""


def is_login_url(url: str) -> bool:
    text = (url or "").lower()
    return any(marker in text for marker in LOGIN_URL_MARKERS)


def open_project_tab() -> dict[str, Any]:
    """没有 nodj 页面时，在 9227 后台开一个标签加载全域项目页（不弹可见窗口）。"""
    endpoint = f"http://127.0.0.1:{CDP_PORT}/json/new?{urllib.parse.quote(PROJECT_URL, safe='')}"
    request = urllib.request.Request(endpoint, method="PUT")
    with _LOCAL_NO_PROXY_OPENER.open(request, timeout=10) as response:
        target = json.loads(response.read().decode("utf-8"))
    target_id = str(target.get("id") or "")
    deadline = time.monotonic() + OPEN_TAB_TIMEOUT
    last_url = ""
    while time.monotonic() < deadline:
        pages = cdp_pages()
        page = next((p for p in pages if str(p.get("id")) == target_id), None)
        if page is None:
            # [2026-11-18] 登录页残留标签不能当业务页用，否则会把「已扫码」误判成登录失效
            page = next(
                (p for p in pages if p.get("type") == "page" and "nodj.youmanvideo.com" in p.get("url", "")
                 and not is_login_url(p.get("url", ""))),
                None,
            )
            if page is None:
                time.sleep(0.5)
                continue
            return page
        last_url = str(page.get("url") or "")
        if is_login_url(last_url):
            raise LoginRequiredError(
                "9222 登录态失效，需扫码（新标签已跳到登录页，页面已保留，未反复刷新）"
            )
        if "nodj.youmanvideo.com" in last_url:
            # 再等 1 秒，排除 SSO 跳转中间态。
            time.sleep(1.0)
            pages = cdp_pages()
            page = next((p for p in pages if str(p.get("id")) == target_id), page)
            final_url = str(page.get("url") or "")
            if is_login_url(final_url):
                raise LoginRequiredError(
                    "9222 登录态失效，需扫码（新标签已跳到登录页，页面已保留，未反复刷新）"
                )
            return page
        time.sleep(0.5)
    raise RuntimeError(
        f"新开全域项目标签失败：{OPEN_TAB_TIMEOUT:g} 秒内未加载完成（最后 URL：{last_url[:120]}）"
    )


def nodj_page() -> dict[str, Any]:
    """返回可用的 nodj 业务页面；当前没有就自动开一个。

    [2026-11-18] 停在登录页的残留标签不算可用页面：扫码成功后登录页标签常留在 9227 上，
    旧逻辑取第一个 nodj 页面会取到它，于是每 5 分钟都误报「登录态失效」。
    """
    for page in cdp_pages():
        if page.get("type") == "page" and "nodj.youmanvideo.com" in page.get("url", ""):
            if is_login_url(page.get("url", "")):
                continue
            return page
    return open_project_tab()


async def _capture_auth() -> dict[str, str]:
    page = nodj_page()
    if is_login_url(page.get("url", "")):
        raise LoginRequiredError("19222 登录态失效，需扫码（页面停留在登录页，未刷新）")
    page_id = str(page.get("id") or "")
    async with websockets.connect(page["webSocketDebuggerUrl"], max_size=2**25) as ws:
        await ws.send(json.dumps({"id": 1, "method": "Network.enable"}))
        await ws.send(json.dumps({"id": 2, "method": "Page.enable"}))
        await ws.send(json.dumps({"id": 3, "method": "Page.reload", "params": {"ignoreCache": True}}))
        deadline = time.monotonic() + CAPTURE_TIMEOUT
        while time.monotonic() < deadline:
            try:
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=3))
            except asyncio.TimeoutError:
                continue
            if msg.get("method") == "Network.requestWillBeSent":
                req = msg.get("params", {}).get("request", {})
                headers = {k: v for k, v in (req.get("headers") or {}).items() if not k.startswith(":")}
                if "nodj.youmanvideo.com/api/" in req.get("url", "") and headers.get("Authorization"):
                    headers.pop("Content-Length", None)
                    headers.pop("Host", None)
                    return headers
    # 刷新过程中可能被重定向到登录页，单独报登录失效而不是笼统的抓头失败。
    for item in cdp_pages():
        if str(item.get("id")) == page_id and is_login_url(item.get("url", "")):
            raise LoginRequiredError("19222 登录态失效，需扫码（刷新后跳到登录页，页面已保留）")
    raise RuntimeError("未捕获全域项目请求鉴权头")


def capture_auth() -> dict[str, str]:
    for attempt in range(2):
        try:
            return asyncio.run(_capture_auth())
        except LoginRequiredError:
            # 登录态失效不重试，避免重复开标签或反复刷新登录页。
            raise
        except Exception:
            if attempt == 1:
                raise
            time.sleep(1)
    raise RuntimeError("鉴权捕获失败")


INTERNAL_5XX_CODES = {500, 502, 503, 504}
INTERNAL_5XX_RETRY_DELAYS = (2.0, 5.0)
INTERNAL_NON_IDEMPOTENT_SUFFIXES = ("/create", "/delete", "/update", "/stop", "/pause")
_INTERNAL_HTTP_5XX_RE = re.compile(r"^内部接口 HTTP (5\d\d):\s*([^（\s]+)")


def _extract_http_error_snippet(exc: urllib.error.HTTPError, limit: int = 160) -> str:
    """安全提取 HTTPError 响应体摘要（压平空白并截断），避免影响异常链路。"""
    try:
        raw_bytes = exc.read()
    except Exception:
        return ""
    if not raw_bytes:
        return ""
    text = raw_bytes.decode("utf-8", errors="replace").strip()
    if not text:
        return ""
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            parts = []
            for key in ("code", "msg", "message", "error"):
                val = parsed.get(key)
                if val is not None and str(val).strip():
                    parts.append(f"{key}={val}")
            if parts:
                text = ", ".join(parts)
    except Exception:
        pass
    compact = re.sub(r"\s+", " ", text).strip()
    if len(compact) > limit:
        compact = compact[:limit] + "..."
    return compact


def internal_post(
    path: str,
    body: dict[str, Any],
    headers: dict[str, str],
    attempts: int = 3,
    retry_on_5xx: bool = True,
) -> dict[str, Any]:
    clean_headers = {
        key: value for key, value in headers.items()
        if key.lower() not in {"content-type", "content-length", "host"}
    }
    clean_headers["Content-Type"] = "application/json"
    total_attempts = max(1, attempts)
    can_retry_5xx = retry_on_5xx and not any(
        path.rstrip("/").endswith(suffix) for suffix in INTERNAL_NON_IDEMPOTENT_SUFFIXES
    )
    payload: dict[str, Any] = {}
    for attempt in range(total_attempts):
        request = urllib.request.Request(
            "https://nodj.youmanvideo.com" + path,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers=clean_headers, method="POST",
        )
        try:
            with nodj_open(request, timeout=40) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            # 投放后台偶发 500/502/503/504 抖动：幂等查询接口短退避重试，写接口不盲目重试。
            if can_retry_5xx and exc.code in INTERNAL_5XX_CODES and attempt < total_attempts - 1:
                delay = INTERNAL_5XX_RETRY_DELAYS[min(attempt, len(INTERNAL_5XX_RETRY_DELAYS) - 1)]
                time.sleep(delay)
                continue
            snippet = _extract_http_error_snippet(exc)
            detail = f"（{snippet}）" if snippet else ""
            raise RuntimeError(f"内部接口 HTTP {exc.code}: {path}{detail}") from exc
        # 40100 为平台系统级限流，内部接口会原样透传，短暂等待后重试。
        if payload.get("code") == 40100 and attempt < total_attempts - 1:
            time.sleep(5)
            continue
        break
    if payload.get("code") != 0:
        raise RuntimeError(f"内部接口失败 {payload.get('code')}: {payload.get('msg')}")
    return payload


def primary_access_token() -> str:
    token = json.loads((ROOT / "state" / "tokens" / "primary.json").read_text(encoding="utf-8"))
    return str(token.get("accessToken") or "")


def bad_materials_path() -> Path:
    return STATE / "bad_materials.json"


def load_bad_materials() -> dict[str, Any]:
    path = bad_materials_path()
    if not path.exists():
        return {"projects": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"projects": {}}
    if not isinstance(data, dict):
        return {"projects": {}}
    data.setdefault("projects", {})
    return data


def save_bad_materials(data: dict[str, Any]) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    tmp = bad_materials_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(bad_materials_path())


def is_bad_material_error(text: Any) -> bool:
    """平台是否在说「你选的素材本身有问题」。"""
    value = str(text or "")
    return any(token in value for token in BAD_MATERIAL_TOKENS)


def is_material_bad(project_id: str, material_id: str, now: datetime | None = None) -> bool:
    now = now or beijing_now()
    entry = ((load_bad_materials().get("projects") or {}).get(str(project_id)) or {}).get(str(material_id))
    if not entry:
        return False
    try:
        marked = datetime.fromisoformat(str(entry.get("at")))
    except (KeyError, ValueError):
        return False
    if marked.tzinfo is None:
        marked = marked.replace(tzinfo=timezone(timedelta(hours=8)))
    return (now - marked).total_seconds() < BAD_MATERIAL_TTL_HOURS * 3600


def block_material(project_id: str, material_id: str, reason: str = "", now: datetime | None = None) -> None:
    """单条提交仍被判定有问题的素材才记黑名单；整批失败时不记（分不清是哪条）。"""
    now = now or beijing_now()
    data = load_bad_materials()
    data["projects"].setdefault(str(project_id), {})[str(material_id)] = {
        "at": now.isoformat(), "reason": str(reason)[:200],
    }
    # 同项目的过期条目顺手清掉，避免文件无限增长。
    for mid in [m for m in data["projects"][str(project_id)] if not is_material_bad(project_id, m, now)]:
        if mid != str(material_id):
            data["projects"][str(project_id)].pop(mid, None)
    save_bad_materials(data)

def project_tasks(headers: dict[str, str], project_id: str, date_text: str, attempts: int = 3) -> list[dict[str, Any]]:
    response = internal_post("/api/statistics/oe/roi3/project/manager/materialRaise/tasks", {
        "projectId": project_id, "putBeginDate": date_text, "putEndDate": date_text,
    }, headers, attempts=attempts)
    data = response.get("data") or []
    return data if isinstance(data, list) else (data.get("list") or [])


def official_project_tasks(advertiser_id: str, project_id: str, status: str = "ALL_INCLUDE_DELETED", attempts: int = 3) -> list[dict[str, Any]]:
    """从巨量官方「调控任务」接口读起量任务。

    这是 nodj materialRaise/tasks 的上游，起量状态一律以巨量平台侧为准。
    ALL_INCLUDE_DELETED 才能看到已终止/已删除的历史任务，避免漏判。
    单项目历史任务会累积（每天 6-7 条），按 total_page 翻页，避免两周后漏掉在跑任务。
    """
    if not str(advertiser_id or "").strip():
        raise RuntimeError(f"项目 {project_id} 没有 advertiser_id，无法查巨量官方起量状态")
    rows: list[dict[str, Any]] = []
    page = 1
    while page <= 10:
        response = official_get(OFFICIAL_RAISE_URL, {
            "advertiser_id": int(advertiser_id),
            "filtering": json.dumps({"project_id": int(project_id), "material_adjust_status_first": status}),
            "page": page,
            "page_size": 100,
        }, attempts=attempts)
        data = response.get("data") or {}
        if response.get("code")!=0:raise RuntimeError("巨量任务查询失败 "+str(response.get("code")))
        batch = data.get("list") or []
        if not isinstance(batch, list):
            batch = []
        rows.extend(batch)
        total_page = int((data.get("page_info") or {}).get("total_page") or 1)
        if not batch or page >= total_page:
            break
        page += 1
    return rows
def build_schedule_name(now: datetime | None = None) -> str:
    return f"素材起量任务1_基础素材_{(now or beijing_now()).strftime('%m_%d_%H:%M:%S')}"

def official_get(url,params,attempts=3):
    from potential_raise.collector import oe_api_get,read_primary_access_token
    return oe_api_get(urllib.parse.urlsplit(url).path,params,read_primary_access_token(),attempts=attempts)
