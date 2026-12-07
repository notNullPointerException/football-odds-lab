# -*- coding: utf-8 -*-
"""邮箱验证码：找回密码 / 注册验证 / 更换邮箱。

安全约束：
- 只存 PBKDF2(salt, code) 摘要，不存明文验证码；
- Redis key 用邮箱的 sha256 + 用途，键里不出现明文邮箱；
- 10 分钟有效、最多错 5 次、60 秒重发冷却；
- 不同用途（reset/register/bind）的验证码和冷却互相隔离；
- Redis 不可用时用进程内存兜底（与图形验证码同一模式）。
"""
import base64
import hashlib
import hmac
import json
import re
import secrets
import threading
import time

from loguru import logger

from app.core.redis_client import get_redis
from app.services.mail_service import send_email

CODE_TTL_SECONDS = 600
MAX_ATTEMPTS = 5
RESEND_COOLDOWN_SECONDS = 60
PBKDF2_ROUNDS = 120_000

PURPOSE_RESET = "reset"
PURPOSE_REGISTER = "register"
PURPOSE_BIND = "bind"
_PURPOSES = {PURPOSE_RESET, PURPOSE_REGISTER, PURPOSE_BIND}

_CODE_RE = re.compile(r"^\d{6}$")


class CooldownError(Exception):
    """重发冷却中；remaining 是剩余秒数。"""

    def __init__(self, remaining: int):
        self.remaining = max(1, int(remaining))
        super().__init__(f"请 {self.remaining} 秒后再试")


def _check_purpose(purpose: str) -> str:
    if purpose not in _PURPOSES:
        raise ValueError(f"unknown email code purpose: {purpose}")
    return purpose


def _email_hash(email: str) -> str:
    return hashlib.sha256((email or "").strip().lower().encode("utf-8")).hexdigest()


def _code_key(eh: str, purpose: str = PURPOSE_RESET) -> str:
    return f"pwdreset:code:{_check_purpose(purpose)}:{eh}"


def _cooldown_key(eh: str, purpose: str = PURPOSE_RESET) -> str:
    return f"pwdreset:cd:{_check_purpose(purpose)}:{eh}"


def _mem_key(purpose: str, eh: str) -> str:
    return f"{_check_purpose(purpose)}:{eh}"


_mem_lock = threading.Lock()
_mem_codes: dict[str, dict] = {}
_mem_cooldown: dict[str, float] = {}


def _prune_mem(now: float | None = None) -> None:
    now = now or time.time()
    with _mem_lock:
        for k in [k for k, v in _mem_codes.items() if v.get("expires", 0) <= now]:
            _mem_codes.pop(k, None)
        for k in [k for k, exp in _mem_cooldown.items() if exp <= now]:
            _mem_cooldown.pop(k, None)


def _hash_code(code: str, salt: bytes) -> str:
    dk = hashlib.pbkdf2_hmac("sha256", code.encode("utf-8"), salt, PBKDF2_ROUNDS)
    return base64.b64encode(dk).decode()


def _new_record(code: str) -> dict:
    salt = secrets.token_bytes(16)
    return {
        "salt": base64.b64encode(salt).decode(),
        "hash": _hash_code(code, salt),
        "attempts": 0,
    }


def _record_ok(code: str, rec: dict) -> bool:
    try:
        salt = base64.b64decode(rec.get("salt") or "")
        expected = rec.get("hash") or ""
        return hmac.compare_digest(_hash_code(code, salt), expected)
    except Exception:
        return False


# ── 冷却 ─────────────────────────────────────────────────
def cooldown_remaining(email: str, purpose: str = PURPOSE_RESET) -> int:
    eh = _email_hash(email)
    purpose = _check_purpose(purpose)
    r = get_redis()
    if r:
        try:
            ttl = r.ttl(_cooldown_key(eh, purpose))
            if ttl and ttl > 0:
                return int(ttl)
        except Exception as e:
            logger.warning(f"[emailcode] 读取 Redis 冷却失败，改用内存兜底: {e}")
    _prune_mem()
    with _mem_lock:
        exp = _mem_cooldown.get(_mem_key(purpose, eh), 0)
    return max(0, int(exp - time.time()))


def _set_cooldown(eh: str, seconds: int, purpose: str) -> None:
    r = get_redis()
    if r:
        try:
            r.setex(_cooldown_key(eh, purpose), seconds, "1")
        except Exception as e:
            logger.warning(f"[emailcode] 写 Redis 冷却失败，改用内存兜底: {e}")
    # 内存始终存一份：Redis 重启/瞬时故障时不会立刻绕开冷却
    with _mem_lock:
        _mem_cooldown[_mem_key(purpose, eh)] = time.time() + seconds


# ── 验证码存取 ─────────────────────────────────────────────
def _save_code(eh: str, rec: dict, ttl: int, purpose: str) -> None:
    payload = json.dumps(rec, separators=(",", ":"))
    r = get_redis()
    if r:
        try:
            r.setex(_code_key(eh, purpose), ttl, payload)
        except Exception as e:
            logger.warning(f"[emailcode] 写 Redis 验证码失败，改用内存兜底: {e}")
    with _mem_lock:
        _mem_codes[_mem_key(purpose, eh)] = {**rec, "expires": time.time() + ttl}


def _delete_code(eh: str, purpose: str) -> None:
    r = get_redis()
    if r:
        try:
            r.delete(_code_key(eh, purpose))
        except Exception as e:
            logger.warning(f"[emailcode] 删除 Redis 验证码失败: {e}")
    with _mem_lock:
        _mem_codes.pop(_mem_key(purpose, eh), None)


def _delete_cooldown(eh: str, purpose: str) -> None:
    r = get_redis()
    if r:
        try:
            r.delete(_cooldown_key(eh, purpose))
        except Exception as e:
            logger.warning(f"[emailcode] 删除 Redis 冷却失败: {e}")
    with _mem_lock:
        _mem_cooldown.pop(_mem_key(purpose, eh), None)


def discard(email: str, purpose: str = PURPOSE_RESET) -> None:
    """作废验证码并清掉冷却（发信失败时让用户能立刻重试）。"""
    eh = _email_hash(email)
    purpose = _check_purpose(purpose)
    _delete_code(eh, purpose)
    _delete_cooldown(eh, purpose)


def _load_code(eh: str, purpose: str) -> tuple[dict | None, int]:
    """返回 (记录, 剩余秒数)。Redis 优先，内存兜底。"""
    redis_rec = None
    redis_ttl = 0
    r = get_redis()
    if r:
        try:
            raw = r.get(_code_key(eh, purpose))
            if raw:
                redis_rec = json.loads(raw)
                redis_ttl = int(r.ttl(_code_key(eh, purpose)) or 0)
        except Exception as e:
            logger.warning(f"[emailcode] 读取 Redis 验证码失败，改用内存兜底: {e}")
    _prune_mem()
    with _mem_lock:
        mem = _mem_codes.get(_mem_key(purpose, eh))
        mem = dict(mem) if mem else None
    if redis_rec and redis_ttl > 0:
        # attempts 取两边最大值：Redis 写入偶发失败时不能把已试次数重置
        redis_rec["attempts"] = max(
            int(redis_rec.get("attempts", 0)),
            int((mem or {}).get("attempts", 0)),
        )
        return redis_rec, redis_ttl
    if mem:
        ttl = max(1, int(mem.get("expires", 0) - time.time()))
        return {k: mem.get(k) for k in ("salt", "hash", "attempts")}, ttl
    return None, 0


def _update_attempts(eh: str, rec: dict, ttl: int, purpose: str) -> None:
    ttl = max(1, int(ttl))
    payload = json.dumps(rec, separators=(",", ":"))
    r = get_redis()
    if r:
        try:
            r.setex(_code_key(eh, purpose), ttl, payload)
        except Exception as e:
            logger.warning(f"[emailcode] 更新 Redis 尝试次数失败: {e}")
    with _mem_lock:
        _mem_codes[_mem_key(purpose, eh)] = {**rec, "expires": time.time() + ttl}


# ── 对外 ─────────────────────────────────────────────────
def request_code(email: str, purpose: str = PURPOSE_RESET) -> str:
    """生成 6 位验证码并保存；冷却中抛 CooldownError。"""
    purpose = _check_purpose(purpose)
    eh = _email_hash(email)
    remaining = cooldown_remaining(email, purpose)
    if remaining > 0:
        raise CooldownError(remaining)
    code = f"{secrets.randbelow(1_000_000):06d}"
    _save_code(eh, _new_record(code), CODE_TTL_SECONDS, purpose)
    _set_cooldown(eh, RESEND_COOLDOWN_SECONDS, purpose)
    return code


def verify_code(email: str, code: str | None, purpose: str = PURPOSE_RESET) -> bool:
    """校验验证码。错一次计一次，满 5 次作废；校验成功后单次使用即删除。"""
    purpose = _check_purpose(purpose)
    eh = _email_hash(email)
    code = (code or "").strip()
    rec, ttl = _load_code(eh, purpose)
    if not rec:
        return False
    ok = bool(_CODE_RE.match(code)) and _record_ok(code, rec)
    if ok:
        _delete_code(eh, purpose)
        return True
    rec["attempts"] = int(rec.get("attempts", 0)) + 1
    if rec["attempts"] >= MAX_ATTEMPTS:
        _delete_code(eh, purpose)
    else:
        _update_attempts(eh, rec, ttl, purpose)
    return False


# 邮件文案：中文在前、英文在后（同一封邮件双语）
_PURPOSE_COPY = {
    PURPOSE_REGISTER: {
        "subject": "AI Football 注册验证码 / Verification Code",
        "topic_zh": "注册验证码",
        "line_zh": "您正在注册 AI Football 账号，本次验证码为：",
        "line_en": "You are creating an AI Football account. Your verification code is:",
        "ignore_zh": "如非本人操作，请忽略本邮件，您的账号不会被创建。",
        "ignore_en": "If you did not request this, please ignore this email. No account will be created.",
    },
    PURPOSE_RESET: {
        "subject": "AI Football 密码重置验证码 / Password Reset Code",
        "topic_zh": "密码重置验证码",
        "line_zh": "您正在找回 AI Football 账号密码，本次验证码为：",
        "line_en": "You are resetting the password for your AI Football account. Your verification code is:",
        "ignore_zh": "如非本人操作，请忽略本邮件，您的密码不会被修改。",
        "ignore_en": "If you did not request this, please ignore this email. Your password will not be changed.",
    },
    PURPOSE_BIND: {
        "subject": "AI Football 邮箱变更验证码 / Email Change Code",
        "topic_zh": "邮箱变更验证码",
        "line_zh": "您正在为 AI Football 账号绑定或更换找回邮箱，本次验证码为：",
        "line_en": "You are adding or changing the recovery email for your AI Football account. Your verification code is:",
        "ignore_zh": "如非本人操作，请忽略本邮件，您的邮箱不会被修改。",
        "ignore_en": "If you did not request this, please ignore this email. Your email will not be changed.",
    },
}


def _text_body(copy: dict, code: str, minutes: int) -> str:
    return (
        "AI Football 邮箱验证\n\n"
        "您好，\n"
        f"{copy['line_zh']}\n\n"
        f"    {code}\n\n"
        f"· 验证码 {minutes} 分钟内有效，最多可尝试 {MAX_ATTEMPTS} 次。\n"
        "· 请勿将验证码告知任何人；AI Football 工作人员不会向您索要验证码。\n"
        f"· {copy['ignore_zh']}\n\n"
        "AI Football\n"
        "官方网站：https://zq168ai.com\n"
        "客服邮箱：contact@zq168ai.com\n"
        "本邮件由系统自动发送，请勿直接回复。\n\n"
        "----------------------------------------\n\n"
        "AI Football Email Verification\n\n"
        "Hello,\n"
        f"{copy['line_en']}\n\n"
        f"    {code}\n\n"
        f"· This code is valid for {minutes} minutes and can be tried up to {MAX_ATTEMPTS} times.\n"
        "· Never share this code. AI Football staff will never ask you for it.\n"
        f"· {copy['ignore_en']}\n\n"
        "AI Football\n"
        "Website: https://zq168ai.com\n"
        "Support: contact@zq168ai.com\n"
        "This message was sent automatically. Please do not reply.\n"
    )


def _html_body(copy: dict, code: str, minutes: int) -> str:
    return f"""\
<div style="margin:0;padding:32px 12px;background:#f4f6f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',Arial,sans-serif;">
  <div style="max-width:520px;margin:0 auto;background:#ffffff;border:1px solid #e6e9ef;border-radius:12px;overflow:hidden;">
    <div style="padding:26px 32px 18px;border-bottom:1px solid #eef1f5;">
      <div style="font-size:20px;font-weight:700;color:#111827;">AI Football</div>
      <div style="margin-top:4px;font-size:12px;color:#6b7280;">{copy['topic_zh']} · Account Security</div>
    </div>
    <div style="padding:28px 32px;">
      <p style="margin:0 0 12px;font-size:15px;line-height:1.7;color:#111827;">您好，</p>
      <p style="margin:0 0 18px;font-size:15px;line-height:1.7;color:#111827;">{copy['line_zh']}</p>
      <div style="margin:0 0 20px;padding:16px 20px;background:#f3f7ff;border:1px solid #dbe7ff;border-radius:8px;text-align:center;font-size:30px;font-weight:700;letter-spacing:8px;color:#1d4ed8;font-family:Consolas,'Courier New',monospace;">{code}</div>
      <ul style="margin:0;padding-left:18px;font-size:13px;line-height:1.9;color:#4b5563;">
        <li>验证码 {minutes} 分钟内有效，最多可尝试 {MAX_ATTEMPTS} 次。</li>
        <li>请勿将验证码告知任何人；AI Football 工作人员不会向您索要验证码。</li>
        <li>{copy['ignore_zh']}</li>
      </ul>
      <hr style="border:none;border-top:1px solid #eef1f5;margin:24px 0;">
      <p style="margin:0 0 8px;font-size:13px;line-height:1.7;color:#111827;">Hello,</p>
      <p style="margin:0 0 12px;font-size:13px;line-height:1.7;color:#111827;">{copy['line_en']}</p>
      <ul style="margin:0;padding-left:18px;font-size:12px;line-height:1.9;color:#6b7280;">
        <li>This code is valid for {minutes} minutes and can be tried up to {MAX_ATTEMPTS} times.</li>
        <li>Never share this code. AI Football staff will never ask you for it.</li>
        <li>{copy['ignore_en']}</li>
      </ul>
    </div>
    <div style="padding:18px 32px 22px;background:#fafbfc;border-top:1px solid #eef1f5;font-size:11px;line-height:1.8;color:#9ca3af;">
      AI Football · <a href="https://zq168ai.com" style="color:#6b7280;text-decoration:none;">zq168ai.com</a> · 客服 / Support: <a href="mailto:contact@zq168ai.com" style="color:#6b7280;text-decoration:none;">contact@zq168ai.com</a><br>
      本邮件由系统自动发送，请勿直接回复。 / This message was sent automatically. Please do not reply.
    </div>
  </div>
</div>
"""


def _subject_text_html(purpose: str, code: str) -> tuple[str, str, str]:
    copy = _PURPOSE_COPY[_check_purpose(purpose)]
    minutes = CODE_TTL_SECONDS // 60
    return copy["subject"], _text_body(copy, code, minutes), _html_body(copy, code, minutes)


def send_verification_code(email: str, purpose: str) -> str:
    """生成验证码并发送邮件；发信失败时作废验证码和冷却，方便立刻重试。"""
    purpose = _check_purpose(purpose)
    email = (email or "").strip().lower()
    code = request_code(email, purpose)
    subject, text, html = _subject_text_html(purpose, code)
    try:
        send_email(email, subject, text, html=html)
    except Exception:
        discard(email, purpose)
        raise
    return code


def send_reset_code(email: str) -> str:
    return send_verification_code(email, PURPOSE_RESET)
