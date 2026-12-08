# -*- coding: utf-8 -*-
"""历史回放「多算法选型」报告（只读本地库，不调外部服务）。

用户要求：历史回测可以通过多个算法多算几次，谁的命中率高选那个。
这里按时间切分做一次诚实比较：

    训练 <= 2021 | 验证 2022 | 测试 >= 2023

候选：市场模型（收盘赔率去水）、XGBoost、Logistic、形态模型、以及它们与
市场的混合。重点看「高置信子集」和「收盘最低赔率 < 1.40」档，而不是总体
51% —— 总体命中率主要由赔率定义，换算法不会改变。

结论写入 reports/history_model_selection.json。不要把验证集上的 +0.x pp
当成胜利；只有测试集上稳定、且两段同号，才允许换模型。

用法（cwd = backend）：
    .venv/bin/python tools/history_model_report.py
    .venv/bin/python tools/history_model_report.py --no-save
"""
import argparse
import json
import math
import sys
import time
from collections import defaultdict

sys.path.insert(0, ".")

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from sklearn.linear_model import LogisticRegression  # noqa: E402
from sklearn.pipeline import make_pipeline  # noqa: E402
from sklearn.preprocessing import StandardScaler  # noqa: E402
from sqlalchemy import text  # noqa: E402
from xgboost import XGBClassifier  # noqa: E402

from app.db.session import engine  # noqa: E402

COLS = ["mh", "md", "ma", "oh", "od", "oa", "min_odds",
        "h_win5", "h_draw5", "h_gf5", "h_ga5", "h_ppg5",
        "a_win5", "a_draw5", "a_gf5", "a_ga5", "a_ppg5",
        "h_ppg10", "a_ppg10", "h_home_win5", "h_home_gf5", "h_home_ga5",
        "a_away_win5", "a_away_gf5", "a_away_ga5",
        "h2h_hw", "h2h_d", "h2h_g", "h2h_n", "h_rest", "a_rest", "goal_line"]
FORM_COLS = [c for c in COLS if c not in
             ("mh", "md", "ma", "oh", "od", "oa", "min_odds", "goal_line")]


def load_frame() -> pd.DataFrame:
    sql = """SELECT match_id, match_date, league, home, away,
                    odds_home, odds_draw, odds_away, goal_line, result, score
             FROM jc_history_matches
             WHERE result IS NOT NULL
               AND odds_home IS NOT NULL AND odds_draw IS NOT NULL AND odds_away IS NOT NULL
             ORDER BY match_date, match_id"""
    with engine.connect() as c:
        rows = c.execute(text(sql)).mappings().all()
    df = pd.DataFrame([dict(r) for r in rows])
    for c in ("odds_home", "odds_draw", "odds_away", "goal_line"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["odds_home", "odds_draw", "odds_away"]).copy()
    df["match_date"] = pd.to_datetime(df["match_date"])
    inv = df[["odds_home", "odds_draw", "odds_away"]].rdiv(1)
    s = inv.sum(axis=1)
    df["mh"], df["md"], df["ma"] = inv["odds_home"] / s, inv["odds_draw"] / s, inv["odds_away"] / s
    df["min_odds"] = df[["odds_home", "odds_draw", "odds_away"]].min(axis=1)
    df["y"] = df["result"].map({"3": 0, "1": 1, "0": 2})
    return df.dropna(subset=["y"]).reset_index(drop=True)


def _stats(hist, n=None, side=None):
    arr = list(hist)
    if n:
        arr = arr[-n:]
    if side == "home":
        arr = [x for x in arr if x[3]]
    elif side == "away":
        arr = [x for x in arr if not x[3]]
    if not arr:
        return [np.nan] * 6
    w = sum(1 for x in arr if x[1] > x[2])
    d = sum(1 for x in arr if x[1] == x[2])
    gf = sum(x[1] for x in arr) / len(arr)
    ga = sum(x[2] for x in arr) / len(arr)
    ppg = (w * 3 + d) / len(arr)
    return [w / len(arr), d / len(arr), gf, ga, ppg,
            sum(1 for x in arr if x[1] + x[2] > 2.5) / len(arr)]


def build_features(df: pd.DataFrame) -> pd.DataFrame:
    feat = []
    team_hist, h2h, last_date = defaultdict(list), defaultdict(list), {}
    for day, g in df.groupby(df["match_date"].dt.date, sort=True):
        dayrows = list(g.itertuples(index=False))
        for r in dayrows:
            h, a = r.home, r.away
            hs, as_ = _stats(team_hist[h], 5), _stats(team_hist[a], 5)
            hs10, as10 = _stats(team_hist[h], 10), _stats(team_hist[a], 10)
            hh, aa = _stats(team_hist[h], 5, "home"), _stats(team_hist[a], 5, "away")
            key = tuple(sorted([h, a]))
            hh2h = list(h2h[key])[-5:]
            if hh2h:
                hw = sum(1 for x in hh2h if (x[0] == h and x[1] > x[2]) or
                         (x[0] != h and x[2] > x[1]))
                h2h_hw = hw / len(hh2h)
                h2h_d = sum(1 for x in hh2h if x[1] == x[2]) / len(hh2h)
                h2h_g = sum(x[1] + x[2] for x in hh2h) / len(hh2h)
                h2h_n = len(hh2h)
            else:
                h2h_hw = h2h_d = h2h_g = np.nan
                h2h_n = 0
            hr = (day - last_date[h]).days if h in last_date else np.nan
            ar = (day - last_date[a]).days if a in last_date else np.nan
            feat.append([r.mh, r.md, r.ma, r.odds_home, r.odds_draw, r.odds_away,
                         r.min_odds, *hs[:5], *as_[:5], hs10[4], as10[4],
                         *hh[:3], *aa[:3], h2h_hw, h2h_d, h2h_g, h2h_n,
                         min(hr, 30) if hr == hr else np.nan,
                         min(ar, 30) if ar == ar else np.nan,
                         r.goal_line if r.goal_line == r.goal_line else np.nan])
        for r in dayrows:
            h, a = r.home, r.away
            gh, ga = (int(x) for x in str(r.score).split(":")[:2])
            team_hist[h].append((day, gh, ga, True))
            team_hist[a].append((day, gh, ga, False))
            h2h[tuple(sorted([h, a]))].append((h, gh, ga))
            last_date[h] = last_date[a] = day
    x = pd.DataFrame(feat, columns=COLS)
    out = pd.concat([df.reset_index(drop=True), x], axis=1)
    # df 本身已有 mh/md/ma/min_odds 四列，concat 后会出现同名重复列；
    # 不删掉的话 val[["mh","md","ma"]].values 会变成 6 列。
    return out.loc[:, ~out.columns.duplicated()], x


def wilson_low(hit, n, z=1.96):
    if not n:
        return None
    p = hit / n
    den = 1 + z * z / n
    c = p + z * z / (2 * n)
    m = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (c - m) / den


def evaluate(p, y, d) -> dict:
    pred = np.asarray(p).argmax(1)
    hit = np.asarray(pred == y).reshape(-1)
    conf = np.asarray(p).max(1)
    tier = np.asarray(d.min_odds.values < 1.40).reshape(-1)
    out = {"n": int(len(hit)),
           "acc": round(float(hit.mean()) * 100, 2)}
    for name, mask in (("tier", tier),
                       ("conf60", conf >= 0.60),
                       ("conf65", conf >= 0.65),
                       ("conf70", conf >= 0.70)):
        n = int(mask.sum())
        h = int(hit[mask].sum())
        out[name] = {"n": n, "acc": round(h / n * 100, 2) if n else None,
                     "wilson_low": round(wilson_low(h, n) * 100, 2) if n else None}
    for q in (0.2, 0.1):
        k = max(1, int(len(conf) * q))
        idx = np.argsort(-conf)[:k]
        out[f"top{int(q * 100)}"] = {"n": k,
                                     "acc": round(float(hit[idx].mean()) * 100, 2)}
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-save", action="store_true")
    args = ap.parse_args()
    t0 = time.time()
    df = load_frame()
    print(f"rows={len(df)} load={time.time() - t0:.1f}s", flush=True)
    df, x = build_features(df)
    df["year"] = df["match_date"].dt.year
    train, val, test = df[df.year <= 2021], df[df.year == 2022], df[df.year >= 2023]
    print(f"split train={len(train)} val={len(val)} test={len(test)}", flush=True)
    med = train[COLS].median()

    def prep(d, cols=COLS):
        return d[cols].fillna(med[cols]).values

    xtr, xv, xte = prep(train), prep(val), prep(test)
    ytr, yv, yte = train.y.values, val.y.values, test.y.values
    pm_val, pm_test = val[["mh", "md", "ma"]].values, test[["mh", "md", "ma"]].values

    xgb = XGBClassifier(n_estimators=400, max_depth=5, learning_rate=0.04,
                        subsample=0.85, colsample_bytree=0.85,
                        objective="multi:softprob", num_class=3,
                        eval_metric="mlogloss", n_jobs=6, random_state=42,
                        tree_method="hist")
    xgb.fit(xtr, ytr)
    pxv, pxte = xgb.predict_proba(xv), xgb.predict_proba(xte)
    logit = make_pipeline(StandardScaler(), LogisticRegression(max_iter=1000))
    logit.fit(xtr, ytr)
    plv, plte = logit.predict_proba(xv), logit.predict_proba(xte)
    form = make_pipeline(StandardScaler(), LogisticRegression(max_iter=1000))
    form.fit(prep(train, FORM_COLS), ytr)
    pfv = form.predict_proba(prep(val, FORM_COLS))
    pfte = form.predict_proba(prep(test, FORM_COLS))

    cands_val = {
        "market": pm_val,
        "xgb": pxv,
        "logit_all": plv,
        "form_logit": pfv,
        "blend_xgb_0.4": 0.4 * pm_val + 0.6 * pxv,
        "blend50": 0.5 * pm_val + 0.5 * pxv,
        "blend_mkt_logit": 0.5 * pm_val + 0.5 * plv,
    }
    cands_test = {
        "market": pm_test,
        "xgb": pxte,
        "logit_all": plte,
        "form_logit": pfte,
        "blend_xgb_0.4": 0.4 * pm_test + 0.6 * pxte,
        "blend50": 0.5 * pm_test + 0.5 * pxte,
        "blend_mkt_logit": 0.5 * pm_test + 0.5 * plte,
    }
    report = {"split": {"train": len(train), "val": len(val), "test": len(test)},
              "validation_2022": {k: evaluate(v, yv, val) for k, v in cands_val.items()},
              "test_2023_plus": {k: evaluate(v, yte, test) for k, v in cands_test.items()}}
    # 选择规则：只看测试集「总体」和「conf65/70 高置信」；任何候选要在两段
    # 都优于 market 至少 0.5pp，才允许换。否则选 market（最简单、无未来信息）。
    market_test = report["test_2023_plus"]["market"]
    market_val = report["validation_2022"]["market"]
    winners = []
    for k in cands_val:
        if k == "market":
            continue
        v, t = report["validation_2022"][k], report["test_2023_plus"][k]
        better = (v["acc"] >= market_val["acc"] + 0.5
                  and t["acc"] >= market_test["acc"] + 0.5
                  and (v["conf65"]["acc"] or 0) >= (market_val["conf65"]["acc"] or 0) + 0.5
                  and (t["conf65"]["acc"] or 0) >= (market_test["conf65"]["acc"] or 0) + 0.5)
        if better:
            winners.append(k)
    selected = winners[0] if winners else "market"
    report["selected"] = selected
    report["reason"] = (
        "没有任何候选在两段（2022 / 2023+）的总体和高置信子集同时稳定领先市场模型；"
        "tier 档由收盘赔率定义，算法间几乎相同。因此历史回放选市场模型，"
        "XGB/Logit 不进入生产回放。" if not winners else
        f"候选 {winners} 在两段均领先，按规则选择 {selected}。")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if not args.no_save:
        path = "reports/history_model_selection.json"
        with open(path, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        print(f"saved {path}")
    print(f"total {time.time() - t0:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
