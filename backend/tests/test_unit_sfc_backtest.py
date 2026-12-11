# -*- coding: utf-8 -*-
"""胜负14历史回测纯函数单测：数据缺口、读时结算、来源标注、不展示奖金。"""
import json
import unittest

from app.services import sfc_backtest_service as bt


def _per_match(ks):
    return [{"match_no": i + 1, "k": k,
             "selection": ["3", "1", "0"][:k]} for i, k in enumerate(ks)]


def _rows(results):
    return [{"no": i + 1, "cz_result": r,
             "_picks": {"_outcome": {"result": r}}}
            for i, r in enumerate(results)]


def _ticket_row(ks, results):
    per = _per_match(ks)
    notes = 1
    for k in ks:
        notes *= k
    row = {
        "issue": "26162", "status": "ready", "notes": notes,
        "cost": notes * 2, "face": "/".join("".join(p["selection"]) for p in per),
        "n_double": sum(1 for k in ks if k == 2),
        "n_triple": sum(1 for k in ks if k == 3),
        "n_single": sum(1 for k in ks if k == 1),
        "expected_hits": 10.4, "actual_hits": None, "prize_level": None,
        "odds_src": "jc", "odds_coverage": 14, "error": None,
        "generated_at": None,
        "payload_json": json.dumps({"per_match": per}, ensure_ascii=False),
    }
    return row


class DataGapTest(unittest.TestCase):
    def _row(self, no, had=True, mkt=False):
        r = {"no": no, "fixture_id": 1000 + no}
        for p, ok in (("had", had), ("mkt", mkt)):
            r[f"{p}_h"] = 2.0 if ok else None
            r[f"{p}_d"] = 3.4 if ok else None
            r[f"{p}_a"] = 3.8 if ok else None
        return r

    def test_pending_when_one_source_is_full(self):
        d = bt._data_gap([self._row(i) for i in range(1, 15)])
        self.assertEqual(d["status"], "pending")
        self.assertEqual(d["coverage"], 14)
        self.assertEqual(d["missing_nos"], [])

    def test_missing_lists_only_matches_with_neither_source(self):
        rows = [self._row(i) for i in range(1, 15)]
        rows[2] = self._row(3, had=False, mkt=False)
        d = bt._data_gap(rows)
        self.assertEqual(d["status"], "missing")
        self.assertEqual(d["coverage"], 13)
        self.assertEqual(d["missing_nos"], [3])

    def test_match_with_only_mkt_is_not_called_missing(self):
        rows = [self._row(i) for i in range(1, 15)]
        rows[2] = self._row(3, had=False, mkt=True)
        d = bt._data_gap(rows)
        # 两套都不齐 → 不能整体切口径，但这第 3 场确实有庄家赔率，不算缺场。
        self.assertEqual(d["status"], "missing")
        self.assertNotIn(3, d["missing_nos"])

    def test_short_issue_reports_count(self):
        d = bt._data_gap([self._row(i) for i in range(1, 14)])
        self.assertEqual(d["status"], "missing")
        self.assertIn("13 场", d["error"])


class SettleStoredTest(unittest.TestCase):
    def test_14_hits_correct_second_notes(self):
        ks = [2] * 6 + [1] * 8
        row = _ticket_row(ks, ["3"] * 14)
        s = bt._settle_stored(row, _rows(["3"] * 14))
        self.assertEqual(s["actual_hits"], 14)
        # 6 场双选各换一个选项 → 6 注二等，不是 notes-1。
        self.assertEqual(s["prize_level"], "一等奖 1 注 + 二等奖 6 注")

    def test_13_hits_correct_second_notes(self):
        ks = [2] * 6 + [1] * 8
        row = _ticket_row(ks, ["3"] * 13 + ["0"])
        s = bt._settle_stored(row, _rows(["3"] * 13 + ["0"]))
        self.assertEqual(s["actual_hits"], 13)
        # 漏掉的是单挑场 → 只有 1 注二等，不是整张票的 64 注。
        self.assertEqual(s["prize_level"], "二等奖 1 注")

    def test_no_rows_does_not_settle_as_zero(self):
        row = _ticket_row([1] * 14, ["3"] * 14)
        row["actual_hits"] = 9
        s = bt._settle_stored(row, [])
        self.assertEqual(s["actual_hits"], 9)   # 保留库里最后一次结算

    def test_undrawn_is_none(self):
        row = _ticket_row([1] * 14, [None] * 14)
        s = bt._settle_stored(row, _rows([None] * 14))
        self.assertIsNone(s["actual_hits"])


class SummaryTest(unittest.TestCase):
    def test_ready_summary_has_source_and_no_prize_amount(self):
        row = _ticket_row([1] * 14, ["3"] * 14)
        s = bt._summary(row, _rows(["3"] * 14))
        self.assertEqual(s["status"], "ready")
        self.assertEqual(s["source"], "jc")
        self.assertEqual(s["source_label"], "体彩收盘赔率")
        self.assertEqual(s["actual_hits"], 14)
        # 历史奖金相乘会放大成假 ROI；API 摘要故意不返回金额。
        self.assertNotIn("prize_amount", s)
        self.assertIn("回测复算", s["label"])

    def test_official_summary_hides_backtest(self):
        s = bt._summary({}, [], official=True)
        self.assertEqual(s["status"], "official")
        self.assertIsNone(s["source"])

    def test_pinnacle_label(self):
        row = _ticket_row([1] * 14, ["3"] * 14)
        row["odds_src"] = "pinnacle"
        s = bt._summary(row, _rows(["3"] * 14))
        self.assertEqual(s["source_label"], "Pinnacle 收盘赔率")


if __name__ == "__main__":
    unittest.main()
