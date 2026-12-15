# -*- coding: utf-8 -*-
"""竞彩单关标记单测：原始 poolList[].bettingSingle/single → 接口字段。

不碰赛事接口、不碰 DB：只喂一份最小 raw payload，验证 _build_payload 的映射。
"""
import unittest
from unittest.mock import patch

from app.api import jc


def _pool(h=1.5, d=4.0, a=6.0, **extra):
    p = {"h": h, "d": d, "a": a, "updateDate": "2026-12-09", "updateTime": "10:00:00"}
    p.update(extra)
    return p


def _match(num, had=True, hhad=True, single=()):
    """single 里放 'had'/'hhad'，表示对应 poolList 的 bettingSingle=1。"""
    pool_list = []
    for code, name in (("HAD", "had"), ("HHAD", "hhad")):
        item = {"poolCode": code, "bettingSingle": 1 if name in single else 0,
                "single": 0}
        pool_list.append(item)
    return {
        "matchNumStr": num,
        "leagueAbbName": "欧冠",
        "homeTeamAbbName": "主队",
        "awayTeamAbbName": "客队",
        "homeTeamCode": "HOM",
        "awayTeamCode": "AWY",
        "matchDate": "2026-12-09",
        "matchTime": "20:00:00",
        "matchStatus": "Selling",
        "sellStatus": 1,
        "homeRank": "1",
        "awayRank": "2",
        "had": _pool() if had else {},
        "hhad": _pool(2.1, 3.4, 2.8, goalLine="-1") if hhad else {},
        "poolList": pool_list,
    }


def _raw(matches):
    return {"value": {"lastUpdateTime": "2026-12-09 10:00:00",
                      "matchInfoList": [{"businessDate": "2026-12-09",
                                         "weekday": "周三",
                                         "subMatchList": matches}]}}


class PoolSingleFlagsTest(unittest.TestCase):
    def test_betting_single_and_single_fallback(self):
        m = _match("周三009", single=("had",))
        self.assertEqual(jc._pool_single_flags(m), {"HAD": True, "HHAD": False})

        # 官方计算器读 single；bettingSingle 缺失时不能漏
        m = _match("周三010")
        for p in m["poolList"]:
            if p["poolCode"] == "HHAD":
                p["single"] = "1"
        self.assertEqual(jc._pool_single_flags(m), {"HAD": False, "HHAD": True})

        # 字符串 0 不能被 bool('0') 当真
        m = _match("周三011")
        for p in m["poolList"]:
            p["bettingSingle"] = "0"
            p["single"] = "0"
        self.assertEqual(jc._pool_single_flags(m), {"HAD": False, "HHAD": False})

    def test_missing_pool_list(self):
        self.assertEqual(jc._pool_single_flags({}), {})


class BuildPayloadSingleTest(unittest.TestCase):
    def _payload(self, raw):
        with patch.object(jc, "_fetch_raw_cached", return_value=raw), \
                patch.object(jc, "_resolve_fixture_ids"), \
                patch.object(jc.eu_odds_service, "attach"), \
                patch.object(jc.pick_service, "public_stats", return_value={}), \
                patch.object(jc.pick_service, "build_picks", return_value=[]):
            return jc._build_payload()

    def test_had_single_marked(self):
        d = self._payload(_raw([_match("周三009", single=("had",))]))
        m = d["days"][0]["matches"][0]
        self.assertIs(m["had"]["single"], True)
        self.assertIs(m["hhad"]["single"], False)
        self.assertIs(m["single"], True)
        self.assertEqual(m["single_pools"], ["had"])

    def test_hhad_single_marked(self):
        d = self._payload(_raw([_match("周三010", single=("hhad",))]))
        m = d["days"][0]["matches"][0]
        self.assertIs(m["had"]["single"], False)
        self.assertIs(m["hhad"]["single"], True)
        self.assertIs(m["single"], True)
        self.assertEqual(m["single_pools"], ["hhad"])

    def test_both_pools_single(self):
        d = self._payload(_raw([_match("周三011", single=("had", "hhad"))]))
        m = d["days"][0]["matches"][0]
        self.assertEqual(m["single_pools"], ["had", "hhad"])

    def test_no_single(self):
        d = self._payload(_raw([_match("周三012")]))
        m = d["days"][0]["matches"][0]
        self.assertIs(m["had"]["single"], False)
        self.assertIs(m["hhad"]["single"], False)
        self.assertIs(m["single"], False)
        self.assertEqual(m["single_pools"], [])

    def test_flag_without_pool_is_not_single(self):
        # 池子没开（had 为 {}）时，即使 poolList 标了 1 也不能算单关：
        # 没有赔率就下不了注，前端标「单」会误导。
        d = self._payload(_raw([_match("周三013", had=False, single=("had",))]))
        m = d["days"][0]["matches"][0]
        self.assertIsNone(m["had"])
        self.assertIs(m["single"], False)
        self.assertEqual(m["single_pools"], [])


if __name__ == "__main__":
    unittest.main()
