"""预测相关 API 端点"""

import asyncio
from datetime import datetime, timedelta
from fastapi import APIRouter, HTTPException, Query, Depends, Request
from loguru import logger
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.api.auth import (get_current_user, is_local_request,
                          require_login_or_local, require_member)
from app.core.rate_limit import hit
from app.services import sfc_review_service
from app.services.context_service import EMPTY_CTX, context_for_fixtures
# 从 prediction.errors 拿：这个模块只有 stdlib，import 它不会把 pandas/xgboost 拖起来
# （predict.predict 才是重的，那个仍然留在 _run() 里惰性导入）。
from prediction.errors import PredictError

router = APIRouter()


def _date_to_utc_range(date_str: str) -> tuple[str, str]:
    d = datetime.strptime(date_str, "%Y-%m-%d")
    # 分界时间为当天 10:10（含）
    start = d + timedelta(hours=10, minutes=10)
    end   = d + timedelta(hours=34, minutes=10)
    return start.strftime("%Y-%m-%d %H:%M:%S"), end.strftime("%Y-%m-%d %H:%M:%S")


def _jc_block(d: dict) -> dict | None:
    """赛事盘口数据（仅内部）。devig/payback 由 jc.py 算好存在 jc_meta 里，这里只做搬运。"""
    meta = d.get("jc_meta") or {}
    if not meta:
        return None

    def pool(p):
        if not p:
            return None
        out = {"odds": {"home": p.get("h"), "draw": p.get("d"), "away": p.get("a")},
               "payback": p.get("payback"), "devig": p.get("devig")}
        if "line" in p:
            out["line"] = p.get("line")
            out["side"] = p.get("side")
        return out

    return {"match_num": meta.get("match_num"),
            "had": pool(meta.get("had")), "hhad": pool(meta.get("hhad"))}


@router.post("/predict/{fixture_id}")
async def predict_match(fixture_id: int, request: Request,
                        user=Depends(get_current_user)):
    """手动触发单场预测。

    2026-12-08 用户定稿：当前在售胜负14期的 14 场，**只有 admin 能跑**
    （本机调度器/工具的直连请求也放行，它们没有登录态）；普通会员仍可跑
    其它比赛。这样公共结果不会被不同用户各自跑出的预测污染。
    历史胜负14期（已停售/已存档）的补预测同样只放行本机无登录态工具 ——
    用于把缺 fixture_id 的场次补跑，见 tools/sfc_backfill_issue.py。

    🔴 停售后不再拦运行（用户 2026-12-08：「截止后谁都不能跑，没有任何意义，
       本地跑无所谓」）：admin / 本机仍可跑来做分析，但已公布的公共结果在
       停售后锁死，不会因为这些补跑而改票。

    失败分两种，页面上长得不一样，别混：
      502 + 具体原因 = 该场预测【跑了但没跑成】（LLM 超时 / 联赛没模型 / 特征不足）→ 可重跑
      400 "无需预测"  = 【压根不该跑】（查无此场 / 命中黑名单）→ 重跑也没用
    """
    local = is_local_request(request)
    try:
        sfc_state = await asyncio.to_thread(
            sfc_review_service.current_sfc_fixture_state, fixture_id)
    except Exception as e:
        # 状态查询失败不能把普通预测一起打死：按“不是当前胜负14”处理，只记日志。
        logger.warning(f"判断 fixture={fixture_id} 是否当前胜负14失败: "
                       f"{type(e).__name__}: {e}")
        sfc_state = {"is_current": False, "closed": False}

    if sfc_state.get("is_current"):
        # 有登录态就按角色判（本机浏览器也一样，不能靠 localhost 绕过管理员限制）；
        # 没有登录态才看是不是本机调度器/工具。
        # 注意：停售（closed）不再在这里拦 —— 公共结果的锁定由 publish_current 管。
        if user is not None:
            if user.role != "admin":
                raise HTTPException(
                    status_code=403,
                    detail="胜负14场分析仅管理员可以运行")
        elif not local:
            raise HTTPException(status_code=401, detail="请先登录")
    elif sfc_state.get("is_sfc") and local and user is None:
        # 历史胜负14期的补预测：只放行【本机无登录态】工具（26185 第 9/10 场
        # 停售后补跑）。公网匿名请求 local=False，仍走下面的会员门槛；
        # 本机浏览器带登录态时也照常按会员判，不能靠 localhost 绕过。
        logger.info(f"历史胜负14补预测 fixture={fixture_id} "
                    f"issue={sfc_state.get('issue')} 第{sfc_state.get('match_no')}场")
    else:
        # 普通比赛维持原门槛：登录 + 会员（本机直连也不例外）
        user = require_member(user)

    # 每场预测都要真金白银调 LLM：三道按用户限速，防脚本/连点刷爆账单。
    # 本机调度器没有 user，用固定 "local" 键，避免 None 拼进 Redis key。
    # ① 同一场 15 秒内只跑一次 —— 防双击、防刷新页面后立刻重跑。
    # ② 每分钟 30 次 —— 足够 14 场批量预测（14 次）+ 若干单场，挡得住高频脚本。
    # ③ 每小时 120 次 —— 保留原有总量上限（14 场批量≈8 批/小时）。
    uid = user.id if user else "local"
    if not hit(f"predict:u:{uid}:f:{fixture_id}", 1, 15):
        raise HTTPException(
            status_code=429,
            detail="操作太快了，同一场比赛 15 秒内只能预测一次，请稍后再试")
    if not hit(f"predict:u:{uid}:min", 30, 60):
        raise HTTPException(
            status_code=429,
            detail="预测请求太频繁了，请稍后再试；如一直无法预测，请联系客服处理")
    if not hit(f"predict:u:{uid}", 120, 3600):
        raise HTTPException(
            status_code=429,
            detail="本小时预测次数已用完，请稍后再试；如确有需要，请联系客服处理")
    def _run():
        from prediction.predict import predict_fixture
        return predict_fixture(fixture_id)

    try:
        result = await asyncio.to_thread(_run)
    except PredictError as e:
        logger.warning(f"预测失败 fixture={fixture_id} stage={e.stage}: {e.reason}")
        raise HTTPException(status_code=502, detail=e.reason)
    if result is None:
        raise HTTPException(status_code=400, detail="无需预测（比赛不存在或已拉黑）")
    # 停售前 30 分钟已经定版的场次，一律返回定版卡；否则同一场在不同时间点开
    # 会看到不同概率，历史页也无法按「当时那张卡」打勾。失败只记日志，不挡预测。
    try:
        from app.services import jc_play_snapshot_service
        result = jc_play_snapshot_service.override_result(result, fixture_id)
    except Exception as e:
        logger.warning(f"定版覆盖失败(返回临时计算) fixture={fixture_id}: "
                       f"{type(e).__name__}: {e}")
    return {"status": "ok", "fixture_id": fixture_id, "result": result}


@router.get("/predictions")
async def get_predictions(
    request: Request,
    date: str | None = Query(None),
    category: str | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    user=Depends(require_login_or_local),
):
    """历史预测列表（登录后可看；本机脚本直连仍放行）。

    🔴 不要求会员：历史是「已赛后的复盘」，属于注册用户的浏览权益；
    真正付费的是【对未开赛场次跑新预测】。但必须挡掉公网匿名全量抓取 ——
    这里含 llm_deep_report / 伤停 / 首发原文 / 两套盘，等于整份付费分析。
    本机 tools/*.py 走 127.0.0.1 直连，没有 CF/XFF 头，继续免 token。

    🔴 2026-12-08 加：当前未开奖的胜负14 14 场，对非 admin/非本机隐藏。
    公共结果由管理员统一发布，不能从这里绕过去看逐场原始预测；
    已开奖的历史期仍按原样返回。
    """
    # 有登录态就按角色判（本机浏览器也不能靠 localhost 绕过）；没有登录态才认本机工具。
    show_current_sfc = (user.role == "admin") if user is not None else is_local_request(request)
    return await asyncio.to_thread(
        _get_predictions_sync, db, date, category, page, page_size,
        show_current_sfc
    )


def _current_sfc_fixture_ids(db) -> list[int]:
    """当前未开奖胜负14期的 fixture_id；查不到返回空列表（不影响历史列表）。"""
    try:
        issue = sfc_review_service.latest_current_issue()
        if not issue:
            return []
        rows = db.execute(text("""
            SELECT fixture_id FROM sfc_issue_matches
            WHERE issue=:i AND fixture_id IS NOT NULL
        """), {"i": issue}).scalars().all()
        return [int(x) for x in rows if x]
    except Exception as e:
        logger.warning(f"读取当前胜负14场次失败，历史列表不过滤: {type(e).__name__}: {e}")
        return []


def _get_predictions_sync(db, date, category, page, page_size,
                          show_current_sfc=True):
    try:
        conditions = []
        params: dict = {}
        if date:
            utc_start, utc_end = _date_to_utc_range(date)
            conditions.append("p.match_date >= :utc_start AND p.match_date < :utc_end")
            params["utc_start"] = utc_start
            params["utc_end"] = utc_end
        if category:
            conditions.append("f.category = :category")
            params["category"] = category
        if not show_current_sfc:
            # 用 IN 列表而不是相关子查询：predictions 是大表，NOT IN 能走 fixture_id 索引。
            fids = _current_sfc_fixture_ids(db)
            if fids:
                ph = []
                for j, fid in enumerate(fids):
                    k = f"sfcfid{j}"
                    params[k] = fid
                    ph.append(f":{k}")
                conditions.append(f"p.fixture_id NOT IN ({','.join(ph)})")

        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""

        total = db.execute(
            text(f"SELECT COUNT(*) FROM predictions p LEFT JOIN fixtures f ON p.fixture_id = f.id {where}"),
            params
        ).scalar()

        # JOIN 源表（leagues / teams）以使用 _zh 中文字段兜底
        rows = db.execute(text(f"""
            SELECT p.fixture_id, p.match_date, p.model_group,
                   p.win_home, p.win_draw, p.win_away, p.over25_prob,
                   p.top3_scores, p.lambda_home, p.lambda_away, p.handicap,
                   p.odds_home, p.odds_draw, p.odds_away, p.odds_meta,
                   p.jc_home, p.jc_draw, p.jc_away,
                   p.jc_hhad_home, p.jc_hhad_draw, p.jc_hhad_away, p.jc_line, p.jc_meta,
                   p.llm_win, p.llm_score, p.llm_win_pct,
                   p.llm_brief, p.llm_core_data, p.llm_deep_report,
                   p.llm_handicap, p.llm_over_under,
                   p.llm_handicap_num, p.llm_handicap_team, p.llm_handicap_pct,
                   p.llm_ou_line, p.llm_ou_type, p.llm_ou_pct,
                   p.llm_injuries, p.llm_lineups, p.plays_json,
                   p.home_logo, p.away_logo,
                   COALESCE(ht.name_zh, p.home_name) AS home_name,
                   COALESCE(at.name_zh, p.away_name) AS away_name,
                   COALESCE(lg.name_zh, p.league_name) AS league_name,
                   f.status_short, f.category,
                   f.goals_home AS actual_h, f.goals_away AS actual_a,
                   p.win_correct, p.over25_correct, p.handicap_correct, p.score_in_top3
            FROM predictions p
            LEFT JOIN fixtures f ON p.fixture_id = f.id
            LEFT JOIN teams ht ON f.home_id = ht.id
            LEFT JOIN teams at ON f.away_id = at.id
            LEFT JOIN leagues lg ON f.league_id = lg.id
            {where}
            ORDER BY p.match_date DESC
            LIMIT :limit OFFSET :offset
        """), {**params, "limit": page_size, "offset": (page - 1) * page_size}).fetchall()

        # ctx 赛前背景（展示层新增）：每页批量补 休息天数/xG5/H2H；失败兜底不挡卡片
        try:
            ctx_map = context_for_fixtures(db, [r.fixture_id for r in rows if r.fixture_id])
        except Exception:
            ctx_map = {}

        import json as _json
        data = []
        for r in rows:
            d = dict(r._mapping)
            for field in ('top3_scores', 'odds_meta', 'jc_meta', 'plays_json'):
                if isinstance(d.get(field), str):
                    try:
                        d[field] = _json.loads(d[field])
                    except Exception:
                        pass

            record = {
                "basic": {
                    "fixture_id": d.get("fixture_id"),
                    "home_name": d.get("home_name"),
                    "away_name": d.get("away_name"),
                    "home_logo": d.get("home_logo"),
                    "away_logo": d.get("away_logo"),
                    "league_name": d.get("league_name"),
                    "match_date": d["match_date"].isoformat() if d.get("match_date") else None,
                    "status_short": d.get("status_short"),
                    "category": d.get("category"),
                },
                "xgb": {
                    "model_group": d.get("model_group"),
                    "prob": {
                        "home": d.get("win_home"),
                        "draw": d.get("win_draw"),
                        "away": d.get("win_away"),
                    },
                    "over25": {
                        "over": d.get("over25_prob"),
                        "under": 1 - (d.get("over25_prob") or 0),
                    } if d.get("over25_prob") is not None else None,
                    "lambda": {
                        "home": d.get("lambda_home"),
                        "away": d.get("lambda_away"),
                    } if d.get("lambda_home") is not None else None,
                    "top3": d.get("top3_scores"),
                    "handicap": d.get("handicap"),
                },
                # market：预测当时的两种盘，口径不同别混用 ——
                #   顶层 odds/devig/payback = 市场数据（已移除对外返回），sharp 参考
                #   jc.*                    = 赛事竞彩盘（水位 ~11.4%），参考数据
                "market": None,  # 已移除对外返回的赔率/庄家/归一化字段（合规）
                "llm": {
                    "win": d.get("llm_win"),
                    "win_pct": d.get("llm_win_pct"),
                    "score": d.get("llm_score"),
                    "handicap": d.get("llm_handicap"),
                    "handicap_num": d.get("llm_handicap_num"),
                    "handicap_team": d.get("llm_handicap_team"),
                    "handicap_pct": d.get("llm_handicap_pct"),
                    "over_under": d.get("llm_over_under"),
                    "ou_line": d.get("llm_ou_line"),
                    "ou_type": d.get("llm_ou_type"),
                    "ou_pct": d.get("llm_ou_pct"),
                    "brief": d.get("llm_brief"),
                    "core_data": d.get("llm_core_data"),
                    "deep_report": d.get("llm_deep_report"),
                    # 喂进 prompt 的伤停/首发原文（纯文本，不走上面那三行的 JSON 反序列化）
                    "injuries": d.get("llm_injuries"),
                    "lineups": d.get("llm_lineups"),
                },
                # 五项玩法：老预测没有 plays_json 就是 None，前端按旧卡降级；
                # 不在这里现算，避免历史列表读 20 场却跑 20 次矩阵。
                "plays": (d.get("plays_json")
                          if isinstance(d.get("plays_json"), dict) else None),
                "result": {
                    "score": f"{d['actual_h']}-{d['actual_a']}" if d.get("actual_h") is not None else None,
                    "win_correct": d.get("win_correct"),
                    "over25_correct": d.get("over25_correct"),
                    "handicap_correct": d.get("handicap_correct"),
                    "top3_correct": d.get("score_in_top3"),
                } if d.get("actual_h") is not None else None,
            }
            record["ctx"] = ctx_map.get(d.get("fixture_id"), EMPTY_CTX)
            data.append(record)

        return {"data": data, "total": total, "page": page, "page_size": page_size}
    finally:
        pass
