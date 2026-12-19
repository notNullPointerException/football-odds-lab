# -*- coding: utf-8 -*-
"""预计首发替补补位单测：位置优先、门将只由门将补、不重复用人。

不碰 API、不碰 DB：只喂最小的替补行对象。
"""
import unittest
from types import SimpleNamespace

from prediction.predict import _pick_bench_replacement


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


if __name__ == "__main__":
    unittest.main()
