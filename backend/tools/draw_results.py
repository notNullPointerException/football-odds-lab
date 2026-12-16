# -*- coding: utf-8 -*-
"""每期竞彩 / 胜负14「倒计时开奖」结果快照 CLI（只落库，无页面/API）。

用法（cwd = backend）：
  .venv/bin/python tools/draw_results.py init
      建表（含依赖表，幂等）
  .venv/bin/python tools/draw_results.py sync
      最近窗口：SFC 30 天、JC 7 个业务日
  .venv/bin/python tools/draw_results.py sync --sfc-days 90 --jc-days 30
      回填更长的窗口
  .venv/bin/python tools/draw_results.py sfc --issue 26182 --issue 26184
      指定期号
  .venv/bin/python tools/draw_results.py jc --date 2026-12-14
      指定竞彩业务日（不是开球日）
  .venv/bin/python tools/draw_results.py show --kind jc --limit 10
      看最近落库的行

口径见 app/services/draw_result_service.py 模块头：
  · SFC 赛果优先体彩官方彩果，fixtures 完场兜底；公布内容读 sfc_publications。
  · JC 赛果读 jc_history_matches（按场次号回推业务日）；公布内容读
    jc_play_snapshots 的 T-30 定版五项卡。
  · 不调 DeepSeek / API-Football / 体彩上游。
"""
import argparse
import json
import sys

sys.path.insert(0, ".")

from sqlalchemy import text  # noqa: E402

from app.db.session import SessionLocal  # noqa: E402
from app.services import draw_result_service as svc  # noqa: E402


def cmd_init(args):
    svc.ensure_tables()
    print("ok: draw_results ready")


def cmd_sync(args):
    r = svc.sync_recent(days_sfc=args.sfc_days, days_jc=args.jc_days)
    print(f"SFC: {r['sfc']['written']} 期落库 "
          f"(扫描 {r['sfc']['issues']} 期, 跳过 {r['sfc']['skipped']})")
    print(f"JC:  {r['jc']['written']} 个业务日落库 "
          f"(扫描 {r['jc']['periods']} 个, 跳过 {r['jc']['skipped']})")


def cmd_sfc(args):
    for issue in args.issue:
        r = svc.sync_sfc_issue(issue)
        if not r:
            print(f"{issue}: 没有场次/期号，跳过")
            continue
        hits = (r.get("hits") or {}).get("actual_hits")
        print(f"{issue}: {r['status']}  {r['result_count']}/{r['match_count']} 场"
              f"  公布={'有' if r.get('source') else '无'}"
              f"  命中={hits if hits is not None else '-'}")


def cmd_jc(args):
    for day in args.date:
        r = svc.sync_jc_period(day)
        if not r:
            print(f"{day}: 没有该业务日的比赛，跳过")
            continue
        ev = (r.get("hits") or {}).get("evaluated")
        print(f"{day}: {r['status']}  {r['result_count']}/{r['match_count']} 场"
              f"  公布={'有' if r.get('source') else '无'}"
              f"  可核场次={ev if ev is not None else '-'}")


def cmd_show(args):
    where, params = "", {"lim": max(1, min(int(args.limit), 200))}
    if args.kind:
        where = "WHERE kind=:k"
        params["k"] = args.kind
    db = SessionLocal()
    try:
        rows = db.execute(text(f"""
            SELECT kind, period, status, match_count, result_count, source,
                   hits_json, generated_at
            FROM draw_results {where}
            ORDER BY generated_at DESC, kind, period DESC
            LIMIT :lim
        """), params).mappings().all()
    finally:
        db.close()
    if not rows:
        print("暂无落库记录")
        return
    print("KIND  PERIOD       STATUS    MATCH RESULT PUBLISHED HITS   GENERATED")
    for r in rows:
        hits = {}
        try:
            hits = json.loads(r["hits_json"] or "{}")
        except (TypeError, ValueError):
            pass
        pub = "yes" if r["source"] else "no"
        if not r["source"]:
            hit_s = "-"        # 没有赛前公布内容 → 命中无从谈起
        elif r["kind"] == "sfc":
            hit = hits.get("actual_hits")
            hit_s = f"{hit}/14" if hit is not None else "-"
        else:
            hit = hits.get("evaluated")
            hit_s = f"{hit}场" if hit is not None else "-"
        gen = r["generated_at"].strftime("%Y-%m-%d %H:%M") if r["generated_at"] else "-"
        print(f"{r['kind']:<5} {r['period']:<12} {r['status']:<9} "
              f"{r['match_count']:>5} {r['result_count']:>6} {pub:<9} "
              f"{hit_s:<6} {gen}")


def main():
    ap = argparse.ArgumentParser(description="竞彩/胜负14开奖结果快照")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="幂等建表").set_defaults(fn=cmd_init)

    p = sub.add_parser("sync", help="回看最近窗口")
    p.add_argument("--sfc-days", type=int, default=svc.SFC_RECENT_DAYS)
    p.add_argument("--jc-days", type=int, default=svc.JC_RECENT_DAYS)
    p.set_defaults(fn=cmd_sync)

    p = sub.add_parser("sfc", help="指定胜负彩期号")
    p.add_argument("--issue", action="append", required=True)
    p.set_defaults(fn=cmd_sfc)

    p = sub.add_parser("jc", help="指定竞彩业务日")
    p.add_argument("--date", action="append", required=True,
                   help="YYYY-MM-DD（竞彩业务日，周三001 属于周三）")
    p.set_defaults(fn=cmd_jc)

    p = sub.add_parser("show", help="查看最近落库记录")
    p.add_argument("--kind", choices=["sfc", "jc"])
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(fn=cmd_show)

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
