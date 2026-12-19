# -*- coding: utf-8 -*-
"""赛事（竞彩足球）实时开盘数据 —— 只读代理。

为什么要有这个端点：webapi.sporttery.cn 不带 CORS 头，浏览器直连必被拦，
所以只能后端代取再吐给前端。口径与 tools/jc_odds.py 完全一致（同一 URL、
同一归一化公式），避免前后端出现两套数字。

「和赛事保持一致」= 赛事挂几场就返回几场，不做任何筛选/推断。

fixture_id 由 app/services/jc_match_service.py 现场解析 —— 见那里的模块说明。
2026-09-24 之前这里读的是 tools/jc_map.json（每天手工重建的单日文件），
只有 map_date == 销售日那天才敢给 id，其余一律 None，页面于是经常「有比赛
却点不进预测」。现在改成逐场现场解析，jc_map.json 不再是数据源。
"""
import asyncio
import datetime
import json
import re
import threading
import time
import urllib.request

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from loguru import logger
from sqlalchemy import text

from app.api.auth import require_login_or_local
from app.core.config import settings
from app.core.rate_limit import client_ip, hit
from app.db.session import SessionLocal
from app.services import (eu_odds_service, history_cache_service,
                          history_prediction_service, jc_eu_store_service,
                          jc_history_service, jc_match_service,
                          live_cache_service, pick_service)

router = APIRouter()

_JC_URL = ("https://webapi.sporttery.cn/gateway/jc/football/getMatchCalculatorV1.qry"
           "?poolCode=hhad,had&channel=c")

# 体彩联赛代码 -> API-Football 联赛 ID。只用于联赛小图标，不影响盘口。
# 英超 39 就是狮子标；代码是体彩自己的约定（AD1/GSL/SFL…），不能按联赛名猜。
# 图标已从 API-Football 下载并压到 48px，放在 static/league-logos/<id>.png：
# 外链实测部分图标要 5~6 秒，而本地 3KB 文件同源几百毫秒内就能画出来。
_LEAGUE_LOGO_IDS = {
    "EPL": 39,    # 英超
    "ED1": 40,    # 英冠
    "GSL": 78,    # 德甲
    "GD2": 79,    # 德乙
    "ISA": 135,   # 意甲
    "FFL": 61,    # 法甲
    "SFL": 140,   # 西甲
    "AD1": 188,   # 澳超
    "JD1": 98,    # 日职
    "JD2": 99,    # 日乙
    "DFL": 88,    # 荷甲
    "PFL": 94,    # 葡超
}
_LEAGUE_LOGO_URL = "/league-logos/{}.png"
_COLOR_RE = re.compile(r"^[0-9a-fA-F]{6}$")


def _league_color(raw) -> str | None:
    """体彩每场都带 league-级 backColor（6 位十六进制，不带 #）。

    上游偶尔会多带 # 或空串；只接受严格 6 位，拒绝把脏值塞进 HTML style。
    """
    s = str(raw or "").strip().lstrip("#")
    return f"#{s.upper()}" if _COLOR_RE.fullmatch(s) else None


def _league_logo(code) -> str | None:
    """按体彩 leagueCode 取联赛官方标志；不在表里的联赛宁可不显示，也不猜错。"""
    lid = _LEAGUE_LOGO_IDS.get(str(code or "").strip().upper())
    return _LEAGUE_LOGO_URL.format(lid) if lid else None

# 极短缓存：防手抖连点把赛事接口打爆，15s 内仍算「实时」
_CACHE_TTL = 15.0
_cache: dict = {"at": 0.0, "payload": None}

# 原始响应缓存：胜负14场页要用同一份 subMatchList 把 infohubMatchId 关联到开球时间，
# 它原先自己再打一次上游（~100ms/次）。两个页面共用这份，15s 内只打一次。
_raw_cache: dict = {"at": 0.0, "data": None}

# 后台刷新（stale-while-revalidate）：15s 到期后不再让当前请求等上游，
# 而是立刻返回上一次 payload，同时只起一个后台线程重建。
# 实测一次重建要打体彩中转 + 500 映射/欧赔，约 2~5s；页面首屏等不起。
# 只有进程刚重启、内存和 Redis 都没有快照时才同步建一次。
_stale_after = 60.0
_bg: dict = {"running": False, "last_error": None}
_bg_lock = threading.Lock()


def _opener():
    """境外部署时走大陆中转；SPORTTERY_PROXY 为空则与原来完全一致（走直连）。"""
    proxy = (settings.sporttery_proxy or "").strip()
    if not proxy:
        return urllib.request.build_opener()
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    )


def _http_json(url: str, timeout: int = 20) -> dict:
    """打赛事 webapi。必须带 UA + Referer，裸请求会被挡。"""
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0",
        "Referer": "https://www.sporttery.cn/",
    })
    with _opener().open(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _fetch_raw(timeout: int = 20) -> dict:
    return _http_json(_JC_URL, timeout=timeout)


def _fetch_raw_cached(timeout: int = 20, force: bool = False) -> dict:
    """带 15s 缓存的原始赛事响应。jc.py 和 sfc.py 共用，失败不写缓存。

    force=True 绕过缓存（页面上的「刷新」按钮走这条路），同时把新数据写回缓存。
    """
    now = time.time()
    if not force and _raw_cache["data"] is not None and now - _raw_cache["at"] < _CACHE_TTL:
        return _raw_cache["data"]
    data = _fetch_raw(timeout)
    _raw_cache.update(at=time.time(), data=data)
    return data


def _devig(h, d, a):
    """按赔率倒数归一化归一化。返回 (概率三元组, 返还率)。与 jc_odds.py 同公式。"""
    try:
        inv = [1.0 / float(x) for x in (h, d, a)]
    except (TypeError, ValueError, ZeroDivisionError):
        return None, None
    s = sum(inv)
    if not s:
        return None, None
    return [x / s for x in inv], 1.0 / s


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return round(f, 3)


def _parse_pool(pool: dict, with_line: bool = False) -> dict | None:
    """把一个赔率池（had / hhad）转成前端直接可用的结构。空 {} = 赛事没开这个玩法。"""
    if not pool:
        return None
    h, d, a = pool.get("h"), pool.get("d"), pool.get("a")
    p, payback = _devig(h, d, a)

    out = {
        "h": _num(h), "d": _num(d), "a": _num(a),
        "p_h": round(p[0], 4) if p else None,
        "p_d": round(p[1], 4) if p else None,
        "p_a": round(p[2], 4) if p else None,
        "payback": round(payback, 4) if payback else None,
        "updated": f"{pool.get('updateDate', '')} {pool.get('updateTime', '')}".strip() or None,
    }
    if with_line:
        gl = pool.get("goalLine", "")
        try:
            gi = int(float(gl)) if gl not in ("", None) else 0
        except (TypeError, ValueError):
            gi = 0
        out["line"] = gi
        # 负 = 主队让球，与 jc_odds.py 的 side 口径一致
        out["side"] = "主队让" if gi < 0 else ("主队受让" if gi > 0 else "平手")
    return out


def _pool_close(m: dict) -> str | None:
    """该场所有玩法池里最早的停售时刻，取不到返回 None。

    赛事 schema 里【确实有】poolCloseDate / poolCloseTime（每个玩法池一份），
    但实测 96 个池子全返回空串；而且场次一旦停售就直接从 matchInfoList 消失
    （实测 51→50，18:30 开赛那场开赛后立刻不见了），所以在售期间永远看不到它被填。
    这里照样接住：哪天赛事真填了，前端立刻就能用上，不用再改代码。
    """
    best = None
    for p in m.get("poolList") or []:
        d = (p.get("poolCloseDate") or "").strip()
        if not d:
            continue
        s = f"{d} {(p.get('poolCloseTime') or '').strip()}".strip()
        best = s if best is None else min(best, s)
    return best


def _truthy(v) -> bool:
    """赛事字段有 0/1、'0'/'1'、偶尔 bool；别让 '0' 被当成真。"""
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    return str(v).strip().lower() in ("1", "true", "yes", "y")


def _pool_single_flags(m: dict) -> dict:
    """每个玩法是否开单关。返回 {'HAD': bool, 'HHAD': bool}。

    实测（2026-12-09）：原始数据的 had/hhad 子对象里没有 single/bettingSingle，
    单关信息只在 poolList[] 上；周三009 的 HAD 是 bettingSingle=1，其余全 0。
    bettingSingle 和 single 都认（OR），因为官方计算器读的是 single，而当前
    数据源只填 bettingSingle —— 只取一个都会漏。
    """
    flags = {}
    for p in m.get("poolList") or []:
        code = str(p.get("poolCode") or "").strip().upper()
        if not code:
            continue
        ok = _truthy(p.get("bettingSingle")) or _truthy(p.get("single"))
        flags[code] = bool(flags.get(code)) or ok
    return flags


def _resolve_fixture_ids(days: list) -> None:
    """就地给每个销售日的每场比赛填 fixture_id / fixture_match。

    不抛异常：这个端点的本职是「把赛事的盘口如实转出来」，DB 挂了盘口照样要看，
    只是那几场点不进预测页 —— 降级要降得有信息，不能整页 500。
    """
    db = None
    try:
        db = SessionLocal()
        for day in days:
            jc_match_service.resolve_batch(db, day["matches"], day["business_date"])
    except Exception as e:
        logger.error(f"解析 fixture_id 失败(赛事盘口不受影响): {type(e).__name__}: {e}")
        for day in days:
            for m in day["matches"]:
                if "fixture_match" not in m:
                    m["fixture_id"] = None
                    m["fixture_match"] = f"解析失败: {type(e).__name__}"
    finally:
        if db is not None:
            db.close()


def _build_payload(force: bool = False) -> dict:
    # 500 的 match_num -> fid 映射页与体彩原始响应互不依赖：先起线程并行抓，
    # 冷启动/手动刷新能省掉一段网络等待（实测约 1.7s）。attach() 需要时会
    # 等这把锁，拿到的仍是同一次抓取结果，不会重复请求上游。
    threading.Thread(target=eu_odds_service.warm_map, args=(force,),
                     daemon=True, name="eu-map-warm").start()
    data = _fetch_raw_cached(force=force)
    val = data.get("value") or {}
    # ⚠️ 空 matchInfoList 是【合法状态】（当天全部停售，深夜必现），不是错误。
    # 早先这里抛 502，造成两个后果：① 用户看到红色报错而不是「暂无场次」
    # ② 走 except HTTPException 分支绕过 stale 兜底，把好缓存白白丢掉。
    # 「和赛事保持一致」意味着赛事说没有，我们就该说没有 —— 不能拿旧盘冒充。
    days_raw = val.get("matchInfoList") or []

    days = []
    total = 0
    for day in days_raw:
        business_date = day.get("businessDate")

        matches = []
        for m in day.get("subMatchList") or []:
            num = m.get("matchNumStr", "")
            single_flags = _pool_single_flags(m)
            had = _parse_pool(m.get("had") or {})
            hhad = _parse_pool(m.get("hhad") or {}, with_line=True)
            if had is not None:
                had["single"] = bool(single_flags.get("HAD"))
            if hhad is not None:
                hhad["single"] = bool(single_flags.get("HHAD"))
            single_pools = [
                name for name, pool in (("had", had), ("hhad", hhad))
                if pool is not None and pool.get("single")
            ]
            matches.append({
                "match_num": num,
                "league": m.get("leagueAbbName", ""),
                # 联赛专属识别：颜色取上游 backColor，图标按 leagueCode 映射。
                # 两者只用于页面识别，不参与概率/赔率，也不代表任何投注含义。
                "league_code": m.get("leagueCode") or "",
                "league_color": _league_color(m.get("backColor")),
                "league_logo": _league_logo(m.get("leagueCode")),
                "home": m.get("homeTeamAbbName", ""),
                "away": m.get("awayTeamAbbName", ""),
                # 赛事的三字母缩写码（与 homeTeamAbbEnName 恒等，实测 24/24 队位）。
                # 队名判不出时 jc_match_service 拿它兜底 —— 中文比拉丁是没有信号的，
                # 码是独立于语言的第二路。同时透出去给前端排查用。
                "home_code": m.get("homeTeamCode") or "",
                "away_code": m.get("awayTeamCode") or "",
                "kickoff": f"{m.get('matchDate', '')} {m.get('matchTime', '')}".strip(),
                # 赛事给了停售时刻就用它，没给（现状）前端回落到开球时间
                "close_time": _pool_close(m),
                "match_status": m.get("matchStatus", ""),
                "sell_status": m.get("sellStatus"),
                "home_rank": m.get("homeRank") or None,
                "away_rank": m.get("awayRank") or None,
                "had": had,
                "hhad": hhad,
                # 单关：池子存在且开售单关才算；single_pools 给前端说清是哪个玩法。
                "single": bool(single_pools),
                "single_pools": single_pools,
                # 下面由 _resolve_fixture_ids 现场填，这里不放占位值 ——
                # 填不上就是 None，语义是「这场没关联上」，不会误关联到别的场次。
            })
            total += 1

        days.append({
            "business_date": business_date,
            "weekday": day.get("weekday", ""),
            "count": len(matches),
            "matches": matches,
        })

    _resolve_fixture_ids(days)
    # 欧赔走 500 的公开 JSON（平均欧赔，不花 API-Football 额度），
    # 缓存节奏与竞彩盘一致（15s）；抓不到就留空，前端显示「欧 –」。
    eu_odds_service.attach(days, force=force)
    # 500 停售后不再提供这场比赛，所以赛前抓到的值必须落库；
    # 比赛变成历史后，/api/jc/history 按 (开球日, 场次号) 读回同一份。
    jc_eu_store_service.store_days(days)

    # 配不上的场次单独计数：页面点不进预测页时，先看这个数，再看每场的
    # fixture_match 说明 —— 别再去怀疑「jc_map 是不是过期了」，那套已经没有了。
    unmatched = sum(1 for d in days for m in d["matches"] if not m.get("fixture_id"))

    # 高命中精选：市场校准（历史同赔区间命中率），不掺模型分。
    # 附加功能，统计失败不能拖垮盘口本身。
    picks, pick_stats = [], None
    try:
        pick_stats = pick_service.public_stats()
        picks = pick_service.build_picks(days)
    except Exception as e:
        logger.error(f"精选计算失败(盘口不受影响): {type(e).__name__}: {e}")

    return {
        # 上游 lastUpdateTime 是【赔率最后一次变化】的时刻，不是我们拉取的时刻：
        # 盘口没动时它会一直停在几十分钟前，页面看着像没刷新。状态栏改为显示
        # fetched_at（本轮构建完成、真正打到上游的时间）；last_update 保留给
        # 排查/兼容，前端只拿它做 tooltip。
        "fetched_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "last_update": val.get("lastUpdateTime"),
        "total_count": total,
        "unmatched_count": unmatched,
        "days": days,
        "picks": picks,
        "pick_stats": pick_stats,
    }


def _start_refresh() -> None:
    """后台重建 payload；同一时刻只允许一个，失败不抛给请求方。"""
    with _bg_lock:
        if _bg["running"]:
            return
        _bg["running"] = True

    def run():
        try:
            payload = _build_payload(False)
            _cache.update(at=time.time(), payload=payload)
            _bg["last_error"] = None
            try:
                live_cache_service.save("jc", payload)
            except Exception as e:
                logger.warning(f"赛事缓存写 Redis 失败(不影响本次响应): "
                               f"{type(e).__name__}: {e}")
        except Exception as e:
            _bg["last_error"] = f"{type(e).__name__}: {e}"
            logger.error(f"赛事后台刷新失败(继续用上一次结果): {type(e).__name__}: {e}")
        finally:
            with _bg_lock:
                _bg["running"] = False

    try:
        threading.Thread(target=run, daemon=True, name="jc-refresh").start()
    except Exception:
        with _bg_lock:
            _bg["running"] = False


def _valid_date(name: str, v: str | None) -> str | None:
    if not v or not v.strip():
        return None
    v = v.strip()
    try:
        datetime.date.fromisoformat(v)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{name} 要 YYYY-MM-DD 且必须是合法日期")
    return v


def _history_stats(db, source: str) -> dict:
    """全库命中/高置信分桶（10 分钟缓存；和历史页一起失效）。"""
    # 「昨日」= 昨天的比赛日（按开球日，与历史列表一致）；进缓存键，跨零点立即换日。
    day = datetime.date.today() - datetime.timedelta(days=1)
    # basis=kickoff：定版统计从业务日改按开球日，旧缓存必须立即失效。
    # v2: 加首选命中 top_hits/full_top，避免旧缓存继续把复式覆盖当命中。
    parts = {"source": source, "kind": "forecast_stats", "day": day.isoformat(),
             "basis": "kickoff", "v": 2}
    cached = history_cache_service.get_json("stats", parts)
    if cached is not None:
        return cached
    out = {
        "forecast": history_prediction_service.forecast_stats(db, source),
        "tiers": history_prediction_service.tier_stats(db, source),
        "coverage": history_prediction_service.coverage(db, source),
        # 收盘回放统计仍保留在响应里兼容旧前端，但历史页不再展示；
        # 页面只展示昨日 T-30 定版统计（official_plays）。
        "plays": history_prediction_service.plays_stats(db, source),
        "official_plays": None,
    }
    if source == "jc":
        try:
            from app.services import jc_play_snapshot_service
            out["official_plays"] = jc_play_snapshot_service.plays_stats(db, day)
        except Exception as e:
            logger.warning(f"定版五项统计失败(不影响历史列表): {type(e).__name__}: {e}")
    history_cache_service.set_json("stats", parts, out, ttl=600)
    return out


@router.get("/jc/history")
async def jc_history(request: Request, response: Response,
                     page: int = 1, page_size: int = 20,
                     start: str | None = None, end: str | None = None,
                     league: str | None = None, q: str | None = None,
                     settled: bool = False, model_only: bool = False,
                     _user=Depends(require_login_or_local)):
    """竞彩（体彩）历史比赛结果 —— 本地库分页查询 + 当前筛选范围汇总。

    数据由 tools/jc_history_sync.py 全量落库、history_daily 定时任务每日补最近几天
    （2014-12 至今），这里只读本地表，单页走 idx_jc_hist_date，不碰上游。

    每行 market = 真实收盘赔率去水后的市场概率（不是模型）；prediction =
    历史回放模型统一卡片（与 /api/predictions 同形）；model = 库里真实存在
    的预测记录，没有就是 null。model_only=1 只筛真实预测记录，不补数。
    """
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    if not hit(f"jc:history:ip:{client_ip(request)}", 120, 60):
        raise HTTPException(status_code=429, detail="请求过于频繁，请稍后再试")
    start, end = _valid_date("start", start), _valid_date("end", end)
    q = (q or "").strip()
    if len(q) > 50:
        raise HTTPException(status_code=400, detail="搜索关键词最多 50 个字符")
    league = (league or "").strip()[:64] or None
    if q:
        q = q[:50]
    page = max(1, min(int(page or 1), 100000))
    page_size = max(1, min(int(page_size or 20), 50))

    filters = {"page": page, "page_size": page_size,
               "start": start, "end": end, "league": league, "q": q,
               "settled": bool(settled), "model_only": bool(model_only),
               # 排序/字段口径变化时改这个版本号，让旧缓存立即失效。
               # v2: 加 status/postponed + day_summary.postponed/pending。
               # v3: official_plays 改按开球日统计（含 jc:page 里的旧统计）。
               # v4: official_plays 加首选命中 top_hits/full_top。
               # v5: 每个日期块带 daily_plays（按开球日的 T-30 定版统计）。
               # v6: 无 T-30 的历史日期改用收盘回放复算，标注 history_replay。
               # v7: 历史卡补比赛日期/停售时间；旧口径快照不再计入定版统计。
               # v8: 开球 ≥2.5h 仍无赛果显示「赛果未出」（awaiting_result）。
               "sort": "league_v8_awaiting_result"}
    # 关键词搜索基数高、复用低，不写缓存，避免把正常的翻页缓存挤掉。
    cached = None if q else history_cache_service.get_json("jc:page", filters)
    if cached is not None:
        response.headers["X-History-Cache"] = "HIT"
        cached["cached"] = True
        return cached

    def _load():
        payload = jc_history_service.list_matches(
            page, page_size, start, end, league, q, settled, model_only)
        with SessionLocal() as db:
            history_prediction_service.attach_records(db, "jc", payload["data"])
            payload["history_stats"] = _history_stats(db, "jc")
            # 历史页每个日期块各带一份五项统计；按该日期全部比赛算，
            # 不受当前分页/筛选影响。有 T-30 定版优先用定版；没有定版的
            # 历史日期用收盘回放复算，响应里 basis=history_replay 供前端标注。
            try:
                from app.services import jc_play_snapshot_service
                payload["daily_plays"] = jc_play_snapshot_service.plays_stats_by_days(
                    db, [r.get("date") for r in payload.get("data") or []])
            except Exception as e:
                logger.warning(f"日期五项统计失败(不影响历史列表): "
                               f"{type(e).__name__}: {e}")
                payload["daily_plays"] = {}
            # 选了单日就看当天；没选日期就看最近一个有赛果的比赛日。
            payload["day_summary"] = jc_history_service.day_summary(
                db, start if start and start == end else None)
        try:
            payload["pick_stats"] = pick_service.public_stats()
        except Exception:
            payload["pick_stats"] = None
        return payload

    payload = await asyncio.to_thread(_load)
    if not q:
        history_cache_service.set_json("jc:page", filters, payload, ttl=300)
    response.headers["X-History-Cache"] = "MISS"
    return payload


@router.get("/jc/history/meta")
async def jc_history_meta(request: Request, response: Response,
                          _user=Depends(require_login_or_local)):
    """历史库覆盖范围（最早/最晚日期、总场次）与联赛清单。"""
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    if not hit(f"jc:history:meta:ip:{client_ip(request)}", 60, 60):
        raise HTTPException(status_code=429, detail="请求过于频繁，请稍后再试")
    cached = history_cache_service.get_json("jc:meta", {})
    if cached is not None:
        response.headers["X-History-Cache"] = "HIT"
        return {**cached, "cached": True}
    payload = await asyncio.to_thread(jc_history_service.meta)
    history_cache_service.set_json("jc:meta", {}, payload, ttl=600)
    response.headers["X-History-Cache"] = "MISS"
    return payload


# `.js` 别名给 Cloudflare 的边缘缓存用：免费套餐默认不缓存 JSON/HTML，
# 但会按静态扩展名缓存 .js（2026-12-18 实测 MISS→HIT）。同一份响应体只是
# URL 多一个后缀，浏览器仍按 JSON 解析；手动刷新走不带后缀的 ?refresh=true。
@router.get("/jc/matches.js", include_in_schema=False)
@router.get("/jc/matches")
async def jc_matches(request: Request, refresh: bool = False):
    """赛事竞彩足球实时赛程 + 开盘赔率（归一化概率）。与赛事官网保持一致。"""
    # refresh=true 会绕过 15s 缓存直接打赛事上游；按 IP 限速，防脚本反复穿透缓存。
    if refresh and not hit(f"jc:refresh:ip:{client_ip(request)}", 10, 60):
        raise HTTPException(status_code=429, detail="刷新过于频繁，请稍后再试")
    now = time.time()
    if not refresh:
        payload = _cache["payload"]
        if payload is not None:
            age = now - _cache["at"]
            if age < _CACHE_TTL:
                return {**payload, "cached": True}
            # 过期：立刻返回旧快照，只有一个后台线程去重建，别让首屏等上游。
            _start_refresh()
            resp = {**payload, "cached": True, "refreshing": True}
            if _bg["last_error"] and age > _stale_after:
                resp.update(stale=True, error="赛事数据暂时不可用")
            return resp
        # 进程刚重启、内存为空：先用 Redis 上一次成功的快照顶住，再后台重建。
        last = await asyncio.to_thread(live_cache_service.load, "jc")
        if last is not None:
            _cache.update(at=0.0, payload=last["payload"])
            _start_refresh()
            resp = {**last["payload"], "cached": True, "refreshing": True,
                    "last_good_at": last.get("saved_at")}
            # 快照本身就很旧才提示「显示上次缓存」；刚重启时通常只有十几秒，
            # 后台几秒内就补上新数据，没必要先吓用户一跳。
            try:
                saved = datetime.datetime.strptime(
                    str(last.get("saved_at") or ""), "%Y-%m-%d %H:%M:%S")
                if (datetime.datetime.now() - saved).total_seconds() > 120:
                    resp["stale"] = True
            except (TypeError, ValueError):
                resp["stale"] = True
            return resp

    try:
        payload = await asyncio.to_thread(_build_payload, refresh)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"赛事接口拉取失败: {type(e).__name__}: {e}")
        # 拉不到时退回上一次结果，避免页面直接空白
        if _cache["payload"] is not None:
            return {**_cache["payload"], "cached": True, "stale": True,
                    "error": "赛事数据暂时不可用"}
        # 进程刚重启/缓存已过期时，内存里没有；退到 Redis 里最后一次成功的快照。
        last = await asyncio.to_thread(live_cache_service.load, "jc")
        if last is not None:
            return {**last["payload"], "cached": True, "stale": True,
                    "error": "赛事数据暂时不可用",
                    "last_good_at": last.get("saved_at")}
        raise HTTPException(
            status_code=502,
            detail="赛事数据暂时拉取失败，请稍后重试；如持续失败，请联系客服处理")

    _cache.update(at=time.time(), payload=payload)
    await asyncio.to_thread(live_cache_service.save, "jc", payload)
    return {**payload, "cached": False}
