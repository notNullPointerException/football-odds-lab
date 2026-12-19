"""竞彩单场五项玩法的动态概率。

只输出概率分布和按难度生成的复式覆盖，不输出投注方向。
输入全部来自本场预测：XGB 的 1X2 / λ、竞彩盘口（有就用来校准难度和让球线）、
伤停/首发原文。没有固定模板，每场重新算。

口径：
  · 胜平负 = 竞彩去水概率（有盘口时）；实盘预测上游没返回胜平负赔率时，
    这一项显示「无」（available=False），不拿模型概率顶替；只有历史 XGB 回放
    通过 allow_model_had=True 显式放开模型 1X2。
    92 场本地回测：纯模型 Brier 0.5931，竞彩去水 0.4938，模型 prob 头压平局。
  · 让球胜平负 / 总进球 / 波胆 / 半全场 = Poisson(λ) 比分矩阵。
    GLOBAL 场次先用 XGB 的 over25 头校准 λ 总量（191 场：TTG Brier
    1.169 -> 0.890；联赛模型 λ 已接近实际，不校准），再按胜平负目标概率
    做组内校准，避免同一场五个玩法互相打架。模型仍负责比分形状。
    模型不再负责 1X2 概率。
  · 有竞彩让球盘时，让胜/让平/让负 = 0.5×模型矩阵 + 0.5×市场去水。
    市场让球盘已经把伤停/首发/积分/欧战/国家队等信息定价进去；151 场回测
    Brier 0.6093 -> 0.6055、LogLoss 1.0182 -> 1.0108，top1 51.7% 不变、
    top2 81.5% -> 80.8%。没有市场让球盘时才退回纯模型矩阵。
  · 难度 = 模型/市场概率接近度 + 主客场 + 伤停/首发 + 近况/休息/xG/交锋/排名，
    缺数据的因子自动剔除，权重重新归一。
  · 只有难度分 ≥0.90（约最难的 13%~15%）且最大赛果 <55% 才给 2 选复式；
    单个选项已经 ≥62% 的玩法不组复式；波胆固定 2 个。
  · 双选按概率取前二，不强制包含平/让平：平/让平概率进前二时自然入选，
    两个端项概率更高时就出「胜+负」或「让胜+让负」。
"""
from __future__ import annotations

import math
import re
from typing import Any

MAX_GOALS = 10          # 比分矩阵上限；尾部概率并进 7+ 球
HT_SHARE = 0.45         # 上半场进球占比；下半场通常略多
DIFF_MID = 0.52         # 难度中/低分界（按真实 predictions 分布校准）
DIFF_HIGH = 0.90        # 难度高/中分界；只有最难的 ~13%~15% 才允许复式
COMBO_MAX_FAV = 0.55    # 最大赛果 ≥55% 就不算「很难」，不做复式
COMBO_MAX_TOP = 0.62    # 单个选项 ≥62% 时，2 选复式覆盖不到有效信息，也不做
HHAD_MARKET_WEIGHT = 0.5  # 有竞彩让球盘时，市场去水概率的融合权重
OUTCOMES = ("home", "draw", "away")
LABEL = {"home": "胜", "draw": "平", "away": "负"}

# 难度不是只看赔率/主客/伤停；这里按「能拿到的赛前信息」逐项打分，
# 缺项的权重会自动剔除。以后要加新因子，只加一个函数 + 权重即可。
DIFF_WEIGHTS = {
    "model_entropy": 0.25,   # 模型三路概率是否接近
    "market_entropy": 0.15,  # 竞彩去水概率是否接近
    "favorite_gap": 0.15,    # 最大热门领先多少
    "form_balance": 0.10,    # 近 10 场状态是否接近
    "rest_factor": 0.08,     # 休息天数差 / 赛程密度
    "xg_balance": 0.08,      # 近 5 场 xG 是否接近
    "h2h_balance": 0.05,     # 近几次交锋是否接近
    "rank_balance": 0.04,    # 积分榜排名是否接近
    "injury_factor": 0.10,   # 伤停人数
}


def _f(v: Any, default: float = 0.0) -> float:
    try:
        x = float(v)
        return x if math.isfinite(x) else default
    except (TypeError, ValueError):
        return default


def _norm3(vals: list[float]) -> list[float] | None:
    vals = [max(0.0, _f(v)) for v in vals]
    s = sum(vals)
    if s <= 0:
        return None
    return [v / s for v in vals]


def _poisson_pmf(lam: float, k: int) -> float:
    lam = max(0.05, min(lam, 12.0))
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def _poisson_vec(lam: float, n: int = MAX_GOALS) -> list[float]:
    vals = [_poisson_pmf(lam, k) for k in range(n + 1)]
    s = sum(vals)
    return [v / s for v in vals] if s > 0 else [1.0] + [0.0] * n


def _matrix(lh: float, la: float, n: int = MAX_GOALS) -> list[list[float]]:
    ph = _poisson_vec(lh, n)
    pa = _poisson_vec(la, n)
    return [[ph[i] * pa[j] for j in range(n + 1)] for i in range(n + 1)]


def _over25(lh: float, la: float) -> float:
    """独立 Poisson 下总进球 >=3 的概率。"""
    p0 = math.exp(-(lh + la))
    p2 = p0 * (lh * lh / 2.0 + lh * la + la * la / 2.0)
    return 1.0 - p0 * (1.0 + lh + la) - p2


def _calibrate_lambdas(lh: float, la: float,
                       over25: Any) -> tuple[float, float]:
    """用 XGB 的 over25 头校准 λ 总量，保留主客比例。

    GLOBAL 组 λ 总量系统性偏高（191 场均值 6.59，实际 2.71）；直接做 Poisson
    会偏向大比分。over25 头本身校准较好（均值 0.586，实际 0.568），所以只调
    总量、不动主客比例。GLOBAL 191 场：TTG Brier 1.169 -> 0.890，比分
    logloss 4.54 -> 3.39；对齐竞彩 HAD 后的 51 场：TTG Brier 1.170 -> 0.933。
    联赛模型组 λ 已接近实际（803 场 TTG Brier 0.873，校准后 0.871，但
    top3 比分 21.6% -> 20.6%），所以只给 GLOBAL 用，不碰联赛组。
    """
    p = _f(over25, -1.0)
    if not (0.0 < p < 1.0) or lh <= 0 or la <= 0:
        return lh, la

    lo, hi = 0.2, 2.0
    if _over25(lh * hi, la * hi) < p:
        s = hi
    elif _over25(lh * lo, la * lo) > p:
        s = lo
    else:
        for _ in range(40):
            mid = (lo + hi) / 2.0
            if _over25(lh * mid, la * mid) < p:
                lo = mid
            else:
                hi = mid
        s = (lo + hi) / 2.0
    return lh * s, la * s


def _outcome(margin: float) -> str:
    if margin > 1e-12:
        return "home"
    if margin < -1e-12:
        return "away"
    return "draw"


def _group(matrix: list[list[float]], line: float = 0.0) -> dict[str, float]:
    out = {k: 0.0 for k in OUTCOMES}
    for i, row in enumerate(matrix):
        for j, p in enumerate(row):
            out[_outcome(i - j + line)] += p
    return out


def _align_matrix(matrix: list[list[float]],
                  target: list[float]) -> list[list[float]]:
    """按主胜/平/客胜三组缩放比分矩阵，让 HAD 与目标概率完全一致。"""
    cur = _group(matrix)
    factors = {k: (target[idx] / cur[k] if cur[k] > 1e-15 else 0.0)
               for idx, k in enumerate(OUTCOMES)}
    out = [[p * factors[_outcome(i - j)] for j, p in enumerate(row)]
           for i, row in enumerate(matrix)]
    s = sum(sum(row) for row in out)
    if s <= 0:
        return matrix
    return [[p / s for p in row] for row in out]


def _entropy3(probs: list[float]) -> float:
    h = -sum(p * math.log(p) for p in probs if p > 0)
    return max(0.0, min(1.0, h / math.log(3.0)))


def _count_injuries(text: str | None) -> tuple[int, bool]:
    """返回 (伤停人数, 数据是否可信)。

    只有「伤停名单」块和明确的「暂无伤停数据」算已知；获取失败/空文本返回
    (0, False)，不能把“没抓到”当成“没有伤停”。
    """
    s = str(text or "").strip()
    if s.startswith("伤停名单"):
        n = 0
        for line in s.splitlines()[1:]:
            body = ""
            for sep in (":", "："):
                if sep in line:
                    body = line.split(sep, 1)[1]
                    break
            if body:
                n += len([x for x in body.split("|") if x.strip()])
        return n, True
    if "暂无伤停数据" in s:
        return 0, True
    return 0, False


def _form_strength(text: str | None) -> float | None:
    """近 10 场文本 -> 0..1 的拿分率。缺失返回 None。"""
    m = re.search(r"(\d+)胜(\d+)平(\d+)负", str(text or ""))
    if not m:
        return None
    w, d, l = (int(x) for x in m.groups())
    n = w + d + l
    if n <= 0:
        return None
    return (3 * w + d) / (3 * n)


def _rank(text: str | None) -> int | None:
    m = re.search(r"排名\s*(\d+)", str(text or ""))
    if not m:
        return None
    try:
        v = int(m.group(1))
        return v if v > 0 else None
    except ValueError:
        return None


def _h2h_balance(items: list[dict] | None) -> float | None:
    """最近交锋按本场主队视角算双方拿分差；越接近 1 越均衡。"""
    if not items:
        return None
    hp = ap = 0
    for x in items[:3]:
        res = str(x.get("result") or "")
        if res == "W":
            hp += 3
        elif res == "D":
            hp += 1
            ap += 1
        elif res == "L":
            ap += 3
    total = hp + ap
    if total <= 0:
        return None
    return 1.0 - abs(hp - ap) / 9.0


def _market_had(jc: dict | None) -> list[float] | None:
    had = (jc or {}).get("had") or {}
    devig = had.get("devig")
    if isinstance(devig, (list, tuple)) and len(devig) == 3:
        got = _norm3([_f(x) for x in devig])
        if got:
            return got
    try:
        return _norm3([1.0 / _f(had.get(k)) for k in ("h", "d", "a")])
    except ZeroDivisionError:
        return None


def _market_hhad(jc: dict | None) -> list[float] | None:
    """竞彩让球盘去水概率；没有 hhad 赔率返回 None。"""
    hhad = (jc or {}).get("hhad") or {}
    devig = hhad.get("devig")
    if isinstance(devig, (list, tuple)) and len(devig) == 3:
        got = _norm3([_f(x) for x in devig])
        if got:
            return got
    odds = [hhad.get(k) for k in ("h", "d", "a")]
    if not all(_f(x) > 0 for x in odds):
        return None
    return _norm3([1.0 / _f(x) for x in odds])


def _hhad_line(xgb: dict, jc: dict | None) -> tuple[float, str]:
    """返回 (竞彩让球线, 来源)。负数=主队让球，与 jc.py 一致。"""
    hhad = (jc or {}).get("hhad") or {}
    raw = hhad.get("line")
    if raw is not None:
        try:
            return float(raw), "jc"
        except (TypeError, ValueError):
            pass

    text = str(xgb.get("handicap") or "")
    m = re.search(r"(主让|客让)(\d+(?:\.\d+)?)球", text)
    if m:
        val = float(m.group(2))
        return (-val if m.group(1) == "主让" else val), "model"

    diff = _f(xgb.get("lambda_home"), 1.35) - _f(xgb.get("lambda_away"), 1.15)
    if abs(diff) < 0.5:
        line = 0.0
    elif diff > 0:
        line = -float(max(1, round(abs(diff))))
    else:
        line = float(max(1, round(abs(diff))))
    return line, "model"


def _line_text(line: float, source: str) -> str:
    num = f"{abs(line):g}"
    if line < 0:
        text = f"主队让{num}球"
    elif line > 0:
        text = f"主队受让{num}球"
    else:
        text = "平手"
    return (f"模型参考：{text}" if source == "model" else text)


def _opt(key: str, label: str, prob: float) -> dict:
    return {"key": key, "label": label, "prob": round(max(0.0, prob), 4)}


# ── 五项玩法的赛后核对 ────────────────────────────────────────────────
# 历史回放和 T-30 定版共用这一套口径。只回答「实际结果是哪个选项」和
# 「卡片给出的覆盖有没有包含它」，不回头改概率，也不按赛果反推概率。
PLAY_KEYS = ("had", "hhad", "ttg", "crs", "hafu")
PLAY_NAMES = {"had": "胜平负", "hhad": "让球胜平负", "ttg": "总进球",
              "crs": "波胆", "hafu": "半全场"}
PLAY_EVAL_VERSION = 1


def _parse_score(score) -> tuple[int, int] | None:
    """'2:1' / '2-1' / '2：1' -> (2, 1)。解析不了返回 None，不猜。"""
    s = str(score or "").strip().replace("：", ":").replace("-", ":")
    if s.count(":") != 1:
        return None
    try:
        h, a = (int(x.strip()) for x in s.split(":", 1))
        return (h, a) if h >= 0 and a >= 0 else None
    except (TypeError, ValueError):
        return None


def _actual_key(play: str, plays: dict, full: tuple[int, int],
                half: tuple[int, int] | None) -> str | None:
    h, a = full
    if play == "had":
        return _outcome(h - a)
    if play == "hhad":
        line = (plays.get("hhad") or {}).get("line")
        try:
            return _outcome(h - a + float(line))
        except (TypeError, ValueError):
            return None
    if play == "ttg":
        return str(min(h + a, 7)) if h + a < 7 else "7+"
    if play == "crs":
        return f"{h}-{a}"
    if play == "hafu":
        if half is None:
            return None
        return f"{_outcome(half[0] - half[1])}_{_outcome(h - a)}"
    return None


def evaluate_plays(plays: dict, score=None, half_score=None,
                   actual_result: str | None = None) -> dict:
    """把一张五项玩法的卡与实际赛果对照，返回紧凑的命中/覆盖结果。

    hits  = 卡片「复式覆盖」是否包含实际结果（无复式时=首选是否命中）
    top_hits = 只看向概率最高的那一个选项，方便区分「首选错、复式兜住」
    实际比分/半场比分缺失时，对应玩法记 None，不拿 0-0 之类的默认值顶上。
    """
    plays = plays or {}
    full = _parse_score(score)
    half = _parse_score(half_score)
    if full is None:
        full = _parse_score(str(score or "").replace(":", "-"))
    out = {
        "version": PLAY_EVAL_VERSION,
        "score": f"{full[0]}:{full[1]}" if full else None,
        "half_score": f"{half[0]}:{half[1]}" if half else None,
        "actual": {}, "top": {}, "hits": {}, "top_hits": {},
        "available": 0, "evaluated": 0, "covered": None,
    }
    if full is None:
        # 只有胜平负赛果也能核 HAD；进球数/波胆/半全场必须要有比分。
        if actual_result in ("3", "1", "0"):
            out["actual"]["had"] = {"3": "home", "1": "draw", "0": "away"}[actual_result]
        for k in PLAY_KEYS:
            out["actual"].setdefault(k, None)
            out["top"][k] = None
            out["hits"][k] = None
            out["top_hits"][k] = None
        # HAD 单独核：赔率历史行可能只有彩果没有比分。
        # covered 仍留 None —— 五项里只算得出一项时，“覆盖 X/5”没有意义。
        if actual_result in ("3", "1", "0"):
            block = plays.get("had") or {}
            opts = block.get("options") or []
            combo = block.get("combo") or {}
            covered = list(combo.get("keys") or [])
            top = (max(opts, key=lambda o: (_f(o.get("prob")), -opts.index(o)))
                   if opts else None)
            if top is not None:
                if not covered:
                    covered = [top.get("key")]
                out["top"]["had"] = top.get("key")
                out["hits"]["had"] = int(out["actual"]["had"] in covered)
                out["top_hits"]["had"] = int(out["actual"]["had"] == top.get("key"))
        _fill_play_counts(out, plays, PLAY_KEYS)
        return out

    for play in PLAY_KEYS:
        block = plays.get(play) or {}
        opts = block.get("options") or []
        actual = _actual_key(play, plays, full, half)
        out["actual"][play] = actual
        # 上游没返回这一项（options 为空）= 无数据，不核、也不算输。
        if not opts:
            out["top"][play] = None
            out["hits"][play] = None
            out["top_hits"][play] = None
            continue
        # 复式存在就用复式的 keys；没有复式就是首选。波胆固定 2 选。
        combo = block.get("combo") or {}
        covered = list(combo.get("keys") or [])
        top = max(opts, key=lambda o: (_f(o.get("prob")), -opts.index(o)))
        if not covered:
            covered = [top.get("key")]
        out["top"][play] = top.get("key")
        out["hits"][play] = (
            None if actual is None else int(actual in covered))
        out["top_hits"][play] = (
            None if actual is None else int(actual == top.get("key")))

    vals = [v for v in out["hits"].values() if v is not None]
    out["covered"] = sum(vals) if vals else None
    _fill_play_counts(out, plays, PLAY_KEYS)
    return out


def _fill_play_counts(out: dict, plays: dict, keys) -> None:
    """补充「有几项有数据 / 有几项能核」；缺项不占分母。"""
    out["available"] = sum(
        1 for k in keys if ((plays.get(k) or {}).get("options") or []))
    out["evaluated"] = sum(
        1 for v in (out.get("hits") or {}).values() if v is not None)


def play_eval_columns(ev: dict | None) -> dict:
    """evaluate_plays 结果 -> history_predictions 的紧凑列（便于 SQL 聚合）。"""
    ev = ev or {}
    hits = ev.get("hits") or {}
    return {
        "plays_version": PLAY_EVAL_VERSION if ev else None,
        "play_had": hits.get("had"),
        "play_hhad": hits.get("hhad"),
        "play_ttg": hits.get("ttg"),
        "play_crs": hits.get("crs"),
        "play_hafu": hits.get("hafu"),
        "plays_covered": ev.get("covered"),
    }


def _combo(options: list[dict], label: str, k: int = 2,
           max_top: float = COMBO_MAX_TOP) -> dict | None:
    if k < 2 or len(options) < 2:
        return None
    order = {o["key"]: i for i, o in enumerate(options)}
    picked = sorted(options, key=lambda o: (-o["prob"], order[o["key"]]))[:k]
    # 第一选已经超过 max_top 时，第二选只是低概率陪跑，不如单选；波胆除外。
    if max_top and picked[0]["prob"] >= max_top:
        return None
    chosen = {o["key"] for o in picked}
    chosen_opts = [o for o in options if o["key"] in chosen]
    if len(chosen_opts) < 2:
        return None
    return {
        "label": label,
        "keys": [o["key"] for o in chosen_opts],
        "labels": [o["label"] for o in chosen_opts],
        "probability": round(sum(o["prob"] for o in chosen_opts), 4),
    }


def _had_label(combo: dict | None) -> str | None:
    if not combo:
        return None
    keys = set(combo["keys"])
    if keys == {"home", "draw"}:
        return "胜平复式"
    if keys == {"home", "away"}:
        return "胜负复式"
    if keys == {"draw", "away"}:
        return "平负复式"
    return "胜平负复式"


def _difficulty(target: list[float], model_target: list[float],
                market: list[float] | None,
                away_favorite: bool, injuries: int, injury_known: bool,
                lineup_unknown: bool, home_stats: str | None = None,
                away_stats: str | None = None,
                home_standings: str | None = None,
                away_standings: str | None = None,
                context: dict | None = None) -> dict:
    ctx = context or {}
    # target 是最终展示概率（竞彩场 = 去水盘）；model_entropy 必须用原始模型概率，
    # 否则市场信息会在 model_entropy 和 market_entropy 里各算一遍。
    model_entropy = _entropy3(model_target)
    market_entropy = _entropy3(market) if market else None
    favorite_gap = 1.0 - max(target)
    injury_factor = min(1.0, injuries / 8.0) if injury_known else None

    # 近 10 场状态：两队拿分率越接近，比赛越难判
    fh, fa = _form_strength(home_stats), _form_strength(away_stats)
    form_balance = (1.0 - abs(fh - fa)) if fh is not None and fa is not None else None

    # 休息天数差 + 赛程密度：差得越多 / 越累，波动越大
    rh, ra = ctx.get("rest_days_home"), ctx.get("rest_days_away")
    rest_factor = None
    if rh is not None and ra is not None:
        diff = min(1.0, abs(float(rh) - float(ra)) / 5.0)
        congestion = min(1.0, max(0.0, 4.0 - min(float(rh), float(ra))) / 4.0)
        rest_factor = 0.6 * diff + 0.4 * congestion

    # 近 5 场 xG：越接近越难判
    xh, xa = ctx.get("xg5_home"), ctx.get("xg5_away")
    xg_balance = None
    if xh is not None and xa is not None:
        xg_balance = 1.0 - min(1.0, abs(float(xh) - float(xa)) / 2.0)

    # 交锋 / 排名：越接近越难判
    h2h_balance = _h2h_balance(ctx.get("h2h"))
    rkh, rka = _rank(home_standings), _rank(away_standings)
    rank_balance = None
    if rkh is not None and rka is not None:
        rank_balance = 1.0 - min(1.0, abs(rkh - rka) / 15.0)

    factors = {
        "model_entropy": model_entropy,
        "market_entropy": market_entropy,
        "favorite_gap": favorite_gap,
        "form_balance": form_balance,
        "rest_factor": rest_factor,
        "xg_balance": xg_balance,
        "h2h_balance": h2h_balance,
        "rank_balance": rank_balance,
        "injury_factor": injury_factor,
    }
    # 均衡类因子取「可用项加权平均」；休息/伤停不参与平均，只做加项 ——
    # 否则抓到伤停反而会把难度拉低，和数据本身的含义相反。
    balance = {k: v for k, v in factors.items()
               if v is not None and k in DIFF_WEIGHTS
               and k not in ("rest_factor", "injury_factor")}
    weight_sum = sum(DIFF_WEIGHTS[k] for k in balance)
    score = (sum(DIFF_WEIGHTS[k] * v for k, v in balance.items()) / weight_sum
             if weight_sum > 0 else 0.0)
    if rest_factor is not None:
        score += DIFF_WEIGHTS["rest_factor"] * rest_factor
    if injury_factor is not None:
        score += DIFF_WEIGHTS["injury_factor"] * injury_factor
    if away_favorite:
        score += 0.03
    if lineup_unknown:
        score += 0.03
    score = max(0.0, min(1.0, score))

    if score >= DIFF_HIGH:
        level = "高"
    elif score >= DIFF_MID:
        level = "中"
    else:
        level = "低"

    # 原因按「用户最该先看到的」排序：伤停/首发这种硬信息放前面，
    # 均衡类因子放后面；只显示前 4 条。
    reasons = []
    if injuries:
        reasons.append(f"伤停 {injuries} 人")
    if lineup_unknown:
        reasons.append("首发未确认")
    if away_favorite:
        reasons.append("客队为热门")
    if model_entropy >= 0.75:
        reasons.append("模型概率接近")
    if favorite_gap >= 0.35:
        reasons.append("热门优势不明显")
    if form_balance is not None and form_balance >= 0.75:
        reasons.append("近期状态接近")
    if rest_factor is not None and rest_factor >= 0.6:
        reasons.append("休息天数差距大")
    if xg_balance is not None and xg_balance >= 0.75:
        reasons.append("预期进球接近")
    if h2h_balance is not None and h2h_balance >= 0.75:
        reasons.append("交锋接近")
    if rank_balance is not None and rank_balance >= 0.75:
        reasons.append("排名接近")
    if not reasons:
        reasons.append("强弱较分明")

    return {
        "score": round(score, 3),
        "label": level,
        "combo": level == "高",
        "factors": {
            k: (round(v, 3) if isinstance(v, float) else v)
            for k, v in factors.items()
        } | {
            "injuries": injuries,
            "away_favorite": away_favorite,
            "lineup_unknown": lineup_unknown,
        },
        "reason": " · ".join(reasons[:4]),
    }


def _hafu(lh: float, la: float, target: list[float]) -> list[dict]:
    """上半场/全场 9 种组合；全场边际再校准回目标胜平负。"""
    n = 8
    ht = _matrix(lh * HT_SHARE, la * HT_SHARE, n)
    sh = _matrix(lh * (1 - HT_SHARE), la * (1 - HT_SHARE), n)
    acc = {(h, f): 0.0 for h in OUTCOMES for f in OUTCOMES}
    for hh in range(n + 1):
        for ha in range(n + 1):
            p_ht = ht[hh][ha]
            if p_ht < 1e-15:
                continue
            ht_o = _outcome(hh - ha)
            for shh in range(n + 1):
                for sha in range(n + 1):
                    acc[(ht_o, _outcome(hh + shh - ha - sha))] += p_ht * sh[shh][sha]

    # 全场边际校准：对每个全场结果整体缩放，保住半全场形状
    for idx, f in enumerate(OUTCOMES):
        cur = sum(acc[(h, f)] for h in OUTCOMES)
        if cur > 1e-15:
            factor = target[idx] / cur
            for h in OUTCOMES:
                acc[(h, f)] *= factor
    s = sum(acc.values())
    if s > 0:
        acc = {k: v / s for k, v in acc.items()}

    return [_opt(f"{h}_{f}", f"{LABEL[h]}{LABEL[f]}", acc[(h, f)])
            for h in OUTCOMES for f in OUTCOMES]


def build_plays(xgb: dict, jc: dict | None = None,
                injuries_text: str | None = None,
                lineups_text: str | None = None,
                context: dict | None = None,
                home_stats: str | None = None,
                away_stats: str | None = None,
                home_standings: str | None = None,
                away_standings: str | None = None,
                model_group: str | None = None,
                allow_model_had: bool = False) -> dict:
    """生成五项玩法概率。失败不抛异常，调用方仍能返回预测。

    allow_model_had: 只有历史回放（replay_xgb）才允许拿模型 HAD 顶替上游
    缺失的竞彩胜平负。实盘预测必须保持「上游没返回就显示无」，不能把模型
    概率冒充竞彩盘口。
    """
    lh = _f(xgb.get("lambda_home"), 1.35)
    la = _f(xgb.get("lambda_away"), 1.15)
    if lh <= 0:
        lh = 1.35
    if la <= 0:
        la = 1.15
    # 只校准 GLOBAL：联赛模型 λ 总量已接近实际，校准对 TTG 略好但 top3 更差。
    if str(model_group or "").upper() == "GLOBAL":
        lh, la = _calibrate_lambdas(lh, la, xgb.get("over25_prob"))

    base = _matrix(lh, la)
    model_target = _norm3([_f(xgb.get("win_home")), _f(xgb.get("win_draw")),
                           _f(xgb.get("win_away"))])
    if model_target is None:
        g = _group(base)
        model_target = [g[k] for k in OUTCOMES]

    # 竞彩场：胜平负以竞彩去水盘为锚，模型只保留 λ 决定比分形状。
    # 92 场本地回测：纯模型 Brier 0.5931，竞彩去水 0.4938；模型 prob 头
    # 平均平局 11.1%，实际 18.5%，直接展示会系统性压低平局。
    # 实盘没有竞彩盘口时，胜平负必须显示「无」，不能回退模型冒充盘口；
    # 只有历史回放 replay_xgb 通过 allow_model_had=True 显式允许模型 HAD。
    market = _market_had(jc)
    had_available = market is not None or allow_model_had
    target = market if market else model_target
    matrix = _align_matrix(base, target)

    fav_idx = max(range(3), key=lambda i: target[i])
    away_favorite = fav_idx == 2 and target[2] > 0.40
    injuries, injury_known = _count_injuries(injuries_text)
    lineup_unknown = any(x in str(lineups_text or "")
                         for x in ("未获取到确认首发", "暂无", "未获取",
                                   "预计首发", "非官方确认"))
    diff = _difficulty(target, model_target, market, away_favorite,
                       injuries, injury_known,
                       lineup_unknown, home_stats, away_stats,
                       home_standings, away_standings, context)
    # 难度高只是一半条件；再要求「没有一边倒」才给复式 ——
    # 强热门（如 82% 主胜）哪怕伤停多、难度分高，也不做复式。
    # 2026-12-19 用户口径：复式只留给真正很难的比赛，门槛从 0.70/62%
    # 收紧到 0.90/55%；线上 100 场样本里约 13 场还能出复式。
    use_combo = bool(diff["combo"]) and max(target) < COMBO_MAX_FAV
    diff["favorite"] = round(max(target), 4)
    diff["combo"] = use_combo

    had_opts = [_opt(k, l, target[i])
                for i, (k, l) in enumerate((("home", "主胜"),
                                            ("draw", "平局"),
                                            ("away", "客胜")))]
    if not had_available:
        had_opts = []
    had_combo = (_combo(had_opts, "胜平复式")
                 if (use_combo and had_available) else None)
    if had_combo:
        had_combo["label"] = _had_label(had_combo)

    line, line_src = _hhad_line(xgb, jc)
    hhad_probs = _group(matrix, line)
    market_hhad = _market_hhad(jc)
    hhad_market_weight = 0.0
    # 只有竞彩给了让球线才融合：市场赔率对应的是官方那条线，
    # 模型自己猜线时赔率可能属于另一条线，混了就是拿错盘。
    if market_hhad and line_src == "jc":
        # 市场让球盘已把伤停/首发/积分/欧战等定价进去；模型只保留比分形状。
        # 回测见模块 docstring；没有市场盘时 hhad_market_weight 保持 0。
        w = HHAD_MARKET_WEIGHT
        hhad_probs = {
            k: (1.0 - w) * hhad_probs[k] + w * market_hhad[i]
            for i, k in enumerate(OUTCOMES)
        }
        s = sum(hhad_probs.values())
        if s > 0:
            hhad_probs = {k: v / s for k, v in hhad_probs.items()}
        hhad_market_weight = w
    hhad_opts = [_opt(k, l, hhad_probs[k])
                 for k, l in (("home", "让胜"), ("draw", "让平"), ("away", "让负"))]
    hhad_combo = _combo(hhad_opts, "让球复式") if use_combo else None

    ttg_dist = [0.0] * 8
    for i, row in enumerate(matrix):
        for j, p in enumerate(row):
            ttg_dist[min(i + j, 7)] += p
    ttg_opts = [_opt(str(i), f"{i}球", ttg_dist[i]) for i in range(7)]
    ttg_opts.append(_opt("7+", "7+球", ttg_dist[7]))
    ttg_combo = _combo(ttg_opts, "总进球 2 选") if use_combo else None

    scores = []
    for i, row in enumerate(matrix):
        for j, p in enumerate(row):
            if p > 0:
                scores.append(_opt(f"{i}-{j}", f"{i}-{j}", p))
    scores.sort(key=lambda o: (-o["prob"], o["key"]))
    crs_opts = scores[:2]
    crs_combo = _combo(crs_opts, "波胆 2 选", max_top=0.0)  # 波胆固定 2 选，不受门槛影响

    hafu_opts = _hafu(lh, la, target)
    hafu_combo = _combo(hafu_opts, "半全场 2 选") if use_combo else None

    had_block = {
        "label": "胜平负",
        "options": had_opts,
        "combo": had_combo,
        "available": had_available,
    }
    if not had_available:
        had_block["reason"] = "upstream_had_missing"

    return {
        "difficulty": diff,
        "had": had_block,
        "hhad": {
            "label": "让球胜平负",
            "line": line,
            "line_text": _line_text(line, line_src),
            "line_source": line_src,
            "market_weight": hhad_market_weight,
            "options": hhad_opts,
            "combo": hhad_combo,
        },
        "ttg": {
            "label": "总进球",
            "options": ttg_opts,
            "combo": ttg_combo,
        },
        "crs": {
            "label": "波胆",
            "options": crs_opts,
            "combo": crs_combo,
        },
        "hafu": {
            "label": "半全场",
            "options": hafu_opts,
            "combo": hafu_combo,
        },
        "anchor": "jc" if market else "model",
        "note": (
            "胜平负以竞彩去水盘为锚，比分分布由模型生成；"
            "只给分布和复式覆盖，不判断投注方向。"
            if market else
            ("竞彩盘口不可用，胜平负由本场模型计算；"
             "只给分布和复式覆盖，不判断投注方向。"
             if allow_model_had else
             "胜平负：无。")
        ),
    }
