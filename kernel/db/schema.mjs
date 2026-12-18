export const SCHEMA_SQL = `
CREATE TABLE IF NOT EXISTS config_kv (
  key        TEXT PRIMARY KEY,
  value_json TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dramas (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  drama_name   TEXT NOT NULL UNIQUE,
  video_id     TEXT,
  subject      TEXT,
  drama_type   TEXT,
  first_seen   TEXT,
  updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  line         TEXT NOT NULL,
  idem_key     TEXT NOT NULL UNIQUE,
  drama_name   TEXT NOT NULL,
  mode         TEXT NOT NULL DEFAULT 'dry_run',
  status       TEXT NOT NULL DEFAULT 'queued',
  payload_json TEXT NOT NULL DEFAULT '{}',
  result_json  TEXT,
  error_text   TEXT,
  created_at   TEXT NOT NULL,
  updated_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_line_status ON jobs(line, status);

CREATE TABLE IF NOT EXISTS runs (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id        INTEGER,
  line          TEXT NOT NULL,
  mode          TEXT NOT NULL,
  status        TEXT NOT NULL,
  started_at    TEXT NOT NULL,
  finished_at   TEXT,
  summary_json  TEXT,
  error_text    TEXT,
  FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_line_started ON runs(line, started_at);

CREATE TABLE IF NOT EXISTS events (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  topic        TEXT NOT NULL,
  source       TEXT NOT NULL,
  payload_json TEXT NOT NULL DEFAULT '{}',
  created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_topic_created ON events(topic, created_at);

CREATE TABLE IF NOT EXISTS notifications (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  idem_key      TEXT NOT NULL UNIQUE,
  chat_id       TEXT NOT NULL,
  msg_type      TEXT NOT NULL,
  status        TEXT NOT NULL,
  degraded      INTEGER NOT NULL DEFAULT 0,
  message_id    TEXT,
  payload_json  TEXT NOT NULL,
  error_text    TEXT,
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notifications_chat_created ON notifications(chat_id, created_at);

CREATE TABLE IF NOT EXISTS locks (
  resource    TEXT PRIMARY KEY,
  owner       TEXT NOT NULL,
  pid         INTEGER NOT NULL,
  token       TEXT NOT NULL,
  acquired_at INTEGER NOT NULL,
  expires_at  INTEGER NOT NULL,
  meta_json   TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS errbus_events (
  namespace        TEXT NOT NULL DEFAULT 'shadow',
  event_key        TEXT NOT NULL,
  source           TEXT NOT NULL,
  code             TEXT NOT NULL,
  sig              TEXT NOT NULL,
  subject          TEXT NOT NULL,
  stream           TEXT NOT NULL,
  status           TEXT NOT NULL,
  first_at         TEXT NOT NULL,
  last_at          TEXT NOT NULL,
  count            INTEGER NOT NULL DEFAULT 0,
  drama_total      INTEGER NOT NULL DEFAULT 0,
  recovered_dramas INTEGER NOT NULL DEFAULT 0,
  payload_json     TEXT NOT NULL,
  updated_at       TEXT NOT NULL,
  PRIMARY KEY (namespace, event_key)
);
CREATE INDEX IF NOT EXISTS idx_errbus_ns_status ON errbus_events(namespace, status);

CREATE TABLE IF NOT EXISTS shadow_diffs (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  line          TEXT NOT NULL,
  window_start  TEXT,
  window_end    TEXT,
  matched       INTEGER NOT NULL,
  match_rate    REAL NOT NULL,
  total_legacy  INTEGER NOT NULL,
  total_shadow  INTEGER NOT NULL,
  diff_count    INTEGER NOT NULL,
  report_json   TEXT NOT NULL,
  created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_shadow_diffs_line_created ON shadow_diffs(line, created_at);

CREATE TABLE IF NOT EXISTS agent_events (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  agent        TEXT NOT NULL,
  kind         TEXT NOT NULL DEFAULT 'change',
  title        TEXT NOT NULL,
  scope        TEXT NOT NULL DEFAULT '',
  detail       TEXT NOT NULL DEFAULT '',
  config_note  TEXT NOT NULL DEFAULT '',
  verify       TEXT NOT NULL DEFAULT '',
  next_step    TEXT NOT NULL DEFAULT '',
  branch       TEXT NOT NULL DEFAULT '',
  status       TEXT NOT NULL DEFAULT 'done',
  created_at   TEXT NOT NULL,
  bj_time      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_events_bj_time ON agent_events(bj_time, id);

CREATE TABLE IF NOT EXISTS agent_claims (
  scope        TEXT PRIMARY KEY,
  agent        TEXT NOT NULL,
  workspace    TEXT NOT NULL DEFAULT '',
  task         TEXT NOT NULL DEFAULT '',
  acquired_at  INTEGER NOT NULL,
  expires_at   INTEGER NOT NULL,
  updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS raise_task_archive (
  task_id             TEXT PRIMARY KEY,
  project_id          TEXT NOT NULL,
  project_name        TEXT NOT NULL DEFAULT '',
  drama_name          TEXT NOT NULL DEFAULT '',
  aweme_name          TEXT NOT NULL DEFAULT '',
  advertiser_id       TEXT NOT NULL DEFAULT '',
  advertiser_name     TEXT NOT NULL DEFAULT '',
  company             TEXT NOT NULL DEFAULT '',
  task_date           TEXT NOT NULL DEFAULT '',
  start_time          TEXT NOT NULL DEFAULT '',
  plan_end_time       TEXT NOT NULL DEFAULT '',
  real_end_time       TEXT NOT NULL DEFAULT '',
  status              TEXT NOT NULL DEFAULT '',
  status_label        TEXT NOT NULL DEFAULT '',
  end_reasons_json    TEXT NOT NULL DEFAULT '[]',
  adjust_switch       TEXT NOT NULL DEFAULT 'OFF',
  raise_budget        REAL NOT NULL DEFAULT 0,
  adjust_duration     REAL NOT NULL DEFAULT 0,
  tier_key            TEXT NOT NULL DEFAULT 'unknown',
  source              TEXT NOT NULL DEFAULT '',
  trigger_channel     TEXT NOT NULL DEFAULT '',
  entry_proj_cost     REAL NOT NULL DEFAULT 0,
  entry_proj_gmv      REAL NOT NULL DEFAULT 0,
  entry_proj_roi      REAL NOT NULL DEFAULT 0,
  stat_cost           REAL NOT NULL DEFAULT 0,
  billing_gmv_24h     REAL NOT NULL DEFAULT 0,
  roi_24h             REAL NOT NULL DEFAULT 0,
  show_cnt            INTEGER NOT NULL DEFAULT 0,
  click_cnt           INTEGER NOT NULL DEFAULT 0,
  ctr                 REAL NOT NULL DEFAULT 0,
  budget_progress_pct REAL NOT NULL DEFAULT 0,
  materials_json      TEXT NOT NULL DEFAULT '[]',
  finalize_state      TEXT NOT NULL DEFAULT 'running',
  finalized_at        TEXT NOT NULL DEFAULT '',
  report_date         TEXT NOT NULL DEFAULT '',
  verify_state        TEXT NOT NULL DEFAULT 'verified',
  bitable_record_id   TEXT NOT NULL DEFAULT '',
  bitable_synced_at   TEXT NOT NULL DEFAULT '',
  created_at          TEXT NOT NULL,
  updated_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_raise_archive_date ON raise_task_archive(task_date, drama_name);
CREATE INDEX IF NOT EXISTS idx_raise_archive_drama ON raise_task_archive(drama_name, task_date);
CREATE INDEX IF NOT EXISTS idx_raise_archive_finalize ON raise_task_archive(finalize_state, real_end_time);

CREATE TABLE IF NOT EXISTS raise_delete_events (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id     TEXT NOT NULL,
  advertiser_id  TEXT NOT NULL DEFAULT '',
  schedule_id    TEXT NOT NULL,
  drama_name     TEXT NOT NULL DEFAULT '',
  source         TEXT NOT NULL DEFAULT '',
  channel        TEXT NOT NULL DEFAULT '',
  reason         TEXT NOT NULL DEFAULT '',
  deleted_at     TEXT NOT NULL,
  created_at     TEXT NOT NULL,
  UNIQUE(project_id, schedule_id)
);
CREATE INDEX IF NOT EXISTS idx_raise_del_proj_at ON raise_delete_events(project_id, deleted_at);

CREATE TABLE IF NOT EXISTS raise_project_locks (
  project_id            TEXT PRIMARY KEY,
  advertiser_id         TEXT NOT NULL DEFAULT '',
  drama_name            TEXT NOT NULL DEFAULT '',
  lock_reason           TEXT NOT NULL DEFAULT '',
  reported_delete_count INTEGER NOT NULL DEFAULT 4,
  locked_at             TEXT NOT NULL,
  expires_at            TEXT NOT NULL,
  updated_at            TEXT NOT NULL
);
`;
