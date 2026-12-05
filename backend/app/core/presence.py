"""在线状态（客服用）。

Redis 键 60 秒过期，登录用户的请求刷新；没 Redis 时进程内兜底。
只用于客服工作台/会员端「客服在线」显示，不参与鉴权。
"""
import threading
import time

from app.core.redis_client import get_redis

ONLINE_TTL_SECONDS = 60
TOUCH_INTERVAL_SECONDS = 20   # 同一用户最多 20 秒写一次 Redis

_last_touch = {}
_fallback_until = {}
_lock = threading.Lock()


def _key(user_id: int) -> str:
    return f"cs:online:{user_id}"


def mark_online(user_id: int) -> None:
    """标记用户在线；由 get_current_user 在已登录请求里调用。"""
    now = time.time()
    with _lock:
        if now - _last_touch.get(user_id, 0) < TOUCH_INTERVAL_SECONDS:
            return
        _last_touch[user_id] = now
        _fallback_until[user_id] = now + ONLINE_TTL_SECONDS
    r = get_redis()
    if r:
        try:
            r.setex(_key(user_id), ONLINE_TTL_SECONDS, "1")
        except Exception:
            # Redis 故障时继续用进程内的兜底时间
            pass


def online_user_ids(user_ids) -> set:
    """返回给定 user_id 中当前在线的集合。"""
    ids = [int(x) for x in user_ids]
    if not ids:
        return set()
    r = get_redis()
    if r:
        try:
            vals = r.mget([_key(i) for i in ids])
            return {i for i, v in zip(ids, vals) if v}
        except Exception:
            pass
    now = time.time()
    with _lock:
        return {i for i in ids if _fallback_until.get(i, 0) > now}
