# -*- coding: utf-8 -*-
"""实时盘口「最后一份可用数据」——只用于上游故障兜底。

和 hist:* 历史缓存完全分开：
  · live:jc:last / live:sfc:last  最后一次成功拉到的实时页 payload，TTL 48 小时
  · 正常请求仍然走进程内 15 秒缓存（快、够用），这里只在「上游挂了且内存里也没有」
    时读，比如服务刚重启就赶上体彩接口故障。
  · 只存页面 payload（几 KB），不存原始报文，也不参与正常读取路径。

Redis 不可用时静默跳过：没有兜底，但绝不拖慢/拖挂实时接口。
"""
from __future__ import annotations

import datetime
import json

from loguru import logger

from app.core.redis_client import get_redis

_PREFIX = "live"
_TTL = 48 * 3600


def _key(name: str) -> str:
    return f"{_PREFIX}:{name}:last"


def save(name: str, payload: dict) -> None:
    """上游成功返回后调用；失败只记 debug，不影响接口。"""
    r = get_redis()
    if r is None:
        return
    try:
        raw = json.dumps(
            {"saved_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
             "payload": payload},
            ensure_ascii=False, separators=(",", ":"), default=str,
        )
        r.setex(_key(name), _TTL, raw)
    except Exception as e:
        logger.debug(f"live cache 写入失败 {name}: {type(e).__name__}: {e}")


def load(name: str) -> dict | None:
    """读最后一份可用快照；没有/损坏/Redis 不可用都返回 None。"""
    r = get_redis()
    if r is None:
        return None
    try:
        raw = r.get(_key(name))
        if not raw:
            return None
        obj = json.loads(raw)
        payload = obj.get("payload")
        if not isinstance(payload, dict):
            return None
        return {"payload": payload, "saved_at": obj.get("saved_at")}
    except Exception as e:
        logger.debug(f"live cache 读取失败 {name}: {type(e).__name__}: {e}")
        return None
