#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""胜负14历史回测 CLI。

用法（本地先显式 APP_ENV=test，别让配置切到生产）：
  APP_ENV=test .venv/bin/python tools/sfc_backtest.py --all
  APP_ENV=test .venv/bin/python tools/sfc_backtest.py --issue 26181 --fetch
  APP_ENV=test .venv/bin/python tools/sfc_backtest.py --recent 10 --fetch
  APP_ENV=test .venv/bin/python tools/sfc_backtest.py --stats

口径：
  · 只复算，不是当时公布的原票；
  · 只用整体一套赛前收盘赔率：体彩 → 庄家 → Pinnacle；
  · 缺一场不凑票；--fetch 才会调 Pinnacle（每期最多 14 次 API）；
  · 不打印奖金/ROI，只打印票面和实际覆盖场数。
"""
from __future__ import annotations

import argparse
import json
import sys

sys.path.insert(0, ".")

from app.services import sfc_backtest_service as svc  # noqa: E402


def _print_result(r: dict):
    issue = r.get("issue") or "-"
    st = r.get("status") or "?"
    if st == "ready":
        src = r.get("source_label") or r.get("source") or "-"
        hits = r.get("actual_hits")
        hit_txt = f"{hits}/14" if hits is not None else "待开奖/赛果不全"
        prize = r.get("prize_level") or ""
        print(f"{issue}  ready  {src}  {r.get('notes')}注/¥{r.get('cost')}  "
              f"覆盖 {hit_txt}  {prize}")
        print(f"        {r.get('face')}")
        print(f"        期望覆盖 {r.get('expected_hits')}")
    elif st == "official":
        print(f"{issue}  official  已有官方原票，跳过回测")
    else:
        miss = r.get("missing_nos") or []
        extra = f" 缺第 {','.join(map(str, miss))} 场" if miss else ""
        print(f"{issue}  {st}{extra}  {r.get('error') or ''}")


def _print_stats(s: dict):
    print(f"回测票总数: {s['total']}  已生成: {s['ready']}  已结算: {s['settled']}")
    print("来源:", json.dumps(s["sources"], ensure_ascii=False))
    print("实际覆盖场数分布:", json.dumps(s["hits"], ensure_ascii=False))
    print(f"平均期望覆盖: {s['avg_expected_hits']}  平均实际覆盖: {s['avg_actual_hits']}")
    print(s["note"])


def main() -> int:
    p = argparse.ArgumentParser(description="胜负14历史回测（只复算票面）")
    p.add_argument("--issue", action="append", default=[],
                   help="指定期号，可重复")
    p.add_argument("--all", action="store_true",
                   help="回填所有已有完整体彩/庄家收盘赔率的期")
    p.add_argument("--recent", type=int, default=0,
                   help="只跑最近 N 期已停售期（配合 --fetch 补 Pinnacle）")
    p.add_argument("--fetch", action="store_true",
                   help="允许调 Pinnacle（每期最多 14 次 API-Football）")
    p.add_argument("--force", action="store_true", help="已有票也重算")
    p.add_argument("--stats", action="store_true", help="只打印回测统计")
    p.add_argument("--json", action="store_true", help="输出原始 JSON")
    args = p.parse_args()

    if args.stats:
        s = svc.stats()
        if args.json:
            print(json.dumps(s, ensure_ascii=False, indent=2))
        else:
            _print_stats(s)
        return 0

    results = []
    if args.issue:
        for issue in args.issue:
            try:
                results.append(svc.build_issue(
                    issue, allow_api=args.fetch, force=args.force))
            except Exception as e:
                results.append({"issue": issue, "status": "error",
                                "error": f"{type(e).__name__}: {e}"})
    elif args.recent:
        out = svc.build_recent(args.recent, allow_api=args.fetch,
                               force=args.force)
        results = out.get("results") or []
    elif args.all:
        out = svc.build_all(allow_api=args.fetch, force=args.force)
        results = out.get("results") or []
    else:
        p.print_help()
        return 2

    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2, default=str))
    else:
        for r in results:
            _print_result(r)
        built = sum(1 for r in results if r.get("status") == "ready")
        failed = sum(1 for r in results if r.get("status") == "error")
        print(f"\n完成: {len(results)} 期，ready {built}，error {failed}")

    if results:
        try:
            from app.services import history_cache_service
            history_cache_service.bump("sfc:issues")
        except Exception:
            pass
    return 0 if not any(r.get("status") == "error" for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
