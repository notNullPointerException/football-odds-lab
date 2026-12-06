"""赛后验证回填：扫描 predictions 表，回填实际结果并计算正确性"""

import json
import re
from sqlalchemy import text
from loguru import logger
import httpx

from app.core.apifootball import check_api_error
from app.core.config import settings
from app.db.session import SessionLocal

FINISHED = {"FT", "AET", "PEN", "AWD", "WO"}


def _parse_float(v):
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def parse_ou_prediction(text, line_raw, type_raw):
    """返回 (盘口线, 大/小)；缺一即 (None, '')，表示没预测/判不了。

    优先用结构化字段（llm_ou_line / llm_ou_type），空了再退回自由文本。
    2026-06 那批老数据只有结构化输出、llm_over_under 是空的。
    """
    line = _parse_float(line_raw)
    typ = (type_raw or "").strip()
    if typ not in ("大", "小"):
        typ = ""
    text = text or ""
    if line is None:
        m = re.search(r"(\d+(?:\.\d+)?)", text)
        line = float(m.group(1)) if m else None
    if not typ:
        typ = "大" if "大" in text else ("小" if "小" in text else "")
    if line is None or typ not in ("大", "小"):
        return None, ""
    return line, typ


def judge_ou(total, line, typ):
    """按这条预测自己的线判大小球；判不了返回 None（不参与命中率分母）。"""
    if line is None or typ not in ("大", "小"):
        return None
    if total > line:
        actual = "大"
    elif total < line:
        actual = "小"
    else:
        actual = "走水"
    # 整数盘口踢平算走水，和让球盘「走水也算正确」保持一致
    return 1 if (actual == "走水" or typ == actual) else 0


def parse_handicap(text, num_raw, team_raw):
    """返回主队视角的让球值：负=主队让，正=客队让，0=平手；判不了返回 None。

    优先解析自由文本；文本为空时退回结构化的 num/team
    （llm_handicap_num 的正负号跟着「谁让球」走，统一换算成主队视角）。
    """
    text = text or ""
    val = None

    # 格式1: -1.5 主队86% 或 0.5 客队70%
    parts = text.split()
    if len(parts) >= 2:
        try:
            val = float(parts[0])
        except ValueError:
            pass
    # 格式2: 主队让1.0球 / 客队让1.0球
    if val is None and "让" in text:
        m = re.search(r"(\d+(?:\.\d+)?)", text)
        if m:
            v = float(m.group(1))
            val = -v if text.startswith("主") else v
    # 平手盘没有「让」字
    if val is None and "平手" in text:
        val = 0.0
    if val is not None:
        return val

    v = _parse_float(num_raw)
    if v is None:
        return None
    team = (team_raw or "").strip()
    if team == "客队":
        return abs(v)
    if team == "主队":
        return -abs(v)
    return v


def judge_handicap(gh, ga, hc_val):
    """走水算正确；判不了返回 None。"""
    if hc_val is None:
        return None
    adjusted_home = (gh or 0) + hc_val
    if adjusted_home > (ga or 0):
        return 1
    if adjusted_home < (ga or 0):
        return 0
    return 1


def judge_win(llm_win, gh, ga):
    """胜平负：没预测返回 None（不参与分母）。"""
    text = (llm_win or "").strip()
    if not text:
        return None
    if gh > ga:
        actual = "主胜"
    elif gh == ga:
        actual = "平局"
    else:
        actual = "客胜"
    return 1 if text == actual else 0


def judge_score_top3(llm_score, gh, ga):
    """Top3 比分：没预测返回 None；命中实际比分返回 1。"""
    raw = (llm_score or "").strip()
    if not raw:
        return None
    actual_score = f"{gh}-{ga}"
    for s in raw.split(','):
        s = s.strip().replace(':', '-').replace('：', '-')
        if s == actual_score:
            return 1
    return 0


def backfill_results(db=None):
    own_db = db is None
    if own_db:
        db = SessionLocal()

    try:
        rows = db.execute(text(
            "SELECT fixture_id FROM predictions WHERE actual_home_goals IS NULL"
        )).fetchall()
        if not rows:
            return

        fids = [r[0] for r in rows]
        logger.info(f"待验证预测: {len(fids)} 场")

        updated = 0
        for fid in fids:
            try:
                if _backfill_one(db, fid):
                    updated += 1
            except Exception as e:
                logger.debug(f"  回填失败 fixture={fid}: {e}")

        if updated:
            db.commit()
            logger.info(f"回填完成: {updated}/{len(fids)}")
    finally:
        if own_db:
            db.close()


def _backfill_one(db, fid: int) -> bool:
    row = db.execute(text(
        "SELECT status_short, goals_home, goals_away FROM fixtures WHERE id = :fid"
    ), {"fid": fid}).fetchone()

    if not row:
        return False

    status, gh, ga = row[0], row[1], row[2]

    if status not in FINISHED or gh is None or ga is None:
        try:
            # trust_env=False: 绕开系统代理直连，理由见 app/core/apifootball.py docstring
            r = httpx.get(
                f"{settings.api_football_base_url}/fixtures",
                headers={"x-apisports-key": settings.api_football_key},
                params={"id": fid},
                timeout=10.0,
                trust_env=False,
            )
            r.raise_for_status()
            data = r.json()
            if check_api_error(data, f"拉取赛果 fixture={fid}"):
                return False
            items = data.get("response", [])
            if items:
                f_info = items[0].get("fixture", {})
                st = (f_info.get("status") or {}).get("short")
                g = items[0].get("goals", {})
                status = st or status
                gh = g.get("home") if g.get("home") is not None else gh
                ga = g.get("away") if g.get("away") is not None else ga
                if st in FINISHED:
                    db.execute(text(
                        "UPDATE fixtures SET status_short=:st, goals_home=:gh, goals_away=:ga WHERE id=:fid"
                    ), {"st": st, "gh": gh, "ga": ga, "fid": fid})
        except Exception as e:
            logger.debug(f"  API 查询失败 fixture={fid}: {e}")
            return False

    if status not in FINISHED or gh is None or ga is None:
        return False

    total = (gh or 0) + (ga or 0)

    # 读取 LLM 预测
    pred = db.execute(text(
        "SELECT llm_win, llm_over_under, llm_handicap, llm_score, "
        "llm_ou_line, llm_ou_type, llm_handicap_num, llm_handicap_team "
        "FROM predictions WHERE fixture_id=:fid"
    ), {"fid": fid}).fetchone()
    if not pred:
        return False

    # 胜平负正确性；完全没预测 → NULL（不参与分母）
    win_correct = judge_win(pred[0], gh, ga)

    # 大小球：按这条预测自己的盘口线判，不能写死 2.5；完全没预测 → NULL（不参与分母）
    ou_line, ou_type = parse_ou_prediction(pred[1], pred[4], pred[5])
    over25_correct = judge_ou(total, ou_line, ou_type)

    # 让球盘：文本优先，文本为空时用结构化 num/team；完全没预测 → NULL
    hc_val = parse_handicap(pred[2], pred[6], pred[7])
    handicap_correct = judge_handicap(gh, ga, hc_val)

    # Top3 比分（基于 llm_score）；完全没预测 → NULL（不参与分母）
    score_in_top3 = judge_score_top3(pred[3], gh, ga)

    db.execute(text("""
        UPDATE predictions SET
            actual_home_goals=:gh, actual_away_goals=:ga,
            win_correct=:wc, over25_correct=:oc,
            handicap_correct=:hcc, score_in_top3=:sc
        WHERE fixture_id=:fid
    """), {
        "gh": gh, "ga": ga,
        "wc": win_correct, "oc": over25_correct,
        "hcc": handicap_correct, "sc": score_in_top3,
        "fid": fid,
    })

    # 同步模型对比日志的命中标记（按 fixture_id 更新所有模型的记录）
    db.execute(text("""
        UPDATE model_compare_logs SET
            actual_home_goals=:gh, actual_away_goals=:ga,
            win_correct=:wc, ou_correct=:oc, score_correct=:sc
        WHERE fixture_id=:fid
    """), {
        "gh": gh, "ga": ga,
        "wc": win_correct, "oc": over25_correct, "sc": score_in_top3,
        "fid": fid,
    })
    return True
