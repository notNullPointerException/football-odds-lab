# -*- coding: utf-8 -*-
"""给竞彩历史回放补五项玩法核对列（play_had / play_hhad / ... / plays_covered）。

【为什么】
2026-12-09 起历史页按「复式覆盖是否包含实际结果」统计五项玩法；旧历史
（约 8 万行）没有这组列。不回填的话，收盘回放统计永远是 0 样本。
这里只读本地库里的 prob / λ / 收盘赔率 / 让球线 / 半场比分，本地重算，
不调用 DeepSeek、不调用 API-Football、不改任何概率算法。

口径固定为「收盘回放」：不是当时赛前 T-30 的定版画面。T-30 定版由
scheduler 的 jc_play_freeze 任务在停售前 30 分钟落库，两套统计绝不合并。

用法（cwd = backend）：
    # 本地（test 分支/本机库）
    APP_ENV=test .venv/bin/python tools/jc_play_backfill.py --limit=1000   # 试跑
    APP_ENV=test .venv/bin/python tools/jc_play_backfill.py                # 全量
    APP_ENV=test .venv/bin/python tools/jc_play_backfill.py --force        # 重算已有
    APP_ENV=test .venv/bin/python tools/jc_play_backfill.py --stats        # 只看统计

幂等：默认只补 plays_version 为空或低于当前版本的行；--force 才重算全部。
"""
import argparse
import json
import sys
import time

sys.path.insert(0, ".")

from app.services import history_prediction_service as hp  # noqa: E402


def _progress(i, total, updated, failed):
    if i % 2000 == 0 or i == total:
        print(f"  {i}/{total} 已补 {updated} 失败 {failed}", flush=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=None,
                    help="只处理前 N 行（试跑用）")
    ap.add_argument("--force", action="store_true",
                    help="连已有 plays_version 的行也重算")
    ap.add_argument("--stats", action="store_true",
                    help="只打印现有五项统计，不写库")
    args = ap.parse_args()

    if args.stats:
        from app.db.session import SessionLocal
        db = SessionLocal()
        try:
            hp.ensure_table(db)
            print(json.dumps(hp.plays_stats(db, "jc"), ensure_ascii=False, indent=1))
        finally:
            db.close()
        return 0

    print("开始回填竞彩五项核对列（本地计算，不调外部服务）…", flush=True)
    t0 = time.time()
    res = hp.backfill_plays(limit=args.limit, force=args.force,
                            progress=_progress)
    print(json.dumps(res, ensure_ascii=False), f"{time.time() - t0:.1f}s")

    from app.db.session import SessionLocal
    db = SessionLocal()
    try:
        print(json.dumps(hp.plays_stats(db, "jc"), ensure_ascii=False, indent=1))
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
