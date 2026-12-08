# -*- coding: utf-8 -*-
"""历史分析页缓存 —— 只缓存「历史分页/聚合」，不把全量历史塞进 Redis。

分层原则（用户 2026-12-07 要求「每天增量数据和历史数据分开」）：
  · live:*  实时盘口/当日赛程，短 TTL（15~60s），现有的进程内缓存不动；
  · hist:*  历史比赛分页、档位统计、覆盖范围，TTL 5~10 分钟。
    只缓存「一页 20 条」的接口响应（几十 KB），不缓存 8 万场全量行。
    每次回填/补数后 bump 版本号，旧页自然失效，不需要 SCAN/DEL。

Redis 不可用时退化为进程内 LRU（最多 256 条 / 32MB，按 TTL 过期）。缓存内容与
用户无关，键里不含 token/用户名；接口仍要求登录，响应带 no-store。

每个 scope 有 Redis 条目上限（见 _MAX_ENTRIES）：翻页会逐页缓存，但历史页
总页数可达数千页、胜负彩单页响应约 390KB，不设上限时被爬完会吃掉几百 MB。
上限用 zset 按过期时间淘汰最旧的键，和 TTL 一起兜底。
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict

from loguru import logger

from app.core.redis_client import get_redis

_PREFIX = "hist"
_MEM_MAX = 256
_MEM_MAX_BYTES = 32 * 1024 * 1024
_mem: "OrderedDict[str, tuple[float, str]]" = OrderedDict()
_mem_bytes = 0
_mem_lock = threading.Lock()

# 每个 scope 的 Redis 条目上限；胜负彩单页 ~390KB，只留 16 页。
_MAX_ENTRIES = {"jc:page": 256, "jc:meta": 8, "stats": 64, "sfc:issues": 16}
_DEFAULT_MAX = 128


def _version(scope: str) -> str:
    r = get_redis()
    if r is not None:
        try:
            return str(r.get(f"{_PREFIX}:ver:{scope}") or "0")
        except Exception as e:
            logger.debug(f"history cache version 读取失败: {e}")
    with _mem_lock:
        return _mem_ver.get(scope, "0")


_mem_ver: dict[str, str] = {}


def bump(scope: str) -> str:
    """回填/重建后调用；版本号进缓存键，旧键自然过期。"""
    r = get_redis()
    ver = None
    if r is not None:
        try:
            ver = str(r.incr(f"{_PREFIX}:ver:{scope}"))
        except Exception as e:
            logger.debug(f"history cache bump 失败: {e}")
    global _mem_bytes
    with _mem_lock:
        if ver is None:
            ver = str(int(_mem_ver.get(scope, "0")) + 1)
        _mem_ver[scope] = ver
        # 本进程里该 scope 的旧键直接丢掉，避免内存兜底继续吐旧页。
        for k in [k for k in _mem if k.startswith(f"{_PREFIX}:{scope}:v")]:
            old = _mem.pop(k, None)
            if old:
                _mem_bytes -= len(old[1].encode("utf-8"))
    return ver


def _key(scope: str, parts: dict) -> str:
    raw = json.dumps(parts, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()
    return f"{_PREFIX}:{scope}:v{_version(scope)}:{digest}"


def get_json(scope: str, parts: dict):
    global _mem_bytes
    key = _key(scope, parts)
    r = get_redis()
    if r is not None:
        try:
            raw = r.get(key)
            if raw:
                return json.loads(raw)
            return None
        except Exception as e:
            logger.debug(f"history cache 读取失败: {e}")
    now = time.time()
    with _mem_lock:
        item = _mem.get(key)
        if item and item[0] > now:
            _mem.move_to_end(key)
            try:
                return json.loads(item[1])
            except ValueError:
                _mem.pop(key, None)
                _mem_bytes -= len(item[1].encode("utf-8"))
        elif item:
            _mem.pop(key, None)
            _mem_bytes -= len(item[1].encode("utf-8"))
    return None


def _track(r, scope: str, key: str, ttl: int) -> None:
    """在 zset 里登记键的过期时间，超出 scope 上限时删最旧的键。

    Redis 的过期是惰性的，光靠 TTL 无法知道「当前有多少页被缓存」。
    这个索引让缓存条目数有硬上限，避免被逐页爬取时无限吃内存。
    """
    idx = f"{_PREFIX}:idx:{scope}"
    now = time.time()
    r.zadd(idx, {key: now + ttl})
    r.zremrangebyscore(idx, "-inf", now)
    cap = _MAX_ENTRIES.get(scope, _DEFAULT_MAX)
    n = int(r.zcard(idx) or 0)
    if n > cap:
        overflow = n - cap
        old = r.zrange(idx, 0, overflow - 1)
        if old:
            r.delete(*old)
            r.zremrangebyrank(idx, 0, overflow - 1)


def set_json(scope: str, parts: dict, value, ttl: int = 300) -> None:
    global _mem_bytes
    key = _key(scope, parts)
    try:
        raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    except (TypeError, ValueError) as e:
        logger.debug(f"history cache 跳过不可序列化结果: {e}")
        return
    ttl = max(30, int(ttl))
    r = get_redis()
    if r is not None:
        try:
            r.setex(key, ttl, raw)
        except Exception as e:
            logger.debug(f"history cache 写入失败: {e}")
        else:
            try:
                _track(r, scope, key, ttl)
            except Exception as e:
                logger.debug(f"history cache 索引更新失败: {e}")
            return
    now = time.time()
    raw_bytes = len(raw.encode("utf-8"))
    with _mem_lock:
        old = _mem.get(key)
        if old:
            _mem_bytes -= len(old[1].encode("utf-8"))
        _mem[key] = (now + ttl, raw)
        _mem_bytes += raw_bytes
        _mem.move_to_end(key)
        while len(_mem) > _MEM_MAX or _mem_bytes > _MEM_MAX_BYTES:
            _, v = _mem.popitem(last=False)
            _mem_bytes -= len(v[1].encode("utf-8"))


def clear_memory() -> None:
    global _mem_bytes
    with _mem_lock:
        _mem.clear()
        _mem_bytes = 0
