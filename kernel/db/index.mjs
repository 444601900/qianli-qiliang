import { DatabaseSync } from 'node:sqlite';
import { mkdirSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { SCHEMA_SQL } from './schema.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
export const DEFAULT_DB_PATH = process.env.DRAMA_OS_DB_PATH
  || join(HERE, '..', '..', 'data', 'drama-os.sqlite');

export function nowIso() {
  return new Date().toISOString();
}

/**
 * 仅建库初始化时执行一次 PRAGMA journal_mode=WAL（红线 2）。
 * 首句固定 PRAGMA busy_timeout=5000，杜绝多进程并发切 WAL 触发 database is locked。
 */
function ensureRaiseArchiveColumns(db) {
  try {
    const cols = new Set(db.prepare('PRAGMA table_info(raise_task_archive)').all().map((c) => String(c.name || '')));
    if (cols.size > 0) {
      if (!cols.has('report_date')) {
        db.exec("ALTER TABLE raise_task_archive ADD COLUMN report_date TEXT NOT NULL DEFAULT '';");
      }
      if (!cols.has('verify_state')) {
        db.exec("ALTER TABLE raise_task_archive ADD COLUMN verify_state TEXT NOT NULL DEFAULT 'verified';");
      }
    }
  } catch {}
}

export function initDatabase(dbPath = DEFAULT_DB_PATH) {
  mkdirSync(dirname(dbPath), { recursive: true });
  const db = new DatabaseSync(dbPath);
  db.exec('PRAGMA busy_timeout = 5000;');
  const [{ journal_mode: mode }] = db.prepare('PRAGMA journal_mode = WAL;').all();
  db.exec('PRAGMA synchronous = NORMAL;');
  db.exec('PRAGMA foreign_keys = ON;');
  db.exec(SCHEMA_SQL);
  ensureRaiseArchiveColumns(db);
  return { db, journalMode: String(mode || '').toLowerCase(), dbPath };
}

/**
 * 单写者连接（仅 :8890 核心底座进程持有）。
 * 不重复执行 PRAGMA journal_mode=WAL，首句固定 busy_timeout=5000。
 */
export function openWriter(dbPath = DEFAULT_DB_PATH) {
  const db = new DatabaseSync(dbPath);
  db.exec('PRAGMA busy_timeout = 5000;');
  db.exec('PRAGMA synchronous = NORMAL;');
  db.exec('PRAGMA foreign_keys = ON;');
  ensureRaiseArchiveColumns(db);
  return db;
}

/**
 * 业务只读直连（多进程并发安全，首句 busy_timeout=5000，且启用 query_only=ON 防止误写）。
 */
export function openReader(dbPath = DEFAULT_DB_PATH) {
  const db = new DatabaseSync(dbPath);
  db.exec('PRAGMA busy_timeout = 5000;');
  db.exec('PRAGMA query_only = ON;');
  return db;
}

/**
 * 分支线幂等键构造器（红线 5：严禁全局按「剧名+日期」一刀切）。
 *
 * - test:    test:<day>:<drama>:<uploader>:<merge_key>
 *            若 uploader 为「全部」或含顿号/斜杠，则不跨群合并，merge_key 强制带来源群/消息号避免误合并。
 * - regular: regular:<day>:<drama>:<batch_sig>
 *            允许同剧同天因新素材批次（batch_sig 不同）建多单。
 * - roi3:    roi3:<day>:<tag_name>
 */
export function buildIdemKey(line, params = {}) {
  const clean = (v) => String(v ?? '').trim().replace(/\s+/g, ' ');
  const day = clean(params.day);
  if (!day) throw new Error('buildIdemKey 缺少 day');

  if (line === 'test') {
    const drama = clean(params.drama);
    const uploader = clean(params.uploader);
    if (!drama || !uploader) throw new Error('测试线幂等键缺少 drama 或 uploader');
    const nonMergeable = uploader === '全部' || /[、/]/.test(uploader);
    const mergeKey = nonMergeable
      ? clean(params.sourceKey || params.mergeKey || `${params.source || 'src'}:${params.msgId || Date.now()}`)
      : clean(params.mergeKey || 'lunch-sucai-merged');
    return `test:${day}:${drama}:${uploader}:${mergeKey}`;
  }

  if (line === 'regular') {
    const drama = clean(params.drama);
    const batchSig = clean(params.batchSig);
    const billingMode = clean(params.billingMode).toLowerCase();
    if (!drama || !batchSig) throw new Error('常规线幂等键缺少 drama 或 batchSig（必须区分素材批次）');
    return billingMode === 'iap'
      ? `regular:${day}:${drama}:iap:${batchSig}`
      : `regular:${day}:${drama}:${batchSig}`;
  }

  if (line === 'roi3') {
    const tagName = clean(params.tagName);
    if (!tagName) throw new Error('全域线幂等键缺少 tagName');
    return `roi3:${day}:${tagName}`;
  }

  const customKey = clean(params.key);
  if (!customKey) throw new Error(`未知支线 ${line} 缺少 key`);
  return `${clean(line)}:${day}:${customKey}`;
}

export function enqueueJob(db, { line, idemKey, dramaName, mode = 'dry_run', payload = {} }) {
  const ts = nowIso();
  const insert = db.prepare(`
    INSERT INTO jobs (line, idem_key, drama_name, mode, status, payload_json, created_at, updated_at)
    VALUES (?, ?, ?, ?, 'queued', ?, ?, ?)
    ON CONFLICT(idem_key) DO NOTHING
  `);
  const info = insert.run(line, idemKey, dramaName, mode, JSON.stringify(payload), ts, ts);
  const row = db.prepare('SELECT * FROM jobs WHERE idem_key = ?').get(idemKey);
  return { created: info.changes > 0, job: row };
}

export function updateJobStatus(db, id, { status, result = null, errorText = null }) {
  const ts = nowIso();
  db.prepare(`
    UPDATE jobs SET status = ?, result_json = ?, error_text = ?, updated_at = ?
    WHERE id = ?
  `).run(status, result == null ? null : JSON.stringify(result), errorText, ts, id);
  return db.prepare('SELECT * FROM jobs WHERE id = ?').get(id);
}

export function recordRun(db, { jobId = null, line, mode, status, startedAt = nowIso(), finishedAt = null, summary = null, errorText = null }) {
  const info = db.prepare(`
    INSERT INTO runs (job_id, line, mode, status, started_at, finished_at, summary_json, error_text)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
  `).run(jobId, line, mode, status, startedAt, finishedAt, summary == null ? null : JSON.stringify(summary), errorText);
  return db.prepare('SELECT * FROM runs WHERE id = ?').get(info.lastInsertRowid);
}

export function appendEvent(db, { topic, source, payload = {} }) {
  const ts = nowIso();
  const info = db.prepare(`
    INSERT INTO events (topic, source, payload_json, created_at)
    VALUES (?, ?, ?, ?)
  `).run(topic, source, JSON.stringify(payload), ts);
  return db.prepare('SELECT * FROM events WHERE id = ?').get(info.lastInsertRowid);
}

export function recordNotification(db, {
  idemKey,
  chatId,
  msgType,
  status,
  degraded = false,
  messageId = null,
  payload = {},
  errorText = null,
}) {
  const ts = nowIso();
  const existing = db.prepare('SELECT * FROM notifications WHERE idem_key = ?').get(idemKey);
  if (existing) {
    if (existing.status === 'sent' || existing.status === 'dry_run') {
      return { duplicate: true, record: existing };
    }
    db.prepare(`
      UPDATE notifications
      SET status = ?, degraded = ?, message_id = ?, error_text = ?, updated_at = ?
      WHERE idem_key = ?
    `).run(status, degraded ? 1 : 0, messageId, errorText, ts, idemKey);
    return { duplicate: false, record: db.prepare('SELECT * FROM notifications WHERE idem_key = ?').get(idemKey) };
  }
  db.prepare(`
    INSERT INTO notifications (idem_key, chat_id, msg_type, status, degraded, message_id, payload_json, error_text, created_at, updated_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
  `).run(idemKey, chatId, msgType, status, degraded ? 1 : 0, messageId, JSON.stringify(payload), errorText, ts, ts);
  return { duplicate: false, record: db.prepare('SELECT * FROM notifications WHERE idem_key = ?').get(idemKey) };
}

export function getNotificationByIdemKey(db, idemKey) {
  return db.prepare('SELECT * FROM notifications WHERE idem_key = ?').get(idemKey) || null;
}

export function setConfigKv(db, key, value) {
  const ts = nowIso();
  db.prepare(`
    INSERT INTO config_kv (key, value_json, updated_at)
    VALUES (?, ?, ?)
    ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
  `).run(key, JSON.stringify(value), ts);
  return { key, value, updatedAt: ts };
}

export function getConfigKv(db, key) {
  const row = db.prepare('SELECT * FROM config_kv WHERE key = ?').get(key);
  if (!row) return null;
  return { key: row.key, value: JSON.parse(row.value_json), updatedAt: row.updated_at };
}

export function listEvents(db, { topic = null, afterId = 0, limit = 100 } = {}) {
  const cap = Math.min(Math.max(1, Number(limit) || 100), 500);
  const after = Math.max(0, Number(afterId) || 0);
  const rows = topic
    ? db.prepare('SELECT * FROM events WHERE topic = ? AND id > ? ORDER BY id ASC LIMIT ?').all(topic, after, cap)
    : db.prepare('SELECT * FROM events WHERE id > ? ORDER BY id ASC LIMIT ?').all(after, cap);
  return rows.map((r) => ({
    ...r,
    payload: JSON.parse(r.payload_json || '{}'),
  }));
}

export function listRuns(db, { line = null, limit = 100 } = {}) {
  const cap = Math.min(Math.max(1, Number(limit) || 100), 500);
  const rows = line
    ? db.prepare('SELECT * FROM runs WHERE line = ? ORDER BY id DESC LIMIT ?').all(line, cap)
    : db.prepare('SELECT * FROM runs ORDER BY id DESC LIMIT ?').all(cap);
  return rows.map((r) => ({
    ...r,
    summary: r.summary_json ? JSON.parse(r.summary_json) : null,
  }));
}

export function upsertErrbusEvent(db, { namespace = 'shadow', event }) {
  if (!event || !event.key) throw new Error('upsertErrbusEvent 缺少 event.key');
  const ts = nowIso();
  db.prepare(`
    INSERT INTO errbus_events (
      namespace, event_key, source, code, sig, subject, stream, status,
      first_at, last_at, count, drama_total, recovered_dramas, payload_json, updated_at
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(namespace, event_key) DO UPDATE SET
      source = excluded.source,
      code = excluded.code,
      sig = excluded.sig,
      subject = excluded.subject,
      stream = excluded.stream,
      status = excluded.status,
      first_at = excluded.first_at,
      last_at = excluded.last_at,
      count = excluded.count,
      drama_total = excluded.drama_total,
      recovered_dramas = excluded.recovered_dramas,
      payload_json = excluded.payload_json,
      updated_at = excluded.updated_at
  `).run(
    String(namespace || 'shadow'),
    String(event.key),
    String(event.source || '-'),
    String(event.code || 'E-UNKNOWN'),
    String(event.sig || ''),
    String(event.subject || '-'),
    String(event.stream || '故障流'),
    String(event.status || 'open'),
    String(event.firstAt || ''),
    String(event.lastAt || ''),
    Number(event.count || 0),
    Number(event.dramaTotal || 0),
    Number(event.recoveredDramas || 0),
    JSON.stringify(event),
    ts,
  );
  return db.prepare('SELECT * FROM errbus_events WHERE namespace = ? AND event_key = ?')
    .get(String(namespace || 'shadow'), String(event.key));
}

export function listErrbusEvents(db, { namespace = 'shadow', status = null, limit = 500 } = {}) {
  const cap = Math.min(Math.max(1, Number(limit) || 500), 2000);
  const rows = status
    ? db.prepare('SELECT * FROM errbus_events WHERE namespace = ? AND status = ? ORDER BY last_at DESC LIMIT ?').all(namespace, status, cap)
    : db.prepare('SELECT * FROM errbus_events WHERE namespace = ? ORDER BY last_at DESC LIMIT ?').all(namespace, cap);
  return rows.map((r) => ({
    ...r,
    event: JSON.parse(r.payload_json || '{}'),
  }));
}

export function recordShadowDiff(db, {
  line,
  windowStart = '',
  windowEnd = '',
  matched = 0,
  matchRate = 0,
  totalLegacy = 0,
  totalShadow = 0,
  diffCount = 0,
  report = {},
}) {
  if (!line) throw new Error('recordShadowDiff 缺少 line');
  const ts = nowIso();
  const info = db.prepare(`
    INSERT INTO shadow_diffs (
      line, window_start, window_end, matched, match_rate,
      total_legacy, total_shadow, diff_count, report_json, created_at
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
  `).run(
    String(line),
    String(windowStart || ''),
    String(windowEnd || ''),
    Number(matched || 0),
    Number(matchRate || 0),
    Number(totalLegacy || 0),
    Number(totalShadow || 0),
    Number(diffCount || 0),
    JSON.stringify(report),
    ts,
  );
  return db.prepare('SELECT * FROM shadow_diffs WHERE id = ?').get(info.lastInsertRowid);
}

export function listShadowDiffs(db, { line = null, limit = 50 } = {}) {
  const cap = Math.min(Math.max(1, Number(limit) || 50), 200);
  const rows = line
    ? db.prepare('SELECT * FROM shadow_diffs WHERE line = ? ORDER BY id DESC LIMIT ?').all(line, cap)
    : db.prepare('SELECT * FROM shadow_diffs ORDER BY id DESC LIMIT ?').all(cap);
  return rows.map((r) => ({
    ...r,
    report: JSON.parse(r.report_json || '{}'),
  }));
}

function buildRaiseTierKey(adjustSwitch, raiseBudget, adjustDuration) {
  const sw = String(adjustSwitch || 'OFF').trim().toUpperCase();
  const b = Number(raiseBudget || 0);
  const h = Number(adjustDuration || 0);
  if (b <= 0) return 'unknown';
  const bStr = Number.isInteger(b) ? String(b) : String(Math.round(b));
  const hStr = h > 0 ? (Number.isInteger(h) ? `${h}h` : `${Number(h.toFixed(1))}h`) : '0h';
  return sw === 'ON' ? `explore_${bStr}_${hStr}` : `regular_${bStr}_${hStr}`;
}

function formatRaiseTierLabel(tierKey, adjustSwitch = '', raiseBudget = 0, adjustDuration = 0) {
  const k = String(tierKey || '').trim();
  const m = /^(explore|regular)_(\d+(?:\.\d+)?)_(\d+(?:\.\d+)?)h$/.exec(k);
  if (m) {
    const mode = m[1] === 'explore' ? '探索' : '常规';
    return `${mode} ¥${Number(m[2]).toLocaleString('en-US')}/${m[3]}h`;
  }
  const b = Number(raiseBudget || 0);
  if (b > 0) {
    const mode = String(adjustSwitch || '').toUpperCase() === 'ON' ? '探索' : '常规';
    const h = Number(adjustDuration || 0);
    return `${mode} ¥${Math.round(b).toLocaleString('en-US')}/${h > 0 ? h : '?'}h`;
  }
  return '未知档位';
}

function bjDateText(offsetDays = 0) {
  const d = new Date(Date.now() + 8 * 3600 * 1000 + Number(offsetDays || 0) * 86400 * 1000);
  return d.toISOString().slice(0, 10);
}

function toCents(val) {
  return Math.round((Number(val || 0) || 0) * 100);
}

export function resolveArchiveDateRange({ startDate = '', endDate = '', days = 0 } = {}) {
  let effStart = String(startDate || '').trim();
  let effEnd = String(endDate || '').trim();
  const nDays = Number(days || 0);
  if (!effStart && !effEnd && nDays > 0) {
    const spanDays = Math.min(Math.max(1, Math.floor(nDays)), 365);
    effEnd = bjDateText(0);
    effStart = bjDateText(-(spanDays - 1));
  } else if (effStart && !effEnd && nDays > 0) {
    effEnd = bjDateText(0);
  } else if (!effStart && effEnd && nDays > 0) {
    const spanDays = Math.min(Math.max(1, Math.floor(nDays)), 365);
    effStart = bjDateText(-(spanDays - 1));
  }
  return { startDate: effStart, endDate: effEnd };
}

export function upsertRaiseTaskArchive(db, tasks = []) {
  const list = Array.isArray(tasks) ? tasks : [];
  if (!list.length) return { upserted: 0, created: 0, updated: 0 };
  const ts = nowIso();
  const existStmt = db.prepare('SELECT task_id, finalize_state FROM raise_task_archive WHERE task_id = ?');
  const upsertStmt = db.prepare(`
    INSERT INTO raise_task_archive (
      task_id, project_id, project_name, drama_name, aweme_name,
      advertiser_id, advertiser_name, company, task_date, start_time,
      plan_end_time, real_end_time, status, status_label, end_reasons_json,
      adjust_switch, raise_budget, adjust_duration, tier_key, source,
      trigger_channel, entry_proj_cost, entry_proj_gmv, entry_proj_roi,
      stat_cost, billing_gmv_24h, roi_24h, show_cnt, click_cnt, ctr,
      budget_progress_pct, materials_json, finalize_state, finalized_at,
      report_date, verify_state,
      bitable_record_id, bitable_synced_at, created_at, updated_at
    ) VALUES (
      ?, ?, ?, ?, ?,
      ?, ?, ?, ?, ?,
      ?, ?, ?, ?, ?,
      ?, ?, ?, ?, ?,
      ?, ?, ?, ?,
      ?, ?, ?, ?, ?, ?,
      ?, ?, ?, ?,
      ?, ?,
      ?, ?, ?, ?
    )
    ON CONFLICT(task_id) DO UPDATE SET
      project_id = CASE WHEN excluded.project_id != '' THEN excluded.project_id ELSE raise_task_archive.project_id END,
      project_name = CASE WHEN excluded.project_name != '' AND excluded.project_name != excluded.project_id THEN excluded.project_name ELSE raise_task_archive.project_name END,
      drama_name = CASE WHEN excluded.drama_name != '' AND excluded.drama_name != '未知剧目' THEN excluded.drama_name ELSE raise_task_archive.drama_name END,
      aweme_name = CASE WHEN excluded.aweme_name != '' THEN excluded.aweme_name ELSE raise_task_archive.aweme_name END,
      advertiser_id = CASE WHEN excluded.advertiser_id != '' THEN excluded.advertiser_id ELSE raise_task_archive.advertiser_id END,
      advertiser_name = CASE WHEN excluded.advertiser_name != '' AND excluded.advertiser_name != excluded.advertiser_id THEN excluded.advertiser_name ELSE raise_task_archive.advertiser_name END,
      company = CASE WHEN excluded.company != '' THEN excluded.company ELSE raise_task_archive.company END,
      task_date = CASE
        WHEN raise_task_archive.finalize_state = 'finalized' AND raise_task_archive.verify_state = 'verified' AND excluded.finalize_state != 'finalized' THEN raise_task_archive.task_date
        WHEN raise_task_archive.start_time != '' AND excluded.start_time = '' THEN raise_task_archive.task_date
        WHEN excluded.task_date != '' THEN excluded.task_date
        ELSE raise_task_archive.task_date
      END,
      start_time = CASE WHEN excluded.start_time != '' THEN excluded.start_time ELSE raise_task_archive.start_time END,
      plan_end_time = CASE WHEN excluded.plan_end_time != '' THEN excluded.plan_end_time ELSE raise_task_archive.plan_end_time END,
      real_end_time = CASE WHEN excluded.real_end_time != '' THEN excluded.real_end_time ELSE raise_task_archive.real_end_time END,
      status = CASE WHEN excluded.status != '' THEN excluded.status ELSE raise_task_archive.status END,
      status_label = CASE WHEN excluded.status_label != '' THEN excluded.status_label ELSE raise_task_archive.status_label END,
      end_reasons_json = CASE WHEN excluded.end_reasons_json != '[]' THEN excluded.end_reasons_json ELSE raise_task_archive.end_reasons_json END,
      adjust_switch = CASE WHEN excluded.raise_budget > 0 THEN excluded.adjust_switch ELSE raise_task_archive.adjust_switch END,
      raise_budget = CASE WHEN excluded.raise_budget > 0 THEN excluded.raise_budget ELSE raise_task_archive.raise_budget END,
      adjust_duration = CASE WHEN excluded.raise_budget > 0 AND excluded.adjust_duration > 0 THEN excluded.adjust_duration ELSE raise_task_archive.adjust_duration END,
      tier_key = CASE WHEN excluded.raise_budget > 0 THEN excluded.tier_key ELSE raise_task_archive.tier_key END,
      source = CASE WHEN excluded.source != '' AND excluded.source != 'report' THEN excluded.source WHEN raise_task_archive.source = '' THEN excluded.source ELSE raise_task_archive.source END,
      trigger_channel = CASE WHEN excluded.trigger_channel != '' THEN excluded.trigger_channel ELSE raise_task_archive.trigger_channel END,
      entry_proj_cost = CASE WHEN raise_task_archive.entry_proj_cost <= 0 AND excluded.entry_proj_cost > 0 THEN excluded.entry_proj_cost ELSE raise_task_archive.entry_proj_cost END,
      entry_proj_gmv = CASE WHEN raise_task_archive.entry_proj_gmv <= 0 AND excluded.entry_proj_gmv > 0 THEN excluded.entry_proj_gmv ELSE raise_task_archive.entry_proj_gmv END,
      entry_proj_roi = CASE WHEN raise_task_archive.entry_proj_roi <= 0 AND excluded.entry_proj_roi > 0 THEN excluded.entry_proj_roi ELSE raise_task_archive.entry_proj_roi END,
      stat_cost = CASE
        WHEN raise_task_archive.finalize_state = 'finalized' AND raise_task_archive.verify_state = 'verified' AND excluded.finalize_state != 'finalized' THEN raise_task_archive.stat_cost
        ELSE excluded.stat_cost
      END,
      billing_gmv_24h = CASE
        WHEN raise_task_archive.finalize_state = 'finalized' AND raise_task_archive.verify_state = 'verified' AND excluded.finalize_state != 'finalized' THEN raise_task_archive.billing_gmv_24h
        ELSE excluded.billing_gmv_24h
      END,
      roi_24h = CASE
        WHEN raise_task_archive.finalize_state = 'finalized' AND raise_task_archive.verify_state = 'verified' AND excluded.finalize_state != 'finalized' THEN raise_task_archive.roi_24h
        ELSE excluded.roi_24h
      END,
      show_cnt = CASE
        WHEN raise_task_archive.finalize_state = 'finalized' AND raise_task_archive.verify_state = 'verified' AND excluded.finalize_state != 'finalized' THEN raise_task_archive.show_cnt
        ELSE excluded.show_cnt
      END,
      click_cnt = CASE
        WHEN raise_task_archive.finalize_state = 'finalized' AND raise_task_archive.verify_state = 'verified' AND excluded.finalize_state != 'finalized' THEN raise_task_archive.click_cnt
        ELSE excluded.click_cnt
      END,
      ctr = CASE
        WHEN raise_task_archive.finalize_state = 'finalized' AND raise_task_archive.verify_state = 'verified' AND excluded.finalize_state != 'finalized' THEN raise_task_archive.ctr
        ELSE excluded.ctr
      END,
      budget_progress_pct = CASE
        WHEN raise_task_archive.finalize_state = 'finalized' AND raise_task_archive.verify_state = 'verified' AND excluded.finalize_state != 'finalized' THEN raise_task_archive.budget_progress_pct
        WHEN excluded.raise_budget > 0 THEN excluded.budget_progress_pct
        WHEN raise_task_archive.raise_budget > 0 THEN ROUND(MIN(100.0, (excluded.stat_cost * 100.0) / raise_task_archive.raise_budget), 1)
        ELSE excluded.budget_progress_pct
      END,
      materials_json = CASE WHEN excluded.materials_json != '[]' THEN excluded.materials_json ELSE raise_task_archive.materials_json END,
      report_date = CASE
        WHEN raise_task_archive.finalize_state = 'finalized' AND raise_task_archive.verify_state = 'verified' AND excluded.finalize_state != 'finalized' THEN raise_task_archive.report_date
        WHEN excluded.report_date != '' THEN excluded.report_date
        ELSE raise_task_archive.report_date
      END,
      verify_state = CASE
        WHEN raise_task_archive.verify_state = 'verified' OR excluded.verify_state = 'verified' THEN 'verified'
        ELSE 'unverified'
      END,
      finalize_state = CASE
        WHEN raise_task_archive.finalize_state = 'finalized' AND raise_task_archive.verify_state = 'verified' AND excluded.finalize_state != 'finalized' THEN 'finalized'
        WHEN excluded.verify_state = 'unverified' AND raise_task_archive.verify_state != 'verified' AND excluded.finalize_state = 'finalized' THEN 'ended_wait_24h'
        ELSE excluded.finalize_state
      END,
      finalized_at = CASE
        WHEN excluded.finalized_at != '' AND (excluded.verify_state = 'verified' OR raise_task_archive.verify_state = 'verified') THEN excluded.finalized_at
        ELSE raise_task_archive.finalized_at
      END,
      bitable_record_id = CASE
        WHEN excluded.bitable_record_id != '' THEN excluded.bitable_record_id
        ELSE raise_task_archive.bitable_record_id
      END,
      bitable_synced_at = CASE
        WHEN excluded.bitable_synced_at != '' THEN excluded.bitable_synced_at
        ELSE raise_task_archive.bitable_synced_at
      END,
      updated_at = excluded.updated_at
  `);

  let created = 0;
  let updated = 0;
  db.exec('BEGIN');
  try {
    for (const raw of list) {
      if (!raw || typeof raw !== 'object') continue;
      const tid = String(raw.task_id || raw.taskId || raw.schedule_id || '').trim();
      const pid = String(raw.project_id || raw.projectId || '').trim();
      if (!tid || !pid) continue;

      const existed = existStmt.get(tid);
      const swRaw = String(raw.adjust_switch || raw.adjust_material_switch || raw.adjustMaterialSwitch || 'OFF').trim().toUpperCase();
      const sw = swRaw === 'ON' ? 'ON' : 'OFF';
      const budget = Number(raw.raise_budget ?? raw.raiseBudget ?? 0) || 0;
      const duration = Number(raw.adjust_duration ?? raw.adjustDuration ?? 0) || 0;
      const tierKey = String(raw.tier_key || raw.tierKey || '').trim() || buildRaiseTierKey(sw, budget, duration);

      const startTime = String(raw.start_time || raw.startTime || '').trim();
      const reportDate = String(raw.report_date || raw.reportDate || (startTime ? startTime.slice(0, 10) : '')).trim();
      const taskDate = String(raw.task_date || raw.taskDate || raw.date || (startTime ? startTime.slice(0, 10) : '') || reportDate || bjDateText(0)).trim();
      const statCost = Math.round((Number(raw.stat_cost ?? raw.statCost ?? 0) || 0) * 100) / 100;
      const gmv24 = Math.round((Number(raw.billing_gmv_24h ?? raw.billingGmv24h ?? 0) || 0) * 100) / 100;
      const roi24 = raw.roi_24h !== undefined && raw.roi_24h !== null
        ? Math.round((Number(raw.roi_24h) || 0) * 100) / 100
        : (statCost > 0 ? Math.round((gmv24 / statCost) * 100) / 100 : 0);
      const progressPct = raw.budget_progress_pct !== undefined && raw.budget_progress_pct !== null
        ? Math.round((Number(raw.budget_progress_pct) || 0) * 10) / 10
        : (budget > 0 ? Math.round(Math.min(100, (statCost / budget) * 100) * 10) / 10 : 0);

      const sourceStr = String(raw.source || '').trim();
      const rawVs = String(raw.verify_state || raw.verifyState || '').trim().toLowerCase();
      const verifyState = (rawVs === 'verified' || rawVs === 'unverified')
        ? rawVs
        : ((sourceStr === 'report' || (!startTime && budget <= 0 && tierKey === 'unknown')) ? 'unverified' : 'verified');

      let finState = String(raw.finalize_state || raw.finalizeState || '').trim();
      if (!finState) {
        finState = raw.is_active ? 'running' : 'ended_wait_24h';
      }
      if (!['running', 'ended_wait_24h', 'finalized'].includes(finState)) {
        finState = 'ended_wait_24h';
      }
      if (verifyState === 'unverified' && finState === 'finalized') {
        finState = 'ended_wait_24h';
      }

      const endReasons = Array.isArray(raw.end_reasons) ? raw.end_reasons : (Array.isArray(raw.endReasons) ? raw.endReasons : []);
      const mats = Array.isArray(raw.materials) ? raw.materials.slice(0, 25) : [];

      upsertStmt.run(
        tid,
        pid,
        String(raw.project_name || raw.projectName || pid),
        String(raw.drama_name || raw.dramaName || '未知剧目'),
        String(raw.aweme_name || raw.awemeName || ''),
        String(raw.advertiser_id || raw.advertiserId || ''),
        String(raw.advertiser_name || raw.advertiserName || ''),
        String(raw.company || ''),
        taskDate,
        startTime,
        String(raw.plan_end_time || raw.planEndTime || '').trim(),
        String(raw.real_end_time || raw.realEndTime || '').trim(),
        String(raw.status || ''),
        String(raw.status_label || raw.statusLabel || ''),
        JSON.stringify(endReasons),
        sw,
        budget,
        duration,
        tierKey,
        sourceStr,
        String(raw.trigger_channel || raw.triggerChannel || ''),
        Math.round((Number(raw.entry_proj_cost ?? raw.project_cost_today ?? 0) || 0) * 100) / 100,
        Math.round((Number(raw.entry_proj_gmv ?? raw.project_gmv_today ?? 0) || 0) * 100) / 100,
        Math.round((Number(raw.entry_proj_roi ?? raw.project_roi_today ?? 0) || 0) * 100) / 100,
        statCost,
        gmv24,
        roi24,
        Math.round(Number(raw.show_cnt ?? raw.showCnt ?? 0) || 0),
        Math.round(Number(raw.click_cnt ?? raw.clickCnt ?? 0) || 0),
        Math.round((Number(raw.ctr ?? 0) || 0) * 10000) / 10000,
        progressPct,
        JSON.stringify(mats),
        finState,
        finState === 'finalized' ? String(raw.finalized_at || raw.finalizedAt || '') : '',
        reportDate,
        verifyState,
        String(raw.bitable_record_id || raw.bitableRecordId || ''),
        String(raw.bitable_synced_at || raw.bitableSyncedAt || ''),
        ts,
        ts,
      );
      if (existed) updated++;
      else created++;
    }
    db.exec('COMMIT');
  } catch (err) {
    try { db.exec('ROLLBACK'); } catch {}
    throw err;
  }
  return { upserted: created + updated, created, updated };
}

function hydrateRaiseArchiveRow(r) {
  let endReasons = [];
  let materials = [];
  try { endReasons = JSON.parse(r.end_reasons_json || '[]'); } catch {}
  try { materials = JSON.parse(r.materials_json || '[]'); } catch {}
  return {
    ...r,
    tier_label: formatRaiseTierLabel(r.tier_key, r.adjust_switch, r.raise_budget, r.adjust_duration),
    end_reasons: Array.isArray(endReasons) ? endReasons : [],
    materials: Array.isArray(materials) ? materials : [],
  };
}

function buildArchiveWhere({
  startDate = '',
  endDate = '',
  days = 0,
  drama = '',
  aweme = '',
  switchMode = '',
  finalizeState = '',
  verifyState = '',
  query = '',
} = {}) {
  const range = resolveArchiveDateRange({ startDate, endDate, days });
  const where = [];
  const params = [];
  if (range.startDate) { where.push('task_date >= ?'); params.push(range.startDate); }
  if (range.endDate) { where.push('task_date <= ?'); params.push(range.endDate); }
  if (drama) { where.push('drama_name LIKE ?'); params.push(`%${String(drama).trim()}%`); }
  if (aweme) { where.push('aweme_name LIKE ?'); params.push(`%${String(aweme).trim()}%`); }
  if (switchMode === 'ON' || switchMode === 'OFF') { where.push('adjust_switch = ?'); params.push(switchMode); }
  if (finalizeState) { where.push('finalize_state = ?'); params.push(String(finalizeState)); }
  if (verifyState === 'verified' || verifyState === 'unverified') { where.push("COALESCE(verify_state, 'verified') = ?"); params.push(verifyState); }
  const qStr = String(query || '').trim();
  if (qStr) {
    const like = `%${qStr}%`;
    where.push('(drama_name LIKE ? OR aweme_name LIKE ? OR project_name LIKE ? OR project_id LIKE ? OR task_id LIKE ? OR tier_key LIKE ?)');
    params.push(like, like, like, like, like, like);
  }
  return { where, params, startDate: range.startDate, endDate: range.endDate };
}

export function listRaiseTaskArchive(db, {
  startDate = '',
  endDate = '',
  days = 0,
  drama = '',
  aweme = '',
  switchMode = '',
  finalizeState = '',
  verifyState = '',
  query = '',
  limit = 500,
  offset = 0,
} = {}) {
  const cap = Math.min(Math.max(1, Number(limit) || 500), 2000);
  const off = Math.max(0, Math.floor(Number(offset || 0) || 0));
  const { where, params } = buildArchiveWhere({ startDate, endDate, days, drama, aweme, switchMode, finalizeState, verifyState, query });
  const sql = `SELECT * FROM raise_task_archive${where.length ? ` WHERE ${where.join(' AND ')}` : ''} ORDER BY task_date DESC, stat_cost DESC, updated_at DESC, task_id DESC LIMIT ?${off > 0 ? ' OFFSET ?' : ''}`;
  params.push(cap);
  if (off > 0) params.push(off);
  return db.prepare(sql).all(...params).map(hydrateRaiseArchiveRow);
}

export function queryRaiseTaskArchivePage(db, opts = {}) {
  const {
    startDate = '',
    endDate = '',
    days = 0,
    drama = '',
    aweme = '',
    switchMode = '',
    finalizeState = '',
    verifyState = '',
    query = '',
    limit = 300,
    offset = 0,
  } = opts || {};
  const cap = Math.min(Math.max(1, Number(limit) || 300), 2000);
  const off = Math.max(0, Math.floor(Number(offset || 0) || 0));
  const built = buildArchiveWhere({ startDate, endDate, days, drama, aweme, switchMode, finalizeState, verifyState, query });
  const whereClause = built.where.length ? ` WHERE ${built.where.join(' AND ')}` : '';

  const allFiltered = db.prepare(
    `SELECT task_id, drama_name, aweme_name, task_date, stat_cost, billing_gmv_24h, finalize_state, COALESCE(verify_state, 'verified') AS verify_state FROM raise_task_archive${whereClause}`
  ).all(...built.params);

  let verifiedCostCents = 0;
  let verifiedGmvCents = 0;
  let unverifiedCostCents = 0;
  let unverifiedGmvCents = 0;
  let finalizedCount = 0;
  let unverifiedCount = 0;
  let verifiedCount = 0;
  for (const r of allFiltered) {
    const cCents = toCents(r.stat_cost);
    const gCents = toCents(r.billing_gmv_24h);
    if (String(r.verify_state || 'verified') === 'unverified') {
      unverifiedCount++;
      unverifiedCostCents += cCents;
      unverifiedGmvCents += gCents;
    } else {
      verifiedCount++;
      verifiedCostCents += cCents;
      verifiedGmvCents += gCents;
      if (r.finalize_state === 'finalized') finalizedCount++;
    }
  }
  const fCost = verifiedCostCents / 100;
  const fGmv = verifiedGmvCents / 100;

  const pageParams = [...built.params, cap];
  const pageSql = `SELECT * FROM raise_task_archive${whereClause} ORDER BY task_date DESC, stat_cost DESC, updated_at DESC, task_id DESC LIMIT ?${off > 0 ? ' OFFSET ?' : ''}`;
  if (off > 0) pageParams.push(off);
  const tasks = db.prepare(pageSql).all(...pageParams).map(hydrateRaiseArchiveRow);

  const dateOnly = buildArchiveWhere({ startDate, endDate, days });
  const dateWhere = dateOnly.where.length ? ` WHERE ${dateOnly.where.join(' AND ')}` : '';
  const facetRows = db.prepare(
    `SELECT drama_name, task_date, aweme_name FROM raise_task_archive${dateWhere}`
  ).all(...dateOnly.params);
  const dramaCounts = new Map();
  const dateSet = new Set();
  const awemeSet = new Set();
  for (const r of facetRows) {
    const dn = String(r.drama_name || '未知剧目').trim() || '未知剧目';
    dramaCounts.set(dn, (dramaCounts.get(dn) || 0) + 1);
    if (r.task_date) dateSet.add(String(r.task_date));
    if (r.aweme_name) awemeSet.add(String(r.aweme_name));
  }

  return {
    startDate: built.startDate,
    endDate: built.endDate,
    totalCount: allFiltered.length,
    limit: cap,
    offset: off,
    filteredSummary: {
      totalCount: allFiltered.length,
      verifiedCount,
      unverifiedCount,
      finalizedCount,
      totalCost: fCost,
      totalGmv24h: fGmv,
      roi24h: verifiedCostCents > 0 ? Math.round((verifiedGmvCents / verifiedCostCents) * 100) / 100 : 0,
      unverifiedCost: unverifiedCostCents / 100,
      unverifiedGmv24h: unverifiedGmvCents / 100,
    },
    facets: {
      dramas: [...dramaCounts.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0], 'zh-CN')).map(([name, count]) => ({ name, count })),
      dates: [...dateSet].sort().reverse(),
      awemes: [...awemeSet].sort((a, b) => a.localeCompare(b, 'zh-CN')),
    },
    tasks,
  };
}

export function listPendingFinalizeRaiseTasks(db, { beforeIso = '', beforeDate = '', limit = 100 } = {}) {
  const cap = Math.min(Math.max(1, Number(limit) || 100), 500);
  const effIso = String(beforeIso || '').trim() || `${bjDateText(-1)} 23:59:59`;
  const effDate = String(beforeDate || '').trim() || bjDateText(-2);
  const rows = db.prepare(`
    SELECT * FROM raise_task_archive
    WHERE finalize_state = 'ended_wait_24h'
      AND COALESCE(verify_state, 'verified') != 'unverified'
      AND (
        (real_end_time != '' AND real_end_time <= ?)
        OR (real_end_time = '' AND plan_end_time != '' AND plan_end_time <= ?)
        OR (real_end_time = '' AND plan_end_time = '' AND start_time != '' AND task_date != '' AND task_date <= ?)
      )
    ORDER BY task_date ASC, updated_at ASC, task_id ASC
    LIMIT ?
  `).all(effIso, effIso, effDate, cap);
  return rows.map(hydrateRaiseArchiveRow);
}

export function getRaiseArchiveStats(db, {
  startDate = '',
  endDate = '',
  days = 7,
  winRoiThreshold = 0.8,
} = {}) {
  const range = resolveArchiveDateRange({ startDate, endDate, days: Number(days) || 7 });
  const effEnd = range.endDate || bjDateText(0);
  const effStart = range.startDate || bjDateText(-6);
  const winTh = Math.max(0, Number(winRoiThreshold ?? 0.8) || 0.8);

  const rows = db.prepare(`
    SELECT * FROM raise_task_archive
    WHERE task_date >= ? AND task_date <= ?
    ORDER BY task_date DESC, stat_cost DESC, task_id DESC
  `).all(effStart, effEnd).map(hydrateRaiseArchiveRow);

  let verifiedCount = 0;
  let unverifiedCount = 0;
  let unverifiedCostCents = 0;
  let unverifiedGmvCents = 0;
  let finalizedCount = 0;
  let pendingFinalizeCount = 0;
  let runningCount = 0;
  let totalCostCents = 0;
  let totalGmvCents = 0;
  let progSum = 0;
  let progCnt = 0;
  let winCount = 0;
  let costedCount = 0;

  let finCostCents = 0;
  let finGmvCents = 0;
  let finWinCount = 0;
  let finCostedCount = 0;
  let provCount = 0;
  let provCostCents = 0;
  let provGmvCents = 0;

  const dramaBuckets = new Map();
  const awemeBuckets = new Map();
  const tierBuckets = new Map();
  const matBuckets = new Map();

  const touchBucket = (map, key, label) => {
    if (!map.has(key)) {
      map.set(key, {
        key,
        label,
        taskCount: 0,
        finalizedCount: 0,
        totalCostCents: 0,
        totalGmvCents: 0,
        progSum: 0,
        progCnt: 0,
        winCount: 0,
        costedCount: 0,
        awemeSub: new Map(),
        tierSub: new Map(),
      });
    }
    return map.get(key);
  };

  for (const r of rows) {
    const costCents = toCents(r.stat_cost);
    const gmvCents = toCents(r.billing_gmv_24h);
    const vs = String(r.verify_state || 'verified').toLowerCase();
    if (vs === 'unverified') {
      unverifiedCount++;
      unverifiedCostCents += costCents;
      unverifiedGmvCents += gmvCents;
      continue;
    }

    verifiedCount++;
    const roi = costCents > 0 ? (gmvCents / costCents) : Number(r.roi_24h || 0);
    const prog = Number(r.budget_progress_pct || 0);
    const isFin = r.finalize_state === 'finalized';
    if (isFin) {
      finalizedCount++;
      finCostCents += costCents;
      finGmvCents += gmvCents;
      if (costCents > 0) {
        finCostedCount++;
        if (roi >= winTh) finWinCount++;
      }
    } else {
      provCount++;
      provCostCents += costCents;
      provGmvCents += gmvCents;
      if (r.finalize_state === 'running') runningCount++;
      else pendingFinalizeCount++;
    }

    totalCostCents += costCents;
    totalGmvCents += gmvCents;
    if (Number(r.raise_budget || 0) > 0) {
      progSum += prog;
      progCnt++;
    }
    if (costCents > 0) {
      costedCount++;
      if (roi >= winTh) winCount++;
    }

    const dName = String(r.drama_name || '未知剧目').trim() || '未知剧目';
    const awName = String(r.aweme_name || '未识别抖音号').trim() || '未识别抖音号';
    const tKey = String(r.tier_key || 'unknown').trim() || 'unknown';
    const tLabel = formatRaiseTierLabel(tKey, r.adjust_switch, r.raise_budget, r.adjust_duration);

    for (const b of [
      touchBucket(dramaBuckets, dName, dName),
      touchBucket(awemeBuckets, awName, awName),
      touchBucket(tierBuckets, tKey, tLabel),
    ]) {
      b.taskCount++;
      if (isFin) b.finalizedCount++;
      b.totalCostCents += costCents;
      b.totalGmvCents += gmvCents;
      if (Number(r.raise_budget || 0) > 0) {
        b.progSum += prog;
        b.progCnt++;
      }
      if (costCents > 0) {
        b.costedCount++;
        if (roi >= winTh) b.winCount++;
      }
    }

    const dBkt = dramaBuckets.get(dName);
    if (!dBkt.awemeSub.has(awName)) dBkt.awemeSub.set(awName, { label: awName, costCents: 0, gmvCents: 0, count: 0 });
    const aSub = dBkt.awemeSub.get(awName);
    aSub.costCents += costCents;
    aSub.gmvCents += gmvCents;
    aSub.count++;

    if (!dBkt.tierSub.has(tKey)) dBkt.tierSub.set(tKey, { key: tKey, label: tLabel, costCents: 0, gmvCents: 0, count: 0 });
    const tSub = dBkt.tierSub.get(tKey);
    tSub.costCents += costCents;
    tSub.gmvCents += gmvCents;
    tSub.count++;

    for (const m of (r.materials || [])) {
      const mid = String(m?.material_id || '').trim();
      if (!mid) continue;
      const rawMname = String(m?.material_name || '').trim();
      const rawMode = String(m?.image_mode || '').trim();
      if (!rawMname || rawMname === '-') continue;
      if (rawMode && rawMode !== '-' && !rawMode.includes('视频') && !rawMode.toUpperCase().includes('VIDEO')) continue;
      const mKey = `${dName}::${mid}`;
      if (!matBuckets.has(mKey)) {
        matBuckets.set(mKey, {
          material_id: mid,
          material_name: rawMname || mid,
          drama_name: dName,
          taskIds: new Set(),
          totalCostCents: 0,
          totalGmvCents: 0,
        });
      }
      const mb = matBuckets.get(mKey);
      if (!mb.material_name || mb.material_name === mid) {
        if (rawMname && rawMname !== mid) mb.material_name = rawMname;
      }
      mb.taskIds.add(r.task_id);
      mb.totalCostCents += toCents(m?.stat_cost);
      mb.totalGmvCents += toCents(m?.billing_gmv_24h);
    }
  }

  const finalizeBucketList = (map, { includeBest = false } = {}) => [...map.values()].map((b) => {
    const c = b.totalCostCents / 100;
    const g = b.totalGmvCents / 100;
    const item = {
      key: b.key,
      label: b.label,
      taskCount: b.taskCount,
      finalizedCount: b.finalizedCount,
      totalCost: c,
      totalGmv24h: g,
      roi24h: b.totalCostCents > 0 ? Math.round((b.totalGmvCents / b.totalCostCents) * 100) / 100 : 0,
      avgProgressPct: b.progCnt > 0 ? Math.round((b.progSum / b.progCnt) * 10) / 10 : 0,
      winRate: b.costedCount > 0 ? Math.round((b.winCount / b.costedCount) * 1000) / 10 : 0,
    };
    if (includeBest) {
      let bestAweme = '';
      let bestAwemeRoi = 0;
      for (const a of b.awemeSub.values()) {
        if (a.costCents <= 0) continue;
        const rVal = Math.round((a.gmvCents / a.costCents) * 100) / 100;
        if (!bestAweme || rVal > bestAwemeRoi) {
          bestAweme = a.label;
          bestAwemeRoi = rVal;
        }
      }
      let bestTier = '';
      let bestTierLabel = '';
      let bestTierRoi = -1;
      for (const t of b.tierSub.values()) {
        if (t.costCents <= 0) continue;
        const rVal = Math.round((t.gmvCents / t.costCents) * 100) / 100;
        if (rVal > bestTierRoi) {
          bestTier = t.key;
          bestTierLabel = t.label;
          bestTierRoi = rVal;
        }
      }
      item.bestAweme = bestAweme;
      item.bestAwemeRoi = bestAwemeRoi;
      item.bestTier = bestTier;
      item.bestTierLabel = bestTierLabel;
    }
    return item;
  }).sort((a, b) => b.totalCost - a.totalCost || b.taskCount - a.taskCount);

  const byDrama = finalizeBucketList(dramaBuckets, { includeBest: true });
  const byAweme = finalizeBucketList(awemeBuckets);
  const byTier = finalizeBucketList(tierBuckets);
  const byMaterial = [...matBuckets.values()].map((mb) => {
    const c = mb.totalCostCents / 100;
    const g = mb.totalGmvCents / 100;
    return {
      material_id: mb.material_id,
      material_name: mb.material_name,
      drama_name: mb.drama_name,
      taskCount: mb.taskIds.size,
      totalCost: c,
      totalGmv24h: g,
      roi24h: mb.totalCostCents > 0 ? Math.round((mb.totalGmvCents / mb.totalCostCents) * 100) / 100 : 0,
    };
  }).sort((a, b) => b.totalCost - a.totalCost).slice(0, 80);

  const dramaProfiles = {};
  for (const d of byDrama) {
    const shortAw = d.bestAweme ? d.bestAweme.replace(/漫剧[屋社]$/, '') : '';
    const parts = [
      `${d.taskCount}次`,
      `¥${d.totalCost.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`,
      `ROI ${d.roi24h.toFixed(2)}`,
    ];
    if (shortAw && d.bestAwemeRoi > 0) parts.push(`${shortAw}(${d.bestAwemeRoi.toFixed(2)})`);
    dramaProfiles[d.key] = {
      taskCount: d.taskCount,
      finalizedCount: d.finalizedCount,
      totalCost: d.totalCost,
      totalGmv24h: d.totalGmv24h,
      roi24h: d.roi24h,
      winRate: d.winRate,
      bestAweme: d.bestAweme,
      bestAwemeRoi: d.bestAwemeRoi,
      bestTier: d.bestTier,
      bestTierLabel: d.bestTierLabel,
      summaryText: parts.join(' · '),
    };
  }

  const rCost = totalCostCents / 100;
  const rGmv = totalGmvCents / 100;
  return {
    startDate: effStart,
    endDate: effEnd,
    winRoiThreshold: winTh,
    overview: {
      taskCount: rows.length,
      verifiedCount,
      unverifiedCount,
      unverifiedCost: unverifiedCostCents / 100,
      unverifiedGmv24h: unverifiedGmvCents / 100,
      finalizedCount,
      pendingFinalizeCount,
      runningCount,
      totalCost: rCost,
      totalGmv24h: rGmv,
      avgRoi24h: totalCostCents > 0 ? Math.round((totalGmvCents / totalCostCents) * 100) / 100 : 0,
      avgBudgetProgressPct: progCnt > 0 ? Math.round((progSum / progCnt) * 10) / 10 : 0,
      winCount,
      costedCount,
      winRate: costedCount > 0 ? Math.round((winCount / costedCount) * 1000) / 10 : 0,
      finalizedSummary: {
        taskCount: finalizedCount,
        totalCost: finCostCents / 100,
        totalGmv24h: finGmvCents / 100,
        roi24h: finCostCents > 0 ? Math.round((finGmvCents / finCostCents) * 100) / 100 : 0,
        winCount: finWinCount,
        costedCount: finCostedCount,
        winRate: finCostedCount > 0 ? Math.round((finWinCount / finCostedCount) * 1000) / 10 : 0,
      },
      provisionalSummary: {
        taskCount: provCount,
        totalCost: provCostCents / 100,
        totalGmv24h: provGmvCents / 100,
        roi24h: provCostCents > 0 ? Math.round((provGmvCents / provCostCents) * 100) / 100 : 0,
      },
    },
    byDrama,
    byAweme,
    byTier,
    byMaterial,
    dramaProfiles,
  };
}

export function markRaiseArchiveBitableSynced(db, updates = []) {
  const list = Array.isArray(updates) ? updates : [];
  if (!list.length) return { updated: 0 };
  const ts = nowIso();
  const stmt = db.prepare(`
    UPDATE raise_task_archive
    SET bitable_record_id = ?, bitable_synced_at = ?
    WHERE task_id = ?
  `);
  let updated = 0;
  db.exec('BEGIN');
  try {
    for (const u of list) {
      const tid = String(u?.task_id || u?.taskId || '').trim();
      const rid = String(u?.bitable_record_id || u?.record_id || '').trim();
      if (!tid || !rid) continue;
      const syncedAt = String(u?.bitable_synced_at || ts).trim();
      const info = stmt.run(rid, syncedAt, tid);
      updated += Number(info.changes || 0);
    }
    db.exec('COMMIT');
  } catch (err) {
    try { db.exec('ROLLBACK'); } catch {}
    throw err;
  }
  return { updated };
}

/**
 * 批量记录单项目删除在投素材起量任务事件（按 project_id + schedule_id 幂等去重）。
 */
export function recordRaiseDeleteEvents(db, events = []) {
  const list = Array.isArray(events) ? events : [];
  if (!list.length) return { inserted: 0, skipped: 0 };
  const ts = nowIso();
  const stmt = db.prepare(`
    INSERT OR IGNORE INTO raise_delete_events (
      project_id, advertiser_id, schedule_id, drama_name,
      source, channel, reason, deleted_at, created_at
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
  `);
  let inserted = 0;
  let skipped = 0;
  db.exec('BEGIN');
  try {
    for (let i = 0; i < list.length; i++) {
      const ev = list[i] || {};
      const pid = String(ev.project_id || ev.projectId || '').trim();
      if (!pid) {
        skipped += 1;
        continue;
      }
      const sid = String(ev.schedule_id || ev.scheduleId || '').trim() || `nodj:${pid}:${Date.now()}:${i}`;
      const aid = String(ev.advertiser_id || ev.advertiserId || '').trim();
      const drama = String(ev.drama_name || ev.dramaName || '').trim();
      const source = String(ev.source || '').trim();
      const channel = String(ev.channel || '').trim();
      const reason = String(ev.reason || '').trim();
      const deletedAt = String(ev.deleted_at || ev.deletedAt || ts).trim() || ts;
      const info = stmt.run(pid, aid, sid, drama, source, channel, reason, deletedAt, ts);
      if (Number(info.changes || 0) > 0) inserted += 1;
      else skipped += 1;
    }
    db.exec('COMMIT');
  } catch (err) {
    try { db.exec('ROLLBACK'); } catch {}
    throw err;
  }
  return { inserted, skipped };
}

/**
 * 登记或更新项目因触发「近7天已删4个在投起量任务」导致的平台锁死状态。
 */
export function upsertRaiseProjectLock(db, lock = {}) {
  const pid = String(lock.project_id || lock.projectId || '').trim();
  if (!pid) throw new Error('missing project_id');
  const ts = nowIso();
  const lockedAt = String(lock.locked_at || lock.lockedAt || ts).trim() || ts;
  const lockedMs = Date.parse(lockedAt) || Date.now();
  const cutoffIso = new Date(lockedMs - 7 * 86400 * 1000).toISOString();

  let expiresAt = String(lock.expires_at || lock.expiresAt || '').trim();
  if (!expiresAt) {
    const earliestRow = db.prepare(`
      SELECT deleted_at FROM raise_delete_events
      WHERE project_id = ? AND deleted_at >= ?
      ORDER BY deleted_at ASC LIMIT 1
    `).get(pid, cutoffIso);
    const earliestMs = earliestRow?.deleted_at ? Date.parse(earliestRow.deleted_at) : NaN;
    if (Number.isFinite(earliestMs) && (earliestMs + 7 * 86400 * 1000) > (lockedMs + 12 * 3600 * 1000)) {
      expiresAt = new Date(earliestMs + 7 * 86400 * 1000).toISOString();
    } else {
      expiresAt = new Date(lockedMs + 7 * 86400 * 1000).toISOString();
    }
  }

  const aid = String(lock.advertiser_id || lock.advertiserId || '').trim();
  const drama = String(lock.drama_name || lock.dramaName || '').trim();
  const lockReason = String(lock.lock_reason || lock.lockReason || '当前项目近7天内已删除4个在投的素材起量任务，暂不可新建').trim();
  const reportedCount = Math.max(4, Number(lock.reported_delete_count || lock.reportedDeleteCount || 4) || 4);

  db.prepare(`
    INSERT INTO raise_project_locks (
      project_id, advertiser_id, drama_name, lock_reason,
      reported_delete_count, locked_at, expires_at, updated_at
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(project_id) DO UPDATE SET
      advertiser_id = CASE WHEN excluded.advertiser_id <> '' THEN excluded.advertiser_id ELSE raise_project_locks.advertiser_id END,
      drama_name = CASE WHEN excluded.drama_name <> '' THEN excluded.drama_name ELSE raise_project_locks.drama_name END,
      lock_reason = CASE WHEN excluded.lock_reason <> '' THEN excluded.lock_reason ELSE raise_project_locks.lock_reason END,
      reported_delete_count = MAX(raise_project_locks.reported_delete_count, excluded.reported_delete_count),
      locked_at = excluded.locked_at,
      expires_at = CASE WHEN excluded.expires_at > raise_project_locks.expires_at THEN excluded.expires_at ELSE raise_project_locks.expires_at END,
      updated_at = excluded.updated_at
  `).run(pid, aid, drama, lockReason, reportedCount, lockedAt, expiresAt, ts);

  const row = db.prepare(`SELECT * FROM raise_project_locks WHERE project_id = ?`).get(pid);
  return row ? {
    projectId: row.project_id,
    advertiserId: row.advertiser_id,
    dramaName: row.drama_name,
    lockReason: row.lock_reason,
    reportedDeleteCount: Number(row.reported_delete_count || 4),
    lockedAt: row.locked_at,
    expiresAt: row.expires_at,
    updatedAt: row.updated_at,
  } : null;
}

/**
 * 清除项目锁死状态（当后续真实建单成功说明已解封时调用）。
 */
export function clearRaiseProjectLock(db, projectId) {
  const pid = String(projectId || '').trim();
  if (!pid) return { cleared: 0 };
  const info = db.prepare(`DELETE FROM raise_project_locks WHERE project_id = ?`).run(pid);
  return { cleared: Number(info.changes || 0) };
}

/**
 * 按 project_id 聚合近 N 天删除在投起量任务配额与锁死状态（7 天上限 4 次，>=3 次硬熔断）。
 */
export function getRaiseDeleteQuotaMap(db, { projectIds = [], windowDays = 7, nowIsoStr = '' } = {}) {
  const effDays = Math.max(1, Number(windowDays || 7) || 7);
  const nowMs = (nowIsoStr ? Date.parse(nowIsoStr) : NaN) || Date.now();
  const cutoffMs = nowMs - effDays * 86400 * 1000;
  const ids = [...new Set((Array.isArray(projectIds) ? projectIds : []).map((x) => String(x || '').trim()).filter(Boolean))];

  let eventRows = [];
  let lockRows = [];
  if (ids.length > 0) {
    const placeholders = ids.map(() => '?').join(',');
    eventRows = db.prepare(`
      SELECT * FROM raise_delete_events
      WHERE project_id IN (${placeholders})
      ORDER BY deleted_at DESC
    `).all(...ids);
    lockRows = db.prepare(`
      SELECT * FROM raise_project_locks
      WHERE project_id IN (${placeholders})
    `).all(...ids);
  } else {
    eventRows = db.prepare(`SELECT * FROM raise_delete_events ORDER BY deleted_at DESC`).all();
    lockRows = db.prepare(`SELECT * FROM raise_project_locks`).all();
  }

  const eventsByPid = new Map();
  for (const r of eventRows) {
    const ms = Date.parse(r.deleted_at || '');
    if (!Number.isFinite(ms) || ms < cutoffMs) continue;
    const pid = String(r.project_id || '').trim();
    if (!pid) continue;
    if (!eventsByPid.has(pid)) eventsByPid.set(pid, []);
    eventsByPid.get(pid).push({
      projectId: pid,
      advertiserId: r.advertiser_id || '',
      scheduleId: r.schedule_id || '',
      dramaName: r.drama_name || '',
      source: r.source || '',
      channel: r.channel || '',
      reason: r.reason || '',
      deletedAt: r.deleted_at || '',
      _ms: ms,
    });
  }

  const lockByPid = new Map();
  for (const l of lockRows) {
    const pid = String(l.project_id || '').trim();
    if (!pid) continue;
    const expMs = Date.parse(l.expires_at || '');
    if (Number.isFinite(expMs) && expMs > nowMs) {
      lockByPid.set(pid, l);
    }
  }

  const allPids = new Set([...ids, ...eventsByPid.keys(), ...lockByPid.keys()]);
  const projects = {};
  for (const pid of allPids) {
    const list = eventsByPid.get(pid) || [];
    const activeLock = lockByPid.get(pid) || null;
    const deleteCount7d = list.length;
    const locked = Boolean(activeLock || deleteCount7d >= 4);
    const effectiveDeleteCount = locked
      ? Math.max(deleteCount7d, Number(activeLock?.reported_delete_count || 4))
      : deleteCount7d;
    const earliestMs = list.length ? Math.min(...list.map((x) => x._ms)) : NaN;
    const latestMs = list.length ? Math.max(...list.map((x) => x._ms)) : NaN;
    const expiresAt = activeLock?.expires_at || (Number.isFinite(earliestMs) ? new Date(earliestMs + effDays * 86400 * 1000).toISOString() : '');
    projects[pid] = {
      projectId: pid,
      deleteCount7d,
      effectiveDeleteCount,
      limit: 4,
      blockThreshold: 3,
      remainingSafeDeletes: Math.max(0, 3 - effectiveDeleteCount),
      locked,
      lockReason: activeLock?.lock_reason || (deleteCount7d >= 4 ? '近7天已删除4个在投素材起量任务' : ''),
      lockedAt: activeLock?.locked_at || '',
      expiresAt,
      earliestDeleteAt: Number.isFinite(earliestMs) ? new Date(earliestMs).toISOString() : '',
      latestDeleteAt: Number.isFinite(latestMs) ? new Date(latestMs).toISOString() : '',
      recentDeletes: list.slice(0, 5).map(({ _ms, ...rest }) => rest),
    };
  }

  return {
    ok: true,
    windowDays: effDays,
    limit: 4,
    blockThreshold: 3,
    projects,
  };
}
