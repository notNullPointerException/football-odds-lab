# -*- coding: utf-8 -*-
"""竞彩单场五项玩法的 T-30 定版快照。

为什么要有这张表：单场预测是动态计算的，同一场比赛在停售前不同时刻点进去，
盘口/伤停补全程度不同，五项概率会变。用户要求「按每场截止投注前半小时定版」，
历史页按定版卡统计并打勾 —— 那就必须在 T-30 把那一刻的画面落库，不能靠读时重算。

口径：
  · cutoff = min(上游场次 poolCloseDate/Time, 开球时间, 竞彩整批销售窗口停售)：
      开球早于整批停售 → 卖到开球；开球晚于整批停售（凌晨场）→ 整批窗口先关。
      整批停售按业务日：周一至周五 22:00，周六/日 23:00；
  · freeze_at = cutoff - 30 分钟；只在 [freeze_at, cutoff) 窗口内冻结；
  · 只插不改：同一个 (竞彩业务日, match_num) 永远保留第一次定版；
    🔴 落键用竞彩业务日，与线上已有快照一致：统计「昨日」按业务日，
       一个业务日就是彩民说的「周三的球」（含次日凌晨开球）。
       但历史赛果 jc_history_matches.match_date 是开球日，join 必须用 kickoff 回推；
  · 来源 source：
      model  = 该场已有 predictions 行（优先用它已存/重算的五项卡）
      market = 没人跑过预测，用当时竞彩 1X2 去水盘反推泊松 λ 的兜底卡
  · 不调 DeepSeek、不调 API-Football；只读本机 DB + 竞彩实时盘口缓存。
"""
from __future__ import annotations

import datetime
import json
import threading
from typing import Any

from loguru import logger
from sqlalchemy import bindparam, text

from app.services.jc_history_service import status_of
from app.services.jc_play_service import (PLAY_EVAL_VERSION, build_plays,
                                          evaluate_plays, play_eval_columns,
                                          _f)

FREEZE_LEAD_MINUTES = 30
SNAPSHOT_VERSION = 1

_DDL = """CREATE TABLE IF NOT EXISTS jc_play_snapshots (
  id BIGINT AUTO_INCREMENT PRIMARY KEY,
  match_date DATE NOT NULL,
  match_num VARCHAR(32) NOT NULL,
  fixture_id BIGINT NULL,
  league VARCHAR(64) NULL,
  home VARCHAR(64) NULL,
  away VARCHAR(64) NULL,
  kickoff DATETIME NULL,
  cutoff_at DATETIME NULL,
  freeze_at DATETIME NULL,
  frozen_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  source VARCHAR(16) NOT NULL DEFAULT 'model' COMMENT 'model=已有预测; market=仅盘口兜底',
  status VARCHAR(16) NOT NULL DEFAULT 'frozen',
  plays_version TINYINT NOT NULL DEFAULT 1,
  plays_json LONGTEXT NOT NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  UNIQUE KEY uk_jc_play_snapshot (match_date, match_num),
  KEY idx_jc_play_snapshot_fixture (fixture_id),
  KEY idx_jc_play_snapshot_date (match_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""

_ENSURED = False
_ENSURE_LOCK = threading.Lock()


def ensure_table(db) -> None:
    global _ENSURED
    if _ENSURED:
        return
    with _ENSURE_LOCK:
        if _ENSURED:
            return
        db.execute(text(_DDL))
        db.commit()
        _ENSURED = True


def _dt(v) -> datetime.datetime | None:
    """赛事字段 -> naive local datetime。解析不了返回 None，不拿今天顶上。"""
    if isinstance(v, datetime.datetime):
        return v.replace(tzinfo=None) if v.tzinfo else v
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


def _fmt_min(v) -> str | None:
    """datetime/字符串 -> 'YYYY-MM-DD HH:MM'；解析不了返回 None。"""
    d = _dt(v)
    return d.isoformat(sep=" ", timespec="minutes") if d else None


def _fill_times(plays: dict, *, kickoff=None, business_date=None,
                freeze_at=None, cutoff_at=None) -> None:
    """补全定版卡要展示的时间（比赛 / 本批停售 / 定版 / 截止）。

    新快照在写入时已经带上 kickoff_at / sale_end_at；这个函数兜住
    2026-12-16 之前落库、plays_json 里还没有这两个字段的旧快照。
    """
    kick = _fmt_min(kickoff)
    if kick and not plays.get("kickoff_at"):
        plays["kickoff_at"] = kick
    sale = _fmt_min(_sale_end(business_date))
    if sale and not plays.get("sale_end_at"):
        plays["sale_end_at"] = sale
    for key, val in (("freeze_at", freeze_at), ("cutoff_at", cutoff_at)):
        got = _fmt_min(val)
        if got and not plays.get(key):
            plays[key] = got

    # 2026-12-16 之前按「开球前 30 分钟」落库的旧快照，可能晚于整批停售。
    # 前端要如实标成旧口径，不能让它套进新规则后自相矛盾。
    kick_dt = _dt(kickoff)
    sale_dt = _sale_end(business_date)
    freeze_dt = _dt(freeze_at) or _dt(plays.get("freeze_at"))
    if kick_dt and sale_dt and freeze_dt:
        real_cut = min(kick_dt, sale_dt)
        if plays.get("cutoff_source") == "pool":
            cut_dt = _dt(cutoff_at)
            if cut_dt:
                real_cut = min(real_cut, cut_dt)
        expected = real_cut - datetime.timedelta(minutes=FREEZE_LEAD_MINUTES)
        plays["freeze_rule"] = (
            "current"
            if abs((freeze_dt - expected).total_seconds()) <= 60
            else "legacy")


def _sale_end(business_date) -> datetime.datetime | None:
    """竞彩业务日的整批停售：周一至周五 22:00，周六/日 23:00（北京时间）。

    来源：体彩官网《竞彩足球游戏销售时间》
    https://www.sporttery.cn/bzzx/20210207/3143831.html
    官网注明节假日/特殊场次可能调整，且上游接口不提供整批停售字段；
    解析不出业务日时返回 None，退回只看开球/上游停售。
    """
    d = _dt(business_date)
    if d is None:
        return None
    hh = 23 if d.weekday() >= 5 else 22
    return d.replace(hour=hh, minute=0, second=0, microsecond=0)


def _due(match: dict, business_date, now: datetime.datetime) -> dict | None:
    kickoff = _dt(match.get("kickoff"))
    close_time = _dt(match.get("close_time"))
    sale_end = _sale_end(business_date)
    # 用户口径：开球早于整批停售 → 按开球前 30 分钟定版；
    # 开球晚于整批停售（凌晨场）→ 按整批停售前 30 分钟定版。
    # 上游若真给了 poolCloseTime，仍然取最早的那个。
    # 两个真实截止字段都缺时不定版：没有 kickoff，历史赛果按开球日 join 不上，
    # 拿业务日硬落一张卡只会在统计里错位。
    if kickoff is None and close_time is None:
        return None
    candidates = [(t, src) for t, src in (
        (close_time, "pool"), (kickoff, "kickoff"), (sale_end, "window"),
    ) if t is not None]
    if not candidates:
        return None
    cutoff, cutoff_source = min(candidates, key=lambda c: c[0])
    freeze_at = cutoff - datetime.timedelta(minutes=FREEZE_LEAD_MINUTES)
    if not (freeze_at <= now < cutoff):
        return None
    # 快照按竞彩业务日落键：一个业务日 = 彩民说的「周三的球」，
    # 既含周三晚场，也含周四凌晨开球。历史赛果表用的是开球日，
    # 所以统计/历史卡都靠 kickoff 回推，不能拿 match_date 直接 join。
    match_date = _dt(business_date) or kickoff or cutoff
    return {
        "match_date": match_date.date(),
        "match_num": str(match.get("match_num") or "").strip(),
        "fixture_id": match.get("fixture_id"),
        "league": match.get("league") or "",
        "home": match.get("home") or "",
        "away": match.get("away") or "",
        "kickoff": kickoff,
        "sale_end": sale_end,
        "cutoff_at": cutoff,
        "cutoff_source": cutoff_source,
        "freeze_at": freeze_at,
    }


def _prediction_row(db, fixture_id):
    if not fixture_id:
        return None
    try:
        return db.execute(text("""
            SELECT fixture_id, model_group, win_home, win_draw, win_away,
                   over25_prob, lambda_home, lambda_away, handicap,
                   plays_json, created_at
            FROM predictions WHERE fixture_id=:fid
        """), {"fid": int(fixture_id)}).mappings().first()
    except Exception as e:
        # plays_json 列还没迁移时不能把整条定版任务打死；退化成只用模型列
        # （仍然出模型卡，只是拿不到当时存下的原文）。
        logger.warning(f"读取预测 plays_json 失败 fixture={fixture_id}: "
                       f"{type(e).__name__}: {e}")
        try:
            db.rollback()
            return db.execute(text("""
                SELECT fixture_id, model_group, win_home, win_draw, win_away,
                       over25_prob, lambda_home, lambda_away, handicap,
                       created_at
                FROM predictions WHERE fixture_id=:fid
            """), {"fid": int(fixture_id)}).mappings().first()
        except Exception as e2:
            logger.warning(f"读取预测失败 fixture={fixture_id}: "
                           f"{type(e2).__name__}: {e2}")
            return None


def _market_fallback(match: dict) -> dict | None:
    """没有预测行时的兜底：竞彩 1X2 去水 → 市场泊松 λ → 五项。"""
    had = match.get("had") or {}
    h, d, a = _f(had.get("h")), _f(had.get("d")), _f(had.get("a"))
    if not (h > 0 and d > 0 and a > 0):
        return None
    from app.services.history_prediction_service import market_poisson
    mp = market_poisson(h, d, a)
    if not mp:
        return None
    xgb = {
        "win_home": mp["prob"]["home"], "win_draw": mp["prob"]["draw"],
        "win_away": mp["prob"]["away"],
        "lambda_home": mp["lambda"]["home"],
        "lambda_away": mp["lambda"]["away"],
        "over25_prob": mp.get("over25"),
        "handicap": mp.get("handicap"),
    }
    jc = {"had": {"devig": [mp["prob"]["home"], mp["prob"]["draw"],
                            mp["prob"]["away"]]}}
    line = (match.get("hhad") or {}).get("line")
    if line is not None:
        jc["hhad"] = {"line": line}
    try:
        return build_plays(xgb, jc, model_group="MARKET")
    except Exception as e:
        logger.debug(f"定版市场兜底失败: {type(e).__name__}: {e}")
        return None


def build_match_plays(db, match: dict) -> tuple[dict | None, str]:
    """返回 (五项卡, source)。source = model / market。"""
    row = _prediction_row(db, match.get("fixture_id"))
    if row:
        raw = row.get("plays_json")
        if raw:
            try:
                plays = json.loads(raw) if isinstance(raw, str) else raw
                if isinstance(plays, dict) and plays.get("had"):
                    return plays, "model"
            except (TypeError, ValueError):
                pass
        xgb = {
            "win_home": _f(row.get("win_home")),
            "win_draw": _f(row.get("win_draw")),
            "win_away": _f(row.get("win_away")),
            "over25_prob": _f(row.get("over25_prob")),
            "lambda_home": _f(row.get("lambda_home")),
            "lambda_away": _f(row.get("lambda_away")),
            "handicap": row.get("handicap"),
        }
        jc = {}
        if match.get("had"):
            jc["had"] = match["had"]
        if (match.get("hhad") or {}).get("line") is not None:
            jc["hhad"] = {"line": match["hhad"].get("line")}
        try:
            return build_plays(xgb, jc or None,
                               model_group=row.get("model_group")), "model"
        except Exception as e:
            logger.warning(f"定版重算模型卡失败 fixture={match.get('fixture_id')}: "
                           f"{type(e).__name__}: {e}")
    return _market_fallback(match), "market"


def _insert(db, meta: dict, plays: dict, source: str) -> bool:
    plays = dict(plays)
    plays.update({
        "origin": "frozen",
        "basis": "t30",
        "snapshot_version": SNAPSHOT_VERSION,
        "source": source,
        "source_label": "赛前定版" if source == "model" else "盘口定版",
        "freeze_at": meta["freeze_at"].isoformat(sep=" ", timespec="minutes"),
        "cutoff_at": meta["cutoff_at"].isoformat(sep=" ", timespec="minutes"),
        # pool = 上游 poolCloseTime；kickoff = 开球截止；
        # window = 竞彩整批销售窗口先关（凌晨场）。老快照没有这个字段，
        # 前端不硬猜，只显示 cutoff_at。
        "cutoff_source": meta.get("cutoff_source") or "kickoff",
    })
    # 定版说明先摆「比赛时间 / 本批停售时间」，再说减 30 分钟定版。
    _fill_times(plays, kickoff=meta.get("kickoff"),
                business_date=meta.get("match_date"),
                freeze_at=meta.get("freeze_at"),
                cutoff_at=meta.get("cutoff_at"))
    res = db.execute(text("""
        INSERT IGNORE INTO jc_play_snapshots
          (match_date, match_num, fixture_id, league, home, away,
           kickoff, cutoff_at, freeze_at, source, status,
           plays_version, plays_json)
        VALUES
          (:match_date, :match_num, :fixture_id, :league, :home, :away,
           :kickoff, :cutoff_at, :freeze_at, :source, 'frozen',
           :ver, :plays)
    """), {
        "match_date": meta["match_date"], "match_num": meta["match_num"],
        "fixture_id": meta["fixture_id"], "league": meta["league"],
        "home": meta["home"], "away": meta["away"],
        "kickoff": meta["kickoff"], "cutoff_at": meta["cutoff_at"],
        "freeze_at": meta["freeze_at"], "source": source,
        "ver": PLAY_EVAL_VERSION,
        "plays": json.dumps(plays, ensure_ascii=False),
    })
    return bool(res.rowcount)


def freeze_due(db=None, now: datetime.datetime | None = None,
               payload: dict | None = None) -> dict:
    """扫描当前竞彩在售场次，把进入 T-30 窗口的场次定版。

    本地 scheduler 关闭时也可以从 CLI / 测试直接调用，不依赖 FastAPI。
    """
    own = db is None
    if own:
        from app.db.session import SessionLocal
        db = SessionLocal()
    now = (now or datetime.datetime.now()).replace(tzinfo=None)
    frozen = scanned = failed = 0
    try:
        ensure_table(db)
        if payload is None:
            from app.api import jc as jc_api
            try:
                payload = jc_api._build_payload()
            except Exception as e:
                # 上游盘口挂了不能把 scheduler 每分钟打成一条 failed；
                # 没有 payload 就这一轮不定版，下一分钟再试。
                logger.warning(f"定版扫描跳过(盘口不可用): {type(e).__name__}: {e}")
                return {"scanned": 0, "frozen": 0, "failed": 0,
                        "error": f"{type(e).__name__}: {e}",
                        "at": now.isoformat(sep=" ", timespec="seconds")}
        for day in payload.get("days") or []:
            bdate = day.get("business_date")
            for match in day.get("matches") or []:
                meta = _due(match, bdate, now)
                if not meta or not meta["match_num"]:
                    continue
                scanned += 1
                try:
                    plays, source = build_match_plays(db, match)
                    if plays is None:
                        failed += 1
                        continue
                    if _insert(db, meta, plays, source):
                        frozen += 1
                except Exception as e:
                    failed += 1
                    logger.warning(f"定版失败 {meta['match_num']}: "
                                   f"{type(e).__name__}: {e}")
            db.commit()
        return {"scanned": scanned, "frozen": frozen, "failed": failed,
                "at": now.isoformat(sep=" ", timespec="seconds")}
    finally:
        if own:
            db.close()


def frozen_plays_for(db, fixture_id) -> dict | None:
    """按 fixture_id 读取已定版的五项卡；没有返回 None。"""
    if not fixture_id:
        return None
    try:
        ensure_table(db)
        row = db.execute(text("""
            SELECT plays_json, frozen_at, freeze_at, cutoff_at, source,
                   match_date, kickoff
            FROM jc_play_snapshots
            WHERE fixture_id=:fid
            ORDER BY id DESC LIMIT 1
        """), {"fid": int(fixture_id)}).mappings().first()
    except Exception as e:
        logger.warning(f"读取定版卡失败 fixture={fixture_id}: "
                       f"{type(e).__name__}: {e}")
        return None
    if not row:
        return None
    try:
        plays = json.loads(row["plays_json"])
    except (TypeError, ValueError):
        return None
    if not isinstance(plays, dict) or not plays.get("had"):
        return None
    plays["origin"] = "frozen"
    plays["basis"] = "t30"
    plays["frozen_at"] = str(row.get("frozen_at") or "")
    plays["source"] = row.get("source") or plays.get("source")
    _fill_times(plays, kickoff=row.get("kickoff"),
                business_date=row.get("match_date"),
                freeze_at=row.get("freeze_at"),
                cutoff_at=row.get("cutoff_at"))
    return plays


def override_result(result: dict, fixture_id) -> dict:
    """预测接口返回前，用 T-30 定版卡覆盖临时重算的五项；没有就原样返回。"""
    if not result or not fixture_id:
        return result
    try:
        from app.db.session import SessionLocal
        with SessionLocal() as db:
            frozen = frozen_plays_for(db, fixture_id)
    except Exception as e:
        logger.warning(f"定版覆盖失败 fixture={fixture_id}: "
                       f"{type(e).__name__}: {e}")
        return result
    if frozen:
        result["plays"] = frozen
        result["plays_frozen"] = True
    return result


def _eval_snapshot(plays: dict, score, half_score,
                   actual_result) -> dict:
    return evaluate_plays(plays, score=score, half_score=half_score,
                          actual_result=actual_result)


def stats_day(now: datetime.datetime | None = None) -> datetime.date:
    """统计日 = 昨天的比赛日（按开球日，与历史列表一致；北京时间）。"""
    now = now or datetime.datetime.now()
    return now.date() - datetime.timedelta(days=1)


_STAT_KEYS = (("had", "胜平负"), ("hhad", "让球胜平负"), ("ttg", "总进球"),
              ("crs", "波胆"), ("hafu", "半全场"))


def _stat_day(v) -> datetime.date | None:
    """把 date/datetime/'YYYY-MM-DD' 统一成 date；解析不了返回 None。"""
    if isinstance(v, datetime.datetime):
        return v.date()
    if isinstance(v, datetime.date):
        return v
    try:
        return datetime.date.fromisoformat(str(v or "")[:10])
    except (TypeError, ValueError):
        return None


def _empty_stats(day: datetime.date) -> dict:
    return {
        "basis": "t30_frozen",
        "version": PLAY_EVAL_VERSION,
        "date": day.isoformat(),
        "n": 0, "pending": 0, "postponed": 0, "with_snapshot": 0,
        "plays": [], "covered": {},
        "full": {"n": 0, "hits": 0, "rate": None},
        "full_top": {"n": 0, "hits": 0, "rate": None},
        "source": {"model": 0, "market": 0},
    }


def _stat_rows(db, days: list[datetime.date]):
    """一次取多个开球日的定版快照；按开球日回推，和 jc_history_matches 对齐。"""
    stmt = text("""
        SELECT s.id, s.plays_json, s.match_num, s.source,
               s.match_date AS snapshot_date, s.kickoff AS snapshot_kickoff,
               COALESCE(DATE(s.kickoff), s.match_date) AS hist_date,
               j.score AS actual_score, j.half_score AS actual_half,
               j.result AS actual_result
        FROM jc_play_snapshots s
        LEFT JOIN jc_history_matches j
          -- 快照 match_date=业务日（周三001 可能是周四凌晨开球），
          -- 赛果表 match_date=开球日；必须用 kickoff 回推才能对上。
          ON j.match_date = COALESCE(DATE(s.kickoff), s.match_date)
         AND j.match_num = s.match_num
        WHERE COALESCE(DATE(s.kickoff), s.match_date) IN :days
        ORDER BY hist_date, s.id
    """).bindparams(bindparam("days", expanding=True))
    rows = db.execute(
        stmt, {"days": [d.isoformat() for d in days]}).mappings().all()
    # 2026-12-16 之前按「开球前 30 分钟」落库的旧口径快照，可能晚于整批
    # 停售时间；新规则下它们不是有效的 T-30 定版，不能混进统计。
    # 历史卡仍会展示并注明旧口径，但统计分母只用符合新规则的快照。
    out = []
    for r in rows:
        try:
            plays = json.loads(r["plays_json"])
        except (TypeError, ValueError):
            continue
        if not isinstance(plays, dict) or not plays.get("had"):
            continue
        _fill_times(plays, kickoff=r.get("snapshot_kickoff"),
                    business_date=r.get("snapshot_date"))
        if plays.get("freeze_rule") == "legacy":
            continue
        out.append(r)
    return out


def _history_replay_rows(db, days: list[datetime.date]):
    """没有 T-30 快照的历史日期，用 history_predictions 的收盘回放重算五项卡。

    这不是赛前定版：历史早期没有 T-30 快照，只能用收盘赔率 / 模型 λ 复算。
    结果必须带 basis=history_replay，页面要明确标「历史复算」。
    """
    # 延迟导入：history_prediction_service 依赖 jc_play_service，避免模块环。
    from app.services.history_prediction_service import plays_from_row

    stmt = text("""
        SELECT hp.*, j.match_num AS hist_num, j.match_date AS hist_date,
               j.goal_line AS jc_goal_line, j.half_score AS jc_half_score,
               j.score AS jc_score, j.result AS jc_result
        FROM history_predictions hp
        JOIN jc_history_matches j ON j.match_id = hp.source_match_id
        WHERE hp.source = 'jc'
          AND j.match_date IN :days
          AND hp.actual_result IS NOT NULL
        ORDER BY j.match_date, j.match_num, hp.id
    """).bindparams(bindparam("days", expanding=True))
    rows = db.execute(
        stmt, {"days": [d.isoformat() for d in days]}).mappings().all()
    out = []
    for r in rows:
        try:
            plays = plays_from_row(
                dict(r), goal_line=r["jc_goal_line"],
                half_score=r["jc_half_score"])
        except Exception as e:
            logger.debug(f"历史五项复算失败 match_id={r.get('source_match_id')}: "
                         f"{type(e).__name__}: {e}")
            continue
        if not plays:
            continue
        out.append({
            "match_num": r["hist_num"],
            "plays_json": json.dumps(plays, ensure_ascii=False),
            "source": "history",
            "hist_date": r["hist_date"],
            "actual_score": r["jc_score"],
            "actual_half": r["jc_half_score"],
            "actual_result": r["jc_result"],
        })
    return out


def _history_replay_stats(db, days: list[datetime.date]) -> dict:
    """按日期生成历史复算统计；取不到历史回放数据就返回空，不猜。"""
    if not days:
        return {}
    try:
        rows = _history_replay_rows(db, days)
    except Exception as e:
        logger.warning(f"历史五项复算查询失败 days={days}: "
                       f"{type(e).__name__}: {e}")
        return {}
    grouped = {d: [] for d in days}
    for r in rows:
        d = _stat_day(r["hist_date"])
        if d in grouped:
            grouped[d].append(r)
    out = {}
    for d in days:
        if not grouped[d]:
            continue
        stats = _calc_stats(grouped[d], d)
        stats["basis"] = "history_replay"
        stats["note"] = ("该日期没有赛前 T-30 定版，按收盘赔率 / 模型 λ "
                         "历史复算，不是赛前定版；首选/复式覆盖口径与定版一致。")
        out[d] = stats
    return out


def _calc_stats(rows, day: datetime.date) -> dict:
    keys = _STAT_KEYS
    hits = {k: 0 for k, _ in keys}       # 复式覆盖（实际结果落在组合内）
    top_hits = {k: 0 for k, _ in keys}   # 首选命中（概率最高的一项）
    ns = {k: 0 for k, _ in keys}
    covered = {str(i): 0 for i in range(6)}
    n = pending = postponed = full_n = full_hits = 0
    full_top_n = full_top_hits = 0
    source_count = {"model": 0, "market": 0}
    seen = set()
    for r in rows:
        # 同一场可能有一条旧业务日行 + 一条新开球日行；统计只取第一张定版。
        num = (r["match_num"] or "").strip()
        if not num or num in seen:
            continue
        seen.add(num)
        try:
            plays = json.loads(r["plays_json"])
        except (TypeError, ValueError):
            continue
        if not isinstance(plays, dict) or not plays.get("had"):
            continue
        source_count[r["source"]] = source_count.get(r["source"], 0) + 1
        status = status_of(r["actual_score"], r["actual_result"], r["hist_date"])
        if status in ("postponed", "cancelled"):
            postponed += 1
            continue
        if status != "finished":
            pending += 1
            continue
        ev = _eval_snapshot(plays, r["actual_score"], r["actual_half"],
                            r["actual_result"])
        if ev.get("covered") is None:
            continue
        n += 1
        covered[str(int(ev["covered"]))] = covered.get(str(int(ev["covered"])), 0) + 1
        for k, _ in keys:
            v = (ev.get("hits") or {}).get(k)
            if v is not None:
                ns[k] += 1
                hits[k] += int(v)
                top_hits[k] += int((ev.get("top_hits") or {}).get(k) or 0)
        # 「五项全中」只在五项都能核的场次里算分母；缺项显示「无」，不算输。
        if ev.get("evaluated") == len(keys):
            full_n += 1
            if ev.get("covered") == len(keys):
                full_hits += 1
            full_top_n += 1
            if all((ev.get("top_hits") or {}).get(k) == 1
                   for k, _ in keys):
                full_top_hits += 1
    out = []
    for k, label in keys:
        cnt, hit, thit = ns[k], hits[k], top_hits[k]
        lo = hi = None
        if cnt:
            # 与 history_prediction_service._wilson 同口径；这里不 import 私有函数
            import math
            z = 1.96
            p = hit / cnt
            d = 1 + z * z / cnt
            c = p + z * z / (2 * cnt)
            m = z * math.sqrt((p * (1 - p) / cnt + z * z / (4 * cnt * cnt)))
            lo, hi = (c - m) / d, (c + m) / d
        out.append({"key": k, "label": label, "n": cnt,
                    "hits": hit, "top_hits": thit,
                    "rate": round(hit / cnt, 4) if cnt else None,
                    "top_rate": round(thit / cnt, 4) if cnt else None,
                    "ci_low": round(lo, 4) if lo is not None else None,
                    "ci_high": round(hi, 4) if hi is not None else None})
    return {
        "basis": "t30_frozen",
        "version": PLAY_EVAL_VERSION,
        "date": day.isoformat(),
        "n": n,
        "pending": pending,
        "postponed": postponed,
        "with_snapshot": len(seen),
        "plays": out,
        "covered": covered,
        "full": {"n": full_n, "hits": full_hits,
                 "rate": round(full_hits / full_n, 4) if full_n else None},
        "full_top": {"n": full_top_n, "hits": full_top_hits,
                     "rate": round(full_top_hits / full_top_n, 4)
                     if full_top_n else None},
        "source": source_count,
        "note": ("只统计比赛截止前 30 分钟落库的赛前定版卡；"
                 "没有定版的场次不计入，不用收盘回放补数。"
                 "延期/取消的场次不计入分母，补赛出结果后自动补算。"
                 "按赛前给出的推荐选项核对，实际结果落在推荐内即算中；"
                 "首选命中/五项全中字段仍保留在接口里供算法统计，页面只展示每项命中。"),
    }


def plays_stats(db, day: datetime.date | None = None) -> dict:
    """某开球日的 T-30 定版五项统计。

    🔴 只用比赛截止前 30 分钟落库的定版快照，不用收盘回放补数；
    没有定版的场次不计入分母。打勾 = 实际结果落在定版卡的复式覆盖内。
    快照落键是业务日（周一001 可能是周二凌晨开球），但页面历史卡和
    jc_history_matches 都按开球日展示/查询，所以统计也按 kickoff 回推的
    比赛日取数；否则「12-15 开球 7 场」和「12-15 业务日 1 场」会打架。
    """
    day = _stat_day(day) or stats_day()
    try:
        ensure_table(db)
        rows = _stat_rows(db, [day])
    except Exception as e:
        logger.warning(f"定版统计查询失败 day={day}: {type(e).__name__}: {e}")
        empty = _empty_stats(day)
        empty["note"] = "定版统计暂不可用。"
        return empty
    return _calc_stats(rows, day)


def plays_stats_by_days(db, days) -> dict[str, dict]:
    """批量统计多个开球日，返回 {YYYY-MM-DD: plays_stats 同形}。

    历史页每个日期块各取一份；一次查询取完，避免按日期逐天打库。
    有 T-30 定版的日期只用定版；没有定版的历史日期用收盘回放复算，
    返回 basis=history_replay。两者都没有才返回空结果（n=0）。
    """
    wanted: list[datetime.date] = []
    for v in days or []:
        d = _stat_day(v)
        if d is not None and d not in wanted:
            wanted.append(d)
    if not wanted:
        return {}
    try:
        ensure_table(db)
        rows = _stat_rows(db, wanted)
    except Exception as e:
        logger.warning(f"定版统计批量查询失败 days={wanted}: "
                       f"{type(e).__name__}: {e}")
        out = {}
        for d in wanted:
            empty = _empty_stats(d)
            empty["note"] = "定版统计暂不可用。"
            out[d.isoformat()] = empty
        return out
    grouped = {d: [] for d in wanted}
    for r in rows:
        d = _stat_day(r["hist_date"])
        if d in grouped:
            grouped[d].append(r)

    # 历史日期没有 T-30 快照时，用收盘回放复算，并明确标 history_replay。
    # 有 T-30 定版的日期优先用定版，绝不把两套样本混在同一天里。
    missing = [d for d in wanted if not grouped[d]]
    replay = _history_replay_stats(db, missing) if missing else {}
    out = {}
    for d in wanted:
        key = d.isoformat()
        if grouped[d]:
            out[key] = _calc_stats(grouped[d], d)
        elif d in replay:
            out[key] = replay[d]
        else:
            empty = _empty_stats(d)
            empty["basis"] = "none"
            empty["note"] = "无（该日期没有赛前定版，也没有可复算的历史数据）。"
            out[key] = empty
    return out


def job(db=None, now=None) -> dict:
    """scheduler 入口：每分钟检查一次。"""
    return freeze_due(db=db, now=now)
