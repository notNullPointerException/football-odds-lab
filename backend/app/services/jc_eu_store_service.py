# -*- coding: utf-8 -*-
"""竞彩欧赔存档 —— 让「赛前抓到的欧赔」在比赛变成历史后仍然可见。

【为什么需要单独一张表】
  · 500 的平均欧赔只在赛前在售期提供：比赛停售后，trade 映射页不再列它，
    实时接口也就没有 fid 可拉；
  · 历史页不能拿竞彩收盘赔率冒充欧赔，更不能不存在的现编一条；
  · 所以在实时抓到时把欧赔按 (开球日, 场次号) 落库，历史页直接读存档。
    比赛变成历史后，页面显示的是它赛前最后一次抓到的平均值。

【主键口径】
  · match_date 用【开球自然日】。体彩历史表 jc_history_matches.match_date
    就是开球日（凌晨场次属于前一个竞彩销售日，但 matchDate 仍是实际开球日）；
  · 同一场次号每周都会重复（周五001），必须带日期；
  · 实时 payload 里没有体彩 matchId，用 (开球日, 场次号) 才能和历史表对齐。

【失败边界】
  · 存档是增强功能：数据库不可用时只记一次日志，绝不拖垮盘口页；
  · 只写抓到的真实欧赔，抓不到不写空行，历史页也就不可能显示假数据。
"""
from __future__ import annotations

import re
import threading
import time

from loguru import logger
from sqlalchemy import text

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SIDE_KEYS = ("h", "d", "a")

_lock = threading.Lock()
_ensured = False
_last_stored: dict = {}      # (date, num) -> (h, d, a)
_last_error_at = 0.0
_ERROR_LOG_INTERVAL = 300.0


def ensure_table(db) -> None:
    db.execute(text("""
        CREATE TABLE IF NOT EXISTS jc_eu_odds (
          match_date DATE         NOT NULL,
          match_num  VARCHAR(16)  NOT NULL,
          home       VARCHAR(64)  DEFAULT NULL,
          away       VARCHAR(64)  DEFAULT NULL,
          eu_home    DECIMAL(7,3) DEFAULT NULL,
          eu_draw    DECIMAL(7,3) DEFAULT NULL,
          eu_away    DECIMAL(7,3) DEFAULT NULL,
          payback    DECIMAL(6,2) DEFAULT NULL,
          snapshot   VARCHAR(32)  DEFAULT NULL,
          bookmaker  VARCHAR(16)  DEFAULT NULL,
          source     VARCHAR(16)  DEFAULT NULL,
          created_at DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP
                                  ON UPDATE CURRENT_TIMESTAMP,
          PRIMARY KEY (match_date, match_num),
          KEY ix_jc_eu_num (match_num)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """))
    db.commit()


def ensure_once(db) -> None:
    global _ensured
    if _ensured:
        return
    with _lock:
        if not _ensured:
            ensure_table(db)
            _ensured = True


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f > 1.0 else None


def collect_rows(days: list) -> list:
    """从实时 payload 里提取有欧赔的场次，键=(开球日, 场次号)。纯函数。"""
    out = []
    for day in days or []:
        for m in day.get("matches") or []:
            eu = m.get("eu")
            if not isinstance(eu, dict):
                continue
            h, d, a = (_num(eu.get(k)) for k in _SIDE_KEYS)
            if h is None or d is None or a is None:
                continue
            date = str(m.get("kickoff") or "").strip()[:10]
            num = str(m.get("match_num") or "").strip()
            if not _DATE_RE.match(date) or not num:
                continue
            out.append({
                "date": date,
                "num": num,
                "home": str(m.get("home") or "")[:64] or None,
                "away": str(m.get("away") or "")[:64] or None,
                "h": h, "d": d, "a": a,
                "payback": eu.get("payback"),
                "snapshot": str(eu.get("snapshot") or "")[:32] or None,
                "bookmaker": str(eu.get("bookmaker") or "平均欧赔")[:16],
                "source": str(eu.get("source") or "500")[:16],
            })
    return out


def upsert_rows(db, rows: list, batch: int = 500) -> int:
    """批量写存档。调用方负责 commit；同键覆盖成最新一次抓到的值。"""
    if not rows:
        return 0
    sql = text("""
        INSERT INTO jc_eu_odds
          (match_date, match_num, home, away, eu_home, eu_draw, eu_away,
           payback, snapshot, bookmaker, source)
        VALUES
          (:date, :num, :home, :away, :h, :d, :a,
           :payback, :snapshot, :bookmaker, :source) AS new
        ON DUPLICATE KEY UPDATE
          home      = COALESCE(new.home, jc_eu_odds.home),
          away      = COALESCE(new.away, jc_eu_odds.away),
          eu_home   = new.eu_home,
          eu_draw   = new.eu_draw,
          eu_away   = new.eu_away,
          payback   = COALESCE(new.payback, jc_eu_odds.payback),
          snapshot  = COALESCE(new.snapshot, jc_eu_odds.snapshot),
          bookmaker = COALESCE(new.bookmaker, jc_eu_odds.bookmaker),
          source    = COALESCE(new.source, jc_eu_odds.source)
    """)
    n = 0
    for i in range(0, len(rows), batch):
        db.execute(sql, rows[i:i + batch])
        n += len(rows[i:i + batch])
    return n


def store_days(days: list, force: bool = False) -> int:
    """把本轮实时抓到的欧赔落库；无变化不重复写，失败不抛异常。

    只在值变化时 upsert（或进程启动后的第一次），避免每次 15s 重建
    payload 都无谓地写一遍 30 多行。
    """
    global _last_error_at
    rows = collect_rows(days)
    if not rows:
        return 0

    with _lock:
        todo = []
        for r in rows:
            key = (r["date"], r["num"])
            fp = (round(r["h"], 3), round(r["d"], 3), round(r["a"], 3))
            if force or _last_stored.get(key) != fp:
                todo.append(r)
        if not todo:
            return 0

    # 不在锁内做 DB I/O：写库慢时不能卡住同一进程里的实时请求。
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        ensure_once(db)
        n = upsert_rows(db, todo)
        db.commit()
    except Exception as e:
        db.rollback()
        now = time.time()
        if now - _last_error_at > _ERROR_LOG_INTERVAL:
            _last_error_at = now
            logger.warning(f"竞彩欧赔存档失败(实时欧赔不受影响): {type(e).__name__}: {e}")
        return 0
    finally:
        db.close()

    with _lock:
        for r in todo:
            _last_stored[(r["date"], r["num"])] = (
                round(r["h"], 3), round(r["d"], 3), round(r["a"], 3))
    return n


def _devig(h, d, a):
    try:
        inv = [1.0 / float(x) for x in (h, d, a)]
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    total = sum(inv)
    if not total:
        return None
    return [x / total for x in inv]


def _key(date, num) -> tuple:
    d = str(date or "")
    return (d[:10], str(num or "").strip())


def _row_key(r) -> tuple:
    """历史行 (match_date/match_num) 或普通 dict (date/num) 都能取键。"""
    if "match_date" in r.keys():
        num = r["match_num"] if "match_num" in r.keys() else r["num"]
        return _key(r["match_date"], num)
    return _key(r["date"], r["num"])


def load_for(db, rows) -> dict:
    """读当前页历史比赛对应的欧赔存档。返回 {(开球日, 场次号): eu 块}。

    查询失败按「没有存档」处理并返回空，历史页照常展示，不因增强列报错。
    """
    pairs, params = [], {}
    for i, r in enumerate(rows or []):
        date, num = _row_key(r)
        if not _DATE_RE.match(date) or not num:
            continue
        pairs.append(f"(:d{i}, :n{i})")
        params[f"d{i}"], params[f"n{i}"] = date, num
    if not pairs:
        return {}

    try:
        ensure_once(db)
        found = db.execute(text(f"""
            SELECT match_date, match_num, eu_home, eu_draw, eu_away,
                   payback, snapshot, bookmaker, source
            FROM jc_eu_odds
            WHERE (match_date, match_num) IN ({", ".join(pairs)})
        """), params).mappings().all()
    except Exception as e:
        logger.debug(f"读取竞彩欧赔存档失败(历史页照常显示): {type(e).__name__}: {e}")
        return {}

    out = {}
    for r in found:
        probs = _devig(r["eu_home"], r["eu_draw"], r["eu_away"])
        if not probs:
            continue
        out[_key(r["match_date"], r["match_num"])] = {
            "h": float(r["eu_home"]),
            "d": float(r["eu_draw"]),
            "a": float(r["eu_away"]),
            "p_h": round(probs[0], 4),
            "p_d": round(probs[1], 4),
            "p_a": round(probs[2], 4),
            "payback": float(r["payback"]) if r["payback"] is not None else None,
            "snapshot": r["snapshot"],
            "bookmaker": r["bookmaker"] or "平均欧赔",
            "source": r["source"] or "500",
            "origin": "stored",
        }
    return out


def page_map(db, rows) -> dict:
    """按 history 行返回 {match_id: eu}，方便直接挂到列表数据上。"""
    got = load_for(db, rows)
    out = {}
    for r in rows or []:
        eu = got.get(_row_key(r))
        if r["match_id"] is not None and eu:
            out[int(r["match_id"])] = eu
    return out
