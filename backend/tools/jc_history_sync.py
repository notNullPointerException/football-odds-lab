# -*- coding: utf-8 -*-
"""把竞彩（体彩）历史比赛结果同步进本地库 jc_history_matches。

用法（cwd = backend）：
  .venv/bin/python tools/jc_history_sync.py import-cache
      # 把 tools/jc_history_cache.json（2014-12 起，8.3 万场）一次性落库
  .venv/bin/python tools/jc_history_sync.py fetch --since 2023-12
      # 从上游重抓指定月份起的数据（带联赛/半场比分），补缓存缺的字段
  .venv/bin/python tools/jc_history_sync.py fetch --recent 3
      # 只补最近 3 天（定时任务用的增量模式，绕开“整月已覆盖”跳过）
  .venv/bin/python tools/jc_history_sync.py stats
      # 看覆盖：总场次、日期范围、有联赛/比分的比例

抓取/落库/翻页逻辑在 app/services/jc_history_sync_service.py —— 定时任务
也要用同一份，所以这里只做参数解析和打印，别再往本文件塞业务逻辑。

数据源（与 tools/sfc_odds_backfill.py 同一个上游通道）：
  gateway/uniform/football/getUniformMatchResultV1.qry
    ?matchBeginDate=&matchEndDate=&leagueId=&pageSize=100&pageNo=&isFix=0&matchPage=1&pcOrWap=1

🔴 上游境外会 567，SPORTTERY_PROXY 走 .env.master 的大陆中转；
   本地开发环境直连。两套环境各自跑各自的库（见 football-prod-local-isolation）。

fetch 是幂等的：按 match_id upsert。已经抓过的月份默认跳过（--force 重抓）；
--recent 不受月度跳过影响，按日期范围抓最近 N 天。
"""
import argparse
import json
import os
import sys

sys.path.insert(0, ".")

from sqlalchemy import text  # noqa: E402

from app.db.session import SessionLocal  # noqa: E402
from app.services import jc_history_service, jc_history_sync_service  # noqa: E402

_CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "jc_history_cache.json")
_FIRST_YEAR, _FIRST_MONTH = jc_history_sync_service.FIRST_YEAR, jc_history_sync_service.FIRST_MONTH


def _bump_history_cache() -> None:
    """新比赛落库后让历史页/覆盖范围立即失效，而不是等 TTL 自然过期。"""
    jc_history_sync_service.bump_cache()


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
        if n:
            _bump_history_cache()
    finally:
        db.close()


def cmd_fetch(args):
    if args.recent is not None:
        r = jc_history_sync_service.sync_recent(days=args.recent, sleep=args.sleep)
        print(f"{r['begin']} ~ {r['end']}  上游 {r['upstream']} 场，写入 {r['written']} 行")
        return

    r = jc_history_sync_service.sync_months(
        args.since, args.until, force=args.force, sleep=args.sleep)
    for m in r["months"]:
        if m.get("skipped"):
            print(f"  {m['month']} 已有 {m['have']} 场（{m['with_league']} 带联赛），跳过",
                  flush=True)
        elif m.get("error"):
            print(f"  ! {m['month']} 抓取失败，下次重跑会补: {m['error']}", flush=True)
        else:
            print(f"  {m['month']}  上游 {m['upstream']} 场，写入 {m['written']} 行"
                  f"（已有 {m['have']}）", flush=True)
    print(f"完成：本次写入 {r['written']} 行")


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
    p.add_argument("--recent", type=int, default=None,
                   help="只抓最近 N 天（含今天），优先于 --since/--until；定时任务增量模式")
    p.add_argument("--sleep", type=float, default=0.5)
    p.add_argument("--force", action="store_true", help="已覆盖的月份也重抓")
    p.set_defaults(fn=cmd_fetch)

    p = sub.add_parser("stats", help="覆盖率报告")
    p.set_defaults(fn=cmd_stats)

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
