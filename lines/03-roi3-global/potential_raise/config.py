#!/usr/bin/env python3
"""Hot-reloadable configuration and paths for organization-wide potential material raise radar."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
CONFIG_JSON_PATH = REPO_ROOT / "config" / "potential-raise.json"
RUNTIME_DIR = REPO_ROOT / "data" / "runtime" / "potential_raise"

# 默认基线值（均可被 config/potential-raise.json 热覆盖）
DEFAULTS: dict[str, Any] = {
    "schemaVersion": 1,
    "enabled": True,
    "ebpId": "",
    "oeCdpPort": 19223,
    "nodjCdpPort": 19222,
    "ownerNoteKeyword": "",
    "awemePresets": [],
    "enableUniversalLine": True,
    "enableNormalLine": True,
    "universalRouteName": "accountAdBiddingUniverseProductAccountSmart",
    "normalRouteName": "accountAdBiddingSuperiorAccountSmart",
    "minAccountCost": 0.0,
    "minMaterialMetricPerAccount": 100.0,
    "potentialDayThreshold": 2000.0,
    "potential1hDeltaThreshold": 500.0,
    "orgDramaTopK": 5,
    "raiseBudget": 128888.0,
    "raiseHours": 3.0,
    "raiseIntensitySwitch": "OFF",
    "exploreRaiseBudget": 1000.0,
    "exploreRaiseHours": 3.0,
    "testTierBudget": 300.0,
    "testTierHours": 3.0,
    "existingTaskPolicy": "keep_and_coexist",
    "stopExistingTasksOnCreate": False,
    "dramaCooldownMinutes": 60,
    "cardExpireMinutes": 30,
    "manualScanCooldownSec": 90,
    "loginAlertRepeatMinutes": 30,
    "cardReceiveId": "",
    "cardReceiveIdType": "chat_id",
    "cardDispatchMode": "digest",
    "digestLowRoiFoldThreshold": 0.6,
    "consoleBaseUrl": "http://127.0.0.1:19971",
    "archiveAutoFinalizeIntervalMin": 60,
    "bitableEnabled": False,
    "bitableAppToken": "",
    "bitableTableId": "",
    "bitableUrl": "",
    "bitableAutoSync": False,
    "bitableSyncIdentity": "user",
    "endNotifyEnabled": True,
    "endNotifyTarget": "dm",
    "endNotifyReceiveId": "",
    "endNotifyScope": "all",
    "endNotifyMinCost": 0.0,
}

# 巨量官方只读 Token 路径（严格只读，绝不在此模块刷新）
PRIMARY_TOKEN_PATH = REPO_ROOT / "data" / "vault.bin"
GLOBAL_MONITOR_STATE_DIR = REPO_ROOT / "lines/03-roi3-global/state/global_monitor"

# 常量别名（兼容既有引用）
if CONFIG_JSON_PATH.exists():
    _saved=json.loads(CONFIG_JSON_PATH.read_text("utf8"))
    for _key in ["ownerNoteKeyword","ebpId"]:
        DEFAULTS[_key]=_saved.get(_key) or DEFAULTS[_key]
EBP_ID = DEFAULTS["ebpId"]
OE_CDP_PORT = int(DEFAULTS["oeCdpPort"])
NODJ_CDP_PORT = int(DEFAULTS["nodjCdpPort"])
OWNER_NOTE_KEYWORD = str(DEFAULTS["ownerNoteKeyword"])
MIN_ACCOUNT_COST = float(DEFAULTS["minAccountCost"])
MIN_MATERIAL_GMV_PER_ACCOUNT = float(DEFAULTS["minMaterialMetricPerAccount"])
POTENTIAL_DAY_GMV_THRESHOLD = float(DEFAULTS["potentialDayThreshold"])
POTENTIAL_1H_DELTA_THRESHOLD = float(DEFAULTS["potential1hDeltaThreshold"])
ORG_DRAMA_TOP_K = int(DEFAULTS["orgDramaTopK"])
ACCOUNT_TOP_K = ORG_DRAMA_TOP_K
RAISE_BUDGET = float(DEFAULTS["raiseBudget"])
RAISE_HOURS = float(DEFAULTS["raiseHours"])
RAISE_INTENSITY_SWITCH = str(DEFAULTS["raiseIntensitySwitch"])
EXPLORE_RAISE_BUDGET = float(DEFAULTS["exploreRaiseBudget"])
EXPLORE_RAISE_HOURS = float(DEFAULTS["exploreRaiseHours"])
RAISE_INTENSITY_LABEL = "开启" if RAISE_INTENSITY_SWITCH == "ON" else "关闭"
DRAMA_COOLDOWN_MINUTES = int(DEFAULTS["dramaCooldownMinutes"])
CARD_EXPIRE_MINUTES = int(DEFAULTS["cardExpireMinutes"])
SNAPSHOT_WINDOW_SECONDS = 1800
SNAPSHOT_MIN_AGE_SECONDS = 1500
SNAPSHOT_MAX_AGE_SECONDS = 2400
SNAPSHOT_MULTIPLIER = 2.0
SNAPSHOT_RETENTION_SECONDS = 7200

# 并发与安全限速（防触发 40100/40110/40130）
API_MAX_WORKERS = 4
API_MIN_INTERVAL_SEC = 0.18
LIST_QUERY_PAGE_SIZE = 50
LIST_QUERY_MAX_PAGES = 10

# 状态文件
ACCOUNTS_CACHE_PATH = RUNTIME_DIR / "spending_accounts_cache.json"
NORMAL_ACCOUNTS_CACHE_PATH = RUNTIME_DIR / "spending_normal_accounts_cache.json"
SNAPSHOTS_PATH = RUNTIME_DIR / "material_snapshots.json"
PENDING_BATCHES_PATH = RUNTIME_DIR / "pending_batches.json"
COOLDOWN_PATH = RUNTIME_DIR / "drama_cooldown.json"
LOGIN_ALERT_STATE_PATH = RUNTIME_DIR / "login_9223_alert.json"
LATEST_REPORT_PATH = RUNTIME_DIR / "latest.json"
HISTORY_LOG_PATH = RUNTIME_DIR / "batch_history.jsonl"
NODJ_AUTH_CACHE_PATH = RUNTIME_DIR / "nodj_auth_cache.bin"
NODJ_AUTH_CACHE_TTL_SECONDS = 1200
ACTIVE_RAISE_CACHE_PATH = RUNTIME_DIR / "active_raise_cache.json"
ACTIVE_RAISE_SNAPSHOTS_PATH = RUNTIME_DIR / "active_raise_snapshots.json"
ACTIVE_RAISE_RANGE_CACHE_DIR = RUNTIME_DIR / "range_cache"
ARCHIVE_FINALIZE_STATE_PATH = RUNTIME_DIR / "archive_finalize_state.json"
ENDED_CARD_STATE_PATH = RUNTIME_DIR / "ended_card_state.json"
FEISHU_NOTIFY_JSON_PATH = REPO_ROOT / "config" / "feishu-notify.json"


def load_live_config(config_path: Path | None = None) -> dict[str, Any]:
    """Hot-load config/potential-raise.json merged over DEFAULTS."""
    out = dict(DEFAULTS)
    path = config_path or CONFIG_JSON_PATH
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                out.update(raw)
        except Exception:
            pass
    out["raiseIntensityLabel"] = "开启" if str(out.get("raiseIntensitySwitch", "OFF")).upper() == "ON" else "关闭"
    raw_awemes = out.get("awemePresets")
    if isinstance(raw_awemes, str):
        import re as _re
        aw_list = [x.strip() for x in _re.split(r"[,，、\r\n]+", raw_awemes) if x.strip()]
    elif isinstance(raw_awemes, list):
        aw_list = [str(x or "").strip() for x in raw_awemes if str(x or "").strip()]
    else:
        aw_list = []
    out["awemePresets"] = list(dict.fromkeys(x for x in aw_list if ("__RC7_" + "LOCAL_") not in x))[:50]
    return out
