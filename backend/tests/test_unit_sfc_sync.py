# -*- coding: utf-8 -*-
"""SFC 概率自动回写：UPDATE 只能写 sfc_issue_matches 真实存在的列。

2026-12-19 生产日志实锤：写 updated_at 触发 1054 Unknown column，
整段回写被 except 吞掉 -> 胜负彩概率一直填不上。表结构见
sfc_archive_service._DDL（没有 updated_at）。
"""
import unittest
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "prediction" / "predict.py"


def _sync_block():
    text = _SRC.read_text(encoding="utf-8")
    block = text.split("def _sync_to_sfc_if_needed", 1)[1]
    return block.split("db.commit()", 1)[0]


class SfcAutoSyncSqlTest(unittest.TestCase):
    def test_update_does_not_write_missing_updated_at(self):
        block = _sync_block()
        self.assertNotIn("updated_at", block)

    def test_update_still_writes_the_three_probs(self):
        block = _sync_block()
        for col in ("prob_home", "prob_draw", "prob_away"):
            self.assertIn(col, block)


if __name__ == "__main__":
    unittest.main()
