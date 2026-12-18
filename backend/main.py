import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from loguru import logger

from app.core.log_config import setup_logger
from app.api.leagues import router as leagues_router
from app.api.teams import router as teams_router
from app.api.players import router as players_router
from app.api.standings import router as standings_router
from app.api.fixtures import router as fixtures_router
from app.api.scheduler import router as scheduler_router
from app.api.predictions import router as predictions_router
from app.api.jc import router as jc_router
from app.api.sfc import router as sfc_router
from app.api.auth import router as auth_router, touch_token, get_user_id_from_token
from app.api.audit import router as audit_router
from app.api.cs import router as cs_router
from app.core.config import settings
from app.core.error_handlers import register_exception_handlers
from app.core.rate_limit import client_ip
from app.services.audit_service import log_action, sanitize_query
from app.services.scheduler import init_scheduler, shutdown_scheduler

# 初始化日志
setup_logger()


# asyncio.to_thread 的 worker 数。默认是 min(32, cpu+4)，这台 10 核只有 14 个 ——
# 而「跑 14 场预测」正好要 14 个并发，定时任务（每 2 分钟一次的赛程同步也走 to_thread）
# 一占，最后那几场就得排队。实测见过 14 场被切成两波、中间断 17 分钟。
#
# 为什么可以调大：预测的瓶颈是等 LLM / api-football 的网络返回，不占 GIL，多给线程是安全的。
# 为什么不能无限大：**每个预测会全程独占一条 DB 连接**（predict_fixture 从 SessionLocal()
# 一直持有到 finally 才 close，中间跨着最长 90 秒的 LLM 调用），而连接池是
# app/db/session.py 的 pool_size=10 + max_overflow=20 = 30。取 24：装得下 14 场并发
# 外加定时任务和几个普通接口，又给连接池留 6 条余量。改这个数先回头看连接池。
_THREAD_WORKERS = 24


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期: 注册定时任务"""
    # 注意: 禁用了 alembic 自动迁移，因为 autogenerate 会删除没有 SQLAlchemy 模型的表
    # （predictions、scheduler_tasks、scheduler_logs 使用 raw SQL 管理）
    # 新增表请手动建表或手动编写迁移

    asyncio.get_running_loop().set_default_executor(
        ThreadPoolExecutor(max_workers=_THREAD_WORKERS, thread_name_prefix="worker"))
    logger.info(f"线程池 worker 数 = {_THREAD_WORKERS}（asyncio.to_thread 用）")

    # 邮件后端：线上若还是 console，发送会被拒绝，这里提前告警，避免部署后才发现
    logger.info(f"邮件后端 MAIL_BACKEND={settings.mail_backend}")
    if settings.app_env == "master" and settings.mail_backend.strip().lower() != "resend":
        logger.warning(
            "生产环境 MAIL_BACKEND 不是 resend，找回密码邮件将无法发送；"
            "请在 .env.master 配置 RESEND_API_KEY 与 MAIL_BACKEND=resend")

    if settings.scheduler_enabled:
        logger.info("正在注册定时任务...")
        init_scheduler()
    else:
        logger.info("SCHEDULER_ENABLED=false，跳过定时任务")

    try:
        yield
    except BaseException:
        pass
    finally:
        if settings.scheduler_enabled:
            await shutdown_scheduler()
            logger.info("定时任务已取消")


app = FastAPI(
    title="Football API Proxy",
    description="API-Football v3.9.3 代理服务",
    version="1.0.0",
    lifespan=lifespan,
)

# 全局兜底：未捕获异常 / 参数校验 / 框架默认英文 404 都换成用户能看懂的中文；
# 系统细节只写日志，绝不随响应返回（用户 2026-12-07 要求）。
register_exception_handlers(app)

# ⚠️ 不再开后门 CORS：前端与 API 同源（同一个 8000 端口），不需要跨域。
# 原来的 allow_origins=["*"] + allow_credentials=True 等于允许任意网站带凭据调本 API。


@app.middleware("http")
async def security_headers(request, call_next):
    """基础安全响应头（防 MIME 嗅探 / 点击劫持 / 外链脚本注入）。"""
    response = await call_next(request)
    h = response.headers
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("X-Frame-Options", "DENY")
    h.setdefault("Referrer-Policy", "no-referrer")
    h.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
    # 页面全部脚本/样式内联，所以 'unsafe-inline' 必须留；但外域脚本一律禁止。
    h.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; "
        "img-src 'self' data: blob: https:; "
        "style-src 'self' 'unsafe-inline'; "
        "script-src 'self' 'unsafe-inline'; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; base-uri 'self'",
    )
    # HTML 页面每次使用前必须向服务器确认（ETag/Last-Modified 会回 304）。
    # 否则浏览器启发式缓存会继续跑旧页面，出现「后端已经修了、用户还是旧 UI」。
    path = request.url.path
    if path == "/" or path.endswith(".html"):
        h["Cache-Control"] = "no-cache, must-revalidate"
    elif path in ("/api/jc/matches.js", "/api/sfc/matches.guest.js"):
        # 这两个 URL 故意带 .js：Cloudflare 免费套餐默认不缓存 JSON/HTML，
        # 但会按静态扩展名缓存 .js（2026-12-18 实测 MISS→HIT）。响应体仍是 JSON。
        # 手动刷新走不带 .js 的 ?refresh=true；那种请求和任何非 200 都不进缓存。
        refresh = (request.query_params.get("refresh") or "").strip().lower()
        if refresh in ("1", "true", "yes") or response.status_code != 200:
            h["Cache-Control"] = "private, no-store"
        else:
            h["Cache-Control"] = "public, max-age=120, stale-while-revalidate=600"
            h["CDN-Cache-Control"] = "public, max-age=120, stale-while-revalidate=600"
        h["X-Robots-Tag"] = "noindex, nofollow"
    elif path in ("/api/jc/matches", "/api/sfc/matches"):
        # 不带 .js 的是登录态/手动刷新路径，绝不做公共缓存。
        h["Cache-Control"] = "private, no-store"
    elif path.startswith("/league-logos/"):
        # 联赛图标是静态小图，同源且不常变；缓存一天，切页不再重复取。
        h["Cache-Control"] = "public, max-age=86400"
    elif path.startswith("/api/cs/"):
        # 客服数据带登录态且变化快，浏览器缓存只会让页面停在旧状态
        h["Cache-Control"] = "no-store"
    return response


@app.middleware("http")
async def sliding_session(request, call_next):
    """滑动的会话过期（Spring Session 式空转超时，不是登录后固定 30 分钟）。

    只要有请求带着 Bearer token，就把 Redis 里该 token 的 TTL 拉回 30 分钟
    （剩余 < 25 分钟才写，见 touch_token）。放在中间件而不是 get_current_user：
    赛程/竞彩/体彩这些公开浏览接口没有 auth 依赖，用户一直翻它们也必须算活跃，
    否则正在用站的人还是会被登录满 30 分钟硬踢下线。

    Redis 操作丢线程池，不阻塞事件循环；续期失败只记日志，不影响正常请求。
    """
    authorization = request.headers.get("authorization") or ""
    if authorization.startswith("Bearer "):
        try:
            await asyncio.to_thread(touch_token, authorization[7:])
        except Exception:
            pass
    return await call_next(request)


# 记录已登录用户的 API 操作。只记方法/路径/查询参数，**不读请求体**，
# 密码和验证码不会进日志。静态文件、心跳、验证码、点击上报本身都跳过
# （点击由端点自己写一条 menu 记录，避免双份）。
# 管理页只有 admin 能操作，其动作不需要记（用户 2026-11-25 要求）：
# 用户管理（/api/auth/admin/*）、开通/续费、查操作日志都不进审计。
_AUDIT_SKIP_PATHS = {
    "/api/health",
    "/api/auth/me",
    "/api/auth/captcha",
    "/api/audit/click",
    "/api/audit/logs",
    "/api/auth/activate",
    "/api/cs/client-log",
}
_AUDIT_SKIP_PREFIXES = ("/api/auth/admin/",)


@app.middleware("http")
async def audit_user_actions(request, call_next):
    started = time.perf_counter()
    response = await call_next(request)
    try:
        path = request.url.path
        if (request.method != "OPTIONS"
                and path.startswith("/api/")
                and path not in _AUDIT_SKIP_PATHS
                and not path.startswith(_AUDIT_SKIP_PREFIXES)):
            authorization = request.headers.get("authorization") or ""
            if authorization.startswith("Bearer "):
                uid = await asyncio.to_thread(get_user_id_from_token, authorization[7:])
                if uid:
                    log_action(
                        user_id=uid,
                        action_type="api",
                        method=request.method,
                        path=path,
                        query=sanitize_query(request.url.query),
                        status_code=response.status_code,
                        ip=client_ip(request),
                        ua=request.headers.get("user-agent", "")[:512],
                        duration_ms=int((time.perf_counter() - started) * 1000),
                    )
    except Exception as e:
        # 审计失败不能影响正常请求
        logger.warning(f"[audit] 中间件记录失败: {e}")
    return response


# 注册路由
app.include_router(leagues_router, prefix="/api", tags=["Leagues"])
app.include_router(teams_router, prefix="/api", tags=["Teams"])
app.include_router(players_router, prefix="/api", tags=["Players"])
app.include_router(standings_router, prefix="/api", tags=["Standings"])
app.include_router(fixtures_router, prefix="/api", tags=["Fixtures"])
app.include_router(scheduler_router, prefix="/api", tags=["Scheduler"])
app.include_router(predictions_router, prefix="/api", tags=["Predictions"])
app.include_router(jc_router, prefix="/api", tags=["JC"])
app.include_router(sfc_router, prefix="/api", tags=["SFC"])
app.include_router(auth_router, prefix="/api/auth", tags=["Auth"])
app.include_router(audit_router, prefix="/api", tags=["Audit"])
app.include_router(cs_router, prefix="/api", tags=["CS"])


@app.get("/api/health")
async def health():
    """健康检查"""
    return {"status": "ok"}


# 前端(零构建静态页) —— 必须挂在所有 /api 路由之后，
# 否则 mount("/") 会先匹配，把 /api/* 也当成静态文件去磁盘找。
_STATIC_DIR = Path(__file__).resolve().parent / "static"
if _STATIC_DIR.is_dir():
    # 音乐等媒体文件
    _MEDIA_DIR = Path(__file__).resolve().parent / "media"
    if _MEDIA_DIR.exists():
        app.mount("/media", StaticFiles(directory=str(_MEDIA_DIR)), name="media")

    app.mount("/", StaticFiles(directory=str(_STATIC_DIR), html=True), name="static")
else:
    logger.warning(f"静态目录不存在，前端不可用: {_STATIC_DIR}")
