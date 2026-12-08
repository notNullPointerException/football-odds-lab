# -*- coding: utf-8 -*-
"""生成历史回放预测 history_predictions（竞彩 + 胜负14场）。

只读本地库，不调用 API-Football / DeepSeek / 任何外部服务，也不写 predictions。
默认用「市场模型」：收盘 1X2 赔率去水 → 反推泊松 λ → 概率/大小球/比分/Top3。
这是历史页的主力模型，原因见 tools/history_model_report.py 的回测结论：
XGB/Logit/混合模型在时间外验证集上没有稳定跑赢收盘赔率。

用法（cwd = backend）：
    .venv/bin/python tools/history_backfill.py --source=all
    .venv/bin/python tools/history_backfill.py --source=jc --start=2025-01-01 --end=2025-12-31
    .venv/bin/python tools/history_backfill.py --source=sfc --rebuild
    .venv/bin/python tools/history_backfill.py --source=jc --limit=1000   # 试跑

--rebuild 会先删掉该 source 的旧行；不加则断点续跑，只补缺失。
--with-replay 才尝试 XGB 本地回放（慢，且需要 fixtures 特征齐全，默认关闭）。
"""
import argparse
import sys
import time

sys.path.insert(0, ".")

from app.services import history_cache_service, history_prediction_service  # noqa: E402


def _progress(label):
    def fn(i, total, written, skipped):
        if i % 1000 == 0 or i == total:
            print(f"  {label} {i}/{total} 写入 {written} 跳过 {skipped}", flush=True)
    return fn


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", choices=("jc", "sfc", "all"), default="all")
    ap.add_argument("--start")
    ap.add_argument("--end")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--rebuild", action="store_true")
    ap.add_argument("--with-replay", action="store_true",
                    help="尝试 XGB 本地回放；默认只用市场模型")
    args = ap.parse_args()

    sources = ("jc", "sfc") if args.source == "all" else (args.source,)
    t0 = time.time()
    for src in sources:
        print(f"[{src}] 开始 {'重建' if args.rebuild else '增量'} "
              f"{args.start or '-'} ~ {args.end or '-'}", flush=True)
        fn = history_prediction_service.build_jc if src == "jc" else history_prediction_service.build_sfc
        r = fn(start=args.start, end=args.end, limit=args.limit,
               rebuild=args.rebuild, with_replay=args.with_replay,
               progress=_progress(src))
        print(f"[{src}] 完成 {r}", flush=True)
        if r.get("written"):
            # scope 必须和 API 实际使用的缓存键一致：
            #   jc  历史页 = jc:page，聚合统计 = stats
            #   sfc 历史页 = sfc:issues（不是 sfc:page，那个键不存在）
            scopes = ("jc:page", "stats") if src == "jc" else ("sfc:issues",)
            for scope in scopes:
                history_cache_service.bump(scope)
            print(f"[{src}] 缓存版本已 bump {scopes}", flush=True)
    print(f"总耗时 {time.time() - t0:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
