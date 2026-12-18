import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import {
  initDatabase,
  openWriter,
  upsertRaiseTaskArchive,
  listRaiseTaskArchive,
  queryRaiseTaskArchivePage,
  listPendingFinalizeRaiseTasks,
  getRaiseArchiveStats,
} from '../kernel/db/index.mjs';

function bjDate(offsetDays = 0) {
  return new Date(Date.now() + 8 * 3600 * 1000 + offsetDays * 86400 * 1000).toISOString().slice(0, 10);
}

test('P1: 统计与明细共用北京时间区间（55区间内 + 77区间外 = 132，近7日两处均为55）', () => {
  const dir = mkdtempSync(join(tmpdir(), 'ql-arch-'));
  const dbPath = join(dir, 'test.sqlite');
  const { db } = initDatabase(dbPath);
  try {
    const tasks = [];
    for (let i = 0; i < 55; i++) {
      const d = bjDate(-(i % 7));
      tasks.push({
        task_id: `in_${i}`,
        project_id: `p_${i}`,
        drama_name: `测试剧${i % 5}`,
        aweme_name: '黑子漫剧社',
        task_date: d,
        start_time: `${d} 10:00:00`,
        raise_budget: 1000,
        adjust_duration: 3,
        stat_cost: 10,
        billing_gmv_24h: 12,
        finalize_state: 'finalized',
        verify_state: 'verified',
      });
    }
    for (let i = 0; i < 77; i++) {
      const d = bjDate(-(10 + (i % 20)));
      tasks.push({
        task_id: `out_${i}`,
        project_id: `po_${i}`,
        drama_name: `旧剧${i % 5}`,
        aweme_name: '御姐漫剧屋',
        task_date: d,
        start_time: `${d} 10:00:00`,
        raise_budget: 1000,
        adjust_duration: 3,
        stat_cost: 20,
        billing_gmv_24h: 15,
        finalize_state: 'finalized',
        verify_state: 'verified',
      });
    }
    upsertRaiseTaskArchive(db, tasks);

    const stats7 = getRaiseArchiveStats(db, { days: 7 });
    const list7 = listRaiseTaskArchive(db, { days: 7, limit: 300 });
    const page7 = queryRaiseTaskArchivePage(db, { days: 7, limit: 300 });
    assert.equal(stats7.overview.taskCount, 55);
    assert.equal(list7.length, 55);
    assert.equal(page7.totalCount, 55);
    assert.equal(page7.tasks.length, 55);
    assert.equal(page7.startDate, stats7.startDate);
    assert.equal(page7.endDate, stats7.endDate);
  } finally {
    db.close();
    rmSync(dir, { recursive: true, force: true });
  }
});

test('P1: 超过300条时服务端筛选可搜到第301条及以后记录', () => {
  const dir = mkdtempSync(join(tmpdir(), 'ql-arch-300-'));
  const { db } = initDatabase(join(dir, 'test.sqlite'));
  try {
    const today = bjDate(0);
    const tasks = [];
    for (let i = 1; i <= 315; i++) {
      tasks.push({
        task_id: `t_${String(i).padStart(4, '0')}`,
        project_id: `p_${i}`,
        drama_name: i === 305 ? '超300目标剧' : `普通剧${i % 10}`,
        aweme_name: '黑子漫剧社',
        task_date: today,
        start_time: `${today} 09:00:00`,
        raise_budget: 500,
        adjust_duration: 3,
        stat_cost: i === 305 ? 0.5 : (500 - i),
        billing_gmv_24h: 10,
        finalize_state: 'finalized',
        verify_state: 'verified',
      });
    }
    upsertRaiseTaskArchive(db, tasks);

    const pageAll = queryRaiseTaskArchivePage(db, { days: 7, limit: 300 });
    assert.equal(pageAll.totalCount, 315);
    assert.equal(pageAll.tasks.length, 300);

    const pageFound = queryRaiseTaskArchivePage(db, { days: 7, query: '超300目标剧', limit: 300 });
    assert.equal(pageFound.totalCount, 1);
    assert.equal(pageFound.tasks[0].task_id, 't_0305');
  } finally {
    db.close();
    rmSync(dir, { recursive: true, force: true });
  }
});

test('P1 & P0: 五行各多0.20元整数分精确汇总3374.00 + 待核验单列剔除正式KPI + 终版防覆盖保护', () => {
  const dir = mkdtempSync(join(tmpdir(), 'ql-arch-prec-'));
  const dbPath = join(dir, 'test.sqlite');
  const { db } = initDatabase(dbPath);
  try {
    const today = bjDate(0);
    const rows = [
      { task_id: 'r1', project_id: 'p1', drama_name: '剧1', task_date: today, start_time: `${today} 10:00:00`, raise_budget: 2000, adjust_duration: 3, stat_cost: 1528.20, billing_gmv_24h: 1173.00, finalize_state: 'finalized', verify_state: 'verified' },
      { task_id: 'r2', project_id: 'p2', drama_name: '剧2', task_date: today, start_time: `${today} 10:00:00`, raise_budget: 2000, adjust_duration: 3, stat_cost: 823.20, billing_gmv_24h: 842.00, finalize_state: 'finalized', verify_state: 'verified' },
      { task_id: 'r3', project_id: 'p3', drama_name: '剧3', task_date: today, start_time: `${today} 10:00:00`, raise_budget: 2000, adjust_duration: 3, stat_cost: 695.20, billing_gmv_24h: 503.00, finalize_state: 'finalized', verify_state: 'verified' },
      { task_id: 'r4', project_id: 'p4', drama_name: '剧4', task_date: today, start_time: `${today} 10:00:00`, raise_budget: 2000, adjust_duration: 3, stat_cost: 170.20, billing_gmv_24h: 71.00, finalize_state: 'ended_wait_24h', verify_state: 'verified' },
      { task_id: 'r5', project_id: 'p5', drama_name: '剧5', task_date: today, start_time: `${today} 10:00:00`, raise_budget: 2000, adjust_duration: 3, stat_cost: 157.20, billing_gmv_24h: 83.00, finalize_state: 'ended_wait_24h', verify_state: 'verified' },
      // 待核验仅报表行：不得计入正式 KPI，也不得被强锁终版或进待回刷队列
      { task_id: 'u1', project_id: 'pu', drama_name: '厂区里的年月', task_date: today, start_time: '', source: 'report', raise_budget: 0, adjust_duration: 0, stat_cost: 823.00, billing_gmv_24h: 842.00, finalize_state: 'finalized', verify_state: 'unverified' },
    ];
    upsertRaiseTaskArchive(db, rows);

    const stats = getRaiseArchiveStats(db, { days: 7 });
    assert.equal(stats.overview.taskCount, 6);
    assert.equal(stats.overview.verifiedCount, 5);
    assert.equal(stats.overview.unverifiedCount, 1);
    assert.equal(stats.overview.unverifiedCost, 823);
    assert.equal(stats.overview.totalCost, 3374);
    assert.equal(stats.overview.totalGmv24h, 2672);
    assert.equal(stats.overview.finalizedSummary.taskCount, 3);
    assert.equal(stats.overview.provisionalSummary.taskCount, 2);
    assert.ok(!stats.byDrama.some((d) => d.label === '厂区里的年月'));

    // 待核验行不进入待回刷队列
    const pending = listPendingFinalizeRaiseTasks(db, { beforeIso: '2099-01-01 00:00:00', beforeDate: '2099-01-01' });
    assert.ok(!pending.some((t) => t.task_id === 'u1'));

    // 非终版补零重放不能覆盖已核实终版 r1
    upsertRaiseTaskArchive(db, [{
      task_id: 'r1',
      project_id: 'p1',
      drama_name: '剧1',
      task_date: bjDate(1),
      start_time: '',
      stat_cost: 0,
      billing_gmv_24h: 0,
      finalize_state: 'running',
      verify_state: 'verified',
    }]);
    const after = listRaiseTaskArchive(db, { query: 'r1' });
    assert.equal(after.length, 1);
    assert.equal(after[0].stat_cost, 1528.2);
    assert.equal(after[0].billing_gmv_24h, 1173);
    assert.equal(after[0].task_date, today);
    assert.equal(after[0].finalize_state, 'finalized');

    // 验证 openWriter 兼容老表自动迁移（幂等）
    const w = openWriter(dbPath);
    w.close();
  } finally {
    db.close();
    rmSync(dir, { recursive: true, force: true });
  }
});
