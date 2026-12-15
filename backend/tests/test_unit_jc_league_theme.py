# -*- coding: utf-8 -*-
"""竞彩联赛色/图标：上游 backColor 必须是严格 6 位十六进制，未知联赛不猜图标。"""
import unittest
from pathlib import Path

from app.api import jc


class JcLeagueThemeTest(unittest.TestCase):
    def test_back_color_normalized(self):
        self.assertEqual(jc._league_color("FF7000"), "#FF7000")
        self.assertEqual(jc._league_color("#db31ee"), "#DB31EE")
        self.assertEqual(jc._league_color(" 0066ff "), "#0066FF")

    def test_bad_back_color_rejected(self):
        for bad in (None, "", "red", "FF700", "FF70000", "GG7000", "#"):
            self.assertIsNone(jc._league_color(bad), bad)

    def test_premier_league_uses_lion_logo(self):
        # API-Football 的英超联赛 id=39，官方标志就是狮子；图标走本地静态文件。
        self.assertEqual(jc._league_logo("EPL"), "/league-logos/39.png")
        self.assertEqual(jc._league_logo("epl"), jc._league_logo("EPL"))

    def test_all_mapped_logo_assets_exist(self):
        root = Path(__file__).resolve().parents[1] / "static" / "league-logos"
        for code, league_id in jc._LEAGUE_LOGO_IDS.items():
            path = root / f"{league_id}.png"
            self.assertTrue(path.is_file(), f"{code} -> {path} 不存在")
            self.assertGreater(path.stat().st_size, 0, f"{path} 是空文件")

    def test_unknown_league_has_no_logo(self):
        for bad in (None, "", "NOPE"):
            self.assertIsNone(jc._league_logo(bad), bad)


if __name__ == "__main__":
    unittest.main()
