"""Simple in-memory rate limiter."""
import threading
import time

# key -> 最近窗口内的命中时间戳列表
_hits: dict[str, list[float]] = {}
_lock = threading.Lock()

# 最长的限流窗口是 1 小时（predict: 120/h）。一个键最后一次命中超过这个
# 时长后就不会再影响任何判断，可以安全删除，避免任意用户名/IP 把字典撑爆。
_MAX_WINDOW_SECONDS = 3600
_SWEEP_INTERVAL_SECONDS = 60
_last_sweep = 0.0


def _sweep(now: float) -> None:
    """清掉所有已经过期、以后不会再用的键（调用方需持有 _lock）。"""
    global _last_sweep
    if now - _last_sweep < _SWEEP_INTERVAL_SECONDS:
        return
    stale = [k for k, ts in _hits.items()
             if not ts or now - ts[-1] >= _MAX_WINDOW_SECONDS]
    for k in stale:
        _hits.pop(k, None)
    _last_sweep = now


def hit(key: str, limit: int, window: int) -> bool:
    """Return True if under limit, False if rate limited.
    key: unique identifier (e.g. "login:ip:1.2.3.4")
    limit: max hits allowed
    window: time window in seconds
    """
    now = time.time()
    with _lock:
        _sweep(now)
        ts = [t for t in _hits.get(key, ()) if now - t < window]
        if len(ts) >= limit:
            _hits[key] = ts
            return False
        ts.append(now)
        _hits[key] = ts
        return True


def client_ip(request) -> str:
    """Extract the client IP used as the rate-limit bucket key.

    Behind the Cloudflare Tunnel the only trustworthy source is
    ``CF-Connecting-IP``: Cloudflare sets it at the edge and overwrites anything
    the browser sent. ``X-Forwarded-For`` must NOT be used here — nginx appends
    to it (``$proxy_add_x_forwarded_for``), so its leftmost entry is whatever the
    caller typed, and an attacker could rotate it to get a fresh bucket per
    request. Direct local calls have no CF header and fall back to the real
    socket peer (127.0.0.1), which is fine because uvicorn only listens locally.
    """
    cf = (request.headers.get("cf-connecting-ip") or "").strip()
    if cf:
        return cf
    return request.client.host if request.client else "unknown"
