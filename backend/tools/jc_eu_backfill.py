# -*- coding: utf-8 -*-
"""回填竞彩历史欧赔（500 平均欧赔）到 jc_eu_odds。

用法（cwd = backend）：
  .venv/bin/python tools/jc_eu_backfill.py --days 30
  .venv/bin/python tools/jc_eu_backfill.py --since 2026-12-01 --until 2026-12-14

口径：
  · 500 的 trade 页 `?date=YYYY-MM-DD` 里的 date 是【竞彩销售日】，
    不是开球日；页面行的 data-matchdate 才是开球日。
  · 落库键与历史表一致：(开球日, 场次号)。
  · 500 只保留最近约 30 天的日期页，再早会回落到当前在售页。工具检测到
    这种回落后停止 —— 不拿当前赔率冒充历史，也不猜。
  · 实时页面抓到的欧赔本来就会自动存档；本工具只补「存档表上线之前
    那段时间还能从上游拿到的部分」。
"""
import argparse
import datetime
import sys
import time

sys.path.insert(0, ".")

from app.db.session import SessionLocal  # noqa: E402
from app.services import eu_odds_service as eu  # noqa: E402
from app.services import jc_eu_store_service as store  # noqa: E402
from app.services import jc_history_sync_service  # noqa: E402

_WEEK = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


def _dates(since: str | None, until: str | None, days: int) -> list:
    if since:
        begin = datetime.date.fromisoformat(since)
        end = datetime.date.fromisoformat(until) if until else datetime.date.today()
    else:
        end = datetime.date.today() - datetime.timedelta(days=1)
        begin = end - datetime.timedelta(days=max(1, days) - 1)
    out = []
    d = end
    while d >= begin:
        out.append(d)
        d -= datetime.timedelta(days=1)
    return out


def fetch_page(day: datetime.date):
    """返回 (页面所有行, 与请求销售日匹配的行, 周几)。

    上游对不支持的日期会静默回落到当前在售页 —— 用场次号前缀识别，
    匹配不上就说明这天已经拿不到了。
    """
    text = eu._get(f"https://trade.500.com/jczq/?date={day.isoformat()}",
                   "https://www.500.com/", 10).decode("gb18030", errors="replace")
    rows = eu.parse_trade_page(text)
    weekday = _WEEK[day.weekday()]
    good = {k: v for k, v in rows.items() if k.startswith(weekday)}
    return rows, good, weekday


def _record(num, row, odds):
    return {
        "date": str(row.get("date") or "")[:10],
        "num": num,
        "home": row.get("home") or None,
        "away": row.get("away") or None,
        "h": odds["h"], "d": odds["d"], "a": odds["a"],
        "payback": odds.get("payback"),
        "snapshot": odds.get("snapshot"),
        "bookmaker": odds.get("bookmaker") or "平均欧赔",
        "source": odds.get("source") or "500",
    }


def main():
    ap = argparse.ArgumentParser(description="回填 500 平均欧赔到 jc_eu_odds")
    ap.add_argument("--since", help="销售日起点 YYYY-MM-DD（默认按 --days 倒推）")
    ap.add_argument("--until", help="销售日终点 YYYY-MM-DD（默认昨天）")
    ap.add_argument("--days", type=int, default=30, help="默认回填最近 N 个销售日")
    ap.add_argument("--sleep", type=float, default=1.5, help="每个销售日之间的间隔秒")
    args = ap.parse_args()

    dates = _dates(args.since, args.until, args.days)
    db = SessionLocal()
    total, days_ok, unsupported = 0, 0, 0
    try:
        store.ensure_once(db)
        for day in dates:
            try:
                rows, good, weekday = fetch_page(day)
            except Exception as e:
                print(f"{day} {weekday} 抓取失败: {type(e).__name__}: {e}", flush=True)
                time.sleep(args.sleep)
                continue
            if not rows:
                print(f"{day} {weekday}: 上游没有场次", flush=True)
                continue
            if not good:
                unsupported += 1
                print(f"{day} {weekday}: 上游已不保留（页面回落到当前在售），停止", flush=True)
                break

            fids = [v["fid"] for v in good.values()]
            odds = eu._load_many(fids)
            records = [_record(num, row, odds[row["fid"]])
                       for num, row in good.items() if row["fid"] in odds]
            if records:
                total += store.upsert_rows(db, records)
                db.commit()
                days_ok += 1
            print(f"{day} {weekday}: 场次 {len(good)}，拉到欧赔 {len(records)}"
                  f"（累计写 {total}）", flush=True)

            if time.time() < eu._circuit["until"]:
                why = eu._circuit.get("why") or "限流"
                print(f"上游触发熔断（{why}），停止回填，稍后重跑会续上", flush=True)
                break
            time.sleep(args.sleep)
    finally:
        db.close()
    if total:
        jc_history_sync_service.bump_cache()
    print(f"完成：{days_ok} 个销售日，写入/更新 {total} 条"
          + (f"；{unsupported} 个日期上游已不保留" if unsupported else ""))


if __name__ == "__main__":
    main()
