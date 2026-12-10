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


if __name__ == "__main__":
    unittest.main()
