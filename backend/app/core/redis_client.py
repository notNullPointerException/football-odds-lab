"""Redis 客户端（用于用户到期倒计时和 token）"""
import threading
import time

import redis
from loguru import logger

from app.core.config import settings

_redis = None
_lock = threading.Lock()
# Redis 挂掉后不要每个请求都 ping 一次（connect_timeout=3s 会把接口拖死），
# 失败后退避一段时间再试；期间调用方走内存兜底。
_RETRY_SECONDS = 15
_next_retry = 0.0


def get_redis():
    global _redis, _next_retry
    if _redis is not None:
        return _redis
    now = time.time()
    if now < _next_retry:
        return None
    with _lock:
        if _redis is not None:
            return _redis
        if time.time() < _next_retry:
            return None
        try:
            client = redis.Redis(
                host=getattr(settings, "redis_host", "127.0.0.1"),
                port=getattr(settings, "redis_port", 6379),
                db=getattr(settings, "redis_db", 0),
                password=getattr(settings, "redis_password", None) or None,
                decode_responses=True,
                socket_connect_timeout=3,
                # 连接建立后 Redis 卡死/断网时，读操作也要有上限，
                # 否则登录等接口会一直挂住。
                socket_timeout=3,
            )
            client.ping()
            _redis = client
            logger.info("Redis 已连接")
        except Exception as e:
            logger.warning(f"Redis 连接失败，将回退到内存模式: {e}")
            _redis = None
            _next_retry = time.time() + _RETRY_SECONDS
    return _redis
