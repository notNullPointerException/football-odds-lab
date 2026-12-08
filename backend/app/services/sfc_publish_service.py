# -*- coding: utf-8 -*-
"""胜负14本期公共结果自动发布。

用户口径（2026-12-08 定稿，含两次追加修正）：
  · 只有 admin 能手动跑 14 场预测；系统在【实际停售时间前 1 小时】自动生成公共结果。
    停售时间每期不同（21:00 / 22:00 / 23:00 都可能），一律从 sale_end 推，
    不写死钟点（用户 2026-12-08：「截止时间不是固定9点，看胜负14的截止时间」）。
  · 所有会员看到同一份 `sfc_publications`，不按用户现算。
  · 准备窗口 = publish_at - 10min（停售前 70 分钟）。第一次进入窗口时**强制重跑**
    全部有 fixture_id 的场次，拿最新赔率/伤停/首发，再覆盖已有 ready 行：
    admin 可能提前几小时跑，那时上游伤停/赔率还没出来，预测可能已经过时。
    这正是「截止投注前官网覆盖 admin」的实现（用户 2026-12-08）。
  · 每期只强制刷新一次（_REFRESH_DONE）。刷新失败、旧票保留时，下一轮不再重复
    跑 14 场；否则 DeepSeek/上游故障时会每 5 分钟烧一遍钱。
  · 停售后自动任务彻底停止（「到了截止时间后 admin 覆盖官网」）：
    admin 仍可用收盘赔率补跑并覆盖公共结果，由 publish_current 的 admin 路径放行。
  · error 行冷却 5 分钟、最多 3 次，防止自动发布变成无限重试器。
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta

from loguru import logger

from app.services import sfc_review_service as svc

_LOCK = threading.Lock()
_MAX_AUTO_ATTEMPTS = 3
_RETRY_COOLDOWN = timedelta(minutes=5)

# 本期已经强制重跑过 14 场的期号。进程内即可：定时任务只在一个进程里跑。
# 目的不是缓存结果，而是防止「刷新了但发布失败」时每 5 分钟重新烧 14 场 LLM。
_REFRESH_DONE: set[str] = set()


def _error_is_fresh(state: dict, now: datetime) -> bool:
    updated = svc._dt(state.get("updated_at"))
    return bool(updated and now - updated < _RETRY_COOLDOWN)


def _pred_stamp(state: dict) -> datetime | None:
    """票面里的预测时间：优先 pred_at，退回入库时间。

    pred_at 是 14 场 predictions 里最新的一条；比 updated_at 更能代表
    「这些赔率/伤停信息是什么时候拿的」。解析不了返回 None → 按陈旧处理。
    """
    return svc._dt(state.get("pred_at")) or svc._dt(
        state.get("updated_at") or state.get("published_at"))


def _needs_refresh(state: dict, prepare_at: datetime) -> bool:
    """已有票面是否在准备窗口之前生成 —— 那种用的是旧赔率，需要刷新。

    没有票面（pending/missing/generating）也返回 True：库里可能存着 admin
    几小时前跑的 predictions，不 force 的话 sfc_predict_job 会整批跳过。
    """
    stamp = _pred_stamp(state)
    return stamp is None or stamp < prepare_at


def sfc_publish_job(db=None) -> dict:
    """每 5 分钟跑一次：到准备窗口就强制刷新预测并写公共结果。"""
    if not _LOCK.acquire(blocking=False):
        return {"status": "busy"}
    try:
        issue = svc.latest_current_issue()
        if not issue:
            return {"status": "no_issue"}

        meta = svc.get_issue_meta(issue)
        if not meta:
            return {"status": "missing_meta", "issue": issue}

        now = datetime.now()
        sale_end = svc.sale_end_for(meta)
        publish_at = svc.publish_at_for(meta)
        if not sale_end or not publish_at:
            return {"status": "no_deadline", "issue": issue}
        if now >= sale_end:
            # 自动任务在停售那一刻结束；停售后的最终更新只能由 admin 手动触发。
            return {"status": "closed", "issue": issue}
        prepare_at = publish_at - svc.PREPARE_LEAD
        if now < prepare_at:
            return {"status": "too_early", "issue": issue}

        state = svc.publication_state(issue, is_admin=True)
        status = state.get("status")

        if status == "ready":
            if not _needs_refresh(state, prepare_at):
                # 票面已经是用准备窗口之后的预测生成的，没必要再烧 14 场
                return {"status": "already_published", "issue": issue,
                        "version": state.get("version")}
            if issue in _REFRESH_DONE:
                # 已经强制刷过一次（发布失败时旧票会保留）——不再重复跑，
                # 否则失败一次就会每 5 分钟重烧一遍 14 场。
                return {"status": "refresh_skipped", "issue": issue,
                        "version": state.get("version"),
                        "error": "本期已强制刷新过，公共结果沿用旧票"}
        elif status == "error":
            # 冷却 + 次数上限：自动发布不是无限重试器
            version = int(state.get("version") or 0)
            if version >= _MAX_AUTO_ATTEMPTS:
                return {"status": "attempts_exhausted", "issue": issue,
                        "version": version}
            if _error_is_fresh(state, now):
                return {"status": "cooldown", "issue": issue,
                        "version": version}

        # 第一次进入准备窗口必须 force：库里的 pred/llm 可能是 admin 几小时前
        # 跑的，不 force 会被 sfc_predict_job 当成「已预测」整批跳过。
        force = issue not in _REFRESH_DONE
        from app.services.sfc_predict_service import sfc_predict_job
        stats = sfc_predict_job(force=force)
        logger.info(f"SFC 自动发布前置预测 issue={issue} force={force}: {stats}")
        if isinstance(stats, dict) and stats.get("skipped") == "busy":
            # 定时预测/管理员批量正在跑：不要拿半套 prediction 去写 error 行，
            # 下一轮再来（这里不写 _REFRESH_DONE，保证刷新机会还在）。
            return {"status": "predict_busy", "issue": issue}
        if isinstance(stats, dict) and not stats.get("issue"):
            # 上游拉取失败，一场都没拿到：不能拿库里的旧预测冒充“刷新后”的结果。
            # 这种失败不花 LLM（只是拉列表），下一轮直接重试，不算用掉刷新机会。
            return {"status": "predict_failed", "issue": issue,
                    "predict": stats}
        if force:
            _REFRESH_DONE.add(issue)

        # refresh=True 允许 auto 覆盖早期 ready 票（admin 提前几小时生成的那种）；
        # 停售后 publish_current 仍会拒绝 auto 写入。
        result = svc.publish_current(issue, "auto", refresh=True)
        logger.info(f"SFC 自动发布 issue={issue}: {result.get('status')} "
                    f"v{result.get('version')} {result.get('error') or ''}")
        return {"status": result.get("status"), "issue": issue,
                "version": result.get("version"),
                "error": result.get("error"),
                "kept_existing": bool(result.get("kept_existing")),
                "publish_at": svc._iso(publish_at),
                "predict": stats}
    except Exception as e:
        logger.warning(f"SFC 公共结果自动发布失败: {type(e).__name__}: {e}")
        return {"status": "error", "error": f"{type(e).__name__}: {e}"}
    finally:
        _LOCK.release()
