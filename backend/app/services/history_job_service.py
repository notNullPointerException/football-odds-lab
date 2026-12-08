# -*- coding: utf-8 -*-
"""历史数据每日合并任务（胜负彩 + 竞彩）。

一条链按顺序做四件事：
  1. 胜负彩赛果同步       —— 写 sfc_issues / sfc_issue_matches
  2. 竞彩最近 N 天同步    —— 写 jc_history_matches
  3. 胜负彩历史回放       —— 写 history_predictions(source='sfc')
  4. 竞彩历史回放         —— 写 history_predictions(source='jc')

为什么合成一条：3 依赖 1、4 依赖 2；拆成独立 task 时调度器不保证前者跑完，
回放可能读到还没落库的赛果。合成串行执行后顺序才确定。

失败隔离：每一步单独 try/except，某一步失败不会阻止后面的步骤；
最后汇总失败再抛，scheduler_logs 会标 failed 并带上失败步骤名。

时间安排：
  · history_daily 13:30 —— 在 13:15 胜负彩存档之后，避开同一批表的并发 upsert；
    欧洲场次早已结束，美洲场次和官方赛果延迟也能兜住。
  · history_retry 20:30 —— 补当天晚场/延迟赛果；在 19:45 胜负彩预测之后，
    留出时间避免同时写 sfc_issue_matches。

回放只读本地库、只用市场模型，不调用 DeepSeek / API-Football。
"""
from __future__ import annotations

import datetime

from loguru import logger

from app.services import (history_cache_service, history_prediction_service,
                          jc_history_sync_service)
from app.services.sfc_history_service import sfc_result_sync_job

# 回放只补最近这段窗口：定时任务不需要每次全表扫 8 万行。
# 首次全量回填仍走 tools/history_backfill.py。
REPLAY_LOOKBACK_DAYS = 30

_DAILY_RECENT_DAYS = 3
_RETRY_RECENT_DAYS = 2


def _run_step(name: str, fn, results: list) -> None:
    try:
        value = fn()
        results.append({"step": name, "ok": True, "result": value})
        logger.info(f"[history] {name} 完成: {value}")
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        results.append({"step": name, "ok": False, "error": error})
        logger.error(f"[history] {name} 失败: {error}")


def _replay_window() -> tuple[str, str]:
    end = datetime.date.today()
    start = end - datetime.timedelta(days=REPLAY_LOOKBACK_DAYS)
    return start.isoformat(), end.isoformat()


def _bump_cache() -> None:
    # 回放会改历史页的模型卡片和 stats 聚合；JC 同步会改覆盖范围。
    for scope in ("jc:page", "jc:meta", "stats", "sfc:issues"):
        history_cache_service.bump(scope)


def _run(recent_days: int) -> dict:
    results = []
    start, end = _replay_window()

    _run_step("sfc_result_sync", lambda: sfc_result_sync_job(), results)
    _run_step("jc_recent_sync",
              lambda: jc_history_sync_service.sync_recent(recent_days, bump=False),
              results)
    _run_step("sfc_replay",
              lambda: history_prediction_service.build_sfc(start=start, end=end),
              results)
    _run_step("jc_replay",
              lambda: history_prediction_service.build_jc(start=start, end=end),
              results)

    try:
        _bump_cache()
    except Exception as e:
        logger.warning(f"[history] 缓存 bump 失败(不影响已落库数据): {e}")

    failed = [r for r in results if not r["ok"]]
    summary = {"steps": results, "failed": [r["step"] for r in failed]}
    if failed:
        detail = ", ".join(f"{r['step']}({r['error']})" for r in failed)
        raise RuntimeError(f"历史任务部分失败: {detail}")
    return summary


def history_daily_job(db=None) -> dict:
    """scheduler 入口：午间主跑（13:30）。"""
    return _run(_DAILY_RECENT_DAYS)


def history_retry_job(db=None) -> dict:
    """scheduler 入口：晚间补跑（20:30），只补最近 2 天。"""
    return _run(_RETRY_RECENT_DAYS)
