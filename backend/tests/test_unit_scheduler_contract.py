# -*- coding: utf-8 -*-
"""调度器契约：run_task_with_log 固定以 sync_fn(db) 调用每个任务。"""
import inspect
import unittest

from app.services.scheduler import _DEFAULT_TASKS


class SchedulerJobSignatureTest(unittest.TestCase):
    def test_every_default_job_accepts_db_argument(self):
        for task_id, spec in _DEFAULT_TASKS.items():
            with self.subTest(task=task_id):
                fn = spec["fn"]
                try:
                    inspect.signature(fn).bind(object())
                except TypeError as e:
                    self.fail(f"{task_id} ({fn.__module__}.{fn.__name__}) "
                              f"无法接受 run_task_with_log 传入的 db: {e}")

    def test_review_triggered_by_result_sync_not_clock(self):
        # 26181 教训：彩果 11 点后才发布，10:45 的复盘会空跑。
        # 主触发必须在赛果同步之后，不能只注册固定钟点。
        import inspect
        from app.services import sfc_history_service
        from app.services import sfc_review_service
        src = inspect.getsource(sfc_history_service.sfc_result_sync_job)
        self.assertIn("maybe_start_review_async", src)
        self.assertTrue(hasattr(sfc_review_service, "maybe_start_review_async"))

    def test_review_watch_registered(self):
        # 10 分钟轻量巡检：彩果已入库但复盘还缺时兜住，不依赖 10:45。
        watch = _DEFAULT_TASKS["sfc_review_watch"]
        self.assertIsNone(watch["start_hour"])
        self.assertEqual(watch["interval_seconds"], 600)

    def test_review_task_triggerable(self):
        # TASK_MAP 与 _DEFAULT_TASKS 是两个独立注册表；漏登记会让手动触发 404。
        from app.api.scheduler import TASK_MAP
        from app.services.scheduler import sfc_review_job, review_watch_job
        self.assertIs(TASK_MAP["sfc_review"][1], sfc_review_job)
        self.assertIs(TASK_MAP["sfc_review_watch"][1], review_watch_job)

    def test_every_default_task_triggerable(self):
        # 两个注册表必须一一对应：任何调度任务都要能在管理端手动触发。
        # lineup_refresh 上线时就是漏了这里，定时能跑、手动触发 404。
        from app.api.scheduler import TASK_MAP
        for task_id, spec in _DEFAULT_TASKS.items():
            with self.subTest(task=task_id):
                self.assertIn(task_id, TASK_MAP)
                self.assertIs(TASK_MAP[task_id][1], spec["fn"])


if __name__ == "__main__":
    unittest.main()
