# -*- coding: utf-8 -*-
"""胜负14：上一期复盘 / 本期复式票 / 错因统计。

用法：
  .venv/bin/python tools/sfc_review.py latest [--issue=26179] [--force]
      [--no-llm] [--no-facts] [--no-api]
  .venv/bin/python tools/sfc_review.py ticket [--issue=26180]
  .venv/bin/python tools/sfc_review.py stats [--limit=30]

注意：
  · latest 默认会补抓 14 场赛后事实（约 56 次 API-Football）并调 DeepSeek；
    --no-facts/--no-llm 只用于本地联调。
  · 复盘口径跟着原票走：有 sfc_publications 时复盘的正是停售前公布的那张票
    （review_basis=official），没有才退回赛前收盘赔率回算。
  · ticket 不再有 9 点锁：它读的是“分析 14 场赛事”按钮写下的 predictions；
    没有预测时只打印缺哪几场，不会拿赔率伪造一张预测票。
"""
import argparse
import json
import sys

sys.path.insert(0, ".")

from app.services import sfc_review_service as svc


def _ticket_line(t: dict) -> str:
    return (f"  notes={t.get('notes')} cost={t.get('cost')} "
            f"E[hit]={t.get('expected_hits')} "
            f"double={t.get('n_double')} triple={t.get('n_triple')} "
            f"single={t.get('n_single')} mode={t.get('mode')}")


def _print_ticket(d: dict):
    print(f"issue={d.get('issue')} status={d.get('status')} "
          f"sale_end={d.get('sale_end')}")
    if d.get("status") != "ready":
        print(f"  error={d.get('error')} missing={d.get('missing_nos')} "
              f"pred_coverage={d.get('pred_coverage')}")
        return
    t = d.get("ticket") or {}
    _print_ticket_obj(t)
    print(f"  pred_src={d.get('odds_src')} pred_coverage={d.get('pred_coverage')} "
          f"fallback_nos={d.get('fallback_nos')} lam_nos={d.get('lam_nos')} "
          f"weak_nos={d.get('weak_nos')} pred_at={d.get('pred_at')} "
          f"p_all={t.get('p_all')}")


def _print_ticket_obj(t: dict):
    print(_ticket_line(t))
    print(f"  face={t.get('face')}")
    for pm in t.get("per_match") or []:
        print(f"    {pm['match_no']:>2}  k={pm['k']}  sel={'/'.join(pm['selection']):<3} "
              f"top={pm['top']} p_top={pm['top_prob']:.4f} cover={pm['cover_prob']:.4f}")


def cmd_latest(a):
    r = svc.generate_review(issue=a.issue, force=a.force,
                            fetch_facts=not a.no_facts,
                            use_llm=not a.no_llm,
                            allow_odds_api=not a.no_api)
    print(f"result status={r.get('status')} issue={r.get('issue')} error={r.get('error')}")
    if r.get("ticket"):
        print(f"ticket: issue={r['ticket'].get('issue')} "
              f"actual_hits={r['ticket'].get('actual_hits')} "
              f"prize={r['ticket'].get('prize_level')} "
              f"amount={r['ticket'].get('prize_amount')}")
        _print_ticket_obj(r["ticket"])
        print(f"  review_note={r['ticket'].get('review_note')}")
    print(f"facts_coverage={json.dumps(r.get('facts_coverage') or {}, ensure_ascii=False)}")
    for m in r.get("matches") or []:
        if m.get("review_type") in ("miss", "saved", "data_gap"):
            print(f"\n[{m['match_no']}] {m['home']} vs {m['away']} "
                  f"{m.get('actual_result_label')} {m.get('actual_score')} "
                  f"type={m.get('review_type')}")
            print(f"  ticket={m.get('ticket_selection_labels')} "
                  f"top={m.get('top_pick_label')} tags={[t['tag'] for t in m.get('tags') or []]}")
            print(f"  {m.get('summary')}")


def cmd_ticket(a):
    issue = a.issue or svc.latest_current_issue()
    if not issue:
        print("没有在售期号")
        return 1
    d = svc.current_ticket(issue)
    _print_ticket(d)
    return 0


def cmd_stats(a):
    d = svc.stats(a.limit)
    print(json.dumps(d, ensure_ascii=False, indent=2))
    return 0


def main():
    p = argparse.ArgumentParser(description="胜负14复盘/票面")
    sub = p.add_subparsers(dest="cmd", required=True)

    p1 = sub.add_parser("latest", help="生成最近已开奖期复盘")
    p1.add_argument("--issue", default=None)
    p1.add_argument("--force", action="store_true")
    p1.add_argument("--no-llm", action="store_true")
    p1.add_argument("--no-facts", action="store_true")
    p1.add_argument("--no-api", action="store_true")
    p1.set_defaults(fn=cmd_latest)

    p2 = sub.add_parser("ticket", help="本期复式票面（读按钮 predictions）")
    p2.add_argument("--issue", default=None)
    p2.set_defaults(fn=cmd_ticket)

    p3 = sub.add_parser("stats", help="错因标签聚合")
    p3.add_argument("--limit", type=int, default=30)
    p3.set_defaults(fn=cmd_stats)

    a = p.parse_args()
    raise SystemExit(a.fn(a) or 0)


if __name__ == "__main__":
    main()
