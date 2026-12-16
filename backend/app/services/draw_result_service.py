# -*- coding: utf-8 -*-
"""竞彩 / 胜负14 每期「倒计时开奖」结果快照。

用户口径（2026-12-16）：
  · 一期一行：胜负彩按期号，竞彩按【业务日】（彩民说的“周三的球”，含次日凌晨场）。
  · 存三样：赛果（逐场比分 + 3/1/0）、赛前公布内容、公布内容对赛果的命中。
  · 先只落库，不提供页面/API；以后要回放直接读 draw_results。
  · 只从已有权威表读，不重新算票、不拿收盘赔率补数：
      - SFC 赛果：sfc_issue_matches（体彩 cz_result 优先，fixtures 完场兜底）
      - SFC 公布：sfc_publications.payload_json（停售前公布的原票）
      - JC  赛果：jc_history_matches（体彩官方历史赛果）
      - JC  公布：jc_play_snapshots（赛前 T-30 定版五项卡）
  · 幂等 upsert：同一 (kind, period) 只有一行；赛果一批批到，后到的覆盖同一行。
  · 不调 DeepSeek / API-Football / 体彩上游，只读本机 DB。

为什么竞彩用业务日、而不是开球日：
  竞彩场次号自带星期前缀（周一001），凌晨场次的开球日比销售日晚一天。
  业务日 = 从开球日往前推、最近的那个同星期日期；这样「周三的球」才会
  完整落在一期里。历史赛果表 match_date 存的是开球日，所以必须先回推。

status：
  pending  = 一场赛果都没有
  partial  = 有一部分；业务日已过 2 天仍有取消/延期场次无比分时也定稿落库
  complete = 全部场次都有官方赛果
"""
from __future__ import annotations

import datetime
import json
import re
import threading
from typing import Any

from loguru import logger
from sqlalchemy import text

from app.db.session import SessionLocal
from app.services.jc_history_service import ensure_once as ensure_jc_history
from app.services.jc_play_service import evaluate_plays
from app.services.jc_play_snapshot_service import ensure_table as ensure_jc_snapshot
from app.services.sfc_archive_service import (_row_outcome,
                                              ensure_tables as ensure_sfc_archive)
from app.services.sfc_review_service import ensure_tables as ensure_sfc_review

KIND_SFC = "sfc"
KIND_JC = "jc"
STATUS_PENDING = "pending"
STATUS_PARTIAL = "partial"
STATUS_COMPLETE = "complete"

SFC_RECENT_DAYS = 30          # 定时任务每晚回看：约 12~15 期
JC_RECENT_DAYS = 7            # 竞彩业务日回看：7 天足够覆盖取消/延期补录
JC_GRACE_DAYS = 2             # 业务日过完 2 天还没齐（取消/延期），也定稿落库

_SYM = ("3", "1", "0")
_CN_WEEKDAY = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5,
               "日": 6, "天": 6}
_MATCH_NUM_RE = re.compile(r"^周([一二三四五六日天])(\d+)$")

_DDL = """CREATE TABLE IF NOT EXISTS draw_results (
  id BIGINT AUTO_INCREMENT PRIMARY KEY,
  kind VARCHAR(8) NOT NULL COMMENT 'sfc=胜负14场; jc=竞彩',
  period VARCHAR(32) NOT NULL COMMENT 'sfc=期号; jc=竞彩业务日 YYYY-MM-DD',
  deadline_at DATETIME NULL COMMENT 'sfc=整期停售; jc=最后一档截止/开球',
  draw_at DATETIME NULL COMMENT 'sfc=官方开奖时间; jc=NULL(逐场开奖)',
  match_count INT NOT NULL DEFAULT 0,
  result_count INT NOT NULL DEFAULT 0,
  status VARCHAR(16) NOT NULL DEFAULT 'pending' COMMENT 'pending/partial/complete',
  source VARCHAR(32) NULL COMMENT '公布内容来源: sfc_publications/jc_play_snapshots',
  matches_json LONGTEXT NULL COMMENT '逐场赛果',
  published_json LONGTEXT NULL COMMENT '赛前公布内容',
  hits_json LONGTEXT NULL COMMENT '公布内容对赛果的命中',
  generated_at DATETIME NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY uk_draw_results_kind_period (kind, period),
  KEY ix_draw_results_draw (draw_at),
  KEY ix_draw_results_status (kind, status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='竞彩/胜负14每期开奖结果快照'"""

_ENSURED = False
_ENSURE_LOCK = threading.Lock()

_UPSERT_SQL = text("""
    INSERT INTO draw_results
        (kind, period, deadline_at, draw_at, match_count, result_count,
         status, source, matches_json, published_json, hits_json, generated_at)
    VALUES
        (:kind, :period, :deadline_at, :draw_at, :match_count, :result_count,
         :status, :source, :matches_json, :published_json, :hits_json, :generated_at)
    ON DUPLICATE KEY UPDATE
        deadline_at=VALUES(deadline_at), draw_at=VALUES(draw_at),
        match_count=VALUES(match_count), result_count=VALUES(result_count),
        status=VALUES(status), source=VALUES(source),
        matches_json=VALUES(matches_json), published_json=VALUES(published_json),
        hits_json=VALUES(hits_json), generated_at=VALUES(generated_at)
""")


def ensure_tables() -> None:
    """幂等建表（含依赖表）。用 raw DDL，不引入 Alembic（项目统一约定）。

    相关表可能还没被别的任务建出来（例如刚部署、SFC 页没人打开），
    所以第一次调用时把 SFC 存档/公布、竞彩快照/历史表一并 ensure 一次。
    """
    global _ENSURED
    if _ENSURED:
        return
    with _ENSURE_LOCK:
        if _ENSURED:
            return
        ensure_sfc_archive()
        ensure_sfc_review()
        db = SessionLocal()
        try:
            ensure_jc_snapshot(db)
            ensure_jc_history(db)
            db.execute(text(_DDL))
            db.commit()
            _ENSURED = True
        finally:
            db.close()


def _jsonable(v):
    """Decimal/date/datetime -> 原生类型，避免 json.dumps 炸掉。"""
    if isinstance(v, dict):
        return {str(k): _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    if isinstance(v, datetime.datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, datetime.date):
        return v.strftime("%Y-%m-%d")
    if hasattr(v, "as_tuple"):          # Decimal
        return float(v)
    return v


def _json(v) -> str:
    return json.dumps(_jsonable(v), ensure_ascii=False)


def _iso(v) -> str | None:
    if not v:
        return None
    if isinstance(v, datetime.datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    return str(v)


def _date(v) -> datetime.date | None:
    if isinstance(v, datetime.datetime):
        return v.date()
    if isinstance(v, datetime.date):
        return v
    s = str(v or "").strip()
    if not s:
        return None
    try:
        return datetime.date.fromisoformat(s[:10])
    except ValueError:
        return None


def _dt(v) -> datetime.datetime | None:
    if isinstance(v, datetime.datetime):
        return v
    if isinstance(v, datetime.date):
        return datetime.datetime.combine(v, datetime.time())
    s = str(v or "").strip().replace("T", " ")
    if not s:
        return None
    for fmt, n in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16),
                   ("%Y-%m-%d", 10)):
        try:
            return datetime.datetime.strptime(s[:n], fmt)
        except ValueError:
            continue
    return None


def _parse_json(s) -> Any:
    try:
        return json.loads(s or "{}")
    except (TypeError, ValueError):
        return {}


def business_date(match_date, match_num) -> datetime.date | None:
    """竞彩开球日 + 场次号 -> 竞彩业务日。

    场次号前缀（周一..周日）就是业务日的星期；从开球日往前推到最近的那个
    同星期日期。实测 8.4 万场里 delta 只有 0 或 1 天，没有更远的跨周。
    """
    d = _date(match_date)
    m = _MATCH_NUM_RE.match(str(match_num or "").strip())
    if d is None or not m:
        return d
    wd = _CN_WEEKDAY[m.group(1)]
    return d - datetime.timedelta(days=(d.weekday() - wd) % 7)


def _status(match_count: int, result_count: int) -> str:
    if not match_count or not result_count:
        return STATUS_PENDING
    return STATUS_COMPLETE if result_count == match_count else STATUS_PARTIAL


def _draw_symbols(raw) -> list[str | None]:
    """官方开奖号原文 -> 14 个 3/1/0/*（坏位置留 None，别让后面的号错位）。"""
    s = str(raw or "").strip()
    if not s:
        return []
    return [x if x in ("3", "1", "0", "*") else None
            for x in re.split(r"[\s,]+", s)]


# ── 胜负14 ─────────────────────────────────────────────────────────────
def _sfc_publication(db, issue: str) -> dict | None:
    row = db.execute(text("""
        SELECT issue, status, source, version, publish_at, published_at,
               payload_json
        FROM sfc_publications WHERE issue=:i
    """), {"i": issue}).mappings().first()
    return dict(row) if row else None


def _sfc_published(pub: dict | None) -> dict:
    if not pub:
        return {"available": False, "origin": "sfc_publications",
                "note": "no_publication"}
    payload = _parse_json(pub.get("payload_json"))
    ticket = payload.get("ticket") if isinstance(payload, dict) else None
    if pub.get("status") != "ready" or not isinstance(ticket, dict) \
            or not ticket.get("per_match"):
        return {"available": False, "origin": "sfc_publications",
                "note": "publication_not_ready",
                "status": pub.get("status"),
                "version": pub.get("version")}
    return {
        "available": True,
        "origin": "sfc_publications",
        "status": pub.get("status"),
        "source": pub.get("source"),
        "version": int(pub.get("version") or 0),
        "publish_at": _iso(pub.get("publish_at")),
        "published_at": _iso(pub.get("published_at")),
        "late": bool(payload.get("late")),
        "payload": payload,
    }


def _sfc_hits(published: dict, actual: list[str | None]) -> dict:
    """公布票面覆盖 vs 官方彩果。只认 3/1/0；* 和未开奖场次不算命中。"""
    if not published.get("available"):
        return {"available": False, "basis": "published_ticket"}
    ticket = (published.get("payload") or {}).get("ticket") or {}
    pm_by_no = {}
    for pm in ticket.get("per_match") or []:
        try:
            pm_by_no[int(pm.get("match_no"))] = pm
        except (TypeError, ValueError):
            continue
    rows = []
    hit_nos, miss_nos = [], []
    known = True
    for i, act in enumerate(actual):
        no = i + 1
        pm = pm_by_no.get(no)
        selection = [str(x) for x in (pm or {}).get("selection") or []]
        hit = None if (act not in _SYM or not selection) else act in selection
        if act not in _SYM:
            known = False
        if hit is True:
            hit_nos.append(no)
        elif hit is False:
            miss_nos.append(no)
        rows.append({"match_no": no, "selection": selection,
                     "actual": act, "hit": hit})
    return {
        "available": True,
        "basis": "published_ticket",
        "version": published.get("version"),
        "actual_hits": len(hit_nos) if known else None,
        "hit_nos": hit_nos,
        "miss_nos": miss_nos,
        "notes": ticket.get("notes"),
        "cost": ticket.get("cost"),
        "expected_hits": ticket.get("expected_hits"),
        "p_all": published.get("payload", {}).get("p_all")
                or ticket.get("p_all"),
        "per_match": rows,
    }


def build_sfc_row(meta: dict, rows: list[dict], pub: dict | None,
                  now: datetime.datetime | None = None) -> dict | None:
    """纯函数：把一期 SFC 的 meta/场次/公布行组成 draw_results 的一行。"""
    if not rows:
        return None
    prepared = [dict(r) for r in rows]
    symbols = _draw_symbols(meta.get("lottery_draw_result"))
    for i, r in enumerate(prepared):
        if not str(r.get("cz_result") or "").strip() \
                and i < len(symbols) and symbols[i]:
            r["cz_result"] = symbols[i]

    matches, outcomes = [], []
    for r in prepared:
        o = _row_outcome(r)
        outcomes.append(o)
        matches.append({
            "no": int(r.get("no") or 0),
            "fixture_id": r.get("fixture_id"),
            "league": r.get("league"),
            "home": r.get("home"),
            "away": r.get("away"),
            "match_date": r.get("match_date"),
            "kickoff_at": _iso(r.get("kickoff_at")),
            "result": o.get("result"),
            "result_src": o.get("src"),
            "score": o.get("score"),
            "cz_result": r.get("cz_result"),
            "cz_score": r.get("cz_score"),
            "cz_half_score": r.get("cz_half_score"),
            "status_short": r.get("status_short"),
        })
    matches.sort(key=lambda m: m["no"])
    outcomes = [o for _, o in sorted(zip([int(r.get("no") or 0) for r in prepared],
                                         outcomes), key=lambda x: x[0])]
    actual = [o["result"] if o.get("result") in _SYM else None
              for o in outcomes]
    published = _sfc_published(pub)
    result_count = sum(1 for m in matches if m.get("result"))
    deadline = meta.get("sale_end")
    return {
        "kind": KIND_SFC,
        "period": str(meta.get("issue") or ""),
        "deadline_at": _dt(deadline),
        "draw_at": _dt(meta.get("draw_time")),
        "match_count": len(matches),
        "result_count": result_count,
        "status": _status(len(matches), result_count),
        "source": "sfc_publications" if published.get("available") else None,
        "matches": matches,
        "published": published,
        "hits": _sfc_hits(published, actual),
        "generated_at": now or datetime.datetime.now(),
    }


def _read_sfc_issue(db, issue: str) -> tuple[dict | None, list[dict], dict | None]:
    meta = db.execute(text("""
        SELECT issue, lottery_name, sale_end, draw_time, lottery_draw_result,
               total_count
        FROM sfc_issues WHERE issue=:i
    """), {"i": issue}).mappings().first()
    if not meta:
        return None, [], None
    rows = [dict(r) for r in db.execute(text("""
        SELECT m.no, m.fixture_id, m.league, m.home, m.away, m.match_date,
               m.kickoff_at, m.cz_result, m.cz_score, m.cz_half_score,
               f.status_short, f.goals_home, f.goals_away,
               f.fulltime_home, f.fulltime_away
        FROM sfc_issue_matches m
        LEFT JOIN fixtures f ON f.id = m.fixture_id
        WHERE m.issue=:i
        ORDER BY m.no
    """), {"i": issue}).mappings().all()]
    return dict(meta), rows, _sfc_publication(db, issue)


def _write_row(db, row: dict) -> None:
    db.execute(_UPSERT_SQL, {
        "kind": row["kind"], "period": row["period"],
        "deadline_at": row["deadline_at"], "draw_at": row["draw_at"],
        "match_count": row["match_count"], "result_count": row["result_count"],
        "status": row["status"], "source": row["source"],
        "matches_json": _json(row["matches"]),
        "published_json": _json(row["published"]),
        "hits_json": _json(row["hits"]),
        "generated_at": row["generated_at"],
    })


def sync_sfc_issue(issue: str, db=None) -> dict | None:
    """落一期 SFC。返回写入行；期号/场次不存在返回 None。

    定时任务只对官方已开奖的期调用；CLI 显式指定时也允许先落 pending 行。
    """
    ensure_tables()
    own = db is None
    db = db or SessionLocal()
    try:
        meta, rows, pub = _read_sfc_issue(db, issue)
        if not meta or not rows:
            return None
        row = build_sfc_row(meta, rows, pub)
        if not row:
            return None
        _write_row(db, row)
        db.commit()
        return row
    finally:
        if own:
            db.close()


# ── 竞彩 ───────────────────────────────────────────────────────────────
def _snapshot_rows(db, periods: list[str]) -> dict[str, dict[str, dict]]:
    """业务日 -> {match_num: 第一张 T-30 定版}。同一场只认最早那张。

    🔴 快照表历史上同时出现过「match_date=业务日」和「match_date=开球日」两种行，
    所以不能只按 match_date 取。用 kickoff 回推业务日（与历史页统计同一口径），
    两种行都会落到正确的业务日，再按 id 取第一张。
    """
    if not periods:
        return {}
    wanted = set(periods)
    ph = ",".join(f":p{i}" for i in range(len(periods)))
    rows = db.execute(text(f"""
        SELECT match_date, match_num, fixture_id, league, home, away, kickoff,
               cutoff_at, source, frozen_at, plays_json
        FROM jc_play_snapshots
        WHERE match_date IN ({ph}) OR DATE(kickoff) IN ({ph})
        ORDER BY id
    """), {f"p{i}": p for i, p in enumerate(periods)}).mappings().all()
    out: dict[str, dict[str, dict]] = {}
    for r in rows:
        num = str(r["match_num"] or "").strip()
        if not num:
            continue
        eff = _date(r["kickoff"]) or _date(r["match_date"])
        bd = business_date(eff, num)
        if bd is None:
            continue
        period = bd.isoformat()
        if period not in wanted:
            continue
        bucket = out.setdefault(period, {})
        if num in bucket:
            continue
        plays = _parse_json(r["plays_json"])
        if not isinstance(plays, dict) or not plays.get("had"):
            continue
        bucket[num] = {
            "match_num": num,
            "fixture_id": r["fixture_id"],
            "league": r["league"],
            "home": r["home"],
            "away": r["away"],
            "kickoff": _iso(r["kickoff"]),
            "cutoff_at": _iso(r["cutoff_at"]),
            "source": r["source"],
            "frozen_at": _iso(r["frozen_at"]),
            "plays": plays,
        }
    return out


def _jc_published(snaps: dict[str, dict]) -> dict:
    if not snaps:
        return {"available": False, "origin": "jc_play_snapshots",
                "note": "no_frozen_snapshot", "matches": []}
    matches = [snaps[k] for k in sorted(snaps, key=_num_order)]
    return {
        "available": True,
        "origin": "jc_play_snapshots",
        "basis": "t30_frozen",
        "count": len(matches),
        "matches": matches,
    }


def _num_order(num: str) -> tuple[int, str]:
    m = re.search(r"(\d+)$", str(num or ""))
    return (int(m.group(1)) if m else 10 ** 6, str(num or ""))


def _jc_hits(rows: list[dict], snaps: dict[str, dict]) -> dict:
    """T-30 定版五项卡 vs 官方赛果；没有定版的场次不计入分母。"""
    by_num = {str(r.get("match_num") or "").strip(): r for r in rows}
    play_keys = ("had", "hhad", "ttg", "crs", "hafu")
    by_play = {k: {"n": 0, "hits": 0} for k in play_keys}
    full = {"n": 0, "hits": 0}
    detail = []
    for num in sorted(snaps, key=_num_order):
        snap = snaps[num]
        hist = by_num.get(num)
        if not hist:
            continue
        ev = evaluate_plays(snap["plays"],
                            score=hist.get("score"),
                            half_score=hist.get("half_score"),
                            actual_result=hist.get("result"))
        detail.append({"match_num": num, "eval": ev})
        for k in play_keys:
            v = (ev.get("hits") or {}).get(k)
            if v is not None:
                by_play[k]["n"] += 1
                by_play[k]["hits"] += int(v)
        if ev.get("evaluated") == len(play_keys) and ev.get("covered") is not None:
            full["n"] += 1
            full["hits"] += 1 if int(ev["covered"]) == len(play_keys) else 0
    settled = [d for d in detail if (d["eval"].get("evaluated") or 0) > 0]
    return {
        "available": bool(detail),
        "basis": "t30_frozen",
        "evaluated": len(settled),
        "by_play": by_play,
        "full_covered": full,
        "matches": detail,
    }


def build_jc_row(period: datetime.date | str, rows: list[dict],
                 snaps: dict[str, dict],
                 now: datetime.datetime | None = None) -> dict | None:
    """纯函数：一个竞彩业务日的赛果 + T-30 定版 + 命中。"""
    if not rows:
        return None
    p = _date(period)
    matches = []
    for r in rows:
        matches.append({
            "match_num": str(r.get("match_num") or "").strip(),
            "match_id": r.get("match_id"),
            "league": r.get("league"),
            "home": r.get("home"),
            "away": r.get("away"),
            "match_date": _iso(r.get("match_date")),
            "score": r.get("score"),
            "half_score": r.get("half_score"),
            "result": r.get("result"),
            "win_flag": r.get("win_flag"),
        })
    matches.sort(key=lambda m: _num_order(m["match_num"]))
    published = _jc_published(snaps)
    result_count = sum(1 for m in matches if m.get("result"))
    deadline = None
    for snap in snaps.values():
        c = _dt(snap.get("cutoff_at"))
        if c and (deadline is None or c > deadline):
            deadline = c
    return {
        "kind": KIND_JC,
        "period": p.isoformat() if p else str(period),
        "deadline_at": deadline,
        "draw_at": None,
        "match_count": len(matches),
        "result_count": result_count,
        "status": _status(len(matches), result_count),
        "source": "jc_play_snapshots" if published.get("available") else None,
        "matches": matches,
        "published": published,
        "hits": _jc_hits(matches, snaps),
        "generated_at": now or datetime.datetime.now(),
    }


def _read_jc_rows(db, start: datetime.date, end: datetime.date) -> list[dict]:
    rows = db.execute(text("""
        SELECT match_id, match_date, match_num, league, home, away,
               score, half_score, result, win_flag
        FROM jc_history_matches
        WHERE match_date BETWEEN :a AND :b
        ORDER BY match_date, match_num
    """), {"a": start, "b": end}).mappings().all()
    return [dict(r) for r in rows]


def sync_jc_period(period: datetime.date | str, db=None,
                   all_rows: list[dict] | None = None) -> dict | None:
    """落一个竞彩业务日。rows 可由调用方预载，避免重复查。"""
    ensure_tables()
    p = _date(period)
    if p is None:
        return None
    own = db is None
    db = db or SessionLocal()
    try:
        rows = all_rows
        if rows is None:
            # 凌晨场次开球日 = 业务日 + 1；多取一天，别漏掉「周三的球」里的周四凌晨场。
            raw = _read_jc_rows(db, p, p + datetime.timedelta(days=1))
            rows = [r for r in raw if business_date(r["match_date"],
                                                    r["match_num"]) == p]
        if not rows:
            return None
        snaps = _snapshot_rows(db, [p.isoformat()]).get(p.isoformat(), {})
        row = build_jc_row(p, rows, snaps)
        if not row:
            return None
        _write_row(db, row)
        db.commit()
        return row
    finally:
        if own:
            db.close()


# ── 定时任务入口 ───────────────────────────────────────────────────────
def sync_recent(days_sfc: int = SFC_RECENT_DAYS,
                days_jc: int = JC_RECENT_DAYS,
                now: datetime.datetime | None = None) -> dict:
    """回看最近一段：SFC 只碰官方已开奖的期；JC 按业务日整批重建。"""
    ensure_tables()
    now = now or datetime.datetime.now()
    today = now.date()
    stats = {"sfc": {"issues": 0, "written": 0, "skipped": 0},
             "jc": {"periods": 0, "written": 0, "skipped": 0}}
    db = SessionLocal()
    try:
        since = (now - datetime.timedelta(days=max(1, int(days_sfc))))
        meta_rows = db.execute(text("""
            SELECT issue FROM sfc_issues
            WHERE COALESCE(lottery_draw_result, '') <> ''
              AND COALESCE(draw_time, sale_end) >= :since
            ORDER BY sale_end DESC, issue DESC
        """), {"since": since}).scalars().all()
        # 已落库但还没齐的期，即使滑出窗口也继续补，避免永远停在 partial。
        pending = db.execute(text("""
            SELECT period FROM draw_results
            WHERE kind=:k AND status <> :done
            ORDER BY period DESC LIMIT 100
        """), {"k": KIND_SFC, "done": STATUS_COMPLETE}).scalars().all()
        issues = list(dict.fromkeys([*meta_rows, *pending]))
        stats["sfc"]["issues"] = len(issues)
        for issue in issues:
            meta, rows, pub = _read_sfc_issue(db, issue)
            if not meta or not rows:
                stats["sfc"]["skipped"] += 1
                continue
            row = build_sfc_row(meta, rows, pub, now=now)
            if not row:
                stats["sfc"]["skipped"] += 1
                continue
            _write_row(db, row)
            stats["sfc"]["written"] += 1
        db.commit()

        # JC：先把最近窗口的场次一次读出来，再按业务日分组，避免逐日查。
        jc_start = today - datetime.timedelta(days=max(1, int(days_jc)) + 2)
        raw = _read_jc_rows(db, jc_start, today)
        by_period: dict[datetime.date, list[dict]] = {}
        for r in raw:
            p = business_date(r["match_date"], r["match_num"])
            if p is None or p < jc_start or p > today:
                continue
            by_period.setdefault(p, []).append(r)
        # 表里已有的期也要参与：可能有取消/延期场次，后来才补上结果。
        existing = {str(p): s for p, s in db.execute(text("""
            SELECT period, status FROM draw_results
            WHERE kind=:k AND period >= :since
        """), {"k": KIND_JC, "since": jc_start.isoformat()}).all()}
        for p in [x for x in existing if x not in
                  {q.isoformat() for q in by_period}]:
            d = _date(p)
            if d is None:
                continue
            rows = [r for r in _read_jc_rows(db, d, d + datetime.timedelta(days=1))
                    if business_date(r["match_date"], r["match_num"]) == d]
            if rows:
                by_period[d] = rows

        periods = sorted(by_period)
        stats["jc"]["periods"] = len(periods)
        for p in periods:
            rows = by_period[p]
            snaps = _snapshot_rows(db, [p.isoformat()]).get(p.isoformat(), {})
            row = build_jc_row(p, rows, snaps, now=now)
            if not row:
                stats["jc"]["skipped"] += 1
                continue
            # 「结果齐后再落库」：没齐的新期先不写；业务日过完 2 天仍有
            # 取消/延期（永远没有比分）时定稿落库，不给历史留窟窿。
            exists = p.isoformat() in existing
            final = row["status"] == STATUS_COMPLETE or \
                p <= today - datetime.timedelta(days=JC_GRACE_DAYS)
            if not final and not exists:
                stats["jc"]["skipped"] += 1
                continue
            _write_row(db, row)
            stats["jc"]["written"] += 1
        db.commit()
    finally:
        db.close()
    return stats


def draw_result_job(db=None) -> dict:
    """scheduler 入口：每 10 分钟扫一次，开奖/赛果出来就落库。"""
    r = sync_recent()
    logger.info(f"开奖结果落库: SFC {r['sfc']['written']}/{r['sfc']['issues']} 期, "
                f"JC {r['jc']['written']}/{r['jc']['periods']} 个业务日")
    return r
