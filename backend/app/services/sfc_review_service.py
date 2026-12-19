# -*- coding: utf-8 -*-
"""胜负14场：上一期复盘（收盘赔率口径）+ 本期复式（按钮预测口径）。

设计口径（2026-12-08 用户确认，后续两次修正）：
  · 复盘看【最近已开奖】那一期，不是还在售的当前期。
  · 胜负14 必须有复式；不限制复式场数，限制【价格区间】：¥128 ~ ¥512。
    目标始终瞄准 14/14：在 ¥512 上限内把预计命中堆到最高（同命中取更便宜）。
  · 本期复式【不再是独立赔率票】，而是“预测14”按钮跑出来的
    predictions 组合成的票；不限制复式场数，按每场难度动态选 k∈{1,2,3}。
  · 2026-12-08 用户最终定稿：**只有 admin 能跑本期 14 场分析**；
    公共结果在【实际投注截止前 1 小时】自动生成（截止 21/22/23 点不固定），
    所有会员看到同一份；游客/非会员看不到详情。
  · 时效规则（用户追加）：「截止投注前官网覆盖 admin」——准备窗口强制重跑
    14 场，用最新赔率/伤停覆盖 admin 提前几小时的旧结果；「到了截止时间后
    admin 覆盖官网」——auto 停售即停，admin 可用收盘赔率重跑并覆盖最终版。
    公共结果落 `sfc_publications`（一期限一行），GET 只读，不按用户现算。
  · 复盘必须基于真实赛后事实（事件/首发/统计/球员评分）；事实不够就写“数据不足”，
    禁止编造伤停、红牌、战术。DeepSeek 只负责把事实写成大白话，不能联网。

两条概率路径彻底分开：
  · 复盘 load_closing_odds：had_*（体彩收盘）→ mkt_* → Pinnacle 全 14 场；
    永远不优先 prob_*，否则模型概率会悄悄冒充收盘赔率。
  · 本期 load_prediction_probs：只读按钮写下的 predictions（prob 头，自检不过用 λ），
    最多允许 1 场没有预测时用赛事盘 had_* 补位；≥2 场缺就不出票。
"""
from __future__ import annotations

import json
import math
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from typing import Any

import httpx
from loguru import logger
from sqlalchemy import text

from app.core.config import settings
from app.db.session import SessionLocal

# ── 常量 ────────────────────────────────────────────────────────────────
SYM = ("3", "1", "0")                    # 主胜 / 平 / 客胜
LABEL = {"3": "主胜", "1": "平", "0": "客胜"}

BUDGET_MIN = 128                         # 元
BUDGET_MAX = 512                         # 元
NOTE_PRICE = 2                           # 单注 2 元
MAX_NOTES = BUDGET_MAX // NOTE_PRICE     # 256 注
TARGET_HITS = 14.0                       # 目标永远是 14/14（梦想），预算内尽量堆覆盖
PUBLISH_LEAD = timedelta(hours=1)        # 公共结果 = 停售前 1 小时公布
PREPARE_LEAD = timedelta(minutes=10)     # 提前 10 分钟预生成，保证到点能看见

# 复盘类型
TYPE_MISS = "miss"
TYPE_SAVED = "saved"
TYPE_OK = "ok"
TYPE_GAP = "data_gap"
# 官方彩果为取消/延期（*）：票面不判对错，但必须占一行，
# 否则 review 永远凑不齐 14 行，会被定时任务反复重生成。
TYPE_POSTPONED = "postponed"

# 事实标签（确定性）
FACT_TAGS = {
    "red_card": "红牌",
    "penalty": "点球",
    "own_goal": "乌龙球",
    "late_goal": "末段进球",
    "draw_missed": "平局没兜住",
    "favorite_lost": "热门翻车",
    "data_gap": "数据不足",
}
# LLM 可选标签 —— 只允许这些，防止模型自由发挥
LLM_TAGS = {
    "tactical": "战术",
    "finishing": "把握机会",
    "possession": "控球",
    "individual_error": "个人失误",
    "keeper_error": "门将失误",
    "set_piece": "定位球",
    "lineup": "首发/轮换",
    "referee": "判罚",
    "motivation": "战意",
    "market_close": "临场盘口",
}
ALL_TAGS = {**FACT_TAGS, **LLM_TAGS}

# ── 建表 ────────────────────────────────────────────────────────────────
_DDL = [
    """
    CREATE TABLE IF NOT EXISTS sfc_tickets (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        issue VARCHAR(16) NOT NULL,
        kind VARCHAR(16) NOT NULL COMMENT 'review=上一期复盘票, current=本期推荐票, backtest=历史回测票',
        budget_min INT NOT NULL DEFAULT 128,
        budget_max INT NOT NULL DEFAULT 512,
        notes INT NOT NULL DEFAULT 0 COMMENT '注数',
        cost INT NOT NULL DEFAULT 0 COMMENT '金额(元)',
        face VARCHAR(64) NOT NULL DEFAULT '' COMMENT '14 段选号，如 3/31/...',
        n_double INT NOT NULL DEFAULT 0,
        n_triple INT NOT NULL DEFAULT 0,
        n_single INT NOT NULL DEFAULT 0,
        expected_hits DECIMAL(5,2) NULL COMMENT '预计命中场数',
        actual_hits INT NULL COMMENT '实际命中场数(仅已开奖)',
        prize_level VARCHAR(64) NULL,
        prize_amount DECIMAL(14,2) NULL,
        odds_src VARCHAR(24) NULL,
        odds_coverage INT NOT NULL DEFAULT 0,
        status VARCHAR(16) NOT NULL DEFAULT 'ready' COMMENT 'ready/missing/error',
        error VARCHAR(255) NULL,
        payload_json LONGTEXT NULL,
        generated_at DATETIME NULL,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        UNIQUE KEY uq_sfc_tickets_issue_kind (issue, kind),
        KEY ix_sfc_tickets_generated (generated_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='胜负14复式票面/回算'
    """,
    """
    CREATE TABLE IF NOT EXISTS sfc_match_reviews (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        issue VARCHAR(16) NOT NULL,
        match_no INT NOT NULL,
        fixture_id BIGINT NULL,
        home VARCHAR(64) NULL,
        away VARCHAR(64) NULL,
        actual_result CHAR(1) NULL,
        actual_score VARCHAR(16) NULL,
        top_pick CHAR(1) NULL,
        ticket_selection VARCHAR(8) NULL,
        review_type VARCHAR(16) NOT NULL,
        summary TEXT NULL,
        facts_json LONGTEXT NULL,
        llm_model VARCHAR(64) NULL,
        prompt_version VARCHAR(16) NULL,
        generated_at DATETIME NULL,
        UNIQUE KEY uq_sfc_match_reviews_issue_no (issue, match_no),
        KEY ix_sfc_match_reviews_type (review_type)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='胜负14逐场复盘'
    """,
    """
    CREATE TABLE IF NOT EXISTS sfc_review_tags (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        issue VARCHAR(16) NOT NULL,
        match_no INT NOT NULL,
        tag VARCHAR(32) NOT NULL,
        source VARCHAR(8) NOT NULL COMMENT 'fact/llm',
        UNIQUE KEY uq_sfc_review_tags (issue, match_no, tag, source),
        KEY ix_sfc_review_tags_issue (issue)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='胜负14复盘错因标签'
    """,
    """
    CREATE TABLE IF NOT EXISTS sfc_publications (
        issue VARCHAR(16) NOT NULL PRIMARY KEY,
        status VARCHAR(16) NOT NULL DEFAULT 'ready' COMMENT 'ready/error',
        source VARCHAR(16) NULL COMMENT 'auto/admin',
        version INT NOT NULL DEFAULT 0 COMMENT '管理员/自动发布版本，每次覆盖 +1',
        publish_at DATETIME NULL COMMENT '对外可见时间=停售前1小时',
        published_at DATETIME NULL COMMENT '实际生成时间',
        error VARCHAR(255) NULL,
        payload_json LONGTEXT NULL,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='胜负14本期公共结果（所有会员共享）'
    """,
]

_ENSURE_LOCK = threading.Lock()
_ENSURED = False
_RUN_LOCK = threading.Lock()
_PUBLISH_LOCK = threading.Lock()
_RUNNING: dict[str, Any] = {"issue": None, "started_at": None}

PROMPT_VERSION = "sfc-review-v1"


def _ensure_columns(db):
    """补列/放宽长度。CREATE TABLE IF NOT EXISTS 不会改已存在的表。"""
    row = db.execute(text("""
        SELECT CHARACTER_MAXIMUM_LENGTH FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'sfc_tickets'
          AND COLUMN_NAME = 'face'
    """)).first()
    if row and (row[0] or 0) < 64:
        db.execute(text("ALTER TABLE sfc_tickets MODIFY face VARCHAR(64) "
                        "NOT NULL DEFAULT '' COMMENT '14 段选号，如 3/31/...'"))


def ensure_tables():
    """幂等建表；沿用 sfc_archive_service 的 raw DDL 写法，不引入 Alembic。"""
    global _ENSURED
    db = SessionLocal()
    try:
        for ddl in _DDL:
            db.execute(text(ddl))
        _ensure_columns(db)
        db.commit()
        _ENSURED = True
    finally:
        db.close()


def _ensure_once():
    if _ENSURED:
        return
    with _ENSURE_LOCK:
        if _ENSURED:
            return
        ensure_tables()


# ── 小工具 ──────────────────────────────────────────────────────────────
def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None


def _iso(v) -> str | None:
    if not v:
        return None
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    return str(v)


def _dt(v) -> datetime | None:
    """DB/上游时间统一成 datetime；解析不了返回 None，不拿 now 冒充。"""
    if not v:
        return None
    if isinstance(v, datetime):
        return v
    s = str(v).strip()
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def sale_end_for(meta: dict | None) -> datetime | None:
    return _dt((meta or {}).get("sale_end"))


def publish_at_for(meta: dict | None) -> datetime | None:
    """公共结果对外可见时间 = 停售前 1 小时。没有停售时间就不猜。"""
    sale_end = sale_end_for(meta)
    return sale_end - PUBLISH_LEAD if sale_end else None


def _jsonable(v):
    """Decimal/datetime 转原生类型，避免 json.dumps 炸掉。"""
    if isinstance(v, dict):
        return {str(k): _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    if isinstance(v, datetime):
        return _iso(v)
    if hasattr(v, "as_tuple"):          # Decimal
        return float(v)
    return v


def _devig(odds: tuple[float, float, float]) -> list[float] | None:
    """等比去水（和方法选择无关，这里只做把 1/赔率 归一到 1）。"""
    if any(o is None or o <= 1.0 for o in odds):
        return None
    inv = [1.0 / o for o in odds]
    s = sum(inv)
    if s <= 0:
        return None
    return [x / s for x in inv]


def _top_index(q: list[float]) -> int:
    """完全打平时按 3/1/0 的固定顺序取靠前项，保证结果可复现。"""
    return max(range(3), key=lambda i: (q[i], -i))


def _sel_label(sel: list[str]) -> str:
    return "/".join(LABEL[s] for s in sel) if sel else "-"


def _tag_label(tag: str) -> str:
    return ALL_TAGS.get(tag, tag)


# ── 期号/数据读取 ───────────────────────────────────────────────────────
def _issue_meta(db, issue: str) -> dict | None:
    row = db.execute(text("""
        SELECT issue, sale_begin, sale_end, draw_time, first_kickoff, last_kickoff,
               lottery_draw_result, lottery_prize_json, total_sale_amount
        FROM sfc_issues WHERE issue = :i
    """), {"i": issue}).mappings().first()
    return dict(row) if row else None


def latest_drawn_issue() -> str | None:
    _ensure_once()
    with SessionLocal() as db:
        r = db.execute(text("""
            SELECT issue FROM sfc_issues
            WHERE COALESCE(lottery_draw_result, '') <> ''
            ORDER BY COALESCE(sale_end, created_at) DESC, issue DESC
            LIMIT 1
        """)).scalar()
        return str(r) if r else None


def latest_current_issue() -> str | None:
    """在售/未开奖的最近一期。只认 sale_end 在未来或最近的未开奖期。"""
    _ensure_once()
    with SessionLocal() as db:
        r = db.execute(text("""
            SELECT issue FROM sfc_issues
            WHERE COALESCE(lottery_draw_result, '') = ''
              AND sale_end IS NOT NULL
            ORDER BY sale_end DESC, issue DESC
            LIMIT 1
        """)).scalar()
        return str(r) if r else None


def get_issue_meta(issue: str) -> dict | None:
    """给自动发布任务/API 读停售时间用；返回 dict 或 None。"""
    _ensure_once()
    with SessionLocal() as db:
        return _issue_meta(db, issue)


def current_sfc_fixture_state(fixture_id: int) -> dict:
    """这个 fixture 属于哪一期胜负14，以及是不是【当前未开奖期】。

    `is_current` 只对当前期成立，用来决定“仅 admin 可跑”的限制；
    `is_sfc` 覆盖所有已存档期 —— 历史期补预测（26185 第 9/10 场）需要它
    放行本机工具，但公网用户不能凭这个绕过会员门槛。

    `closed` 表示当前期已停售 —— 停售后公开结果已锁定，重跑只用于 admin
    用收盘赔率覆盖最终版（见 publish_current）。
    """
    _ensure_once()
    issue = latest_current_issue()
    with SessionLocal() as db:
        meta = _issue_meta(db, issue) if issue else None
        hit = None
        if issue:
            hit = db.execute(text("""
                SELECT no FROM sfc_issue_matches
                WHERE issue=:i AND fixture_id=:f LIMIT 1
            """), {"i": issue, "f": int(fixture_id)}).first()
        archived = None
        if not hit:
            # 历史期：同一场 fixture 只可能在同一期出现（体彩不重复开同一场）。
            archived = db.execute(text("""
                SELECT issue, no FROM sfc_issue_matches
                WHERE fixture_id=:f
                ORDER BY CAST(issue AS UNSIGNED) DESC
                LIMIT 1
            """), {"f": int(fixture_id)}).first()
    sale_end = _dt((meta or {}).get("sale_end"))
    matched_issue = issue if hit else (str(archived[0]) if archived else None)
    return {
        "is_current": bool(hit),
        "is_sfc": bool(matched_issue),
        "issue": matched_issue,
        "match_no": int(hit[0]) if hit else (int(archived[1]) if archived else None),
        "sale_end": _iso(sale_end),
        "closed": bool(sale_end and datetime.now() >= sale_end),
    }


def _match_rows(db, issue: str) -> list[dict]:
    rows = db.execute(text("""
        SELECT no, fixture_id, league, home, away, match_date, kickoff_at,
               had_h, had_d, had_a, mkt_h, mkt_d, mkt_a,
               prob_home, prob_draw, prob_away,
               cz_result, cz_score, cz_half_score
        FROM sfc_issue_matches
        WHERE issue = :i
        ORDER BY no
    """), {"i": issue}).mappings().all()
    return [dict(r) for r in rows]


# ── 赔率口径（复盘）──────────────────────────────────────────────────────
def _probs_from_odds(rows: list[dict], prefix: str) -> tuple[list[list[float]], list[list[float]]] | None:
    probs, odds = [], []
    for r in rows:
        raw = [_num(r.get(f"{prefix}_h")), _num(r.get(f"{prefix}_d")), _num(r.get(f"{prefix}_a"))]
        q = _devig(tuple(raw))
        if q is None:
            return None
        probs.append(q)
        odds.append(raw)
    return (probs, odds) if len(probs) == 14 else None


def _pinnacle_probs(rows: list[dict]) -> tuple[list[list[float]], list[list[float]]] | None:
    """整体切 Pinnacle：要求 14 场都有 fixture_id，且 14 场都拿到 mw。"""
    if len(rows) != 14 or any(not r.get("fixture_id") for r in rows):
        return None
    from app.services.odds_watch_service import fetch_pinnacle

    got: dict[int, dict] = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = {pool.submit(fetch_pinnacle, int(r["fixture_id"])): int(r["no"]) for r in rows}
        for f in as_completed(futs):
            no = futs[f]
            try:
                got[no] = f.result() or {}
            except Exception as e:
                logger.warning(f"Pinnacle fixture no={no}: {type(e).__name__}: {e}")
                got[no] = {}

    probs, odds = [], []
    for r in rows:
        d = got.get(int(r["no"])) or {}
        mw = d.get("mw")
        if not mw or len(mw) < 3:
            return None
        q = [float(x) for x in mw[:3]]
        s = sum(q)
        if s <= 0:
            return None
        probs.append([x / s for x in q])
        # fetch_pinnacle 只回去水概率，不回原始赔率；这里反推公平赔率仅供展示
        odds.append([1.0 / x if x > 0 else None for x in q])
    return probs, odds


def load_closing_odds(issue: str, rows: list[dict] | None = None,
                      allow_api: bool = True) -> dict:
    """复盘专用：只允许整体一套【收盘】口径，不逐场混，也永远不读 prob_*。

    为什么把 prob_* 从优先级里删掉：历史页的“最近一次分析”是【收盘赔率统计的复盘】，
    prob_* 是模型概率。库里一旦同时有两者，按 prob_* 优先会让复盘悄悄变成模型口径，
    和页面/用户口径不符。模型概率只给“本期复式”用，见 load_prediction_probs。

    优先级：had_* 14/14 → mkt_* 14/14 → Pinnacle 14/14（allow_api）。
    """
    _ensure_once()
    if rows is None:
        with SessionLocal() as db:
            rows = _match_rows(db, issue)
    missing_nos = [int(r["no"]) for r in rows if _devig((
        _num(r.get("had_h")), _num(r.get("had_d")), _num(r.get("had_a")))) is None]
    if len(rows) != 14:
        return {"probs": None, "odds": None, "src": None, "coverage": len(rows),
                "missing_nos": [i for i in range(1, 15)
                                if i not in {int(r["no"]) for r in rows}],
                "error": f"本期只有 {len(rows)} 场数据"}

    got = _probs_from_odds(rows, "had")
    if got:
        return {"probs": got[0], "odds": got[1], "src": "jc", "coverage": 14,
                "missing_nos": [], "error": None}

    got = _probs_from_odds(rows, "mkt")
    if got:
        return {"probs": got[0], "odds": got[1], "src": "mkt", "coverage": 14,
                "missing_nos": [], "error": None}

    if allow_api:
        got = _pinnacle_probs(rows)
        if got:
            return {"probs": got[0], "odds": got[1], "src": "pinnacle", "coverage": 14,
                    "missing_nos": [], "error": None}

    return {"probs": None, "odds": None, "src": None,
            "coverage": 14 - len(missing_nos), "missing_nos": missing_nos,
            "error": f"赔率不齐：缺第 {','.join(map(str, missing_nos))} 场"}


# ── 本期复式：只读“预测14”的 predictions ──────────────────────
def _poisson_1x2(lh, la, max_goals: int = 18) -> list[float] | None:
    """独立泊松推胜平负；只用于按钮预测里的 λ 头兜底。"""
    if lh is None or la is None:
        return None
    if not (0 < lh <= 12 and 0 < la <= 12):
        return None
    ph = [math.exp(-lh) * (lh ** i) / math.factorial(i) for i in range(max_goals + 1)]
    pa = [math.exp(-la) * (la ** j) / math.factorial(j) for j in range(max_goals + 1)]
    home = draw = away = 0.0
    for i, pi in enumerate(ph):
        for j, pj in enumerate(pa):
            p = pi * pj
            if i > j:
                home += p
            elif i == j:
                draw += p
            else:
                away += p
    s = home + draw + away
    if s <= 0:
        return None
    return [home / s, draw / s, away / s]


def _top3_draw_mass(v) -> float:
    """top3_scores 里平局比分的概率和，用于 prob 头自检。"""
    try:
        items = json.loads(v) if isinstance(v, str) else (v or [])
    except (TypeError, ValueError):
        return 0.0
    mass = 0.0
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        m = re.match(r"^\s*(\d+)\s*[-:]\s*(\d+)\s*$", str(it.get("score") or ""))
        if not m or m.group(1) != m.group(2):
            continue
        try:
            mass += float(it.get("prob") or 0)
        except (TypeError, ValueError):
            continue
    return mass


def _pred_distribution(pred: dict | None) -> tuple[list[float] | None, str | None, bool]:
    """把一行 predictions 变成 1x2 分布。

    返回 (q, src, weak)：
      · src=prob  → 直接用 prob 头；
      · src=lam   → prob 头平局异常，用同一份预测的 λ 推 1x2；
      · src=prob! → prob 头异常但没有 λ 可修，仍然用 prob，前端如实提示；
      · weak=True 对应 prob!。
    """
    if not pred:
        return None, None, False
    raw = [_num(pred.get("win_home")), _num(pred.get("win_draw")),
           _num(pred.get("win_away"))]
    q = None
    if all(v is not None for v in raw):
        s = sum(raw)
        if s > 0:
            q = [v / s for v in raw]
    lam = _poisson_1x2(_num(pred.get("lambda_home")),
                       _num(pred.get("lambda_away")))
    broken = False
    if q:
        draw_mass = _top3_draw_mass(pred.get("top3_scores"))
        broken = q[1] < 0.15 or (draw_mass > 0 and q[1] + 1e-9 < draw_mass)
    if q and not broken:
        return q, "prob", False
    if lam:
        return lam, "lam", False
    if q:
        return q, "prob!", True
    return None, None, False


def load_prediction_probs(issue: str, rows: list[dict] | None = None,
                          sale_end=None) -> dict:
    """本期复式专用：只读按钮写下的 predictions，不补 Pinnacle、不读收盘价。

    每场优先 prob 头；平局异常用同一份预测的 λ 推 1x2。没有预测的场次最多允许
    1 场用赛事盘 had_* 补位（26180 第 8 场没有 fixture_id 就是这种），≥2 场缺
    就不出票，避免拿赔率把一整张预测票糊弄出来。

    `sale_end` 传了才计算 late_pred_nos：**首次预测时刻晚于停售**的场次。
    这类预测不是停售前定版时跑出来的（26185 第 9/10 场是停售后补的），
    票面必须能单独标出来；用 created_at（首次）而不是 updated_at（重跑会变）。

    返回 {probs, odds, src, coverage, pred_coverage, missing_nos,
          fallback_nos, lam_nos, weak_nos, late_pred_nos, match_srcs,
          pred_at, error}。
    """
    _ensure_once()
    if rows is None:
        with SessionLocal() as db:
            rows = _match_rows(db, issue)
    nos = {int(r["no"]) for r in rows}
    if len(rows) != 14:
        return {"probs": None, "odds": None, "src": None, "coverage": len(rows),
                "pred_coverage": len(rows),
                "missing_nos": [i for i in range(1, 15) if i not in nos],
                "fallback_nos": [], "lam_nos": [], "weak_nos": [],
                "late_pred_nos": [],
                "match_srcs": [], "pred_at": None,
                "error": f"本期只有 {len(rows)} 场数据"}

    fids = [int(r["fixture_id"]) for r in rows if r.get("fixture_id")]
    preds: dict[int, dict] = {}
    if fids:
        ph = ",".join(f":f{i}" for i in range(len(fids)))
        with SessionLocal() as db:
            rs = db.execute(text(f"""
                SELECT fixture_id, win_home, win_draw, win_away,
                       lambda_home, lambda_away, top3_scores, updated_at,
                       created_at
                FROM predictions WHERE fixture_id IN ({ph})
            """), {f"f{i}": v for i, v in enumerate(fids)}).mappings().all()
        preds = {int(r["fixture_id"]): dict(r) for r in rs}

    probs: list[list[float] | None] = []
    match_srcs: list[dict] = []
    no_pred_nos: list[int] = []      # 没有可用预测（可能已用赛事盘补位）
    missing_nos: list[int] = []      # 没有预测且没有赛事盘，完全补不上
    fallback_nos: list[int] = []
    lam_nos: list[int] = []
    weak_nos: list[int] = []
    late_pred_nos: list[int] = []    # 首次预测晚于停售（停售后补预测）
    sale_end_dt = _dt(sale_end)
    pred_at = None

    for r in rows:
        no = int(r["no"])
        fid = int(r["fixture_id"]) if r.get("fixture_id") else None
        pred = preds.get(fid) if fid else None
        # 首次预测晚于停售 = 停售后补的，不是当时定版口径。用 created_at；
        # updated_at 重跑就会刷新，停售后重跑会把「当时就预测过」的场次误标成补。
        if pred and sale_end_dt:
            first_at = _dt(pred.get("created_at"))
            if first_at and first_at > sale_end_dt:
                late_pred_nos.append(no)
        q, src, weak = _pred_distribution(pred)
        if q is None:
            no_pred_nos.append(no)
            # 没有预测/预测分布不可用，才允许赛事盘补位；有预测就不拿赔率替代
            q = _devig((_num(r.get("had_h")), _num(r.get("had_d")),
                        _num(r.get("had_a"))))
            if q:
                src = "jc"
                fallback_nos.append(no)
        if q is None:
            missing_nos.append(no)
            probs.append(None)
            match_srcs.append({"no": no, "src": None})
            continue
        probs.append(q)
        match_srcs.append({"no": no, "src": src})
        if src == "lam":
            lam_nos.append(no)
        if weak:
            weak_nos.append(no)
        if pred and pred.get("updated_at"):
            # 统一转字符串再比：DB 列型若在历史行里混成 str，直接和 datetime
            # 比大小会抛 TypeError，整张票就没了。
            t = _iso(pred.get("updated_at"))
            if t and (pred_at is None or t > pred_at):
                pred_at = t

    pred_coverage = 14 - len(no_pred_nos)
    base = {"probs": None, "odds": None, "src": None,
            "coverage": pred_coverage, "pred_coverage": pred_coverage,
            "missing_nos": no_pred_nos, "fallback_nos": fallback_nos,
            "lam_nos": lam_nos, "weak_nos": weak_nos,
            "late_pred_nos": late_pred_nos,
            "match_srcs": match_srcs, "pred_at": _iso(pred_at)}
    if len(no_pred_nos) > 1:
        return {**base,
                "error": f"还差第 {','.join(map(str, no_pred_nos))} 场没有预测"
                         f"（已有 {pred_coverage}/14）；"
                         f"最多只允许 1 场用赛事盘补位，请先点『预测14』"}
    if missing_nos:
        return {**base,
                "error": f"第 {','.join(map(str, missing_nos))} 场还没有预测，"
                         f"请先点『预测14』"}

    src = "pred"
    if lam_nos:
        src += f"+lam({len(lam_nos)})"
    if fallback_nos:
        src += f"+jc({len(fallback_nos)})"
    odds = [[1.0 / x if x > 0 else None for x in p] for p in probs]
    return {"probs": probs, "odds": odds, "src": src, "coverage": 14,
            "pred_coverage": pred_coverage,
            "missing_nos": [], "fallback_nos": fallback_nos,
            "lam_nos": lam_nos, "weak_nos": weak_nos,
            "late_pred_nos": late_pred_nos,
            "match_srcs": match_srcs, "pred_at": _iso(pred_at),
            "error": None}


# ── 复式票 DP ───────────────────────────────────────────────────────────
def _candidate_options(q: list[float]) -> list[dict]:
    """每场给 k=1/2/3 三个候选；k 越大覆盖概率越高、注数倍数越大。"""
    order = sorted(range(3), key=lambda i: (-q[i], i))
    out = []
    for k in (1, 2, 3):
        idx = order[:k]
        out.append({
            "k": k,
            "idx": idx,
            "sel": [SYM[i] for i in sorted(idx)],   # 票面按 3/1/0 固定顺序写
            "p": sum(q[i] for i in idx),
        })
    return out


def build_ticket(probs: list[list[float]], budget_min: int = BUDGET_MIN,
                 budget_max: int = BUDGET_MAX, target: float = TARGET_HITS) -> dict:
    """价格区间 DP：注数 = ∏k_i ≤ budget_max/2。

    - 目标永远是 14/14：在 cost≤budget_max 里取 expected 最高的票；
      同 expected 取 cost 最小。永远不因为“够 11 场了”就提前收手。
    - 不限制复式场数；k=3 允许，但注数上限自然阻止全选爆炸。
    - target 只作为展示/记录（14.0），不参与停止条件。
    """
    if len(probs) != 14:
        raise ValueError("必须 14 场概率")
    max_notes = budget_max // NOTE_PRICE
    min_notes = max(1, budget_min // NOTE_PRICE)

    # dp[notes] = (expected_hits, tuple(k per match))
    dp: dict[int, tuple[float, tuple[int, ...]]] = {1: (0.0, ())}
    for no, q in enumerate(probs, start=1):
        opts = _candidate_options(q)
        nxt: dict[int, tuple[float, tuple[int, ...]]] = {}
        for notes, (exp, ks) in dp.items():
            for opt in opts:
                nn = notes * opt["k"]
                if nn > max_notes:
                    continue
                cand = (exp + opt["p"], ks + (opt["k"],))
                old = nxt.get(nn)
                # 同注数取期望更高；完全打平保留先到的（k 小的先到）→ 结果稳定
                if old is None or cand[0] > old[0] + 1e-12:
                    nxt[nn] = cand
        dp = nxt

    in_range = [(notes, exp, ks) for notes, (exp, ks) in dp.items()
                if min_notes <= notes <= max_notes]
    if not in_range:
        raise ValueError("价格区间内无可行票面")

    # 目标 14/14 在 256 注内不可能真覆盖满，所以永远是“预算内覆盖最大化”，
    # 不再有“达到某个较低目标就买最便宜的”这条退路。
    notes, exp, ks = max(in_range, key=lambda x: (x[1], -x[0]))
    mode = "max_coverage_at_cap"

    per_match = []
    face_parts = []
    n_double = n_triple = n_single = 0
    for i, (q, k) in enumerate(zip(probs, ks)):
        opts = _candidate_options(q)
        opt = next(o for o in opts if o["k"] == k)
        if k == 2:
            n_double += 1
        elif k == 3:
            n_triple += 1
        else:
            n_single += 1
        top = _top_index(q)
        face_parts.append("".join(opt["sel"]))
        per_match.append({
            "match_no": i + 1,
            "k": k,
            "selection": opt["sel"],
            "prob": round(opt["p"], 4),
            "top": SYM[top],
            "top_prob": round(q[top], 4),
            "difficulty": round(1.0 - q[top], 4),
            "probs": [round(x, 4) for x in q],
            "cover_prob": round(opt["p"], 4),
        })

    cost = notes * NOTE_PRICE
    return {
        "face": "/".join(face_parts),
        "notes": notes,
        "cost": cost,
        "n_double": n_double,
        "n_triple": n_triple,
        "n_single": n_single,
        "expected_hits": round(exp, 2),
        "budget_min": budget_min,
        "budget_max": budget_max,
        "target_hits": target,
        "mode": mode,
        "per_match": per_match,
    }


def _actual_results(rows: list[dict]) -> list[str | None]:
    out = []
    for r in rows:
        v = str(r.get("cz_result") or "").strip()
        out.append(v if v in SYM else None)
    return out


def _postponed_flags(rows: list[dict]) -> list[bool]:
    """官方彩果为 * 的场次。延时/取消由体彩裁定，不判 3/1/0。"""
    return [str(r.get("cz_result") or "").strip() == "*" for r in rows]


def _rules_final(rows: list[dict]) -> bool:
    """14 场是否都已有最终裁定：3/1/0 或官方延期取消(*)。"""
    for r in rows:
        v = str(r.get("cz_result") or "").strip()
        if v not in SYM and v != "*":
            return False
    return True


def _prize_amounts(db, issue: str) -> tuple[float | None, float | None]:
    row = db.execute(text("SELECT lottery_prize_json FROM sfc_issues WHERE issue=:i"),
                     {"i": issue}).first()
    if not row or not row[0]:
        return None, None
    try:
        data = json.loads(row[0])
    except Exception:
        return None, None
    first = second = None
    for p in data or []:
        level = str(p.get("prizeLevel") or "")
        amt = _num(str(p.get("stakeAmount") or "").replace(",", ""))
        if "一等奖" in level:
            first = amt
        elif "二等奖" in level:
            second = amt
    return first, second


def _settle(ticket: dict, actual: list[str | None],
            first_amount: float | None, second_amount: float | None,
            postponed_count: int = 0) -> dict:
    """复式中奖注数（按展开后的单注精确计数）。

    - 14 场全在票面内：一等奖 1 注；二等奖 = Σ(k_i-1)。
      因为要把“唯一全对”的那注变成“只错一场”，只能挑一场换成该场的
      另一个选项；其余 13 场必须仍选实际结果，各只有 1 种。
    - 13 场在票面内（有一场整场没兜住）：二等奖 = 该场的 k_j。
      其余 13 场必须全选实际结果（各 1 种），漏掉那场有 k_j 种选法；
      不是“总注数”—— 别的场选错就只剩 12 场对。
    - ≤12 场：无奖。

    🔴 旧实现写的是 14 中 notes-1、13 中 notes，把“注数”当成了“中奖注数”，
       会把 243 注的二等夸大成 242/243 注；2026-12-11 按组合数修正。
    """
    if any(x is None for x in actual):
        return {"actual_hits": None, "first_notes": None, "second_notes": None,
                "prize_level": None, "prize_amount": None,
                "settled": False,
                "reason": ("含延期场次，未结算" if postponed_count else "赛果未齐")}

    hits = 0
    miss_no = None
    for i, (pm, act) in enumerate(zip(ticket["per_match"], actual)):
        if act in pm["selection"]:
            hits += 1
        else:
            miss_no = i + 1

    notes = int(ticket["notes"])
    if hits == 14:
        # 全对：1 注一等；把任意一场换成另一个选项 → 只错一场的二等。
        second_notes = sum(max(0, int(pm.get("k") or 0) - 1)
                           for pm in ticket["per_match"])
        first_notes = 1
    elif hits == 13:
        # 漏掉的那场有 k_j 种选法；其余 13 场必须全对，各 1 种。
        miss_pm = ticket["per_match"][miss_no - 1] if miss_no else {}
        first_notes, second_notes = 0, int(miss_pm.get("k") or 0)
    else:
        first_notes, second_notes = 0, 0

    amount = None
    if first_notes or second_notes:
        if (first_notes and first_amount is None) or (second_notes and second_amount is None):
            amount = None
        else:
            amount = (first_notes or 0) * (first_amount or 0) + \
                     (second_notes or 0) * (second_amount or 0)

    if first_notes and second_notes:
        level = f"一等奖 {first_notes} 注 + 二等奖 {second_notes} 注"
    elif first_notes:
        level = f"一等奖 {first_notes} 注"
    elif second_notes:
        level = f"二等奖 {second_notes} 注"
    else:
        level = "未中奖"

    return {
        "actual_hits": hits,
        "first_notes": first_notes,
        "second_notes": second_notes,
        "prize_level": level,
        "prize_amount": amount,
        "settled": True,
        "miss_no": miss_no,
        "reason": None,
    }


def _coverage_note(ticket: dict, actual: list[str | None],
                   postponed: list[bool] | None = None) -> str:
    """把“复式钱花在哪、漏在哪”写成一句可统计的事实，供以后调算法。"""
    triples, misses, postponed_nos = [], [], []
    for i, (pm, act) in enumerate(zip(ticket["per_match"], actual)):
        if pm["k"] == 3:
            triples.append(pm["match_no"])
        if postponed and i < len(postponed) and postponed[i]:
            postponed_nos.append(pm["match_no"])
        elif act and act not in pm["selection"]:
            misses.append(pm["match_no"])
    post_note = (f"第 {'、'.join(map(str, postponed_nos))} 场官方彩果为延期/取消，"
                 "票面不判对错。" if postponed_nos else "")
    if not misses:
        return f"本期票面 14 场全部覆盖，复式没有漏场。{post_note}"
    miss_desc = "、".join(str(x) for x in misses)
    if triples:
        return (f"票面把三选放在第 {'、'.join(map(str, triples))} 场；"
                f"真正漏掉的是第 {miss_desc} 场。"
                f"预计命中是按赛前概率算的，不是按赛果；这期说明复式没选到冷门方向。"
                f"{post_note}")
    return f"票面没有三选，漏掉第 {miss_desc} 场；复式没兜住。{post_note}"


def _ticket_row(issue: str, kind: str, ticket: dict, odds: dict,
                actual: list[str | None], first_amount, second_amount,
                status: str = "ready", error: str | None = None,
                review_basis: str | None = None,
                extra: dict | None = None,
                postponed: list[bool] | None = None) -> dict:
    postponed_count = sum(1 for x in (postponed or []) if x)
    # review 与 backtest 都要对彩果结算；current 是本期未开奖票，不算。
    settle = (_settle(ticket, actual, first_amount, second_amount,
                      postponed_count=postponed_count)
              if kind in ("review", "backtest") else {
                  "actual_hits": None, "first_notes": None, "second_notes": None,
                  "prize_level": None, "prize_amount": None,
                  "settled": False, "reason": "未开奖",
              })
    payload = {
        **_jsonable(ticket),
        "odds_src": odds.get("src"),
        "odds_coverage": odds.get("coverage"),
        "pred_coverage": odds.get("pred_coverage"),
        "missing_nos": odds.get("missing_nos") or [],
        "fallback_nos": odds.get("fallback_nos") or [],
        "lam_nos": odds.get("lam_nos") or [],
        "weak_nos": odds.get("weak_nos") or [],
        "pred_at": odds.get("pred_at"),
        "mixed_nos": odds.get("mixed_nos") or [],
        "settle": settle,
    }
    if kind in ("review", "backtest"):
        payload["review_note"] = _coverage_note(ticket, actual, postponed)
    # 复盘对象的口径：有 publicaton 时是“停售前公布的原票”，没有才是收盘赔率回算。
    # 存在 payload 里，读取端 _ticket_from_db 会原样带给前端。
    if review_basis:
        payload["review_basis"] = review_basis
    if extra:
        payload.update(_jsonable(extra))
    if kind == "backtest":
        payload["backtest"] = True
        payload["label"] = "回测复算（非当时公布）"
    return {
        "issue": issue,
        "kind": kind,
        "budget_min": ticket.get("budget_min", BUDGET_MIN),
        "budget_max": ticket.get("budget_max", BUDGET_MAX),
        "notes": ticket["notes"],
        "cost": ticket["cost"],
        "face": ticket["face"],
        "n_double": ticket["n_double"],
        "n_triple": ticket["n_triple"],
        "n_single": ticket["n_single"],
        "expected_hits": ticket["expected_hits"],
        "actual_hits": settle.get("actual_hits"),
        "prize_level": settle.get("prize_level"),
        "prize_amount": settle.get("prize_amount"),
        "odds_src": odds.get("src"),
        "odds_coverage": odds.get("coverage") or 0,
        "status": status,
        "error": (error or odds.get("error") or "")[:255] or None,
        "payload_json": json.dumps(payload, ensure_ascii=False),
        "generated_at": datetime.now(),
    }


def _save_ticket(row: dict):
    _ensure_once()
    with SessionLocal() as db:
        db.execute(text("""
            INSERT INTO sfc_tickets
                (issue, kind, budget_min, budget_max, notes, cost, face,
                 n_double, n_triple, n_single, expected_hits, actual_hits,
                 prize_level, prize_amount, odds_src, odds_coverage, status,
                 error, payload_json, generated_at)
            VALUES
                (:issue, :kind, :budget_min, :budget_max, :notes, :cost, :face,
                 :n_double, :n_triple, :n_single, :expected_hits, :actual_hits,
                 :prize_level, :prize_amount, :odds_src, :odds_coverage, :status,
                 :error, :payload_json, :generated_at)
            ON DUPLICATE KEY UPDATE
                budget_min=VALUES(budget_min), budget_max=VALUES(budget_max),
                notes=VALUES(notes), cost=VALUES(cost), face=VALUES(face),
                n_double=VALUES(n_double), n_triple=VALUES(n_triple),
                n_single=VALUES(n_single), expected_hits=VALUES(expected_hits),
                actual_hits=VALUES(actual_hits), prize_level=VALUES(prize_level),
                prize_amount=VALUES(prize_amount), odds_src=VALUES(odds_src),
                odds_coverage=VALUES(odds_coverage), status=VALUES(status),
                error=VALUES(error), payload_json=VALUES(payload_json),
                generated_at=VALUES(generated_at)
        """), row)
        db.commit()


# ── 本期复式（按钮预测口径）────────────────────────────────────────────
def current_ticket(issue: str) -> dict:
    """本期复式 = “预测14”按钮写下的 predictions 组成的票。

    · 没有 9 点锁：预测一有，票面立即生成；按钮重跑后票面跟着变。
    · 不缓存：缓存会让用户点完按钮还看到旧票。
    · 最多允许 1 场没有预测时用赛事盘补位（前端如实标注）。
    """
    _ensure_once()
    with SessionLocal() as db:
        meta = _issue_meta(db, issue)
        rows = _match_rows(db, issue)
    if not meta:
        return {"issue": issue, "status": "missing", "error": "期号不存在"}

    odds = load_prediction_probs(issue, rows, sale_end=meta.get("sale_end"))
    common = {
        "issue": issue,
        "sale_end": _iso(meta.get("sale_end")),
        "odds_src": odds.get("src"),
        "odds_coverage": odds.get("coverage") or 0,
        "pred_coverage": odds.get("pred_coverage"),
        "missing_nos": odds.get("missing_nos") or [],
        "fallback_nos": odds.get("fallback_nos") or [],
        "lam_nos": odds.get("lam_nos") or [],
        "weak_nos": odds.get("weak_nos") or [],
        "late_pred_nos": odds.get("late_pred_nos") or [],
        "pred_at": odds.get("pred_at"),
    }
    if not odds.get("probs"):
        return {**common, "status": "missing",
                "error": odds.get("error") or "还没有预测"}

    ticket = build_ticket(odds["probs"])
    # 模型全中概率：14 场各自 cover_prob 的乘积；只做展示，不当命中承诺。
    ticket["p_all"] = round(math.prod(pm["cover_prob"] for pm in ticket["per_match"]), 6)
    row = _ticket_row(issue, "current", ticket, odds, [None] * 14, None, None)
    _save_ticket(row)
    return {**common, "status": "ready", "ticket": _jsonable(ticket),
            "generated_at": _iso(row["generated_at"])}


# ── 本期公共结果（所有会员共享，一期限一行）────────────────────────────
def _publication_row(db, issue: str) -> dict | None:
    r = db.execute(text("""
        SELECT issue, status, source, version, publish_at, published_at,
               error, payload_json, updated_at
        FROM sfc_publications WHERE issue=:i LIMIT 1
    """), {"i": issue}).mappings().first()
    if not r:
        return None
    d = dict(r)
    try:
        d["payload"] = json.loads(d.pop("payload_json") or "{}")
    except Exception:
        d["payload"] = {}
    return d


def _save_publication(issue: str, status: str, source: str | None, version: int,
                      publish_at: datetime | None, published_at: datetime | None,
                      error: str | None, payload: dict):
    _ensure_once()
    with SessionLocal() as db:
        db.execute(text("""
            INSERT INTO sfc_publications
                (issue, status, source, version, publish_at, published_at,
                 error, payload_json)
            VALUES
                (:issue, :status, :source, :version, :publish_at, :published_at,
                 :error, :payload_json)
            ON DUPLICATE KEY UPDATE
                status=VALUES(status), source=VALUES(source),
                version=VALUES(version), publish_at=VALUES(publish_at),
                published_at=VALUES(published_at), error=VALUES(error),
                payload_json=VALUES(payload_json)
        """), {
            "issue": issue, "status": status, "source": source,
            "version": int(version), "publish_at": publish_at,
            "published_at": published_at, "error": (error or None),
            "payload_json": json.dumps(_jsonable(payload), ensure_ascii=False),
        })
        db.commit()


def publication_state(issue: str, is_admin: bool = False,
                      now: datetime | None = None) -> dict:
    """读公共结果。没有/到点前不泄露票面；admin 可以提前预览。

    · 游客/非会员的拦截在 API 层做，这里只负责“已放行的人该看到什么”。
    · 会员到点前看到 pending；到点后即使自动任务还没跑完，也能看到 generating。
    · 管理员在到点前可以预览已生成的票（preview=True），但会员看不到。
    """
    _ensure_once()
    if not issue:
        return {"status": "missing", "issue": None, "error": "当前没有在售期号"}
    now = now or datetime.now()
    with SessionLocal() as db:
        meta = _issue_meta(db, issue)
        row = _publication_row(db, issue)
    if not meta:
        return {"status": "missing", "issue": issue, "error": "期号不存在"}

    publish_at = publish_at_for(meta)
    visible = bool(publish_at is None or now >= publish_at)
    seconds = (max(0, int((publish_at - now).total_seconds()))
               if publish_at else None)
    sale_end = _dt(meta.get("sale_end"))
    base = {
        "issue": issue,
        "sale_end": _iso(sale_end),
        "publish_at": _iso(publish_at),
        "seconds_until_publish": seconds,
        "visible": visible,
        "preview": False,
        "late": False,
        # locked 只表示「停售了、会员看到的是最终版」；admin 仍可覆盖更新。
        "locked": bool(sale_end and now >= sale_end),
        "version": None,
        "source": None,
        "published_at": None,
        "updated_at": None,
        "error": None,
    }

    if not row:
        # 到点前：统一 pending；到点后：会员看到“生成中”，管理员看到“尚未生成”
        status = "pending" if not visible else ("missing" if is_admin else "generating")
        return {**base, "status": status,
                "error": None if not visible else "本期公共结果尚未生成"}

    base.update({
        "version": row["version"],
        "source": row["source"],
        "published_at": _iso(row["published_at"]),
        "updated_at": _iso(row["updated_at"]),
    })
    payload = row["payload"] or {}
    base["late"] = bool(payload.get("late"))

    if row["status"] == "ready" and payload.get("ticket"):
        if not visible and not is_admin:
            return {**base, "status": "pending"}
        return {**base, **payload, "status": "ready",
                "preview": not visible}

    # 生成失败 / 旧行没有票面：都按 error 处理，不把空票当成 ready
    if not visible and not is_admin:
        return {**base, "status": "pending"}
    err = row["error"] or payload.get("error") or "本期公共结果暂不可用"
    out = {**base, "status": "error", "error": err, "preview": not visible}
    for k in ("missing_nos", "fallback_nos", "lam_nos", "weak_nos",
              "late_pred_nos", "pred_coverage", "pred_at"):
        if k in payload:
            out[k] = payload[k]
    return out


def publish_current(issue: str, source: str = "admin",
                    actor_id: int | None = None, refresh: bool = False) -> dict:
    """把当前 predictions 组合成公共结果并落库。

    规则（2026-12-08 用户定稿，含两次追加修正）：
      · 一期限一行，所有会员共享；每写一次 version +1。
      · 「截止投注前官网覆盖 admin」：auto + refresh=True 时，准备窗口用
        **最新预测**覆盖早期 ready 票（admin 可能提前几小时跑，赔率/伤停
        还没出来，到公布时应以上游最新信息为准）。
      · 「到了截止时间后 admin 覆盖官网」：auto 停售后一律不写；admin 停售后
        仍可重跑并覆盖 ready 票，用收盘赔率得到最终版（用户 2026-12-08）。
      · 生成失败不拿旧票开刀：已有 ready 就保留旧票，返回错误给调用方。
    """
    _ensure_once()
    with _PUBLISH_LOCK:
        with SessionLocal() as db:
            meta = _issue_meta(db, issue)
            rows = _match_rows(db, issue)
            existing = _publication_row(db, issue)
        if not meta:
            return {"status": "missing", "issue": issue, "error": "期号不存在"}

        sale_end = _dt(meta.get("sale_end"))
        publish_at = publish_at_for(meta)
        now = datetime.now()
        cutoff_passed = bool(sale_end and now >= sale_end)

        if source == "auto" and existing and existing["status"] == "ready":
            if not refresh:
                return {"status": "ready", "issue": issue,
                        "skipped": "already_published",
                        "version": existing["version"]}
            # refresh=True：允许用最新预测覆盖早期票，但停售后不行（下面统一拦）
        if source == "auto" and cutoff_passed:
            return {"status": "error", "issue": issue, "locked": True,
                    "error": "本期已停售，不再自动生成公共结果"}
        # admin 停售后仍可覆盖：最后一轮用收盘赔率跑，结果比停售前更接近终盘。
        # 这是用户 2026-12-08 的明确口径「到了截止时间后 admin 覆盖官网的」。

        late = cutoff_passed
        odds = load_prediction_probs(issue, rows, sale_end=sale_end)
        if not odds.get("probs"):
            err = odds.get("error") or "预测不齐，暂不能生成公共结果"
            if existing and existing["status"] == "ready":
                # 管理员这次重跑失败了：保留上一版已公布票，别把会员看到的结果弄没
                return {"status": "error", "issue": issue, "error": err,
                        "kept_existing": True,
                        "version": existing["version"]}
            payload = {
                "missing_nos": odds.get("missing_nos") or [],
                "fallback_nos": odds.get("fallback_nos") or [],
                "lam_nos": odds.get("lam_nos") or [],
                "weak_nos": odds.get("weak_nos") or [],
                "late_pred_nos": odds.get("late_pred_nos") or [],
                "pred_coverage": odds.get("pred_coverage"),
                "pred_at": odds.get("pred_at"),
                "odds_src": odds.get("src"),
                "actor": actor_id,
                "late": late,
            }
            version = (existing["version"] + 1) if existing else 1
            _save_publication(issue, "error", source, version, publish_at,
                              now, err, payload)
            return {"status": "error", "issue": issue, "error": err,
                    "version": version, "late": late,
                    **{k: payload[k] for k in ("missing_nos", "fallback_nos",
                                               "lam_nos", "weak_nos",
                                               "pred_coverage", "pred_at")
                       if k in payload}}

        ticket = build_ticket(odds["probs"])
        ticket["p_all"] = round(
            math.prod(pm["cover_prob"] for pm in ticket["per_match"]), 6)
        payload = {
            "ticket": _jsonable(ticket),
            "p_all": ticket["p_all"],
            "pred_coverage": odds.get("pred_coverage"),
            "missing_nos": odds.get("missing_nos") or [],
            "fallback_nos": odds.get("fallback_nos") or [],
            "lam_nos": odds.get("lam_nos") or [],
            "weak_nos": odds.get("weak_nos") or [],
            "late_pred_nos": odds.get("late_pred_nos") or [],
            "pred_at": odds.get("pred_at"),
            "odds_src": odds.get("src"),
            "odds_coverage": odds.get("coverage") or 0,
            "actor": actor_id,
            "late": late,
        }
        version = (existing["version"] + 1) if existing else 1
        _save_publication(issue, "ready", source, version, publish_at,
                          now, None, payload)
        logger.info(
            f"SFC 公共结果已更新 issue={issue} source={source} v{version} "
            f"notes={ticket['notes']} cost={ticket['cost']} "
            f"publish_at={_iso(publish_at)}"
        )
        return publication_state(issue, is_admin=True)


def official_ticket(issue: str, rows: list[dict] | None = None) -> dict | None:
    """给上一期复盘用：当时公布给会员的票 + 实际中奖（没有就返回 None）。"""
    _ensure_once()
    with SessionLocal() as db:
        row = _publication_row(db, issue)
        if rows is None:
            rows = _match_rows(db, issue)
        first, second = _prize_amounts(db, issue)
    if not row or row["status"] != "ready":
        return None
    ticket = (row["payload"] or {}).get("ticket")
    if not isinstance(ticket, dict) or not ticket.get("per_match"):
        return None
    settle = _settle(ticket, _actual_results(rows), first, second,
                     postponed_count=sum(_postponed_flags(rows)))
    return {
        "version": row["version"],
        "source": row["source"],
        "publish_at": _iso(row["publish_at"]),
        "published_at": _iso(row["published_at"]),
        "late": bool((row["payload"] or {}).get("late")),
        "ticket": ticket,
        "settle": settle,
    }


# ── 赛后事实 ────────────────────────────────────────────────────────────
def _has_sub_data(db, fixture_id: int) -> bool:
    from app.models.fixture import (FixtureEvent, FixtureLineup, FixtureStatistic,
                                   FixturePlayerStat)
    for model in (FixtureEvent, FixtureLineup, FixtureStatistic, FixturePlayerStat):
        if db.query(model).filter(model.fixture_id == fixture_id).first():
            return True
    return False


def sync_fixture_facts(fixture_ids: list[int], max_workers: int = 2) -> dict[int, bool]:
    """补抓赛后子数据；一次 fixture 内部 4 个端点并发，失败重试 3 次。"""
    from app.services.fixture_service import _sync_one_fixture_sub_data

    result: dict[int, bool] = {}
    ids = [int(x) for x in fixture_ids if x]
    if not ids:
        return result

    def _one(fid):
        with SessionLocal() as db:
            if _has_sub_data(db, fid):
                return fid, True
        return fid, _sync_one_fixture_sub_data(fid)

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [pool.submit(_one, fid) for fid in ids]
        for f in as_completed(futs):
            try:
                fid, ok = f.result()
                result[fid] = ok
            except Exception as e:
                logger.warning(f"补抓赛后事实失败: {type(e).__name__}: {e}")
    return result


def _team_side(fixture, team_id) -> str:
    if not fixture or team_id is None:
        return ""
    try:
        if int(team_id) == int(fixture.home_id):
            return "home"
        if int(team_id) == int(fixture.away_id):
            return "away"
    except (TypeError, ValueError):
        pass
    return ""


def _resolve_fact_player_names(entries: list[dict]) -> dict[int, str]:
    """复盘事实里的球员名转中文；失败退回英文，不影响复盘生成。"""
    if not entries:
        return {}
    try:
        # 复用预测链路的 DB 优先 + DeepSeek 批量翻译 + 回写 players.name_zh
        from prediction.predict import _resolve_player_names
        return _resolve_player_names(entries)
    except Exception as e:
        logger.debug(f"复盘球员名翻译失败，保留英文: {e}")
        return {}


def _event_side(fixture, ev) -> str:
    if not fixture:
        return ""
    if ev.team_id is not None:
        side = _team_side(fixture, ev.team_id)
        if side:
            return side
    name = (ev.team_name or "").strip()
    if name and name == (fixture.home_name or "").strip():
        return "home"
    if name and name == (fixture.away_name or "").strip():
        return "away"
    return ""


def _build_facts(db, fixture_id: int, base: dict, q: list[float] | None,
                 selection: list[str]) -> dict:
    from app.models.fixture import (Fixture, FixtureEvent, FixtureLineup,
                                   FixturePlayerStat, FixtureStatistic)

    fx = db.query(Fixture).filter(Fixture.id == fixture_id).first()
    if not fx:
        return {**base, "missing": ["fixture"], "data_quality": {},
                "note": "本地没有这场比赛的基础数据"}

    home_name = fx.home_name or base.get("home") or ""
    away_name = fx.away_name or base.get("away") or ""

    events = db.query(FixtureEvent).filter(
        FixtureEvent.fixture_id == fixture_id).order_by(
        FixtureEvent.elapsed.asc(), FixtureEvent.extra.asc(), FixtureEvent.id.asc()).all()
    lineups = db.query(FixtureLineup).filter(
        FixtureLineup.fixture_id == fixture_id).order_by(
        FixtureLineup.is_substitute.asc(), FixtureLineup.id.asc()).all()
    stats = db.query(FixtureStatistic).filter(
        FixtureStatistic.fixture_id == fixture_id).all()
    players = db.query(FixturePlayerStat).filter(
        FixturePlayerStat.fixture_id == fixture_id).all()

    # 事件/首发/评分里的球员名都是上游英文；复盘摘要直接引用这些名字，
    # 所以先统一译成中文（DB 有 name_zh 的走缓存，缺的批量翻译并回写）。
    name_entries = []
    for ev in events:
        if ev.player_name:
            name_entries.append({"pid": ev.player_id, "name": ev.player_name})
        if ev.assist_name:
            name_entries.append({"pid": ev.assist_id, "name": ev.assist_name})
    for x in lineups:
        if x.player_name:
            name_entries.append({"pid": x.player_id, "name": x.player_name})
    for p in players:
        if p.player_name:
            name_entries.append({"pid": p.player_id, "name": p.player_name})
    name_zh = _resolve_fact_player_names(name_entries)

    def pname(pid, name):
        try:
            z = name_zh.get(int(pid)) if pid is not None else None
        except (TypeError, ValueError):
            z = None
        return z or name

    ev_out = []
    for ev in events:
        if ev.type not in ("Goal", "Card", "Subst", "Var"):
            continue
        side = _event_side(fx, ev)
        ev_out.append({
            "min": ev.elapsed,
            "extra": ev.extra,
            "type": ev.type,
            "detail": ev.detail,
            "team": "home" if side == "home" else ("away" if side == "away" else None),
            "team_name": ev.team_name,
            "player": pname(ev.player_id, ev.player_name),
            "assist": pname(ev.assist_id, ev.assist_name),
        })
    ev_out = ev_out[:40]

    lineup_out: dict[str, Any] = {"home": None, "away": None}
    for side, name in (("home", home_name), ("away", away_name)):
        team_rows = [x for x in lineups if _team_side(fx, x.team_id) == side]
        if not team_rows:
            team_rows = [x for x in lineups if (x.team_name or "").strip() == name.strip()]
        if not team_rows:
            continue
        formation = next((x.formation for x in team_rows if x.formation), None)
        xi = [{"no": x.player_number,
               "name": pname(x.player_id, x.player_name),
               "pos": x.player_position}
              for x in team_rows if not x.is_substitute]
        subs = [{"no": x.player_number,
                 "name": pname(x.player_id, x.player_name),
                 "pos": x.player_position}
                for x in team_rows if x.is_substitute]
        lineup_out[side] = {"formation": formation, "startXI": xi[:11], "subs": subs[:12]}

    stats_out: dict[str, dict] = {"home": {}, "away": {}}
    for st in stats:
        side = _team_side(fx, st.team_id)
        if not side:
            continue
        key = (st.stat_type or "").strip()
        val = (st.stat_value or "").strip()
        if not key or val in ("", "None"):
            continue
        if len(stats_out[side]) >= 18:
            continue
        stats_out[side][key] = val
    # 只留能解释比赛的关键项；xG 有就带上
    keep = ("Ball Possession", "Total Shots", "Shots on Goal", "Shots off Goal",
            "Shots insidebox", "Shots outsidebox", "Corner Kicks", "Fouls",
            "Offsides", "Yellow Cards", "Red Cards", "Goalkeeper Saves",
            "Total passes", "Passes accurate", "Passes %", "expected_goals",
            "Expected Goals", "xG")
    for side in ("home", "away"):
        stats_out[side] = {k: v for k, v in stats_out[side].items()
                           if any(x.lower() in k.lower() for x in keep)}

    players_out: dict[str, list] = {"home": [], "away": []}
    for p in players:
        side = _team_side(fx, p.team_id)
        if not side:
            continue
        g = p.games if isinstance(p.games, dict) else {}
        rating = _num(g.get("rating"))
        goals = p.goals if isinstance(p.goals, dict) else {}
        cards = p.cards if isinstance(p.cards, dict) else {}
        shots = p.shots if isinstance(p.shots, dict) else {}
        minutes = _num(g.get("minutes"))
        if minutes is None or minutes <= 0:
            continue
        players_out[side].append({
            "name": pname(p.player_id, p.player_name),
            "rating": rating,
            "minutes": int(minutes),
            "goals": goals.get("total"),
            "assists": goals.get("assists"),
            "shots": shots.get("total"),
            "on": shots.get("on"),
            "yellow": cards.get("yellow"),
            "red": cards.get("red"),
        })
    for side in ("home", "away"):
        players_out[side].sort(key=lambda x: (x["rating"] is None, -(x["rating"] or 0)))
        players_out[side] = players_out[side][:10]

    missing = []
    if not ev_out:
        missing.append("events")
    if not lineup_out["home"] and not lineup_out["away"]:
        missing.append("lineups")
    if not stats_out["home"] and not stats_out["away"]:
        missing.append("statistics")
    if not players_out["home"] and not players_out["away"]:
        missing.append("players")

    return {
        **base,
        "fixture_id": fixture_id,
        "home": home_name,
        "away": away_name,
        "score": (f"{fx.fulltime_home}-{fx.fulltime_away}"
                  if fx.fulltime_home is not None and fx.fulltime_away is not None
                  else base.get("score")),
        "half_score": (f"{fx.halftime_home}-{fx.halftime_away}"
                       if fx.halftime_home is not None and fx.halftime_away is not None
                       else base.get("half_score")),
        "status": fx.status_short,
        "events": ev_out,
        "lineups": lineup_out,
        "statistics": stats_out,
        "players": players_out,
        "missing": missing,
        "data_quality": {
            "events": bool(ev_out),
            "lineups": bool(lineup_out["home"] or lineup_out["away"]),
            "statistics": bool(stats_out["home"] or stats_out["away"]),
            "players": bool(players_out["home"] or players_out["away"]),
        },
    }


# ── DeepSeek 复盘 ───────────────────────────────────────────────────────
def _parse_json_array(content: str) -> list | None:
    text = (content or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
        text = re.sub(r"\s*```$", "", text)
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(text):
        if ch not in "[{":
            continue
        try:
            obj, _ = decoder.raw_decode(text[idx:])
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            obj = obj.get("reviews") or obj.get("matches") or []
        if isinstance(obj, list):
            return obj
    return None


def _llm_call(prompt: str) -> list | None:
    """轻量 DeepSeek 客户端；只用系统代理，绝不 trust_env=False（那是 API-Football 的坑）。"""
    if not settings.deepseek_api_key:
        logger.warning("SFC 复盘跳过：未配置 DeepSeek key")
        return None
    try:
        resp = httpx.post(
            f"{settings.deepseek_base_url.rstrip('/')}/chat/completions",
            headers={"Authorization": f"Bearer {settings.deepseek_api_key}",
                     "Content-Type": "application/json"},
            json={
                "model": settings.deepseek_model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.2,
                "max_tokens": 2600,
                "thinking": {"type": "disabled"},
            },
            timeout=120.0,
        )
    except Exception as e:
        logger.warning(f"SFC 复盘 LLM 网络失败: {type(e).__name__}: {e}")
        return None
    if resp.status_code >= 400:
        logger.warning(f"SFC 复盘 LLM 上游失败 status={resp.status_code} body={(resp.text or '')[:200]}")
        return None
    try:
        content = resp.json()["choices"][0]["message"]["content"]
    except Exception as e:
        logger.warning(f"SFC 复盘 LLM 响应异常: {type(e).__name__}")
        return None
    parsed = _parse_json_array(content)
    if parsed is None:
        logger.warning(f"SFC 复盘 LLM 返回不是 JSON 数组: {(content or '')[:300]}")
    return parsed


def _fact_highlights(f: dict) -> list[str]:
    out = []
    for ev in (f.get("events") or [])[:20]:
        typ, detail = (ev.get("type") or ""), (ev.get("detail") or "")
        if typ == "Goal":
            who = ev.get("player") or "未知球员"
            team = "主队" if ev.get("team") == "home" else ("客队" if ev.get("team") == "away" else "")
            out.append(f"{ev.get('min') or '?'}′ {team}{who} {detail}".strip())
        elif typ == "Card" and "Red" in detail:
            out.append(f"{ev.get('min') or '?'}′ 红牌：{ev.get('player') or '未知球员'}")
        if len(out) >= 3:
            break
    if not out:
        for side, label in (("home", "主队"), ("away", "客队")):
            for p in (f.get("players") or {}).get(side, [])[:2]:
                if p.get("rating") is not None:
                    out.append(f"{label}{p.get('name')}评分{p['rating']}")
            if len(out) >= 3:
                break
    return out[:3]


def _fallback_summary(m: dict) -> str:
    top = LABEL.get(m.get("top_pick"), "-")
    sel = _sel_label(m.get("selection") or [])
    act = LABEL.get(m.get("actual_result"), "-")
    score = m.get("actual_score") or "比分未知"
    head = (f"赛前最热是{top}（{m.get('top_prob', 0):.1%}），票面选了{sel}，"
            f"实际{act}（{score}）。")
    if m.get("review_type") == TYPE_SAVED:
        head = (f"赛前最热{top}没中，票面用{sel}兜住了{act}（{score}）。")
    hl = _fact_highlights(m.get("facts") or {})
    tail = ("关键事实：" + "；".join(hl) + "。") if hl else "这场没有抓到事件/首发等关键数据，数据不足，不猜原因。"
    return head + tail + "以上是根据比赛数据整理的事实，供复盘参考。"


def _review_prompt(batch: list[dict]) -> str:
    payload = []
    for m in batch:
        f = m.get("facts") or {}
        payload.append({
            "match_no": m["match_no"],
            "home": m["home"],
            "away": m["away"],
            "actual": {"result": m.get("actual_result_label"),
                       "score": m.get("actual_score"),
                       "half_score": m.get("actual_half_score")},
            "pre_match": {
                "top_pick": m.get("top_label"),
                "top_prob": round(m.get("top_prob") or 0, 4),
                "ticket_selection": m.get("selection_labels"),
                "review_type": m.get("review_type"),
            },
            "facts": {
                "events": f.get("events") or [],
                "lineups": f.get("lineups") or {},
                "statistics": f.get("statistics") or {},
                "players": f.get("players") or {},
                "missing": f.get("missing") or [],
            },
        })
    return f"""你是足球赛后复盘助手。你只能依据下面 JSON 里的真实事实写复盘，禁止使用外部知识，禁止联网，禁止猜测。

任务：对每场比赛写 2~4 句大白话，说明为什么票面没覆盖（miss）或为什么复式兜住了（saved）。
- 必须引用具体事实：比分、进球分钟、红牌/点球、首发或换人、射门/控球、球员评分等。
- facts.missing 里列了缺哪类数据；缺关键数据时直接写“数据不足”，不要编造伤停、红牌、战术、轮换。
- 不要写“免责声明”“彩票有风险”等套话。
- cause_tags 只能从这些里选：{", ".join(sorted(ALL_TAGS))}。
- 只输出严格 JSON 数组，不要 markdown，不要解释。每个元素：
  {{"match_no": 1, "summary": "...", "cause_tags": ["tactical"]}}

比赛事实：
{json.dumps(payload, ensure_ascii=False)}
"""


def _validate_llm(items: list, batch: list[dict]) -> dict[int, dict]:
    allowed = set(ALL_TAGS)
    by_no = {int(m["match_no"]): m for m in batch}
    out: dict[int, dict] = {}
    for it in items or []:
        if not isinstance(it, dict):
            continue
        try:
            no = int(it.get("match_no"))
        except (TypeError, ValueError):
            continue
        if no not in by_no:
            continue
        summary = str(it.get("summary") or "").strip()
        if not summary or len(summary) > 800:
            continue
        tags = [str(t).strip() for t in (it.get("cause_tags") or [])
                if str(t).strip() in allowed]
        out[no] = {"summary": summary, "tags": list(dict.fromkeys(tags))}
    return out


def _llm_reviews(batch: list[dict]) -> dict[int, dict]:
    if not batch:
        return {}
    parsed = _llm_call(_review_prompt(batch))
    if not parsed:
        return {}
    return _validate_llm(parsed, batch)


def _deterministic_tags(m: dict) -> list[str]:
    tags = []
    f = m.get("facts") or {}
    if not f.get("data_quality") or not any(f["data_quality"].values()):
        tags.append("data_gap")
    for ev in f.get("events") or []:
        typ, detail = (ev.get("type") or ""), (ev.get("detail") or "")
        if typ == "Card" and ("Red" in detail or "Second Yellow" in detail):
            tags.append("red_card")
        if "Own Goal" in detail:
            tags.append("own_goal")
        if "Penalty" in detail:
            tags.append("penalty")
        if typ == "Goal" and (ev.get("min") or 0) >= 85:
            tags.append("late_goal")
    if m.get("review_type") == TYPE_MISS and m.get("actual_result") == "1":
        tags.append("draw_missed")
    if m.get("review_type") in (TYPE_MISS, TYPE_SAVED) and \
            m.get("actual_result") != m.get("top_pick"):
        tags.append("favorite_lost")
    return list(dict.fromkeys(tags))


def _save_review(issue: str, m: dict, summary: str | None,
                 fact_tags: list[str], llm_tags: list[str], llm_model: str | None):
    _ensure_once()
    with SessionLocal() as db:
        db.execute(text("""
            INSERT INTO sfc_match_reviews
                (issue, match_no, fixture_id, home, away, actual_result, actual_score,
                 top_pick, ticket_selection, review_type, summary, facts_json,
                 llm_model, prompt_version, generated_at)
            VALUES
                (:issue, :match_no, :fixture_id, :home, :away, :actual_result, :actual_score,
                 :top_pick, :ticket_selection, :review_type, :summary, :facts_json,
                 :llm_model, :prompt_version, :generated_at)
            ON DUPLICATE KEY UPDATE
                fixture_id=VALUES(fixture_id), home=VALUES(home), away=VALUES(away),
                actual_result=VALUES(actual_result), actual_score=VALUES(actual_score),
                top_pick=VALUES(top_pick), ticket_selection=VALUES(ticket_selection),
                review_type=VALUES(review_type), summary=VALUES(summary),
                facts_json=VALUES(facts_json), llm_model=VALUES(llm_model),
                prompt_version=VALUES(prompt_version), generated_at=VALUES(generated_at)
        """), {
            "issue": issue, "match_no": m["match_no"],
            "fixture_id": m.get("fixture_id"), "home": m.get("home"), "away": m.get("away"),
            "actual_result": m.get("actual_result"), "actual_score": m.get("actual_score"),
            "top_pick": m.get("top_pick"),
            "ticket_selection": "".join(m.get("selection") or []),
            "review_type": m.get("review_type"),
            "summary": summary,
            "facts_json": json.dumps(_jsonable(m.get("facts") or {}), ensure_ascii=False),
            "llm_model": llm_model, "prompt_version": PROMPT_VERSION,
            "generated_at": datetime.now(),
        })
        db.execute(text("DELETE FROM sfc_review_tags WHERE issue=:i AND match_no=:n"),
                   {"i": issue, "n": m["match_no"]})
        for tag in dict.fromkeys(fact_tags):
            db.execute(text("""
                INSERT IGNORE INTO sfc_review_tags (issue, match_no, tag, source)
                VALUES (:i, :n, :t, 'fact')
            """), {"i": issue, "n": m["match_no"], "t": tag})
        for tag in dict.fromkeys(llm_tags):
            if tag in fact_tags:
                continue
            db.execute(text("""
                INSERT IGNORE INTO sfc_review_tags (issue, match_no, tag, source)
                VALUES (:i, :n, :t, 'llm')
            """), {"i": issue, "n": m["match_no"], "t": tag})
        db.commit()


# ── 生成上一期复盘 ──────────────────────────────────────────────────────
def generate_review(issue: str | None = None, force: bool = False,
                    fetch_facts: bool = True, use_llm: bool = True,
                    allow_odds_api: bool = True) -> dict:
    _ensure_once()
    issue = issue or latest_drawn_issue()
    if not issue:
        return {"status": "error", "error": "没有已开奖的期号"}

    with SessionLocal() as db:
        meta = _issue_meta(db, issue)
        rows = _match_rows(db, issue)
        if not meta:
            return {"status": "error", "issue": issue, "error": "期号不存在"}
        pub = _publication_row(db, issue)
        has_official = bool(
            pub and pub.get("status") == "ready"
            and len(((pub.get("payload") or {}).get("ticket") or {})
                    .get("per_match") or []) == 14)
        if not force:
            # 只有“票面 ready + 14 场复盘齐全”才算完成；
            # error 票（赔率不齐）或中途崩溃留下的半成品，下次任务要能重试。
            existing = db.execute(text("""
                SELECT t.id, t.payload_json FROM sfc_tickets t
                WHERE t.issue=:i AND t.kind='review' AND t.status='ready'
                  AND (SELECT COUNT(*) FROM sfc_match_reviews r WHERE r.issue=:i) >= 14
                LIMIT 1
            """), {"i": issue}).mappings().first()
            if existing:
                try:
                    old_basis = (json.loads(existing["payload_json"] or "{}")
                                 .get("review_basis"))
                except (TypeError, ValueError):
                    old_basis = None
                # 复盘口径必须跟着原票走：已有 publication 却还是旧的
                # 收盘赔率复盘（或反之），就重生成一次，否则历史卡的票面、
                # 复盘场数和页头计数会各说各话。
                if (old_basis == "official") == has_official:
                    return get_latest_review(issue=issue, _skip_running=True)

    actual = _actual_results(rows)
    postponed = _postponed_flags(rows)
    # 延期/取消(*) 是最终裁定，不挡复盘；只有“彩果还没出”的场次才挡。
    if any(x is None and not post for x, post in zip(actual, postponed)):
        return {"status": "error", "issue": issue, "error": "赛果未齐，暂不能复盘"}

    official = None
    if has_official:
        try:
            official = official_ticket(issue, rows=rows)
        except Exception as e:
            logger.warning(f"读取胜负14原票失败，退回收盘赔率复盘 issue={issue}: "
                           f"{type(e).__name__}: {e}")
        if official and len((official.get("ticket") or {}).get("per_match") or []) != 14:
            official = None

    if official:
        # 🔴 复盘对象 = 停售前公布给会员的那张票，不是赛后用收盘赔率另算的票。
        # 26184 实锤：另算票 243 注/中9，原票 216 注/中7，复盘写“错5场”而
        # 页头票面是“错8场”。票面/复盘必须同源，否则会员对不上。
        ticket = official["ticket"]
        basis = "official"
        odds = {"src": "official", "coverage": 14,
                "pred_coverage": 14, "pred_at": None}
    else:
        basis = None
        odds = load_closing_odds(issue, rows, allow_api=allow_odds_api)
        if not odds.get("probs"):
            # 期号存在但赔率不齐：也落一条 error 票，页面能如实显示
            with SessionLocal() as db:
                first, second = _prize_amounts(db, issue)
            err = odds.get("error") or "赔率不齐"
            with SessionLocal() as db:
                db.execute(text("""
                    INSERT INTO sfc_tickets
                        (issue, kind, budget_min, budget_max, notes, cost, face,
                         n_double, n_triple, n_single, expected_hits, actual_hits,
                         prize_level, prize_amount, odds_src, odds_coverage, status,
                         error, payload_json, generated_at)
                    VALUES (:issue, 'review', :bmin, :bmax, 0, 0, '', 0,0,0, NULL, NULL,
                            NULL, NULL, NULL, :cov, 'error', :err, :payload, :at)
                    ON DUPLICATE KEY UPDATE status=VALUES(status), error=VALUES(error),
                        odds_coverage=VALUES(odds_coverage), payload_json=VALUES(payload_json),
                        generated_at=VALUES(generated_at)
                """), {"issue": issue, "bmin": BUDGET_MIN, "bmax": BUDGET_MAX,
                       "cov": odds.get("coverage") or 0, "err": err[:255],
                       "payload": json.dumps({"missing_nos": odds.get("missing_nos") or [],
                                              "error": err}, ensure_ascii=False),
                       "at": datetime.now()})
                db.commit()
            return {"status": "missing", "issue": issue, "error": err,
                    "missing_nos": odds.get("missing_nos") or []}

        ticket = build_ticket(odds["probs"])

    with SessionLocal() as db:
        first, second = _prize_amounts(db, issue)
    row = _ticket_row(
        issue, "review", ticket, odds, actual, first, second,
        review_basis=basis,
        postponed=postponed,
        extra=({"official_version": official.get("version"),
                "official_published_at": official.get("published_at"),
                "official_late": official.get("late")} if official else None))
    _save_ticket(row)

    # 逐场基础信息 + 票面选择
    matches = []
    for i, (r, pm) in enumerate(zip(rows, ticket["per_match"])):
        act = actual[i]
        is_post = bool(postponed[i]) if i < len(postponed) else False
        if act is None and not is_post:
            continue
        sel = [str(x) for x in (pm.get("selection") or [])]
        if is_post:
            # 官方彩果=延期/取消：占一行以凑齐 14 行，但不进入 miss/ok/saved，
            # 不拉赛后事实、不调 LLM、不计对错。
            rtype = TYPE_POSTPONED
            top_pick = pm.get("top") if pm.get("top") in SYM else (sel[0] if sel else None)
            top_prob = pm.get("top_prob")
            q = pm.get("probs")
            if not (isinstance(q, list) and len(q) == 3):
                q = None
        elif basis == "official":
            # 原票口径：单挑命中=ok，复式覆盖=saved，票面没覆盖=miss。
            k = int(pm.get("k") or len(sel))
            if act not in sel:
                rtype = TYPE_MISS
            elif k == 1:
                rtype = TYPE_OK
            else:
                rtype = TYPE_SAVED
            top_pick = pm.get("top") if pm.get("top") in SYM else (sel[0] if sel else None)
            top_prob = pm.get("top_prob")
            q = pm.get("probs")
            if not (isinstance(q, list) and len(q) == 3):
                q = None
        else:
            q = odds["probs"][i]
            top = _top_index(q)
            top_pick = SYM[top]
            top_prob = q[top]
            if act == top_pick:
                rtype = TYPE_OK
            elif act in sel:
                rtype = TYPE_SAVED
            else:
                rtype = TYPE_MISS
        matches.append({
            "match_no": int(r["no"]),
            "fixture_id": int(r["fixture_id"]) if r.get("fixture_id") else None,
            "home": r.get("home") or "",
            "away": r.get("away") or "",
            "actual_result": act,
            "actual_result_label": "延期" if is_post else LABEL.get(act),
            # 延期行的 cz_score 是 "*"，不能当比分写进复盘。
            "actual_score": None if is_post else r.get("cz_score"),
            "actual_half_score": None if is_post else r.get("cz_half_score"),
            "top_pick": top_pick,
            "top_label": LABEL.get(top_pick),
            "top_prob": float(top_prob) if top_prob is not None else 0.0,
            "selection": sel,
            "selection_labels": _sel_label(sel),
            "review_type": rtype,
            "postponed": is_post,
            "probs": q,
        })

    # 补事实。延期场次不拉：比赛没踢（或补赛另算），拉了也只是空数据。
    fid_map = {m["match_no"]: m["fixture_id"] for m in matches
               if m.get("fixture_id") and not m.get("postponed")}
    fact_ok: dict[int, bool] = {}
    if fetch_facts:
        fact_ok = sync_fixture_facts(list(fid_map.values()))

    with SessionLocal() as db:
        for m in matches:
            q = m.pop("probs")
            if m.get("postponed"):
                m["facts"] = {"missing": ["postponed"], "data_quality": {},
                              "note": "官方彩果为取消/延期，没有赛后复盘"}
                m["seed_summary"] = (
                    "该场官方彩果为取消/延期（*），票面不判对错；"
                    "补赛若已进行，可在历史明细查看比分。")
                continue
            fid = m.get("fixture_id")
            if fid:
                m["facts"] = _build_facts(db, fid, {
                    "no": m["match_no"],
                    "home": m["home"], "away": m["away"],
                    "score": m["actual_score"], "half_score": m["actual_half_score"],
                }, q, m["selection"])
            else:
                m["facts"] = {"missing": ["fixture_id"], "data_quality": {},
                              "note": "这期没有关联到 fixture_id，抓不到赛后事实"}
            dq = m["facts"].get("data_quality") or {}
            if m["review_type"] in (TYPE_MISS, TYPE_SAVED) and not any(dq.values()):
                m["review_type"] = TYPE_GAP
            m["seed_summary"] = _fallback_summary(m)

    # DeepSeek 两批；失败逐场降级
    llm_by_no: dict[int, dict] = {}
    llm_model = settings.deepseek_model if use_llm else None
    if use_llm:
        todo = [m for m in matches if m["review_type"] in (TYPE_MISS, TYPE_SAVED)]
        for start in range(0, len(todo), 7):
            batch = todo[start:start + 7]
            got = _llm_reviews(batch)
            llm_by_no.update(got)

    for m in matches:
        # ok / 延期场不产生错因标签：否则红牌/点球/数据不足会把“没错”的场次
        # 也算进错因统计。
        if m["review_type"] in (TYPE_OK, TYPE_POSTPONED):
            fact_tags, llm_tags = [], []
        else:
            fact_tags = _deterministic_tags(m)
            llm_tags = (llm_by_no.get(m["match_no"]) or {}).get("tags") or []
        if m["review_type"] in (TYPE_MISS, TYPE_SAVED, TYPE_GAP):
            summary = (llm_by_no.get(m["match_no"]) or {}).get("summary") or m["seed_summary"]
        elif m["review_type"] == TYPE_POSTPONED:
            summary = m["seed_summary"]
        else:
            summary = None
        m["summary"] = summary
        m["fact_tags"] = fact_tags
        m["llm_tags"] = llm_tags
        _save_review(issue, m, summary, fact_tags, llm_tags,
                     llm_model if m["summary"] and m["summary"] != m.get("seed_summary") else None)

    return get_latest_review(issue=issue, _skip_running=True)


# ── 读取 ────────────────────────────────────────────────────────────────
def _ticket_from_db(db, issue: str, kind: str) -> dict | None:
    r = db.execute(text("""
        SELECT issue, kind, notes, cost, face, n_double, n_triple, n_single,
               expected_hits, actual_hits, prize_level, prize_amount, odds_src,
               odds_coverage, status, error, payload_json, generated_at
        FROM sfc_tickets WHERE issue=:i AND kind=:k LIMIT 1
    """), {"i": issue, "k": kind}).mappings().first()
    if not r:
        return None
    d = dict(r)
    payload = {}
    try:
        payload = json.loads(d.pop("payload_json") or "{}")
    except Exception:
        pass
    out = {**payload, **{k: _jsonable(v) for k, v in d.items() if v is not None}}
    out["generated_at"] = _iso(d.get("generated_at"))
    return out


def _review_stats(db, limit: int = 30) -> dict:
    issues = [r[0] for r in db.execute(text("""
        SELECT issue FROM sfc_match_reviews GROUP BY issue
        ORDER BY MAX(generated_at) DESC LIMIT :n
    """), {"n": limit}).all()]
    if not issues:
        return {"issues": 0, "tags": [], "types": {}}
    placeholders = ",".join(f":i{i}" for i in range(len(issues)))
    params = {f"i{i}": x for i, x in enumerate(issues)}
    tags = db.execute(text(f"""
        SELECT tag, COUNT(*) c FROM sfc_review_tags
        WHERE issue IN ({placeholders}) GROUP BY tag ORDER BY c DESC, tag
    """), params).mappings().all()
    types = db.execute(text(f"""
        SELECT review_type, COUNT(*) c FROM sfc_match_reviews
        WHERE issue IN ({placeholders}) GROUP BY review_type
    """), params).mappings().all()
    return {
        "issues": len(issues),
        "tags": [{"tag": t["tag"], "label": _tag_label(t["tag"]), "count": int(t["c"])}
                 for t in tags],
        "types": {t["review_type"]: int(t["c"]) for t in types},
    }


def get_latest_review(issue: str | None = None, _skip_running: bool = False) -> dict:
    _ensure_once()
    issue = issue or latest_drawn_issue()
    if not issue:
        return {"issue": None, "status": "missing", "error": "没有已开奖的期号"}
    with SessionLocal() as db:
        meta = _issue_meta(db, issue)
        ticket = _ticket_from_db(db, issue, "review")
        if not ticket:
            running = _RUNNING.get("issue") == issue
            # 开奖后复盘还没生成/生成失败时，也要让历史页看到当时公布的原票并结算赛果：
            # 否则“未开奖推荐”卡随开奖消失、复盘卡又还没好，票面会出现空窗。
            rows = _match_rows(db, issue)
            try:
                official = official_ticket(issue, rows=rows)
            except Exception as e:
                logger.warning(f"读取已开奖期公共结果失败 issue={issue}: "
                               f"{type(e).__name__}: {e}")
                official = None
            actual = _actual_results(rows)
            matches = [{
                "match_no": int(r["no"]),
                "home": r.get("home"),
                "away": r.get("away"),
                "actual_result": actual[i] if i < len(actual) else None,
                "actual_score": (None if str(r.get("cz_result") or "").strip() == "*"
                                 else r.get("cz_score")),
                "postponed": str(r.get("cz_result") or "").strip() == "*",
            } for i, r in enumerate(rows)]
            return {"issue": issue, "status": "running" if running else "missing",
                    "sale_end": _iso((meta or {}).get("sale_end")),
                    "draw_time": _iso((meta or {}).get("draw_time")),
                    "ticket": None,
                    "official": official,
                    "matches": matches,
                    "stats": {},
                    "error": None if running else "复盘尚未生成"}
        rows = db.execute(text("""
            SELECT match_no, fixture_id, home, away, actual_result, actual_score,
                   top_pick, ticket_selection, review_type, summary, facts_json,
                   llm_model, generated_at
            FROM sfc_match_reviews WHERE issue=:i ORDER BY match_no
        """), {"i": issue}).mappings().all()
        matches = []
        coverage = {"events": 0, "lineups": 0, "statistics": 0, "players": 0}
        for r in rows:
            facts = {}
            try:
                facts = json.loads(r["facts_json"] or "{}")
            except Exception:
                pass
            dq = facts.get("data_quality") or {}
            for k in coverage:
                if dq.get(k):
                    coverage[k] += 1
            tag_rows = db.execute(text("""
                SELECT tag, source FROM sfc_review_tags
                WHERE issue=:i AND match_no=:n ORDER BY tag
            """), {"i": issue, "n": r["match_no"]}).mappings().all()
            matches.append({
                "match_no": r["match_no"],
                "fixture_id": r["fixture_id"],
                "home": r["home"],
                "away": r["away"],
                "actual_result": r["actual_result"],
                "actual_result_label": LABEL.get(r["actual_result"]),
                "actual_score": r["actual_score"],
                "top_pick": r["top_pick"],
                "top_pick_label": LABEL.get(r["top_pick"]),
                "ticket_selection": r["ticket_selection"],
                "ticket_selection_labels": _sel_label(list(r["ticket_selection"] or "")),
                "review_type": r["review_type"],
                "summary": r["summary"],
                "tags": [{"tag": x["tag"], "label": _tag_label(x["tag"]),
                          "source": x["source"]} for x in tag_rows],
                "data_quality": dq,
                "facts_highlights": _fact_highlights(facts),
            })
        stats = _review_stats(db, 30)
    running = _RUNNING.get("issue") == issue
    try:
        official = official_ticket(issue)
    except Exception as e:
        logger.warning(f"读取 SFC 公共结果失败 issue={issue}: {type(e).__name__}: {e}")
        official = None
    return {
        "issue": issue,
        "status": "running" if running else ticket.get("status", "ready"),
        "sale_end": _iso((meta or {}).get("sale_end")),
        "draw_time": _iso((meta or {}).get("draw_time")),
        "ticket": ticket,
        "official": official,
        "matches": matches,
        "stats": stats,
        "facts_coverage": coverage,
        "generated_at": ticket.get("generated_at"),
        "disclaimer": "按赛前收盘赔率回算，不是当时实票；复式覆盖方案不是购彩建议，长期期望为负。",
    }


def get_review_bundle() -> dict:
    """历史页只看“最近已开奖那一期”的收盘赔率复盘；本期复式走 /api/sfc/current。"""
    return {"latest": get_latest_review()}


def list_undrawn_publications(limit: int = 3, now: datetime | None = None) -> list[dict]:
    """未开奖期的“当时公布原票”，给历史页在开奖前回看。

    为什么必须读 sfc_publications 的 payload，而不是重新算：
      · 用户要在开奖前看到我们当时公布的 14 场票，证明不是开奖后照着彩果补的。
      · 只取 publish_at 已到的 ready 行；admin 预览、未公布、已开奖都不算。
      · 只排除【仍在售】的当前期（它由 /api/sfc/current 展示，避免重复）；
        当前期一旦停售，按用户 2026-12-11 口径就要移入历史，必须在这里出现。
    """
    _ensure_once()
    now = now or datetime.now()
    limit = max(1, min(int(limit or 3), 5))
    with SessionLocal() as db:
        current = db.execute(text("""
            SELECT issue FROM sfc_issues
            WHERE COALESCE(lottery_draw_result, '') = ''
              AND sale_end IS NOT NULL
              AND sale_end > :now
            ORDER BY sale_end DESC, issue DESC
            LIMIT 1
        """), {"now": now}).scalar()
        rows = db.execute(text("""
            SELECT i.issue, i.sale_end, i.draw_time,
                   p.publish_at, p.published_at, p.updated_at,
                   p.version, p.source, p.payload_json
            FROM sfc_issues i
            JOIN sfc_publications p ON p.issue = i.issue
            WHERE COALESCE(i.lottery_draw_result, '') = ''
              AND i.sale_end IS NOT NULL
              AND p.status = 'ready'
              AND p.publish_at IS NOT NULL
              AND p.publish_at <= :now
              AND (:current IS NULL OR i.issue <> :current)
            ORDER BY CAST(i.issue AS UNSIGNED) DESC, i.issue DESC
            LIMIT :lim
        """), {"now": now, "current": current, "lim": limit}).mappings().all()

        out = []
        for r in rows:
            try:
                payload = json.loads(r["payload_json"] or "{}")
            except Exception:
                payload = {}
            ticket = payload.get("ticket")
            if not isinstance(ticket, dict) or not ticket.get("per_match"):
                continue
            matches = [{
                "match_no": int(m["no"]),
                "league": m.get("league"),
                "home": m.get("home"),
                "away": m.get("away"),
            } for m in _match_rows(db, r["issue"])]
            out.append({
                "issue": r["issue"],
                "status": "ready",
                "sale_end": _iso(r["sale_end"]),
                "draw_time": _iso(r["draw_time"]),
                "publish_at": _iso(r["publish_at"]),
                "published_at": _iso(r["published_at"]),
                "updated_at": _iso(r["updated_at"]),
                "version": int(r["version"] or 0),
                "source": r["source"],
                "late": bool(payload.get("late")),
                "late_pred_nos": sorted({
                    int(x) for x in (payload.get("late_pred_nos") or [])
                    if str(x).strip().isdigit()}),
                "ticket": _jsonable(ticket),
                "matches": matches,
                "note": "停售前公布的原票，已定版；开奖后进入复盘，不会按赛果修改。",
            })
        return out


# ── 后台生成/定时任务 ───────────────────────────────────────────────────
def _run_review(issue: str):
    try:
        generate_review(issue=issue, force=True, fetch_facts=True, use_llm=True)
    except Exception as e:
        logger.exception(f"SFC 复盘生成失败 issue={issue}: {e}")
    finally:
        with _RUN_LOCK:
            if _RUNNING.get("issue") == issue:
                _RUNNING["issue"] = None
                _RUNNING["started_at"] = None


def start_review_async(issue: str | None = None) -> dict:
    _ensure_once()
    issue = issue or latest_drawn_issue()
    if not issue:
        return {"status": "error", "error": "没有已开奖的期号"}
    with _RUN_LOCK:
        if _RUNNING.get("issue") == issue:
            return {"status": "running", "issue": issue}
        _RUNNING["issue"] = issue
        _RUNNING["started_at"] = time.time()
    t = threading.Thread(target=_run_review, args=(issue,), daemon=True,
                         name=f"sfc-review-{issue}")
    t.start()
    return {"status": "started", "issue": issue}


REVIEW_LOOKBACK_DAYS = 7
REVIEW_CANDIDATE_LIMIT = 5


def _review_complete(db, issue: str) -> bool:
    """ready 复盘存在且口径正确：有原票 → official；无原票 → 收盘赔率回算。

    口径检查放在 Python 里做，不写 MySQL JSON 函数 —— 单测跑的是 SQLite，
    JSON_UNQUOTE/JSON_EXTRACT 在那边不存在，整个巡检会因为查不到表而挂掉。
    """
    t = db.execute(text(
        "SELECT payload_json FROM sfc_tickets "
        "WHERE issue=:i AND kind='review' AND status='ready' LIMIT 1"
    ), {"i": issue}).mappings().first()
    if not t:
        return False
    try:
        basis = (json.loads(t["payload_json"] or "{}")).get("review_basis")
    except (TypeError, ValueError):
        basis = None
    has_official = bool(db.execute(text(
        "SELECT 1 FROM sfc_publications WHERE issue=:i AND status='ready' LIMIT 1"
    ), {"i": issue}).first())
    return (basis == "official") == has_official


def latest_reviewable_issue(limit: int = REVIEW_CANDIDATE_LIMIT,
                            lookback_days: int = REVIEW_LOOKBACK_DAYS) -> str | None:
    """最近可复盘的期：已开奖、14 场彩果有最终裁定（3/1/0 或官方延期*）、
    还没有“口径正确”的 ready 复盘。

    “口径正确”= 有原票时复盘必须基于原票（payload.review_basis=official），
    没有原票时必须是收盘赔率回算。旧版复盘票（无 review_basis）在有原票
    的期次上会被重生成一次，修复 26184 那种“页头错8、复盘错5”的分裂。

    不只看 latest_drawn_issue：如果最新一期有一场延期 1~2 天，它会暂时
    “开奖了但彩果不齐”；等它补齐的同时，更早一期仍然可以复盘。
    只看最近 7 天、最多 5 期，避免把历史欠账一次全翻出来烧 API。
    """
    _ensure_once()
    cutoff = datetime.now() - timedelta(days=max(1, int(lookback_days)))
    with SessionLocal() as db:
        issues = [str(r[0]) for r in db.execute(text("""
            SELECT i.issue FROM sfc_issues i
            WHERE COALESCE(i.lottery_draw_result, '') <> ''
              AND i.sale_end IS NOT NULL AND i.sale_end >= :cutoff
            ORDER BY i.sale_end DESC, i.issue DESC
            LIMIT :n
        """), {"cutoff": cutoff, "n": max(1, int(limit))}).fetchall()]
        for issue in issues:
            if _review_complete(db, issue):
                continue
            rows = _match_rows(db, issue)
            if len(rows) == 14 and _rules_final(rows):
                return issue
    return None


def maybe_start_review_async(issue: str | None = None,
                             error_cooldown_minutes: int = 0) -> dict:
    """检查“已开奖 + 14 场彩果齐 + 还没有 ready 复盘”，满足才真正开跑。

    这是复盘的主触发。不能只靠每天 10:45：官方彩果可能在 11 点甚至更晚才发布，
    到点任务已经空跑过了；赛果同步一落库就触发，才和开奖时间解耦。
    失败（赔率不齐/事实抓不到）会留下 error 票；定时巡检用
    error_cooldown_minutes 防止每 10 分钟重复烧 API。
    """
    _ensure_once()
    issue = issue or latest_reviewable_issue()
    if not issue:
        return {"status": "skipped", "reason": "no_reviewable_issue"}
    with SessionLocal() as db:
        row = db.execute(text(
            "SELECT status, generated_at, payload_json FROM sfc_tickets "
            "WHERE issue=:i AND kind='review' LIMIT 1"), {"i": issue}).mappings().first()
        has_official = bool(db.execute(text(
            "SELECT 1 FROM sfc_publications WHERE issue=:i AND status='ready' LIMIT 1"
        ), {"i": issue}).first())
        if row:
            if row["status"] == "ready":
                try:
                    basis = (json.loads(row.get("payload_json") or "{}")
                             .get("review_basis"))
                except (TypeError, ValueError):
                    basis = None
                if (basis == "official") == has_official:
                    return {"status": "skipped", "reason": "ready", "issue": issue}
            created = _dt(row.get("generated_at"))
            if (row["status"] == "error" and error_cooldown_minutes > 0
                    and created):
                age = datetime.now() - created
                if age < timedelta(minutes=error_cooldown_minutes):
                    return {"status": "skipped", "reason": "error_cooldown",
                            "issue": issue}
        rows = _match_rows(db, issue)
    if len(rows) != 14 or not _rules_final(rows):
        return {"status": "skipped", "reason": "results_incomplete", "issue": issue}
    return start_review_async(issue)


def review_watch_job(db=None) -> dict:
    """每 10 分钟轻量巡检：彩果一旦入库就复盘，不再依赖某个固定钟点。

    开奖时间不固定（10:30、11:00、甚至下午），10:45 只能当兜底。
    这里只在本地库检查，不访问上游；真正拉彩果仍由赛果同步任务负责。
    """
    try:
        r = maybe_start_review_async(error_cooldown_minutes=60)
        if r.get("status") == "started":
            logger.info(f"SFC 复盘巡检触发 issue={r.get('issue')}")
        return r
    except Exception as e:
        logger.warning(f"SFC 复盘巡检失败: {type(e).__name__}: {e}")
        return {"status": "error", "error": f"{type(e).__name__}: {e}"}


def sfc_review_job(db=None):
    """每天 10:45 兜底：补最近可复盘、但还没有 ready 复盘的一期。

    用 latest_reviewable_issue 而不是 latest_drawn_issue：最新一期如果
    有延期场次（彩果 1~2 天才齐），不能把更早一期的复盘也堵住。

    scheduler 的 run_task_with_log 固定以 sync_fn(db) 调用；保留 db=None
    兜底，CLI/测试直接调用时自己开 session。
    """
    try:
        issue = latest_reviewable_issue()
        if not issue:
            return
        own = db is None
        if own:
            db = SessionLocal()
        try:
            # 只把「ready 且口径正确」当完成；missing 允许隔天再试一次
            # （赔率可能后来才补齐），旧口径复盘也交给 generate_review 重生成。
            has = _review_complete(db, issue)
        finally:
            if own:
                db.close()
        if has:
            return
        logger.info(f"SFC 复盘定时任务开始 issue={issue}")
        generate_review(issue=issue, force=False, fetch_facts=True, use_llm=True)
    except Exception as e:
        logger.warning(f"SFC 复盘定时任务失败: {type(e).__name__}: {e}")


def stats(limit: int = 30) -> dict:
    _ensure_once()
    with SessionLocal() as db:
        return _review_stats(db, limit)
