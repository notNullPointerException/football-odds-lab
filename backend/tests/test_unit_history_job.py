# -*- coding: utf-8 -*-
"""历史合并定时任务 / 竞彩 recent 同步单测（不碰真实 DB 和上游）。"""
import datetime
import unittest
from unittest.mock import patch

from app.services import history_job_service as job
from app.services import jc_history_sync_service as sync


class FakeSession:
    def __init__(self):
        self.committed = 0

    def commit(self):
        self.committed += 1

    def close(self):
        pass


class RecentRangeTest(unittest.TestCase):
    def test_inclusive_days(self):
        today = datetime.date(2026, 12, 8)
        self.assertEqual(sync.recent_range(3, today),
                         ("2026-12-06", "2026-12-08"))
        self.assertEqual(sync.recent_range(1, today),
                         ("2026-12-08", "2026-12-08"))
        # 0/负数按 1 天处理，不能生成倒序范围
        self.assertEqual(sync.recent_range(0, today),
                         ("2026-12-08", "2026-12-08"))


class FetchRangeTest(unittest.TestCase):
    def test_pagination_and_sleep(self):
        pages = [
            {"value": {"pages": 2, "matchResult": [{"matchId": 1}]}},
            {"value": {"pages": 2, "matchResult": [{"matchId": 2}]}},
        ]
        with patch.object(sync, "_http_json", side_effect=pages) as http, \
                patch.object(sync.time, "sleep") as sleep:
            rows = sync.fetch_range("2026-12-01", "2026-12-08", sleep=0.5)
        self.assertEqual([r["matchId"] for r in rows], [1, 2])
        self.assertEqual(http.call_count, 2)
        self.assertIn("pageNo=1", http.call_args_list[0].args[0])
        self.assertIn("pageNo=2", http.call_args_list[1].args[0])
        sleep.assert_called_once_with(0.5)


def _pending_none():
    return {"days": sync.PENDING_LOOKBACK_DAYS, "dates": 0, "ranges": 0,
            "upstream": 0, "written": 0, "errors": 0}


class SyncRecentTest(unittest.TestCase):
    def test_range_store_and_bump(self):
        begin, end = sync.recent_range(3)
        with patch.object(sync, "fetch_range", return_value=[{"matchId": 1}]) as fetch, \
                patch.object(sync, "_store", return_value=1) as store, \
                patch.object(sync, "sync_pending", return_value=_pending_none()) as pending, \
                patch.object(sync, "bump_cache") as bump:
            r = sync.sync_recent(days=3)
        self.assertEqual(r["written"], 1)
        self.assertEqual(r["upstream"], 1)
        fetch.assert_called_once_with(begin, end, sleep=sync.DEFAULT_SLEEP)
        store.assert_called_once()
        pending.assert_called_once_with(sleep=sync.DEFAULT_SLEEP,
                                        exclude=(begin, end), bump=False)
        bump.assert_called_once()

    def test_no_rows_does_not_bump(self):
        with patch.object(sync, "fetch_range", return_value=[]), \
                patch.object(sync, "_store", return_value=0) as store, \
                patch.object(sync, "sync_pending", return_value=_pending_none()), \
                patch.object(sync, "bump_cache") as bump:
            r = sync.sync_recent(days=2, bump=False)
        self.assertEqual(r["written"], 0)
        store.assert_not_called()
        bump.assert_not_called()

    def test_pending_backfill_writes_and_bumps(self):
        # 最近 3 天没有新赛果，但窗口外的延期补赛写入了 2 行，也要让历史页缓存失效。
        with patch.object(sync, "fetch_range", return_value=[]), \
                patch.object(sync, "_store") as store, \
                patch.object(sync, "sync_pending", return_value={
                    **_pending_none(), "dates": 1, "ranges": 1,
                    "upstream": 20, "written": 2}), \
                patch.object(sync, "bump_cache") as bump:
            r = sync.sync_recent(days=3)
        self.assertEqual(r["written"], 0)
        self.assertEqual(r["pending"]["written"], 2)
        store.assert_not_called()
        bump.assert_called_once()


class PendingDateRunsTest(unittest.TestCase):
    def test_consecutive_dates_merge(self):
        runs = sync._date_runs([
            datetime.date(2026, 12, 1),
            datetime.date(2026, 12, 2),
            datetime.date(2026, 12, 5),
        ])
        self.assertEqual(runs, [("2026-12-01", "2026-12-02"),
                                ("2026-12-05", "2026-12-05")])

    def test_long_run_is_split_into_chunks(self):
        days = [datetime.date(2026, 11, 1) + datetime.timedelta(days=i)
                for i in range(9)]
        runs = sync._date_runs(days, chunk=7)
        self.assertEqual(runs, [("2026-11-01", "2026-11-06"),
                                ("2026-11-07", "2026-11-09")])

    def test_empty(self):
        self.assertEqual(sync._date_runs([]), [])


class SyncMonthsTest(unittest.TestCase):
    def test_skip_covered_month(self):
        fake = FakeSession()
        with patch.object(sync, "SessionLocal", return_value=fake), \
                patch.object(sync.jc_history_service, "ensure_table"), \
                patch.object(sync, "iter_months", return_value=[(2026, 1)]), \
                patch.object(sync, "month_coverage", return_value=(10, 10)), \
                patch.object(sync, "fetch_month") as fetch, \
                patch.object(sync, "bump_cache") as bump:
            r = sync.sync_months("2026-01", "2026-01")
        self.assertEqual(r["written"], 0)
        self.assertTrue(r["months"][0]["skipped"])
        fetch.assert_not_called()
        bump.assert_not_called()

    def test_force_fetches_and_stores(self):
        fake = FakeSession()
        with patch.object(sync, "SessionLocal", return_value=fake), \
                patch.object(sync.jc_history_service, "ensure_table"), \
                patch.object(sync.jc_history_service, "upsert_rows", return_value=3), \
                patch.object(sync, "iter_months", return_value=[(2026, 1)]), \
                patch.object(sync, "month_coverage", return_value=(10, 10)), \
                patch.object(sync, "fetch_month", return_value=[{}, {}, {}]), \
                patch.object(sync.time, "sleep"), \
                patch.object(sync, "bump_cache") as bump:
            r = sync.sync_months("2026-01", "2026-01", force=True)
        self.assertEqual(r["written"], 3)
        self.assertEqual(fake.committed, 1)
        bump.assert_called_once()


class HistoryJobTest(unittest.TestCase):
    def _patches(self, calls, fail=None):
        def step(name, value):
            def fn(*args, **kwargs):
                calls.append(name)
                if name == fail:
                    raise RuntimeError(f"{name} boom")
                return value
            return fn

        return [
            patch.object(job, "sfc_result_sync_job", side_effect=step("sfc", {"ok": 1})),
            patch.object(job.jc_history_sync_service, "sync_recent",
                         side_effect=step("jc_sync", {"written": 2})),
            patch.object(job.history_prediction_service, "build_sfc",
                         side_effect=step("sfc_replay", {"written": 3})),
            patch.object(job.history_prediction_service, "build_jc",
                         side_effect=step("jc_replay", {"written": 4})),
            patch.object(job, "_bump_cache"),
        ]

    def test_daily_runs_all_steps_in_order(self):
        calls = []
        patches = self._patches(calls)
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        r = job.history_daily_job()
        self.assertEqual(calls, ["sfc", "jc_sync", "sfc_replay", "jc_replay"])
        self.assertEqual(r["failed"], [])

    def test_one_step_failure_does_not_block_others(self):
        calls = []
        patches = self._patches(calls, fail="sfc")
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        with self.assertRaises(RuntimeError) as ctx:
            job.history_daily_job()
        self.assertIn("sfc", str(ctx.exception))
        self.assertEqual(calls, ["sfc", "jc_sync", "sfc_replay", "jc_replay"])

    def test_retry_uses_two_days(self):
        calls = []
        patches = self._patches(calls)
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        job.history_retry_job()
        job.jc_history_sync_service.sync_recent.assert_called_with(2, bump=False)


class SchedulerRegistrationTest(unittest.TestCase):
    def test_tasks_registered(self):
        from app.services.scheduler import _DEFAULT_TASKS
        self.assertEqual(_DEFAULT_TASKS["history_daily"]["start_hour"], 13.5)
        self.assertEqual(_DEFAULT_TASKS["history_retry"]["start_hour"], 20.5)
        self.assertIs(_DEFAULT_TASKS["history_daily"]["fn"], job.history_daily_job)
        self.assertIs(_DEFAULT_TASKS["history_retry"]["fn"], job.history_retry_job)
        # 13:15 存档和 19:45 预测不能被覆盖
        self.assertEqual(_DEFAULT_TASKS["sfc_archive"]["start_hour"], 13.25)
        self.assertEqual(_DEFAULT_TASKS["sfc_predict_eve"]["start_hour"], 19.75)

    def test_manual_trigger_registered(self):
        # TASK_MAP 是独立注册表，漏登记会让 POST /scheduler/{id}/trigger 404
        from app.api.scheduler import TASK_MAP
        self.assertIs(TASK_MAP["history_daily"][1], job.history_daily_job)
        self.assertIs(TASK_MAP["history_retry"][1], job.history_retry_job)


if __name__ == "__main__":
    unittest.main()
