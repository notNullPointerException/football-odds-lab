# -*- coding: utf-8 -*-
"""历史回放预测 —— 只读本地数据，不调 API-Football / DeepSeek。

【为什么单独一张表】
`predictions` 是「真实跑过、写过分析」的预测，数量少且不可重造；
历史分析页要覆盖 2014 年以来的 8 万多场竞彩和 4 万多场胜负彩，不能拿
真实预测去凑数。这里另建 `history_predictions`，一行一场，明确记录
`model_kind`：

  · replay_xgb    有本地 fixture + 78 特征 → 用现有 XGB/λ 模型离线回放
  · market_poisson 没有 fixture（2014–2021 绝大多数）→ 用收盘 1X2 赔率
                   反推泊松 λ，再给概率/大小球/比分。这是「市场模型」，
                   不是 XGB，也不是 LLM。

🔴 不碰 `fixture_id`，不改 `predictions`，不上传任何外部服务。
🔴 回放结果只用于历史展示；不写回 `predictions`，不冒充真实预测。
"""
from __future__ import annotations

import json
import math
import threading
import time
from datetime import date, datetime

from sqlalchemy import bindparam, text
from loguru import logger

from app.services.jc_history_service import devig
from app.services.jc_play_service import (PLAY_EVAL_VERSION, build_plays,
                                          evaluate_plays, play_eval_columns)
from app.services.pick_service import tier_of

# ── 市场模型：1X2 去水概率 → 独立泊松 λ ────────────────────────────────
# 1X2 只有两个自由度，用 (总进球 μ, 净胜球 s) 两参数拟合刚好。
# 预先算一张网格，逐场取最近点；84k 场也不需要逐场跑数值优化。
_GRID_MU = [0.50 + 0.05 * i for i in range(91)]          # 0.50 ~ 5.00
_GRID_SUP = [-4.0 + 0.05 * i for i in range(161)]        # -4.0 ~ 4.0
_GRID_CACHE: dict | None = None
_GRID_LOCK = threading.Lock()
_MAX_GOALS = 10


def _poisson_pmf(k: int, lam: float) -> float:
    if lam <= 0:
        return 1.0 if k == 0 else 0.0
    try:
        return math.exp(-lam) * (lam ** k) / math.factorial(k)
    except (OverflowError, ValueError):
        return 0.0


def _poisson_1x2(lam_h: float, lam_a: float) -> tuple[float, float, float]:
    ph = pd = pa = 0.0
    for h in range(_MAX_GOALS + 1):
        ph_h = _poisson_pmf(h, lam_h)
        for a in range(_MAX_GOALS + 1):
            p = ph_h * _poisson_pmf(a, lam_a)
            if h > a:
                ph += p
            elif h == a:
                pd += p
            else:
                pa += p
    s = ph + pd + pa
    if s <= 0:
        return 1 / 3, 1 / 3, 1 / 3
    return ph / s, pd / s, pa / s


def _build_grid() -> dict:
    """网格点 -> (λh, λa, p_home, p_draw, p_away)。"""
    global _GRID_CACHE
    if _GRID_CACHE is not None:
        return _GRID_CACHE
    with _GRID_LOCK:
        if _GRID_CACHE is not None:
            return _GRID_CACHE

        lams: list[tuple[float, float]] = []
        probs: list[tuple[float, float, float]] = []
        for mu in _GRID_MU:
            for sup in _GRID_SUP:
                lh = max(0.05, (mu + sup) / 2.0)
                la = max(0.05, (mu - sup) / 2.0)
                ph, pd, pa = _poisson_1x2(lh, la)
                lams.append((lh, la))
                probs.append((ph, pd, pa))
        import numpy as np
        _GRID_CACHE = {"lams": np.asarray(lams, dtype="float64"),
                       "probs": np.asarray(probs, dtype="float64")}
        return _GRID_CACHE


def market_poisson(h, d, a) -> dict | None:
    """收盘 1X2 赔率 → 市场概率 + 反推 λ / 大小球 / Top3。

    返回 None 表示赔率不完整/不可用；调用方必须把它显示成「无数据」，
    不能拿联赛平均值硬造一场分析。
    """
    probs, payback = devig(h, d, a)
    if not probs:
        return None
    p_home, p_draw, p_away = probs
    grid = _build_grid()
    import numpy as np
    target = np.asarray([p_home, p_draw, p_away], dtype="float64")
    dd = ((grid["probs"] - target) ** 2).sum(axis=1)
    best_i = int(dd.argmin())
    lam_h, lam_a = (float(x) for x in grid["lams"][best_i])

    # 用拟合 λ 重算，保证 λ 与 Top3/大小球内部一致；1X2 主概率仍展示市场去水值。
    over25 = 1.0 - sum(_poisson_pmf(k, lam_h + lam_a) for k in range(3))
    top3 = poisson_top3(lam_h, lam_a)
    return {
        "prob": {"home": round(p_home, 4), "draw": round(p_draw, 4),
                 "away": round(p_away, 4)},
        "lambda": {"home": round(lam_h, 3), "away": round(lam_a, 3)},
        "over25": round(max(0.0, min(1.0, over25)), 4),
        "top3": top3,
        "handicap": handicap_from_lambda(lam_h, lam_a),
        "payback": round(payback, 4),
    }


def poisson_top3(lam_h: float, lam_a: float) -> list[dict]:
    lh = max(0.1, min(float(lam_h), 8.0))
    la = max(0.1, min(float(lam_a), 8.0))
    out = []
    for h in range(8 + 1):
        for a in range(8 + 1):
            out.append({"score": f"{h}-{a}",
                        "prob": round(_poisson_pmf(h, lh) * _poisson_pmf(a, la), 4)})
    out.sort(key=lambda x: x["prob"], reverse=True)
    return out[:3]


def handicap_from_lambda(lam_h: float, lam_a: float) -> str:
    diff = float(lam_h) - float(lam_a)
    ad = abs(diff)
    if ad < 0.75:
        val = "0.5"
    elif ad < 1.25:
        val = "1"
    elif ad < 1.75:
        val = "1.5"
    else:
        val = "2"
    return f"{'主让' if diff > 0 else '客让'}{val}球"


# ── 数据表 ──────────────────────────────────────────────────────────────
_DDL = """CREATE TABLE IF NOT EXISTS history_predictions (
  id BIGINT AUTO_INCREMENT PRIMARY KEY,
  source VARCHAR(8) NOT NULL COMMENT 'jc=竞彩, sfc=胜负彩',
  source_match_id BIGINT NOT NULL COMMENT 'jc.match_id / sfc_issue_matches.id',
  issue VARCHAR(16) NULL COMMENT 'sfc 期号',
  match_no INT NULL COMMENT 'sfc 场次号',
  match_date DATE NULL,
  fixture_id BIGINT NULL COMMENT '本地 fixtures.id; 不参与特征时也保留',
  league VARCHAR(64) NULL,
  home VARCHAR(64) NOT NULL,
  away VARCHAR(64) NOT NULL,
  model_kind VARCHAR(24) NOT NULL DEFAULT 'market_poisson',
  model_group VARCHAR(32) NULL,
  prob_home DECIMAL(6,4) NULL,
  prob_draw DECIMAL(6,4) NULL,
  prob_away DECIMAL(6,4) NULL,
  lam_home DECIMAL(6,3) NULL,
  lam_away DECIMAL(6,3) NULL,
  over25 DECIMAL(6,4) NULL,
  top3_json TEXT NULL,
  handicap VARCHAR(32) NULL,
  pick_side CHAR(1) NULL COMMENT 'h/d/a',
  pick_prob DECIMAL(6,4) NULL,
  tier VARCHAR(4) NULL COMMENT 'S/A+/A/B; 只有收盘最低赔率<1.40 才有',
  is_pick TINYINT NOT NULL DEFAULT 0,
  actual_result CHAR(1) NULL COMMENT '3/1/0',
  score VARCHAR(16) NULL,
  pick_correct TINYINT NULL,
  over25_correct TINYINT NULL,
  plays_version TINYINT NULL COMMENT '五项玩法核对口径版本',
  play_had TINYINT NULL COMMENT '胜平负复式覆盖是否命中',
  play_hhad TINYINT NULL COMMENT '让球胜平负覆盖是否命中',
  play_ttg TINYINT NULL COMMENT '总进球覆盖是否命中',
  play_crs TINYINT NULL COMMENT '波胆 2 选是否命中',
  play_hafu TINYINT NULL COMMENT '半全场覆盖是否命中',
  plays_covered TINYINT NULL COMMENT '五项中覆盖命中的数量 0..5',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY uk_hist_pred (source, source_match_id),
  KEY idx_hist_pred_date (match_date),
  KEY idx_hist_pred_tier (tier),
  KEY idx_hist_pred_fixture (fixture_id),
  KEY idx_hist_pred_source_kind (source, model_kind)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""

_ENSURED = False
_ENSURE_LOCK = threading.Lock()
# 老库是 CREATE TABLE IF NOT EXISTS 建出来的，不会自动长新列；这里做一次
# information_schema 检查再 ALTER。MySQL 不支持 ADD COLUMN IF NOT EXISTS，
# 不能靠吞异常，否则真出错也会被当成「列已存在」。
_PLAY_COLUMNS = {
    "plays_version": "TINYINT NULL COMMENT '五项玩法核对口径版本'",
    "play_had": "TINYINT NULL COMMENT '胜平负复式覆盖是否命中'",
    "play_hhad": "TINYINT NULL COMMENT '让球胜平负覆盖是否命中'",
    "play_ttg": "TINYINT NULL COMMENT '总进球覆盖是否命中'",
    "play_crs": "TINYINT NULL COMMENT '波胆 2 选是否命中'",
    "play_hafu": "TINYINT NULL COMMENT '半全场覆盖是否命中'",
    "plays_covered": "TINYINT NULL COMMENT '五项中覆盖命中的数量 0..5'",
}


def ensure_table(db) -> None:
    global _ENSURED
    if _ENSURED:
        return
    with _ENSURE_LOCK:
        if _ENSURED:
            return
        db.execute(text(_DDL))
        db.commit()
        try:
            existing = {str(r[0]) for r in db.execute(text(
                """SELECT COLUMN_NAME FROM information_schema.COLUMNS
                   WHERE TABLE_SCHEMA = DATABASE()
                     AND TABLE_NAME = 'history_predictions'""")).fetchall()}
            for name, ddl in _PLAY_COLUMNS.items():
                if name in existing:
                    continue
                try:
                    db.execute(text(
                        f"ALTER TABLE history_predictions ADD COLUMN {name} {ddl}"))
                    db.commit()
                except Exception as e:
                    # 多 worker 同时升级时可能一个成功一个撞 Duplicate column；
                    # 列已在就是目的达成，不把请求打死。
                    db.rollback()
                    if "Duplicate column name" not in str(e):
                        raise
        except Exception:
            db.rollback()
            raise
        _ENSURED = True


# ── 行构造 ──────────────────────────────────────────────────────────────
_RESULT_OF_SIDE = {"h": "3", "d": "1", "a": "0"}
_SIDE_LABEL = {"h": "主胜", "d": "平局", "a": "客胜"}
_SIDE_OF_RESULT = {v: k for k, v in _RESULT_OF_SIDE.items()}


_PROB_KEY = {"h": "home", "d": "draw", "a": "away"}


def _pick(prob: dict) -> tuple[str, float]:
    # prob 的键是 home/draw/away，内部方向是 h/d/a —— 这里必须显式映射。
    # 之前直接 prob.get("h") 会全部拿不到，导致 8 万行 pick_side 全是主胜。
    side = max(("h", "d", "a"), key=lambda k: prob.get(_PROB_KEY[k], -1))
    return side, float(prob.get(_PROB_KEY[side]) or 0)


def _actual_from_score(score) -> str | None:
    try:
        h, a = str(score or "").replace("：", ":").split(":", 1)
        h, a = int(h), int(a)
        return "3" if h > a else ("1" if h == a else "0")
    except (TypeError, ValueError):
        return None


def _total_goals(score) -> float | None:
    try:
        h, a = str(score or "").replace("：", ":").split(":", 1)
        return float(int(h) + int(a))
    except (TypeError, ValueError):
        return None


def _parse_date(v):
    """match_date / kickoff_at 统一成 date；解析不了返回 None，不猜。"""
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d"):
        try:
            return datetime.strptime(s[:len(fmt) + 2], fmt).date()
        except ValueError:
            continue
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def _row_common(source, source_match_id, match_date, league, home, away,
                fixture_id, analysis, model_kind, model_group,
                actual_result, score, odds_min=None):
    prob = analysis.get("prob") or {}
    pick_side, pick_prob = _pick(prob)
    # 高命中档只适用于「主/客胜」这种二选一热门；平局热门历史命中只有 ~35%，
    # 不能借 <1.40 的赔率把它包装成精选。
    tier = tier_of(odds_min) if (odds_min is not None and pick_side in ("h", "a")) else None
    is_pick = 1 if tier else 0
    pick_correct = None
    if actual_result in _SIDE_OF_RESULT:
        pick_correct = 1 if _RESULT_OF_SIDE[pick_side] == actual_result else 0
    over = analysis.get("over25")
    over_correct = None
    tg = _total_goals(score)
    if over is not None and tg is not None:
        over_correct = 1 if (tg > 2.5) == (over >= 0.5) else 0
    top3 = analysis.get("top3") or []
    return {
        "source": source, "source_match_id": int(source_match_id),
        "issue": None, "match_no": None,
        "match_date": match_date, "fixture_id": fixture_id,
        "league": league, "home": home, "away": away,
        "model_kind": model_kind, "model_group": model_group,
        "prob_home": prob.get("home"), "prob_draw": prob.get("draw"),
        "prob_away": prob.get("away"),
        "lam_home": (analysis.get("lambda") or {}).get("home"),
        "lam_away": (analysis.get("lambda") or {}).get("away"),
        "over25": over,
        "top3_json": json.dumps(top3, ensure_ascii=False) if top3 else None,
        "handicap": analysis.get("handicap"),
        "pick_side": pick_side, "pick_prob": round(pick_prob, 4),
        "tier": tier, "is_pick": is_pick,
        "actual_result": actual_result, "score": score,
        "pick_correct": pick_correct, "over25_correct": over_correct,
        # 五项玩法只在竞彩回放里算；胜负彩没有这五项，保持 NULL。
        "plays_version": None, "play_had": None, "play_hhad": None,
        "play_ttg": None, "play_crs": None, "play_hafu": None,
        "plays_covered": None,
    }


def replay_plays(analysis: dict, model_kind: str, model_group: str | None,
                 goal_line=None, score=None, half_score=None,
                 actual_result: str | None = None) -> dict | None:
    """收盘回放的五项玩法。

    历史场没有「赛前 T-30 的画面」，只能按收盘 1X2 赔率/λ 重算一张，
    所以必须带 origin=basis 标记，历史页要明确写「收盘回放，不是定版」。
    market_poisson 的 HAD 锚定收盘去水盘；replay_xgb 保留模型 HAD，只借
    竞彩让球线。两者都不调 DeepSeek / API-Football。
    """
    prob = analysis.get("prob") or {}
    lam = analysis.get("lambda") or {}
    p_home, p_draw, p_away = (_f(prob.get("home")), _f(prob.get("draw")),
                              _f(prob.get("away")))
    if all(v is None for v in (p_home, p_draw, p_away)):
        return None
    xgb = {
        "win_home": p_home, "win_draw": p_draw, "win_away": p_away,
        "lambda_home": lam.get("home"), "lambda_away": lam.get("away"),
        "over25_prob": analysis.get("over25"),
        "handicap": analysis.get("handicap"),
    }
    jc: dict = {}
    if model_kind != "replay_xgb" and None not in (p_home, p_draw, p_away):
        jc["had"] = {"devig": [p_home, p_draw, p_away]}
    if goal_line is not None:
        try:
            jc["hhad"] = {"line": float(goal_line)}
        except (TypeError, ValueError):
            pass
    try:
        plays = build_plays(
            xgb, jc or None, model_group=model_group or "MARKET",
            # replay_xgb 本来就没有竞彩盘口，HAD 是模型回放，不是冒充上游；
            # market_poisson 的 HAD 已经由收盘 1X2 去水概率显式提供。
            allow_model_had=(model_kind == "replay_xgb"))
    except Exception as e:
        logger.debug(f"历史五项回放失败 kind={model_kind}: {type(e).__name__}: {e}")
        return None
    plays["origin"] = "replay"
    plays["basis"] = "closing"
    plays["plays_version"] = PLAY_EVAL_VERSION
    plays["source_label"] = "收盘回放"
    plays["eval"] = evaluate_plays(
        plays, score=score, half_score=half_score,
        actual_result=actual_result)
    return plays


def plays_from_row(row: dict, goal_line=None, half_score=None) -> dict | None:
    """history_predictions 行 -> 五项回放卡（读接口和回填共用）。"""
    prob = {"home": _f(row.get("prob_home")), "draw": _f(row.get("prob_draw")),
            "away": _f(row.get("prob_away"))}
    if all(v is None for v in prob.values()):
        return None
    analysis = {
        "prob": prob,
        "lambda": {"home": _f(row.get("lam_home")),
                   "away": _f(row.get("lam_away"))},
        "over25": _f(row.get("over25")),
        "handicap": row.get("handicap"),
    }
    return replay_plays(
        analysis, row.get("model_kind") or "market_poisson",
        row.get("model_group"), goal_line=goal_line,
        score=row.get("score"), half_score=half_score,
        actual_result=row.get("actual_result"))


# ── XGB 回放（只读本地 fixture/特征，不调 API/LLM）──────────────────────
_MODEL_CACHE: dict = {}
_MODEL_LOCK = threading.Lock()
_FEATURE_COLS = None
_FEATURE_LOCK = threading.Lock()


def _load_feature_cols():
    global _FEATURE_COLS
    if _FEATURE_COLS is not None:
        return _FEATURE_COLS
    with _FEATURE_LOCK:
        if _FEATURE_COLS is None:
            import pickle
            from prediction.predict import FEATURE_COLS_PATH
            with open(FEATURE_COLS_PATH, "rb") as f:
                _FEATURE_COLS = pickle.load(f)
    return _FEATURE_COLS


def _load_models(league_id):
    key = f"L_{league_id}"
    with _MODEL_LOCK:
        if key in _MODEL_CACHE:
            return _MODEL_CACHE[key]
    from prediction.training.model import load_models
    from prediction.training.data import assign_group
    models = load_models(key)
    group = key
    if not models:
        group = assign_group(league_id)
        models = load_models(group)
    if not models:
        group = "GLOBAL"
        models = load_models(group)
    out = (models, group) if models else (None, None)
    with _MODEL_LOCK:
        _MODEL_CACHE[key] = out
    return out


# 历史回放不能用「赛季最终积分榜」——那是未来信息。这些列置空，让 _fill_na 走中位数。
_LEAKY_COLS = {
    "h_rank", "h_points", "h_goals_diff", "h_home_win_rate_s",
    "h_home_gf_avg_s", "h_home_ga_avg_s",
    "a_rank", "a_points", "a_goals_diff", "a_away_win_rate_s",
    "a_away_gf_avg_s", "a_away_ga_avg_s", "rank_diff", "points_diff",
}


def replay_from_fixture(db, fixture_id: int) -> dict | None:
    """用现有 XGB/λ 模型回放一场本地 fixture。失败返回 None，调用方退回市场模型。"""
    try:
        from sqlalchemy import text as _text
        from prediction.features import extract_features_for_fixture
        from prediction.training.model import _fill_na
        import pandas as pd

        row = db.execute(_text("""
            SELECT f.id, f.home_id, f.away_id, f.league_id, f.season,
                   f.date, f.goals_home, f.goals_away,
                   f.home_name, f.away_name, f.league_name
            FROM fixtures f WHERE f.id = :fid
        """), {"fid": fixture_id}).mappings().first()
        if not row:
            return None
        fixture = dict(row)
        feat = extract_features_for_fixture(db, fixture)
        if feat is None:
            return None
        for c in _LEAKY_COLS:
            feat[c] = None
        models, group = _load_models(fixture["league_id"])
        if not models:
            return None
        cols = _load_feature_cols()
        X = _fill_na(pd.DataFrame([feat])[cols])
        win = models["win"].predict_proba(X)[0]
        over25 = float(models["over25"].predict_proba(X)[0][1])
        lam_h = float(models["lambda_home"].predict(X)[0])
        lam_a = float(models["lambda_away"].predict(X)[0])
        # 历史 fixture 特征不完整时，旧模型会吐出 6.5/3.5 这种非物理 λ。
        # 回放不是主产品，宁可退回市场模型，也不能把明显坏的数摆给用户。
        if (not math.isfinite(lam_h) or not math.isfinite(lam_a)
                or lam_h <= 0.05 or lam_a <= 0.05
                or lam_h > 4.5 or lam_a > 4.5 or lam_h + lam_a > 6.0):
            return None
        if (not all(math.isfinite(float(x)) for x in win)
                or abs(sum(float(x) for x in win) - 1.0) > 0.02):
            return None
        return {
            "prob": {"home": round(float(win[0]), 4),
                     "draw": round(float(win[1]), 4),
                     "away": round(float(win[2]), 4)},
            "lambda": {"home": round(lam_h, 3), "away": round(lam_a, 3)},
            "over25": round(over25, 4),
            "top3": poisson_top3(lam_h, lam_a),
            "handicap": handicap_from_lambda(lam_h, lam_a),
            "model_group": group,
        }
    except Exception as e:
        logger.debug(f"history replay fixture={fixture_id} 跳过: {type(e).__name__}: {e}")
        return None


# ── 批量回填 ────────────────────────────────────────────────────────────
_JC_UPSERT = """INSERT INTO history_predictions
 (source, source_match_id, issue, match_no, match_date, fixture_id, league, home, away,
  model_kind, model_group, prob_home, prob_draw, prob_away, lam_home, lam_away,
  over25, top3_json, handicap, pick_side, pick_prob, tier, is_pick,
  actual_result, score, pick_correct, over25_correct,
  plays_version, play_had, play_hhad, play_ttg, play_crs, play_hafu, plays_covered)
 VALUES
 (:source, :source_match_id, :issue, :match_no, :match_date, :fixture_id, :league, :home, :away,
  :model_kind, :model_group, :prob_home, :prob_draw, :prob_away, :lam_home, :lam_away,
  :over25, :top3_json, :handicap, :pick_side, :pick_prob, :tier, :is_pick,
  :actual_result, :score, :pick_correct, :over25_correct,
  :plays_version, :play_had, :play_hhad, :play_ttg, :play_crs, :play_hafu, :plays_covered)
 ON DUPLICATE KEY UPDATE
  issue=VALUES(issue), match_no=VALUES(match_no), match_date=VALUES(match_date),
  fixture_id=VALUES(fixture_id), league=VALUES(league), home=VALUES(home), away=VALUES(away),
  model_kind=VALUES(model_kind), model_group=VALUES(model_group),
  prob_home=VALUES(prob_home), prob_draw=VALUES(prob_draw), prob_away=VALUES(prob_away),
  lam_home=VALUES(lam_home), lam_away=VALUES(lam_away), over25=VALUES(over25),
  top3_json=VALUES(top3_json), handicap=VALUES(handicap),
  pick_side=VALUES(pick_side), pick_prob=VALUES(pick_prob), tier=VALUES(tier),
  is_pick=VALUES(is_pick), actual_result=VALUES(actual_result), score=VALUES(score),
  pick_correct=VALUES(pick_correct), over25_correct=VALUES(over25_correct),
  plays_version=VALUES(plays_version),
  play_had=VALUES(play_had), play_hhad=VALUES(play_hhad),
  play_ttg=VALUES(play_ttg), play_crs=VALUES(play_crs),
  play_hafu=VALUES(play_hafu), plays_covered=VALUES(plays_covered)"""


def _jc_fixture_map(db, start=None, end=None) -> dict:
    """jc.match_id -> 本地 fixture_id（中文队名 + 同日；多场取最小 id）。"""
    cond, params = [], {}
    if start:
        cond.append("j.match_date >= :start"); params["start"] = start
    if end:
        cond.append("j.match_date <= :end"); params["end"] = end
    where = (" WHERE " + " AND ".join(cond)) if cond else ""
    rows = db.execute(text(f"""
        SELECT j.match_id, MIN(f.id) AS fid
        FROM jc_history_matches j
        JOIN teams th ON th.name_zh = j.home
        JOIN teams ta ON ta.name_zh = j.away
        JOIN fixtures f ON f.home_id = th.id AND f.away_id = ta.id
                       AND DATE(f.date) = j.match_date
        {where}
        GROUP BY j.match_id
    """), params).fetchall()
    return {int(r[0]): int(r[1]) for r in rows if r[1] is not None}


def build_jc(start=None, end=None, limit=None, rebuild=False,
             with_replay=False, progress=None) -> dict:
    """回填竞彩历史。返回 {written, skipped, replay, market}。

    可重复执行：默认跳过已存在的 (source, match_id)；中断后重跑只补缺失。
    """
    from app.db.session import SessionLocal
    db = SessionLocal()
    written = skipped = n_replay = n_market = 0
    try:
        ensure_table(db)
        if rebuild:
            db.execute(text("DELETE FROM history_predictions WHERE source='jc'"))
            db.commit()
        existing = set()
        if not rebuild:
            existing = {int(r[0]) for r in db.execute(text(
                "SELECT source_match_id FROM history_predictions WHERE source='jc'"))}
        fmap = _jc_fixture_map(db, start, end) if with_replay else {}

        cond, params = ["j.result IS NOT NULL"], {}
        if start:
            cond.append("j.match_date >= :start"); params["start"] = start
        if end:
            cond.append("j.match_date <= :end"); params["end"] = end
        where = " WHERE " + " AND ".join(cond)
        sql = f"""
            SELECT j.match_id, j.match_date, j.league, j.home, j.away,
                   j.odds_home, j.odds_draw, j.odds_away, j.result, j.score,
                   j.goal_line, j.half_score
            FROM jc_history_matches j{where}
            ORDER BY j.match_date, j.match_id
        """
        if limit:
            sql += " LIMIT :lim"; params["lim"] = int(limit)
        rows = db.execute(text(sql), params).mappings().all()
        buf = []
        for i, r in enumerate(rows, 1):
            mid = int(r["match_id"])
            if mid in existing:
                skipped += 1
                continue
            fid = fmap.get(mid)
            analysis = replay_from_fixture(db, fid) if (fid and with_replay) else None
            kind, group = "replay_xgb", (analysis or {}).get("model_group")
            if analysis is None:
                analysis = market_poisson(r["odds_home"], r["odds_draw"], r["odds_away"])
                kind, group = "market_poisson", "MARKET"
            if analysis is None:
                skipped += 1
                continue
            odds = [r["odds_home"], r["odds_draw"], r["odds_away"]]
            try:
                odds_min = min(float(x) for x in odds)
            except (TypeError, ValueError):
                odds_min = None
            row = _row_common(
                "jc", mid, r["match_date"], r["league"], r["home"], r["away"],
                fid, analysis, kind, group, r["result"], r["score"], odds_min)
            plays = replay_plays(
                analysis, kind, group, goal_line=r["goal_line"],
                score=r["score"], half_score=r["half_score"],
                actual_result=r["result"])
            row.update(play_eval_columns((plays or {}).get("eval")))
            buf.append(row)
            written += 1
            if kind == "replay_xgb":
                n_replay += 1
            else:
                n_market += 1
            if len(buf) >= 500:
                db.execute(text(_JC_UPSERT), buf)
                db.commit()
                buf = []
                if progress:
                    progress(i, len(rows), written, skipped)
        if buf:
            db.execute(text(_JC_UPSERT), buf)
            db.commit()
        return {"written": written, "skipped": skipped,
                "replay": n_replay, "market": n_market}
    finally:
        db.close()


_PLAY_UPDATE = """UPDATE history_predictions SET
  plays_version=:plays_version, play_had=:play_had, play_hhad=:play_hhad,
  play_ttg=:play_ttg, play_crs=:play_crs, play_hafu=:play_hafu,
  plays_covered=:plays_covered
 WHERE source='jc' AND source_match_id=:source_match_id"""


def backfill_plays(limit=None, force=False, progress=None) -> dict:
    """给已有竞彩回放补五项核对列（只读本地库，不调 DeepSeek / API）。

    2026-12 之前写入的 8 万行没有这组列；历史页要按「五项覆盖」统计，
    不能每次请求现算 8 万场。这里一次性写成紧凑列，之后 build_jc 新增行自带。
    """
    from app.db.session import SessionLocal
    db = SessionLocal()
    updated = skipped = failed = 0
    try:
        ensure_table(db)
        cond = "hp.source='jc' AND hp.actual_result IS NOT NULL"
        params: dict = {"ver": PLAY_EVAL_VERSION}
        if not force:
            cond += " AND (hp.plays_version IS NULL OR hp.plays_version < :ver)"
        sql = f"""
            SELECT hp.*, j.goal_line AS jc_goal_line, j.half_score AS jc_half_score
            FROM history_predictions hp
            LEFT JOIN jc_history_matches j
              ON j.match_id = hp.source_match_id
            WHERE {cond}
            ORDER BY hp.id
        """
        if limit:
            sql += " LIMIT :lim"
            params["lim"] = int(limit)
        rows = db.execute(text(sql), params).mappings().all()
        total = len(rows)
        buf = []
        for i, r in enumerate(rows, 1):
            try:
                plays = plays_from_row(
                    dict(r), goal_line=r["jc_goal_line"],
                    half_score=r["jc_half_score"])
                if plays is None:
                    skipped += 1
                    continue
                payload = play_eval_columns(plays.get("eval"))
                payload["source_match_id"] = int(r["source_match_id"])
                buf.append(payload)
                updated += 1
            except Exception as e:
                failed += 1
                logger.warning(f"五项回填失败 match={r.get('source_match_id')}: "
                               f"{type(e).__name__}: {e}")
            if len(buf) >= 500:
                db.execute(text(_PLAY_UPDATE), buf)
                db.commit()
                buf = []
                if progress:
                    progress(i, total, updated, failed)
        if buf:
            db.execute(text(_PLAY_UPDATE), buf)
            db.commit()
        return {"examined": total, "updated": updated,
                "skipped": skipped, "failed": failed}
    finally:
        db.close()


def plays_stats(db, source: str = "jc") -> dict:
    """五项覆盖统计：只用紧凑列，不解析 8 万行 JSON。

    这是「收盘回放」口径：旧历史没有赛前 T-30 快照，只能拿收盘 1X2/λ 重算。
    与 jc_play_snapshots 的定版统计分开返回，绝不合并成一个命中率。
    """
    ensure_table(db)
    if source != "jc":
        return {"basis": "closing_replay", "n": 0, "plays": [], "covered": {},
                "note": "胜负彩没有竞彩五项玩法。"}
    r = db.execute(text("""
        SELECT COUNT(*) AS n,
               COUNT(play_had) AS n_had, SUM(play_had) AS h_had,
               COUNT(play_hhad) AS n_hhad, SUM(play_hhad) AS h_hhad,
               COUNT(play_ttg) AS n_ttg, SUM(play_ttg) AS h_ttg,
               COUNT(play_crs) AS n_crs, SUM(play_crs) AS h_crs,
               COUNT(play_hafu) AS n_hafu, SUM(play_hafu) AS h_hafu,
               SUM(plays_covered = 5) AS c5,
               SUM(plays_covered = 4) AS c4,
               SUM(plays_covered = 3) AS c3,
               SUM(plays_covered = 2) AS c2,
               SUM(plays_covered = 1) AS c1,
               SUM(plays_covered = 0) AS c0
        FROM history_predictions
        WHERE source='jc' AND plays_version = :ver
          AND actual_result IS NOT NULL
    """), {"ver": PLAY_EVAL_VERSION}).mappings().first() or {}
    keys = (("had", "胜平负"), ("hhad", "让球胜平负"), ("ttg", "总进球"),
            ("crs", "波胆"), ("hafu", "半全场"))
    plays = []
    for key, label in keys:
        n = int(r.get(f"n_{key}") or 0)
        hits = int(r.get(f"h_{key}") or 0)
        lo, hi = _wilson(hits, n)
        plays.append({"key": key, "label": label, "n": n, "hits": hits,
                      "rate": round(hits / n, 4) if n else None,
                      "ci_low": round(lo, 4) if lo is not None else None,
                      "ci_high": round(hi, 4) if hi is not None else None})
    n = int(r.get("n") or 0)
    return {
        "basis": "closing_replay",
        "version": PLAY_EVAL_VERSION,
        "n": n,
        "plays": plays,
        "covered": {str(k): int(r.get(f"c{k}") or 0) for k in range(6)},
        "note": ("按收盘 1X2 赔率重算的五项覆盖统计；旧历史没有赛前 T-30 快照，"
                 "不是当时的定版画面。打勾=实际结果落在卡片给出的复式覆盖内。"),
    }


def _sfc_actual(r) -> tuple[str | None, str | None]:
    """胜负彩一行 -> (彩果, 比分)。优先官方 cz_result，其次 fixtures 终场。"""
    cz = (r["cz_result"] or "").strip() or None
    score = (r["cz_score"] or "").strip() or None
    if cz in ("3", "1", "0"):
        return cz, score
    fh, fa = r["fulltime_home"], r["fulltime_away"]
    if fh is None or fa is None:
        fh, fa = r["goals_home"], r["goals_away"]
    if r["status_short"] in {"FT", "AET", "PEN", "AWD", "WO"} and fh is not None and fa is not None:
        res = "3" if fh > fa else ("1" if fh == fa else "0")
        return res, f"{fh}:{fa}"
    return None, score


def build_sfc(start=None, end=None, limit=None, rebuild=False,
              with_replay=False, progress=None) -> dict:
    from app.db.session import SessionLocal
    db = SessionLocal()
    written = skipped = n_replay = n_market = 0
    try:
        ensure_table(db)
        if rebuild:
            db.execute(text("DELETE FROM history_predictions WHERE source='sfc'"))
            db.commit()
        existing = set()
        if not rebuild:
            existing = {int(r[0]) for r in db.execute(text(
                "SELECT source_match_id FROM history_predictions WHERE source='sfc'"))}
        cond, params = [], {}
        if start:
            cond.append("COALESCE(m.kickoff_at, STR_TO_DATE(m.match_date,'%Y-%m-%d')) >= :start")
            params["start"] = start
        if end:
            cond.append("COALESCE(m.kickoff_at, STR_TO_DATE(m.match_date,'%Y-%m-%d')) <= :end")
            params["end"] = end
        where = (" WHERE " + " AND ".join(cond)) if cond else ""
        sql = f"""
            SELECT m.id, m.issue, m.no, m.fixture_id, m.league, m.home, m.away,
                   m.match_date, m.kickoff_at, m.had_h, m.had_d, m.had_a,
                   m.mkt_h, m.mkt_d, m.mkt_a, m.cz_result, m.cz_score,
                   f.status_short, f.goals_home, f.goals_away,
                   f.fulltime_home, f.fulltime_away
            FROM sfc_issue_matches m
            LEFT JOIN fixtures f ON f.id = m.fixture_id
            {where}
            ORDER BY COALESCE(m.kickoff_at, STR_TO_DATE(m.match_date,'%Y-%m-%d')), m.id
        """
        if limit:
            sql += " LIMIT :lim"; params["lim"] = int(limit)
        rows = db.execute(text(sql), params).mappings().all()
        buf = []
        for i, r in enumerate(rows, 1):
            sid = int(r["id"])
            if sid in existing:
                skipped += 1
                continue
            actual, score = _sfc_actual(r)
            if actual is None:
                skipped += 1
                continue
            fid = r["fixture_id"]
            analysis = replay_from_fixture(db, int(fid)) if (fid and with_replay) else None
            kind, group = "replay_xgb", (analysis or {}).get("model_group")
            if analysis is None:
                h, d, a = r["had_h"], r["had_d"], r["had_a"]
                if h is None or d is None or a is None:
                    h, d, a = r["mkt_h"], r["mkt_d"], r["mkt_a"]
                analysis = market_poisson(h, d, a)
                kind, group = "market_poisson", "MARKET"
            if analysis is None:
                skipped += 1
                continue
            odds = [r["had_h"], r["had_d"], r["had_a"]]
            if any(x is None for x in odds):
                odds = [r["mkt_h"], r["mkt_d"], r["mkt_a"]]
            try:
                odds_min = min(float(x) for x in odds)
            except (TypeError, ValueError):
                odds_min = None
            match_date = _parse_date(r["kickoff_at"]) or _parse_date(r["match_date"])
            row = _row_common(
                "sfc", sid, match_date, r["league"], r["home"], r["away"],
                fid, analysis, kind, group, actual, score, odds_min)
            row["issue"] = r["issue"]
            row["match_no"] = r["no"]
            buf.append(row)
            written += 1
            if kind == "replay_xgb":
                n_replay += 1
            else:
                n_market += 1
            if len(buf) >= 500:
                db.execute(text(_JC_UPSERT), buf)
                db.commit()
                buf = []
                if progress:
                    progress(i, len(rows), written, skipped)
        if buf:
            db.execute(text(_JC_UPSERT), buf)
            db.commit()
        return {"written": written, "skipped": skipped,
                "replay": n_replay, "market": n_market}
    finally:
        db.close()


# ── 读接口用的统一形状 ──────────────────────────────────────────────────
def _json_top3(v):
    if isinstance(v, list):
        return v
    if not v:
        return []
    try:
        out = json.loads(v)
        return out if isinstance(out, list) else []
    except (TypeError, ValueError):
        return []


def _f(v):
    """DB 的 DECIMAL -> float；None 保持 None（JSON 不能直接序列化 Decimal）。"""
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def to_record(row: dict, source_label: str | None = None,
              goal_line=None, half_score=None) -> dict | None:
    """history_predictions 行 -> 与 /api/predictions 同形的 basic/xgb/llm/result。

    goal_line / half_score 来自 jc_history_matches（不是 history_predictions 的列）；
    有它们才能算让球/波胆/半全场的实际选项。缺失就对应玩法留空，不补 0。
    """
    if not row:
        return None
    prob = {"home": _f(row.get("prob_home")), "draw": _f(row.get("prob_draw")),
            "away": _f(row.get("prob_away"))}
    if all(v is None for v in prob.values()):
        return None
    pick_side = row.get("pick_side") or max(
        ("h", "d", "a"), key=lambda k: prob.get({"h": "home", "d": "draw", "a": "away"}[k], -1))
    pick_label = _SIDE_LABEL.get(pick_side)
    pick_prob = _f(row.get("pick_prob"))
    over25 = _f(row.get("over25"))
    lam_home, lam_away = _f(row.get("lam_home")), _f(row.get("lam_away"))
    kind = row.get("model_kind") or "market_poisson"
    engine = "XGBoost 回放" if kind == "replay_xgb" else "市场模型"
    if source_label == "real":
        engine = "真实预测"
    hist = {
        "source": row.get("source"),
        "model_kind": kind,
        "model_group": row.get("model_group"),
        "tier": row.get("tier"),
        "is_pick": bool(row.get("is_pick")),
        "pick": pick_side,
        "pick_label": pick_label,
        "pick_prob": pick_prob,
        "pick_correct": row.get("pick_correct"),
        "actual_result": row.get("actual_result"),
        "score": row.get("score"),
        "over25_correct": row.get("over25_correct"),
        "engine": engine,
        "engine_label": engine,
        "plays_version": row.get("plays_version"),
        "plays_basis": "closing_replay",
        "plays_covered": row.get("plays_covered"),
    }
    plays = (plays_from_row(row, goal_line=goal_line, half_score=half_score)
             if row.get("source") == "jc" else None)
    return {
        "basic": {
            "fixture_id": row.get("fixture_id"),
            "home_name": row.get("home"),
            "away_name": row.get("away"),
            "league_name": row.get("league"),
            "match_date": str(row.get("match_date")) if row.get("match_date") else None,
            "status_short": "FT",
            "category": "历史回放",
        },
        "xgb": {
            "model_group": row.get("model_group") or engine,
            "model_label": "XGBoost 模型" if kind == "replay_xgb" else "市场模型",
            "prob": prob,
            "over25": ({"over": over25, "under": round(1 - over25, 4)}
                       if over25 is not None else None),
            "lambda": ({"home": lam_home, "away": lam_away}
                       if lam_home is not None else None),
            "top3": _json_top3(row.get("top3_json")),
            "handicap": row.get("handicap"),
        },
        "llm": {
            "engine": "history",
            "label": "模型结论" if kind == "market_poisson" else "LLM / 模型结论",
            "win": pick_label,
            "win_pct": f"{round(pick_prob * 100)}%" if pick_prob is not None else "",
            "score": (_json_top3(row.get("top3_json"))[0]["score"]
                      if _json_top3(row.get("top3_json")) else "–"),
            "handicap": row.get("handicap"),
            "over_under": (f"大 2.5" if over25 is not None and over25 >= 0.5
                           else "小 2.5") if over25 is not None else None,
            "ou_line": "2.5",
            "ou_type": "大" if over25 is not None and over25 >= 0.5 else "小",
            "brief": ("用现有 XGBoost/λ 模型在本地回放，未调用外部 API 或 LLM。"
                      if kind == "replay_xgb" else
                      "由收盘 1X2 赔率去水后反推泊松 λ，属于市场模型，不是 XGBoost/LLM。"),
        },
        "history": hist,
        "engine_label": engine,
        "plays": plays,
        "result": {
            "score": (str(row.get("score")).replace(":", "-") if row.get("score") else None),
            "win_correct": row.get("pick_correct"),
            "over25_correct": row.get("over25_correct"),
            "handicap_correct": None,
            "top3_correct": None,
        } if row.get("actual_result") else None,
    }


def records_for(db, source: str, ids: list[int]) -> dict:
    if not ids:
        return {}
    ensure_table(db)
    rows = db.execute(
        text("""SELECT hp.*,
                       j.goal_line AS jc_goal_line,
                       j.half_score AS jc_half_score,
                       j.match_num AS jc_match_num,
                       j.match_date AS jc_match_date
                FROM history_predictions hp
                LEFT JOIN jc_history_matches j
                  ON hp.source = 'jc' AND j.match_id = hp.source_match_id
                WHERE hp.source=:s AND hp.source_match_id IN :ids""")
        .bindparams(bindparam("ids", expanding=True)),
        {"s": source, "ids": list(ids)}).mappings().all()
    out = {}
    for r in rows:
        rec = to_record(dict(r), goal_line=r.get("jc_goal_line"),
                        half_score=r.get("jc_half_score"))
        if rec:
            # 收盘回放卡也标明比赛日期和推算的停售时间。历史赛果上游只给
            # 日期，没有开球时分；这里不编一个假的 00:00 出来。
            from app.services.jc_history_service import _attach_history_times
            _attach_history_times(rec.get("plays"), r.get("jc_match_num"),
                                  r.get("jc_match_date"))
            out[int(r["source_match_id"])] = rec
    return out


def attach_records(db, source: str, items: list[dict], id_key: str = "match_id") -> None:
    """给一页历史比赛挂上统一的 prediction（basic/xgb/llm/result）。原地修改。"""
    ids = []
    for x in items:
        try:
            ids.append(int(x.get(id_key)))
        except (TypeError, ValueError):
            continue
    recs = records_for(db, source, ids)
    for x in items:
        try:
            x["prediction"] = recs.get(int(x.get(id_key)))
        except (TypeError, ValueError):
            x["prediction"] = None


def _wilson(hits: int, n: int, z: float = 1.96):
    if n <= 0:
        return None, None
    p = hits / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    m = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5)
    return (c - m) / d, (c + m) / d


def forecast_stats(db, source: str = "jc") -> dict:
    """模型整体的命中 + 高置信分桶。用于告诉用户「模型到底什么水平」。

    🔴 不把 51% 包装成能力：市场模型对全部场次的方向命中本来就只有五成上下；
    真正拉开差距的是「收盘最低赔率 < 1.40」和「pick_prob 高」的子集。
    这里同时给样本量、命中率和 Wilson 95% 下限，样本不足时不给假精确。
    """
    ensure_table(db)
    rows = db.execute(text("""
        SELECT pick_prob, pick_correct, tier
        FROM history_predictions
        WHERE source=:s AND actual_result IS NOT NULL AND pick_correct IS NOT NULL
    """), {"s": source}).mappings().all()
    total = len(rows)
    hits = sum(int(r["pick_correct"] or 0) for r in rows)

    def bucket(name, pred):
        sub = [r for r in rows if pred(r)]
        n = len(sub)
        h = sum(int(r["pick_correct"] or 0) for r in sub)
        lo, hi = _wilson(h, n)
        return {"name": name, "n": n, "hits": h,
                "rate": round(h / n, 4) if n else None,
                "ci_low": round(lo, 4) if lo is not None else None,
                "ci_high": round(hi, 4) if hi is not None else None}

    buckets = [
        bucket("全部已结算", lambda r: True),
        bucket("pick_prob >= 0.60", lambda r: float(r["pick_prob"] or 0) >= 0.60),
        bucket("pick_prob >= 0.65", lambda r: float(r["pick_prob"] or 0) >= 0.65),
        bucket("pick_prob >= 0.70", lambda r: float(r["pick_prob"] or 0) >= 0.70),
        bucket("赔率 < 1.40（主/客胜）", lambda r: bool(r["tier"])),
    ]
    return {
        "total": total,
        "hits": hits,
        "rate": round(hits / total, 4) if total else None,
        "buckets": buckets,
        "note": ("历史统计，不代表未来；高置信子集命中更高但覆盖更少，"
                 "不构成投注建议。"),
    }


def tier_stats(db, source: str = "jc") -> list[dict]:
    """按 S/A+/A/B 汇总历史命中，只统计已结算的精选档。"""
    ensure_table(db)
    rows = db.execute(text("""
        SELECT tier, COUNT(*) n, SUM(pick_correct) hits
        FROM history_predictions
        WHERE source=:s AND tier IS NOT NULL AND actual_result IS NOT NULL
          AND pick_correct IS NOT NULL
        GROUP BY tier
    """), {"s": source}).mappings().all()
    by = {r["tier"]: r for r in rows}
    out = []
    for key, lo, hi in (("S", 0, 1.10), ("A+", 1.10, 1.20),
                        ("A", 1.20, 1.30), ("B", 1.30, 1.40)):
        r = by.get(key) or {}
        n = int(r.get("n") or 0)
        hits = int(r.get("hits") or 0)
        out.append({"tier": key, "lo": lo, "hi": hi, "n": n,
                    "hits": hits, "rate": round(hits / n, 4) if n else None})
    return out


def coverage(db, source: str | None = None) -> dict:
    ensure_table(db)
    cond, params = "", {}
    if source:
        cond, params["s"] = " WHERE source=:s", source
    rows = db.execute(text(f"""
        SELECT source, model_kind, COUNT(*) n,
               SUM(actual_result IS NOT NULL) settled,
               SUM(is_pick=1) picks, SUM(pick_correct=1) pick_hits
        FROM history_predictions{cond}
        GROUP BY source, model_kind
    """), params).mappings().all()
    return {"rows": [dict(r) for r in rows],
            "computed_at": time.strftime("%Y-%m-%d %H:%M:%S")}
