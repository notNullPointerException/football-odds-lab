# -*- coding: utf-8 -*-
"""把竞彩（体彩）历史比赛结果同步进本地库 jc_history_matches。

用法（cwd = backend）：
  .venv/bin/python tools/jc_history_sync.py import-cache
      # 把 tools/jc_history_cache.json（2014-12 起，8.3 万场）一次性落库
  .venv/bin/python tools/jc_history_sync.py fetch --since 2023-12
      # 从上游重抓指定月份起的数据（带联赛/半场比分），补缓存缺的字段
  .venv/bin/python tools/jc_history_sync.py fetch --since 2023-12 --until 2026-12
  .venv/bin/python tools/jc_history_sync.py stats
      # 看覆盖：总场次、日期范围、有联赛/比分的比例

数据源（与 tools/sfc_odds_backfill.py 同一个上游通道）：
  gateway/uniform/football/getUniformMatchResultV1.qry
    ?matchBeginDate=&matchEndDate=&leagueId=&pageSize=100&pageNo=&isFix=0&matchPage=1&pcOrWap=1

🔴 上游境外会 567，SPORTTERY_PROXY 走 .env.master 的大陆中转；
   本地开发环境直连。两套环境各自跑各自的库（见 football-prod-local-isolation）。

fetch 是幂等的：按 match_id upsert。已经抓过的月份默认跳过（--force 重抓）。
"""
import argparse
import calendar
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, ".")

from sqlalchemy import text  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402
from app.services import jc_history_service  # noqa: E402

_URL = ("https://webapi.sporttery.cn/gateway/uniform/football/getUniformMatchResultV1.qry"
        "?matchBeginDate={b}&matchEndDate={e}&leagueId=&pageSize=100&pageNo={p}"
        "&isFix=0&matchPage=1&pcOrWap=1")

_CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "jc_history_cache.json")
_FIRST_YEAR, _FIRST_MONTH = 2014, 12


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


def _months(since: str, until: str | None):
    y, m = int(since[:4]), int(since[5:7])
    if until:
        y2, m2 = int(until[:4]), int(until[5:7])
    else:
        import datetime
        t = datetime.date.today()
        y2, m2 = t.year, t.month
    while (y, m) <= (y2, m2):
        yield y, m
        m += 1
        if m > 12:
            y, m = y + 1, 1


def _month_range(y: int, m: int):
    last = calendar.monthrange(y, m)[1]
    return f"{y:04d}-{m:02d}-01", f"{y:04d}-{m:02d}-{last:02d}"


def _fetch_month(y: int, m: int, sleep: float) -> list:
    b, e = _month_range(y, m)
    rows, page, pages = [], 1, 1
    while page <= pages:
        v = _http_json(_URL.format(b=b, e=e, p=page)).get("value") or {}
        pages = int(v.get("pages") or 1)
        rows.extend(v.get("matchResult") or [])
        page += 1
        if page <= pages:
            time.sleep(sleep)
    return rows


def _month_coverage(db, y: int, m: int) -> tuple[int, int]:
    """该月已有行数 / 其中有联赛的行数。"""
    b, e = _month_range(y, m)
    row = db.execute(text("""
        SELECT COUNT(*) AS n, SUM(league IS NOT NULL AND league <> '') AS with_league
        FROM jc_history_matches
        WHERE match_date BETWEEN :b AND :e
    """), {"b": b, "e": e}).mappings().first()
    return int(row["n"] or 0), int(row["with_league"] or 0)


def cmd_import_cache(args):
    with open(args.cache, encoding="utf-8") as f:
        cache = json.load(f)
    rows = [r for v in cache.values() for r in (v or [])]
    print(f"缓存 {len(cache)} 个月 / {len(rows)} 场 -> jc_history_matches")

    db = SessionLocal()
    try:
        jc_history_service.ensure_table(db)
        total, n = 0, 0
        for i in range(0, len(rows), 5000):
            chunk = rows[i:i + 5000]
            n += jc_history_service.upsert_rows(db, chunk)
            db.commit()
            total += len(chunk)
            print(f"  [{min(i + 5000, len(rows))}/{len(rows)}] 写进 {n} 行", flush=True)
        print(f"完成：处理 {total} 场，写进 {n} 行")
    finally:
        db.close()


def cmd_fetch(args):
    db = SessionLocal()
    try:
        jc_history_service.ensure_table(db)
        total_rows = 0
        for y, m in _months(args.since, args.until):
            key = f"{y:04d}-{m:02d}"
            have, with_league = _month_coverage(db, y, m)
            if (not args.force and have > 0
                    and with_league >= have * 0.95):
                print(f"  {key} 已有 {have} 场（{with_league} 带联赛），跳过", flush=True)
                continue
            try:
                rows = _fetch_month(y, m, args.sleep)
            except RuntimeError as e:
                print(f"  ! {key} 抓取失败，下次重跑会补: {e}", flush=True)
                continue
            n = jc_history_service.upsert_rows(db, rows)
            db.commit()
            total_rows += n
            print(f"  {key}  上游 {len(rows)} 场，写入 {n} 行（已有 {have}）", flush=True)
            time.sleep(args.sleep)
        print(f"完成：本次写入 {total_rows} 行")
    finally:
        db.close()


def cmd_stats(args):
    db = SessionLocal()
    try:
        jc_history_service.ensure_table(db)
        m = jc_history_service.meta()
        row = db.execute(text("""
            SELECT COUNT(*) AS n,
                   SUM(league IS NOT NULL AND league <> '') AS league_n,
                   SUM(score IS NOT NULL) AS score_n,
                   SUM(odds_home IS NOT NULL) AS odds_n,
                   SUM(result IS NOT NULL) AS result_n
            FROM jc_history_matches
        """)).mappings().first()
        print(f"总场次      {row['n']}")
        print(f"日期范围    {m['first_date']} ~ {m['last_date']}")
        print(f"有联赛      {row['league_n']} ({row['league_n'] / row['n']:.1%})" if row["n"] else "")
        print(f"有比分      {row['score_n']} ({row['score_n'] / row['n']:.1%})" if row["n"] else "")
        print(f"有赔率      {row['odds_n']} ({row['odds_n'] / row['n']:.1%})" if row["n"] else "")
        print(f"有赛果      {row['result_n']} ({row['result_n'] / row['n']:.1%})" if row["n"] else "")
        print(f"联赛数      {len(m['leagues'])}")
        for x in m["leagues"][:15]:
            print(f"  {x['league']:<10} {x['count']}")
    finally:
        db.close()


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("import-cache", help="导入 tools/jc_history_cache.json")
    p.add_argument("--cache", default=_CACHE)
    p.set_defaults(fn=cmd_import_cache)

    p = sub.add_parser("fetch", help="从上游抓取/补全历史")
    p.add_argument("--since", default=f"{_FIRST_YEAR}-{_FIRST_MONTH:02d}")
    p.add_argument("--until", default=None)
    p.add_argument("--sleep", type=float, default=0.5)
    p.add_argument("--force", action="store_true", help="已覆盖的月份也重抓")
    p.set_defaults(fn=cmd_fetch)

    p = sub.add_parser("stats", help="覆盖率报告")
    p.set_defaults(fn=cmd_stats)

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
