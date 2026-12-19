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

SFC_HTML = """
<input id="expect" type="hidden" value="26185" name="expect">
<table><tbody>
<tr class="bet-tb-tr" data-isend="0" data-cid="1" data-vs="根特vs布兰"
    data-pjgl="56.43,22.68,20.89">
  <td class="td td-no">1</td>
  <td class="td td-endtime">12-18 04:00</td>
  <td><a href="https://odds.500.com/fenxi/ouzhi-1480221.shtml">欧</a></td>
</tr>
<tr class="bet-tb-tr" data-vs="阿贾克vs赫塔费">
  <td class="td td-no">2</td>
  <td class="td td-endtime">12-18 04:00</td>
  <td><a href="https://odds.500.com/fenxi/ouzhi-1480168.shtml">欧</a></td>
</tr>
<tr><td>没有赔率链接的行</td></tr>
</tbody></table>
"""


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

    def test_partial_success_rate_limit_does_not_trip(self):
        """一场成功 + 一场 567：成功的照常返回，不能把整列熔断 600s。"""
        def fake(fid):
            if fid == "1":
                return ODDS, None
            return None, eu._fail(fid, "HTTP567", status=567, rate_limit=True)

        with patch.object(eu, "_fetch_one", side_effect=fake):
            out = eu._load_many(["1", "2"])
        self.assertEqual(out, {"1": ODDS})
        self.assertLessEqual(eu._circuit["until"], time.time())

    def test_retry_round_failure_does_not_trip_circuit(self):
        """补抓缺的 1~3 场失败，不能熔断 600s —— 那 13 场已经成功了。
        2026-12-19 09:07 实锤：主轮 11/14 成功，补抓最后 1 场 567 却把
        整列熔断 600s，票面因此 13/14 卡住十分钟。"""
        def fake(fid):
            return None, eu._fail(fid, "HTTP567", status=567, rate_limit=True)

        with patch.object(eu, "_fetch_one", side_effect=fake):
            self.assertEqual(
                eu._load_many(["9"], force=True, allow_trip=False), {})
        self.assertLessEqual(eu._circuit["until"], time.time())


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


class SfcParseTest(unittest.TestCase):
    def test_issue_from_hidden_input(self):
        self.assertEqual(eu.parse_sfc_issue(SFC_HTML), "26185")
        self.assertIsNone(eu.parse_sfc_issue("<html>no issue</html>"))

    def test_rows_keyed_by_official_match_num(self):
        rows = eu.parse_sfc_page(SFC_HTML)
        self.assertEqual(sorted(rows), ["1", "2"])
        self.assertEqual(rows["1"]["fid"], "1480221")
        self.assertEqual(rows["1"]["vs"], "根特vs布兰")
        self.assertEqual(rows["1"]["end"], "12-18 04:00")
        # 第二行没有 data-cid，必须回落到 td-no
        self.assertEqual(rows["2"]["fid"], "1480168")
        self.assertEqual(rows["2"]["vs"], "阿贾克vs赫塔费")

    def test_ignores_rows_without_odds_link(self):
        self.assertEqual(eu.parse_sfc_page("<tr><td class='td-no'>3</td></tr>"), {})

    def test_load_map_rejects_wrong_issue(self):
        """上游不认 expect 参数时必须丢弃，不能拿当前期赔率冒充往期。"""
        html = SFC_HTML.replace('value="26185"', 'value="26184"')
        eu._sfc_map_cache.pop("26185", None)
        try:
            with patch.object(eu, "_get", return_value=html.encode("gb18030")):
                self.assertEqual(eu._load_sfc_map("26185"), {})
        finally:
            eu._sfc_map_cache.pop("26185", None)


class SfcAttachTest(unittest.TestCase):
    def setUp(self):
        # 单测不碰 Redis：last-good 的持久化另有专门用例。
        self._save = patch.object(eu, "_save_sfc_last")
        self._save_mock = self._save.start()
        self.addCleanup(self._save.stop)

    def _payload(self):
        return {"issue": "26185", "matches": [
            {"no": 1, "home": "根特", "away": "布兰"},
            {"no": 2, "home": "阿贾克", "away": "赫塔费"},
            {"no": 3, "home": "没有映射", "away": "客队"},
        ]}

    def test_attaches_by_match_num(self):
        payload = self._payload()
        mapping = {"1": {"fid": "1480221"}, "2": {"fid": "1480168"}}
        with patch.object(eu, "_load_sfc_map", return_value=mapping), \
                patch.object(eu, "_load_many",
                             return_value={"1480221": ODDS, "1480168": None}) as lm:
            n = eu.attach_sfc(payload)
        self.assertEqual(n, 1)
        self.assertEqual(payload["matches"][0]["eu"]["h"], 3.01)
        self.assertNotIn("eu", payload["matches"][1])
        self.assertNotIn("eu", payload["matches"][2])
        lm.assert_called_once()
        self.assertEqual(set(lm.call_args.args[0]), {"1480221", "1480168"})
        self.assertEqual(lm.call_args.kwargs["label"], "500胜负彩欧赔")

    def test_existing_eu_not_overwritten(self):
        payload = self._payload()
        old = {"h": 9.9, "d": 9.9, "a": 9.9}
        payload["matches"][0]["eu"] = old
        with patch.object(eu, "_load_sfc_map",
                          return_value={"1": {"fid": "1480221"}}), \
                patch.object(eu, "_load_many", return_value={"1480221": ODDS}) as lm:
            self.assertEqual(eu.attach_sfc(payload), 0)
        self.assertIs(payload["matches"][0]["eu"], old)
        lm.assert_not_called()

    def test_no_map_leaves_payload_unchanged(self):
        payload = self._payload()
        with patch.object(eu, "_load_sfc_map", return_value={}), \
                patch.object(eu, "_load_many") as lm:
            self.assertEqual(eu.attach_sfc(payload), 0)
        self.assertNotIn("eu", payload["matches"][0])
        lm.assert_not_called()

    def test_mismatched_kickoff_date_is_skipped(self):
        """期号页面被串期时，场次号可能撞上；开球日期不同就不能挂。"""
        payload = {"issue": "26185", "matches": [
            {"no": 1, "match_date": "2026-12-17"},
            {"no": 2, "match_date": "2026-12-18"},
        ]}
        mapping = {"1": {"fid": "a", "end": "12-18 03:30"},
                   "2": {"fid": "b", "end": "12-18 20:00"}}
        with patch.object(eu, "_load_sfc_map", return_value=mapping), \
                patch.object(eu, "_load_many",
                             return_value={"a": ODDS, "b": ODDS}) as lm:
            self.assertEqual(eu.attach_sfc(payload), 1)
        self.assertNotIn("eu", payload["matches"][0])
        self.assertIn("eu", payload["matches"][1])
        self.assertEqual(lm.call_args.args[0], ["b"])

    def test_row_guard_allows_missing_fields(self):
        """任一侧日期缺失就放行：上游格式变了宁可漏护栏也别整列不挂。"""
        self.assertTrue(eu._sfc_row_ok({"match_date": "2026-12-17"},
                                       {"end": "12-17 03:30"}))
        self.assertFalse(eu._sfc_row_ok({"match_date": "2026-12-17"},
                                        {"end": "12-18 03:30"}))
        self.assertTrue(eu._sfc_row_ok({}, {"end": "12-18 03:30"}))
        self.assertTrue(eu._sfc_row_ok({"match_date": "2026-12-17"}, {}))


class SfcOddsTest(unittest.TestCase):
    def setUp(self):
        # 默认没有上次成功价；需要它的用例自己 patch。单测不碰 Redis。
        self._last = patch.object(eu, "_load_sfc_last", return_value={})
        self._last_mock = self._last.start()
        self.addCleanup(self._last.stop)
        self._save = patch.object(eu, "_save_sfc_last")
        self._save_mock = self._save.start()
        self.addCleanup(self._save.stop)

    def test_returns_by_match_num_and_retries_missing(self):
        matches = [{"no": 1, "match_date": "2026-12-19"},
                   {"no": 2, "match_date": "2026-12-19"}]
        mapping = {"1": {"fid": "a", "end": "12-19 22:30"},
                   "2": {"fid": "b", "end": "12-19 22:30"}}
        with patch.object(eu, "_load_sfc_map", return_value=mapping), \
                patch.object(eu, "_load_many",
                             side_effect=[{"a": ODDS}, {"b": ODDS}]) as lm, \
                patch("app.services.eu_odds_service.time.sleep"):
            out = eu.sfc_odds("26187", matches)
        self.assertEqual(set(out), {"1", "2"})
        self.assertEqual(lm.call_count, 2)
        # 第二轮只补缺的那一场，且强制重抓（单场 567 很常见）
        self.assertEqual(lm.call_args_list[1].args[0], ["b"])
        self.assertTrue(lm.call_args_list[1].kwargs["force"])
        # 补抓失败不能熔断整列：主轮已经有成功结果
        self.assertFalse(lm.call_args_list[1].kwargs["allow_trip"])

    def test_date_mismatch_is_skipped(self):
        matches = [{"no": 1, "match_date": "2026-12-17"},
                   {"no": 2, "match_date": "2026-12-19"}]
        mapping = {"1": {"fid": "a", "end": "12-18 03:30"},
                   "2": {"fid": "b", "end": "12-19 22:30"}}
        with patch.object(eu, "_load_sfc_map", return_value=mapping), \
                patch.object(eu, "_load_many", return_value={"b": ODDS}) as lm:
            out = eu.sfc_odds("26187", matches)
        self.assertEqual(set(out), {"2"})
        self.assertEqual(lm.call_args.args[0], ["b"])

    def test_no_map_returns_empty(self):
        with patch.object(eu, "_load_sfc_map", return_value={}), \
                patch.object(eu, "_load_many") as lm:
            self.assertEqual(eu.sfc_odds("26187", [{"no": 1}]), {})
        lm.assert_not_called()


class _FakeRedis:
    def __init__(self):
        self.store = {}
        self.setex_calls = []

    def get(self, key):
        return self.store.get(key)

    def setex(self, key, ttl, val):
        self.setex_calls.append((key, ttl, val))
        self.store[key] = val


class SfcLastGoodTest(unittest.TestCase):
    """500 挂掉/限流/重启后，用该期上一份成功价把 14 场凑齐出票。"""

    def test_mapping_down_uses_last_good(self):
        last = {"1": dict(ODDS), "2": dict(ODDS, h=9.9)}
        with patch.object(eu, "_load_sfc_map", return_value={}), \
                patch.object(eu, "_load_sfc_last", return_value=last), \
                patch.object(eu, "_load_many") as lm:
            out = eu.sfc_odds("26187", [{"no": 1}, {"no": 2}])
        lm.assert_not_called()
        self.assertEqual(set(out), {"1", "2"})
        self.assertTrue(out["1"]["from_last"])
        self.assertEqual(out["2"]["h"], 9.9)

    def test_missing_fid_filled_and_fresh_saved(self):
        matches = [{"no": 1, "match_date": "2026-12-19"},
                   {"no": 2, "match_date": "2026-12-19"}]
        mapping = {"1": {"fid": "a", "end": "12-19 22:30"},
                   "2": {"fid": "b", "end": "12-19 22:30"}}
        with patch.object(eu, "_load_sfc_map", return_value=mapping), \
                patch.object(eu, "_load_sfc_last", return_value={"2": ODDS}), \
                patch.object(eu, "_load_many",
                             side_effect=[{"a": ODDS}, {}]) as lm, \
                patch.object(eu, "_save_sfc_last") as save, \
                patch("app.services.eu_odds_service.time.sleep"):
            out = eu.sfc_odds("26187", matches)
        self.assertEqual(lm.call_count, 2)
        self.assertNotIn("from_last", out["1"])
        self.assertTrue(out["2"]["from_last"])
        save.assert_called_once_with("26187", {"1": ODDS})

    def test_partial_mapping_still_fills_other_match_nums(self):
        """映射页只回了 1 场：另一场没进 targets，但 last-good 里有，按号补齐。"""
        matches = [{"no": 1}, {"no": 2}]
        mapping = {"1": {"fid": "a"}}
        with patch.object(eu, "_load_sfc_map", return_value=mapping), \
                patch.object(eu, "_load_sfc_last", return_value={"2": ODDS}), \
                patch.object(eu, "_load_many", return_value={"a": ODDS}):
            out = eu.sfc_odds("26187", matches)
        self.assertEqual(set(out), {"1", "2"})
        self.assertTrue(out["2"]["from_last"])

    def test_redis_round_trip(self):
        fake = _FakeRedis()
        issue = "999901"
        eu._sfc_last.pop(issue, None)
        with patch("app.core.redis_client.get_redis", return_value=fake):
            eu._save_sfc_last(issue, {"1": ODDS})
            self.assertEqual(len(fake.setex_calls), 1)
            key, ttl, _raw = fake.setex_calls[0]
            self.assertEqual(key, "sfc:eu:last:" + issue)
            self.assertEqual(ttl, eu._SFC_LAST_TTL)
            # 模拟进程重启：内存没了，只能从 Redis 读。
            eu._sfc_last.pop(issue, None)
            out = eu._load_sfc_last(issue)
        self.assertEqual(out["1"]["h"], ODDS["h"])
        self.assertEqual(out["1"]["snapshot"], ODDS["snapshot"])
        self.assertNotIn("from_last", out["1"])
        eu._sfc_last.pop(issue, None)

    def test_redis_unavailable_keeps_memory(self):
        issue = "999902"
        eu._sfc_last.pop(issue, None)
        with patch("app.core.redis_client.get_redis", return_value=None):
            eu._save_sfc_last(issue, {"1": ODDS})
            eu._sfc_last.pop(issue, None)
            eu._sfc_last[issue] = {"at": time.time(), "rows": {"1": ODDS}}
            out = eu._load_sfc_last(issue)
        self.assertEqual(out["1"]["d"], ODDS["d"])
        eu._sfc_last.pop(issue, None)


class ProxyConfigTest(unittest.TestCase):
    """500 必须走显式配置的大陆中转，不能读系统代理/环境变量。"""

    def test_explicit_proxy_wins(self):
        with patch.object(eu.settings, "eu_odds_proxy", "http://eu:3128"), \
                patch.object(eu.settings, "sporttery_proxy", "http://sp:3128"):
            self.assertEqual(eu._proxy_url(), "http://eu:3128")

    def test_falls_back_to_sporttery_proxy(self):
        with patch.object(eu.settings, "eu_odds_proxy", ""), \
                patch.object(eu.settings, "sporttery_proxy", "http://sp:3128"):
            self.assertEqual(eu._proxy_url(), "http://sp:3128")

    def test_empty_proxy_means_direct(self):
        with patch.object(eu.settings, "eu_odds_proxy", ""), \
                patch.object(eu.settings, "sporttery_proxy", ""):
            self.assertEqual(eu._proxy_url(), "")


if __name__ == "__main__":
    unittest.main()
