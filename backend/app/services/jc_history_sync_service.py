# -*- coding: utf-8 -*-
"""竞彩（体彩）历史结果同步 —— 定时任务与 CLI 共用。

为什么从这里抽出来：`tools/` 不是包，app 里不 import tools（依赖方向是
tools→app），定时任务够不着 CLI 里的抓取逻辑。现在 HTTP、月份遍历、落库
都在本模块，`tools/jc_history_sync.py` 只负责参数解析和打印。

数据源（与 sfc_odds_backfill 同一个上游通道）：
  gateway/uniform/football/getUniformMatchResultV1.qry
    ?matchBeginDate=&matchEndDate=&leagueId=&pageSize=100&pageNo=&isFix=0
    &matchPage=1&pcOrWap=1

🔴 上游境外会 567，SPORTTERY_PROXY 走 .env.master 的大陆中转；本地开发直连。

两种模式：
  · sync_recent(days=N)：给定时任务用，只抓最近 N 天（含今天），不受
    “整月已覆盖就跳过”的影响 —— 这是每日增量真正需要的模式。
  · sync_months(since, until)：给 CLI 补历史用，保留原来的月度跳过规则。

两者都是幂等 upsert：按 match_id 写，已有行只用 COALESCE 补空，不会把
赔率/联赛/比分洗成 NULL。
"""
from __future__ import annotations

import calendar
import datetime
import json
import time
import urllib.error
import urllib.request

from loguru import logger
from sqlalchemy import bindparam, text

from app.core.config import settings
from app.db.session import SessionLocal
from app.services import history_cache_service, jc_history_service

_URL = ("https://webapi.sporttery.cn/gateway/uniform/football/getUniformMatchResultV1.qry"
        "?matchBeginDate={b}&matchEndDate={e}&leagueId=&pageSize=100&pageNo={p}"
        "&isFix=0&matchPage=1&pcOrWap=1")

FIRST_YEAR, FIRST_MONTH = 2014, 12
DEFAULT_SLEEP = 0.5

# 最近 N 天里「还没出结果」的日期回头补抓。只抓这些日期，不整月重跑：
# 延期/补赛、上游晚到的赛果通常在几周内出结果；45 天覆盖绝大多数情况。
PENDING_LOOKBACK_DAYS = 45
# 连续日期合并成一次抓取，但一次最多覆盖 7 天，避免一个长区间翻很多页。
PENDING_CHUNK_DAYS = 7


def _opener():
    proxy = (settings.sporttery_proxy or "").strip()
    if not proxy:
        return urllib.request.build_opener()
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy}))


def _http_json(url: str, timeout: int = 25, retries: int = 3) -> dict:
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0",
                "Referer": "https://www.sporttery.cn/",
            })
            with _opener().open(req, timeout=timeout) as r:
                return json.loads(r.read().decode())
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            last = e
            if i < retries - 1:
                time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"拉取失败 {url}: {last}")


def month_range(year: int, month: int) -> tuple[str, str]:
    last = calendar.monthrange(year, month)[1]
    return f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-{last:02d}"


def iter_months(since: str, until: str | None = None):
    y, m = int(since[:4]), int(since[5:7])
    if until:
        y2, m2 = int(until[:4]), int(until[5:7])
    else:
        today = datetime.date.today()
        y2, m2 = today.year, today.month
    while (y, m) <= (y2, m2):
        yield y, m
        m += 1
        if m > 12:
            y, m = y + 1, 1


def fetch_range(begin: str, end: str, sleep: float = DEFAULT_SLEEP) -> list:
    """按任意日期范围抓上游结果；自动翻页，页间 sleep。"""
    rows, page, pages = [], 1, 1
    while page <= pages:
        value = _http_json(_URL.format(b=begin, e=end, p=page)).get("value") or {}
        pages = max(1, int(value.get("pages") or 1))
        rows.extend(value.get("matchResult") or [])
        page += 1
        if page <= pages:
            time.sleep(sleep)
    return rows


def fetch_month(year: int, month: int, sleep: float = DEFAULT_SLEEP) -> list:
    begin, end = month_range(year, month)
    return fetch_range(begin, end, sleep=sleep)


def month_coverage(db, year: int, month: int) -> tuple[int, int]:
    """该月已有行数 / 其中有联赛的行数。"""
    begin, end = month_range(year, month)
    row = db.execute(text("""
        SELECT COUNT(*) AS n, SUM(league IS NOT NULL AND league <> '') AS with_league
        FROM jc_history_matches
        WHERE match_date BETWEEN :b AND :e
    """), {"b": begin, "e": end}).mappings().first()
    return int(row["n"] or 0), int(row["with_league"] or 0)


def recent_range(days: int, today: datetime.date | None = None) -> tuple[str, str]:
    """最近 N 天（含今天）的 [begin, end]，给单测和定时任务共用。"""
    days = max(1, int(days))
    end = today or datetime.date.today()
    begin = end - datetime.timedelta(days=days - 1)
    return begin.isoformat(), end.isoformat()


def bump_cache() -> None:
    """新比赛落库/回放后让历史页和覆盖范围立即失效。"""
    for scope in ("jc:page", "jc:meta", "stats"):
        history_cache_service.bump(scope)


def _store(rows: list) -> int:
    db = SessionLocal()
    try:
        jc_history_service.ensure_table(db)
        n = jc_history_service.upsert_rows(db, rows)
        db.commit()
        return n
    finally:
        db.close()


def _pending_dates(db, days: int = PENDING_LOOKBACK_DAYS) -> list[datetime.date]:
    """最近 N 天仍未出结果、且不是官方取消/无效的日期。

    🔴 `score NOT IN (...)` 对 NULL 会返回 NULL（三值逻辑），必须显式
    `score IS NULL OR ...`，否则延期/未开赛的空比分场次会被漏掉。
    官方「取消/无效场次」是退票终态，不再反复重抓；其他文字（延期…）
    和空比分都可能补赛，要回头补。
    """
    stmt = text("""
        SELECT DISTINCT match_date
        FROM jc_history_matches
        WHERE result IS NULL
          AND match_date BETWEEN DATE_SUB(CURDATE(), INTERVAL :days DAY) AND CURDATE()
          AND (score IS NULL OR score NOT IN :cancel)
        ORDER BY match_date
    """).bindparams(bindparam("cancel", expanding=True))
    rows = db.execute(stmt, {
        "days": max(1, int(days)),
        "cancel": sorted(jc_history_service.CANCEL_SCORE_TEXTS),
    }).scalars().all()
    out = []
    for v in rows:
        if isinstance(v, datetime.datetime):
            out.append(v.date())
        elif isinstance(v, datetime.date):
            out.append(v)
        else:
            try:
                out.append(datetime.date.fromisoformat(str(v)[:10]))
            except ValueError:
                continue
    return out


def _date_runs(dates: list[datetime.date],
               chunk: int = PENDING_CHUNK_DAYS) -> list[tuple[str, str]]:
    """把有序日期合并为连续区间（每段最多 chunk 天），给 fetch_range 用。"""
    runs: list[tuple[datetime.date, datetime.date]] = []
    start = prev = None
    for d in dates:
        if start is None:
            start = prev = d
        elif (d - prev).days == 1 and (d - start).days < max(1, chunk) - 1:
            prev = d
        else:
            runs.append((start, prev))
            start = prev = d
    if start is not None:
        runs.append((start, prev))
    return [(a.isoformat(), b.isoformat()) for a, b in runs]


def sync_pending(days: int = PENDING_LOOKBACK_DAYS, sleep: float = DEFAULT_SLEEP,
                 exclude: tuple[str, str] | None = None,
                 bump: bool = False) -> dict:
    """回头补最近 N 天里没出结果的场次（延期补赛/晚到赛果）。

    只抓有未决场次的日期，不重跑整月；失败按区间隔离，已抓到的照常落库。
    补赛后的真实比分会被 COALESCE upsert 覆盖掉原来的 NULL/文字彩果，
    历史页状态自动从「延期」变回「已完赛」。
    """
    db = SessionLocal()
    try:
        jc_history_service.ensure_table(db)
        dates = _pending_dates(db, days)
    finally:
        db.close()

    if exclude:
        lo, hi = exclude
        dates = [d for d in dates if not (lo <= d.isoformat() <= hi)]
    runs = _date_runs(dates)
    upstream = written = errors = 0
    for begin, end in runs:
        try:
            rows = fetch_range(begin, end, sleep=sleep)
        except RuntimeError as e:
            errors += 1
            logger.warning(f"竞彩历史未决回补 {begin}~{end} 抓取失败，下次重跑会补: {e}")
            continue
        upstream += len(rows)
        if rows:
            written += _store(rows)
        time.sleep(sleep)
    if written and bump:
        bump_cache()
    if dates:
        logger.info(f"竞彩历史未决回补: {len(dates)} 天 / {len(runs)} 段, "
                    f"上游 {upstream} 场, 写入 {written} 行, 失败 {errors} 段")
    return {"days": days, "dates": len(dates), "ranges": len(runs),
            "upstream": upstream, "written": written, "errors": errors}


def sync_recent(days: int = 3, sleep: float = DEFAULT_SLEEP,
                bump: bool = True) -> dict:
    """抓最近 N 天（含今天）并落库。定时任务的每日增量入口。

    不看月度覆盖率：本月已有数据也照抓最近几天，晚场/延迟赛果下一轮自然补上。
    上游返回的未结束场次也会落库（result=NULL），下一轮 upsert 会补赛果。

    🔴 最近几天之外还有未决场次（延期补赛、晚到赛果）时，再按日期回头补抓；
    只在 3 天窗口里等，12-05 这种超过窗口后才出结果的场次会永远停在 NULL。
    """
    begin, end = recent_range(days)
    rows = fetch_range(begin, end, sleep=sleep)
    written = _store(rows) if rows else 0
    pending = sync_pending(sleep=sleep, exclude=(begin, end), bump=False)
    total_written = written + pending["written"]
    if total_written and bump:
        bump_cache()
    logger.info(f"竞彩历史 recent {begin}~{end}: 上游 {len(rows)} 场, 写入 {written} 行; "
                f"未决回补 {pending['dates']} 天, 写入 {pending['written']} 行")
    return {"begin": begin, "end": end, "upstream": len(rows), "written": written,
            "pending": pending}


def sync_months(since: str, until: str | None = None, force: bool = False,
                sleep: float = DEFAULT_SLEEP, bump: bool = True) -> dict:
    """按月份补历史（CLI 用）。已覆盖月份默认跳过，--force 重抓。

    单月失败只记录在 months 里并继续后面的月份 —— 已经落库的页照常保留，
    下次重跑会补。
    """
    total = 0
    months = []
    db = SessionLocal()
    try:
        jc_history_service.ensure_table(db)
        for y, m in iter_months(since, until):
            key = f"{y:04d}-{m:02d}"
            have, with_league = month_coverage(db, y, m)
            if not force and have > 0 and with_league >= have * 0.95:
                months.append({"month": key, "skipped": True,
                               "have": have, "with_league": with_league})
                continue
            try:
                rows = fetch_month(y, m, sleep)
            except RuntimeError as e:
                logger.warning(f"竞彩历史 {key} 抓取失败，下次重跑会补: {e}")
                months.append({"month": key, "error": str(e), "have": have})
                continue
            n = jc_history_service.upsert_rows(db, rows)
            db.commit()
            total += n
            months.append({"month": key, "upstream": len(rows),
                           "written": n, "have": have})
            time.sleep(sleep)
    finally:
        db.close()
    if total and bump:
        bump_cache()
    logger.info(f"竞彩历史月度同步完成: 写入 {total} 行")
    return {"written": total, "months": months}
