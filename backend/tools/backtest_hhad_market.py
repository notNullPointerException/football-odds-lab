# -*- coding: utf-8 -*-
"""竞彩让球胜平负：当前模型概率 vs 市场去水概率。

目的：回答一个具体问题 ——
  把「让胜/让平/让负」的概率从当前算法换成竞彩市场去水概率，
  到底会不会提升命中？

口径：
  model  = 纯模型：竞彩 HAD 去水 + 模型 λ 比分矩阵 + 官方让球线。
           这里故意只传 line、不传 hhad 赔率，否则 build_plays 会做
           0.5 市场融合，model 列就不再是纯模型。
  market = jc_hhad_* 赔率等比去水
  actual = 实际比分 + jc_line 的让球结果

只统计同时有：
  jc_hhad_*、jc_home/draw/away、λ、实际比分、让球线 的场次。
没有这些字段的场次直接跳过，不用默认值补。

用法：
    .venv/bin/python tools/backtest_hhad_market.py
    .venv/bin/python tools/backtest_hhad_market.py --since=2026-10-01
"""
from __future__ import annotations

import argparse
import math
import random
import sys

sys.path.insert(0, ".")

from sqlalchemy import text  # noqa: E402

from app.db.session import SessionLocal  # noqa: E402
from app.services.jc_play_service import (  # noqa: E402
    _combo, build_plays,
)

OUTCOMES = ("home", "draw", "away")
LABEL = {"home": "让胜", "draw": "让平", "away": "让负"}


def devig(odds) -> list[float] | None:
    try:
        inv = [1.0 / float(x) for x in odds]
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    s = sum(inv)
    return [x / s for x in inv] if s > 0 else None


def outcome(margin: float) -> str:
    if margin > 1e-12:
        return "home"
    if margin < -1e-12:
        return "away"
    return "draw"


def brier(probs: list[float], actual: str) -> float:
    return sum((probs[i] - (1.0 if k == actual else 0.0)) ** 2
               for i, k in enumerate(OUTCOMES))


def logloss(probs: list[float], actual: str) -> float:
    p = max(1e-15, probs[OUTCOMES.index(actual)])
    return -math.log(p)


def top1(probs: list[float]) -> int:
    return max(range(3), key=lambda i: probs[i])


def top2(probs: list[float]) -> set[int]:
    return set(sorted(range(3), key=lambda i: -probs[i])[:2])


def combo_keys(probs: list[float], use_combo: bool) -> list[str] | None:
    """按当前规则，用某一套概率选让球双选；不够难则返回 None。"""
    if not use_combo:
        return None
    opts = [{"key": k, "label": LABEL[k], "prob": probs[i]}
            for i, k in enumerate(OUTCOMES)]
    c = _combo(opts, "让球复式")
    return c["keys"] if c else None


def rec_hit(probs: list[float], actual: str,
            keys: list[str] | None) -> bool:
    """卡面实际推荐命中：有双选看双选覆盖，没有双选看首选。"""
    if keys:
        return actual in keys
    return OUTCOMES[top1(probs)] == actual


def summarize_rec(rows, key: str, combo_getter) -> dict:
    n = len(rows)
    n_combo = combo_hits = single_hits = 0
    for r in rows:
        keys = combo_getter(r)
        hit = rec_hit(r[key], r["actual"], keys)
        if keys:
            n_combo += 1
            combo_hits += int(hit)
        else:
            single_hits += int(hit)
    total_hits = combo_hits + single_hits
    return {
        "n": n,
        "n_combo": n_combo,
        "combo_hits": combo_hits,
        "single_hits": single_hits,
        "hit": total_hits / n if n else 0.0,
    }


def summarize(rows, key: str) -> dict:
    picked = [r for r in rows if r.get(key)]
    n = len(picked)
    if not n:
        return {"n": 0}
    br = sum(brier(r[key], r["actual"]) for r in picked) / n
    ll = sum(logloss(r[key], r["actual"]) for r in picked) / n
    h1 = sum(1 for r in picked
             if top1(r[key]) == OUTCOMES.index(r["actual"])) / n
    h2 = sum(1 for r in picked
             if OUTCOMES.index(r["actual"]) in top2(r[key])) / n
    return {"n": n, "brier": br, "logloss": ll, "top1": h1, "top2": h2}


def boot_ci(diffs: list[float], n: int = 2000) -> tuple[float, float]:
    """配对差的 bootstrap 95% CI。diffs 是逐场差值。"""
    if not diffs:
        return (0.0, 0.0)
    means = []
    k = len(diffs)
    for _ in range(n):
        means.append(sum(random.choice(diffs) for _ in range(k)) / k)
    means.sort()
    return means[int(0.025 * n)], means[int(0.975 * n)]


def load(since: str | None):
    sql = """SELECT fixture_id, match_date, home_name, away_name, league_name,
                    model_group, win_home, win_draw, win_away, over25_prob,
                    lambda_home, lambda_away, handicap,
                    jc_home, jc_draw, jc_away,
                    jc_hhad_home, jc_hhad_draw, jc_hhad_away, jc_line,
                    actual_home_goals hg, actual_away_goals ag
             FROM predictions
             WHERE jc_hhad_home IS NOT NULL AND jc_hhad_draw IS NOT NULL
               AND jc_hhad_away IS NOT NULL
               AND jc_home IS NOT NULL AND jc_draw IS NOT NULL
               AND jc_away IS NOT NULL
               AND actual_home_goals IS NOT NULL
               AND actual_away_goals IS NOT NULL
               AND lambda_home IS NOT NULL AND lambda_away IS NOT NULL
               AND jc_line IS NOT NULL"""
    args = {}
    if since:
        sql += " AND match_date >= :since"
        args["since"] = since
    sql += " ORDER BY match_date"
    db = SessionLocal()
    try:
        return db.execute(text(sql), args).mappings().all()
    finally:
        db.close()


def build_rows(raw):
    rows = []
    skipped = 0
    for r in raw:
        market = devig([r["jc_hhad_home"], r["jc_hhad_draw"], r["jc_hhad_away"]])
        if not market:
            skipped += 1
            continue
        line = float(r["jc_line"])
        xgb = {
            "win_home": r["win_home"], "win_draw": r["win_draw"],
            "win_away": r["win_away"],
            "lambda_home": r["lambda_home"], "lambda_away": r["lambda_away"],
            "over25_prob": r["over25_prob"], "handicap": r["handicap"],
        }
        jc = {
            "had": {"h": r["jc_home"], "d": r["jc_draw"], "a": r["jc_away"]},
            "hhad": {"line": line},
        }
        try:
            plays = build_plays(xgb, jc, model_group=r["model_group"])
            opts = (plays.get("hhad") or {}).get("options") or []
            model = [float(o["prob"]) for o in opts]
        except Exception:
            skipped += 1
            continue
        if len(model) != 3:
            skipped += 1
            continue
        hg, ag = int(r["hg"]), int(r["ag"])
        use_combo = bool((plays.get("difficulty") or {}).get("combo"))
        model_combo = ((plays.get("hhad") or {}).get("combo") or {}).get("keys")
        rows.append({
            "fixture_id": r["fixture_id"],
            "match_date": r["match_date"],
            "home": r["home_name"], "away": r["away_name"],
            "line": line,
            "actual": outcome(hg - ag + line),
            "actual_score": f"{hg}:{ag}",
            "model": model,
            "market": market,
            "market_odds": [float(r["jc_hhad_home"]),
                            float(r["jc_hhad_draw"]),
                            float(r["jc_hhad_away"])],
            "use_combo": use_combo,
            "model_combo": model_combo,
        })
    return rows, skipped


def print_block(title: str, m: dict):
    if not m.get("n"):
        print(f"{title}: 0 场")
        return
    print(f"{title}: n={m['n']}  Brier={m['brier']:.4f}  "
          f"LogLoss={m['logloss']:.4f}  top1={m['top1']:.1%}  "
          f"top2={m['top2']:.1%}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default=None)
    ap.add_argument("--boot", type=int, default=2000)
    args = ap.parse_args()

    raw = load(args.since)
    rows, skipped = build_rows(raw)
    print("=" * 88)
    print(f"让球胜平负回测  原始 {len(raw)} 场  可用 {len(rows)} 场  跳过 {skipped} 场")
    if not rows:
        return
    print(f"区间 {str(rows[0]['match_date'])[:10]} ~ "
          f"{str(rows[-1]['match_date'])[:10]}")
    print("=" * 88)

    mm = summarize(rows, "model")
    mk = summarize(rows, "market")
    print_block("当前模型", mm)
    print_block("市场去水", mk)

    # 卡面实际推荐：够难才双选，否则首选。这个比 top1/top2 更接近用户看到的命中。
    print("-" * 88)
    print(f"够难（新门槛）{sum(1 for r in rows if r['use_combo'])} 场")
    rec_model = summarize_rec(rows, "model", lambda r: r["model_combo"])
    rec_market = summarize_rec(
        rows, "market", lambda r: combo_keys(r["market"], r["use_combo"]))
    for label, m in (("模型", rec_model), ("市场", rec_market)):
        print(f"{label}推荐: 命中 {m['hit']:.1%}  "
              f"双选 {m['n_combo']} 场命中 {m['combo_hits']}  "
              f"单选 {m['n'] - m['n_combo']} 场命中 {m['single_hits']}")
    print("-" * 88)

    # 分让球线看，尤其是 -1 线的让平。
    print("按让球线拆分（模型 / 市场）")
    for line in sorted({r["line"] for r in rows}):
        part = [r for r in rows if r["line"] == line]
        a = summarize(part, "model")
        b = summarize(part, "market")
        n_draw = sum(1 for r in part if r["actual"] == "draw")
        print(f"  line={line:+.0f}  n={len(part):3d}  实际让平 {n_draw:2d}  "
              f"模型 Brier={a['brier']:.4f} top1={a['top1']:.0%} top2={a['top2']:.0%}  "
              f"市场 Brier={b['brier']:.4f} top1={b['top1']:.0%} top2={b['top2']:.0%}")

    # 逐场配对差：正数 = 市场更好
    dbrier = [brier(r["market"], r["actual"]) - brier(r["model"], r["actual"])
              for r in rows]
    dtop1 = [
        (1.0 if top1(r["market"]) == OUTCOMES.index(r["actual"]) else 0.0)
        - (1.0 if top1(r["model"]) == OUTCOMES.index(r["actual"]) else 0.0)
        for r in rows
    ]
    dtop2 = [
        (1.0 if OUTCOMES.index(r["actual"]) in top2(r["market"]) else 0.0)
        - (1.0 if OUTCOMES.index(r["actual"]) in top2(r["model"]) else 0.0)
        for r in rows
    ]
    print("-" * 88)
    print("正数 = 市场更好；负分差 = 模型更好")
    for name, diffs in (("Brier 差", dbrier), ("top1 差", dtop1),
                        ("top2 差", dtop2)):
        lo, hi = boot_ci(diffs, args.boot)
        mean = sum(diffs) / len(diffs)
        print(f"{name}: 平均 {mean:+.4f}  95%CI [{lo:+.4f}, {hi:+.4f}]")
    print("-" * 88)

    # 让平专项
    actual_draw = [r for r in rows if r["actual"] == "draw"]
    print(f"实际让平 {len(actual_draw)} 场")
    if actual_draw:
        print(f"  平均给让平概率: 模型 {sum(r['model'][1] for r in actual_draw) / len(actual_draw):.1%}"
              f"  市场 {sum(r['market'][1] for r in actual_draw) / len(actual_draw):.1%}")
    for name, key in (("模型", "model"), ("市场", "market")):
        picked = [r for r in rows if top1(r[key]) == 1]
        hit = sum(1 for r in picked if r["actual"] == "draw")
        if picked:
            print(f"  {name}首选让平 {len(picked)} 场，命中 {hit} 场 = {hit / len(picked):.1%}")

    # 简单融合（仅参考；真正上线前要另做时间切分验证）
    print("-" * 88)
    print("融合权重 w*市场 + (1-w)*模型（仅参考）")
    for w in (0.0, 0.25, 0.5, 0.75, 1.0):
        for r in rows:
            r["blend"] = [w * r["market"][i] + (1 - w) * r["model"][i]
                          for i in range(3)]
        m = summarize(rows, "blend")
        print(f"  w={w:.2f}  Brier={m['brier']:.4f}  "
              f"top1={m['top1']:.1%}  top2={m['top2']:.1%}")

    # 按实际结果看概率校准
    print("-" * 88)
    for cls, label in zip(OUTCOMES, ("让胜", "让平", "让负")):
        idx = OUTCOMES.index(cls)
        n_cls = sum(1 for r in rows if r["actual"] == cls)
        if not n_cls:
            continue
        mp = sum(r["model"][idx] for r in rows if r["actual"] == cls) / n_cls
        kp = sum(r["market"][idx] for r in rows if r["actual"] == cls) / n_cls
        print(f"实际{label} {n_cls} 场：平均概率 模型 {mp:.1%}  市场 {kp:.1%}")


if __name__ == "__main__":
    main()
