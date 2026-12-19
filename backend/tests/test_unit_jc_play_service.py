# -*- coding: utf-8 -*-
"""竞彩单场五项玩法概率单测（纯函数，不碰 DB / 网络 / DeepSeek）。"""
import unittest

from app.services import jc_play_service as j


def _sum(opts):
    return sum(o["prob"] for o in opts)


def _by_key(opts):
    return {o["key"]: o["prob"] for o in opts}


EASY = {
    "win_home": 0.82, "win_draw": 0.13, "win_away": 0.05,
    "lambda_home": 2.4, "lambda_away": 0.6, "handicap": "主让2球",
}
HARD = {
    "win_home": 0.40, "win_draw": 0.28, "win_away": 0.32,
    "lambda_home": 1.45, "lambda_away": 1.30, "handicap": "主让0球",
}
JC_EASY = {"had": {"h": 1.25, "d": 5.2, "a": 9.0,
                   "devig": [0.80, 0.14, 0.06]}}
JC_HARD = {"had": {"h": 2.35, "d": 3.3, "a": 3.0,
                   "devig": [0.39, 0.28, 0.33]},
           "hhad": {"line": -1, "side": "home"}}
# 新门槛（2026-12-19）：只有难度分 ≥0.90 才复式；HARD 基础分约 0.89，
# 必须再带上这些极端但合法的赛前信息才够「高」。
HARD_CTX = dict(
    injuries_text="伤停名单\n主队: A|B|C|D\n客队: E|F|G|H",
    lineups_text="暂无确认首发",
    context={"rest_days_home": 0, "rest_days_away": 5,
             "xg5_home": 1.5, "xg5_away": 1.5,
             "h2h": [{"result": "W"}, {"result": "D"}, {"result": "L"}]},
    home_stats="5胜3平2负", away_stats="5胜3平2负",
    home_standings="排名3", away_standings="排名3")


class DistributionTest(unittest.TestCase):
    def test_had_matches_jc_market_when_available(self):
        p = j.build_plays(HARD, JC_HARD)
        probs = _by_key(p["had"]["options"])
        self.assertEqual(p["anchor"], "jc")
        self.assertAlmostEqual(_sum(p["had"]["options"]), 1.0, places=6)
        self.assertAlmostEqual(probs["home"], 0.39, places=4)
        self.assertAlmostEqual(probs["draw"], 0.28, places=4)
        self.assertAlmostEqual(probs["away"], 0.33, places=4)

    def test_had_is_unavailable_without_upstream_odds(self):
        # 实盘上游没返回胜平负 = 显示无，不能拿模型概率顶替。
        p = j.build_plays(HARD)
        self.assertEqual(p["anchor"], "model")
        self.assertEqual(p["had"]["options"], [])
        self.assertFalse(p["had"]["available"])
        self.assertEqual(p["had"]["reason"], "upstream_had_missing")
        self.assertIsNone(p["had"]["combo"])
        # 2026-12-17 用户口径：缺胜平负只写「无」，不再解释上游/模型。
        self.assertEqual(p["note"], "胜平负：无。")
        # 其余四项仍有数据，不能因为胜平负缺失把整张卡丢掉。
        for key in ("hhad", "ttg", "crs", "hafu"):
            self.assertTrue(p[key]["options"], key)

    def test_allow_model_had_is_explicit_for_history_replay(self):
        p = j.build_plays(HARD, allow_model_had=True)
        probs = _by_key(p["had"]["options"])
        self.assertTrue(p["had"]["available"])
        self.assertEqual(p["anchor"], "model")
        self.assertAlmostEqual(probs["home"], 0.40, places=4)
        self.assertAlmostEqual(probs["draw"], 0.28, places=4)
        self.assertAlmostEqual(probs["away"], 0.32, places=4)

    def test_had_market_can_be_derived_from_odds(self):
        p = j.build_plays(HARD, {"had": {"h": 2.0, "d": 4.0, "a": 4.0}})
        probs = _by_key(p["had"]["options"])
        self.assertEqual(p["anchor"], "jc")
        self.assertAlmostEqual(probs["home"], 0.50, places=4)
        self.assertAlmostEqual(probs["draw"], 0.25, places=4)
        self.assertAlmostEqual(probs["away"], 0.25, places=4)

    def test_hhad_uses_jc_line(self):
        p = j.build_plays(HARD, JC_HARD)
        self.assertEqual(p["hhad"]["line"], -1.0)
        self.assertEqual(p["hhad"]["line_source"], "jc")
        self.assertIn("主队让1球", p["hhad"]["line_text"])
        self.assertAlmostEqual(_sum(p["hhad"]["options"]), 1.0, places=6)

    def test_hhad_positive_line_means_home_receives(self):
        p = j.build_plays(HARD, {"hhad": {"line": 1, "side": "away"}})
        self.assertEqual(p["hhad"]["line"], 1.0)
        self.assertIn("主队受让1球", p["hhad"]["line_text"])

    def test_hhad_falls_back_to_model(self):
        p = j.build_plays(EASY)
        self.assertEqual(p["hhad"]["line_source"], "model")
        self.assertIn("模型参考", p["hhad"]["line_text"])

    def test_hhad_blends_market_probs_when_odds_available(self):
        # 纯模型（只有让球线、没有让球赔率）
        pure = j.build_plays(HARD, {"had": JC_HARD["had"],
                                    "hhad": {"line": -1}})
        self.assertEqual(pure["hhad"]["market_weight"], 0.0)
        pure_probs = _by_key(pure["hhad"]["options"])
        # 同一场有竞彩让球赔率 -> 50/50 融合
        odds = {"h": 3.2, "d": 3.4, "a": 2.1}
        blend = j.build_plays(HARD, {"had": JC_HARD["had"],
                                     "hhad": {"line": -1, **odds}})
        self.assertEqual(blend["hhad"]["market_weight"],
                         j.HHAD_MARKET_WEIGHT)
        inv = [1.0 / odds[k] for k in ("h", "d", "a")]
        total = sum(inv)
        market = [x / total for x in inv]
        w = j.HHAD_MARKET_WEIGHT
        got = _by_key(blend["hhad"]["options"])
        for i, key in enumerate(("home", "draw", "away")):
            want = (1 - w) * pure_probs[key] + w * market[i]
            self.assertAlmostEqual(got[key], want, places=3, msg=key)
        self.assertAlmostEqual(_sum(blend["hhad"]["options"]), 1.0, places=3)

    def test_hhad_blend_requires_official_line(self):
        # 有让球赔率但没给官方让球线：线是模型猜的，不能拿市场概率混。
        p = j.build_plays(HARD, {"had": JC_HARD["had"],
                                 "hhad": {"h": 3.2, "d": 3.4, "a": 2.1}})
        self.assertEqual(p["hhad"]["line_source"], "model")
        self.assertEqual(p["hhad"]["market_weight"], 0.0)

    def test_ttg_sums_one_and_has_eight_buckets(self):
        p = j.build_plays(HARD, JC_HARD)
        self.assertEqual(len(p["ttg"]["options"]), 8)
        self.assertEqual([o["key"] for o in p["ttg"]["options"]],
                         ["0", "1", "2", "3", "4", "5", "6", "7+"])
        self.assertAlmostEqual(_sum(p["ttg"]["options"]), 1.0, places=3)

    def test_calibrated_lambdas_match_over25_head_and_keep_ratio(self):
        lh, la = 2.4, 0.6
        p_over = j._over25(lh, la)
        ch, ca = j._calibrate_lambdas(lh, la, p_over)
        self.assertAlmostEqual(ch / ca, lh / la, places=6)
        self.assertAlmostEqual(j._over25(ch, ca), p_over, places=4)
        # 调高 over25 -> 总进球 λ 变大；调低 -> 变小
        hi = j._calibrate_lambdas(lh, la, 0.80)
        lo = j._calibrate_lambdas(lh, la, 0.30)
        self.assertGreater(hi[0] + hi[1], lh + la)
        self.assertLess(lo[0] + lo[1], lh + la)
        # 缺失/非法值不动 λ
        self.assertEqual(j._calibrate_lambdas(lh, la, None), (lh, la))
        self.assertEqual(j._calibrate_lambdas(lh, la, 1.2), (lh, la))

    def test_over25_head_changes_ttg_not_had_for_global(self):
        low = j.build_plays({**HARD, "over25_prob": 0.35}, JC_HARD,
                            model_group="GLOBAL")
        high = j.build_plays({**HARD, "over25_prob": 0.75}, JC_HARD,
                             model_group="GLOBAL")

        def over3(p):
            return sum(o["prob"] for o in p["ttg"]["options"]
                       if o["key"] in ("3", "4", "5", "6", "7+"))

        self.assertGreater(over3(high), over3(low))
        self.assertEqual(_by_key(low["had"]["options"]),
                         _by_key(high["had"]["options"]))

    def test_lambda_calibration_only_for_global(self):
        base = j.build_plays(HARD, JC_HARD)
        league = j.build_plays({**HARD, "over25_prob": 0.9}, JC_HARD,
                               model_group="L_10")
        glob = j.build_plays({**HARD, "over25_prob": 0.9}, JC_HARD,
                             model_group="GLOBAL")
        self.assertEqual(_by_key(base["ttg"]["options"]),
                         _by_key(league["ttg"]["options"]))
        self.assertNotEqual(_by_key(base["ttg"]["options"]),
                            _by_key(glob["ttg"]["options"]))

    def test_crs_always_two_scores(self):
        for xgb, jc in ((EASY, JC_EASY), (HARD, JC_HARD), (HARD, None)):
            p = j.build_plays(xgb, jc)
            self.assertEqual(len(p["crs"]["options"]), 2)
            self.assertEqual(p["crs"]["combo"]["label"], "波胆 2 选")
            self.assertEqual(len(p["crs"]["combo"]["keys"]), 2)

    def test_hafu_nine_cells_and_ft_marginal_matches_had(self):
        p = j.build_plays(HARD, JC_HARD)
        opts = p["hafu"]["options"]
        self.assertEqual(len(opts), 9)
        # 每个格子四舍五入到 4 位，9 格合计只保证到 3 位
        self.assertAlmostEqual(_sum(opts), 1.0, places=3)
        probs = _by_key(opts)
        had = _by_key(p["had"]["options"])
        for ft in ("home", "draw", "away"):
            got = sum(probs[f"{ht}_{ft}"] for ht in ("home", "draw", "away"))
            self.assertAlmostEqual(got, had[ft], places=3)


class ComboTest(unittest.TestCase):
    def test_strong_favorite_has_no_combo_except_crs(self):
        p = j.build_plays(EASY, JC_EASY)
        self.assertNotEqual(p["difficulty"]["label"], "高")
        for key in ("had", "hhad", "ttg", "hafu"):
            self.assertIsNone(p[key]["combo"], key)
        self.assertIsNotNone(p["crs"]["combo"])

    def test_strong_favorite_stays_single_even_if_difficulty_high(self):
        # 模型认为很接近、市场却是 80% 主胜：难度分可以被伤停/均衡数据推到「高」，
        # 但最大赛果 80% ≥55%，仍然不做复式 —— 强弱够分明。
        p = j.build_plays(HARD, JC_EASY, **HARD_CTX)
        self.assertEqual(p["difficulty"]["label"], "高")
        self.assertGreaterEqual(p["difficulty"]["favorite"], j.COMBO_MAX_FAV)
        for key in ("had", "hhad", "ttg", "hafu"):
            self.assertIsNone(p[key]["combo"], key)
        self.assertIsNotNone(p["crs"]["combo"])

    def test_medium_match_gets_no_combo_under_new_threshold(self):
        # 难度分约 0.89 < 0.90：按用户 2026-12-19 口径，不能出复式。
        p = j.build_plays(HARD, JC_HARD)
        self.assertNotEqual(p["difficulty"]["label"], "高")
        for key in ("had", "hhad", "ttg", "hafu"):
            self.assertIsNone(p[key]["combo"], key)

    def test_single_option_over_62pct_gets_no_combo(self):
        # 让球线很深时某个选项可能 80%+，2 选复式没有意义
        p = j.build_plays(HARD, {"hhad": {"line": -2, "side": "home"}},
                          **HARD_CTX)
        top = max(o["prob"] for o in p["hhad"]["options"])
        if top >= j.COMBO_MAX_TOP:
            self.assertIsNone(p["hhad"]["combo"])
        else:
            self.assertIsNotNone(p["hhad"]["combo"])

    def test_close_match_gets_two_choice_combos(self):
        p = j.build_plays(HARD, JC_HARD, **HARD_CTX)
        self.assertEqual(p["difficulty"]["label"], "高")
        for key in ("had", "hhad", "ttg", "hafu"):
            combo = p[key]["combo"]
            self.assertIsNotNone(combo, key)
            self.assertEqual(len(combo["keys"]), 2, key)
            self.assertGreaterEqual(combo["probability"], 0.0)
            self.assertLessEqual(combo["probability"], 1.0)

    def test_combo_probability_is_sum_of_picked(self):
        p = j.build_plays(HARD, JC_HARD, **HARD_CTX)
        probs = _by_key(p["had"]["options"])
        combo = p["had"]["combo"]
        self.assertAlmostEqual(combo["probability"],
                               sum(probs[k] for k in combo["keys"]), places=4)

    def test_combo_takes_top_two_by_probability(self):
        # 2026-12-19 用户澄清：双选不强制包含平/让平，按概率取前二。
        p = j.build_plays(HARD, JC_HARD, **HARD_CTX)
        for key in ("had", "hhad"):
            opts = p[key]["options"]
            combo = p[key]["combo"]
            self.assertIsNotNone(combo, key)
            top2 = sorted(opts, key=lambda o: -o["prob"])[:2]
            self.assertEqual(set(combo["keys"]),
                             {o["key"] for o in top2}, key)

    def test_combo_may_skip_draw(self):
        # 市场 HAD 39/28/33：概率前二是主胜+客胜，双选就该是「胜负」，
        # 不能为了包含平局去选概率更低的一对。
        p = j.build_plays(HARD, JC_HARD, **HARD_CTX)
        combo = p["had"]["combo"]
        self.assertEqual(combo["keys"], ["home", "away"])
        self.assertEqual(combo["label"], "胜负复式")

    def test_no_guarantee_wording(self):
        text = str(j.build_plays(HARD, JC_HARD))
        for word in ("包赢", "稳赢", "必中", "稳赚", "保证"):
            self.assertNotIn(word, text)


class DifficultyTest(unittest.TestCase):
    def test_more_context_and_injuries_raise_difficulty(self):
        base = j.build_plays(HARD, JC_HARD)
        full = j.build_plays(
            HARD, JC_HARD,
            injuries_text="伤停名单\n主队: A|B|C\n客队: D|E",
            lineups_text="暂无确认首发",
            context={"rest_days_home": 3, "rest_days_away": 7,
                     "xg5_home": 1.5, "xg5_away": 1.4,
                     "h2h": [{"result": "W"}, {"result": "D"}, {"result": "L"}]},
            home_stats="5胜3平2负", away_stats="4胜4平2负",
            home_standings="排名3", away_standings="排名5",
        )
        self.assertGreater(full["difficulty"]["score"], base["difficulty"]["score"])
        self.assertIn("伤停 5 人", full["difficulty"]["reason"])
        self.assertIn("首发未确认", full["difficulty"]["reason"])

    def test_missing_factors_are_skipped_not_zero(self):
        # 「无」= 没抓到，不能当成“状态为零/没有伤停”把难度压低
        p = j.build_plays(HARD, JC_HARD, injuries_text="伤停获取失败",
                          home_stats="无", away_stats="无",
                          home_standings="无积分榜数据", away_standings="无积分榜数据",
                          context={})
        f = p["difficulty"]["factors"]
        self.assertIsNone(f["injury_factor"])
        self.assertIsNone(f["form_balance"])
        self.assertIsNone(f["rank_balance"])
        self.assertIsNone(f["rest_factor"])
        self.assertIsNone(f["xg_balance"])
        self.assertIsNone(f["h2h_balance"])

    def test_difficulty_model_entropy_uses_raw_model(self):
        # 市场锚定后，难度里的「模型熵」仍是原始 XGB 概率，不能拿市场概率再算一遍
        p = j.build_plays(HARD, JC_EASY)  # 模型 40/28/32，市场 80/14/6
        self.assertEqual(p["anchor"], "jc")
        self.assertAlmostEqual(
            p["difficulty"]["factors"]["model_entropy"],
            round(j._entropy3([0.40, 0.28, 0.32]), 3), places=3)
        self.assertAlmostEqual(
            p["difficulty"]["factors"]["market_entropy"],
            round(j._entropy3([0.80, 0.14, 0.06]), 3), places=3)

    def test_away_favorite_gets_bonus(self):
        # 镜像对阵：概率/市场的熵和热门差距完全相同，只差「客队是热门」这 0.03
        home_fav = j.build_plays(
            {**HARD, "win_home": 0.43, "win_draw": 0.27, "win_away": 0.30},
            {"had": {"devig": [0.43, 0.27, 0.30]}})
        away_fav = j.build_plays(
            {**HARD, "win_home": 0.30, "win_draw": 0.27, "win_away": 0.43},
            {"had": {"devig": [0.30, 0.27, 0.43]}})
        self.assertGreater(away_fav["difficulty"]["score"],
                           home_fav["difficulty"]["score"])

    def test_low_difficulty_exposes_no_combo_flag(self):
        p = j.build_plays(EASY, JC_EASY)
        self.assertFalse(p["difficulty"]["combo"])


class HelperTest(unittest.TestCase):
    def test_count_injuries(self):
        self.assertEqual(j._count_injuries("伤停名单\n主队: A|B\n客队: C"), (3, True))
        self.assertEqual(j._count_injuries("暂无伤停数据"), (0, True))
        self.assertEqual(j._count_injuries("获取失败"), (0, False))
        self.assertEqual(j._count_injuries(None), (0, False))

    def test_form_strength(self):
        self.assertAlmostEqual(j._form_strength("5胜3平2负 进15球"), 18 / 30)
        self.assertIsNone(j._form_strength("无"))
        self.assertIsNone(j._form_strength(None))

    def test_rank(self):
        self.assertEqual(j._rank("排名3 积20分"), 3)
        self.assertIsNone(j._rank("无积分榜数据"))

    def test_h2h_balance(self):
        self.assertAlmostEqual(j._h2h_balance(
            [{"result": "W"}, {"result": "D"}, {"result": "L"}]), 1.0)
        self.assertAlmostEqual(j._h2h_balance(
            [{"result": "W"}, {"result": "W"}, {"result": "W"}]), 0.0)
        self.assertIsNone(j._h2h_balance([]))

    def test_market_had_devig_or_odds(self):
        got = j._market_had({"had": {"devig": [0.5, 0.3, 0.2]}})
        self.assertAlmostEqual(sum(got), 1.0)
        got = j._market_had({"had": {"h": 2.0, "d": 4.0, "a": 4.0}})
        self.assertAlmostEqual(got[0], 0.5)
        self.assertIsNone(j._market_had(None))
        self.assertIsNone(j._market_had({"had": {"devig": [None, None, None]}}))

    def test_market_hhad_devig_or_odds(self):
        got = j._market_hhad({"hhad": {"devig": [0.4, 0.3, 0.3]}})
        self.assertAlmostEqual(sum(got), 1.0)
        self.assertAlmostEqual(got[1], 0.3)
        got = j._market_hhad({"hhad": {"h": 3.0, "d": 3.0, "a": 3.0}})
        self.assertAlmostEqual(got[0], 1 / 3)
        self.assertIsNone(j._market_hhad(None))
        self.assertIsNone(j._market_hhad({"hhad": {"line": -1}}))
        self.assertIsNone(j._market_hhad(
            {"hhad": {"devig": [None, None, None]}}))


class DegradeTest(unittest.TestCase):
    def test_empty_input_does_not_raise(self):
        p = j.build_plays({})
        for key in ("had", "hhad", "ttg", "crs", "hafu"):
            self.assertIn(key, p)
        self.assertEqual(len(p["crs"]["options"]), 2)

    def test_zero_lambdas_fall_back(self):
        p = j.build_plays({"win_home": 0, "win_draw": 0, "win_away": 0,
                           "lambda_home": 0, "lambda_away": 0},
                          allow_model_had=True)
        self.assertAlmostEqual(_sum(p["had"]["options"]), 1.0, places=6)


if __name__ == "__main__":
    unittest.main()
