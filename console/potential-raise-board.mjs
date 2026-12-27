import { existsSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs';
import { spawn } from 'node:child_process';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = dirname(fileURLToPath(import.meta.url));
export const DEFAULT_REPO_ROOT = resolve(HERE, '..');
const DEFAULT_PYTHON_EXE = join(DEFAULT_REPO_ROOT,'runtime','python.exe');
const GLOBAL_RETRY_QUEUE_PATH = join(DEFAULT_REPO_ROOT,'lines/03-roi3-global/state/global_monitor/retry_queue.json');

const DEFAULT_CONFIG = {
  schemaVersion: 1,
  enabled: true,
  ebpId: '',
  oeCdpPort: 19223,
  nodjCdpPort: 19222,
  ownerNoteKeyword: '',
  awemePresets: [],
  enableUniversalLine: true,
  enableNormalLine: true,
  universalRouteName: 'accountAdBiddingUniverseProductAccountSmart',
  normalRouteName: 'accountAdBiddingNormalAccount',
  minAccountCost: 0,
  minMaterialMetricPerAccount: 100,
  potentialDayThreshold: 2000,
  potential1hDeltaThreshold: 500,
  orgDramaTopK: 5,
  raiseBudget: 128888,
  raiseHours: 3,
  raiseIntensitySwitch: 'OFF',
  exploreRaiseBudget: 1000,
  exploreRaiseHours: 3,
  testTierBudget: 300,
  testTierHours: 3,
  existingTaskPolicy: 'keep_and_coexist',
  stopExistingTasksOnCreate: false,
  dramaCooldownMinutes: 60,
  cardExpireMinutes: 30,
  manualScanCooldownSec: 90,
  loginAlertRepeatMinutes: 30,
  cardDispatchMode: 'digest',
  digestLowRoiFoldThreshold: 0.6,
  consoleBaseUrl: 'http://127.0.0.1:19971',
  archiveAutoFinalizeIntervalMin: 60,
  bitableEnabled: false,
  bitableAppToken: '',
  bitableTableId: '',
  bitableUrl: '',
  bitableAutoSync: false,
  bitableSyncIdentity: 'user',
  endNotifyEnabled: true,
  endNotifyTarget: 'card_group',
  endNotifyReceiveId: '',
  endNotifyScope: 'all',
  endNotifyMinCost: 0,
};

const DEFAULT_CORE_URL = process.env.DRAMA_OS_CORE_URL || 'http://127.0.0.1:19972';

export function parseBitableUrlInfo(urlOrToken = '') {
  const s = String(urlOrToken || '').trim();
  if (!s) return { appToken: '', tableId: '' };
  const mBase = /\/base\/([A-Za-z0-9_-]+)/.exec(s);
  const appToken = mBase ? mBase[1] : (/^[A-Za-z0-9_-]{12,}$/.test(s) ? s : '');
  let tableId = '';
  try {
    const u = new URL(s);
    tableId = String(u.searchParams.get('table') || '').trim();
  } catch {}
  if (!tableId) {
    const mTbl = /(tbl[A-Za-z0-9]+)/.exec(s);
    if (mTbl) tableId = mTbl[1];
  }
  return { appToken, tableId };
}

export async function fetchCoreArchiveJson(pathname, query = {}, { coreUrl = DEFAULT_CORE_URL, fetcher = fetch, timeoutMs = 2500 } = {}) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const qs = new URLSearchParams();
    for (const [k, v] of Object.entries(query || {})) {
      if (v !== undefined && v !== null && String(v) !== '') qs.set(k, String(v));
    }
    const qStr = qs.toString();
    const url = `${String(coreUrl || DEFAULT_CORE_URL).replace(/\/$/, '')}${pathname}${qStr ? `?${qStr}` : ''}`;
    const res = await fetcher(url, { signal: ctrl.signal });
    if (!res.ok) return null;
    return await res.json();
  } catch {
    return null;
  } finally {
    clearTimeout(timer);
  }
}

let lastManualScanAtMs = 0;
let manualScanInflight = false;
let lastActiveRefreshAtMs = 0;
let activeRefreshInflight = false;

function readJsonSafe(filePath, fallback = null) {
  if (!filePath || !existsSync(filePath)) return fallback;
  try {
    return JSON.parse(readFileSync(filePath, 'utf8'));
  } catch {
    return fallback;
  }
}

function readJsonlTail(filePath, limit = 50) {
  if (!filePath || !existsSync(filePath)) return [];
  try {
    const lines = readFileSync(filePath, 'utf8').split(/\r?\n/).filter((x) => x.trim().startsWith('{'));
    return lines.slice(-limit).reverse().map((x) => {
      try { return JSON.parse(x); } catch { return null; }
    }).filter(Boolean);
  } catch {
    return [];
  }
}

export function normalizeAwemePresets(raw) {
  const arr = typeof raw === 'string'
    ? raw.split(/[,，、\r\n]+/)
    : (Array.isArray(raw) ? raw : []);
  const out = [];
  const seen = new Set();
  for (const item of arr) {
    const s = String(item || '').trim();
    if (!s || s === '-' || s === '未识别' || s === '未识别抖音号' || s.includes('__RC7_' + 'LOCAL_') || seen.has(s)) continue;
    seen.add(s);
    out.push(s);
    if (out.length >= 50) break;
  }
  return out;
}

export function loadPotentialRaiseConfig(repoRoot = DEFAULT_REPO_ROOT) {
  const cfgPath = join(repoRoot, 'config', 'potential-raise.json');
  const raw = readJsonSafe(cfgPath, {});
  const merged = { ...DEFAULT_CONFIG, ...(raw && typeof raw === 'object' ? raw : {}) };
  merged.awemePresets = normalizeAwemePresets(merged.awemePresets);
  return merged;
}

export function savePotentialRaiseConfig(patch = {}, repoRoot = DEFAULT_REPO_ROOT) {
  const cfgPath = join(repoRoot, 'config', 'potential-raise.json');
  const cur = loadPotentialRaiseConfig(repoRoot);
  const next = { ...cur };

  const numKeys = [
    ['potentialDayThreshold', 100, 1000000],
    ['potential1hDeltaThreshold', 50, 500000],
    ['dramaCooldownMinutes', 5, 1440],
    ['orgDramaTopK', 1, 20],
    ['raiseBudget', 100, 9999999],
    ['raiseHours', 0.5, 24],
    ['exploreRaiseBudget', 50, 9999999],
    ['exploreRaiseHours', 3, 168],
    ['testTierBudget', 50, 9999999],
    ['testTierHours', 3, 168],
    ['manualScanCooldownSec', 15, 600],
    ['minAccountCost', 0, 1000000],
    ['digestLowRoiFoldThreshold', 0, 5],
    ['archiveAutoFinalizeIntervalMin', 15, 1440],
  ];
  for (const [key, min, max] of numKeys) {
    if (patch[key] !== undefined && patch[key] !== null && patch[key] !== '') {
      const v = Number(patch[key]);
      if (!Number.isFinite(v) || v < min || v > max) {
        return { ok: false, status: 400, error: `参数 ${key} 超出范围 [${min}, ${max}]` };
      }
      next[key] = v;
    }
  }
  for (const bkey of ['enabled', 'enableUniversalLine', 'enableNormalLine', 'bitableEnabled', 'bitableAutoSync']) {
    if (typeof patch[bkey] === 'boolean') next[bkey] = patch[bkey];
  }
  if (patch.raiseIntensitySwitch === 'ON' || patch.raiseIntensitySwitch === 'OFF') {
    next.raiseIntensitySwitch = patch.raiseIntensitySwitch;
  }
  if (patch.cardDispatchMode === 'digest' || patch.cardDispatchMode === 'per_drama') {
    next.cardDispatchMode = patch.cardDispatchMode;
  }
  if (patch.bitableSyncIdentity === 'user' || patch.bitableSyncIdentity === 'bot') {
    next.bitableSyncIdentity = patch.bitableSyncIdentity;
  }
  if (typeof patch.consoleBaseUrl === 'string' && patch.consoleBaseUrl.trim()) {
    next.consoleBaseUrl = patch.consoleBaseUrl.trim().replace(/\/$/, '');
  }
  if (typeof patch.bitableUrl === 'string') {
    const rawUrl = patch.bitableUrl.trim();
    next.bitableUrl = rawUrl;
    if (rawUrl) {
      const parsed = parseBitableUrlInfo(rawUrl);
      if (parsed.appToken) next.bitableAppToken = parsed.appToken;
      if (parsed.tableId) next.bitableTableId = parsed.tableId;
    }
  }
  if (typeof patch.bitableAppToken === 'string') next.bitableAppToken = patch.bitableAppToken.trim();
  if (typeof patch.bitableTableId === 'string') next.bitableTableId = patch.bitableTableId.trim();
  if (patch.awemePresets !== undefined) next.awemePresets = normalizeAwemePresets(patch.awemePresets);

  mkdirSync(dirname(cfgPath), { recursive: true });
  const tmp = `${cfgPath}.tmp`;
  writeFileSync(tmp, `${JSON.stringify(next, null, 2)}\n`, 'utf8');
  renameSync(tmp, cfgPath);
  return { ok: true, status: 200, config: next };
}

export async function probe9223Health(port = 19223, fetcher = fetch) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 2000);
  try {
    const res = await fetcher(`http://127.0.0.1:${port}/json/list`, { signal: ctrl.signal });
    if (!res.ok) return { ok: false, loggedIn: false, port, status: 'offline', reason: `HTTP ${res.status}` };
    const pages = await res.json();
    const oeTabs = (Array.isArray(pages) ? pages : []).filter((p) => p?.type === 'page' && String(p.url || '').includes('business.oceanengine.com'));
    if (!oeTabs.length) return { ok: true, loggedIn: false, port, status: 'no_tab', reason: '未打开巨量工作台标签' };
    const logged = oeTabs.filter((p) => !String(p.url || '').toLowerCase().includes('/login'));
    if (!logged.length) return { ok: true, loggedIn: false, port, status: 'login_required', reason: '巨量工作台需扫码登录管理员账号' };
    return { ok: true, loggedIn: true, port, status: 'ready', title: logged[0].title || '巨量引擎工作台', url: String(logged[0].url || '').slice(0, 140) };
  } catch (err) {
    return { ok: false, loggedIn: false, port, status: 'offline', reason: '请从登录与授权页打开巨量工作台' };
  } finally {
    clearTimeout(timer);
  }
}

export function readTestTierOverrides(repoRoot = DEFAULT_REPO_ROOT) {
  const filePath = join(repoRoot, 'data', 'runtime', 'potential_raise', 'test_tier_tasks.json');
  const raw = readJsonSafe(filePath, null);
  const included = Array.isArray(raw?.included) ? [...new Set(raw.included.map((x) => String(x || '').trim()).filter(Boolean))] : [];
  const excluded = Array.isArray(raw?.excluded) ? [...new Set(raw.excluded.map((x) => String(x || '').trim()).filter(Boolean))] : [];
  return { included, excluded, updatedAt: String(raw?.updatedAt || '') };
}

export function setTaskTestTierOverride(taskId, enabled, repoRoot = DEFAULT_REPO_ROOT) {
  const tid = String(taskId || '').trim();
  const rtDir = join(repoRoot, 'data', 'runtime', 'potential_raise');
  const filePath = join(rtDir, 'test_tier_tasks.json');
  const cur = readTestTierOverrides(repoRoot);
  const inc = new Set(cur.included);
  const exc = new Set(cur.excluded);
  if (enabled) {
    inc.add(tid);
    exc.delete(tid);
  } else {
    inc.delete(tid);
    exc.add(tid);
  }
  const next = {
    included: [...inc],
    excluded: [...exc],
    updatedAt: new Date(Date.now() + 8 * 3600 * 1000).toISOString().slice(0, 19).replace('T', ' '),
  };
  mkdirSync(rtDir, { recursive: true });
  const tmp = `${filePath}.${process.pid}.${Date.now()}.tmp`;
  writeFileSync(tmp, `${JSON.stringify(next, null, 2)}\n`, 'utf8');
  renameSync(tmp, filePath);
  return next;
}

export function collectTestTierTaskIds(repoRoot = DEFAULT_REPO_ROOT) {
  const rtDir = join(repoRoot, 'data', 'runtime', 'potential_raise');
  const ids = new Set();
  const absorb = (rec) => {
    if (!rec || typeof rec !== 'object') return;
    const ro = rec.raise_options && typeof rec.raise_options === 'object' ? rec.raise_options : {};
    const mm = rec.manual_meta && typeof rec.manual_meta === 'object' ? rec.manual_meta : {};
    const isTt = Boolean(
      rec.is_test_tier
      || rec.isTestTier
      || ro.is_test_tier
      || ro.isTestTier
      || mm.is_test_tier
      || mm.isTestTier
    );
    if (!isTt) return;
    for (const item of (Array.isArray(rec.results) ? rec.results : [])) {
      if (!item || typeof item !== 'object') continue;
      if (!(item.ok || ['ok', 'retried_ok', 'created'].includes(String(item.status || '')))) continue;
      const tid = String(item.schedule_id || item.task_id || '').trim();
      if (tid) ids.add(tid);
    }
  };
  const histPath = join(rtDir, 'batch_history.jsonl');
  if (existsSync(histPath)) {
    try {
      const lines = readFileSync(histPath, 'utf8').split(/\r?\n/);
      for (const line of lines) {
        if (!line.trim().startsWith('{')) continue;
        try { absorb(JSON.parse(line)); } catch {}
      }
    } catch {}
  }
  const pendRaw = readJsonSafe(join(rtDir, 'pending_batches.json'), null);
  if (pendRaw && typeof pendRaw === 'object' && pendRaw.batches && typeof pendRaw.batches === 'object') {
    for (const entry of Object.values(pendRaw.batches)) absorb(entry);
  }
  const overrides = readTestTierOverrides(repoRoot);
  for (const tid of overrides.included) ids.add(tid);
  for (const tid of overrides.excluded) ids.delete(tid);
  return ids;
}

function enrichTasksWithTestTier(tasks, testTierSet) {
  return (Array.isArray(tasks) ? tasks : []).map((t) => {
    if (!t || typeof t !== 'object') return t;
    const tid = String(t.task_id || '').trim();
    return {
      ...t,
      is_test_tier: Boolean(tid && testTierSet.has(tid)),
    };
  });
}

function parseBjTimeMs(raw) {
  const s = String(raw || '').trim();
  if (!s) return NaN;
  const normalized = s.includes('T') ? s : s.replace(' ', 'T');
  const withTz = /([+-]\d{2}:?\d{2}|Z)$/i.test(normalized) ? normalized : `${normalized}+08:00`;
  return Date.parse(withTz);
}

function enrichPendingBatchesWithActiveConflicts(pendingList, activeTasks, nowMs = Date.now()) {
  const liveByPid = new Map();
  for (const t of Array.isArray(activeTasks) ? activeTasks : []) {
    if (!t || !t.is_active) continue;
    const pid = String(t.project_id || '').trim();
    if (!pid) continue;
    const planEndMs = parseBjTimeMs(t.plan_end_time);
    if (Number.isFinite(planEndMs) && planEndMs <= nowMs) continue;

    let info = liveByPid.get(pid);
    if (!info) {
      info = { materialIds: new Set(), hasAllMaterials: false, tasks: [] };
      liveByPid.set(pid, info);
    }
    const mType = String(t.materials_type || t.materialsType || t.material_type || t.materialType || '').trim().toUpperCase();
    if (mType === 'ALL_MATERIALS' || mType === 'ALL') {
      info.hasAllMaterials = true;
    }
    const taskMids = new Set();
    for (const m of Array.isArray(t.materials) ? t.materials : []) {
      const mid = String(m?.material_id || m?.materialId || '').trim();
      if (mid) { info.materialIds.add(mid); taskMids.add(mid); }
    }
    for (const rawId of Array.isArray(t.material_ids) ? t.material_ids : []) {
      const mid = String(rawId || '').trim();
      if (mid) { info.materialIds.add(mid); taskMids.add(mid); }
    }
    info.tasks.push({
      task_id: String(t.task_id || ''),
      adjust_material_switch: String(t.adjust_material_switch || 'OFF').toUpperCase(),
      raise_budget: Number(t.raise_budget || 0),
      plan_end_time: String(t.plan_end_time || ''),
      status_label: String(t.status_label || '调控中'),
      material_type: mType,
      material_ids: [...taskMids],
    });
  }

  return (Array.isArray(pendingList) ? pendingList : []).map((entry) => {
    const bundle = entry?.bundle;
    const targets = Array.isArray(bundle?.targets) ? bundle.targets : null;
    if (!targets || !targets.length) return entry;
    const nextTargets = targets.map((t) => {
      if (!t || typeof t !== 'object') return t;
      const pid = String(t.project_id || '').trim();
      const liveInfo = liveByPid.get(pid) || null;
      const mergedIds = new Set(
        (Array.isArray(t.active_conflict_material_ids) ? t.active_conflict_material_ids : [])
          .map((x) => String(x || '').trim())
          .filter(Boolean),
      );
      if (liveInfo) {
        for (const mid of liveInfo.materialIds) mergedIds.add(mid);
      }
      return {
        ...t,
        active_conflict_material_ids: [...mergedIds],
        active_all_materials: Boolean(t.active_all_materials || liveInfo?.hasAllMaterials),
        active_running_tasks: liveInfo ? liveInfo.tasks : [],
      };
    });
    return {
      ...entry,
      bundle: { ...bundle, targets: nextTargets },
    };
  });
}

export async function readPotentialRaiseSnapshot({
  repoRoot = DEFAULT_REPO_ROOT,
  retryQueuePath = GLOBAL_RETRY_QUEUE_PATH,
  probe9223Fn = probe9223Health,
  coreUrl = DEFAULT_CORE_URL,
  fetcher = fetch,
} = {}) {
  const cfg = loadPotentialRaiseConfig(repoRoot);
  const rtDir = join(repoRoot, 'data', 'runtime', 'potential_raise');
  const prior = readJsonSafe(join(rtDir, 'latest.json'), {}) || {};
  const limit = readJsonSafe(join(rtDir, 'ebp-control.json'), {}) || {};
  const invalid = prior.universal_source==='error'||prior.normal_source==='degraded'||prior.scan_errors_count>0||[prior.universal_source,prior.normal_source].some(s=>s?.includes('fallback'));
  const preview=readJsonSafe(join(rtDir,'preview.json'),{})||{};
  const progress=readJsonSafe(join(rtDir,'scan-progress.json'),{})||{};
  const usePreview=preview.partial && (!prior.generated_at || preview.generated_at>prior.generated_at);
  const latest = usePreview ? preview : invalid ? {} : prior;
  const pendingRaw = readJsonSafe(join(rtDir, 'pending_batches.json'), { batches: {} }) || { batches: {} };
  const cooldowns = readJsonSafe(join(rtDir, 'drama_cooldown.json'), {}) || {};
  const history = readJsonlTail(join(rtDir, 'batch_history.jsonl'), 60);
  const retryRaw = readJsonSafe(retryQueuePath, { items: {} }) || { items: {} };

  const health9223 = await probe9223Fn(cfg.oeCdpPort);
  const nowMs = Date.now();
  const batches = Object.values(pendingRaw.batches || {})
    .sort((a, b) => String(b?.created_at || '').localeCompare(String(a?.created_at || '')))
    .slice(0, 50);

  const web = readJsonSafe(join(rtDir, 'web-drafts.json'), {}) || {};
  const scoped = Boolean(usePreview && latest.project_scoped === true && latest.mode === 'web' && latest.scan_errors_count > 0);
  const verified = new Set(latest.verified_accounts || []);
  const failed = new Set(latest.failed_accounts || []);
  const blocked = new Set((latest.blocked_projects || []).map(p=>String(p.project_id)));
  const eligible = scoped ? web.scoped === true : !usePreview && !invalid && latest.partial === false && !web.scoped;
  const webRows = !manualScanInflight && eligible && latest.mode === 'web' &&
    web.at === latest.generated_at && web.org === String(cfg.ebpId) && web.owner === cfg.ownerNoteKeyword && Array.isArray(web.drafts)
    ? web.drafts.filter(row => Date.parse(row.expires_at) > nowMs && !pendingRaw.batches?.[row.ticket] &&
        (!scoped || (row.bundle?.targets?.length && row.bundle.targets.every(t=>verified.has(String(t.advertiser_id)) &&
          !failed.has(String(t.advertiser_id)) && !blocked.has(String(t.project_id)))))) : [];
  const activePending = webRows.concat(batches.filter((b) => {
    if (b?.kind === 'digest' || b?.kind === 'ended_relaunch') return false;
    if (b?.status !== 'pending' && b?.status !== 'processing') return false;
    const exp = Date.parse(b.expires_at || '');
    return !Number.isFinite(exp) || exp > nowMs;
  }));

  const [archiveStats, quotaResp] = await Promise.all([
    fetchCoreArchiveJson('/api/potential-raise/archive/stats', { days: 7 }, { coreUrl, fetcher }),
    fetchCoreArchiveJson('/api/potential-raise/delete-quota', { days: 7 }, { coreUrl, fetcher }),
  ]);
  const dramaHistoryProfiles = (archiveStats && typeof archiveStats.dramaProfiles === 'object') ? archiveStats.dramaProfiles : {};
  const archiveOverview = (archiveStats && typeof archiveStats.overview === 'object') ? archiveStats.overview : null;
  const projectDeleteQuota = (quotaResp && typeof quotaResp.projects === 'object') ? quotaResp.projects : {};

  const retryItems = Object.values(retryRaw.items || {});
  const bjToday = new Date(nowMs + 8 * 3600 * 1000).toISOString().slice(0, 10);
  const activeRaw = readJsonSafe(join(rtDir, 'active_raise_cache.json'), null);
  const activeValid = activeRaw && typeof activeRaw === 'object' && String(activeRaw.date || '') === bjToday ? activeRaw : null;
  const testTierIds = collectTestTierTaskIds(repoRoot);
  const activeTasks = enrichTasksWithTestTier(Array.isArray(activeValid?.tasks) ? activeValid.tasks : [], testTierIds);
  const activeTestTierCount = activeTasks.filter((t) => Boolean(t?.is_active) && Boolean(t?.is_test_tier)).length;
  const fallbackTodayCost = Math.round(activeTasks.reduce((s, t) => s + Number(t?.stat_cost || 0), 0) * 100) / 100;
  const fallbackTodayGmv = Math.round(activeTasks.reduce((s, t) => s + Number(t?.billing_gmv_24h || 0), 0) * 100) / 100;
  const fallbackTodayRoi = fallbackTodayCost > 0 ? Math.round((fallbackTodayGmv / fallbackTodayCost) * 100) / 100 : 0;
  const activeCooldownRemSec = Math.max(
    0,
    Math.ceil((15 * 1000 - (nowMs - lastActiveRefreshAtMs)) / 1000),
  );
  const todayConfirmedCount = history
    .filter((h) => String(h.at || '').startsWith(bjToday))
    .reduce((acc, h) => acc + Number(h.ok_count || 0), 0);

  const cooldownRemSec = Math.max(
    Math.ceil(Number(limit.until || 0)-nowMs/1000),
    0,
    Math.ceil((Number(cfg.manualScanCooldownSec || 90) * 1000 - (nowMs - lastManualScanAtMs)) / 1000),
  );

  const dramaSuggestions = [...new Set([
    ...(latest.drama_bundles || []).map((b) => String(b?.drama_name || '').trim()),
    ...(latest.potential_materials || []).map((m) => String(m?.drama_name || '').trim()),
  ].filter((x) => x && x !== '未知剧目'))];

  const configuredAwemes = normalizeAwemePresets(cfg.awemePresets);
  const discoveredAwemes = [];
  for (const b of (latest.drama_bundles || [])) {
    for (const t of (b?.targets || [])) {
      if (t?.aweme_name) discoveredAwemes.push(t.aweme_name);
    }
  }
  for (const t of activeTasks) {
    if (t?.aweme_name) discoveredAwemes.push(t.aweme_name);
  }
  for (const r of (archiveStats?.byAweme || [])) {
    if (r?.key) discoveredAwemes.push(r.key);
  }
  const mergedAwemePresets = normalizeAwemePresets([...configuredAwemes, ...discoveredAwemes]);

  return {
    ok: true,
    at: new Date(nowMs + 8 * 3600 * 1000).toISOString().slice(0, 19).replace('T', ' '),
    reportDiagnostics: readJsonSafe(join(rtDir, 'report-diagnostics.json'), {}) || {},
    config: cfg,
    health9223,
    manualScan: {
      notice: manualScanInflight ? (progress.stage||'准备扫描') : progress.failed ? progress.stage : usePreview ? (preview.warnings||[]).join('；') : limit.message || (invalid ? '上次采集未完成，请重新扫描或按清单读取报表。' : ''),
      preview:!!usePreview && !scoped,
      projectScoped:scoped,
      blockedProjects:latest.blocked_projects || [],
      failed:!!progress.failed,
      progressAt:progress.at,
      until: Number(limit.until || 0)*1000,
      inflight: manualScanInflight,
      cooldownRemainingSec: cooldownRemSec,
    },
    awemePresets: mergedAwemePresets,
    configuredAwemePresets: configuredAwemes,
    dramaSuggestions,
    summary: {
      lastScanAt: latest.generated_at || '',
      universalAccounts: latest.universal_source==='error'?'未知':Number(latest.universal_accounts_count || 0),
      normalAccounts: latest.normal_source==='degraded'?'未知':Number(latest.normal_accounts_count || 0),
      potentialMaterialsCount: Number(latest.potential_materials_count || 0),
      matchedDramasCount: Number(latest.matched_drama_bundles_count || 0),
      pendingBatchesCount: activePending.length,
      todayRaisedProjects: todayConfirmedCount,
      activeRaisingCount: Number(activeValid?.active_count || 0),
      activeTestTierCount,
      retryQueueCount: retryItems.length,
      warnings: latest.warnings || [],
    },
    activeRaiseMonitor: {
      ok: Boolean(activeValid?.ok ?? true),
      generated_at: String(activeValid?.generated_at || ''),
      date: bjToday,
      active_count: Number(activeValid?.active_count || 0),
      today_total_count: Number(activeValid?.today_total_count || activeTasks.length || 0),
      active_total_cost: Number(activeValid?.active_total_cost || 0),
      active_total_gmv_24h: Number(activeValid?.active_total_gmv_24h || 0),
      active_avg_roi_24h: Number(activeValid?.active_avg_roi_24h || 0),
      today_total_cost: Number(activeValid?.today_total_cost ?? fallbackTodayCost),
      today_total_gmv_24h: Number(activeValid?.today_total_gmv_24h ?? fallbackTodayGmv),
      today_avg_roi_24h: Number(activeValid?.today_avg_roi_24h ?? fallbackTodayRoi),
      tasks: activeTasks,
      warnings: Array.isArray(activeValid?.warnings) ? activeValid.warnings : [],
      inflight: activeRefreshInflight,
      cooldownRemainingSec: activeCooldownRemSec,
    },
    pendingBatches: enrichPendingBatchesWithActiveConflicts(activePending, activeTasks, nowMs),
    latestBundles: latest.drama_bundles || [],
    potentialMaterials: latest.potential_materials || [],
    history,
    retryQueue: retryItems,
    cooldowns,
    dramaHistoryProfiles,
    archiveOverview,
    projectDeleteQuota,
    bitableStatus: {
      enabled: Boolean(cfg.bitableEnabled),
      configured: Boolean(cfg.bitableAppToken && cfg.bitableTableId),
      appToken: String(cfg.bitableAppToken || ''),
      tableId: String(cfg.bitableTableId || ''),
      url: String(cfg.bitableUrl || (cfg.bitableAppToken ? `https://feishu.cn/base/${cfg.bitableAppToken}${cfg.bitableTableId ? `?table=${cfg.bitableTableId}` : ''}` : '')),
      autoSync: Boolean(cfg.bitableAutoSync),
    },
  };
}

export async function readPotentialRaiseArchiveStats(query = {}, opts = {}) {
  const res = await fetchCoreArchiveJson('/api/potential-raise/archive/stats', query, opts);
  if (!res || !res.ok) {
    return { ok: false, error: res?.error || '获取本地 历史起量复盘统计失败（请确认本地归档 在线）' };
  }
  return res;
}

export async function readPotentialRaiseArchiveList(query = {}, opts = {}) {
  const res = await fetchCoreArchiveJson('/api/potential-raise/archive', query, opts);
  if (!res || !res.ok) {
    return { ok: false, error: res?.error || '获取本地 历史起量明细失败' };
  }
  return res;
}

function runPythonModule(args, { repoRoot = DEFAULT_REPO_ROOT, pythonExe = DEFAULT_PYTHON_EXE, spawnFn = spawn, timeoutMs = 120000 } = {}) {
  return new Promise((resolvePromise) => {
    const child = spawnFn(pythonExe, ["-B","-X","utf8","-m","guard",...args.slice(1)], {
      cwd: join(repoRoot, 'lines', '03-roi3-global'),
      windowsHide: true,
      env: { ...process.env, PYTHONUTF8: '1', PYTHONIOENCODING: 'utf-8' },
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    const stdoutChunks = [];
    const stderrChunks = [];
    const timer = setTimeout(() => {
      try { child.kill(); } catch {}
      const stdout = Buffer.concat(stdoutChunks).toString('utf8');
      const stderr = Buffer.concat(stderrChunks).toString('utf8');
      const timeoutSec = Math.max(1, Math.round(timeoutMs / 1000));
      const hint = `查询超时（超过 ${timeoutSec} 秒，timeout），可能触发巨量 40110 频控排队，请稍后重试或点击「强制刷新该区间」`;
      resolvePromise({ ok: false, code: -1, timedOut: true, stdout, stderr: stderr ? `${stderr}\n${hint}` : hint });
    }, timeoutMs);
    child.stdout?.on('data', (d) => {
      stdoutChunks.push(Buffer.isBuffer(d) ? d : Buffer.from(String(d), 'utf8'));
    });
    child.stderr?.on('data', (d) => {
      stderrChunks.push(Buffer.isBuffer(d) ? d : Buffer.from(String(d), 'utf8'));
    });
    child.on('error', (err) => {
      clearTimeout(timer);
      const stdout = Buffer.concat(stdoutChunks).toString('utf8');
      resolvePromise({ ok: false, code: -1, stdout, stderr: String(err?.message || err) });
    });
    child.on('close', (code) => {
      clearTimeout(timer);
      const stdout = Buffer.concat(stdoutChunks).toString('utf8');
      const stderr = Buffer.concat(stderrChunks).toString('utf8');
      let parsed = null;
      const lines = stdout.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
      for (let i = lines.length - 1; i >= 0; i--) {
        if (lines[i].startsWith('{')) {
          try { parsed = JSON.parse(lines.slice(i).join('\n')); break; } catch {}
          try { parsed = JSON.parse(lines[i]); break; } catch {}
        }
      }
      resolvePromise({ ok: code === 0 && !!parsed, code, parsed, stdout: stdout.slice(-800), stderr: stderr.slice(-800) });
    });
  });
}

export async function handlePotentialRaiseWrite(path, body = {}, mode = 'shadow', opts = {}) {
  const repoRoot = opts.repoRoot || DEFAULT_REPO_ROOT;
  const cleanPath = String(path || '').replace(/^\/p\/potential-raise/, '');

  if (cleanPath === '/api/potential-raise/config') {
    const saved = savePotentialRaiseConfig(body, repoRoot);
    return { status: saved.status, body: saved };
  }

  if (cleanPath === '/api/potential-raise/scan') {
    const cfg = loadPotentialRaiseConfig(repoRoot);
    const nowMs = Date.now();
    const cooldownMs = Number(cfg.manualScanCooldownSec || 90) * 1000;
    const limit=readJsonSafe(join(repoRoot,'data/runtime/potential_raise/ebp-control.json'),{})||{};
    const wait=Math.ceil((limit.until||0)-nowMs/1000);
    if(wait>0)return {status:429,body:{ok:false,error:'巨量账户列表限频，请在 '+wait+' 秒后重试。',cooldownRemainingSec:wait}};
    if (manualScanInflight) {
      return { status: 409, body: { ok: false, error: '当前已有扫描任务在运行，请稍候' } };
    }
    if (nowMs - lastManualScanAtMs < cooldownMs && !opts.bypassCooldown) {
      const rem = Math.ceil((cooldownMs - (nowMs - lastManualScanAtMs)) / 1000);
      return { status: 429, body: { ok: false, error: `防撞 19223 限流保护：请 ${rem} 秒后再手动扫描`, cooldownRemainingSec: rem } };
    }
    manualScanInflight = true;
    lastManualScanAtMs = nowMs;
    try {
      const args = ['-m', 'potential_raise.runner'];
      if(body.accountList){
        if(body.live)return {status:400,body:{ok:false,error:'清单扫描仅支持只读模式'}};
        const dest=join(repoRoot,'data/runtime/potential_raise');
        mkdirSync(dest,{recursive:true});
        const {orgHash,universal,normal}=body.accountList;
        if(![universal,normal].every(a=>Array.isArray(a)&&a.length>0&&a.length<=500&&a.every(x=>typeof x==='string'&&/^\d{5,24}$/.test(x))))return {status:400,body:{ok:false,error:'请选择潜力起量账户清单 JSON'}};
        writeFileSync(join(dest,'account-input.json'),JSON.stringify({orgHash,universal,normal}));
        args.push('--by-list');
      }
      if (mode === 'live' && body?.live === true && body?.confirmed === true) {
        args.push('--live', '--confirmed');
      } else if (mode === 'live' && body.web === true && !body.accountList && !body.live) {
        args.push('--web');
      }
      const r = await runPythonModule(args, { ...opts, repoRoot });
      if(r.timedOut)return {status:504,body:{ok:false,error:'扫描超过 15 分钟。发卡结果未确认，请先核对飞书群和看板记录，不要重复提交。'}};
      if(r.parsed?.limited)return {status:429,body:r.parsed};
      if(r.parsed?.ok===false)return {status:400,body:r.parsed};
      if(r.ok && r.parsed?.partial && r.parsed?.project_scoped && body.web === true && !body.live && !body.accountList)
        return {status:200,body:{ok:true,projectScoped:true,message:"已按项目校验，网页待确认 "+Number(r.parsed.web_count||0)+" 批，未发卡、未建单"}};
      if(r.parsed?.partial)return {status:200,body:{ok:true,preview:true,message:(r.parsed.warnings||[]).join('；')}};
      return {
        status: r.ok ? 200 : 500,
        body: r.ok ? { ok: true, result: r.parsed || { ok: true } } : { ok: false, error: r.stderr || '扫描执行失败' },
      };
    } finally {
      manualScanInflight = false;
    }
  }

  if (cleanPath === '/api/potential-raise/action') {
    const action = body?.action === 'cancel' ? 'cancel' : 'confirm';
    const ticket = String(body?.ticket || '').trim();
    if (!ticket) return { status: 400, body: { ok: false, error: '缺少 ticket' } };
    if (action === 'confirm' && (mode !== 'live' || body?.confirmed !== true)) {
      return { status: 403, body: { ok: false, error: '当前处于只读/shadow 模式或未确认，禁止执行真实起量写操作' } };
    }
    const projectIds = Array.isArray(body?.projectIds) ? body.projectIds.map((x) => String(x || '').trim()).filter(Boolean) : [];
    const materialIds = Array.isArray(body?.materialIds) ? body.materialIds.map((x) => String(x || '').trim()).filter(Boolean) : [];
    const args = ['-m', 'potential_raise.callback', '--action', action, '--ticket', ticket];
    if (projectIds.length) args.push('--project-ids', projectIds.join(','));
    if (action === 'confirm' && materialIds.length) args.push('--material-ids', materialIds.join(','));
    const ro = body?.raiseOptions || body?.raise_options || null;
    if (action === 'confirm' && ro && typeof ro === 'object') {
      const sw = String(ro.adjustMaterialSwitch ?? ro.adjust_material_switch ?? '').trim().toUpperCase();
      if (sw && sw !== 'ON' && sw !== 'OFF') {
        return { status: 400, body: { ok: false, error: 'adjustMaterialSwitch 仅支持 ON 或 OFF' } };
      }
      if (ro.budget !== undefined && ro.budget !== null && ro.budget !== '') {
        const b = Number(ro.budget);
        if (!Number.isFinite(b) || b < 50 || b > 9999999) {
          return { status: 400, body: { ok: false, error: '起量预算须在 50 ~ 9999999 元之间' } };
        }
        args.push('--budget', String(b));
      }
      if (ro.hours !== undefined && ro.hours !== null && ro.hours !== '') {
        const h = Number(ro.hours);
        if (!Number.isFinite(h) || h < 0.5 || h > 168) {
          return { status: 400, body: { ok: false, error: '调控时长须在 0.5 ~ 168 小时之间' } };
        }
        if (sw === 'ON' && h < 3) {
          return { status: 400, body: { ok: false, error: '开启放量探索时，调控时长最低 3 小时' } };
        }
        args.push('--hours', String(h));
      }
      if (sw) args.push('--explore', sw);
      if (ro.stopExistingTasks === true || ro.stop_existing_tasks === true) args.push('--stop-existing');
      if (ro.isTestTier === true || ro.is_test_tier === true) args.push('--test-tier');
    }
    const r = await runPythonModule(args, { ...opts, repoRoot });
    return {
      status: r.ok ? 200 : 500,
      body: r.ok ? (r.parsed || { ok: true }) : { ok: false, error: r.stderr || '起量回调执行失败' },
    };
  }

  if (cleanPath === '/api/potential-raise/manual/preview' || cleanPath === '/api/potential-raise/manual/dispatch') {
    const isDispatch = cleanPath.endsWith('/dispatch');
    if (isDispatch && (mode !== 'live' || body?.confirmed !== true)) {
      return { status: 403, body: { ok: false, error: '当前处于只读/shadow 模式或未确认，禁止执行真实发卡或起量写操作' } };
    }
    const drama = String(body?.drama || body?.drama_name || '').trim();
    if (!drama) return { status: 400, body: { ok: false, error: '请输入剧目名称' } };
    const dispatchMode = String(body?.dispatchMode || body?.dispatch_mode || 'card').trim().toLowerCase();
    if (isDispatch && dispatchMode !== 'card' && dispatchMode !== 'direct') {
      return { status: 400, body: { ok: false, error: 'dispatchMode 仅支持 card 或 direct' } };
    }
    const raiseOpts = body?.raiseOptions || body?.raise_options || {};
    const sw = String(raiseOpts?.adjustMaterialSwitch ?? raiseOpts?.adjust_material_switch ?? 'OFF').trim().toUpperCase();
    const hours = Number(raiseOpts?.hours ?? 3);
    if (sw === 'ON' && (!Number.isFinite(hours) || hours < 3)) {
      return { status: 400, body: { ok: false, error: '开启放量探索版时，调控时长最低 3 小时' } };
    }
    const tmpFile = join(tmpdir(), `pot-manual-${process.pid}-${Date.now()}-${Math.random().toString(16).slice(2)}.json`);
    const existingPolicy = String(body?.existingTaskPolicy || body?.existing_task_policy || 'keep_and_coexist').trim() || 'keep_and_coexist';
    const hasExplicitStop = raiseOpts?.stopExistingTasks !== undefined || raiseOpts?.stop_existing_tasks !== undefined;
    const stopExisting = existingPolicy === 'stop_and_replace'
      ? true
      : (hasExplicitStop ? Boolean(raiseOpts?.stopExistingTasks ?? raiseOpts?.stop_existing_tasks) : false);
    const skipActive = body?.skipActiveTask === undefined
      ? (body?.skip_active_task === undefined ? (existingPolicy === 'skip') : Boolean(body.skip_active_task))
      : Boolean(body.skipActiveTask);
    try {
      writeFileSync(tmpFile, JSON.stringify({
        drama,
        strategy: String(body?.strategy || 'org_top_k').trim(),
        top_k: Number(body?.topK ?? body?.top_k ?? 5) || 5,
        specified_materials: body?.specifiedMaterials ?? body?.specified_materials ?? '',
        aweme_names: Array.isArray(body?.awemeNames || body?.aweme_names) ? (body.awemeNames || body.aweme_names) : [],
        subject_keyword: String(body?.subjectKeyword || body?.subject_keyword || '').trim(),
        existing_task_policy: existingPolicy,
        skip_active_task: skipActive,
        raise_options: {
          adjust_material_switch: sw === 'ON' ? 'ON' : 'OFF',
          budget: raiseOpts?.budget !== undefined && raiseOpts?.budget !== '' ? Number(raiseOpts.budget) : undefined,
          hours: raiseOpts?.hours !== undefined && raiseOpts?.hours !== '' ? Number(raiseOpts.hours) : undefined,
          existing_task_policy: existingPolicy,
          stop_existing_tasks: stopExisting,
        },
        dispatch_mode: dispatchMode,
        selected_project_ids: Array.isArray(body?.projectIds || body?.selected_project_ids) ? (body.projectIds || body.selected_project_ids) : [],
        targets: Array.isArray(body?.targets) ? body.targets : undefined,
      }, null, 2), 'utf8');
      const r = await runPythonModule(
        ['-m', 'potential_raise.manual', '--action', isDispatch ? 'dispatch' : 'preview', '--payload-file', tmpFile],
        { ...opts, repoRoot },
      );
      if (r.parsed) {
        return { status: r.parsed.ok ? 200 : 400, body: r.parsed };
      }
      return {
        status: r.ok ? 200 : 500,
        body: r.ok ? { ok: true } : { ok: false, error: r.stderr || '手动起量处理失败' },
      };
    } finally {
      try { rmSync(tmpFile, { force: true }); } catch {}
    }
  }

  if (cleanPath === '/api/potential-raise/active/refresh') {
    if (activeRefreshInflight) {
      return { status: 409, body: { ok: false, error: '正在刷新起量中任务数据，请稍候' } };
    }
    const force = Boolean(body?.force);
    const nowMs = Date.now();
    const remSec = Math.ceil((15 * 1000 - (nowMs - lastActiveRefreshAtMs)) / 1000);
    if (!force && remSec > 0) {
      return { status: 429, body: { ok: false, error: `冷却中，请 ${remSec}s 后再试`, cooldownRemainingSec: remSec } };
    }
    activeRefreshInflight = true;
    lastActiveRefreshAtMs = nowMs;
    try {
      const cfg = loadPotentialRaiseConfig(repoRoot);
      const refreshArgs = ['-m', 'potential_raise.active_monitor', '--refresh'];
      if (mode === 'live' && cfg.endNotifyEnabled !== false) refreshArgs.push('--notify-ended');
      const r = await runPythonModule(
        refreshArgs,
        { ...opts, repoRoot, timeoutMs: opts.timeoutMs || 90000 },
      );
      if (r.parsed) {
        return { status: r.parsed.ok ? 200 : 500, body: r.parsed };
      }
      return {
        status: r.ok ? 200 : 500,
        body: r.ok ? { ok: true } : { ok: false, error: r.stderr || '刷新起量中数据失败' },
      };
    } finally {
      activeRefreshInflight = false;
    }
  }

  if (cleanPath === '/api/potential-raise/active/range') {
    const startDate = String(body?.startDate || body?.start_date || '').trim();
    const endDate = String(body?.endDate || body?.end_date || '').trim();
    const force = Boolean(body?.force);
    const dateRe = /^\d{4}-\d{2}-\d{2}$/;
    if (!dateRe.test(startDate) || !dateRe.test(endDate)) {
      return { status: 400, body: { ok: false, error: '日期格式须为 YYYY-MM-DD' } };
    }
    const sMs = Date.parse(`${startDate}T00:00:00Z`);
    const eMs = Date.parse(`${endDate}T00:00:00Z`);
    if (
      !Number.isFinite(sMs) || !Number.isFinite(eMs)
      || new Date(sMs).toISOString().slice(0, 10) !== startDate
      || new Date(eMs).toISOString().slice(0, 10) !== endDate
    ) {
      return { status: 400, body: { ok: false, error: '请输入有效的日历日期' } };
    }
    if (sMs > eMs) {
      return { status: 400, body: { ok: false, error: '开始日期不能晚于结束日期' } };
    }
    const spanDays = Math.floor((eMs - sMs) / 86400000) + 1;
    if (spanDays > 31) {
      return { status: 400, body: { ok: false, error: '单次查询跨度不能超过 31 天' } };
    }

    const nowMs = Date.now();
    const bjToday = new Date(nowMs + 8 * 3600 * 1000).toISOString().slice(0, 10);
    const rtDir = join(repoRoot, 'data', 'runtime', 'potential_raise');
    if (startDate === bjToday && endDate === bjToday && !force) {
      const todayRaw = readJsonSafe(join(rtDir, 'active_raise_cache.json'), null);
      if (todayRaw && typeof todayRaw === 'object' && String(todayRaw.date || '') === bjToday && Array.isArray(todayRaw.tasks)) {
        const tCost = Math.round(Number(todayRaw.today_total_cost || 0) * 100) / 100;
        const tGmv = Math.round(Number(todayRaw.today_total_gmv_24h || 0) * 100) / 100;
        const tRoi = Number(todayRaw.today_avg_roi_24h ?? (tCost > 0 ? Math.round((tGmv / tCost) * 100) / 100 : 0));
        return {
          status: 200,
          body: {
            ...todayRaw,
            ok: true,
            start_date: startDate,
            end_date: endDate,
            is_today: true,
            cache_hit: true,
            total_count: todayRaw.tasks.length,
            total_cost: tCost,
            total_gmv_24h: tGmv,
            avg_roi_24h: tRoi,
          },
        };
      }
    }

    if (!force) {
      const rangeCacheFile = join(rtDir, 'range_cache', `${startDate}_${endDate}.json`);
      const cached = readJsonSafe(rangeCacheFile, null);
      const baseTtlMs = endDate < bjToday ? 1800 * 1000 : 300 * 1000;
      const partialCache = Boolean(
        cached && typeof cached === 'object' && (
          cached.partial
          || Number(cached.failed_accounts || 0) > 0
          || Number(cached.rate_limited_accounts || 0) > 0
          || (Array.isArray(cached.warnings) && cached.warnings.some((w) => /(40100|40110|40130|频控|限流|区间任务报表异常)/.test(String(w || ''))))
        )
      );
      const ttlMs = partialCache ? Math.min(baseTtlMs, 60 * 1000) : baseTtlMs;
      const genMs = Date.parse(String(cached?.generated_at || ''));
      if (cached && cached.ok && Number.isFinite(genMs) && (nowMs - genMs) < ttlMs) {
        return { status: 200, body: { ...cached, partial: partialCache, cache_hit: true } };
      }
    }

    const args = ['-m', 'potential_raise.active_monitor', '--range', '--start-date', startDate, '--end-date', endDate];
    if (force) args.push('--force');
    const r = await runPythonModule(args, { ...opts, repoRoot, timeoutMs: opts.timeoutMs || 180000 });
    if (r.parsed) {
      return { status: r.parsed.ok ? 200 : 400, body: r.parsed };
    }
    return {
      status: r.ok ? 200 : (r.timedOut ? 504 : 500),
      body: r.ok ? { ok: true } : { ok: false, timed_out: Boolean(r.timedOut), error: (r.stderr || '').trim() || '查询区间起量数据失败' },
    };
  }

  if (cleanPath === '/api/potential-raise/active/test-tier') {
    const taskId = String(body?.taskId || body?.task_id || '').trim();
    if (!/^[A-Za-z0-9_-]{1,64}$/.test(taskId)) {
      return { status: 400, body: { ok: false, error: 'taskId 格式非法' } };
    }
    const enabled = Boolean(body?.enabled);
    setTaskTestTierOverride(taskId, enabled, repoRoot);
    return {
      status: 200,
      body: {
        ok: true,
        taskId,
        enabled,
        testTierTaskIds: [...collectTestTierTaskIds(repoRoot)],
      },
    };
  }

  if (cleanPath === '/api/potential-raise/active/stop') {
    const projectId = String(body?.projectId || body?.project_id || '').trim();
    const taskId = String(body?.taskId || body?.task_id || '').trim();
    if (!/^\d+$/.test(projectId)) {
      return { status: 400, body: { ok: false, error: 'projectId 必须为非空纯数字' } };
    }
    if (mode !== 'live' || body?.confirmed !== true) {
      return { status: 403, body: { ok: false, error: '当前处于只读/shadow 模式或未确认，禁止关停起量任务' } };
    }
    const cfg = loadPotentialRaiseConfig(repoRoot);
    const args = ['-m', 'potential_raise.active_monitor', '--stop', '--project-id', projectId];
    if (taskId) args.push('--task-id', taskId);
    if (mode === 'live' && cfg.endNotifyEnabled !== false) args.push('--notify-ended');
    const r = await runPythonModule(args, { ...opts, repoRoot, timeoutMs: opts.timeoutMs || 45000 });
    if (r.parsed) {
      return { status: r.parsed.ok ? 200 : 400, body: r.parsed };
    }
    return {
      status: r.ok ? 200 : 500,
      body: r.ok ? { ok: true, project_id: projectId } : { ok: false, error: r.stderr || '关停起量任务失败' },
    };
  }

  if (cleanPath === '/api/potential-raise/archive/finalize') {
    const finMode = String(body?.mode || 'finalize').trim().toLowerCase();
    const args = ['-m', 'potential_raise.archive'];
    if (finMode === 'backfill') {
      const days = Math.min(Math.max(1, Number(body?.days || 7) || 7), 31);
      args.push('--backfill-days', String(days));
    } else {
      args.push('--finalize');
    }
    const r = await runPythonModule(args, { ...opts, repoRoot, timeoutMs: opts.timeoutMs || 120000 });
    if (r.parsed) {
      return { status: r.parsed.ok ? 200 : 500, body: r.parsed };
    }
    return {
      status: r.ok ? 200 : 500,
      body: r.ok ? { ok: true } : { ok: false, error: r.stderr || '执行归档回刷失败' },
    };
  }

  if (cleanPath === '/api/potential-raise/bitable/sync') {
    const act = String(body?.action || 'sync').trim().toLowerCase();
    const dryRun = body?.dryRun === true;
    if (!dryRun && (mode !== 'live' || body?.confirmed !== true)) {
      return { status: 403, body: { ok: false, error: '当前处于只读/shadow 模式或未确认，禁止写入飞书多维表格' } };
    }
    const args = ['-m', 'potential_raise.bitable_sync'];
    if (act === 'init') {
      args.push('--init-base');
      if (body?.name) args.push('--name', String(body.name).slice(0, 60));
      if (body?.identity === 'bot' || body?.identity === 'user') args.push('--identity', body.identity);
    } else {
      const days = Math.min(Math.max(1, Number(body?.days || 30) || 30), 90);
      args.push('--sync', '--days', String(days));
      if (body?.onlyFinalized) args.push('--only-finalized');
      if (body?.forceAll) args.push('--force-all');
      if (dryRun) args.push('--dry-run');
    }
    const r = await runPythonModule(args, { ...opts, repoRoot, timeoutMs: opts.timeoutMs || 90000 });
    if (r.parsed) {
      return { status: r.parsed.ok ? 200 : 400, body: r.parsed };
    }
    return {
      status: r.ok ? 200 : 500,
      body: r.ok ? { ok: true } : { ok: false, error: r.stderr || '飞书多维表格同步失败' },
    };
  }

  return { status: 404, body: { ok: false, error: `未知接口: ${path}` } };
}
