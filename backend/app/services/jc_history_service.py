# -*- coding: utf-8 -*-
"""竞彩（体彩）历史比赛结果 —— 落库、查询、统计。

【为什么要有这张表】
体彩历史结果只存在于上游 `getUniformMatchResultV1`（回溯到 2014-12），
每次翻「历史分析」都去抓 = 上百次 HTTP、十几分钟，不可用。把 8 万多场
一次性落库后，查询走本地索引，单页 ~10ms。

【数据来源与口径】
- 比赛日期、队名、竞彩赔率(h/d/a)、让球线(goalLine)、比分(sectionsNo999)
  一律按上游原值落库，不做时点校正。
- 赔率是**收盘价**（与 sfc_issue_matches.had_* 的历史行同源）。
- 赛果 result 用竞彩口径：3=主胜 1=平 0=客胜，由比分推导；比分缺失为 NULL。
- 上游的 `winFlag`（H/D/A）存在 win_flag 列，仅作交叉核对，展示用 result。

表由 ensure_table() 幂等创建；存量库升级时调用一次即可，不需要 alembic
（项目约定：predictions / scheduler_* 这类 raw SQL 表都手动建）。
"""
from __future__ import annotations

import re
import threading
from datetime import date, datetime

from sqlalchemy import text

# 比分形如 "2:1"；体彩对取消/延期场次会给空或非数字，一律当 NULL，不猜。
_SCORE_RE = re.compile(r"^\s*(\d+)\s*:\s*(\d+)\s*$")

# 读接口每请求都跑一遍 CREATE TABLE IF NOT EXISTS 是浪费（DDL 要拿元数据锁）。
# 进程内只建一次；表不存在时第一次请求顺手建，之后全跳过。
_ensure_lock = threading.Lock()
_ensured = False


def ensure_once(db) -> None:
    global _ensured
    if _ensured:
        return
    with _ensure_lock:
        if not _ensured:
            ensure_table(db)
            _ensured = True


def ensure_table(db) -> None:
    db.execute(text("""
        CREATE TABLE IF NOT EXISTS jc_history_matches (
          match_id    BIGINT       NOT NULL,
          match_date  DATE         NOT NULL,
          match_num   VARCHAR(16)  DEFAULT NULL,
          league_id   INT          DEFAULT NULL,
          league      VARCHAR(64)  DEFAULT NULL,
          home        VARCHAR(64)  NOT NULL,
          away        VARCHAR(64)  NOT NULL,
          odds_home   DECIMAL(7,3) DEFAULT NULL,
          odds_draw   DECIMAL(7,3) DEFAULT NULL,
          odds_away   DECIMAL(7,3) DEFAULT NULL,
          goal_line   DECIMAL(5,2) DEFAULT NULL,
          score       VARCHAR(16)  DEFAULT NULL,
          half_score  VARCHAR(16)  DEFAULT NULL,
          result      CHAR(1)      DEFAULT NULL,
          win_flag    CHAR(1)      DEFAULT NULL,
          created_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP
                                   ON UPDATE CURRENT_TIMESTAMP,
          PRIMARY KEY (match_id),
          KEY ix_jc_hist_date (match_date),
          KEY ix_jc_hist_league_date (league_id, match_date),
          KEY ix_jc_hist_num (match_date, match_num),
          KEY ix_jc_hist_names (home, away)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """))
    db.commit()


def _clean(s) -> str:
    """体彩对队名做视觉对齐填充（"瑞  士"），空格是排版不是名字。"""
    return re.sub(r"\s+", "", str(s or ""))


def _dec(v):
    s = str(v or "").strip()
    return s or None


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _line(v):
    """goalLine -> 数值。体彩用 "-1"/"+1" 表示主队让球/受让。空/坏值 -> None。"""
    s = str(v or "").strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def result_of(score) -> str | None:
    """比分 -> 竞彩赛果 3/1/0。解析不出（空、延期、带 *）返回 None。"""
    m = _SCORE_RE.match(str(score or ""))
    if not m:
        return None
    h, a = int(m.group(1)), int(m.group(2))
    return "3" if h > a else ("1" if h == a else "0")


def _result_from_win_flag(v) -> str | None:
    return {"H": "3", "D": "1", "A": "0"}.get(str(v or "").strip().upper())


def normalize(raw: dict) -> dict | None:
    """把缓存行或上游 matchResult 行统一成 jc_history_matches 的列。

    两种输入：
      · tools/jc_history_cache.json：id/d/h/a/oh/od/oa/line/num/sc
      · 上游 API 原始行：matchId/matchDate/home.../sectionsNo999/leagueName...
    """
    if "matchId" in raw or "allHomeTeam" in raw:
        score = _dec(raw.get("sectionsNo999"))
        return {
            "match_id": _int(raw.get("matchId")),
            "match_date": (str(raw.get("matchDate") or "").strip() or None),
            "match_num": _clean(raw.get("matchNumStr")) or None,
            "league_id": _int(raw.get("leagueId")),
            "league": _clean(raw.get("leagueNameAbbr") or raw.get("leagueName")) or None,
            "home": _clean(raw.get("allHomeTeam")),
            "away": _clean(raw.get("allAwayTeam")),
            "odds_home": _dec(raw.get("h")),
            "odds_draw": _dec(raw.get("d")),
            "odds_away": _dec(raw.get("a")),
            "goal_line": _line(raw.get("goalLine")),
            "score": score,
            "half_score": _dec(raw.get("sectionsNo1")),
            "result": result_of(score) or _result_from_win_flag(raw.get("winFlag")),
            "win_flag": (str(raw.get("winFlag") or "").strip().upper() or None),
        }
    score = _dec(raw.get("sc"))
    return {
        "match_id": _int(raw.get("id")),
        "match_date": (str(raw.get("d") or "").strip() or None),
        "match_num": _clean(raw.get("num")) or None,
        "league_id": None,
        "league": None,
        "home": _clean(raw.get("h")),
        "away": _clean(raw.get("a")),
        "odds_home": _dec(raw.get("oh")),
        "odds_draw": _dec(raw.get("od")),
        "odds_away": _dec(raw.get("oa")),
        "goal_line": _line(raw.get("line")),
        "score": score,
        "half_score": None,
        "result": result_of(score),
        "win_flag": None,
    }


_COLS = ("match_id", "match_date", "match_num", "league_id", "league", "home", "away",
         "odds_home", "odds_draw", "odds_away", "goal_line", "score", "half_score",
         "result", "win_flag")

# 🔴 用 COALESCE(new.x, 旧值)：缓存导入没有联赛，补联赛的重抓会带全字段。
#    两条路可以任意顺序重跑，都不会把已有信息清成 NULL。
_UPSERT = f"""
INSERT INTO jc_history_matches ({", ".join(_COLS)})
VALUES ({", ".join(":" + c for c in _COLS)}) AS new
ON DUPLICATE KEY UPDATE
  match_date = new.match_date,
  match_num  = COALESCE(new.match_num, jc_history_matches.match_num),
  league_id  = COALESCE(new.league_id, jc_history_matches.league_id),
  league     = COALESCE(new.league, jc_history_matches.league),
  home       = new.home,
  away       = new.away,
  odds_home  = COALESCE(new.odds_home, jc_history_matches.odds_home),
  odds_draw  = COALESCE(new.odds_draw, jc_history_matches.odds_draw),
  odds_away  = COALESCE(new.odds_away, jc_history_matches.odds_away),
  goal_line  = COALESCE(new.goal_line, jc_history_matches.goal_line),
  score      = COALESCE(new.score, jc_history_matches.score),
  half_score = COALESCE(new.half_score, jc_history_matches.half_score),
  result     = COALESCE(new.result, jc_history_matches.result),
  win_flag   = COALESCE(new.win_flag, jc_history_matches.win_flag)
"""


def upsert_rows(db, rows: list, batch: int = 1000) -> int:
    """批量写入/更新。返回写进行数（含更新）。调用方负责 commit。"""
    n = 0
    buf = []
    for raw in rows:
        r = normalize(raw)
        # 上游偶尔给 0 / 空日期；这种行无法按日期查，直接丢，别让一条脏数据炸整批
        if not r or not r["match_id"] or not r["match_date"] or not r["home"] or not r["away"]:
            continue
        buf.append(r)
        if len(buf) >= batch:
            db.execute(text(_UPSERT), buf)
            n += len(buf)
            buf = []
    if buf:
        db.execute(text(_UPSERT), buf)
        n += len(buf)
    return n


def _where(start, end, league, q, settled=False) -> tuple[str, dict]:
    cond, params = [], {}
    if start:
        cond.append("match_date >= :start")
        params["start"] = start
    if end:
        cond.append("match_date <= :end")
        params["end"] = end
    if league:
        cond.append("league = :league")
        params["league"] = league
    if q:
        cond.append("(home LIKE :q OR away LIKE :q OR league LIKE :q OR match_num LIKE :q)")
        params["q"] = f"%{q}%"
    if settled:
        cond.append("result IS NOT NULL")
    return (" WHERE " + " AND ".join(cond)) if cond else "", params


def list_matches(page: int = 1, page_size: int = 20, start: str | None = None,
                 end: str | None = None, league: str | None = None,
                 q: str | None = None, settled: bool = False) -> dict:
    """分页读历史比赛，附当前筛选条件下的汇总统计。

    两个查询都走 idx_jc_hist_date / idx_jc_hist_league_date：
    COUNT(*) 与统计只在筛选范围内聚合；列表 `ORDER BY match_date DESC, match_id DESC`
    与索引方向一致，翻到很后面的页也只是一次索引范围扫描 + LIMIT。
    """
    from app.db.session import SessionLocal

    page = max(1, int(page or 1))
    page_size = min(100, max(1, int(page_size or 20)))
    where, params = _where(start, end, league, q, settled)

    db = SessionLocal()
    try:
        ensure_once(db)
        total = db.execute(
            text(f"SELECT COUNT(*) FROM jc_history_matches{where}"), params).scalar() or 0

        # 统计只算有赛果的行；赔率缺失的行不参与平均赔率（本接口不输出赔率均值）
        agg = db.execute(text(f"""
            SELECT COUNT(*) AS settled,
                   SUM(result = '3') AS home_win,
                   SUM(result = '1') AS draw,
                   SUM(result = '0') AS away_win,
                   AVG(CASE WHEN score REGEXP '^[0-9]+:[0-9]+$' THEN
                       CAST(SUBSTRING_INDEX(score, ':', 1) AS UNSIGNED)
                       + CAST(SUBSTRING_INDEX(score, ':', -1) AS UNSIGNED)
                   END) AS avg_goals,
                   AVG(CASE WHEN score REGEXP '^[0-9]+:[0-9]+$' THEN
                       CASE WHEN CAST(SUBSTRING_INDEX(score, ':', 1) AS UNSIGNED)
                                 + CAST(SUBSTRING_INDEX(score, ':', -1) AS UNSIGNED) > 2
                            THEN 1 ELSE 0 END
                   END) AS over25
            FROM jc_history_matches{where}
              {"AND" if where else "WHERE"} result IS NOT NULL
        """), params).mappings().first() or {}

        offset = (page - 1) * page_size
        rows = db.execute(text(f"""
            SELECT match_id, match_date, match_num, league, home, away,
                   odds_home, odds_draw, odds_away, goal_line,
                   score, half_score, result
            FROM jc_history_matches{where}
            ORDER BY match_date DESC, match_id DESC
            LIMIT :limit OFFSET :offset
        """), {**params, "limit": page_size, "offset": offset}).mappings().all()

        settled = int(agg.get("settled") or 0)
        home_win, draw, away_win = (int(agg.get(k) or 0) for k in
                                    ("home_win", "draw", "away_win"))
        summary = {
            "matches": total,
            "settled": settled,
            "home_win": home_win,
            "draw": draw,
            "away_win": away_win,
            "home_pct": round(home_win / settled, 4) if settled else None,
            "draw_pct": round(draw / settled, 4) if settled else None,
            "away_pct": round(away_win / settled, 4) if settled else None,
            "avg_goals": round(float(agg["avg_goals"]), 3) if agg.get("avg_goals") is not None else None,
            "over25_pct": round(float(agg["over25"]), 4) if agg.get("over25") is not None else None,
        }

        data = []
        for r in rows:
            data.append({
                "match_id": r["match_id"],
                "date": r["match_date"].isoformat() if isinstance(r["match_date"], (date, datetime)) else str(r["match_date"]),
                "num": r["match_num"],
                "league": r["league"],
                "home": r["home"],
                "away": r["away"],
                "odds": {"h": float(r["odds_home"]) if r["odds_home"] is not None else None,
                         "d": float(r["odds_draw"]) if r["odds_draw"] is not None else None,
                         "a": float(r["odds_away"]) if r["odds_away"] is not None else None},
                "line": float(r["goal_line"]) if r["goal_line"] is not None else None,
                "score": r["score"],
                "half_score": r["half_score"],
                "result": r["result"],
            })
        return {"page": page, "page_size": page_size, "total": total,
                "summary": summary, "data": data}
    finally:
        db.close()


def meta() -> dict:
    """数据覆盖范围 + 联赛清单（给前端筛选下拉）。"""
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        ensure_once(db)
        row = db.execute(text("""
            SELECT COUNT(*) AS n, MIN(match_date) AS lo, MAX(match_date) AS hi
            FROM jc_history_matches
        """)).mappings().first()
        leagues = db.execute(text("""
            SELECT league, COUNT(*) AS n
            FROM jc_history_matches
            WHERE league IS NOT NULL AND league <> ''
            GROUP BY league
            ORDER BY n DESC, league
        """)).mappings().all()
        return {
            "total": int(row["n"] or 0),
            "first_date": row["lo"].isoformat() if row["lo"] else None,
            "last_date": row["hi"].isoformat() if row["hi"] else None,
            "leagues": [{"league": r["league"], "count": int(r["n"])} for r in leagues],
        }
    finally:
        db.close()
