# -*- coding: utf-8 -*-
"""竞彩五项玩法历史回测（收盘回放口径）。

只读本地 `history_predictions`（source=jc）和 `jc_history_matches`，
用当时落库的 prob / λ / 让球线 / 半场比分重算五项卡，再和赛果核对。
不调 DeepSeek、不调 API-Football、不写库。

口径必须写清楚：
- 这是「收盘回放」，不是赛前 T-30 定版；历史早期没有 T-30 快照，
  还原不了当时赛前的画面，不能把它当成历史页日期块的口径。
- 首选 = 概率最高的一项；复式覆盖 = 实际结果落在卡片给出的复式里，
  没有复式时等于首选。波胆固定 2 选。

用法（cwd = backend）：
    APP_ENV=test .venv/bin/python tools/jc_five_play_backtest.py --limit=1000
    APP_ENV=test .venv/bin/python tools/jc_five_play_backtest.py
    APP_ENV=test .venv/bin/python tools/jc_five_play_backtest.py \
        --start=2025-01-01 --end=2026-12-31 --out=/tmp/jc-backtest.md
"""
import argparse
import datetime
import sys

sys.path.insert(0, ".")

from sqlalchemy import text  # noqa: E402

from app.services.history_prediction_service import plays_from_row  # noqa: E402
from app.services.jc_play_service import PLAY_KEYS, PLAY_NAMES  # noqa: E402


def _pct(hit: int, n: int) -> str:
    return f"{hit / n * 100:.1f}%" if n else "-"


def _rate(hit: int, n: int) -> str:
    return f"{hit}/{n} ({_pct(hit, n)})"


def _new_bucket() -> dict:
    return {
        "rows": 0,
        "evaluated": {k: 0 for k in PLAY_KEYS},
        "top": {k: 0 for k in PLAY_KEYS},
        "combo": {k: 0 for k in PLAY_KEYS},
        "covered_sum": 0,
        "covered_n": 0,
        "five_top": 0,
        "five_combo": 0,
        "dist": [0] * 6,
    }


def _add(bucket: dict, ev: dict) -> None:
    bucket["rows"] += 1
    top = ev.get("top_hits") or {}
    hits = ev.get("hits") or {}
    for k in PLAY_KEYS:
        t = top.get(k)
        c = hits.get(k)
        if t is None and c is None:
            continue
        bucket["evaluated"][k] += 1
        if t == 1:
            bucket["top"][k] += 1
        if c == 1:
            bucket["combo"][k] += 1
    if ev.get("covered") is not None:
        bucket["covered_sum"] += int(ev["covered"])
        bucket["covered_n"] += 1
        bucket["dist"][int(ev["covered"])] += 1
        if int(ev["covered"]) == len(PLAY_KEYS):
            bucket["five_combo"] += 1
        if all(top.get(k) == 1 for k in PLAY_KEYS):
            bucket["five_top"] += 1


def _overview_table(b: dict) -> list[str]:
    lines = [
        "| 玩法 | 可核场次 | 首选命中 | 首选命中率 | 复式覆盖 | 覆盖率 |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for k in PLAY_KEYS:
        n = b["evaluated"][k]
        lines.append(
            f"| {PLAY_NAMES[k]} | {n} | {b['top'][k]} | {_pct(b['top'][k], n)} "
            f"| {b['combo'][k]} | {_pct(b['combo'][k], n)} |")
    return lines


def _year_tables(years: list[tuple[int, dict]]) -> list[str]:
    lines = ["### 首选命中率（按年）", "",
             "| 年份 | 可核场次 | 胜平负 | 让球胜平负 | 总进球 | 波胆 | 半全场 | 五项全中 |",
             "|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for y, b in years:
        n = b["covered_n"] or b["rows"]
        cells = [_pct(b["top"][k], b["evaluated"][k]) for k in PLAY_KEYS]
        lines.append(f"| {y} | {n} | " + " | ".join(cells) +
                     f" | {_pct(b['five_top'], n)} |")
    lines += ["", "### 复式覆盖率（按年）", "",
              "| 年份 | 可核场次 | 胜平负 | 让球胜平负 | 总进球 | 波胆 | 半全场 | 五项全中 |",
              "|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for y, b in years:
        n = b["covered_n"] or b["rows"]
        cells = [_pct(b["combo"][k], b["evaluated"][k]) for k in PLAY_KEYS]
        lines.append(f"| {y} | {n} | " + " | ".join(cells) +
                     f" | {_pct(b['five_combo'], n)} |")
    return lines


def _dist_table(b: dict) -> list[str]:
    n = b["covered_n"]
    lines = ["| 覆盖项数 | 场次 | 占比 |", "|---:|---:|---:|"]
    for i, cnt in enumerate(b["dist"]):
        lines.append(f"| {i} | {cnt} | {_pct(cnt, n)} |")
    return lines


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", help="起始比赛日 YYYY-MM-DD（含）")
    ap.add_argument("--end", help="结束比赛日 YYYY-MM-DD（含）")
    ap.add_argument("--limit", type=int, default=None, help="只跑前 N 行（试跑）")
    ap.add_argument("--out", help="把 Markdown 报告写到这个文件")
    args = ap.parse_args()

    from app.db.session import SessionLocal
    db = SessionLocal()
    try:
        cond = ["hp.source='jc'", "hp.actual_result IS NOT NULL"]
        params: dict = {}
        if args.start:
            cond.append("hp.match_date >= :start")
            params["start"] = args.start
        if args.end:
            cond.append("hp.match_date <= :end")
            params["end"] = args.end
        where = " AND ".join(cond)
        sql = f"""
            SELECT hp.*, j.goal_line AS jc_goal_line,
                   j.half_score AS jc_half_score
            FROM history_predictions hp
            LEFT JOIN jc_history_matches j
              ON j.match_id = hp.source_match_id
            WHERE {where}
            ORDER BY hp.match_date, hp.source_match_id
        """
        if args.limit:
            sql += " LIMIT :lim"
            params["lim"] = int(args.limit)
        rows = db.execute(text(sql), params).mappings().all()
    finally:
        db.close()

    total = _new_bucket()
    by_year: dict[int, dict] = {}
    skipped = 0
    first_day = last_day = None
    for i, r in enumerate(rows, 1):
        if i % 5000 == 0:
            print(f"  已回放 {i}/{len(rows)} …", file=sys.stderr, flush=True)
        try:
            plays = plays_from_row(
                dict(r), goal_line=r["jc_goal_line"],
                half_score=r["jc_half_score"])
        except Exception:
            plays = None
        if not plays:
            skipped += 1
            continue
        ev = plays.get("eval") or {}
        if not ev.get("evaluated"):
            skipped += 1
            continue
        d = r.get("match_date")
        if first_day is None or d < first_day:
            first_day = d
        if last_day is None or d > last_day:
            last_day = d
        _add(total, ev)
        if isinstance(d, datetime.date):
            y = d.year
            if y not in by_year:
                by_year[y] = _new_bucket()
            _add(by_year[y], ev)

    if not total["rows"]:
        print("没有可回测的场次。", file=sys.stderr)
        return 1

    n = total["covered_n"]
    lines = [
        "# 竞彩五项玩法历史回测（收盘回放）",
        "",
        f"- 数据源：本地 `history_predictions`（source=jc）+ `jc_history_matches`",
        f"- 日期范围：{first_day} ~ {last_day}",
        f"- 样本：{total['rows']} 场（全部有比分、半场比分）；跳过 {skipped} 场",
        "- 口径：**收盘回放，不是赛前 T-30 定版**。用当时落库的收盘赔率 / "
        "模型 λ / 让球线 / 半场比分重算五项卡，再与赛果核对。",
        "- **首选** = 概率最高的一项；**复式覆盖** = 实际结果落在卡片给出的复式里，"
        "没有复式时等于首选；波胆固定 2 选。",
        "- 历史早期没有 T-30 快照，本报告**不能**当成历史页每个日期块的口径。",
        "",
        "## 总览",
        "",
        *_overview_table(total),
        "",
        f"- 平均覆盖：{total['covered_sum'] / n:.3f} / 5" if n else "- 平均覆盖：-",
        f"- 五项首选全中：{_rate(total['five_top'], n)}",
        f"- 五项复式覆盖全中：{_rate(total['five_combo'], n)}",
        "",
        "## 五项覆盖分布",
        "",
        *_dist_table(total),
        "",
        "## 分年",
        "",
        *_year_tables(sorted(by_year.items())),
        "",
    ]

    report = "\n".join(lines)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(report + "\n")
        print(f"报告已写入 {args.out}", file=sys.stderr)
    else:
        print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
