# -*- coding: utf-8 -*-
"""胜负14复盘/票面纯函数单测：价格区间 DP、中奖注数、LLM 校验、错因标签、赔率口径。"""
import json
import unittest
from datetime import datetime, timedelta
from unittest import mock

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.services import sfc_review_service as svc


def _rows(prefix="had", odds=(2.0, 3.4, 3.8)):
    return [{"no": i + 1, "fixture_id": 1000 + i,
             f"{prefix}_h": odds[0], f"{prefix}_d": odds[1], f"{prefix}_a": odds[2]}
            for i in range(14)]


class TicketDPTest(unittest.TestCase):
    def test_requires_14_matches(self):
        with self.assertRaises(ValueError):
            svc.build_ticket([[0.5, 0.3, 0.2]] * 13)

    def test_target_is_always_14_no_early_stop(self):
        # 用户口径：目标期望永远是 14/14，不许“够某个较低目标就买最便宜的”。
        probs = [[0.90, 0.05, 0.05] for _ in range(14)]
        t = svc.build_ticket(probs)
        self.assertEqual(t["target_hits"], 14.0)
        self.assertEqual(t["mode"], "max_coverage_at_cap")
        self.assertLess(t["expected_hits"], 14.0)   # 256 注兜不满 14 场
        self.assertGreater(t["cost"], svc.BUDGET_MIN)  # 不提前收手
        self.assertLessEqual(t["cost"], svc.BUDGET_MAX)
        # 5 场三选 + 9 场单挑 = 243 注，是 256 注内期望覆盖最高的组合
        self.assertEqual(t["notes"], 243)
        self.assertEqual(t["cost"], 486)
        self.assertAlmostEqual(t["expected_hits"], 13.1)
        self.assertEqual(t["n_double"] + t["n_triple"] + t["n_single"], 14)
        self.assertEqual(t["notes"], 2 ** t["n_double"] * 3 ** t["n_triple"])

    def test_hard_slate_caps_at_budget(self):
        probs = [[1 / 3, 1 / 3, 1 / 3] for _ in range(14)]
        t = svc.build_ticket(probs)
        self.assertEqual(t["mode"], "max_coverage_at_cap")
        self.assertLessEqual(t["cost"], svc.BUDGET_MAX)
        self.assertLessEqual(t["notes"], svc.MAX_NOTES)
        # 243 注（5 场三选 + 9 场单挑）= 期望 8.0 场，是 256 注以内的最高覆盖
        self.assertEqual(t["notes"], 243)
        self.assertEqual(t["cost"], 486)
        self.assertAlmostEqual(t["expected_hits"], 8.0)

    def test_face_and_per_match_consistent(self):
        probs = [[0.6, 0.25, 0.15], [0.4, 0.35, 0.25]] * 7
        t = svc.build_ticket(probs)
        parts = t["face"].split("/")
        self.assertEqual(len(parts), 14)
        notes = 1
        for pm, face in zip(t["per_match"], parts):
            self.assertEqual(sorted(face), sorted(pm["selection"]))
            self.assertEqual(len(face), pm["k"])
            notes *= pm["k"]
        self.assertEqual(notes, t["notes"])
        self.assertEqual(t["cost"], notes * svc.NOTE_PRICE)
        self.assertTrue(all(set(x) <= set(svc.SYM) for x in parts))


class SettleTest(unittest.TestCase):
    def _ticket(self, ks):
        per_match, face = [], []
        for i, k in enumerate(ks):
            sel = ["3", "1", "0"][:k]
            per_match.append({"match_no": i + 1, "k": k, "selection": sel})
            face.append("".join(sel))
        notes = 1
        for k in ks:
            notes *= k
        return {"notes": notes, "cost": notes * 2, "face": "/".join(face),
                "per_match": per_match}

    def test_14_hits_one_first_plus_one_per_extra_selection(self):
        t = self._ticket([2] * 6 + [1] * 8)
        actual = ["3"] * 14
        r = svc._settle(t, actual, 500000.0, 10000.0)
        self.assertEqual(r["actual_hits"], 14)
        self.assertEqual(r["first_notes"], 1)
        # 只错一场：只能把 6 场双选中的一场换成另一个选项，其余场必须全对。
        self.assertEqual(r["second_notes"], 6)
        self.assertAlmostEqual(r["prize_amount"], 500000.0 + 6 * 10000.0)

    def test_13_hits_second_notes_equal_missed_match_choices(self):
        t = self._ticket([2] * 6 + [1] * 8)
        actual = ["3"] * 13 + ["0"]   # 第 14 场单挑主胜，实际客胜
        r = svc._settle(t, actual, 500000.0, 10000.0)
        self.assertEqual(r["actual_hits"], 13)
        self.assertEqual(r["first_notes"], 0)
        # 漏掉的第 14 场是单挑 → 只有 1 注二等；其余 13 场必须全对。
        self.assertEqual(r["second_notes"], 1)
        self.assertAlmostEqual(r["prize_amount"], 1 * 10000.0)

    def test_13_hits_missing_prize_amount_stays_none(self):
        t = self._ticket([2, 1] + [1] * 12)
        actual = ["3"] * 14
        r = svc._settle(t, actual, None, None)
        self.assertEqual(r["first_notes"], 1)
        self.assertIsNone(r["prize_amount"])

    def test_12_hits_no_prize(self):
        t = self._ticket([2] * 6 + [1] * 8)
        actual = ["3"] * 12 + ["0", "0"]
        r = svc._settle(t, actual, 500000.0, 10000.0)
        self.assertEqual(r["actual_hits"], 12)
        self.assertEqual(r["first_notes"], 0)
        self.assertEqual(r["second_notes"], 0)
        self.assertEqual(r["prize_level"], "未中奖")

    def test_unsettled_when_result_missing(self):
        t = self._ticket([1] * 14)
        r = svc._settle(t, ["3"] * 13 + [None], 1.0, 1.0)
        self.assertFalse(r["settled"])
        self.assertIsNone(r["actual_hits"])


class ClosingOddsTest(unittest.TestCase):
    """复盘固定收盘赔率口径：prob_* 是模型概率，不能冒充收盘价。"""

    def setUp(self):
        self._p = mock.patch.object(svc, "_ensure_once")
        self._p.start()

    def tearDown(self):
        self._p.stop()

    def test_prob_rows_are_ignored(self):
        rows = _rows("had")
        for r in rows:
            r.update(prob_home=0.9, prob_draw=0.05, prob_away=0.05)
        out = svc.load_closing_odds("x", rows=rows, allow_api=False)
        self.assertEqual(out["src"], "jc")
        self.assertNotAlmostEqual(out["probs"][0][0], 0.9)

    def test_had_rows_used(self):
        out = svc.load_closing_odds("x", rows=_rows("had"), allow_api=False)
        self.assertEqual(out["src"], "jc")
        self.assertEqual(len(out["probs"]), 14)

    def test_mkt_fallback(self):
        rows = _rows("mkt")
        for r in rows:
            r.update(had_h=None, had_d=None, had_a=None)
        out = svc.load_closing_odds("x", rows=rows, allow_api=False)
        self.assertEqual(out["src"], "mkt")

    def test_missing_rows_reported(self):
        rows = _rows("had")
        rows[7]["had_h"] = None
        out = svc.load_closing_odds("x", rows=rows, allow_api=False)
        self.assertIsNone(out["probs"])
        self.assertEqual(out["missing_nos"], [8])
        self.assertIn("第 8 场", out["error"])

    def test_incomplete_issue_reports_missing_numbers(self):
        rows = _rows("had")[:10]
        out = svc.load_closing_odds("x", rows=rows, allow_api=False)
        self.assertIsNone(out["probs"])
        self.assertEqual(out["missing_nos"], [11, 12, 13, 14])


def _pred_row(fid, p=(0.5, 0.3, 0.2), lh=1.5, la=1.1, top3=None, updated=None,
              created=None):
    return {"fixture_id": fid, "win_home": p[0], "win_draw": p[1],
            "win_away": p[2], "lambda_home": lh, "lambda_away": la,
            "top3_scores": top3, "updated_at": updated, "created_at": created}


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def mappings(self):
        return self

    def all(self):
        return self._rows


class _FakeDB:
    def __init__(self, rows):
        self.rows = rows

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, *a, **kw):
        return _FakeResult(self.rows)


class PredictionProbsTest(unittest.TestCase):
    """本期复式只读按钮 predictions；缺预测时最多允许 1 场赛事盘补位。"""

    def _run(self, rows, preds, sale_end=None):
        with mock.patch.object(svc, "_ensure_once"), \
                mock.patch.object(svc, "SessionLocal", lambda: _FakeDB(preds)):
            return svc.load_prediction_probs("x", rows=rows, sale_end=sale_end)

    def test_all_predictions_used(self):
        rows = _rows("had")
        preds = [_pred_row(r["fixture_id"]) for r in rows]
        out = self._run(rows, preds)
        self.assertIsNone(out["error"])
        self.assertEqual(out["src"], "pred")
        self.assertEqual(out["coverage"], 14)
        self.assertEqual(out["pred_coverage"], 14)
        self.assertEqual(out["fallback_nos"], [])
        self.assertAlmostEqual(sum(out["probs"][0]), 1.0)

    def test_one_missing_falls_back_to_jc(self):
        rows = _rows("had")
        preds = [_pred_row(r["fixture_id"]) for r in rows if r["no"] != 8]
        out = self._run(rows, preds)
        self.assertIsNone(out["error"])
        self.assertEqual(out["fallback_nos"], [8])
        self.assertEqual(out["pred_coverage"], 13)
        self.assertIn("+jc(1)", out["src"])

    def test_two_missing_refuses_ticket(self):
        rows = _rows("had")
        preds = [_pred_row(r["fixture_id"]) for r in rows if r["no"] not in (8, 9)]
        out = self._run(rows, preds)
        self.assertIsNone(out["probs"])
        self.assertEqual(out["missing_nos"], [8, 9])
        self.assertEqual(out["pred_coverage"], 12)
        self.assertIn("8,9", out["error"])

    def test_broken_draw_head_uses_lambda(self):
        rows = _rows("had")
        preds = [_pred_row(r["fixture_id"]) for r in rows]
        preds[0] = _pred_row(rows[0]["fixture_id"], p=(0.55, 0.10, 0.35),
                             lh=1.6, la=1.0)
        out = self._run(rows, preds)
        self.assertIsNone(out["error"])
        self.assertEqual(out["lam_nos"], [1])
        self.assertIn("+lam(1)", out["src"])
        self.assertGreater(out["probs"][0][1], 0.15)

    def test_broken_head_without_lambda_marks_weak(self):
        rows = _rows("had")
        preds = [_pred_row(r["fixture_id"]) for r in rows]
        preds[0] = _pred_row(rows[0]["fixture_id"], p=(0.55, 0.10, 0.35),
                             lh=None, la=None)
        out = self._run(rows, preds)
        self.assertIsNone(out["error"])
        self.assertEqual(out["weak_nos"], [1])
        self.assertEqual(out["src"], "pred")

    def test_top3_draw_mass_triggers_lambda(self):
        rows = _rows("had")
        preds = [_pred_row(r["fixture_id"]) for r in rows]
        preds[0] = _pred_row(rows[0]["fixture_id"], p=(0.45, 0.25, 0.30),
                             lh=1.6, la=1.0,
                             top3='[{"score": "1-1", "prob": 0.30}]')
        out = self._run(rows, preds)
        self.assertEqual(out["lam_nos"], [1])

    def test_no_predictions_reports_all_missing(self):
        out = self._run(_rows("had"), [])
        self.assertIsNone(out["probs"])
        self.assertEqual(out["missing_nos"], list(range(1, 15)))
        self.assertEqual(out["pred_coverage"], 0)
        self.assertIn("预测14", out["error"])

    def test_poisson_1x2_normalized(self):
        q = svc._poisson_1x2(1.5, 1.1)
        self.assertAlmostEqual(sum(q), 1.0)
        self.assertGreater(q[0], q[2])

    def test_late_predictions_after_sale_end_flagged(self):
        """首次预测晚于停售的场次必须单独标出来（26185 第 9/10 场）。"""
        rows = _rows("had")
        sale_end = datetime(2026, 12, 16, 22, 0)
        before = datetime(2026, 12, 16, 11, 45)
        after = datetime(2026, 12, 17, 10, 0)
        preds = [_pred_row(r["fixture_id"], created=before) for r in rows]
        preds[8] = _pred_row(rows[8]["fixture_id"], created=after)
        preds[9] = _pred_row(rows[9]["fixture_id"], created=after)
        out = self._run(rows, preds, sale_end=sale_end)
        self.assertIsNone(out["error"])
        self.assertEqual(out["late_pred_nos"], [9, 10])

    def test_prediction_exactly_at_sale_end_is_not_late(self):
        rows = _rows("had")
        sale_end = datetime(2026, 12, 16, 22, 0)
        preds = [_pred_row(r["fixture_id"], created=sale_end) for r in rows]
        out = self._run(rows, preds, sale_end=sale_end)
        self.assertEqual(out["late_pred_nos"], [])

    def test_late_flag_needs_sale_end(self):
        rows = _rows("had")
        preds = [_pred_row(r["fixture_id"],
                           created=datetime(2027, 1, 1)) for r in rows]
        out = self._run(rows, preds)
        self.assertEqual(out["late_pred_nos"], [])


class LlmValidationTest(unittest.TestCase):
    def test_filters_bad_match_no_bad_tag_empty_and_too_long(self):
        batch = [{"match_no": 1}, {"match_no": 2}]
        items = [
            {"match_no": 1, "summary": "没问题", "cause_tags": ["tactical", "bogus"]},
            {"match_no": 2, "summary": "", "cause_tags": []},
            {"match_no": 3, "summary": "越界场次", "cause_tags": []},
            {"match_no": 2, "summary": "太长" * 500, "cause_tags": []},
            "not-a-dict",
        ]
        out = svc._validate_llm(items, batch)
        self.assertEqual(list(out), [1])
        self.assertEqual(out[1]["tags"], ["tactical"])

    def test_parse_plain_json_array(self):
        self.assertEqual(svc._parse_json_array('[{"match_no": 1}]'),
                         [{"match_no": 1}])

    def test_parse_fenced_and_wrapped(self):
        fenced = '```json\n{"reviews": [{"match_no": 2, "summary": "x"}]}\n```'
        self.assertEqual(svc._parse_json_array(fenced),
                         [{"match_no": 2, "summary": "x"}])

    def test_parse_garbage_returns_none(self):
        self.assertIsNone(svc._parse_json_array("抱歉，我无法完成"))
        self.assertIsNone(svc._parse_json_array(""))


class TagTest(unittest.TestCase):
    def _facts(self, events):
        return {"events": events, "data_quality": {"events": bool(events) or True}}

    def test_red_card_own_goal_penalty_late_goal(self):
        m = {"review_type": svc.TYPE_SAVED, "actual_result": "3", "top_pick": "3",
             "facts": self._facts([
                 {"type": "Card", "detail": "Red Card", "min": 30},
                 {"type": "Goal", "detail": "Own Goal", "min": 40},
                 {"type": "Goal", "detail": "Penalty", "min": 50},
                 {"type": "Goal", "detail": "Normal Goal", "min": 90},
             ])}
        tags = svc._deterministic_tags(m)
        for t in ("red_card", "own_goal", "penalty", "late_goal"):
            self.assertIn(t, tags)
        self.assertNotIn("favorite_lost", tags)

    def test_draw_missed_only_on_miss(self):
        miss = {"review_type": svc.TYPE_MISS, "actual_result": "1", "top_pick": "3",
                "facts": self._facts([])}
        saved = {"review_type": svc.TYPE_SAVED, "actual_result": "1", "top_pick": "3",
                 "facts": self._facts([])}
        self.assertIn("draw_missed", svc._deterministic_tags(miss))
        self.assertNotIn("draw_missed", svc._deterministic_tags(saved))
        self.assertIn("favorite_lost", svc._deterministic_tags(saved))

    def test_data_gap_when_no_quality(self):
        m = {"review_type": svc.TYPE_MISS, "actual_result": "3", "top_pick": "3",
             "facts": {}}
        self.assertIn("data_gap", svc._deterministic_tags(m))

    def test_tags_unique(self):
        m = {"review_type": svc.TYPE_MISS, "actual_result": "0", "top_pick": "3",
             "facts": self._facts([
                 {"type": "Card", "detail": "Red Card", "min": 10},
                 {"type": "Card", "detail": "Red Card", "min": 20},
             ])}
        tags = svc._deterministic_tags(m)
        self.assertEqual(len(tags), len(set(tags)))


class HelperTest(unittest.TestCase):
    def test_devig_sums_to_one(self):
        q = svc._devig((2.0, 3.4, 3.8))
        self.assertAlmostEqual(sum(q), 1.0)
        self.assertGreater(q[0], q[1])

    def test_devig_rejects_bad_odds(self):
        self.assertIsNone(svc._devig((0.0, 3.0, 4.0)))
        self.assertIsNone(svc._devig((None, 3.0, 4.0)))
        self.assertIsNone(svc._devig((1.0, 3.0, 4.0)))

    def test_top_index_tie_prefers_home(self):
        self.assertEqual(svc._top_index([0.4, 0.4, 0.2]), 0)

    def test_jsonable_decimal_datetime(self):
        from decimal import Decimal
        from datetime import datetime
        v = svc._jsonable({"a": Decimal("1.5"), "b": datetime(2026, 12, 8, 21, 0)})
        self.assertEqual(v, {"a": 1.5, "b": "2026-12-08 21:00:00"})


class CurrentTicketTest(unittest.TestCase):
    """本期复式：没有 9 点锁，有预测就出票；p_all=14 场覆盖概率连乘。"""

    def setUp(self):
        self.rows = _rows("had")
        patches = [
            mock.patch.object(svc, "_ensure_once"),
            mock.patch.object(svc, "SessionLocal", return_value=_FakeDB([])),
            mock.patch.object(svc, "_issue_meta", return_value={
                "issue": "26180", "sale_end": None}),
            mock.patch.object(svc, "_match_rows", return_value=self.rows),
            mock.patch.object(svc, "_save_ticket"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _missing(self):
        return {"probs": None, "odds": None, "src": None, "coverage": 0,
                "pred_coverage": 0, "missing_nos": list(range(1, 15)),
                "fallback_nos": [], "lam_nos": [], "weak_nos": [],
                "pred_at": None, "error": "请先点『预测14』"}

    def test_missing_without_predictions(self):
        with mock.patch.object(svc, "load_prediction_probs",
                               return_value=self._missing()):
            out = svc.current_ticket("26180")
        self.assertEqual(out["status"], "missing")
        self.assertNotIn("ticket", out)
        self.assertNotIn("publish_at", out)
        self.assertNotIn("seconds_until", out)

    def test_ready_immediately_no_lock(self):
        probs = [[0.6, 0.25, 0.15] for _ in range(14)]
        odds = {"probs": probs, "odds": probs, "src": "pred", "coverage": 14,
                "pred_coverage": 14, "missing_nos": [], "fallback_nos": [],
                "lam_nos": [], "weak_nos": [], "pred_at": "2026-12-08 16:00:00",
                "error": None}
        with mock.patch.object(svc, "load_prediction_probs", return_value=odds):
            out = svc.current_ticket("26180")
        self.assertEqual(out["status"], "ready")
        self.assertNotIn("publish_at", out)
        self.assertNotIn("seconds_until", out)
        self.assertEqual(len(out["ticket"]["per_match"]), 14)
        self.assertEqual(out["ticket"]["cost"], out["ticket"]["notes"] * 2)
        self.assertGreaterEqual(out["ticket"]["cost"], svc.BUDGET_MIN)
        self.assertLessEqual(out["ticket"]["cost"], svc.BUDGET_MAX)
        self.assertGreater(out["ticket"]["p_all"], 0)
        self.assertLessEqual(out["ticket"]["p_all"], 1)


class LatestReviewOfficialTest(unittest.TestCase):
    """开奖后复盘还没生成/失败时，也要把当时公布的原票和赛果结算带回来。"""

    def _run(self, running=False):
        rows = [{"no": i, "home": f"主队{i}", "away": f"客队{i}",
                 "cz_result": "3", "cz_score": "1:0"} for i in range(1, 15)]
        official = {
            "version": 3, "source": "auto",
            "ticket": {"notes": 64,
                       "per_match": [{"match_no": i, "selection": ["3"]}
                                     for i in range(1, 15)]},
            "settle": {"actual_hits": 14, "prize_level": "一等奖 1 注",
                       "prize_amount": 1000.0, "settled": True},
        }
        meta = {"sale_end": "2026-12-10 22:00:00",
                "draw_time": "2026-12-11 20:00:00"}
        with mock.patch.object(svc, "_ensure_once"), \
                mock.patch.object(svc, "_RUNNING",
                                  {"issue": "26181" if running else None}), \
                mock.patch.object(svc, "latest_drawn_issue", return_value="26181"), \
                mock.patch.object(svc, "SessionLocal", return_value=_FakeDB([])), \
                mock.patch.object(svc, "_issue_meta", return_value=meta), \
                mock.patch.object(svc, "_ticket_from_db", return_value=None), \
                mock.patch.object(svc, "_match_rows", return_value=rows), \
                mock.patch.object(svc, "official_ticket", return_value=official):
            return svc.get_latest_review()

    def test_missing_review_returns_official_ticket_and_results(self):
        d = self._run()
        self.assertEqual(d["status"], "missing")
        self.assertIsNone(d["ticket"])
        self.assertEqual(d["official"]["settle"]["actual_hits"], 14)
        self.assertEqual(len(d["matches"]), 14)
        self.assertEqual(d["matches"][0]["actual_result"], "3")
        self.assertEqual(d["draw_time"], "2026-12-11 20:00:00")

    def test_running_review_also_returns_official_ticket(self):
        d = self._run(running=True)
        self.assertEqual(d["status"], "running")
        self.assertEqual(len(d["official"]["ticket"]["per_match"]), 14)


class UndrawnPublicationsTest(unittest.TestCase):
    """历史页的“未开奖推荐”只能读当时公布的原票，不能重算、不能泄露当前期。"""

    def setUp(self):
        self.engine = create_engine("sqlite://")
        self.Session = sessionmaker(bind=self.engine)
        with self.engine.begin() as c:
            c.execute(text("""
                CREATE TABLE sfc_issues (
                    issue VARCHAR(16) PRIMARY KEY,
                    lottery_draw_result VARCHAR(16),
                    sale_end DATETIME,
                    draw_time DATETIME
                )
            """))
            c.execute(text("""
                CREATE TABLE sfc_publications (
                    issue VARCHAR(16) PRIMARY KEY,
                    status VARCHAR(16) NOT NULL DEFAULT 'ready',
                    source VARCHAR(16),
                    version INT NOT NULL DEFAULT 0,
                    publish_at DATETIME,
                    published_at DATETIME,
                    updated_at DATETIME,
                    payload_json TEXT
                )
            """))
            c.execute(text("""
                CREATE TABLE sfc_issue_matches (
                    issue VARCHAR(16) NOT NULL,
                    no INT NOT NULL,
                    fixture_id INT,
                    league VARCHAR(64),
                    home VARCHAR(64),
                    away VARCHAR(64),
                    match_date VARCHAR(32),
                    kickoff_at DATETIME,
                    had_h FLOAT, had_d FLOAT, had_a FLOAT,
                    mkt_h FLOAT, mkt_d FLOAT, mkt_a FLOAT,
                    prob_home FLOAT, prob_draw FLOAT, prob_away FLOAT,
                    cz_result VARCHAR(8), cz_score VARCHAR(16),
                    cz_half_score VARCHAR(16)
                )
            """))
        self.now = datetime(2026, 12, 11, 12, 0)

    def _seed_issue(self, issue, sale_end, drawn=False):
        with self.engine.begin() as c:
            c.execute(text("""
                INSERT INTO sfc_issues (issue, lottery_draw_result, sale_end, draw_time)
                VALUES (:i, :r, :se, :dt)
            """), {"i": issue, "r": "1" if drawn else "",
                   "se": sale_end, "dt": sale_end})
            for no in range(1, 15):
                c.execute(text("""
                    INSERT INTO sfc_issue_matches
                        (issue, no, league, home, away)
                    VALUES (:i, :n, '测试联赛', :h, :a)
                """), {"i": issue, "n": no,
                       "h": f"主队{no}", "a": f"客队{no}"})

    def _seed_pub(self, issue, publish_at, payload, status="ready", version=1):
        with self.engine.begin() as c:
            c.execute(text("""
                INSERT INTO sfc_publications
                    (issue, status, source, version, publish_at,
                     published_at, updated_at, payload_json)
                VALUES (:i, :s, 'auto', :v, :pa, :pa, :pa, :p)
            """), {"i": issue, "s": status, "v": version, "pa": publish_at,
                   "p": json.dumps(payload, ensure_ascii=False)})

    def _ticket(self, late=False):
        # 真实 sfc_publications.payload_json 的形状：late 在顶层，票面在 ticket 下。
        return {
            "late": late,
            "ticket": {
                "per_match": [
                    {"match_no": n, "selection": ["3", "1"]} for n in range(1, 15)
                ],
            },
        }

    def _run(self, limit=3):
        with mock.patch.object(svc, "_ensure_once"), \
                mock.patch.object(svc, "SessionLocal", self.Session):
            return svc.list_undrawn_publications(limit=limit, now=self.now)

    def test_returns_frozen_ticket_for_undrawn_non_current_issue(self):
        self._seed_issue("26182", datetime(2026, 12, 12, 22, 0))
        self._seed_pub("26182", datetime(2026, 12, 11, 21, 0), self._ticket())
        self._seed_issue("26181", datetime(2026, 12, 10, 22, 0))
        self._seed_pub("26181", datetime(2026, 12, 10, 21, 0),
                       self._ticket(late=False), version=3)

        out = self._run()
        self.assertEqual([x["issue"] for x in out], ["26181"])
        d = out[0]
        self.assertEqual(d["status"], "ready")
        self.assertEqual(d["version"], 3)
        self.assertEqual(d["source"], "auto")
        self.assertEqual(len(d["ticket"]["per_match"]), 14)
        self.assertEqual(len(d["matches"]), 14)
        self.assertEqual(d["matches"][0]["home"], "主队1")
        self.assertIn("不会按赛果修改", d["note"])

    def test_excludes_drawn_issue_and_open_current_issue(self):
        self._seed_issue("26182", datetime(2026, 12, 12, 22, 0))
        self._seed_pub("26182", datetime(2026, 12, 11, 11, 0), self._ticket())
        self._seed_issue("26181", datetime(2026, 12, 10, 22, 0), drawn=True)
        self._seed_pub("26181", datetime(2026, 12, 10, 21, 0), self._ticket())
        self.assertEqual(self._run(), [])

    def test_includes_closed_current_issue(self):
        # 2026-12-11 用户口径：当前期一旦停售也移入历史。
        # now=12-11 12:00，26182 在 10:00 已停售但还没开奖 → 历史要能回看原票。
        self._seed_issue("26182", datetime(2026, 12, 11, 10, 0))
        self._seed_pub("26182", datetime(2026, 12, 11, 9, 0), self._ticket(), version=2)
        out = self._run()
        self.assertEqual([x["issue"] for x in out], ["26182"])
        self.assertEqual(out[0]["version"], 2)
        self.assertEqual(len(out[0]["ticket"]["per_match"]), 14)

    def test_orders_by_issue_not_sale_end(self):
        # 2026-12-11 用户口径：排序按期号倒序，哪怕未开奖。
        # 故意让新期号的 sale_end 更早，确认不会被停售时间带乱。
        self._seed_issue("26182", datetime(2026, 12, 9, 22, 0))
        self._seed_pub("26182", datetime(2026, 12, 9, 21, 0), self._ticket())
        self._seed_issue("26181", datetime(2026, 12, 10, 22, 0))
        self._seed_pub("26181", datetime(2026, 12, 10, 21, 0), self._ticket())
        out = self._run()
        self.assertEqual([x["issue"] for x in out], ["26182", "26181"])
        self.assertEqual(len(out[0]["ticket"]["per_match"]), 14)

    def test_excludes_unpublished_and_future_publish(self):
        self._seed_issue("26182", datetime(2026, 12, 12, 22, 0))
        self._seed_pub("26182", datetime(2026, 12, 11, 11, 0), self._ticket())
        # 未来公布时间：admin 预览，不能提前给会员看。
        self._seed_issue("26184", datetime(2026, 12, 11, 22, 0))
        self._seed_pub("26184", datetime(2026, 12, 11, 21, 0), self._ticket())
        # 已过期但 status=error：不是可公布内容。
        self._seed_issue("26183", datetime(2026, 12, 11, 20, 0))
        self._seed_pub("26183", datetime(2026, 12, 11, 10, 0),
                       self._ticket(), status="error")
        self.assertEqual(self._run(), [])

    def test_skips_payload_without_ticket(self):
        self._seed_issue("26182", datetime(2026, 12, 12, 22, 0))
        self._seed_pub("26182", datetime(2026, 12, 11, 11, 0), self._ticket())
        self._seed_issue("26178", datetime(2026, 12, 9, 22, 0))
        self._seed_pub("26178", datetime(2026, 12, 9, 21, 0), {"late": True})
        self.assertEqual(self._run(), [])

    def test_limit_is_clamped(self):
        self._seed_issue("26182", datetime(2026, 12, 12, 22, 0))
        self._seed_pub("26182", datetime(2026, 12, 11, 11, 0), self._ticket())
        for i, issue in enumerate(("26181", "26180", "26179")):
            self._seed_issue(issue, datetime(2026, 12, 10 - i, 22, 0))
            self._seed_pub(issue, datetime(2026, 12, 10 - i, 21, 0), self._ticket())
        self.assertEqual(len(self._run(limit=99)), 3)
        self.assertEqual(len(self._run(limit=1)), 1)
        self.assertEqual(len(self._run(limit=0)), 3)  # 0 走默认值 3，不返回空


class GenerateReviewOfficialTest(unittest.TestCase):
    """有停售前原票时，复盘必须基于原票，不能赛后另算一张收盘赔率票。

    26184 实锤：原票 216 注中 7，收盘赔率票 243 注中 9，旧逻辑写“错5场”，
    而历史页头/明细票面是“错8场”，同一期出现两套答案。
    """

    def setUp(self):
        self.actual = "3"
        self.rows = [{
            "no": i + 1, "fixture_id": 1000 + i,
            "home": f"主{i + 1}", "away": f"客{i + 1}",
            "cz_result": self.actual, "cz_score": "2:1", "cz_half_score": "1:0",
        } for i in range(14)]

        # 1-5 单挑3（ok）、6-8 双选3/1（saved）、9-11 单挑0（miss）、
        # 12-14 三选3/1/0（saved）。
        per_match = []
        for i in range(14):
            if i < 5:
                sel, k = ["3"], 1
            elif i < 8:
                sel, k = ["3", "1"], 2
            elif i < 11:
                sel, k = ["0"], 1
            else:
                sel, k = ["3", "1", "0"], 3
            per_match.append({
                "match_no": i + 1, "k": k, "selection": sel,
                "top": "3", "top_prob": 0.55,
                "probs": [0.55, 0.28, 0.17], "cover_prob": 0.55,
            })
        self.ticket = {
            "face": "/".join("".join(pm["selection"]) for pm in per_match),
            "notes": 16, "cost": 32,
            "n_double": 3, "n_triple": 3, "n_single": 8,
            "expected_hits": 11.4, "per_match": per_match,
        }
        self.pub = {"status": "ready", "version": 2, "source": "auto",
                    "published_at": "2026-12-10 20:00:00",
                    "payload": {"ticket": self.ticket, "late": False}}
        self.official = {"version": 2, "source": "auto",
                         "published_at": "2026-12-10 20:00:00", "late": False,
                         "ticket": self.ticket, "settle": {}}

    def _run(self):
        saved = {}
        with mock.patch.object(svc, "_ensure_once"), \
                mock.patch.object(svc, "SessionLocal", lambda: _FakeDB([])), \
                mock.patch.object(svc, "_issue_meta", return_value={"issue": "26184"}), \
                mock.patch.object(svc, "_match_rows", return_value=self.rows), \
                mock.patch.object(svc, "_publication_row", return_value=self.pub), \
                mock.patch.object(svc, "official_ticket", return_value=self.official), \
                mock.patch.object(svc, "_prize_amounts", return_value=(None, None)), \
                mock.patch.object(svc, "_save_ticket") as save_ticket, \
                mock.patch.object(svc, "_save_review") as save_review, \
                mock.patch.object(svc, "_build_facts", return_value={
                    "data_quality": {"events": True}, "events": []}), \
                mock.patch.object(svc, "sync_fixture_facts", return_value={}), \
                mock.patch.object(svc, "get_latest_review",
                                  return_value={"status": "mock"}), \
                mock.patch.object(svc, "load_closing_odds",
                                  side_effect=AssertionError("有原票时不应重算收盘赔率")):
            r = svc.generate_review(issue="26184", force=True,
                                    fetch_facts=False, use_llm=False)
        saved["ticket_row"] = save_ticket.call_args.args[0]
        saved["reviews"] = [c.args[1] for c in save_review.call_args_list]
        return r, saved

    def test_review_uses_official_ticket_and_marks_basis(self):
        r, saved = self._run()
        self.assertEqual(r, {"status": "mock"})
        row = saved["ticket_row"]
        self.assertEqual(row["notes"], 16)
        self.assertEqual(row["cost"], 32)
        self.assertEqual(row["actual_hits"], 11)
        payload = json.loads(row["payload_json"])
        self.assertEqual(payload["review_basis"], "official")
        self.assertEqual(payload["official_version"], 2)
        self.assertEqual(payload["odds_src"], "official")

    def test_review_types_follow_ticket_selection(self):
        _, saved = self._run()
        types = [m["review_type"] for m in saved["reviews"]]
        self.assertEqual(types.count(svc.TYPE_OK), 5)
        self.assertEqual(types.count(svc.TYPE_SAVED), 6)
        self.assertEqual(types.count(svc.TYPE_MISS), 3)
        # 原票第 12 场是三选：旧逻辑因赛事盘缺盘口会在明细里显示「–」，
        # 现在必须把 310 完整写进复盘的选择列。
        m12 = next(m for m in saved["reviews"] if m["match_no"] == 12)
        self.assertEqual(m12["selection"], ["3", "1", "0"])
        self.assertEqual(m12["review_type"], svc.TYPE_SAVED)

    def test_review_allows_official_postponed_match(self):
        """官方彩果=*：不再卡“赛果未齐”，但该场不判对错、不拉事实、不调 LLM。"""
        self.rows[9]["cz_result"] = "*"
        self.rows[9]["cz_score"] = "*"
        _, saved = self._run()
        row = saved["ticket_row"]
        payload = json.loads(row["payload_json"])
        self.assertIsNone(row["actual_hits"])
        self.assertFalse(payload["settle"]["settled"])
        self.assertEqual(payload["settle"]["reason"], "含延期场次，未结算")
        self.assertIn("延期", payload["review_note"])
        self.assertEqual(len(saved["reviews"]), 14)
        types = [m["review_type"] for m in saved["reviews"]]
        self.assertEqual(types.count(svc.TYPE_POSTPONED), 1)
        m10 = next(m for m in saved["reviews"] if m["match_no"] == 10)
        self.assertIsNone(m10["actual_result"])
        self.assertIsNone(m10["actual_score"])
        self.assertIn("postponed", m10["facts"].get("missing") or [])


class ReviewTriggerTest(unittest.TestCase):
    """复盘主触发：彩果齐才开跑，ready/error 冷却时不重复调用。"""

    def setUp(self):
        self.engine = create_engine("sqlite://")
        self.Session = sessionmaker(bind=self.engine)
        with self.engine.begin() as c:
            c.execute(text("""
                CREATE TABLE sfc_issues (
                    issue VARCHAR(16) PRIMARY KEY,
                    lottery_draw_result VARCHAR(64),
                    sale_end DATETIME,
                    created_at DATETIME
                )
            """))
            c.execute(text("""
                CREATE TABLE sfc_issue_matches (
                    issue VARCHAR(16) NOT NULL,
                    no INT NOT NULL,
                    fixture_id INT,
                    league VARCHAR(64),
                    home VARCHAR(64),
                    away VARCHAR(64),
                    match_date VARCHAR(32),
                    kickoff_at DATETIME,
                    had_h FLOAT, had_d FLOAT, had_a FLOAT,
                    mkt_h FLOAT, mkt_d FLOAT, mkt_a FLOAT,
                    prob_home FLOAT, prob_draw FLOAT, prob_away FLOAT,
                    cz_result VARCHAR(8), cz_score VARCHAR(16),
                    cz_half_score VARCHAR(16)
                )
            """))
            c.execute(text("""
                CREATE TABLE sfc_tickets (
                    issue VARCHAR(16) NOT NULL,
                    kind VARCHAR(16) NOT NULL,
                    status VARCHAR(16),
                    generated_at DATETIME,
                    payload_json TEXT
                )
            """))
            c.execute(text("""
                CREATE TABLE sfc_publications (
                    issue VARCHAR(16) PRIMARY KEY,
                    status VARCHAR(16)
                )
            """))

    def _seed(self, issue="26181", results=14, ticket=None,
              ticket_at=None, sale_end=None, basis=None, publication=False,
              postponed_no=None):
        sale_end = sale_end or datetime.now()
        with self.engine.begin() as c:
            c.execute(text("""
                INSERT INTO sfc_issues (issue, lottery_draw_result, sale_end, created_at)
                VALUES (:i, '1 1 1 1 1 1 1 1 1 1 1 1 1 1', :now, :now)
            """), {"i": issue, "now": sale_end})
            for no in range(1, 15):
                cz = "*" if no == postponed_no else ("3" if no <= results else None)
                c.execute(text("""
                    INSERT INTO sfc_issue_matches
                        (issue, no, league, home, away, cz_result)
                    VALUES (:i, :n, '测试', :h, :a, :r)
                """), {"i": issue, "n": no, "h": f"主{no}", "a": f"客{no}",
                       "r": cz})
            if ticket:
                c.execute(text("""
                    INSERT INTO sfc_tickets
                        (issue, kind, status, generated_at, payload_json)
                    VALUES (:i, 'review', :s, :at, :p)
                """), {"i": issue, "s": ticket, "at": ticket_at,
                       "p": json.dumps({"review_basis": basis}) if basis else None})
            if publication:
                c.execute(text("""
                    INSERT INTO sfc_publications (issue, status)
                    VALUES (:i, 'ready')
                """), {"i": issue})

    def _run(self, cooldown=0):
        with mock.patch.object(svc, "_ensure_once"), \
                mock.patch.object(svc, "SessionLocal", self.Session), \
                mock.patch.object(svc, "start_review_async",
                                  return_value={"status": "started",
                                                "issue": "26181"}) as start:
            r = svc.maybe_start_review_async(error_cooldown_minutes=cooldown)
        return r, start

    def test_starts_when_results_complete_and_no_ticket(self):
        self._seed()
        r, start = self._run()
        self.assertEqual(r["status"], "started")
        start.assert_called_once_with("26181")

    def test_starts_when_latest_has_official_postponed_match(self):
        # 官方彩果 * 是最终裁定，不能把整期复盘永远卡住。
        self._seed(results=14, postponed_no=14)
        r, start = self._run()
        self.assertEqual(r["status"], "started")
        start.assert_called_once_with("26181")

    def test_skips_when_results_incomplete(self):
        self._seed(results=13)
        r, start = self._run()
        self.assertEqual(r["reason"], "no_reviewable_issue")
        start.assert_not_called()

    def test_skips_ready_review(self):
        self._seed(ticket="ready", ticket_at=datetime.now())
        r, start = self._run()
        self.assertEqual(r["reason"], "no_reviewable_issue")
        start.assert_not_called()

    def test_falls_back_to_older_issue_when_latest_is_delayed(self):
        # 26182 有场次延期（13/14），不能因此把 26181 的复盘也堵住。
        now = datetime.now()
        self._seed("26182", results=13, sale_end=now)
        self._seed("26181", results=14, sale_end=now - timedelta(days=1))
        r, start = self._run()
        self.assertEqual(r["status"], "started")
        start.assert_called_once_with("26181")

    def test_ignores_issue_older_than_lookback(self):
        self._seed("26181", results=14,
                   sale_end=datetime.now() - timedelta(days=8))
        r, start = self._run()
        self.assertEqual(r["reason"], "no_reviewable_issue")
        start.assert_not_called()

    def test_error_cooldown_blocks_repeat(self):
        self._seed(ticket="error", ticket_at=datetime.now() - timedelta(minutes=10))
        r, start = self._run(cooldown=60)
        self.assertEqual(r["reason"], "error_cooldown")
        start.assert_not_called()

    def test_error_retried_after_cooldown(self):
        self._seed(ticket="error", ticket_at=datetime.now() - timedelta(hours=2))
        r, start = self._run(cooldown=60)
        self.assertEqual(r["status"], "started")
        start.assert_called_once_with("26181")

    def test_ready_review_with_official_basis_is_complete(self):
        # 有原票 + 复盘基于原票 → 完成，不再重跑。
        self._seed(ticket="ready", ticket_at=datetime.now(),
                   basis="official", publication=True)
        r, start = self._run()
        self.assertEqual(r["reason"], "no_reviewable_issue")
        start.assert_not_called()

    def test_old_review_on_official_issue_is_regenerated(self):
        # 有原票却还是旧的收盘赔率复盘（无 review_basis）→ 必须重生成一次，
        # 修 26184 “页头错8、复盘错5”的分裂。
        self._seed(ticket="ready", ticket_at=datetime.now(), publication=True)
        r, start = self._run()
        self.assertEqual(r["status"], "started")
        start.assert_called_once_with("26181")


if __name__ == "__main__":
    unittest.main()
