#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""核心查询接口压测（只读，不发预测、不刷新上游）。

用途：对当前竞彩、胜负14、历史竞彩/胜负14做固定并发压测，输出
p50/p90/p95/p99、错误率、429、Cloudflare 缓存状态和历史缓存状态。

示例（在服务器上打源站）：
  APP_ENV=master .venv/bin/python tools/loadtest_core.py \
      --base http://127.0.0.1:8000 --path /api/jc/matches \
      --label jc-current --requests 400 --concurrency 50

历史接口在公网要求登录；本机直连 127.0.0.1 可用 `require_login_or_local`
放行。若要模拟公网登录态，传 `--token`（从环境变量读，别写进命令行）：
  LOADTEST_TOKEN=... .venv/bin/python tools/loadtest_core.py \
      --base http://127.0.0.1:8080 --path '/api/jc/history?page=1&page_size=20' ...

注意：历史接口本身有按 IP 限速（JC 120/min、SFC 60/min）。用本机直连压测时
请把 requests+warmup 控制在限额内，或显式接受 429，不要为了压测去改线上限速。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
import time
from collections import Counter

import httpx

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    values = sorted(values)
    if len(values) == 1:
        return values[0]
    k = (len(values) - 1) * p / 100.0
    lo = int(k)
    hi = min(lo + 1, len(values) - 1)
    return values[lo] + (values[hi] - values[lo]) * (k - lo)


def headers(args) -> dict:
    h = {"User-Agent": UA, "Accept": "application/json"}
    if args.token:
        h["Authorization"] = f"Bearer {args.token}"
    return h


async def one(client: httpx.AsyncClient, path: str, h: dict) -> dict:
    t0 = time.perf_counter()
    try:
        r = await client.get(path, headers=h)
        await r.aread()
        return {
            "ms": (time.perf_counter() - t0) * 1000.0,
            "status": r.status_code,
            "bytes": len(r.content),
            "cf": r.headers.get("cf-cache-status"),
            "history": r.headers.get("x-history-cache"),
            "error": None,
        }
    except Exception as e:
        return {
            "ms": (time.perf_counter() - t0) * 1000.0,
            "status": 0,
            "bytes": 0,
            "cf": None,
            "history": None,
            "error": f"{type(e).__name__}: {e}",
        }


async def run(args) -> dict:
    limits = httpx.Limits(
        max_connections=max(args.concurrency * 2, 10),
        max_keepalive_connections=max(args.concurrency, 5),
    )
    timeout = httpx.Timeout(args.timeout)
    async with httpx.AsyncClient(
            base_url=args.base.rstrip("/"), timeout=timeout, limits=limits,
            follow_redirects=False) as client:
        h = headers(args)
        warmup = []
        for _ in range(args.warmup):
            warmup.append(await one(client, args.path, h))

        sem = asyncio.Semaphore(args.concurrency)

        async def worker() -> dict:
            async with sem:
                return await one(client, args.path, h)

        started = time.perf_counter()
        results = await asyncio.gather(*(worker() for _ in range(args.requests)))
        wall = time.perf_counter() - started

    ms = [r["ms"] for r in results]
    ok = [r for r in results if r["status"] == 200]
    errors = [r for r in results if r["status"] not in (200, 429)]
    status = Counter(r["status"] for r in results)
    cf = Counter(r["cf"] for r in results if r["cf"])
    hist = Counter(r["history"] for r in results if r["history"])
    return {
        "label": args.label,
        "base": args.base,
        "path": args.path,
        "concurrency": args.concurrency,
        "requests": args.requests,
        "wall_s": round(wall, 3),
        "qps": round(len(results) / wall, 2) if wall else None,
        "ok": len(ok),
        "fail": len(errors),
        "http_429": status.get(429, 0),
        "status": dict(status),
        "cf_cache": dict(cf),
        "history_cache": dict(hist),
        "ms_avg": round(statistics.mean(ms), 1) if ms else None,
        "ms_p50": round(percentile(ms, 50), 1),
        "ms_p90": round(percentile(ms, 90), 1),
        "ms_p95": round(percentile(ms, 95), 1),
        "ms_p99": round(percentile(ms, 99), 1),
        "ms_max": round(max(ms), 1) if ms else None,
        "bytes_avg": round(statistics.mean([r["bytes"] for r in results]), 1) if results else 0,
        "warmup": [{k: r[k] for k in ("status", "ms", "cf", "history", "error")}
                   if r["error"] is None else
                   {"status": r["status"], "ms": round(r["ms"], 1), "error": r["error"]}
                   for r in warmup],
        "errors": [r["error"] for r in errors if r["error"]][:3],
    }


def main() -> int:
    p = argparse.ArgumentParser(description="核心查询接口只读压测")
    p.add_argument("--base", required=True, help="例如 http://127.0.0.1:8000")
    p.add_argument("--path", required=True, help="只读 GET 路径（可带 query）")
    p.add_argument("--label", default="endpoint")
    p.add_argument("--requests", type=int, default=100)
    p.add_argument("--concurrency", type=int, default=10)
    p.add_argument("--warmup", type=int, default=2,
                   help="预热次数；历史接口会占用 IP 限速额度")
    p.add_argument("--timeout", type=float, default=30.0)
    args = p.parse_args()
    args.token = os.environ.get("LOADTEST_TOKEN") or None
    if args.requests <= 0 or args.concurrency <= 0:
        p.error("requests/concurrency 必须 > 0")
    result = asyncio.run(run(args))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["fail"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
