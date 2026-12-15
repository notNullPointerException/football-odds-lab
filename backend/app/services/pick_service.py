# -*- coding: utf-8 -*-
"""高命中精选 —— 按「同赔区间历史命中率」挑比赛（市场校准，不掺模型分）。

【为什么不用模型头】
tools/backtest_heads.py 全量 854 场复算：prob 0.6597 / λ 0.6639，都劣于
频率基准 0.6432，且三头名次每月换一次 —— 没有稳定 skill。所以「精选」
不走模型投票，只做一件有 8 万场样本支撑的事：

  把每场的最小赔率（市场最看好的一路）分档，算历史命中率。

jc_history_matches（2014-12 至今，收盘价）实测单调、逐年稳定：
  S  < 1.10      ~85%
  A+ 1.10-1.20   ~79%
  A  1.20-1.30   ~73%
  B  1.30-1.40   ~65%
数字不写死，每次现算（10 分钟缓存），库变了大盘自动跟着走。

【口径】
- 命中 = 最小赔率那一路的赛果与 result 一致（3/1/0）。
- 只统计 result 与三条赔率都齐全的行；取消/延期场次 result 为 NULL，天然排除。
- 当前在售场次才进精选（match_status == Selling），最多返回 limit 场。
- 这是历史统计展示，不是投注建议；前端必须带免责声明。
"""
from __future__ import annotations

import threading
import time

from sqlalchemy import text

# (key, lo, hi, 中文标签) —— lo 含、hi 不含。
# 只用「历史命中」描述，不写「稳/包/必/保证」等承诺性措辞：足球是圆的。
_TIERS = [
    ("S", 0.0, 1.10, "高命中"),
    ("A+", 1.10, 1.20, "较高命中"),
    ("A", 1.20, 1.30, "中等命中"),
    ("B", 1.30, 1.40, "可看"),
]
_TIER_BY_KEY = {t[0]: t for t in _TIERS}

_SIDE_KEYS = ("h", "d", "a")
_SIDE_NAMES = {"h": "主胜", "d": "平局", "a": "客胜"}
_RESULT_OF_SIDE = {"h": "3", "d": "1", "a": "0"}

_CACHE_TTL = 600.0
_cache = {"at": 0.0, "data": None}
_lock = threading.Lock()


def tier_of(odds: float) -> str | None:
    for key, lo, hi, _label in _TIERS:
        if lo <= odds < hi:
            return key
    return None


def _wilson(hits: int, n: int, z: float = 1.96) -> tuple[float | None, float | None]:
    if n <= 0:
        return None, None
    p = hits / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    margin = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5)
    return (c - margin) / d, (c + margin) / d


def _compute() -> dict:
    """现算分档统计。只有这里碰 DB；结果进 _cache。"""
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        rows = db.execute(text("""
            SELECT CASE WHEN LEAST(odds_home, odds_draw, odds_away) < 1.10 THEN 'S'
                        WHEN LEAST(odds_home, odds_draw, odds_away) < 1.20 THEN 'A+'
                        WHEN LEAST(odds_home, odds_draw, odds_away) < 1.30 THEN 'A'
                        WHEN LEAST(odds_home, odds_draw, odds_away) < 1.40 THEN 'B'
                   END AS tier,
                   COUNT(*) AS n,
                   SUM(CASE
                         WHEN LEAST(odds_home, odds_draw, odds_away) = odds_home
                              AND result = '3' THEN 1
                         WHEN LEAST(odds_home, odds_draw, odds_away) = odds_draw
                              AND result = '1' THEN 1
                         WHEN LEAST(odds_home, odds_draw, odds_away) = odds_away
                              AND result = '0' THEN 1
                         ELSE 0 END) AS hits
            FROM jc_history_matches
            WHERE result IS NOT NULL
              AND odds_home IS NOT NULL AND odds_draw IS NOT NULL AND odds_away IS NOT NULL
            GROUP BY tier
            ORDER BY tier
        """)).mappings().all()
        span = db.execute(text("""
            SELECT COUNT(*) AS n, MIN(match_date) AS lo, MAX(match_date) AS hi
            FROM jc_history_matches
            WHERE result IS NOT NULL
              AND odds_home IS NOT NULL AND odds_draw IS NOT NULL AND odds_away IS NOT NULL
        """)).mappings().first()
    finally:
        db.close()

    by_tier = {r["tier"]: r for r in rows if r["tier"]}
    tiers = []
    for key, lo, hi, label in _TIERS:
        r = by_tier.get(key) or {}
        n = int(r.get("n") or 0)
        hits = int(r.get("hits") or 0)
        low, high = _wilson(hits, n)
        tiers.append({
            "tier": key,
            "label": label,
            "lo": lo,
            "hi": hi,
            "n": n,
            "hits": hits,
            "rate": round(hits / n, 4) if n else None,
            "ci_low": round(low, 4) if low is not None else None,
            "ci_high": round(high, 4) if high is not None else None,
        })

    return {
        "tiers": tiers,
        "sample": int(span["n"] or 0) if span else 0,
        "first_date": span["lo"].isoformat() if span and span["lo"] else None,
        "last_date": span["hi"].isoformat() if span and span["hi"] else None,
        "computed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def bucket_stats(force: bool = False) -> dict:
    """分档统计（10 分钟缓存）。DB 不可用时返回空档，不抛 —— 精选是附加功能。"""
    now = time.time()
    if not force and _cache["data"] is not None and now - _cache["at"] < _CACHE_TTL:
        return _cache["data"]
    with _lock:
        if not force and _cache["data"] is not None and time.time() - _cache["at"] < _CACHE_TTL:
            return _cache["data"]
        data = _compute()
        _cache.update(at=time.time(), data=data)
        return data


def build_picks(days: list, limit: int = 12) -> list:
    """从赛事 payload 的 days 里挑出在售、最小赔率 < 1.40 的场次。

    返回按赔率升序（历史命中率从高到低）的列表；同赔率按开球时间。
    """
    stats = bucket_stats()
    tiers = {t["tier"]: t for t in stats.get("tiers") or []}

    picks = []
    for day in days or []:
        for m in day.get("matches") or []:
            if m.get("match_status") != "Selling":
                continue
            had = m.get("had") or {}
            odds = {}
            for k in _SIDE_KEYS:
                v = had.get(k)
                if not isinstance(v, (int, float)) or v <= 1:
                    odds = {}
                    break
                odds[k] = float(v)
            if not odds:
                continue
            side = min(_SIDE_KEYS, key=lambda k: odds[k])
            fav = odds[side]
            tier = tier_of(fav)
            if not tier:
                continue
            t = tiers.get(tier) or {}
            p = had.get(f"p_{side}")
            picks.append({
                "match_num": m.get("match_num"),
                "league": m.get("league"),
                # 跟着赛事行一起带出联赛主题（颜色/图标），精选卡不另算一套。
                "league_code": m.get("league_code"),
                "league_color": m.get("league_color"),
                "league_logo": m.get("league_logo"),
                "home": m.get("home"),
                "away": m.get("away"),
                "kickoff": m.get("kickoff"),
                "fixture_id": m.get("fixture_id"),
                "side": side,
                "side_label": _SIDE_NAMES[side],
                "odds": round(fav, 3),
                "market_prob": round(p, 4) if isinstance(p, (int, float)) else None,
                # 精选腿来自胜平负，只能跟着 HAD 的单关状态走；
                # hhad 单关不代表这一注能单场投。缺字段一律 False（别默认能单关）。
                "single": bool(had.get("single")),
                "tier": tier,
                "tier_label": t.get("label"),
                "hist_n": t.get("n"),
                "hist_rate": t.get("rate"),
                "ci_low": t.get("ci_low"),
                "ci_high": t.get("ci_high"),
            })

    picks.sort(key=lambda x: (x["odds"], x.get("kickoff") or ""))
    return picks[:max(1, int(limit or 12))]


def public_stats() -> dict:
    """给前端解释「凭什么这么挑」的统计摘要。"""
    s = bucket_stats()
    return {
        "sample": s.get("sample"),
        "first_date": s.get("first_date"),
        "last_date": s.get("last_date"),
        "computed_at": s.get("computed_at"),
        "tiers": s.get("tiers") or [],
    }
