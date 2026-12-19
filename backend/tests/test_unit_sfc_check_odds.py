# -*- coding: utf-8 -*-
"""胜负彩校验器/票面的三套盘整体回退单测（不访问 DB/上游）。"""
import unittest
from unittest.mock import patch

from app.services import sfc_check_service as s


def _row(no, *, had=False, mkt=False, eu=False):
    return {
        "no": no, "home": f"H{no}", "away": f"A{no}",
        "match_date": "2026-12-19", "infohub_match_id": None,
        "had_h": 2.0 if had else None,
        "had_d": 3.5 if had else None,
        "had_a": 4.0 if had else None,
        "odds_home": 2.1 if mkt else None,
        "odds_draw": 3.4 if mkt else None,
        "odds_away": 3.9 if mkt else None,
        "eu_h": 2.05 if eu else None,
        "eu_d": 3.45 if eu else None,
        "eu_a": 3.95 if eu else None,
    }


class OddsSourceFallbackTest(unittest.TestCase):
    def test_eu500_used_when_jc_and_pinnacle_incomplete(self):
        rows = [_row(i, had=i <= 10, mkt=i in (9, 11), eu=True)
                for i in range(1, 15)]
        have, miss, _bold, _sharp, _ps, src = s._odds_metrics(rows)
        self.assertEqual(src, "eu500")
        self.assertEqual(len(have), 14)
        self.assertEqual(miss, [])

    def test_complete_pinnacle_beats_eu500(self):
        rows = [_row(i, had=i <= 10, mkt=True, eu=True)
                for i in range(1, 15)]
        have, _miss, _bold, _sharp, _ps, src = s._odds_metrics(rows)
        self.assertEqual(src, "pinnacle")
        self.assertEqual(len(have), 14)

    def test_partial_eu500_still_switches_when_more_complete(self):
        # 500 只有 13/14（单场 567 未补到）仍比体彩 10/14 覆盖多，按「更全才切」切换
        rows = [_row(i, had=i <= 10, eu=i != 13)
                for i in range(1, 15)]
        have, miss, _bold, _sharp, _ps, src = s._odds_metrics(rows)
        self.assertEqual(src, "eu500")
        self.assertEqual(len(have), 13)
        self.assertEqual([m["no"] for m in miss], [13])

    def test_no_eu_keys_does_not_raise(self):
        rows = [_row(i, had=i <= 10) for i in range(1, 15)]
        have, miss, _bold, _sharp, _ps, src = s._odds_metrics(rows)
        self.assertEqual(src, "jc")
        self.assertEqual(len(have), 10)
        self.assertEqual(len(miss), 4)


class AttachEu500Test(unittest.TestCase):
    def test_non_latest_or_non_14_is_not_fetched(self):
        rows = [_row(i) for i in range(1, 14)]
        self.assertIs(s._attach_eu500("26187", rows), rows)

    def test_complete_jc_skips_fetch(self):
        rows = [_row(i, had=True) for i in range(1, 15)]
        self.assertIs(s._attach_eu500("26187", rows), rows)

    def test_snapshot_propagated_for_refresh_time(self):
        rows = [_row(i) for i in range(1, 15)]
        eu = {str(i): {"h": 2.0, "d": 3.5, "a": 4.0,
                       "snapshot": f"2026-12-19 10:{i:02d}:00"}
              for i in range(1, 15)}
        with patch("app.services.eu_odds_service.sfc_odds", return_value=eu):
            s._attach_eu500("26187", rows)
        self.assertEqual(rows[0]["eu_snapshot"], "2026-12-19 10:01:00")
        rf = s._eu_refreshed(rows)
        self.assertEqual(rf["oldest"], "2026-12-19 10:01:00")
        self.assertEqual(rf["newest"], "2026-12-19 10:14:00")
        self.assertEqual(rf["count"], 14)

    def test_refreshed_is_none_without_snapshot(self):
        rows = [_row(i, eu=True) for i in range(1, 15)]
        self.assertIsNone(s._eu_refreshed(rows))


if __name__ == "__main__":
    unittest.main()
