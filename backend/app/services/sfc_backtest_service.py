# -*- coding: utf-8 -*-
"""胜负14历史回测：用赛前收盘赔率复算一张 ¥128~¥512 的复式票，再对彩果。

为什么单独做：
  · 26181 这类期次生产上根本没有 publication（当时只预测了 8/14），
    历史页不能因此永远空白，也不能事后补一条假的“赛前原票”。
  · 历史库里还有大量期次有完整的体彩/庄家收盘赔率，足以按同一算法复算票面。

红线：
  · 只做【回测复算】，不是当时公布的原票；API/UI 必须明确标注。
  · 只允许整体一套赛前收盘口径：had_* 14/14 → mkt_* 14/14 → Pinnacle 14/14；
    缺一场就返回数据不全，绝不拿缺数据的场次凑票。
  · 不展示奖金收益。历史奖金是“实际中奖注数”的单价，复式票一次中 243 注会
    把奖金相乘，那个数没有扣自稀释，不能当 ROI；H0-2 的结论仍然是长期负期望。
  · 已有 status=ready 的 publication 的期次直接跳过：官方原票优先，不拿回测
    在同一张历史卡里制造第二张“票”。
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from loguru import logger
from sqlalchemy import text

from app.db.session import SessionLocal
from app.services import sfc_review_service as review

KIND = "backtest"
LABEL = "回测复算（非当时公布）"
SOURCE_LABEL = {
    "jc": "体彩收盘赔率",
    "mkt": "庄家收盘赔率",
    "pinnacle": "Pinnacle 收盘赔率",
}
NOTE = ("按赛前收盘赔率回算的本期复式票面；开奖后按赛果逐场复盘。"
        "只核对命中场数，不按历史奖金折算收益（复式一次中多注会放大奖金，"
        "且没有扣自稀释）。")


def _iso(v) -> str | None:
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    return str(v) if v else None


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _full_odds(rows: list[dict], prefix: str) -> int:
    return sum(1 for r in rows
               if all(r.get(f"{prefix}_{x}") is not None for x in ("h", "d", "a")))


def _source_ready(rows: list[dict]) -> tuple[str | None, int]:
    """不碰网络时哪套口径是齐的；返回 (src, coverage)。"""
    if len(rows) == 14:
        if _full_odds(rows, "had") == 14:
            return "jc", 14
        if _full_odds(rows, "mkt") == 14:
            return "mkt", 14
    return None, max((_full_odds(rows, "had"), _full_odds(rows, "mkt")), default=0)


def _data_gap(rows: list[dict]) -> dict:
    """没有回测行时，给 UI 一个诚实的“为什么没有”。"""
    n = len(rows)
    had_n = _full_odds(rows, "had") if n else 0
    mkt_n = _full_odds(rows, "mkt") if n else 0
    src, coverage = _source_ready(rows)
    def _one(r, prefix):
        return all(r.get(f"{prefix}_{x}") is not None for x in ("h", "d", "a"))

    # 一场只要体彩或庄家任意一套齐全就不算“缺”；两套都没有才列出来。
    missing_nos = [int(r["no"]) for r in rows
                   if not (_one(r, "had") or _one(r, "mkt"))]
    if n != 14:
        return {"status": "missing", "coverage": n, "missing_nos": missing_nos,
                "error": f"本期只有 {n} 场存档，无法复算 14 场票面"}
    if src:
        return {"status": "pending", "coverage": 14, "missing_nos": [],
                "error": "赛前赔率齐全，回测票面尚未生成"}
    return {"status": "missing", "coverage": coverage,
            "missing_nos": missing_nos,
            "error": f"赛前 14 场赔率不全（体彩 {had_n}/14、庄家 {mkt_n}/14），"
                     f"无法复算；不拿缺数据的场次凑票"}


def _official_ready(db, issue: str) -> bool:
    try:
        return bool(db.execute(text("""
            SELECT 1 FROM sfc_publications
            WHERE issue=:i AND status='ready' LIMIT 1
        """), {"i": issue}).first())
    except Exception as e:
        logger.debug(f"检查 publication 失败 issue={issue}: {e}")
        return False


def _stored_row(db, issue: str) -> dict | None:
    r = db.execute(text("""
        SELECT issue, status, notes, cost, face, n_double, n_triple, n_single,
               expected_hits, actual_hits, prize_level, prize_amount,
               odds_src, odds_coverage, error, payload_json, generated_at
        FROM sfc_tickets
        WHERE issue=:i AND kind='backtest' LIMIT 1
    """), {"i": issue}).mappings().first()
    return dict(r) if r else None


def _actual_from_rows(rows: list[dict]) -> list[str | None]:
    """优先用 archive 已经判好的官方彩果；没有 _picks 就退回 cz_result。"""
    out = []
    for r in rows:
        p = r.get("_picks") or {}
        o = p.get("_outcome") or {}
        v = o.get("result") if o else r.get("cz_result")
        v = str(v or "").strip()
        out.append(v if v in ("3", "1", "0") else None)
    return out


def _settle_stored(row: dict, rows: list[dict]) -> dict:
    """读的时候按当前彩果重新结算，避免“建票时未开奖，开奖后仍显示待开奖”。"""
    try:
        payload = json.loads(row.get("payload_json") or "{}")
    except Exception:
        payload = {}
    per_match = payload.get("per_match")
    if not per_match or len(per_match) != 14:
        return {"actual_hits": row.get("actual_hits"),
                "prize_level": row.get("prize_level"), "settled": False}
    actual = _actual_from_rows(rows)
    # _settle 对空列表会算成 0 场，必须在入口挡住“没有行”的调用。
    if len(actual) != 14:
        return {"actual_hits": row.get("actual_hits"),
                "prize_level": row.get("prize_level"), "settled": False}
    # 金额不参与页面展示；传 None 也能得到“未中奖/二等奖 N 注”的奖级。
    return review._settle(
        {"notes": int(row.get("notes") or 0), "per_match": per_match},
        actual, None, None)


def _summary(row: dict, rows: list[dict] | None = None,
             official: bool = False) -> dict:
    if official:
        return {"status": "official", "label": LABEL, "note": NOTE,
                "error": None, "source": None, "source_label": None,
                "missing_nos": []}
    settle = _settle_stored(row, rows or [])
    src = row.get("odds_src")
    return {
        "status": row.get("status") or "ready",
        "label": LABEL,
        "source": src,
        "source_label": SOURCE_LABEL.get(src, "赛前收盘赔率"),
        "notes": int(row.get("notes") or 0),
        "cost": int(row.get("cost") or 0),
        "face": row.get("face") or "",
        "n_double": int(row.get("n_double") or 0),
        "n_triple": int(row.get("n_triple") or 0),
        "n_single": int(row.get("n_single") or 0),
        "expected_hits": _num(row.get("expected_hits")),
        "actual_hits": settle.get("actual_hits"),
        "prize_level": settle.get("prize_level"),
        "coverage": int(row.get("odds_coverage") or 0),
        "missing_nos": [],
        "error": row.get("error"),
        "generated_at": _iso(row.get("generated_at")),
        "note": NOTE,
    }


def summary_for_issue(issue: str, rows: list[dict], meta: dict | None = None,
                      ticket_row: dict | None = None,
                      official: bool = False) -> dict:
    """给 archive 页用的纯读摘要；不建票、不调 API。"""
    if official:
        return _summary({}, rows, official=True)
    if ticket_row:
        return _summary(ticket_row, rows)
    return {**_data_gap(rows), "label": LABEL, "note": NOTE}


def build_issue(issue: str, allow_api: bool = False, force: bool = False,
                rows: list[dict] | None = None) -> dict:
    """复算并落库一期。allow_api=True 时允许补 Pinnacle（最多 14 次请求）。"""
    review._ensure_once()
    with SessionLocal() as db:
        if _official_ready(db, issue):
            return {"issue": issue, "status": "official", "label": LABEL,
                    "error": None}
        existing = _stored_row(db, issue)
        if rows is None:
            rows = review._match_rows(db, issue)
        if existing and existing.get("status") == "ready" and not force:
            return {"issue": issue, **_summary(existing, rows)}
        meta = review._issue_meta(db, issue)

    if not meta:
        return {"issue": issue, "status": "missing", "label": LABEL,
                "error": "期号不存在"}
    if len(rows) != 14:
        return {"issue": issue, "status": "missing", "label": LABEL,
                **_data_gap(rows)}

    odds = review.load_closing_odds(issue, rows, allow_api=allow_api)
    if not odds.get("probs"):
        gap = _data_gap(rows)
        # 有 Pinnacle 机会但这次没抓/抓失败时，保留“赔率不全”的原因；
        # 不能把 API 失败说成“数据库没有赔率”。
        err = odds.get("error") or gap.get("error")
        return {"issue": issue, "status": "missing", "label": LABEL,
                "coverage": odds.get("coverage") or gap.get("coverage"),
                "missing_nos": odds.get("missing_nos") or gap.get("missing_nos") or [],
                "error": err}

    ticket = review.build_ticket(odds["probs"])
    with SessionLocal() as db:
        first, second = review._prize_amounts(db, issue)
    row = review._ticket_row(issue, KIND, ticket, odds,
                             review._actual_results(rows), first, second,
                             status="ready")
    review._save_ticket(row)
    return {"issue": issue, **_summary(row, rows)}


def _closed_issues(db, only_ready_odds: bool = True) -> list[str]:
    """已停售/已开奖、14 场齐全、且没有官方 ready publication 的期号。"""
    cond = """
        i.sale_end IS NOT NULL AND i.sale_end <= NOW()
        AND (SELECT COUNT(*) FROM sfc_issue_matches m WHERE m.issue=i.issue) = 14
        AND NOT EXISTS (SELECT 1 FROM sfc_publications p
                        WHERE p.issue=i.issue AND p.status='ready')
    """
    if only_ready_odds:
        cond += """
        AND EXISTS (
          SELECT 1 FROM sfc_issue_matches m WHERE m.issue=i.issue
          GROUP BY m.issue
          HAVING SUM(m.had_h IS NOT NULL AND m.had_d IS NOT NULL AND m.had_a IS NOT NULL)=14
              OR SUM(m.mkt_h IS NOT NULL AND m.mkt_d IS NOT NULL AND m.mkt_a IS NOT NULL)=14
        )
        """
    return [str(r[0]) for r in db.execute(text(
        f"SELECT i.issue FROM sfc_issues i WHERE {cond} "
        "ORDER BY CAST(i.issue AS UNSIGNED) DESC")).fetchall()]


def build_all(allow_api: bool = False, force: bool = False,
              only_ready_odds: bool = True) -> dict:
    """批量复算。默认只跑数据库里已有完整收盘赔率的期次，不烧 API 额度。"""
    review._ensure_once()
    with SessionLocal() as db:
        issues = _closed_issues(db, only_ready_odds=only_ready_odds)

    out = {"total": len(issues), "built": 0, "skipped": 0,
           "failed": 0, "results": []}
    for issue in issues:
        try:
            r = build_issue(issue, allow_api=allow_api, force=force)
        except Exception as e:
            logger.warning(f"回测 {issue} 失败: {type(e).__name__}: {e}")
            out["failed"] += 1
            out["results"].append({"issue": issue, "status": "error",
                                   "error": f"{type(e).__name__}: {e}"})
            continue
        st = r.get("status")
        if st in ("ready", "official"):
            out["built" if st == "ready" else "skipped"] += 1
        elif st == "pending":
            out["skipped"] += 1
        else:
            out["failed"] += 1
        out["results"].append(r)
    return out


def build_recent(n: int = 10, allow_api: bool = True, force: bool = False) -> dict:
    """只跑最近 n 期已停售期。allow_api=True 用于 26181/26179 这类缺体彩盘、
    但 14 场都有 fixture_id 的期次补 Pinnacle。"""
    review._ensure_once()
    with SessionLocal() as db:
        issues = _closed_issues(db, only_ready_odds=False)[:max(1, int(n))]
    out = {"total": len(issues), "built": 0, "skipped": 0,
           "failed": 0, "results": []}
    for issue in issues:
        try:
            r = build_issue(issue, allow_api=allow_api, force=force)
        except Exception as e:
            logger.warning(f"回测 {issue} 失败: {type(e).__name__}: {e}")
            out["failed"] += 1
            out["results"].append({"issue": issue, "status": "error",
                                   "error": f"{type(e).__name__}: {e}"})
            continue
        st = r.get("status")
        if st == "ready":
            out["built"] += 1
        elif st in ("official", "pending"):
            out["skipped"] += 1
        else:
            out["failed"] += 1
        out["results"].append(r)
    return out


def stats(limit: int | None = None) -> dict:
    """回测概览。只报覆盖场数，不报奖金/ROI。"""
    review._ensure_once()
    with SessionLocal() as db:
        rows = db.execute(text("""
            SELECT odds_src AS source, status, expected_hits, actual_hits
            FROM sfc_tickets WHERE kind='backtest'
        """)).mappings().all()
    total = len(rows)
    ready = sum(1 for r in rows if r["status"] == "ready")
    settled = [r for r in rows if r["actual_hits"] is not None]
    hits = {}
    for r in settled:
        k = int(r["actual_hits"])
        hits[k] = hits.get(k, 0) + 1
    exp = [float(r["expected_hits"]) for r in rows
           if r["expected_hits"] is not None]
    act = [float(r["actual_hits"]) for r in settled]
    src = {}
    for r in rows:
        src[r["source"] or "-"] = src.get(r["source"] or "-", 0) + 1
    return {
        "total": total, "ready": ready, "settled": len(settled),
        "sources": src, "hits": dict(sorted(hits.items())),
        "avg_expected_hits": round(sum(exp) / len(exp), 3) if exp else None,
        "avg_actual_hits": round(sum(act) / len(act), 3) if act else None,
        "note": "只统计命中场数；不把历史奖金相乘当 ROI（未扣自稀释，H0-2 仍为负期望）",
    }
