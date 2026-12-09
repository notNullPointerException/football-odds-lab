"""登录 / 注册 / 当前用户（Redis 存到期时间）"""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Header, Request
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from loguru import logger

from app.db.session import get_db
from app.models.user import User
from app.models.recharge_log import RechargeLog
from app.core.redis_client import get_redis
from app.core.presence import mark_online
from app.core.rate_limit import hit, client_ip
from app.services.audit_service import log_action
from app.services.mail_service import (
    MailError, MailQuotaExceeded, is_valid_email, mask_email, normalize_email,
)
from app.services.password_reset_service import (
    CooldownError,
    PURPOSE_BIND,
    PURPOSE_REGISTER,
    PURPOSE_RESET,
    discard,
    send_reset_code,
    send_verification_code,
    verify_code,
)

router = APIRouter()


PASSWORD_MIN_LEN = 6
PASSWORD_MAX_LEN = 12
PASSWORD_AUTO_LEN = 10
PASSWORD_LENGTH_MSG = f"密码长度需为{PASSWORD_MIN_LEN}-{PASSWORD_MAX_LEN}位"
PASSWORD_WEAK_MSG = "密码太简单，请勿使用纯数字、纯字母、连续或重复字符"

WEAK_PASSWORDS = {
    "123456", "1234567", "12345678", "123456789",
    "111111", "000000", "888888", "666666", "123123", "112233",
    "121212", "654321", "abc123", "abc12345", "a123456", "aa123456",
    "password", "passw0rd", "pass1234", "admin", "admin123", "root1234",
    "qwerty", "qwerty12", "qwerty123", "asdfgh", "asdfghj", "zxcvbn",
    "zxcvbnm", "1qaz2wsx", "q1w2e3r4", "iloveyou", "welcome", "letmein",
    "monkey", "dragon", "football", "baseball", "sunshine", "princess",
    "master", "shadow", "superman", "michael", "jennifer", "trustno1",
    "test1234", "user1234", "guest123", "changeme", "secret123",
}
WEAK_SEQUENCES = (
    "12345", "54321", "abcdef", "qwerty", "asdfgh", "zxcvbn",
    "password", "iloveyou", "welcome", "admin",
)


def _is_repeated_pattern(pwd: str) -> bool:
    """整串同一个字符，或由重复片段组成（aaaaaa / abcabc / 121212）。"""
    if len(set(pwd)) == 1:
        return True
    for size in range(1, len(pwd) // 2 + 1):
        if len(pwd) % size == 0 and pwd == pwd[:size] * (len(pwd) // size):
            return True
    return False


def _has_sequential_run(pwd: str, run: int = 4) -> bool:
    """连续递增/递减的字母或数字（1234 / abcd / 9876）。"""
    lower = pwd.lower()
    for i in range(len(lower) - run + 1):
        chunk = lower[i:i + run]
        if not (chunk.isdigit() or chunk.isalpha()):
            continue
        diffs = [ord(b) - ord(a) for a, b in zip(chunk, chunk[1:])]
        if all(d == 1 for d in diffs) or all(d == -1 for d in diffs):
            return True
    return False


def is_weak_password(pwd: str) -> bool:
    if not (PASSWORD_MIN_LEN <= len(pwd) <= PASSWORD_MAX_LEN):
        return True
    lower = pwd.lower()
    if lower in WEAK_PASSWORDS:
        return True
    # 与页面提示一致：新密码必须是「字母 + 数字」组合，纯字母/纯数字/纯符号都拒绝。
    if not re.search(r"[A-Za-z]", pwd) or not re.search(r"\d", pwd):
        return True
    if _is_repeated_pattern(lower):
        return True
    if _has_sequential_run(lower):
        return True
    if any(seq in lower for seq in WEAK_SEQUENCES):
        return True
    return False


def _password_has_fullwidth_or_edge_space(pwd: str) -> bool:
    """手机中文输入法会打出全角字符/句末空格，密码框里看不出来。

    登录页不会替密码做转换（避免静默改掉用户真实密码），所以注册和
    管理员重置时直接把这类密码拦掉，避免生成一个前端根本输不进去的密码。
    """
    return bool(re.search(r"[！-～　]", pwd)) or pwd != pwd.strip()


def validate_new_password(pwd: str) -> None:
    """新密码统一校验：6-12 位、非全角/首尾空格、不是弱密码。"""
    if not (PASSWORD_MIN_LEN <= len(pwd) <= PASSWORD_MAX_LEN):
        raise HTTPException(400, PASSWORD_LENGTH_MSG)
    if _password_has_fullwidth_or_edge_space(pwd):
        raise HTTPException(400, "密码里有全角字符或首尾空格，请切英文键盘重输")
    if is_weak_password(pwd):
        raise HTTPException(400, PASSWORD_WEAK_MSG)

import bcrypt

PBKDF2_ROUNDS = 120_000
BCRYPT_ROUNDS = 12   # Spring Security BCryptPasswordEncoder 默认 10，这里更慢更抗爆破


def hash_password(password: str) -> str:
    """bcrypt（与 Spring Security BCryptPasswordEncoder 同一算法）。

    每个密码独立随机盐，慢哈希 + 加盐 → 拿到数据库也几乎不可能反推出密码。
    库里同时兼容三种历史格式，登录成功时自动升级成 bcrypt：
      $2b$...              bcrypt（当前格式）
      pbkdf2_sha256$...    PBKDF2（过渡格式）
      64 位十六进制        无盐 sha256（最老格式）
    """
    pw = password.encode()[:72]   # bcrypt 只取前 72 字节，显式截断避免版本差异
    return bcrypt.hashpw(pw, bcrypt.gensalt(rounds=BCRYPT_ROUNDS)).decode()


def verify_password(plain: str, stored: str) -> bool:
    try:
        if stored.startswith("$2"):        # bcrypt: $2a$ / $2b$ / $2y$
            return bcrypt.checkpw(plain.encode()[:72], stored.encode())
        if stored.startswith("pbkdf2_sha256$"):
            _, rounds, b64salt, b64hash = stored.split("$")
            dk = hashlib.pbkdf2_hmac(
                "sha256", plain.encode(), base64.b64decode(b64salt), int(rounds)
            )
            return hmac.compare_digest(dk, base64.b64decode(b64hash))
    except Exception:
        return False
    # 最老格式：无盐 sha256（常量时间对比）
    return hmac.compare_digest(hashlib.sha256(plain.encode()).hexdigest(), stored)


def needs_password_upgrade(stored: str) -> bool:
    return not stored.startswith("$2")


class RegisterIn(BaseModel):
    # 长度硬上限：防大体积请求（业务规则仍由 validate_new_password 的 6-12 位检查兜住）
    username: str = Field(max_length=64)
    # 不设 required：缺了由 register() 返回 400 中文提示，避免 422 的数组 detail
    email: str = Field(default="", max_length=254)
    # 邮箱归属验证：先调 /api/auth/email/register-code 发 6 位码，这里必须回填
    email_code: str = Field(default="", max_length=16)
    password: str = Field(max_length=64)
    plan: str = Field(default="week", max_length=20)
    # 图形验证码已移到发邮箱码那一步；字段保留只为兼容旧前端，注册本身不再校验
    captcha_id: str = Field(default="", max_length=64)
    captcha_code: str = Field(default="", max_length=16)
    privacy_agree: bool = False

# 价格表（单位：元）
PLANS = {
    "week":    {"weeks": 1,  "price": 188,  "label": "周卡"},
    "month":   {"weeks": 4,  "price": 588,  "label": "月卡"},
    "quarter": {"weeks": 12, "price": 1488, "label": "季卡"},
    "year":    {"weeks": 52, "price": 4888, "label": "年卡"},
}


def _apply_plan(user: User, plan: str) -> datetime:
    """把套餐时长加到到期时间上：未过期从现有到期日顺延，过期/新用户从现在起算。"""
    p = PLANS.get(plan)
    if not p:
        raise HTTPException(400, "套餐不存在（week/month/quarter/year）")
    now = datetime.utcnow()
    base = user.expires_at if (user.expires_at and user.expires_at > now) else now
    user.expires_at = base + timedelta(weeks=p["weeks"])
    return user.expires_at


class LoginIn(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=64)
    captcha_id: str = Field(default="", max_length=64)
    captcha_code: str = Field(default="", max_length=16)
    remember: bool = False   # 勾「保持登录」→ 30 天 token；否则仍是 30 分钟空闲超时
    # 登录不再要求隐私勾选（同意只在注册时发生）；旧前端多传 privacy_agree 会被忽略


class UserOut(BaseModel):
    id: int
    username: str
    role: str
    expires_at: Optional[datetime]
    is_active: bool
    is_member: bool = False   # 由 _user_out() 填，不是数据库列
    # 只出脱敏邮箱，完整地址永不下发
    email_masked: str = ""
    has_email: bool = False

    class Config:
        from_attributes = True


# 数据库里的 expires_at 是 UTC（datetime.utcnow 写入）；对外一律转成北京时间输出。
# 只改展示，不改存储：is_member/续费计算仍用 UTC 比较，存量数据不用迁移。
BJ_TZ = timezone(timedelta(hours=8))


def _to_bj(dt: Optional[datetime]) -> Optional[datetime]:
    if not dt:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(BJ_TZ)


def _user_out(user: User) -> UserOut:
    out = UserOut.model_validate(user)
    # 带 +08:00 的 ISO，前端 new Date()/切片显示都是北京时间
    out.expires_at = _to_bj(user.expires_at)
    out.is_member = is_member(user)
    out.email_masked = mask_email(user.email) if user.email else ""
    out.has_email = bool(user.email)
    return out


# Redis keys
def _user_expire_key(user_id: int) -> str:
    return f"user:expire:{user_id}"

def _token_key(token: str) -> str:
    return f"token:{token}"


def set_user_expiry(user_id: int, expires_at: datetime):
    """把用户到期时间写入 Redis（TTL 精确到秒）"""
    r = get_redis()
    if not r:
        return
    ttl = int((expires_at - datetime.utcnow()).total_seconds())
    if ttl > 0:
        try:
            r.setex(_user_expire_key(user_id), ttl, expires_at.isoformat())
            logger.info(f"用户 {user_id} 到期时间已写入 Redis，TTL={ttl}s")
        except Exception as e:
            # Redis 只是倒计时展示，写失败不能影响开通/续费本身
            logger.warning(f"用户 {user_id} 到期时间写 Redis 失败: {e}")


def is_member(user: User) -> bool:
    """会员判定：admin 永久有效；普通用户看到期时间。

    以【数据库 expires_at】为准 —— Redis 键只做倒计时展示，
    Redis 重启丢了键不能把付费用户变成非会员。
    """
    if user.role == "admin":
        return True
    return bool(user.expires_at and user.expires_at > datetime.utcnow())


# 会话空闲超时：30 分钟没有请求才失效；有请求就滑动续期。
# 与 Spring Security / Spring Session 的 server.servlet.session.timeout 语义一致：
# 计的是【距最后一次活动的空闲时长】，不是从登录起算的绝对时长 ——
# 否则正在用站的人用满 30 分钟会被硬踢下线。
TOKEN_TTL_SECONDS = 1800
# 剩余低于这个值才写 Redis 续期，避免每个请求都写一次（最坏 5 分钟写一次）。
TOKEN_REFRESH_BELOW = 1500
# 勾选「保持登录」时的会话时长（30 天）。与登录页的「记住账号密码」是两件事：
# 这个只管 token 活多久，账号密码回填由浏览器本地存储单独负责。
REMEMBER_TTL_HOURS = 24 * 30


# Redis 不可用时的进程内 token 兜底。
# Redis 正常时只写 Redis；只有写入失败/无 Redis 才写这里，避免「Redis 里
# 已经登出删掉的 token，被内存副本复活」。单进程部署下兜底才有效。
_token_mem: dict[str, dict] = {}
_token_lock = threading.Lock()


def _prune_mem_tokens(now: Optional[datetime] = None) -> None:
    now = now or datetime.utcnow()
    with _token_lock:
        for t in [t for t, v in _token_mem.items() if v.get("expires") <= now]:
            _token_mem.pop(t, None)


def _mem_token_user(token: str) -> Optional[int]:
    """从内存兜底取 uid；顺手清掉过期项。"""
    now = datetime.utcnow()
    with _token_lock:
        info = _token_mem.get(token)
        if not info:
            return None
        if info["expires"] <= now:
            _token_mem.pop(token, None)
            return None
        return info["user_id"]


def _touch_mem_token(token: str) -> bool:
    with _token_lock:
        info = _token_mem.get(token)
        if not info:
            return False
        info["expires"] = datetime.utcnow() + timedelta(seconds=TOKEN_TTL_SECONDS)
        return True


def create_token(user_id: int, hours: float | None = None) -> str:
    ttl = int(hours * 3600) if hours else TOKEN_TTL_SECONDS
    token = secrets.token_urlsafe(32)
    stored = False
    r = get_redis()
    if r:
        try:
            r.setex(_token_key(token), ttl, str(user_id))
            stored = True
        except Exception as e:
            logger.warning(f"token 写入 Redis 失败，改用内存兜底: {e}")
    if not stored:
        _prune_mem_tokens()
        with _token_lock:
            _token_mem[token] = {
                "user_id": user_id,
                "expires": datetime.utcnow() + timedelta(seconds=ttl),
            }
    return token


def touch_token(token: str) -> None:
    """滑动续期：把活跃会话的 TTL 拉回 30 分钟。

    只在「键存在且剩余 < 25 分钟」时续 —— 已过期（ttl=-2）或不存在的不续，
    不会把登出/被踢的 token 复活。Redis 故障时静默跳过，不能因为续期失败
    把正常请求变成 500（token 还有剩余时长，下次请求再试）。
    """
    r = get_redis()
    if r:
        try:
            ttl = r.ttl(_token_key(token))
            if 0 < ttl < TOKEN_REFRESH_BELOW:
                r.expire(_token_key(token), TOKEN_TTL_SECONDS)
                return
            if ttl != -2:
                return
            # ttl=-2：Redis 里没有。可能这个 token 是 Redis 故障期间
            # 建在内存里的，若内存有则续期，否则什么都不做。
        except Exception as e:
            logger.warning(f"token 滑动续期失败: {e}")
    _touch_mem_token(token)


def get_user_id_from_token(token: str) -> Optional[int]:
    r = get_redis()
    if r:
        try:
            uid = r.get(_token_key(token))
            if uid:
                return int(uid)
            # Redis 明确说没有：只有 Redis 故障期间建在内存里的 token
            # 才可能还活着；没有内存副本就按无效处理。
            return _mem_token_user(token)
        except Exception as e:
            logger.warning(f"token 读取 Redis 失败，改用内存兜底: {e}")
    return _mem_token_user(token)


def revoke_user_tokens(user_id: int):
    """让某用户的所有已登录会话立即失效（Redis 和进程内兜底都清）。

    改密码/禁用账号后调用：旧 token 不能继续用新密码的账号。
    """
    r = get_redis()
    if r:
        try:
            for key in r.scan_iter(match="token:*", count=500):
                if r.get(key) == str(user_id):
                    r.delete(key)
        except Exception as e:
            logger.warning(f"清除用户 {user_id} 的 token 失败: {e}")
    _prune_mem_tokens()
    with _token_lock:
        for t in [t for t, v in _token_mem.items() if v.get("user_id") == user_id]:
            _token_mem.pop(t, None)


def get_current_user(
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
) -> Optional[User]:
    if not authorization or not authorization.startswith("Bearer "):
        return None
    token = authorization[7:]
    user_id = get_user_id_from_token(token)
    if not user_id:
        return None
    user = db.query(User).filter(User.id == user_id).first()
    # role=guest 是未登录客服用的影子账号，只允许走 /api/cs/guest/*，
    # 绝不能凭 Bearer token 当成普通用户使用。
    if not user or not user.is_active or user.role == "guest":
        return None
    # 滑动续期在 main.py 的 sliding_session 中间件里统一做（带 Bearer 的请求都算活跃），
    # 这里不再重复 touch，避免每个已登录请求多打一次 Redis。
    # ⚠️ 这里【不判会员到期】：到期只是失去预测权限，登录/浏览照常。
    # 会员门槛放在 require_member 里，只挡付费功能。
    mark_online(user.id)   # 客服在线状态（内部 20 秒节流）
    return user


# ── 权限依赖 ──────────────────────────────────────────────
# 规则：游客可浏览历史/赛程；预测类功能必须【登录 + 会员】。

def is_local_request(request: Request) -> bool:
    """是不是本机脚本直连 127.0.0.1:8000（tools/*.py 的历史查询走这条）。

    外部请求经 cloudflared → nginx:8080 → uvicorn，nginx 一定会加
    `X-Forwarded-For`，Cloudflare 一定会加 `CF-Connecting-IP`；两个都没有、
    且 socket 对端是回环，才认作本机。这样既不用给一堆本地工具发 token，
    也不会因为某个头缺失就把公网请求误判成本机。
    """
    if request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for"):
        return False
    host = request.client.host if request.client else ""
    return host in ("127.0.0.1", "::1", "localhost")


def require_login_or_local(
    request: Request,
    user: Optional[User] = Depends(get_current_user),
) -> Optional[User]:
    """历史/复盘类只读接口：登录用户放行；本机工具直连放行；公网匿名 401。"""
    if user:
        return user
    if is_local_request(request):
        return None
    raise HTTPException(401, "请先登录")


def require_login(user: Optional[User] = Depends(get_current_user)) -> User:
    if not user:
        raise HTTPException(401, "请先登录")
    return user


def require_member(user: Optional[User] = Depends(get_current_user)) -> User:
    if not user:
        raise HTTPException(401, "请先登录")
    if not is_member(user):
        # expires_at 有值 = 开过会员但已到期（如周卡用完了），要提示续费，
        # 不能和「从未开通」用同一句话，否则老用户看不出是哪种情况。
        if user.expires_at:
            raise HTTPException(403, "会员已到期，请续费后再使用预测功能")
        raise HTTPException(403, "该功能需要会员，请先开通会员")
    return user


def require_admin(user: Optional[User] = Depends(get_current_user)) -> User:
    if not user:
        raise HTTPException(401, "请先登录")
    if user.role != "admin":
        raise HTTPException(403, "需要管理员权限")
    return user


def _ensure_not_builtin_admin(user: User, action: str):
    """统一护栏：只保护【内置 admin】这一个账号，任何后台操作都不能修改它。

    内置 admin 唯一且是最高权限，禁用 / 重置密码 / 删号都会把自己锁死；
    二级管理员（role=admin 但用户名不是 admin）由内置 admin 管理，
    可以正常禁用、启用、重置密码。
    """
    if user.username == "admin":
        raise HTTPException(400, f"内置 admin 账号不允许{action}")


def _ensure_can_change_email(user: User) -> None:
    """管理员账号统一禁止自助修改邮箱。

    用户 2026-12-07 明确「所有用户都可以修改邮箱，但是 admin 除外」。
    这里按 role=admin 处理：内置 admin 和二级管理员都不能在个人中心换绑，
    避免把管理员账号的找回入口交给用户侧操作。
    """
    if user.role == "admin":
        raise HTTPException(403, "管理员账号不支持修改邮箱")



import io
import random
import string
from fastapi.responses import Response
from PIL import Image, ImageDraw, ImageFont

def _captcha_key(cid: str) -> str:
    return f"captcha:{cid}"

@router.get("/captcha")
def get_captcha(request: Request):
    """生成图形验证码，返回图片 + captcha_id"""
    # 每张图都要跑一次 Pillow，限流防刷 CPU
    if not hit(f"captcha:ip:{client_ip(request)}", 60, 60):
        raise HTTPException(429, "请求过于频繁，请稍后再试")
    code = "".join(random.choices(string.ascii_uppercase + string.digits, k=4))
    cid = secrets.token_urlsafe(8)
    # 由 _store_captcha 自己决定写 Redis 还是内存兜底。之前这里先判 r，
    # Redis 不可用时整张验证码根本没存，所有登录/注册都会报「验证码错误」。
    _store_captcha(cid, code)  # 5分钟有效
    # 生成图片
    img = Image.new("RGB", (160, 56), color=(30, 34, 43))
    draw = ImageDraw.Draw(img)
    font = None
    for path in (
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ):
        try:
            font = ImageFont.truetype(path, 32)
            break
        except Exception:
            continue
    if font is None:
        try:
            font = ImageFont.load_default(size=32)
        except TypeError:
            font = ImageFont.load_default()
    for i, ch in enumerate(code):
        draw.text((12 + i*36, 8), ch, fill=(230, 233, 239), font=font)
    # 干扰线
    for _ in range(3):
        draw.line([(random.randint(0,160), random.randint(0,56)),
                   (random.randint(0,160), random.randint(0,56))], fill=(74,158,255), width=1)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return Response(content=buf.getvalue(), media_type="image/png",
                    headers={"X-Captcha-Id": cid,
                             "Access-Control-Expose-Headers": "X-Captcha-Id",
                             # 验证码是一次性的，一秒钟都不能缓存：
                             # 缓存命中 = 图/键对不上，提交必报「验证码错误」
                             "Cache-Control": "no-store, max-age=0"})


# 内存验证码兜底（Redis 不可用时）：cid -> (code, 过期时间戳)
# 旧实现只存 code、不过期也不清理，没人提交的验证码会一直留在内存里。
CAPTCHA_TTL_SECONDS = 300
_mem_captcha: dict[str, tuple[str, float]] = {}


def _prune_mem_captcha(now: Optional[float] = None) -> None:
    now = now or time.time()
    for cid in [k for k, (_, exp) in _mem_captcha.items() if exp <= now]:
        _mem_captcha.pop(cid, None)


def _store_captcha(cid: str, code: str):
    _prune_mem_captcha()
    r = get_redis()
    if r:
        try:
            r.setex(_captcha_key(cid), CAPTCHA_TTL_SECONDS, code.lower())
            return
        except Exception as e:
            logger.warning(f"验证码写 Redis 失败，改用内存兜底: {e}")
    _mem_captcha[cid] = (code.lower(), time.time() + CAPTCHA_TTL_SECONDS)


def verify_captcha(cid: str, code: str) -> bool:
    if not cid or not code:
        return False
    code = code.lower().strip()
    r = get_redis()
    if r:
        try:
            stored = r.get(_captcha_key(cid))
            if stored is not None:
                if stored == code:
                    r.delete(_captcha_key(cid))
                    return True
                return False
            # Redis 里没有：可能是 Redis 故障期间生成、只存在内存的验证码
        except Exception as e:
            logger.warning(f"验证码读取 Redis 失败，改用内存兜底: {e}")
    _prune_mem_captcha()
    item = _mem_captcha.pop(cid, None)
    if not item:
        return False
    stored, expires = item
    return expires > time.time() and stored == code



@router.post("/register")
def register(body: RegisterIn, request: Request, db: Session = Depends(get_db)):
    if not hit(f"reg:ip:{client_ip(request)}", 5, 600):
        raise HTTPException(429, "注册过于频繁，请稍后再试")
    username = (body.username or "").strip()
    if not username:
        raise HTTPException(400, "请填写用户名")
    if len(username) > 8:
        raise HTTPException(400, "用户名最长8位")
    validate_new_password(body.password)
    email = normalize_email(body.email)
    if not email:
        raise HTTPException(400, "请填写邮箱（用于找回密码）")
    if not is_valid_email(email):
        raise HTTPException(400, "邮箱格式不正确")
    if not body.privacy_agree:
        raise HTTPException(400, "请先阅读并同意服务条款和隐私政策")
    # 图形验证码只在「发送邮箱验证码」时校验（防止拿注册接口刷邮件）；
    # 注册本身以邮箱验证码为准：能收到信才说明这个邮箱真实且属于本人。
    existing = db.query(User).filter(User.username == username).first()
    if existing:
        raise HTTPException(400, "用户名已存在，请换一个")
    if db.query(User).filter(User.email == email).first():
        raise HTTPException(400, "该邮箱已被其他账号使用")
    if not verify_code(email, body.email_code, PURPOSE_REGISTER):
        raise HTTPException(400, "邮箱验证码错误或已过期，请重新获取")
    # 注册即可登录/浏览（游客级权限）；会员是单独的付费开通，
    # 付款后管理员用 /activate?username=xxx&plan=week 开通。
    user = User(
        username=username,
        email=email,
        password_hash=hash_password(body.password),
        role="user",
        is_active=True,
        expires_at=None,
        privacy_agreed_at=datetime.utcnow(),
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        # 并发注册同名/同邮箱：唯一索引是最后一道闸门
        db.rollback()
        if db.query(User).filter(User.username == username).first():
            raise HTTPException(400, "用户名已存在，请换一个")
        raise HTTPException(400, "该邮箱已被其他账号使用")
    db.refresh(user)
    token = create_token(user.id)
    log_action(
        user_id=user.id, username=user.username, action_type="auth",
        action="注册", method="POST", path="/api/auth/register", status_code=200,
        ip=client_ip(request), ua=request.headers.get("user-agent", "")[:512],
        duration_ms=0,
    )
    return {"token": token, "user": _user_out(user)}


@router.post("/login")
def login(body: LoginIn, request: Request, db: Session = Depends(get_db)):
    # 防密码爆破：按来源 IP 和按被打的用户名各一个桶。
    # ⚠️ 一次请求只能各记一次 hit()：曾经写成两个阈值对（10/5 和 20/10），
    #    同一个键被计两次，实际生效上限被砍半（IP 5 次 / 账号 3 次）。
    ip = client_ip(request)
    username = (body.username or "").strip()
    if not username:
        raise HTTPException(400, "请填写用户名")
    # 用户名列是 utf8mb4_unicode_ci（大小写不敏感），限流键也按大小写归一，
    # 否则攻击者换一下大小写就能绕开「同一账号 5 次」的限制。
    if not hit(f"login:ip:{ip}", 10, 300):
        raise HTTPException(429, "登录尝试过多，请5分钟后再试")
    if not hit(f"login:user:{username.casefold()}", 5, 300):
        raise HTTPException(429, "该账号登录失败次数过多，请5分钟后再试")
    if not verify_captcha(body.captcha_id, body.captcha_code):
        raise HTTPException(400, "验证码错误或已过期")
    user = db.query(User).filter(User.username == username).first()
    # 两个分支分开报：没注册 vs 密码错。登录页按原话显示，不夹带用户名/密码细节。
    # role=guest 是未登录客服的影子账号，对外表现成「用户名不存在」。
    if not user or user.role == "guest":
        log_action(
            username=username, action_type="auth",
            action="登录失败：用户名不存在", method="POST",
            path="/api/auth/login", status_code=404, ip=ip,
            ua=request.headers.get("user-agent", "")[:512], duration_ms=0,
        )
        raise HTTPException(404, "当前用户名不存在")
    if not verify_password(body.password, user.password_hash):
        log_action(
            username=username, action_type="auth",
            action="登录失败：用户名或密码错误", method="POST",
            path="/api/auth/login", status_code=401, ip=ip,
            ua=request.headers.get("user-agent", "")[:512], duration_ms=0,
        )
        raise HTTPException(401, "用户名或密码错误")
    if not user.is_active:
        log_action(
            user_id=user.id, username=user.username, action_type="auth",
            action="登录失败：账号已禁用", method="POST",
            path="/api/auth/login", status_code=403, ip=ip,
            ua=request.headers.get("user-agent", "")[:512], duration_ms=0,
        )
        raise HTTPException(403, "账号已禁用")
    # 旧格式（sha256 / pbkdf2）在成功登录后静默升级成 bcrypt（用户无感）。
    # 登录不记录隐私同意时间 —— privacy_agreed_at 只在注册时写。
    if needs_password_upgrade(user.password_hash):
        user.password_hash = hash_password(body.password)
        db.commit()
    # 会员到期不影响登录，只影响预测功能（见 require_member）
    if user.expires_at and user.role != "admin":
        set_user_expiry(user.id, user.expires_at)
    token = create_token(user.id, hours=REMEMBER_TTL_HOURS if body.remember else None)
    log_action(
        user_id=user.id, username=user.username, action_type="auth",
        action="登录（保持登录）" if body.remember else "登录",
        method="POST", path="/api/auth/login", status_code=200, ip=ip,
        ua=request.headers.get("user-agent", "")[:512], duration_ms=0,
    )
    return {"token": token, "user": _user_out(user)}


@router.get("/me")
def me(user: User = Depends(require_login)):
    return _user_out(user)


# ── 邮箱找回密码 ───────────────────────────────────────────
# 泛化文案：不确认「这个邮箱有没有注册过」，减少账号枚举。
_FORGOT_GENERIC_MSG = "如果该邮箱已注册，验证码已发送，请查收（含垃圾邮件箱）"


def _email_digest(email: str) -> str:
    """限流键/Redis 键只用哈希，键里不出现明文邮箱。"""
    return hashlib.sha256((email or "").strip().lower().encode("utf-8")).hexdigest()


class ForgotPasswordIn(BaseModel):
    email: str = Field(default="", max_length=254)
    captcha_id: str = Field(default="", max_length=64)
    captcha_code: str = Field(default="", max_length=16)


class ResetPasswordByEmailIn(BaseModel):
    email: str = Field(default="", max_length=254)
    code: str = Field(default="", max_length=16)
    new_password: str = Field(default="", max_length=64)


class RegisterEmailCodeIn(BaseModel):
    email: str = Field(default="", max_length=254)
    captcha_id: str = Field(default="", max_length=64)
    captcha_code: str = Field(default="", max_length=16)


class BindEmailCodeIn(BaseModel):
    email: str = Field(default="", max_length=254)
    # 发码前先验当前密码：防止 token 被盗后直接把找回邮箱改成攻击者的
    password: str = Field(default="", max_length=64)


class BindEmailIn(BaseModel):
    email: str = Field(default="", max_length=254)
    password: str = Field(default="", max_length=64)
    code: str = Field(default="", max_length=16)


class ChangePasswordIn(BaseModel):
    old_password: str = Field(default="", max_length=64)
    new_password: str = Field(default="", max_length=64)


# 发信失败对用户只说这两句（不暴露 Resend/额度/状态码等内部信息）
_MAIL_QUOTA_MSG = "今日验证码邮件发送次数已达上限，请明天再试；如急需处理，请联系客服"
_MAIL_FAIL_MSG = "验证码邮件暂时发送失败，请稍后重试；如持续失败，请联系客服处理"


@router.post("/password/forgot")
def forgot_password(
    body: ForgotPasswordIn,
    request: Request,
    db: Session = Depends(get_db),
):
    """发送 6 位找回验证码。

    不存在的邮箱 / 未绑定 / 被禁用 / 内置 admin 一律泛化 200 且不发信；
    只有「邮箱存在但发信失败」才返回 503（注册接口本来就暴露邮箱占用，
    因此这不构成新的枚举面）。
    """
    ip = client_ip(request)
    if not hit(f"forgot:ip:{ip}", 10, 300):
        raise HTTPException(429, "请求过于频繁，请稍后再试")
    email = normalize_email(body.email)
    if not email:
        raise HTTPException(400, "请填写邮箱")
    if not is_valid_email(email):
        raise HTTPException(400, "邮箱格式不正确")
    if not verify_captcha(body.captcha_id, body.captcha_code):
        raise HTTPException(400, "验证码错误或已过期")

    user = db.query(User).filter(User.email == email).first()
    allowed = bool(user and user.is_active and user.username != "admin")
    if not allowed:
        return {"ok": True, "msg": _FORGOT_GENERIC_MSG}
    # 按邮箱单独限流：60 秒冷却之外的兜底（5 次/小时）
    if not hit(f"forgot:email:{_email_digest(email)}", 5, 3600):
        return {"ok": True, "msg": _FORGOT_GENERIC_MSG}

    try:
        send_reset_code(email)
    except CooldownError:
        # 冷却中：仍返回泛化 200，避免用「是否 429」探测邮箱是否注册
        return {"ok": True, "msg": _FORGOT_GENERIC_MSG}
    except MailQuotaExceeded as e:
        logger.warning(f"找回密码发信达到每日上限 email={mask_email(email)}: {e}")
        raise HTTPException(429, _MAIL_QUOTA_MSG)
    except MailError as e:
        logger.warning(f"找回密码发信失败 email={mask_email(email)}: {e}")
        raise HTTPException(503, _MAIL_FAIL_MSG)

    log_action(
        user_id=user.id, username=user.username, action_type="auth",
        action=f"发送找回验证码：{mask_email(email)}", method="POST",
        path="/api/auth/password/forgot", status_code=200, ip=ip,
        ua=request.headers.get("user-agent", "")[:512], duration_ms=0,
    )
    return {"ok": True, "msg": _FORGOT_GENERIC_MSG}


@router.post("/password/reset")
def reset_password_by_email(
    body: ResetPasswordByEmailIn,
    request: Request,
    db: Session = Depends(get_db),
):
    """用邮箱验证码重置密码；成功后踢掉该账号全部会话。"""
    ip = client_ip(request)
    if not hit(f"reset:ip:{ip}", 10, 300):
        raise HTTPException(429, "尝试过多，请稍后再试")
    email = normalize_email(body.email)
    if not is_valid_email(email):
        raise HTTPException(400, "邮箱格式不正确")
    pwd = body.new_password or ""
    validate_new_password(pwd)
    if not hit(f"reset:email:{_email_digest(email)}", 10, 300):
        raise HTTPException(429, "尝试过多，请稍后再试")

    user = db.query(User).filter(User.email == email).first()
    # 不存在/禁用/内置 admin 与「验证码错误」同一句话
    if not user or not user.is_active or user.username == "admin":
        raise HTTPException(400, "验证码错误或已过期，请重新获取")
    if not verify_code(email, body.code):
        raise HTTPException(400, "验证码错误或已过期，请重新获取")

    user.password_hash = hash_password(pwd)
    db.commit()
    revoke_user_tokens(user.id)   # 旧密码的登录态立即失效
    log_action(
        user_id=user.id, username=user.username, action_type="auth",
        action=f"邮箱找回重置密码：{mask_email(email)}", method="POST",
        path="/api/auth/password/reset", status_code=200, ip=ip,
        ua=request.headers.get("user-agent", "")[:512], duration_ms=0,
    )
    return {"ok": True, "msg": "密码已重置，请用新密码登录"}


@router.post("/password/change")
def change_password(
    body: ChangePasswordIn,
    request: Request,
    user: User = Depends(require_login),
    db: Session = Depends(get_db),
):
    """登录用户修改密码：先验当前密码，成功后其他会话全部失效。"""
    ip = client_ip(request)
    if not hit(f"pwdchange:user:{user.id}", 10, 600):
        raise HTTPException(429, "尝试过多，请稍后再试")

    old = body.old_password or ""
    if not old or not verify_password(old, user.password_hash):
        log_action(
            user_id=user.id, username=user.username, action_type="auth",
            action="修改密码失败：当前密码错误", method="POST",
            path="/api/auth/password/change", status_code=401, ip=ip,
            ua=request.headers.get("user-agent", "")[:512], duration_ms=0,
        )
        raise HTTPException(401, "当前密码错误")

    pwd = body.new_password or ""
    validate_new_password(pwd)
    if pwd == old:
        raise HTTPException(400, "新密码不能和当前密码相同")

    user.password_hash = hash_password(pwd)
    db.commit()
    # 改密码后所有旧登录态失效；给当前页面发一个新 token，避免本机也被踢下线。
    revoke_user_tokens(user.id)
    token = create_token(user.id)
    log_action(
        user_id=user.id, username=user.username, action_type="auth",
        action="修改密码", method="POST",
        path="/api/auth/password/change", status_code=200, ip=ip,
        ua=request.headers.get("user-agent", "")[:512], duration_ms=0,
    )
    return {"ok": True, "msg": "密码已修改", "token": token}


@router.post("/email/register-code")
def send_register_email_code(
    body: RegisterEmailCodeIn,
    request: Request,
    db: Session = Depends(get_db),
):
    """注册前发送邮箱验证码（图形验证码 + 邮箱未占用检查）。

    注册接口不再校验图形验证码，改为校验这里的邮箱验证码：
    邮箱格式只能挡住手滑，只有真的收到 6 位码才能证明邮箱真实且属于本人。
    """
    ip = client_ip(request)
    if not hit(f"regcode:ip:{ip}", 5, 600):
        raise HTTPException(429, "请求过于频繁，请稍后再试")
    email = normalize_email(body.email)
    if not email:
        raise HTTPException(400, "请填写邮箱")
    if not is_valid_email(email):
        raise HTTPException(400, "邮箱格式不正确")
    if not verify_captcha(body.captcha_id, body.captcha_code):
        raise HTTPException(400, "验证码错误或已过期")
    if db.query(User).filter(User.email == email).first():
        raise HTTPException(400, "该邮箱已被其他账号使用")
    # 同一邮箱每小时最多 3 封：图形验证码之外的第二道闸
    if not hit(f"regcode:email:{_email_digest(email)}", 3, 3600):
        raise HTTPException(429, "该邮箱获取验证码的次数过多，请稍后再试；如确有需要，请联系客服处理")
    try:
        send_verification_code(email, PURPOSE_REGISTER)
    except CooldownError as e:
        raise HTTPException(429, f"请 {e.remaining} 秒后再试")
    except MailQuotaExceeded as e:
        logger.warning(f"注册邮箱发码达到每日上限 email={mask_email(email)}: {e}")
        raise HTTPException(429, _MAIL_QUOTA_MSG)
    except MailError as e:
        logger.warning(f"注册邮箱发码失败 email={mask_email(email)}: {e}")
        raise HTTPException(503, _MAIL_FAIL_MSG)
    return {"ok": True, "msg": "验证码已发送，请查收（含垃圾邮件箱）",
            "email_masked": mask_email(email)}


@router.post("/email/bind-code")
def send_bind_email_code(
    body: BindEmailCodeIn,
    request: Request,
    user: User = Depends(require_login),
    db: Session = Depends(get_db),
):
    """个人中心更换邮箱：先验当前密码，再往新邮箱发 6 位码。"""
    _ensure_can_change_email(user)
    if not hit(f"emailbindcode:user:{user.id}", 5, 600):
        raise HTTPException(429, "操作过于频繁，请稍后再试")
    email = normalize_email(body.email)
    if not email:
        raise HTTPException(400, "请填写邮箱")
    if not is_valid_email(email):
        raise HTTPException(400, "邮箱格式不正确")
    if not body.password or not verify_password(body.password, user.password_hash):
        raise HTTPException(401, "当前密码错误")
    if user.email == email:
        return {"ok": True, "changed": False, "msg": "邮箱未变化"}
    exists = db.query(User).filter(
        User.email == email, User.id != user.id).first()
    if exists:
        raise HTTPException(400, "该邮箱已被其他账号使用")
    if not hit(f"emailbindcode:email:{_email_digest(email)}", 3, 3600):
        raise HTTPException(429, "该邮箱获取验证码的次数过多，请稍后再试；如确有需要，请联系客服处理")
    try:
        send_verification_code(email, PURPOSE_BIND)
    except CooldownError as e:
        raise HTTPException(429, f"请 {e.remaining} 秒后再试")
    except MailQuotaExceeded as e:
        logger.warning(f"换绑邮箱发码达到每日上限 email={mask_email(email)}: {e}")
        raise HTTPException(429, _MAIL_QUOTA_MSG)
    except MailError as e:
        logger.warning(f"换绑邮箱发码失败 email={mask_email(email)}: {e}")
        raise HTTPException(503, _MAIL_FAIL_MSG)
    log_action(
        user_id=user.id, username=user.username, action_type="auth",
        action=f"发送换绑邮箱验证码：{mask_email(email)}", method="POST",
        path="/api/auth/email/bind-code", status_code=200, ip=client_ip(request),
        ua=request.headers.get("user-agent", "")[:512], duration_ms=0,
    )
    return {"ok": True, "changed": True,
            "msg": "验证码已发送到新邮箱，请查收（含垃圾邮件箱）",
            "email_masked": mask_email(email)}


@router.post("/email/bind")
def bind_email(
    body: BindEmailIn,
    request: Request,
    user: User = Depends(require_login),
    db: Session = Depends(get_db),
):
    """登录后绑定/更换找回邮箱（当前密码 + 新邮箱验证码）。"""
    _ensure_can_change_email(user)
    if not hit(f"emailbind:user:{user.id}", 10, 300):
        raise HTTPException(429, "操作过于频繁，请稍后再试")
    email = normalize_email(body.email)
    if not email:
        raise HTTPException(400, "请填写邮箱")
    if not is_valid_email(email):
        raise HTTPException(400, "邮箱格式不正确")
    if not body.password or not verify_password(body.password, user.password_hash):
        raise HTTPException(401, "当前密码错误")

    exists = db.query(User).filter(
        User.email == email, User.id != user.id).first()
    if exists:
        raise HTTPException(400, "该邮箱已被其他账号使用")
    if user.email == email:
        return {"email_masked": mask_email(email), "has_email": True, "changed": False}
    if not verify_code(email, body.code, PURPOSE_BIND):
        raise HTTPException(400, "邮箱验证码错误或已过期，请重新获取")

    old_email = user.email
    user.email = email
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(400, "该邮箱已被其他账号使用")
    # 换绑后，旧邮箱和新邮箱上可能残留“改绑前发出的”找回验证码。
    # 不清掉的话，旧邮箱后来被别人绑定，旧码就可能重置到新主人的账号。
    if old_email:
        discard(old_email, PURPOSE_RESET)
    discard(email, PURPOSE_RESET)
    log_action(
        user_id=user.id, username=user.username, action_type="auth",
        action=f"绑定邮箱：{mask_email(email)}", method="POST",
        path="/api/auth/email/bind", status_code=200, ip=client_ip(request),
        ua=request.headers.get("user-agent", "")[:512], duration_ms=0,
    )
    return {"email_masked": mask_email(email), "has_email": True, "changed": True}


@router.post("/logout")
def logout(request: Request, authorization: Optional[str] = Header(None)):
    if authorization and authorization.startswith("Bearer "):
        token = authorization[7:]
        uid = get_user_id_from_token(token)
        # Redis 与进程内兜底都要删：Redis 故障期间建的 token 只存在内存里，
        # 只删 Redis 会让它在内存里继续有效。
        with _token_lock:
            _token_mem.pop(token, None)
        r = get_redis()
        if r:
            try:
                r.delete(_token_key(token))
            except Exception as e:
                logger.warning(f"退出登录时删除 Redis token 失败: {e}")
        if uid:
            log_action(
                user_id=uid, action_type="auth", action="退出登录",
                method="POST", path="/api/auth/logout", status_code=200,
                ip=client_ip(request), ua=request.headers.get("user-agent", "")[:512],
                duration_ms=0,
            )
    return {"ok": True}

@router.post("/activate")
def activate_user(
    username: str,
    plan: Optional[str] = None,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """管理员开通会员：plan=week/month/quarter/year 时按套餐顺延到期时间。

    必须带管理员 token：Authorization: Bearer <admin token>。
    未过期的老会员续费时从现有到期时间往后加，不吞掉剩余天数。
    """
    user = db.query(User).filter(User.username == username).first()
    if not user:
        raise HTTPException(404, "用户不存在")
    # 管理员（含二级）本身就是会员，开通会员会写一条金额虚高的充值记录
    if user.role == "admin":
        raise HTTPException(400, "管理员账号不需要开通会员")
    user.is_active = True
    if plan:
        _apply_plan(user, plan)
        # 首页滚动条的数据源；手动开通也记一条
        db.add(RechargeLog(
            username=user.username,
            plan=plan,
            amount=PLANS[plan]["price"],
        ))
    db.commit()
    if user.expires_at and user.role != "admin":
        set_user_expiry(user.id, user.expires_at)
    exp_bj = _to_bj(user.expires_at)
    return {"msg": f"已激活 {username}，到期 {exp_bj:%Y-%m-%d %H:%M}（北京时间）",
            "is_member": is_member(user)}


@router.get("/admin/users")
def admin_list_users(db: Session = Depends(get_db), _admin: User = Depends(require_admin)):
    """管理员：用户列表（含会员状态），用于后台管理页。

    role=guest 是未登录客服的影子账号，只在客服工作台出现，不占用用户管理列表。
    """
    users = db.query(User).filter(User.role != "guest").order_by(User.id).all()
    return [_user_out(u) for u in users]


@router.post("/admin/users/{user_id}/toggle")
def admin_toggle_user(
    user_id: int,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """管理员：启用/禁用账号（只保护内置 admin，二级管理员可被禁用）"""
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(404, "用户不存在")
    _ensure_not_builtin_admin(user, "禁用或启用")
    user.is_active = not user.is_active
    db.commit()
    if not user.is_active:
        revoke_user_tokens(user.id)   # 禁用后立刻踢下线，不等 token 自然过期
    return {"id": user.id, "username": user.username, "is_active": user.is_active}


class ResetPasswordIn(BaseModel):
    # 留空 = 自动生成随机密码；明文只在本次响应里返回一次，不落库
    password: str = Field(default="", max_length=64)


class RoleIn(BaseModel):
    role: str = Field(pattern="^(admin|user)$")


@router.post("/admin/users/{user_id}/reset-password")
def admin_reset_password(
    user_id: int,
    body: Optional[ResetPasswordIn] = None,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """管理员：重置用户密码。

    bcrypt 不可逆 → 只能重置、不能查看原密码。新密码只在本次响应的
    password 字段里出现一次（库里仍是 bcrypt），关掉页面就看不到了。
    重置成功会踢掉该用户所有已登录会话。
    """
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(404, "用户不存在")
    _ensure_not_builtin_admin(user, "重置密码（内置 admin 请用服务器上的 tools/init_admin.py）")
    # 不能先 strip：否则「 abc12345」会被静默改成另一个密码，管理员和用户
    # 以为设置的是带空格的那串；下面统一按「全角/首尾空格」明确拒绝。
    pwd = (body.password or "") if body else ""
    if pwd:
        validate_new_password(pwd)
    else:
        # 自动生成：去掉易混淆的 l/i/o/0/1，10 位且保证字母+数字组合
        alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
        while True:
            pwd = "".join(secrets.choice(alphabet) for _ in range(PASSWORD_AUTO_LEN))
            if not is_weak_password(pwd):
                break
    user.password_hash = hash_password(pwd)
    db.commit()
    revoke_user_tokens(user.id)
    return {"id": user.id, "username": user.username, "password": pwd}


@router.post("/admin/users/{user_id}/role")
def admin_set_user_role(
    user_id: int,
    body: RoleIn,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """设置 / 取消管理员。

    - 所有 role=admin 的账号与内置 admin 拥有同样的后台权限；
    - 但只有内置 admin 账号（username == "admin"）能改别人的角色；
    - 内置 admin 自己的角色永远不允许改，避免把自己锁死。
    """
    if admin.username != "admin":
        raise HTTPException(403, "只有内置 admin 账号可以设置管理员")
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(404, "用户不存在")
    if user.username == "admin":
        raise HTTPException(400, "内置 admin 账号的角色不允许修改")
    if user.role == "guest":
        raise HTTPException(400, "访客账号不参与角色管理")
    if user.role == body.role:
        return {"id": user.id, "username": user.username,
                "role": user.role, "changed": False}
    user.role = body.role
    db.commit()
    if body.role != "admin":
        # 取消管理员后立刻踢下线，避免旧会话继续带着后台页面操作
        revoke_user_tokens(user.id)
    log_action(
        user_id=admin.id, username=admin.username, action_type="admin",
        action=("设为管理员" if body.role == "admin" else "取消管理员")
               + f"：{user.username}",
        method="POST", path=f"/api/auth/admin/users/{user.id}/role",
        status_code=200, ip=client_ip(request),
        ua=request.headers.get("user-agent", "")[:512], duration_ms=0,
    )
    return {"id": user.id, "username": user.username,
            "role": user.role, "changed": True}


@router.get("/check-username")
def check_username(username: str, request: Request, db: Session = Depends(get_db)):
    """检查用户名是否可用。

    注册页需要它，所以保持公开；但加 IP 限速 —— 这个接口只返回「存在/不存在」，
    不限速就是用户名枚举器。
    """
    if not hit(f"checkuser:ip:{client_ip(request)}", 30, 60):
        raise HTTPException(429, "查询过于频繁，请稍后再试")
    exists = db.query(User).filter(User.username == username).first() is not None
    return {"available": not exists, "username": username}


import random

def _mask_username(name: str) -> str:
    """滚动条只露首字，别把真实用户名整批送出去。"""
    s = (name or "").strip()
    return (s[0] + "***") if s else "***"


@router.get("/recharge-ticker")
def recharge_ticker(request: Request, db: Session = Depends(get_db)):
    """随机返回 30 条充值记录用于滚动条。

    这是登录页的装饰性数据，保持公开；但用户名必须脱敏 —— 原实现匿名返回
    30 条真实用户名 + 套餐 + 金额，多刷几轮就能收集用户和消费信息。
    """
    if not hit(f"ticker:ip:{client_ip(request)}", 60, 60):
        raise HTTPException(429, "请求过于频繁，请稍后再试")
    total = db.query(RechargeLog).count()
    if total == 0:
        return []
    # 随机取 30 条
    ids = [r[0] for r in db.query(RechargeLog.id).all()]
    sample = random.sample(ids, min(30, len(ids)))
    rows = db.query(RechargeLog).filter(RechargeLog.id.in_(sample)).order_by(RechargeLog.created_at.desc()).all()
    return [
        {
            "username": _mask_username(r.username),
            "plan": r.plan,
            "amount": float(r.amount),
            "time": r.created_at.strftime("%m-%d %H:%M") if r.created_at else "",
        }
        for r in rows
    ]


@router.get("/menus")
def get_menus(
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_current_user),
):
    """Get menus for current user based on role. Guest gets user menus."""
    from app.models.menu import Menu, role_menus
    role = user.role if user else "user"
    # Guest and non-member get basic menus
    if not user:
        role = "user"
    menus = db.query(Menu).join(role_menus).filter(
        role_menus.c.role == role,
        Menu.is_active == True
    ).order_by(Menu.sort_order).all()
    return [{"code": m.code, "name": m.name} for m in menus]
