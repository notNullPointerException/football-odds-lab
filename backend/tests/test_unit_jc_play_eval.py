# -*- coding: utf-8 -*-
"""五项玩法赛后核对 + T-30 定版窗口单测（纯函数/内存 SQLite，不碰真 DB/网络）。"""
import datetime
import json
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.services import jc_history_service as h
from app.services import jc_play_service as j
from app.services import jc_play_snapshot_service as s


def _plays(had_combo=None, hhad_line=-1.0, crs_keys=("1-0", "2-0"),
           ttg_combo=None, hafu_combo=None):
    """手工构造一张五项卡，避免依赖难度/复式门槛的随机性。"""
    def opt(key, prob):
        return {"key": key, "label": key, "prob": prob}

    return {
        "had": {"options": [opt("home", 0.5), opt("draw", 0.3), opt("away", 0.2)],
                "combo": had_combo},
        "hhad": {"line": hhad_line,
                 "options": [opt("home", 0.4), opt("draw", 0.35), opt("away", 0.25)],
                 "combo": None},
        "ttg": {"options": [opt(str(i), 1 / 8) for i in range(7)] + [opt("7+", 1 / 8)],
                "combo": ttg_combo},
        "crs": {"options": [opt(k, 0.1 if i == 0 else 0.08)
                            for i, k in enumerate(crs_keys)],
                "combo": {"label": "波胆 2 选", "keys": list(crs_keys),
                          "labels": list(crs_keys),
                          "probability": 0.18}},
        "hafu": {"options": [opt(f"{h}_{f}", 1 / 9)
                             for h in ("home", "draw", "away")
                             for f in ("home", "draw", "away")],
                 "combo": hafu_combo},
    }


class EvaluatePlaysTest(unittest.TestCase):
    def test_had_hits_from_full_score(self):
        ev = j.evaluate_plays(_plays(), score="2:1")
        self.assertEqual(ev["actual"]["had"], "home")
        self.assertEqual(ev["hits"]["had"], 1)
        self.assertEqual(ev["top_hits"]["had"], 1)

    def test_had_from_actual_result_when_score_missing(self):
        ev = j.evaluate_plays(_plays(), actual_result="0")
        self.assertEqual(ev["actual"]["had"], "away")
        self.assertEqual(ev["hits"]["had"], 0)
        # 没有比分时，比分依赖的四项都不能猜。
        for k in ("ttg", "crs", "hafu"):
            self.assertIsNone(ev["hits"][k])
        self.assertIsNone(ev["covered"])

    def test_hhad_applies_line(self):
        # 2:1、主让1球 -> 走盘算平
        ev = j.evaluate_plays(_plays(hhad_line=-1.0), score="2:1")
        self.assertEqual(ev["actual"]["hhad"], "draw")
        # 3:1、主让1球 -> 主队让胜
        ev = j.evaluate_plays(_plays(hhad_line=-1.0), score="3:1")
        self.assertEqual(ev["actual"]["hhad"], "home")

    def test_ttg_bucket_and_7plus(self):
        ev = j.evaluate_plays(_plays(), score="3:2")
        self.assertEqual(ev["actual"]["ttg"], "5")
        ev = j.evaluate_plays(_plays(), score="5:3")
        self.assertEqual(ev["actual"]["ttg"], "7+")

    def test_crs_uses_fixed_top2(self):
        ev = j.evaluate_plays(_plays(crs_keys=("1-0", "2-0")), score="2:0")
        self.assertEqual(ev["actual"]["crs"], "2-0")
        self.assertEqual(ev["hits"]["crs"], 1)
        ev = j.evaluate_plays(_plays(crs_keys=("1-0", "2-0")), score="0-2")
        self.assertEqual(ev["hits"]["crs"], 0)

    def test_hafu_needs_half_score(self):
        ev = j.evaluate_plays(_plays(), score="2:1")
        self.assertIsNone(ev["actual"]["hafu"])
        self.assertIsNone(ev["hits"]["hafu"])
        ev = j.evaluate_plays(_plays(), score="2:1", half_score="1:0")
        self.assertEqual(ev["actual"]["hafu"], "home_home")
        self.assertEqual(ev["hits"]["hafu"], 1)

    def test_hits_use_combo_top_hits_use_top_option(self):
        combo = {"label": "胜平复式", "keys": ["home", "draw"],
                 "labels": ["主胜", "平局"], "probability": 0.8}
        # 平局：复式覆盖到了，但首选（home）没中
        ev = j.evaluate_plays(_plays(had_combo=combo), score="1:1")
        self.assertEqual(ev["hits"]["had"], 1)
        self.assertEqual(ev["top_hits"]["had"], 0)

    def test_covered_counts_all_five(self):
        plays = _plays(hafu_combo={"label": "半全场 2 选",
                                   "keys": ["home_home", "draw_home"],
                                   "labels": [], "probability": 0.4})
        ev = j.evaluate_plays(plays, score="2:1", half_score="1:0")
        self.assertEqual(ev["covered"],
                         sum(v for v in ev["hits"].values() if v is not None))

    def test_missing_play_is_unavailable_not_a_miss(self):
        plays = _plays()
        plays["had"] = {"label": "胜平负", "options": [], "combo": None,
                        "available": False, "reason": "upstream_had_missing"}
        ev = j.evaluate_plays(plays, score="2:1", half_score="1:0")
        self.assertIsNone(ev["hits"]["had"])
        self.assertIsNone(ev["top_hits"]["had"])
        self.assertIsNone(ev["top"]["had"])
        self.assertEqual(ev["available"], 4)
        self.assertEqual(ev["evaluated"], 4)
        self.assertEqual(ev["covered"],
                         sum(v for k, v in ev["hits"].items() if k != "had"))
        self.assertIsNone(j.play_eval_columns(ev)["play_had"])

    def test_all_plays_missing_covered_is_none(self):
        ev = j.evaluate_plays({"had": {"options": []}}, score="2:1",
                              half_score="1:0")
        self.assertEqual(ev["available"], 0)
        self.assertEqual(ev["evaluated"], 0)
        self.assertIsNone(ev["covered"])
        self.assertTrue(all(v is None for v in ev["hits"].values()))

    def test_play_eval_columns(self):
        ev = j.evaluate_plays(_plays(), score="2:1", half_score="1:0")
        cols = j.play_eval_columns(ev)
        self.assertEqual(cols["plays_version"], j.PLAY_EVAL_VERSION)
        self.assertEqual(cols["plays_covered"], ev["covered"])
        self.assertIn(cols["play_crs"], (0, 1))
        self.assertIsNone(j.play_eval_columns(None)["plays_version"])


class FreezeWindowTest(unittest.TestCase):
    """用户口径：开球早于整批停售按开球 T-30；凌晨场按整批停售 T-30。"""

    def _match(self, **kw):
        m = {"match_num": "周三001", "fixture_id": 1,
             "league": "英超", "home": "A", "away": "B",
             "kickoff": "2026-12-09 18:00:00", "close_time": None}
        m.update(kw)
        return m

    def test_evening_kickoff_uses_kickoff_t30(self):
        """下午 6 点开球：5 点半定版（用户原话的例子）。"""
        now = datetime.datetime(2026, 12, 9, 17, 35)
        meta = s._due(self._match(), "2026-12-09", now)
        self.assertIsNotNone(meta)
        self.assertEqual(meta["freeze_at"],
                         datetime.datetime(2026, 12, 9, 17, 30))
        self.assertEqual(meta["cutoff_at"],
                         datetime.datetime(2026, 12, 9, 18, 0))
        self.assertEqual(meta["cutoff_source"], "kickoff")
        self.assertEqual(meta["match_date"], datetime.date(2026, 12, 9))

    def test_kickoff_t30_boundaries(self):
        m = self._match()
        self.assertIsNone(s._due(m, "2026-12-09",
                                 datetime.datetime(2026, 12, 9, 17, 29)))
        self.assertIsNotNone(s._due(m, "2026-12-09",
                                    datetime.datetime(2026, 12, 9, 17, 30)))
        self.assertIsNone(s._due(m, "2026-12-09",
                                 datetime.datetime(2026, 12, 9, 18, 0)))

    def test_late_kickoff_capped_by_weekday_window(self):
        """晚上 11 点开球、工作日 10 点整批停售：9 点半定版（用户例子）。"""
        m = self._match(kickoff="2026-12-09 23:00:00")
        meta = s._due(m, "2026-12-09",
                      datetime.datetime(2026, 12, 9, 21, 35))
        self.assertIsNotNone(meta)
        self.assertEqual(meta["freeze_at"],
                         datetime.datetime(2026, 12, 9, 21, 30))
        self.assertEqual(meta["cutoff_at"],
                         datetime.datetime(2026, 12, 9, 22, 0))
        self.assertEqual(meta["sale_end"],
                         datetime.datetime(2026, 12, 9, 22, 0))
        self.assertEqual(meta["cutoff_source"], "window")
        # 开球前 30 分钟（22:30）不该再定版：整批 22:00 已停售。
        self.assertIsNone(s._due(m, "2026-12-09",
                                 datetime.datetime(2026, 12, 9, 22, 30)))

    def test_cross_midnight_kickoff_uses_business_day_window(self):
        """周三001 周四 01:00 开球：仍按周三业务日 22:00 窗口，21:30 定版。"""
        m = self._match(kickoff="2026-12-10 01:00:00")
        meta = s._due(m, "2026-12-09",
                      datetime.datetime(2026, 12, 9, 21, 35))
        self.assertIsNotNone(meta)
        self.assertEqual(meta["cutoff_at"],
                         datetime.datetime(2026, 12, 9, 22, 0))
        self.assertEqual(meta["cutoff_source"], "window")
        # 落键跟竞彩业务日：周四凌晨开球仍记在周三。
        self.assertEqual(meta["match_date"], datetime.date(2026, 12, 9))
        # 过了整批停售就不再定版，别在凌晨补一张 22:30 的假定版。
        self.assertIsNone(s._due(m, "2026-12-09",
                                 datetime.datetime(2026, 12, 10, 0, 35)))

    def test_weekend_window_is_23(self):
        """周六业务日停售 23:00，周日凌晨场 22:30 定版。"""
        m = self._match(match_num="周六001", kickoff="2026-12-13 01:00:00")
        meta = s._due(m, "2026-12-12",
                      datetime.datetime(2026, 12, 12, 22, 35))
        self.assertIsNotNone(meta)
        self.assertEqual(meta["freeze_at"],
                         datetime.datetime(2026, 12, 12, 22, 30))
        self.assertEqual(meta["cutoff_at"],
                         datetime.datetime(2026, 12, 12, 23, 0))
        self.assertEqual(meta["sale_end"],
                         datetime.datetime(2026, 12, 12, 23, 0))
        self.assertEqual(meta["cutoff_source"], "window")
        self.assertIsNone(s._due(m, "2026-12-12",
                                 datetime.datetime(2026, 12, 12, 22, 29)))

    def test_weekend_evening_kickoff_still_uses_kickoff(self):
        """周六 20:00 开球早于 23:00 窗口：按开球 19:30 定版。"""
        m = self._match(match_num="周六002", kickoff="2026-12-12 20:00:00")
        meta = s._due(m, "2026-12-12",
                      datetime.datetime(2026, 12, 12, 19, 35))
        self.assertIsNotNone(meta)
        self.assertEqual(meta["cutoff_at"],
                         datetime.datetime(2026, 12, 12, 20, 0))
        self.assertEqual(meta["cutoff_source"], "kickoff")

    def test_pool_close_wins_when_earliest(self):
        now = datetime.datetime(2026, 12, 9, 17, 35)
        m = self._match(close_time="2026-12-09 17:55:00")
        meta = s._due(m, "2026-12-09", now)
        self.assertIsNotNone(meta)
        self.assertEqual(meta["cutoff_at"],
                         datetime.datetime(2026, 12, 9, 17, 55))
        self.assertEqual(meta["cutoff_source"], "pool")
        # 截止 17:55，T-30 从 17:25 开始；17:24 就不该定版。
        self.assertIsNone(s._due(m, "2026-12-09",
                                 datetime.datetime(2026, 12, 9, 17, 24)))

    def test_window_still_caps_late_pool_close(self):
        """上游给的场次停售晚于整批窗口：窗口仍然先关。"""
        m = self._match(kickoff="2026-12-10 01:00:00",
                        close_time="2026-12-10 00:55:00")
        meta = s._due(m, "2026-12-09",
                      datetime.datetime(2026, 12, 9, 21, 35))
        self.assertIsNotNone(meta)
        self.assertEqual(meta["cutoff_at"],
                         datetime.datetime(2026, 12, 9, 22, 0))
        self.assertEqual(meta["cutoff_source"], "window")

    def test_missing_business_date_uses_kickoff(self):
        now = datetime.datetime(2026, 12, 10, 0, 40)
        meta = s._due(self._match(kickoff="2026-12-10 01:00:00"), None, now)
        self.assertIsNotNone(meta)
        self.assertEqual(meta["cutoff_at"],
                         datetime.datetime(2026, 12, 10, 1, 0))
        self.assertEqual(meta["cutoff_source"], "kickoff")
        self.assertEqual(meta["match_date"], datetime.date(2026, 12, 10))

    def test_missing_kickoff_falls_back_to_business_date(self):
        now = datetime.datetime(2026, 12, 9, 21, 30)
        m = self._match(kickoff=None, close_time="2026-12-09 21:55:00")
        meta = s._due(m, "2026-12-09", now)
        self.assertIsNotNone(meta)
        self.assertEqual(meta["match_date"], datetime.date(2026, 12, 9))
        self.assertEqual(meta["cutoff_source"], "pool")

    def test_no_cutoff_fields_never_freezes(self):
        m = self._match(kickoff=None, close_time=None)
        self.assertIsNone(s._due(m, "2026-12-09",
                                 datetime.datetime(2026, 12, 9, 21, 35)))

    def test_legacy_late_snapshot_is_flagged(self):
        """旧代码在开球前 30 分钟落库、晚于整批停售：要标成旧口径。"""
        plays = {"freeze_at": "2026-12-15 03:45"}
        s._fill_times(plays, kickoff="2026-12-15 04:15",
                      business_date="2026-12-14",
                      cutoff_at="2026-12-15 04:15")
        self.assertEqual(plays["kickoff_at"], "2026-12-15 04:15")
        self.assertEqual(plays["sale_end_at"], "2026-12-14 22:00")
        self.assertEqual(plays["freeze_rule"], "legacy")

    def test_snapshot_matching_new_rule_is_current(self):
        plays = {"freeze_at": "2026-12-16 21:30"}
        s._fill_times(plays, kickoff="2026-12-17 00:00",
                      business_date="2026-12-16")
        self.assertEqual(plays["freeze_rule"], "current")


class PlaysStatsJoinTest(unittest.TestCase):
    """快照存业务日 (12-09)、历史行存开球日 (12-10)，统计仍须对上。"""

    def test_business_date_snapshot_joins_history_by_kickoff_date(self):
        engine = create_engine("sqlite://")
        with Session(engine) as db:
            db.execute(text("""
                CREATE TABLE jc_play_snapshots (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  match_date DATE NOT NULL,
                  match_num VARCHAR(32) NOT NULL,
                  source VARCHAR(16) NOT NULL,
                  kickoff DATETIME NULL,
                  cutoff_at DATETIME NULL,
                  plays_json TEXT NOT NULL
                )
            """))
            db.execute(text("""
                CREATE TABLE jc_history_matches (
                  match_num VARCHAR(16) DEFAULT NULL,
                  match_date DATE NOT NULL,
                  score VARCHAR(16) DEFAULT NULL,
                  half_score VARCHAR(16) DEFAULT NULL,
                  result CHAR(1) DEFAULT NULL
                )
            """))
            db.execute(text("""
                INSERT INTO jc_play_snapshots
                  (match_date, match_num, source, kickoff, plays_json)
                VALUES (:d, :n, :s, :k, :p)
            """), {
                "d": "2026-12-09", "n": "周三001", "s": "model",
                "k": "2026-12-10 01:00:00",
                "p": json.dumps(_plays(), ensure_ascii=False),
            })
            db.execute(text("""
                INSERT INTO jc_history_matches
                  (match_num, match_date, score, half_score, result)
                VALUES ('周三001', '2026-12-10', '2:1', '1:0', '3')
            """))
            db.commit()

            with patch.object(s, "ensure_table", return_value=None):
                out = s.plays_stats(db, datetime.date(2026, 12, 10))

        self.assertEqual(out["date"], "2026-12-10")
        self.assertEqual(out["n"], 1)
        self.assertEqual(out["pending"], 0)
        self.assertEqual(out["with_snapshot"], 1)
        self.assertEqual(out["source"]["model"], 1)
        self.assertEqual([p["n"] for p in out["plays"]], [1, 1, 1, 1, 1])
        self.assertEqual(out["full"]["n"], 1)
        self.assertEqual(out["full"]["hits"], 0)

    def test_combo_cover_is_not_counted_as_top_pick_hit(self):
        """复式兜住平局不能算首选命中：首选主胜没中，统计必须分开报。"""
        combo = {"label": "胜平复式", "keys": ["home", "draw"],
                 "labels": ["主胜", "平局"], "probability": 0.8}
        engine = create_engine("sqlite://")
        with Session(engine) as db:
            db.execute(text("""
                CREATE TABLE jc_play_snapshots (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  match_date DATE NOT NULL,
                  match_num VARCHAR(32) NOT NULL,
                  source VARCHAR(16) NOT NULL,
                  kickoff DATETIME NULL,
                  cutoff_at DATETIME NULL,
                  plays_json TEXT NOT NULL
                )
            """))
            db.execute(text("""
                CREATE TABLE jc_history_matches (
                  match_num VARCHAR(16) DEFAULT NULL,
                  match_date DATE NOT NULL,
                  score VARCHAR(16) DEFAULT NULL,
                  half_score VARCHAR(16) DEFAULT NULL,
                  result CHAR(1) DEFAULT NULL
                )
            """))
            db.execute(text("""
                INSERT INTO jc_play_snapshots
                  (match_date, match_num, source, kickoff, plays_json)
                VALUES ('2026-12-09', '周三001', 'model',
                        '2026-12-10 01:00:00', :p)
            """), {"p": json.dumps(_plays(had_combo=combo), ensure_ascii=False)})
            db.execute(text("""
                INSERT INTO jc_history_matches
                  (match_num, match_date, score, half_score, result)
                VALUES ('周三001', '2026-12-10', '1:1', '1:0', '1')
            """))
            db.commit()

            with patch.object(s, "ensure_table", return_value=None):
                out = s.plays_stats(db, datetime.date(2026, 12, 10))

        had = out["plays"][0]
        self.assertEqual(had["hits"], 1)        # 复式覆盖到了平局
        self.assertEqual(had["top_hits"], 0)    # 首选主胜没中
        self.assertEqual(had["top_rate"], 0.0)
        self.assertEqual(out["full"]["n"], 1)
        self.assertEqual(out["full_top"]["n"], 1)
        self.assertEqual(out["full_top"]["hits"], 0)

    def test_only_the_selected_day_is_counted(self):
        engine = create_engine("sqlite://")
        with Session(engine) as db:
            db.execute(text("""
                CREATE TABLE jc_play_snapshots (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  match_date DATE NOT NULL,
                  match_num VARCHAR(32) NOT NULL,
                  source VARCHAR(16) NOT NULL,
                  kickoff DATETIME NULL,
                  cutoff_at DATETIME NULL,
                  plays_json TEXT NOT NULL
                )
            """))
            db.execute(text("""
                CREATE TABLE jc_history_matches (
                  match_num VARCHAR(16) DEFAULT NULL,
                  match_date DATE NOT NULL,
                  score VARCHAR(16) DEFAULT NULL,
                  half_score VARCHAR(16) DEFAULT NULL,
                  result CHAR(1) DEFAULT NULL
                )
            """))
            rows = [
                ("2026-12-09", "周三001", "2026-12-10 01:00:00",
                 "2026-12-10", "2:1", "1:0", "3"),
                ("2026-12-10", "周四001", "2026-12-11 01:00:00",
                 "2026-12-11", "0:0", "0:0", "1"),
            ]
            for snap_day, num, kick, hist_day, score, half, res in rows:
                db.execute(text("""
                    INSERT INTO jc_play_snapshots
                      (match_date, match_num, source, kickoff, plays_json)
                    VALUES (:d, :n, 'model', :k, :p)
                """), {"d": snap_day, "n": num, "k": kick,
                       "p": json.dumps(_plays(), ensure_ascii=False)})
                db.execute(text("""
                    INSERT INTO jc_history_matches
                      (match_num, match_date, score, half_score, result)
                    VALUES (:n, :d, :s, :h, :r)
                """), {"n": num, "d": hist_day, "s": score, "h": half, "r": res})
            db.commit()

            with patch.object(s, "ensure_table", return_value=None):
                # 按开球日统计：12-09 业务日的场次在 12-10 凌晨开球，
                # 应归 12-10 比赛日；12-11 开球的那场不能混进来。
                before = s.plays_stats(db, datetime.date(2026, 12, 9))
                out = s.plays_stats(db, datetime.date(2026, 12, 10))

        self.assertEqual(before["n"], 0)
        self.assertEqual(before["with_snapshot"], 0)
        self.assertEqual(out["date"], "2026-12-10")
        self.assertEqual(out["n"], 1)
        self.assertEqual(out["with_snapshot"], 1)

    def test_legacy_late_snapshot_is_excluded_from_stats(self):
        """旧口径按开球前 30 分钟落库、晚于整批停售：不计入定版统计。"""
        engine = create_engine("sqlite://")
        with Session(engine) as db:
            db.execute(text("""
                CREATE TABLE jc_play_snapshots (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  match_date DATE NOT NULL,
                  match_num VARCHAR(32) NOT NULL,
                  source VARCHAR(16) NOT NULL,
                  kickoff DATETIME NULL,
                  cutoff_at DATETIME NULL,
                  plays_json TEXT NOT NULL
                )
            """))
            db.execute(text("""
                CREATE TABLE jc_history_matches (
                  match_num VARCHAR(16) DEFAULT NULL,
                  match_date DATE NOT NULL,
                  score VARCHAR(16) DEFAULT NULL,
                  half_score VARCHAR(16) DEFAULT NULL,
                  result CHAR(1) DEFAULT NULL
                )
            """))
            # 同一场同时存在旧口径（02:30，晚于 22:00 停售）和新口径（21:30）
            # 两张卡；唯一约束在真实库上只会有旧卡，这里并排放是为了同时验证
            # 「旧卡剔除、新卡保留」。
            legacy = _plays()
            legacy["freeze_at"] = "2026-12-15 02:30"
            current = _plays()
            current["freeze_at"] = "2026-12-14 21:30"
            for plays in (legacy, current):
                db.execute(text("""
                    INSERT INTO jc_play_snapshots
                      (match_date, match_num, source, kickoff, plays_json)
                    VALUES ('2026-12-14', '周一001', 'model',
                            '2026-12-15 03:00:00', :p)
                """), {"p": json.dumps(plays, ensure_ascii=False)})
            db.execute(text("""
                INSERT INTO jc_history_matches
                  (match_num, match_date, score, half_score, result)
                VALUES ('周一001', '2026-12-15', '2:1', '1:0', '3')
            """))
            db.commit()

            with patch.object(s, "ensure_table", return_value=None):
                out = s.plays_stats(db, datetime.date(2026, 12, 15))

        self.assertEqual(out["n"], 1)
        self.assertEqual(out["with_snapshot"], 1)
        self.assertEqual(out["source"]["model"], 1)

    def test_cross_midnight_slates_count_on_kickoff_day(self):
        """周一凌晨场（业务日 12-14）和周二场都开球于 12-15，统计日应合并。"""
        engine = create_engine("sqlite://")
        with Session(engine) as db:
            db.execute(text("""
                CREATE TABLE jc_play_snapshots (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  match_date DATE NOT NULL,
                  match_num VARCHAR(32) NOT NULL,
                  source VARCHAR(16) NOT NULL,
                  kickoff DATETIME NULL,
                  cutoff_at DATETIME NULL,
                  plays_json TEXT NOT NULL
                )
            """))
            db.execute(text("""
                CREATE TABLE jc_history_matches (
                  match_num VARCHAR(16) DEFAULT NULL,
                  match_date DATE NOT NULL,
                  score VARCHAR(16) DEFAULT NULL,
                  half_score VARCHAR(16) DEFAULT NULL,
                  result CHAR(1) DEFAULT NULL
                )
            """))
            rows = [
                ("2026-12-14", "周一001", "2026-12-15 03:00:00"),
                ("2026-12-15", "周二001", "2026-12-15 16:30:00"),
            ]
            for snap_day, num, kick in rows:
                db.execute(text("""
                    INSERT INTO jc_play_snapshots
                      (match_date, match_num, source, kickoff, plays_json)
                    VALUES (:d, :n, 'model', :k, :p)
                """), {"d": snap_day, "n": num, "k": kick,
                       "p": json.dumps(_plays(), ensure_ascii=False)})
                db.execute(text("""
                    INSERT INTO jc_history_matches
                      (match_num, match_date, score, half_score, result)
                    VALUES (:n, '2026-12-15', '2:1', '1:0', '3')
                """), {"n": num})
            db.commit()

            with patch.object(s, "ensure_table", return_value=None):
                out = s.plays_stats(db, datetime.date(2026, 12, 15))

        self.assertEqual(out["n"], 2)
        self.assertEqual(out["with_snapshot"], 2)

    def test_daily_stats_batch_backfills_after_result_arrives(self):
        """延期场补出结果后，同一开球日的统计要自动从 5/7 变成 7/7。"""
        engine = create_engine("sqlite://")
        with Session(engine) as db:
            db.execute(text("""
                CREATE TABLE jc_play_snapshots (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  match_date DATE NOT NULL,
                  match_num VARCHAR(32) NOT NULL,
                  source VARCHAR(16) NOT NULL,
                  kickoff DATETIME NULL,
                  cutoff_at DATETIME NULL,
                  plays_json TEXT NOT NULL
                )
            """))
            db.execute(text("""
                CREATE TABLE jc_history_matches (
                  match_num VARCHAR(16) DEFAULT NULL,
                  match_date DATE NOT NULL,
                  score VARCHAR(16) DEFAULT NULL,
                  half_score VARCHAR(16) DEFAULT NULL,
                  result CHAR(1) DEFAULT NULL
                )
            """))
            rows = [
                ("2026-12-14", "周一001", "2026-12-15 03:00:00",
                 "2:1", "1:0", "3"),
                ("2026-12-15", "周二001", "2026-12-15 16:30:00",
                 None, None, None),
            ]
            for snap_day, num, kick, score, half, res in rows:
                db.execute(text("""
                    INSERT INTO jc_play_snapshots
                      (match_date, match_num, source, kickoff, plays_json)
                    VALUES (:d, :n, 'model', :k, :p)
                """), {"d": snap_day, "n": num, "k": kick,
                       "p": json.dumps(_plays(), ensure_ascii=False)})
                db.execute(text("""
                    INSERT INTO jc_history_matches
                      (match_num, match_date, score, half_score, result)
                    VALUES (:n, '2026-12-15', :s, :h, :r)
                """), {"n": num, "s": score, "h": half, "r": res})
            db.commit()

            with patch.object(s, "ensure_table", return_value=None):
                before = s.plays_stats_by_days(
                    db, ["2026-12-15", "2026-12-16"])

            db.execute(text("""
                UPDATE jc_history_matches
                SET score = '0:1', half_score = '0:0', result = '0'
                WHERE match_num = '周二001'
            """))
            db.commit()
            with patch.object(s, "ensure_table", return_value=None):
                after = s.plays_stats_by_days(
                    db, ["2026-12-15", "2026-12-16"])

        self.assertEqual(before["2026-12-15"]["n"], 1)
        self.assertEqual(before["2026-12-15"]["pending"], 0)
        self.assertEqual(before["2026-12-15"]["postponed"], 1)
        self.assertEqual(before["2026-12-15"]["with_snapshot"], 2)
        self.assertEqual(before["2026-12-16"]["n"], 0)
        self.assertEqual(before["2026-12-16"]["with_snapshot"], 0)
        # 补赛结果回来后，原开球日自动变成 2 场，不需要改统计缓存。
        self.assertEqual(after["2026-12-15"]["n"], 2)
        self.assertEqual(after["2026-12-15"]["pending"], 0)
        self.assertEqual(after["2026-12-15"]["postponed"], 0)
        self.assertEqual(after["2026-12-15"]["with_snapshot"], 2)

    def test_history_replay_fills_dates_without_t30_snapshots(self):
        """历史日期没有 T-30 快照时，用 history_predictions 的收盘回放补统计。"""
        engine = create_engine("sqlite://")
        with Session(engine) as db:
            db.execute(text("""
                CREATE TABLE jc_play_snapshots (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  match_date DATE NOT NULL,
                  match_num VARCHAR(32) NOT NULL,
                  source VARCHAR(16) NOT NULL,
                  kickoff DATETIME NULL,
                  cutoff_at DATETIME NULL,
                  plays_json TEXT NOT NULL
                )
            """))
            db.execute(text("""
                CREATE TABLE jc_history_matches (
                  match_id BIGINT PRIMARY KEY,
                  match_num VARCHAR(16) DEFAULT NULL,
                  match_date DATE NOT NULL,
                  goal_line DECIMAL(5,2) NULL,
                  score VARCHAR(16) DEFAULT NULL,
                  half_score VARCHAR(16) DEFAULT NULL,
                  result CHAR(1) DEFAULT NULL
                )
            """))
            db.execute(text("""
                CREATE TABLE history_predictions (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  source VARCHAR(8) NOT NULL,
                  source_match_id BIGINT NOT NULL,
                  prob_home DECIMAL(6,4), prob_draw DECIMAL(6,4),
                  prob_away DECIMAL(6,4), lam_home DECIMAL(6,3),
                  lam_away DECIMAL(6,3), over25 DECIMAL(6,4),
                  handicap VARCHAR(32), model_kind VARCHAR(24),
                  model_group VARCHAR(32), actual_result CHAR(1),
                  score VARCHAR(16), half_score VARCHAR(16)
                )
            """))
            db.execute(text("""
                INSERT INTO jc_history_matches
                  (match_id, match_num, match_date, goal_line,
                   score, half_score, result)
                VALUES (501, '周一001', '2026-12-14', 1.0,
                        '2:1', '1:0', '3')
            """))
            db.execute(text("""
                INSERT INTO history_predictions
                  (source, source_match_id, prob_home, prob_draw, prob_away,
                   lam_home, lam_away, over25, handicap, model_kind,
                   model_group, actual_result, score, half_score)
                VALUES ('jc', 501, 0.50, 0.30, 0.20,
                        1.50, 1.00, 0.50, '主让1球', 'market_poisson',
                        'MARKET', '3', '2:1', '1:0')
            """))
            db.commit()

            with patch.object(s, "ensure_table", return_value=None):
                out = s.plays_stats_by_days(db, ["2026-12-14"])

        day = out["2026-12-14"]
        self.assertEqual(day["basis"], "history_replay")
        self.assertEqual(day["n"], 1)
        self.assertEqual(day["with_snapshot"], 1)
        self.assertEqual(day["source"]["history"], 1)
        # 首选主胜，实际 2:1，胜平负首选应命中。
        had = next(p for p in day["plays"] if p["key"] == "had")
        self.assertEqual(had["top_hits"], 1)

    def test_empty_day_stays_explicit(self):
        engine = create_engine("sqlite://")
        with Session(engine) as db:
            db.execute(text("""
                CREATE TABLE jc_play_snapshots (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  match_date DATE NOT NULL,
                  match_num VARCHAR(32) NOT NULL,
                  source VARCHAR(16) NOT NULL,
                  kickoff DATETIME NULL,
                  cutoff_at DATETIME NULL,
                  plays_json TEXT NOT NULL
                )
            """))
            db.execute(text("""
                CREATE TABLE jc_history_matches (
                  match_num VARCHAR(16) DEFAULT NULL,
                  match_date DATE NOT NULL,
                  score VARCHAR(16) DEFAULT NULL,
                  half_score VARCHAR(16) DEFAULT NULL,
                  result CHAR(1) DEFAULT NULL
                )
            """))
            db.commit()
            with patch.object(s, "ensure_table", return_value=None):
                out = s.plays_stats(db, datetime.date(2026, 12, 10))

        self.assertEqual(out["date"], "2026-12-10")
        self.assertEqual(out["n"], 0)
        self.assertEqual(out["with_snapshot"], 0)
        self.assertEqual([p["n"] for p in out["plays"]], [0, 0, 0, 0, 0])
        self.assertEqual(out["full"], {"n": 0, "hits": 0, "rate": None})

    def test_missing_play_is_excluded_from_full_coverage_denominator(self):
        """上游没返回胜平负：该项显示「无」，不能把「五项全中」的分母拖下水。"""
        engine = create_engine("sqlite://")
        plays = _plays()
        plays["had"] = {"label": "胜平负", "options": [], "combo": None}
        with Session(engine) as db:
            db.execute(text("""
                CREATE TABLE jc_play_snapshots (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  match_date DATE NOT NULL,
                  match_num VARCHAR(32) NOT NULL,
                  source VARCHAR(16) NOT NULL,
                  kickoff DATETIME NULL,
                  cutoff_at DATETIME NULL,
                  plays_json TEXT NOT NULL
                )
            """))
            db.execute(text("""
                CREATE TABLE jc_history_matches (
                  match_num VARCHAR(16) DEFAULT NULL,
                  match_date DATE NOT NULL,
                  score VARCHAR(16) DEFAULT NULL,
                  half_score VARCHAR(16) DEFAULT NULL,
                  result CHAR(1) DEFAULT NULL
                )
            """))
            db.execute(text("""
                INSERT INTO jc_play_snapshots
                  (match_date, match_num, source, kickoff, plays_json)
                VALUES ('2026-12-09', '周三001', 'model',
                        '2026-12-10 01:00:00', :p)
            """), {"p": json.dumps(plays, ensure_ascii=False)})
            db.execute(text("""
                INSERT INTO jc_history_matches
                  (match_num, match_date, score, half_score, result)
                VALUES ('周三001', '2026-12-10', '2:1', '1:0', '3')
            """))
            db.commit()

            with patch.object(s, "ensure_table", return_value=None):
                out = s.plays_stats(db, datetime.date(2026, 12, 10))

        # 这场仍计入 n（4 项能核），只是不进「五项全中」的分母。
        self.assertEqual(out["n"], 1)
        self.assertEqual(out["plays"][0]["n"], 0)
        self.assertEqual(out["full"]["n"], 0)
        self.assertEqual(out["full"]["rate"], None)


class PageFrozenTest(unittest.TestCase):
    def test_frozen_plays_are_attached_with_eval(self):
        engine = create_engine("sqlite://")
        with Session(engine) as db:
            db.execute(text("""
                CREATE TABLE jc_play_snapshots (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  match_date DATE NOT NULL,
                  match_num VARCHAR(32) NOT NULL,
                  source VARCHAR(16) NOT NULL,
                  kickoff DATETIME NULL,
                  cutoff_at DATETIME NULL,
                  plays_json TEXT NOT NULL
                )
            """))
            plays = dict(_plays(), origin="frozen", basis="t30",
                         source_label="赛前定版")
            db.execute(text("""
                INSERT INTO jc_play_snapshots
                  (match_date, match_num, source, kickoff, plays_json)
                VALUES ('2026-12-09', '周二001', 'model',
                        '2026-12-10 01:00:00', :p)
            """), {"p": json.dumps(plays, ensure_ascii=False)})
            db.commit()

            rows = [{"match_id": 1, "match_date": "2026-12-10",
                     "match_num": "周二001", "score": "2:1",
                     "half_score": "1:0", "result": "3"}]
            out = h._page_frozen(db, rows)

        self.assertIn(1, out)
        self.assertEqual(out[1]["origin"], "frozen")
        # 定版说明要用：比赛时间 + 业务日推算的本批停售时间。
        self.assertEqual(out[1]["kickoff_at"], "2026-12-10 01:00")
        self.assertEqual(out[1]["sale_end_at"], "2026-12-09 22:00")
        # 2:1、半场 1:0：胜平负首选主胜中，半全场首选胜胜中，其余首选/2选未覆盖。
        self.assertEqual(out[1]["eval"]["covered"], 2)

    def test_missing_snapshot_is_none(self):
        engine = create_engine("sqlite://")
        with Session(engine) as db:
            db.execute(text("""
                CREATE TABLE jc_play_snapshots (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  match_date DATE NOT NULL,
                  match_num VARCHAR(32) NOT NULL,
                  source VARCHAR(16) NOT NULL,
                  kickoff DATETIME NULL,
                  cutoff_at DATETIME NULL,
                  plays_json TEXT NOT NULL
                )
            """))
            db.commit()
            rows = [{"match_id": 1, "match_date": "2026-12-10",
                     "match_num": "周二001", "score": "2:1",
                     "half_score": "1:0", "result": "3"}]
            self.assertEqual(h._page_frozen(db, rows), {})


if __name__ == "__main__":
    unittest.main()
