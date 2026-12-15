# -*- coding: utf-8 -*-
"""500 平均欧赔解析与挂载单测（不访问真实上游）。"""
import io
import json
import time
import unittest
import urllib.error
from unittest.mock import patch

from app.services import eu_odds_service as eu


def http_error(code, body=b"", headers=None):
    return urllib.error.HTTPError("https://odds.500.com/x", code, "err",
                                  headers or {}, io.BytesIO(body))

TRADE_HTML = """
<table><tbody>
<tr data-fixtureid="1450912" data-homesxname="珀斯" data-awaysxname="墨尔本城"
    data-matchdate="2026-12-11" data-matchtime="18:45" data-simpleleague="澳超"
    data-matchnum="周五002">
  <td>周五002</td></tr>
<tr data-matchnum="周六015" data-matchdate="2026-12-13" data-matchtime="01:30"
    data-homesxname="曼城" data-awaysxname="切尔西" data-fixtureid="1420506"
    data-simpleleague="英超">
  <td>周六015</td></tr>
<tr><td>没有编号的行</td></tr>
</tbody></table>
"""

ODDS = {
    "h": 3.01, "d": 3.53, "a": 2.17,
    "p_h": 0.3087, "p_d": 0.2632, "p_a": 0.4281,
    "payback": 92.91, "snapshot": "2026-12-11 18:01:33",
    "bookmaker": "平均欧赔", "source": "500",
}


class ParseTradePageTest(unittest.TestCase):
    def test_rows_and_attribute_order(self):
        rows = eu.parse_trade_page(TRADE_HTML)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows["周五002"]["fid"], "1450912")
        self.assertEqual(rows["周五002"]["home"], "珀斯")
        self.assertEqual(rows["周五002"]["date"], "2026-12-11")
        # 属性顺序不同也能解析
        self.assertEqual(rows["周六015"]["fid"], "1420506")
        self.assertEqual(rows["周六015"]["league"], "英超")

    def test_ignores_rows_without_num_or_fid(self):
        rows = eu.parse_trade_page('<tr data-matchnum="周五001"></tr>'
                                   '<tr data-fixtureid="123"></tr>')
        self.assertEqual(rows, {})


class ParseOddsTest(unittest.TestCase):
    def test_latest_snapshot_and_devig(self):
        raw = json.dumps([
            [3.01, 3.53, 2.17, 92.91, "2026-12-11 18:01:33", 1, 0, 0],
            [3.00, 3.50, 2.20, 93.00, "2026-12-11 17:00:00", 0, 1, 0],
        ]).encode()
        d = eu.parse_odds(raw)
        self.assertEqual((d["h"], d["d"], d["a"]), (3.01, 3.53, 2.17))
        self.assertEqual(d["snapshot"], "2026-12-11 18:01:33")
        self.assertEqual(d["source"], "500")
        self.assertEqual(d["bookmaker"], "平均欧赔")
        self.assertAlmostEqual(d["p_h"] + d["p_d"] + d["p_a"], 1.0, places=6)
        self.assertGreater(d["p_a"], d["p_d"])

    def test_bad_payloads(self):
        cases = [
            b"", b"[]", b"{}", b"null",
            b'[[0,3,4,90,"x"]]',
            b'[[3,"x",4,90,"x"]]',
            b'[[3,3,4,90]]',          # 缺更新时间
            b'[[NaN,3,4,90,"x"]]',
            b"not json",
        ]
        for raw in cases:
            self.assertIsNone(eu.parse_odds(raw), raw)


class FailureSignalTest(unittest.TestCase):
    def test_rate_limit_statuses_trip_immediately(self):
        for code in (403, 429, 503, 567):
            kind, blocked, rate = eu._classify_http(code, b"too many")
            self.assertTrue(blocked, code)
            self.assertEqual(rate, code != 503, code)  # 503 无 Retry-After 时按普通故障
            self.assertEqual(kind, f"HTTP{code}")

    def test_5xx_html_is_not_challenge(self):
        # 502 的 HTML 是普通错误页，不该当挑战页立刻熔断
        kind, blocked, rate = eu._classify_http(502, b"<html>bad gateway</html>")
        self.assertEqual((kind, blocked, rate), ("HTTP502", True, False))

    def test_4xx_html_is_challenge(self):
        kind, blocked, rate = eu._classify_http(418, b"<html>captcha</html>")
        self.assertTrue(blocked)
        self.assertTrue(rate)
        self.assertIn("HTML", kind)

    def test_429_does_not_retry(self):
        err = http_error(429, b"rate limited", {"Retry-After": "120"})
        with patch.object(eu, "_get", side_effect=err) as g:
            data, fail = eu._fetch_one("1450912")
        self.assertIsNone(data)
        self.assertTrue(fail["rate_limit"])
        self.assertEqual(fail["status"], 429)
        self.assertEqual(fail["retry_after"], 120.0)
        self.assertEqual(g.call_count, 1)  # 限流绝不原地重试

    def test_500_retries_once_then_succeeds(self):
        ok = json.dumps([[3.01, 3.53, 2.17, 92.91,
                          "2026-12-11 18:01:33", 1, 0, 0]]).encode()
        with patch.object(eu, "_get", side_effect=[http_error(500), ok]) as g, \
                patch("app.services.eu_odds_service.time.sleep"):
            data, fail = eu._fetch_one("1450912")
        self.assertIsNone(fail)
        self.assertEqual(data["h"], 3.01)
        self.assertEqual(g.call_count, 2)

    def test_200_html_is_challenge_and_no_retry(self):
        with patch.object(eu, "_get", return_value=b"\n<html>captcha</html>") as g:
            data, fail = eu._fetch_one("1450912")
        self.assertIsNone(data)
        self.assertTrue(fail["rate_limit"])
        self.assertIn("HTML", fail["kind"])
        self.assertEqual(g.call_count, 1)

    def test_normal_json_has_no_fail(self):
        ok = json.dumps([[3.01, 3.53, 2.17, 92.91,
                          "2026-12-11 18:01:33", 1, 0, 0]]).encode()
        with patch.object(eu, "_get", return_value=ok):
            data, fail = eu._fetch_one("1450912")
        self.assertIsNone(fail)
        self.assertEqual(data["a"], 2.17)


class CircuitTest(unittest.TestCase):
    def setUp(self):
        self._odds = dict(eu._odds_cache)
        self._circuit = dict(eu._circuit)
        eu._odds_cache.clear()
        eu._circuit.update(until=0.0, why="")

    def tearDown(self):
        eu._odds_cache.clear()
        eu._odds_cache.update(self._odds)
        eu._circuit.update(self._circuit)

    def test_rate_limit_trips_circuit(self):
        def fake(fid):
            return None, eu._fail(fid, "HTTP429", status=429,
                                  retry_after=120, rate_limit=True)

        with patch.object(eu, "_fetch_one", side_effect=fake):
            self.assertEqual(eu._load_many(["1", "2"]), {})
        self.assertGreater(eu._circuit["until"], time.time())
        self.assertIn("HTTP429", eu._circuit["why"])

        # 熔断期间不再打上游
        with patch.object(eu, "_fetch_one") as g:
            self.assertEqual(eu._load_many(["3"]), {})
            g.assert_not_called()


class AttachTest(unittest.TestCase):
    def _days(self):
        return [{"matches": [
            {"match_num": "周五002", "kickoff": "2026-12-11 18:45:00"},
            {"match_num": "周六015", "kickoff": "2026-12-13 01:30:00"},
        ]}]

    def test_attaches_by_match_num(self):
        mapping = {
            "周五002": {"fid": "1450912", "date": "2026-12-11"},
            "周六015": {"fid": "1420506", "date": "2026-12-13"},
        }
        days = self._days()
        with patch.object(eu, "_load_map", return_value=mapping), \
                patch.object(eu, "_load_many", return_value={
                    "1450912": ODDS, "1420506": None}):
            eu.attach(days)
        ms = days[0]["matches"]
        self.assertEqual(ms[0]["eu"]["h"], 3.01)
        self.assertNotIn("eu", ms[1])

    def test_date_mismatch_is_not_attached(self):
        mapping = {"周五002": {"fid": "1450912", "date": "2026-12-12"}}
        days = [{"matches": [{"match_num": "周五002",
                              "kickoff": "2026-12-11 18:45:00"}]}]
        with patch.object(eu, "_load_map", return_value=mapping), \
                patch.object(eu, "_load_many", return_value={"1450912": ODDS}) as m:
            eu.attach(days)
        self.assertNotIn("eu", days[0]["matches"][0])
        m.assert_not_called()

    def test_existing_eu_not_overwritten(self):
        mapping = {"周五002": {"fid": "1450912", "date": "2026-12-11"}}
        old = {"h": 9.9, "d": 9.9, "a": 9.9}
        days = [{"matches": [{"match_num": "周五002",
                              "kickoff": "2026-12-11 18:45:00", "eu": old}]}]
        with patch.object(eu, "_load_map", return_value=mapping), \
                patch.object(eu, "_load_many", return_value={"1450912": ODDS}) as m:
            eu.attach(days)
        self.assertIs(days[0]["matches"][0]["eu"], old)
        m.assert_not_called()

    def test_no_map_leaves_eu_empty(self):
        days = self._days()
        with patch.object(eu, "_load_map", return_value={}):
            eu.attach(days)
        self.assertNotIn("eu", days[0]["matches"][0])


if __name__ == "__main__":
    unittest.main()
