# -*- coding: utf-8 -*-
"""预计首发替补补位单测：位置优先、门将只由门将补、不重复用人。

不碰 API、不碰 DB：只喂最小的替补行对象。
"""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from prediction.predict import (_lineup_name_label, _pick_bench_replacement,
                                _projected_lineups_text,
                                _translate_names_once)


def _p(name, pos):
    return SimpleNamespace(player_name=name, player_position=pos)


class BenchReplacementTest(unittest.TestCase):
    def test_same_position_first(self):
        bench = [_p("Mid", "M"), _p("Def", "D")]
        used = set()
        rep = _pick_bench_replacement("D", bench, used)
        self.assertEqual(rep.player_name, "Def")
        self.assertEqual(used, {1})

    def test_outfield_fallback_never_uses_goalkeeper(self):
        bench = [_p("Keeper", "G"), _p("Forward", "F")]
        rep = _pick_bench_replacement("M", bench, set())
        self.assertEqual(rep.player_name, "Forward")

    def test_goalkeeper_only_replaced_by_goalkeeper(self):
        bench = [_p("Def", "D"), _p("Mid", "M")]
        self.assertIsNone(_pick_bench_replacement("G", bench, set()))

    def test_goalkeeper_uses_second_keeper(self):
        bench = [_p("Keeper1", "G"), _p("Keeper2", "G")]
        used = set()
        first = _pick_bench_replacement("G", bench, used)
        second = _pick_bench_replacement("G", bench, used)
        self.assertEqual((first.player_name, second.player_name),
                         ("Keeper1", "Keeper2"))

    def test_skips_players_without_name(self):
        bench = [_p(None, "D"), _p("Def", "D")]
        rep = _pick_bench_replacement("D", bench, set())
        self.assertEqual(rep.player_name, "Def")


class LineupNameLabelTest(unittest.TestCase):
    """首发显示名：英文在前，中文在括号里；翻译失败不留空括号。"""

    def test_english_then_chinese_then_position(self):
        self.assertEqual(_lineup_name_label("Raphinha", "拉菲尼亚", "F"),
                         "Raphinha(拉菲尼亚)(F)")

    def test_without_position(self):
        self.assertEqual(_lineup_name_label("Pedri", "佩德里", None),
                         "Pedri(佩德里)")

    def test_translation_missing_keeps_english_only(self):
        self.assertEqual(_lineup_name_label("Raphinha", None, "F"),
                         "Raphinha(F)")
        self.assertEqual(_lineup_name_label("Raphinha", "", "F"),
                         "Raphinha(F)")

    def test_invalid_translation_is_ignored(self):
        self.assertEqual(_lineup_name_label("Raphinha", "Raphinha", "F"),
                         "Raphinha(F)")
        self.assertEqual(_lineup_name_label("Raphinha", "abc", "F"),
                         "Raphinha(F)")

    def test_bench_replacement_suffix(self):
        self.assertEqual(_lineup_name_label("César Bonafé", "博纳费", "D/替"),
                         "César Bonafé(博纳费)(D/替)")

    def test_empty_name(self):
        self.assertEqual(_lineup_name_label("", "某人", "D"), "")


class _FakeResult:
    def __init__(self, row=None, rows=None):
        self._row = row
        self._rows = rows or []

    def fetchone(self):
        return self._row

    def fetchall(self):
        return self._rows


class _FakeDB:
    """最小 fake：区分「找参考场次」和「取首发/替补」两类查询。"""

    def __init__(self):
        self.starters = {
            11: [SimpleNamespace(player_id=1, player_name="Sergio Herrera",
                                 player_position="G", formation="4-3-3"),
                 SimpleNamespace(player_id=2, player_name="Rodri",
                                 player_position="M", formation="4-3-3")],
            22: [SimpleNamespace(player_id=3, player_name="Pedri",
                                 player_position="M", formation="4-2-3-1"),
                 SimpleNamespace(player_id=4, player_name="Raphinha",
                                 player_position="F", formation="4-2-3-1")],
        }

    def execute(self, query, params):
        q = str(query)
        if "d" in params:  # 参考场次
            return _FakeResult(row=SimpleNamespace(id=900, date=None))
        if "= 1" in q:  # 替补席
            return _FakeResult(rows=[])
        return _FakeResult(rows=self.starters.get(params["tid"], []))


class _FakeTranslateResp:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return {"choices": [{"message": {
            "content": json.dumps(self._payload, ensure_ascii=False)}}]}


class TranslateNamesSanitizerTest(unittest.TestCase):
    """模型偶尔会回「普雷布sl」这种中英混杂的坏译名，必须丢掉。"""

    def test_mixed_script_translation_is_rejected(self):
        payload = {"F. Prebsl": "普雷布sl", "Filip Prebsl": "普雷布斯尔"}
        with patch("httpx.post", return_value=_FakeTranslateResp(payload)):
            out = _translate_names_once(list(payload), mem={})
        self.assertEqual(out, {"Filip Prebsl": "普雷布斯尔"})

    def test_initial_prefix_is_stripped(self):
        with patch("httpx.post",
                   return_value=_FakeTranslateResp({"A. McCarthy": "麦卡锡"})):
            out = _translate_names_once(["A. McCarthy"], mem={})
        self.assertEqual(out, {"A. McCarthy": "麦卡锡"})

    def test_media_nickname_with_leading_initial_is_kept(self):
        payload = {"Cristiano Ronaldo": "C罗", "Bernardo Silva": "B席"}
        with patch("httpx.post", return_value=_FakeTranslateResp(payload)):
            out = _translate_names_once(list(payload), mem={})
        self.assertEqual(out, payload)


class ProjectedLineupTextTest(unittest.TestCase):
    fixture = {"id": 1, "home_id": 11, "away_id": 22,
               "home_name": "Osasuna", "away_name": "Villarreal",
               "date": "2026-12-20 04:00:00"}

    def test_projected_names_are_english_then_chinese(self):
        zh = {1: "塞尔吉奥·埃雷拉", 2: "罗德里", 3: "佩德里", 4: "拉菲尼亚"}
        with patch("prediction.predict._resolve_player_names", return_value=zh):
            text = _projected_lineups_text(_FakeDB(), self.fixture)
        self.assertIn("Sergio Herrera(塞尔吉奥·埃雷拉)(G)", text)
        self.assertIn("Rodri(罗德里)(M)", text)
        self.assertIn("Raphinha(拉菲尼亚)(F)", text)

    def test_translation_failure_falls_back_to_english(self):
        with patch("prediction.predict._resolve_player_names",
                   side_effect=RuntimeError("llm down")):
            text = _projected_lineups_text(_FakeDB(), self.fixture)
        self.assertIn("Sergio Herrera(G)", text)
        self.assertIn("Raphinha(F)", text)
        self.assertNotIn("()", text)


if __name__ == "__main__":
    unittest.main()
