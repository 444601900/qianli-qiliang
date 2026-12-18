import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lines" / "03-roi3-global"))

from potential_raise.archive import (  # noqa: E402
    backfill_archive_days,
    finalize_due_raise_tasks,
    normalize_task_for_archive,
)
from potential_raise.bitable_sync import sync_archive_to_bitable  # noqa: E402


class ArchiveIntegrityTest(unittest.TestCase):
    def test_repro_b_backfill_preserves_query_date_and_does_not_finalize_unverified(self):
        captured = []

        def mock_query(day, *a, **kw):
            if day == "2026-12-15":
                return {
                    "tasks": [
                        {
                            "task_id": "demo_report_only",
                            "project_id": "p1",
                            "stat_cost": 823.0,
                            "billing_gmv_24h": 842.0,
                            "start_time": "",
                            "source": "report",
                        },
                        {
                            "task_id": "demo_verified",
                            "project_id": "p1",
                            "stat_cost": 500.0,
                            "billing_gmv_24h": 600.0,
                            "start_time": "2026-12-15 10:00:00",
                            "real_end_time": "2026-12-15 13:00:00",
                            "raise_budget": 1000.0,
                            "adjust_duration": 3.0,
                            "source": "oe_api",
                        },
                    ]
                }
            return {"tasks": []}

        def mock_post(_, body):
            captured.extend(body["tasks"])
            return {"ok": True, "upserted": len(body["tasks"])}

        res = backfill_archive_days(
            days=7,
            now=datetime(2026, 12, 18, 15, tzinfo=timezone(timedelta(hours=8))),
            token="mock",
            query_range_fn=mock_query,
            http_post_fn=mock_post,
        )
        self.assertTrue(res["ok"])
        by_id = {t["task_id"]: t for t in captured}

        rep = by_id["demo_report_only"]
        self.assertEqual(rep["task_date"], "2026-12-15")
        self.assertEqual(rep["report_date"], "2026-12-15")
        self.assertEqual(rep["verify_state"], "unverified")
        self.assertEqual(rep["finalize_state"], "ended_wait_24h")

        ver = by_id["demo_verified"]
        self.assertEqual(ver["task_date"], "2026-12-15")
        self.assertEqual(ver["verify_state"], "verified")
        self.assertEqual(ver["finalize_state"], "finalized")

    def test_finalize_due_guards_unmatched_empty_and_unverified(self):
        cur = datetime(2026, 12, 18, 15, tzinfo=timezone(timedelta(hours=8)))
        due_tasks = [
            {
                "task_id": "t_unverified",
                "project_id": "p1",
                "advertiser_id": "a1",
                "task_date": "2026-12-16",
                "start_time": "",
                "verify_state": "unverified",
                "stat_cost": 100.0,
                "finalize_state": "ended_wait_24h",
            },
            {
                "task_id": "t_missing_nonzero",
                "project_id": "p1",
                "advertiser_id": "a1",
                "task_date": "2026-12-16",
                "start_time": "2026-12-16 10:00:00",
                "real_end_time": "2026-12-16 13:00:00",
                "raise_budget": 1000.0,
                "verify_state": "verified",
                "stat_cost": 200.0,
                "finalize_state": "ended_wait_24h",
            },
            {
                "task_id": "t_true_zero",
                "project_id": "p1",
                "advertiser_id": "a1",
                "task_date": "2026-12-16",
                "start_time": "2026-12-16 10:00:00",
                "real_end_time": "2026-12-16 13:00:00",
                "raise_budget": 1000.0,
                "verify_state": "verified",
                "stat_cost": 0.0,
                "finalize_state": "ended_wait_24h",
            },
            {
                "task_id": "t_matched",
                "project_id": "p1",
                "advertiser_id": "a1",
                "task_date": "2026-12-16",
                "start_time": "2026-12-16 10:00:00",
                "real_end_time": "2026-12-16 13:00:00",
                "raise_budget": 1000.0,
                "verify_state": "verified",
                "stat_cost": 100.0,
                "finalize_state": "ended_wait_24h",
            },
        ]

        def fake_get(path, q):
            return {"ok": True, "tasks": due_tasks}

        posted = []

        def fake_post(path, body):
            posted.extend(body["tasks"])
            return {"ok": True, "upserted": len(body["tasks"])}

        def fake_oe_api(path, params, token):
            # 账户 a1 有报表返回（含 t_matched，不含 t_missing_nonzero 和 t_true_zero）
            if "material_id" in str(params.get("dimensions") or ""):
                return {"code": 0, "data": {"rows": []}}
            return {
                "code": 0,
                "data": {
                    "rows": [
                        {
                            "dimensions": {"cdp_project_id": "p1", "material_adjustment_id": "t_matched"},
                            "metrics": {"all_stat_cost_trend": "350.5", "all_billing_gmv_24h_trend": "420.6", "all_show_cnt_trend": "100", "all_click_cnt_trend": "10"},
                        }
                    ],
                    "page_info": {"total_page": 1},
                },
            }

        res = finalize_due_raise_tasks(
            now=cur,
            token="mock",
            api_get_fn=fake_oe_api,
            http_get_fn=fake_get,
            http_post_fn=fake_post,
        )
        self.assertEqual(res["finalized"], 2)
        ids = {t["task_id"] for t in posted}
        self.assertEqual(ids, {"t_matched", "t_true_zero"})
        self.assertNotIn("t_unverified", ids)
        self.assertNotIn("t_missing_nonzero", ids)

    def test_bitable_sync_excludes_unverified_rows(self):
        rows = [
            {"task_id": "v1", "project_id": "p1", "verify_state": "verified", "stat_cost": 100},
            {"task_id": "u1", "project_id": "p2", "verify_state": "unverified", "stat_cost": 823},
        ]
        res = sync_archive_to_bitable(
            live_cfg={"bitableAppToken": "appX", "bitableTableId": "tblY"},
            dry_run=True,
            http_get_fn=lambda p, q: {"ok": True, "tasks": rows},
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["to_create"], 1)


if __name__ == "__main__":
    unittest.main()
