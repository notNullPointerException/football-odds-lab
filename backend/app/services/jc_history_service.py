# -*- coding: utf-8 -*-
"""竞彩（体彩）历史比赛结果 —— 落库、查询、统计。

【为什么要有这张表】
体彩历史结果只存在于上游 `getUniformMatchResultV1`（回溯到 2014-12），
每次翻「历史分析」都去抓 = 上百次 HTTP、十几分钟，不可用。把 8 万多场
一次性落库后，查询走本地索引，单页 ~10ms。

【数据来源与口径】
- 比赛日期、队名、竞彩赔率(h/d/a)、让球线(goalLine)、比分(sectionsNo999)
  一律按上游原值落库，不做时点校正。
- 赔率是**收盘价**（与 sfc_issue_matches.had_* 的历史行同源）。
- 赛果 result 用竞彩口径：3=主胜 1=平 0=客胜，由比分推导；比分缺失为 NULL。
- 上游的 `winFlag`（H/D/A）存在 win_flag 列，仅作交叉核对，展示用 result。

表由 ensure_table() 幂等创建；存量库升级时调用一次即可，不需要 alembic
（项目约定：predictions / scheduler_* 这类 raw SQL 表都手动建）。
"""
from __future__ import annotations

import json
import re
import threading
import time
from datetime import date, datetime, timedelta

from loguru import logger
from sqlalchemy import bindparam, text

from app.services import jc_eu_store_service, team_search_service
from app.services.jc_play_service import evaluate_plays

# 比分形如 "2:1"；体彩对取消/延期场次会给空或非数字。
# 非数字彩果保留原文（历史页标注延期/取消），但不推导 3/1/0。
_SCORE_RE = re.compile(r"^\s*(\d+)\s*:\s*(\d+)\s*$")

# 体彩官方已经裁定「取消/无效」的文字彩果：票面按退票处理，不会再补赛。
# 其他文字（延期/推迟…）和过去的空比分都可能补赛，同步任务会回头重抓。
CANCEL_SCORE_TEXTS = frozenset({"取消", "无效场次"})
_STATUS_LABELS = {"finished": "已完赛", "postponed": "延期",
                  "cancelled": "取消", "pending": "未完赛",
                  "awaiting_result": "赛果未出"}

# 已开球超过这个时长仍没有官方比分/赛果：用户看到「赛果未出」，
# 不再笼统写「未完赛」。只影响展示，命中统计仍按有没有赛果算。
AWAITING_RESULT_MINUTES = 150

_SIDE_KEYS = ("h", "d", "a")
_SIDE_LABELS = {"h": "主胜", "d": "平局", "a": "客胜"}
_RESULT_OF_SIDE = {"h": "3", "d": "1", "a": "0"}
_SIDE_OF_RESULT = {v: k for k, v in _RESULT_OF_SIDE.items()}

# 真实模型记录的覆盖范围（10 分钟缓存）。只用来展示「哪些场次真的跑过模型」，
# 匹配不上就是没有，不补数、不按赛果反推。
_MODEL_TTL = 600.0
_model_cache = {"at": 0.0, "ids": frozenset(), "first_date": None, "last_date": None,
                "error": False}
_model_lock = threading.Lock()

# 读接口每请求都跑一遍 CREATE TABLE IF NOT EXISTS 是浪费（DDL 要拿元数据锁）。
# 进程内只建一次；表不存在时第一次请求顺手建，之后全跳过。
_ensure_lock = threading.Lock()
_ensured = False


def ensure_once(db) -> None:
    global _ensured
    if _ensured:
        return
    with _ensure_lock:
        if not _ensured:
            ensure_table(db)
            _ensured = True


def ensure_table(db) -> None:
    db.execute(text("""
        CREATE TABLE IF NOT EXISTS jc_history_matches (
          match_id    BIGINT       NOT NULL,
          match_date  DATE         NOT NULL,
          match_num   VARCHAR(16)  DEFAULT NULL,
          league_id   INT          DEFAULT NULL,
          league      VARCHAR(64)  DEFAULT NULL,
          home        VARCHAR(64)  NOT NULL,
          away        VARCHAR(64)  NOT NULL,
          odds_home   DECIMAL(7,3) DEFAULT NULL,
          odds_draw   DECIMAL(7,3) DEFAULT NULL,
          odds_away   DECIMAL(7,3) DEFAULT NULL,
          goal_line   DECIMAL(5,2) DEFAULT NULL,
          score       VARCHAR(16)  DEFAULT NULL,
          half_score  VARCHAR(16)  DEFAULT NULL,
          result      CHAR(1)      DEFAULT NULL,
          win_flag    CHAR(1)      DEFAULT NULL,
          created_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP
                                   ON UPDATE CURRENT_TIMESTAMP,
          PRIMARY KEY (match_id),
          KEY ix_jc_hist_date (match_date),
          KEY ix_jc_hist_league_date (league_id, match_date),
          KEY ix_jc_hist_num (match_date, match_num),
          KEY ix_jc_hist_names (home, away)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """))
    db.commit()


def _clean(s) -> str:
    """体彩对队名做视觉对齐填充（"瑞  士"），空格是排版不是名字。"""
    return re.sub(r"\s+", "", str(s or ""))


def _dec(v):
    s = str(v or "").strip()
    return s or None


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _line(v):
    """goalLine -> 数值。体彩用 "-1"/"+1" 表示主队让球/受让。空/坏值 -> None。"""
    s = str(v or "").strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def devig(h, d, a):
    """竞彩收盘赔率 -> 去水概率 + 返还率。

    与 app/api/jc.py 的 _devig 同一公式（赔率倒数等比归一化）。这是【市场】
    概率，不是模型概率；展示时必须分开标。
    """
    try:
        inv = [1.0 / float(x) for x in (h, d, a)]
    except (TypeError, ValueError, ZeroDivisionError):
        return None, None
    s = sum(inv)
    if not s:
        return None, None
    return [x / s for x in inv], 1.0 / s


def market_block(h, d, a, result):
    """一条历史比赛的竞彩市场解读：收盘赔率、去水概率、热门方向、是否命中。

    result 来自真实赛果（3/1/0）；没有赛果时 hit=None，不当作没中。
    """
    p, payback = devig(h, d, a)
    if not p:
        return None
    odds = {"h": round(float(h), 3), "d": round(float(d), 3), "a": round(float(a), 3)}
    # 与 pick_service 的 CASE 顺序一致：主胜优先，其次平、客。
    fav = min(_SIDE_KEYS, key=lambda k: odds[k])
    hit = None
    if result in _SIDE_OF_RESULT:
        hit = result == _RESULT_OF_SIDE[fav]
    return {
        "odds": odds,
        "prob": {"h": round(p[0], 4), "d": round(p[1], 4), "a": round(p[2], 4)},
        "payback": round(payback, 4),
        "fav": fav,
        "fav_label": _SIDE_LABELS[fav],
        "fav_odds": odds[fav],
        "hit": hit,
    }


def _model_block(d: dict, result, score=None, half_score=None,
                 kickoff_at=None) -> dict:
    """把 predictions 的一行压成历史卡片要用的模型摘要。

    只带概率/λ/最可能比分/LLM 方向这些「预测结论」，不返回 llm_deep_report、
    伤停/首发原文 —— /api/jc/history 是公开只读接口，完整分析在登录后的
    「全部」历史里看。
    """
    probs = {"home": d.get("win_home"), "draw": d.get("win_draw"),
             "away": d.get("win_away")}
    prob_pick = None
    prob_correct = None
    if all(v is not None for v in probs.values()):
        prob_pick = max(probs, key=probs.get)
        side = _SIDE_OF_RESULT.get(result)
        if side:
            prob_correct = prob_pick == {"h": "home", "d": "draw", "a": "away"}[side]

    top3 = d.get("top3_scores")
    if isinstance(top3, str):
        try:
            top3 = json.loads(top3)
        except Exception:
            top3 = []
    over = d.get("over25_prob")
    lam_h, lam_a = d.get("lambda_home"), d.get("lambda_away")
    # 五项玩法：有真实预测就按当时的 plays_json 返回，缺项由前端显示「无」。
    # 不能在历史页用收盘赔率另算一套冒充当时的预测。
    plays = d.get("plays_json")
    if isinstance(plays, str):
        try:
            plays = json.loads(plays)
        except Exception:
            plays = None
    if isinstance(plays, dict):
        plays = {"origin": "real", "source_label": "真实预测", **plays}
        if kickoff_at:
            plays.setdefault("kickoff_at", kickoff_at)
        # 真实预测的 plays_json 本身不带 eval；历史卡要勾选赛前推荐选项，
        # 就在这里用该场赛果补一次（与 T-30 定版/收盘回放同一套判定）。
        if not plays.get("eval"):
            plays["eval"] = evaluate_plays(
                plays, score=score, half_score=half_score,
                actual_result=result)
    else:
        plays = None
    return {
        "fixture_id": d.get("fixture_id"),
        "model_group": d.get("model_group"),
        "plays": plays,
        "prob": probs,
        "prob_pick": prob_pick,
        "prob_correct": prob_correct,
        "over25": {"over": over, "under": 1 - over} if over is not None else None,
        "lambda": {"home": lam_h, "away": lam_a} if lam_h is not None else None,
        "top3": top3 if isinstance(top3, list) else [],
        "handicap": d.get("handicap"),
        # 🔴 win_correct / handicap_correct / score_in_top3 都是 LLM 头的对错，
        #    不是上面 XGB 概率头的。字段名照实标注，别混。
        "llm": {
            "win": d.get("llm_win"),
            "win_pct": d.get("llm_win_pct"),
            "score": d.get("llm_score"),
            "win_correct": d.get("win_correct"),
            "handicap": d.get("llm_handicap"),
            "handicap_num": d.get("llm_handicap_num"),
            "handicap_team": d.get("llm_handicap_team"),
            "handicap_pct": d.get("llm_handicap_pct"),
            "handicap_correct": d.get("handicap_correct"),
            "over_under": d.get("llm_over_under"),
            "ou_line": d.get("llm_ou_line"),
            "ou_type": d.get("llm_ou_type"),
            "ou_pct": d.get("llm_ou_pct"),
            "over25_correct": d.get("over25_correct"),
            "top3_correct": d.get("score_in_top3"),
        },
        "status_short": d.get("status_short"),
        "category": d.get("category"),
    }


def _query_model_rows(db):
    """真实 predictions 行能对上哪些历史场次。

    两条路，宁缺毋滥：
      ① jc_meta.match_num + fixtures.date 同日（竞彩场次，最强键）
      ② teams.name_zh 把中文队名映射回 fixtures 的 home_id/away_id + 同日
    两边都只认库里真实存在的 predictions 行；匹配不是猜测，不做模糊兜底。
    """
    return db.execute(text("""
        SELECT DISTINCT j.match_id AS match_id, j.match_date AS match_date
        FROM jc_history_matches j
        JOIN teams th ON th.name_zh = j.home
        JOIN teams ta ON ta.name_zh = j.away
        JOIN fixtures f ON f.home_id = th.id AND f.away_id = ta.id
                       AND DATE(f.date) = j.match_date
        JOIN predictions p ON p.fixture_id = f.id
        UNION
        SELECT DISTINCT j.match_id, j.match_date
        FROM predictions p
        JOIN fixtures f ON f.id = p.fixture_id
        JOIN jc_history_matches j
          ON j.match_date = DATE(f.date)
         AND JSON_VALID(p.jc_meta)
         AND j.match_num = JSON_UNQUOTE(JSON_EXTRACT(p.jc_meta, '$.match_num'))
    """)).fetchall()


def model_coverage(db, force: bool = False) -> dict:
    """模型记录覆盖范围（默认 10 分钟缓存）。DB 缺表时返回空覆盖，不挡历史页。"""
    now = time.time()
    if not force and now - _model_cache["at"] < _MODEL_TTL:
        return _model_cache
    with _model_lock:
        if not force and time.time() - _model_cache["at"] < _MODEL_TTL:
            return _model_cache
        error = False
        try:
            rows = _query_model_rows(db)
        except Exception:
            # 查询失败 ≠ 没有模型记录。保留 error 标记，前端据此说「读取失败」，
            # 不能把失败展示成「未跑模型」。
            rows, error = [], True
        ids = frozenset(int(r[0]) for r in rows)
        dates = [r[1] for r in rows if r[1] is not None]
        _model_cache.update(
            at=time.time(),
            ids=ids,
            first_date=min(dates).isoformat() if dates else None,
            last_date=max(dates).isoformat() if dates else None,
            error=error,
        )
        return _model_cache


def _page_models(db, match_ids, results: dict | None = None,
                 scores: dict | None = None) -> tuple[dict, bool]:
    """给当前页的历史场次取真实模型记录。返回 ({match_id: model_block}, error)。

    match_num 命中优先于队名命中；同一场若两路指向不同 fixture（理论上不该发生），
    只取优先路，不合并、不平均。查询失败时 error=True，调用方必须区分
    「没有记录」和「读取失败」。
    """
    if not match_ids:
        return {}, False
    results = results or {}
    try:
        cand = db.execute(
            text("""
                SELECT m.match_id, p.fixture_id, 0 AS prio
                FROM jc_history_matches m
                JOIN predictions p
                  ON JSON_VALID(p.jc_meta)
                 AND JSON_UNQUOTE(JSON_EXTRACT(p.jc_meta, '$.match_num')) = m.match_num
                JOIN fixtures f ON f.id = p.fixture_id AND DATE(f.date) = m.match_date
                WHERE m.match_id IN :ids
                UNION ALL
                SELECT m.match_id, p.fixture_id, 1 AS prio
                FROM jc_history_matches m
                JOIN teams th ON th.name_zh = m.home
                JOIN teams ta ON ta.name_zh = m.away
                JOIN fixtures f ON f.home_id = th.id AND f.away_id = ta.id
                               AND DATE(f.date) = m.match_date
                JOIN predictions p ON p.fixture_id = f.id
                WHERE m.match_id IN :ids
            """).bindparams(bindparam("ids", expanding=True)),
            {"ids": list(match_ids)},
        ).mappings().all()
    except Exception:
        return {}, True

    best = {}
    for r in cand:
        mid = int(r["match_id"])
        cur = best.get(mid)
        if (cur is None or int(r["prio"]) < cur["prio"]
                or (int(r["prio"]) == cur["prio"] and int(r["fixture_id"]) < cur["fixture_id"])):
            best[mid] = {"fixture_id": int(r["fixture_id"]), "prio": int(r["prio"])}
    if not best:
        return {}, False

    fids = sorted({v["fixture_id"] for v in best.values()})
    try:
        rows = db.execute(
            text("""
                SELECT p.fixture_id, p.model_group,
                       p.win_home, p.win_draw, p.win_away, p.over25_prob,
                       p.top3_scores, p.lambda_home, p.lambda_away, p.handicap,
                       p.llm_win, p.llm_win_pct, p.llm_score,
                       p.llm_handicap, p.llm_handicap_num, p.llm_handicap_team,
                       p.llm_handicap_pct, p.llm_over_under, p.llm_ou_line,
                       p.llm_ou_type, p.llm_ou_pct,
                       p.win_correct, p.over25_correct, p.handicap_correct,
                       p.score_in_top3, p.plays_json,
                       p.match_date AS pred_match_date, f.date AS fixture_date,
                       f.status_short, f.category
                FROM predictions p
                LEFT JOIN fixtures f ON f.id = p.fixture_id
                WHERE p.fixture_id IN :fids
            """).bindparams(bindparam("fids", expanding=True)),
            {"fids": fids},
        ).mappings().all()
    except Exception:
        return {}, True

    fixture_to_match = {v["fixture_id"]: mid for mid, v in best.items()}
    scores = scores or {}
    details = {}
    for r in rows:
        d = dict(r)
        fid = int(d["fixture_id"])
        mid = fixture_to_match.get(fid)
        if mid is not None:
            score, half_score = scores.get(mid) or (None, None)
            # fixture.date 通常带开球时分；predictions.match_date 是后备。
            # 只有日期（00:00）时 _kickoff_str 返回 None，前端就只写比赛日期。
            kick = _kickoff_str(d.get("fixture_date")) \
                or _kickoff_str(d.get("pred_match_date"))
            details[mid] = _model_block(d, results.get(mid),
                                        score=score, half_score=half_score,
                                        kickoff_at=kick)

    out = {}
    for mid, v in best.items():
        if mid not in details:
            continue
        out[mid] = {
            **details[mid],
            "match_source": "match_num" if v["prio"] == 0 else "team_name",
        }
    return out, False


def _page_frozen(db, rows) -> dict[int, dict]:
    """按页读取 T-30 定版五项卡，键 = (开球日, 场次号)。

    用户口径：历史预测就按比赛截止前 30 分钟落库的那一版；
    查不到就当作没有，不在读接口里拿收盘赔率现算补数。
    """
    if not rows:
        return {}

    def key(d, n):
        return (str(d or ""), str(n or "").strip())

    pairs, params = [], {}
    for i, r in enumerate(rows):
        pairs.append(f"(:d{i}, :n{i})")
        params[f"d{i}"] = r["match_date"]
        params[f"n{i}"] = r["match_num"]
    try:
        snaps = db.execute(text(f"""
            SELECT COALESCE(DATE(kickoff), match_date) AS hist_date,
                   match_date, match_num, plays_json, source, kickoff, cutoff_at
            FROM jc_play_snapshots
            WHERE (COALESCE(DATE(kickoff), match_date), match_num)
                  IN ({", ".join(pairs)})
            ORDER BY id
        """), params).mappings().all()
    except Exception as e:
        logger.warning(f"读取定版五项失败: {type(e).__name__}: {e}")
        return {}

    by_key = {}
    for s in snaps:
        k = key(s["hist_date"], s["match_num"])
        if k in by_key:      # 旧业务日行 + 新开球日行并存时只认第一张定版
            continue
        try:
            plays = json.loads(s["plays_json"])
        except (TypeError, ValueError):
            continue
        if not isinstance(plays, dict) or not plays.get("had"):
            continue
        plays["origin"] = "frozen"
        plays["basis"] = "t30"
        plays.setdefault("source", s["source"])
        plays.setdefault("source_label",
                         "赛前定版" if s["source"] == "model" else "盘口定版")
        # 2026-12-16 之前落库的旧快照没有 cutoff_source；cutoff_at == kickoff
        # 说明当时也是按开球回落，历史卡可以如实标「（开球）」。
        if not plays.get("cutoff_source") and s["cutoff_at"] and s["kickoff"] \
                and s["cutoff_at"] == s["kickoff"]:
            plays["cutoff_source"] = "kickoff"
        # 定版说明要展示比赛时间/本批停售时间；旧快照的 plays_json 没有这两个
        # 字段，用快照行里的业务日和开球补上。
        from app.services.jc_play_snapshot_service import _fill_times
        _fill_times(plays, kickoff=s["kickoff"],
                    business_date=s["match_date"],
                    cutoff_at=s["cutoff_at"])
        by_key[k] = plays

    out = {}
    for r in rows:
        plays = by_key.get(key(r["match_date"], r["match_num"]))
        if not plays:
            continue
        plays = dict(plays)
        plays["eval"] = evaluate_plays(
            plays, score=r["score"], half_score=r["half_score"],
            actual_result=r["result"])
        out[int(r["match_id"])] = plays
    return out


def result_of(score) -> str | None:
    """比分 -> 竞彩赛果 3/1/0。解析不出（空、延期、带 *）返回 None。"""
    m = _SCORE_RE.match(str(score or ""))
    if not m:
        return None
    h, a = int(m.group(1)), int(m.group(2))
    return "3" if h > a else ("1" if h == a else "0")


def _result_from_win_flag(v) -> str | None:
    return {"H": "3", "D": "1", "A": "0"}.get(str(v or "").strip().upper())


def _date_of(v) -> date | None:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v or "")[:10])
    except (TypeError, ValueError):
        return None


def _dt_of(v) -> datetime | None:
    """开球时间 -> datetime；只有日期或解析失败返回 None。"""
    if isinstance(v, datetime):
        return v
    if isinstance(v, date):
        return datetime.combine(v, datetime.min.time())
    s = str(v or "").strip().replace("T", " ")
    if len(s) >= 16:
        try:
            return datetime.strptime(s[:16], "%Y-%m-%d %H:%M")
        except ValueError:
            return None
    return None


# 竞彩场次号的星期前缀（周一…周日）-> Python weekday()。
_WEEKDAY_CN = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4,
               "六": 5, "日": 6, "天": 6}


def business_date_of(match_num, match_date) -> date | None:
    """竞彩场次号 + 开球日 -> 业务日。

    `jc_history_matches.match_date` 是开球日：周三001 可能是周四凌晨开球，
    业务日仍是周三。用场次号里的星期前缀回推，最多往前找两天；
    对不上就返回 None，不硬猜。
    """
    d = _date_of(match_date)
    m = re.search(r"周([一二三四五六日天])", str(match_num or ""))
    if d is None or not m:
        return None
    want = _WEEKDAY_CN[m.group(1)]
    for delta in (0, 1, 2):
        cand = d - timedelta(days=delta)
        if cand.weekday() == want:
            return cand
    return None


def sale_end_of(match_num, match_date) -> str | None:
    """竞彩整批停售时间（业务日周一至周五 22:00，周六/日 23:00）。

    历史赛果上游只给比赛日期、不给停售时间；这个时间由场次号的星期前缀
    + 竞彩官方销售时间推算，不是抓来的。推不出业务日返回 None。
    """
    bd = business_date_of(match_num, match_date)
    if bd is None:
        return None
    hh = 23 if bd.weekday() >= 5 else 22
    return f"{bd.isoformat()} {hh:02d}:00"


def _kickoff_str(v) -> str | None:
    """开球时间 -> 'YYYY-MM-DD HH:MM'；只有日期（00:00 占位）返回 None。"""
    d = None
    if isinstance(v, datetime):
        d = v
    elif v is not None and not isinstance(v, date):
        s = str(v).strip().replace("T", " ")
        if len(s) >= 16:
            try:
                d = datetime.strptime(s[:16], "%Y-%m-%d %H:%M")
            except ValueError:
                d = None
    if d is None or (d.hour == 0 and d.minute == 0):
        return None
    return d.strftime("%Y-%m-%d %H:%M")


def _attach_history_times(plays, match_num, match_date, kickoff=None) -> None:
    """给历史五项卡补比赛日期 / 停售时间 / 开球时间（拿得到才补）。

    - 比赛日期 = 赛果表的 match_date（开球日）；
    - 停售时间 = 场次号星期前缀 + 官方销售时间推算；
    - 开球时间只有快照或 predictions 记录里带时分时才补，没说不编。
    """
    if not isinstance(plays, dict):
        return
    d = _date_of(match_date)
    if d is not None:
        plays.setdefault("match_date", d.isoformat())
    sale = sale_end_of(match_num, d)
    if sale:
        plays.setdefault("sale_end_at", sale)
    bd = business_date_of(match_num, d)
    if bd is not None:
        plays.setdefault("business_date", bd.isoformat())
    kick = _kickoff_str(kickoff)
    if kick:
        plays.setdefault("kickoff_at", kick)


def status_of(score, result=None, match_date=None, kickoff_at=None,
              now=None) -> str:
    """竞彩场次状态：finished / awaiting_result / postponed / cancelled / pending。

    判定只看落库字段，不额外抓上游：
      · 有 3/1/0 或合法比分 -> finished
      · 官方文字彩果「取消/无效场次」 -> cancelled（退票，不会补赛）
      · 其他文字彩果 -> postponed（如「延期」，补赛后上游给回比分）
      · 已开球 ≥AWAITING_RESULT_MINUTES 仍无比分 -> awaiting_result（赛果未出）
      · 过去日期仍无比分 -> postponed（多为延期或抓取延迟，同步任务会回头补）
      · 今天/未来仍无比分 -> pending（未完赛）

    kickoff_at 只有从 T-30 定版/真实预测里拿得到时才传；拿不到就保持旧的
    日期口径，不硬猜开球时间。awaiting_result 只改变展示，不参与命中统计；
    补赛/晚到的官方赛果同步回来后，score/result 被 upsert 覆盖，状态自然
    变回 finished。
    """
    s = str(score or "").strip()
    if result in _SIDE_OF_RESULT or _SCORE_RE.match(s):
        return "finished"
    if s:
        return "cancelled" if s in CANCEL_SCORE_TEXTS else "postponed"
    current = now or datetime.now()
    kickoff = _dt_of(kickoff_at)
    if kickoff is not None and current >= kickoff + timedelta(
            minutes=AWAITING_RESULT_MINUTES):
        return "awaiting_result"
    d = _date_of(match_date)
    if d is not None and d < current.date():
        return "postponed"
    return "pending"


def normalize(raw: dict) -> dict | None:
    """把缓存行或上游 matchResult 行统一成 jc_history_matches 的列。

    两种输入：
      · tools/jc_history_cache.json：id/d/h/a/oh/od/oa/line/num/sc
      · 上游 API 原始行：matchId/matchDate/home.../sectionsNo999/leagueName...
    """
    if "matchId" in raw or "allHomeTeam" in raw:
        score = _dec(raw.get("sectionsNo999"))
        return {
            "match_id": _int(raw.get("matchId")),
            "match_date": (str(raw.get("matchDate") or "").strip() or None),
            "match_num": _clean(raw.get("matchNumStr")) or None,
            "league_id": _int(raw.get("leagueId")),
            "league": _clean(raw.get("leagueNameAbbr") or raw.get("leagueName")) or None,
            "home": _clean(raw.get("allHomeTeam")),
            "away": _clean(raw.get("allAwayTeam")),
            "odds_home": _dec(raw.get("h")),
            "odds_draw": _dec(raw.get("d")),
            "odds_away": _dec(raw.get("a")),
            "goal_line": _line(raw.get("goalLine")),
            "score": score,
            "half_score": _dec(raw.get("sectionsNo1")),
            "result": result_of(score) or _result_from_win_flag(raw.get("winFlag")),
            "win_flag": (str(raw.get("winFlag") or "").strip().upper() or None),
        }
    score = _dec(raw.get("sc"))
    return {
        "match_id": _int(raw.get("id")),
        "match_date": (str(raw.get("d") or "").strip() or None),
        "match_num": _clean(raw.get("num")) or None,
        "league_id": None,
        "league": None,
        "home": _clean(raw.get("h")),
        "away": _clean(raw.get("a")),
        "odds_home": _dec(raw.get("oh")),
        "odds_draw": _dec(raw.get("od")),
        "odds_away": _dec(raw.get("oa")),
        "goal_line": _line(raw.get("line")),
        "score": score,
        "half_score": None,
        "result": result_of(score),
        "win_flag": None,
    }


_COLS = ("match_id", "match_date", "match_num", "league_id", "league", "home", "away",
         "odds_home", "odds_draw", "odds_away", "goal_line", "score", "half_score",
         "result", "win_flag")

# 🔴 用 COALESCE(new.x, 旧值)：缓存导入没有联赛，补联赛的重抓会带全字段。
#    两条路可以任意顺序重跑，都不会把已有信息清成 NULL。
_UPSERT = f"""
INSERT INTO jc_history_matches ({", ".join(_COLS)})
VALUES ({", ".join(":" + c for c in _COLS)}) AS new
ON DUPLICATE KEY UPDATE
  match_date = new.match_date,
  match_num  = COALESCE(new.match_num, jc_history_matches.match_num),
  league_id  = COALESCE(new.league_id, jc_history_matches.league_id),
  league     = COALESCE(new.league, jc_history_matches.league),
  home       = new.home,
  away       = new.away,
  odds_home  = COALESCE(new.odds_home, jc_history_matches.odds_home),
  odds_draw  = COALESCE(new.odds_draw, jc_history_matches.odds_draw),
  odds_away  = COALESCE(new.odds_away, jc_history_matches.odds_away),
  goal_line  = COALESCE(new.goal_line, jc_history_matches.goal_line),
  score      = COALESCE(new.score, jc_history_matches.score),
  half_score = COALESCE(new.half_score, jc_history_matches.half_score),
  result     = COALESCE(new.result, jc_history_matches.result),
  win_flag   = COALESCE(new.win_flag, jc_history_matches.win_flag)
"""


def upsert_rows(db, rows: list, batch: int = 1000) -> int:
    """批量写入/更新。返回写进行数（含更新）。调用方负责 commit。"""
    n = 0
    buf = []
    for raw in rows:
        r = normalize(raw)
        # 上游偶尔给 0 / 空日期；这种行无法按日期查，直接丢，别让一条脏数据炸整批
        if not r or not r["match_id"] or not r["match_date"] or not r["home"] or not r["away"]:
            continue
        buf.append(r)
        if len(buf) >= batch:
            db.execute(text(_UPSERT), buf)
            n += len(buf)
            buf = []
    if buf:
        db.execute(text(_UPSERT), buf)
        n += len(buf)
    return n


def _where(start, end, league, q, settled=False, model_ids=None,
           q_fragments=None, q_exact=False) -> tuple[str, dict]:
    cond, params = [], {}
    if start:
        cond.append("match_date >= :start")
        params["start"] = start
    if end:
        cond.append("match_date <= :end")
        params["end"] = end
    if league:
        cond.append("league = :league")
        params["league"] = league
    if q:
        # 短名/英文先由 team_search_service 扩成全称；命中人工别名时原词不再参与，
        # 避免「曼联」把「安曼联」这类无关球队一起带出来。
        frags = list(dict.fromkeys(x for x in (q_fragments or []) if x))
        if q_exact and frags:
            terms = [(t, False) for t in frags]
        else:
            terms = [(q, True)] + [(t, False) for t in frags if t != q]
        parts = []
        for i, (term, with_num) in enumerate(terms):
            key = f"q{i}"
            params[key] = f"%{term}%"
            fields = ["home", "away", "league"] + (["match_num"] if with_num else [])
            parts.append("(" + " OR ".join(f"{f} LIKE :{key}" for f in fields) + ")")
        cond.append("(" + " OR ".join(parts) + ")")
    if settled:
        cond.append("result IS NOT NULL")
    if model_ids is not None:
        # model_ids 全部来自本地库的整数主键，不是用户输入；空集合表示没有一场有模型。
        ids = sorted(int(x) for x in model_ids)
        if ids:
            cond.append("match_id IN (" + ",".join(str(x) for x in ids) + ")")
        else:
            cond.append("1 = 0")
    return (" WHERE " + " AND ".join(cond)) if cond else "", params


def day_summary(db=None, day: str | None = None) -> dict | None:
    """竞彩一个比赛日的回顾数据（默认最近一个有赛果的日期）。

    完全读取 jc_history_matches 里的收盘赔率 + 赛果，不依赖历史回放是否跑过：
    history_daily / history_retry 会先把最近几天的赛果同步落库，页面随时能统计。
    没有赛果的场次不计入命中率，也不把「待定」混进「未中」。
    """
    from app.db.session import SessionLocal

    own = db is None
    if own:
        db = SessionLocal()
    try:
        ensure_once(db)
        # ORDER BY ... LIMIT 1 走 ix_jc_hist_date 反向扫描，找到最近一个有赛果的
        # 日期就停；MAX() 带 result 条件会退化成全表扫描。
        latest = db.execute(text("""
            SELECT match_date FROM jc_history_matches
            WHERE result IN ('3', '1', '0')
            ORDER BY match_date DESC
            LIMIT 1
        """)).scalar()
        target = day or latest
        if not target:
            return None

        rows = db.execute(text("""
            SELECT match_num, league, home, away, score,
                   odds_home, odds_draw, odds_away, result
            FROM jc_history_matches
            WHERE match_date = :day
            ORDER BY match_id
        """), {"day": target}).mappings().all()

        total = len(rows)
        settled = predicted = hits = misses = 0
        postponed = pending = 0
        conf_sum = 0.0
        expected_misses = 0.0   # Σ(1 - 收盘热门概率) = 按收盘赔率「预期会冷」的场次数
        by_side = {k: {"n": 0, "hits": 0} for k in _SIDE_KEYS}
        result_dist = {"home": 0, "draw": 0, "away": 0}
        miss_list = []

        for r in rows:
            result = r["result"]
            status = status_of(r["score"], result, target)
            if status in ("postponed", "cancelled"):
                postponed += 1
                continue
            if status != "finished" or result not in _SIDE_OF_RESULT:
                pending += 1
                continue
            settled += 1
            result_dist[{"h": "home", "d": "draw", "a": "away"}[
                _SIDE_OF_RESULT[result]]] += 1
            market = market_block(r["odds_home"], r["odds_draw"], r["odds_away"], result)
            if not market:
                continue
            predicted += 1
            fav_prob = max(market["prob"].values())
            conf_sum += fav_prob
            expected_misses += 1.0 - fav_prob
            side = market["fav"]
            by_side[side]["n"] += 1
            if market["hit"] is True:
                hits += 1
                by_side[side]["hits"] += 1
            else:
                misses += 1
                actual = _SIDE_OF_RESULT[result]
                # 未中复盘只陈述收盘赔率已经有的事实：热门项概率 vs 实际赛果概率。
                # 不编造伤停/红牌等未落库的原因，也不按赛果反推「本该预测什么」。
                miss_list.append({
                    "num": r["match_num"],
                    "league": r["league"],
                    "home": r["home"],
                    "away": r["away"],
                    "score": r["score"],
                    "result": result,
                    "fav": side,
                    "fav_prob": round(fav_prob, 4),
                    "fav_odds": market["fav_odds"],
                    "actual": actual,
                    "actual_prob": market["prob"][actual],
                    "actual_odds": market["odds"][actual],
                })

        for item in by_side.values():
            item["rate"] = round(item["hits"] / item["n"], 4) if item["n"] else None
        # 冷门幅度大的排前面：实际赛果的收盘概率越低，越出乎市场预料。
        miss_list.sort(key=lambda x: x["actual_prob"])

        latest_str = latest.isoformat() if isinstance(latest, (date, datetime)) else str(latest or "")
        target_str = target.isoformat() if isinstance(target, (date, datetime)) else str(target)
        return {
            "date": target_str,
            "latest": bool(latest_str) and target_str == latest_str[:10],
            "total": total,
            "settled": settled,
            "postponed": postponed,
            "pending": pending,
            "predicted": predicted,
            "hits": hits,
            "misses": misses,
            "hit_rate": round(hits / predicted, 4) if predicted else None,
            "avg_confidence": round(conf_sum / predicted, 4) if predicted else None,
            "expected_misses": round(expected_misses, 2) if predicted else None,
            "by_side": by_side,
            "result_dist": result_dist,
            "miss_list": miss_list,
        }
    finally:
        if own:
            db.close()


def list_matches(page: int = 1, page_size: int = 20, start: str | None = None,
                 end: str | None = None, league: str | None = None,
                 q: str | None = None, settled: bool = False,
                 model_only: bool = False) -> dict:
    """分页读历史比赛，附当前筛选条件下的汇总统计。

    两个查询都走 idx_jc_hist_date / idx_jc_hist_league_date：
    COUNT(*) 与统计只在筛选范围内聚合；列表默认 `match_date DESC`，同一天内
    五大联赛按 西甲→英超→德甲→法甲→意甲 排前，其余联赛保持 match_id 倒序。

    每行额外带：
      · market = 真实收盘赔率去水后的【市场】概率/热门/命中（不是模型）
      · model  = 库里真实存在的 predictions 记录，匹配不上为 null（不补数）
      · frozen = 比赛截止前 30 分钟落库的 T-30 定版五项，没有为 null
    """
    from app.db.session import SessionLocal

    page = max(1, int(page or 1))
    page_size = min(100, max(1, int(page_size or 20)))

    db = SessionLocal()
    try:
        ensure_once(db)
        coverage = model_coverage(db)
        q_frags, q_exact = team_search_service.expand(
            db, q, "jc_history_matches") if q else ([], False)
        where, params = _where(start, end, league, q, settled,
                               coverage["ids"] if model_only else None,
                               q_fragments=q_frags, q_exact=q_exact)
        total = db.execute(
            text(f"SELECT COUNT(*) FROM jc_history_matches{where}"), params).scalar() or 0

        # 统计只算有赛果的行；赔率缺失的行不参与平均赔率（本接口不输出赔率均值）
        agg = db.execute(text(f"""
            SELECT COUNT(*) AS settled,
                   SUM(result = '3') AS home_win,
                   SUM(result = '1') AS draw,
                   SUM(result = '0') AS away_win,
                   SUM(CASE
                         WHEN LEAST(odds_home, odds_draw, odds_away) = odds_home
                              AND result = '3' THEN 1
                         WHEN LEAST(odds_home, odds_draw, odds_away) = odds_draw
                              AND result = '1' THEN 1
                         WHEN LEAST(odds_home, odds_draw, odds_away) = odds_away
                              AND result = '0' THEN 1
                         ELSE 0 END) AS market_fav_hits,
                   -- 热门命中率的分母只能算有赛果的场次；延期/未完赛不能稀释它。
                   SUM(CASE WHEN result IN ('3', '1', '0')
                                 AND odds_home IS NOT NULL AND odds_draw IS NOT NULL
                                 AND odds_away IS NOT NULL
                            THEN 1 ELSE 0 END) AS market_fav_n,
                   AVG(CASE WHEN score REGEXP '^[0-9]+:[0-9]+$' THEN
                       CAST(SUBSTRING_INDEX(score, ':', 1) AS UNSIGNED)
                       + CAST(SUBSTRING_INDEX(score, ':', -1) AS UNSIGNED)
                   END) AS avg_goals,
                   AVG(CASE WHEN score REGEXP '^[0-9]+:[0-9]+$' THEN
                       CASE WHEN CAST(SUBSTRING_INDEX(score, ':', 1) AS UNSIGNED)
                                 + CAST(SUBSTRING_INDEX(score, ':', -1) AS UNSIGNED) > 2
                            THEN 1 ELSE 0 END
                   END) AS over25
            FROM jc_history_matches{where}
              {"AND" if where else "WHERE"} result IS NOT NULL
        """), params).mappings().first() or {}

        # 延期/取消不在「有赛果」聚合里；单独汇总给页面标注，不计入命中率。
        # 过去的空比分算延期（同步任务会回头补），今天/未来空比分算未完赛。
        status_agg = db.execute(text(f"""
            SELECT
              SUM(CASE WHEN result IS NULL AND (
                    (score IS NOT NULL AND TRIM(score) <> ''
                     AND score NOT REGEXP '^[0-9]+:[0-9]+$')
                    OR (match_date < CURDATE()
                        AND (score IS NULL OR TRIM(score) = ''))
                  ) THEN 1 ELSE 0 END) AS postponed,
              SUM(CASE WHEN result IS NULL AND match_date >= CURDATE()
                        AND (score IS NULL OR TRIM(score) = '')
                       THEN 1 ELSE 0 END) AS pending
            FROM jc_history_matches{where}
        """), params).mappings().first() or {}

        offset = (page - 1) * page_size
        # 同一天内五大联赛按固定顺序排在前面（用户 2026-12-10 指定）：
        # 西甲、英超、德甲、法甲、意甲；其余联赛保持原来的 match_id 倒序。
        # 先按日期再按联赛，保证跨页时同一天不会被拆成两种顺序。
        rows = db.execute(text(f"""
            SELECT match_id, match_date, match_num, league, home, away,
                   odds_home, odds_draw, odds_away, goal_line,
                   score, half_score, result
            FROM jc_history_matches{where}
            ORDER BY match_date DESC,
                     CASE league
                       WHEN '西甲' THEN 0
                       WHEN '英超' THEN 1
                       WHEN '德甲' THEN 2
                       WHEN '法甲' THEN 3
                       WHEN '意甲' THEN 4
                       ELSE 5
                     END,
                     match_id DESC
            LIMIT :limit OFFSET :offset
        """), {**params, "limit": page_size, "offset": offset}).mappings().all()

        settled = int(agg.get("settled") or 0)
        home_win, draw, away_win = (int(agg.get(k) or 0) for k in
                                    ("home_win", "draw", "away_win"))
        fav_n = int(agg.get("market_fav_n") or 0)
        fav_hits = int(agg.get("market_fav_hits") or 0)
        summary = {
            "matches": total,
            "settled": settled,
            # 延期/取消 = 官方没给正常赛果；未完赛 = 今天/未来还没踢。
            # 两者都不进胜平负百分比和热门命中率的分母。
            "postponed": int(status_agg.get("postponed") or 0),
            "pending": int(status_agg.get("pending") or 0),
            "home_win": home_win,
            "draw": draw,
            "away_win": away_win,
            "home_pct": round(home_win / settled, 4) if settled else None,
            "draw_pct": round(draw / settled, 4) if settled else None,
            "away_pct": round(away_win / settled, 4) if settled else None,
            "avg_goals": round(float(agg["avg_goals"]), 3) if agg.get("avg_goals") is not None else None,
            "over25_pct": round(float(agg["over25"]), 4) if agg.get("over25") is not None else None,
            # 市场热门（收盘最低赔率那一路）按真实赛果统计的命中率。
            "market_fav_n": fav_n,
            "market_fav_hits": fav_hits,
            "market_fav_pct": round(fav_hits / fav_n, 4) if fav_n else None,
        }

        results = {int(r["match_id"]): r["result"] for r in rows}
        scores = {int(r["match_id"]): (r["score"], r["half_score"]) for r in rows}
        models, model_error = _page_models(db, list(results.keys()), results, scores)
        frozen = _page_frozen(db, rows)
        # 赛前实时抓到的欧赔存档；没有存档就是 None，前端显示「–」，
        # 不拿竞彩收盘赔率冒充，也不按赛果反推。
        eu_map = jc_eu_store_service.page_map(db, rows)

        data = []
        for r in rows:
            mid = int(r["match_id"])
            model = models.get(mid)
            frozen_plays = frozen.get(mid)
            # 开球时间优先取 T-30 定版，其次真实预测卡；两处都没有就保持
            # 旧的日期口径（过去空比分=延期，今天/未来=未完赛）。
            kickoff = ((frozen_plays or {}).get("kickoff_at")
                       or (((model or {}).get("plays") or {}).get("kickoff_at")))
            status = status_of(r["score"], r["result"], r["match_date"],
                               kickoff_at=kickoff)
            # 真实预测卡也展示比赛日期 + 推算的停售时间；开球时间在
            # _page_models 里能从 fixture/predictions 拿到时才带。
            if model and model.get("plays"):
                _attach_history_times(model["plays"], r["match_num"],
                                      r["match_date"])
            data.append({
                "match_id": r["match_id"],
                "date": r["match_date"].isoformat() if isinstance(r["match_date"], (date, datetime)) else str(r["match_date"]),
                "num": r["match_num"],
                "league": r["league"],
                "home": r["home"],
                "away": r["away"],
                "odds": {"h": float(r["odds_home"]) if r["odds_home"] is not None else None,
                         "d": float(r["odds_draw"]) if r["odds_draw"] is not None else None,
                         "a": float(r["odds_away"]) if r["odds_away"] is not None else None},
                "line": float(r["goal_line"]) if r["goal_line"] is not None else None,
                "score": r["score"],
                "half_score": r["half_score"],
                "result": r["result"],
                # 延期/取消/未完赛的场次不判命中；status 是页面唯一的状态口径，
                # 不要靠 score 原文猜。postponed 同时覆盖官方「取消/无效场次」。
                "status": status,
                "status_label": _STATUS_LABELS[status],
                "postponed": status in ("postponed", "cancelled"),
                "market": market_block(r["odds_home"], r["odds_draw"], r["odds_away"],
                                       r["result"]),
                # 欧赔存档（500 平均欧赔，赛前最后一次抓到的值）；没有为 None。
                "eu": eu_map.get(mid),
                "model": model,
                # 赛前 T-30 定版五项；有就优先于真实预测/收盘回放展示。
                "frozen": frozen_plays,
            })
        return {"page": page, "page_size": page_size, "total": total,
                "summary": summary, "data": data,
                "model_coverage": {
                    "total": len(coverage["ids"]),
                    "first_date": coverage["first_date"],
                    "last_date": coverage["last_date"],
                    "page_matched": len(models),
                    "error": bool(coverage.get("error") or model_error),
                }}
    finally:
        db.close()


def meta() -> dict:
    """数据覆盖范围 + 联赛清单（给前端筛选下拉）。"""
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        ensure_once(db)
        row = db.execute(text("""
            SELECT COUNT(*) AS n, MIN(match_date) AS lo, MAX(match_date) AS hi
            FROM jc_history_matches
        """)).mappings().first()
        leagues = db.execute(text("""
            SELECT league, COUNT(*) AS n
            FROM jc_history_matches
            WHERE league IS NOT NULL AND league <> ''
            GROUP BY league
            ORDER BY n DESC, league
        """)).mappings().all()
        return {
            "total": int(row["n"] or 0),
            "first_date": row["lo"].isoformat() if row["lo"] else None,
            "last_date": row["hi"].isoformat() if row["hi"] else None,
            "leagues": [{"league": r["league"], "count": int(r["n"])} for r in leagues],
        }
    finally:
        db.close()
