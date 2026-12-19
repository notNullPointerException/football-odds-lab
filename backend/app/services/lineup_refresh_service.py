# -*- coding: utf-8 -*-
"""临近开赛的预计首发/伤停文本定时刷新。

为什么需要：预测在生成那一刻只拉一次首发/伤停。官方名单通常赛前 1 小时才
公布，早生成的卡会一直显示「预计首发」；上一场替补席也会随新比赛结束而变化。
这个任务只刷新 predictions.llm_lineups / llm_injuries 两列，**不动概率、玩法
和主推**，避免把已经下注的推荐改掉。官方首发一旦拿到就不再重复刷新。

成本控制：每场 3 小时内最多查一次（Redis TTL），每轮最多 20 场。
"""
from __future__ import annotations

from datetime import datetime

from loguru import logger
from sqlalchemy import text

from app.core.redis_client import get_redis

REFRESH_TTL_SECONDS = 3 * 3600
NEAR_KICKOFF_MINUTES = 120
NEAR_TTL_SECONDS = 20 * 60
MAX_PER_RUN = 20
MIN_LEAD_MINUTES = 30
MAX_LEAD_HOURS = 24


def _redis_key(fixture_id) -> str:
    return f"lineup:refresh:{fixture_id}"


def _recently_refreshed(fixture_id) -> bool:
    try:
        r = get_redis()
        return bool(r and r.exists(_redis_key(fixture_id)))
    except Exception as e:
        logger.debug(f"预计首发刷新 TTL 读取失败 fixture={fixture_id}: {e}")
        return False


def _mark_refreshed(fixture_id, ttl: int = REFRESH_TTL_SECONDS) -> None:
    try:
        r = get_redis()
        if r:
            r.setex(_redis_key(fixture_id), ttl, "1")
    except Exception as e:
        logger.debug(f"预计首发刷新 TTL 写入失败 fixture={fixture_id}: {e}")


def _candidates(db) -> list[dict]:
    """列出 45 分钟~24 小时内、首发尚未确认的已有预测。"""
    rows = db.execute(text(f"""
        SELECT p.fixture_id, f.home_id, f.away_id, f.date,
               f.home_name, f.away_name, f.league_name,
               p.llm_lineups, p.llm_injuries
        FROM predictions p
        JOIN fixtures f ON f.id = p.fixture_id
        WHERE f.status_short = 'NS'
          AND f.date > DATE_ADD(NOW(), INTERVAL {MIN_LEAD_MINUTES} MINUTE)
          AND f.date <= DATE_ADD(NOW(), INTERVAL {MAX_LEAD_HOURS} HOUR)
          AND (p.llm_lineups IS NULL OR p.llm_lineups NOT LIKE '确认首发%')
        ORDER BY f.date ASC
        LIMIT {MAX_PER_RUN * 3}
    """)).mappings().all()
    return [dict(r) for r in rows]


def _pick_lineup(stored, new) -> str:
    """官方首发永远优先；确认过的不能被预计首发/失败提示降级。"""
    stored = str(stored or "")
    new = str(new or "")
    if new.startswith("确认首发"):
        return new
    if stored.startswith("确认首发"):
        return stored
    if new.startswith("预计首发"):
        return new
    bad = (not new.strip()) or "获取失败" in new or "未获取" in new or "未得到有效" in new
    return stored if bad else new


def _pick_injuries(stored, new) -> str:
    """本次抓取失败时保留上一次的伤停文本，别把好数据覆盖成失败提示。"""
    stored = str(stored or "")
    new = str(new or "")
    if "伤停数据获取失败" in new and stored and "伤停数据获取失败" not in stored:
        return stored
    return new


def lineup_refresh_job(db=None) -> None:
    """刷新已有预测的首发/伤停文本；只更新这两列。"""
    own_db = db is None
    if own_db:
        from app.db.session import SessionLocal
        db = SessionLocal()
    try:
        rows = _candidates(db)
        if not rows:
            return

        # 放在函数内导入：避免 scheduler 启动时和 prediction 包形成循环依赖
        from prediction.predict import _fetch_injuries_data, _fetch_lineups_text

        checked = 0
        updated = 0
        now = datetime.now()
        for r in rows:
            if checked >= MAX_PER_RUN:
                break
            fid = r["fixture_id"]
            if _recently_refreshed(fid):
                continue
            checked += 1
            fixture = {
                "id": fid,
                "home_id": r["home_id"],
                "away_id": r["away_id"],
                "date": r["date"],
                "home_name": r["home_name"],
                "away_name": r["away_name"],
                "league_name": r["league_name"],
            }
            try:
                injuries_text, unavailable = _fetch_injuries_data(
                    fid, r["home_id"], r["away_id"])
                lineups_text = _fetch_lineups_text(
                    fid, r["home_id"], r["away_id"],
                    db=db, fixture=fixture, unavailable=unavailable)
            except Exception as e:
                logger.warning(f"预计首发刷新失败 fixture={fid}: {e}")
                _mark_refreshed(fid, 600)  # 失败 10 分钟后再试，别等 3 小时
                continue

            new_lineups = _pick_lineup(r["llm_lineups"], lineups_text)
            new_injuries = _pick_injuries(r["llm_injuries"], injuries_text)
            if (new_lineups != str(r["llm_lineups"] or "")
                    or new_injuries != str(r["llm_injuries"] or "")):
                db.execute(text("""
                    UPDATE predictions
                    SET llm_lineups=:lineups, llm_injuries=:injuries,
                        updated_at=NOW()
                    WHERE fixture_id=:fid
                """), {"lineups": new_lineups, "injuries": new_injuries,
                       "fid": fid})
                db.commit()
                updated += 1
            bad_fetch = ("获取失败" in str(lineups_text or "")
                         or "未得到有效" in str(lineups_text or ""))
            if bad_fetch:
                ttl = 600
            else:
                lead_min = ((r["date"] - now).total_seconds() / 60
                            if r["date"] else 9999)
                ttl = (NEAR_TTL_SECONDS if lead_min <= NEAR_KICKOFF_MINUTES
                       else REFRESH_TTL_SECONDS)
            _mark_refreshed(fid, ttl)

        if checked:
            logger.info(f"预计首发刷新: 检查 {checked} 场，更新 {updated} 场")
    finally:
        if own_db:
            db.close()
