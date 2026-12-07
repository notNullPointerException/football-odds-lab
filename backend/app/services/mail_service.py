# -*- coding: utf-8 -*-
"""邮件发送：目前只用于「邮箱找回密码」验证码。

两种后端：
  console —— 本地开发，验证码直接打到 uvicorn 日志（线上禁止）
  resend  —— Resend REST API（https://resend.com），只依赖已有的 httpx

约束：
- 收件人地址在日志里只出现脱敏形式，不落完整邮箱；
- 全局每日发信上限，防止找回接口被刷爆邮件额度；
- 线上（APP_ENV=master）如果还是 console，直接拒绝发送，
  绝不能把验证码写进线上日志。
"""
import re
import threading
from datetime import datetime

import httpx
from loguru import logger

from app.core.config import settings
from app.core.redis_client import get_redis

RESEND_URL = "https://api.resend.com/emails"

# 本地部分允许的字符（RFC 5322 的常见安全子集）
_LOCAL_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]+$")
_DOMAIN_LABEL_RE = re.compile(r"^[A-Za-z0-9-]+$")


class MailError(Exception):
    """发信失败（配置缺失 / 上游拒绝 / 网络错误）。"""


class MailQuotaExceeded(MailError):
    """当天发信额度用完。"""


def normalize_email(raw: str | None) -> str:
    """去首尾空白、统一小写；不做其它改写。"""
    return (raw or "").strip().lower()


def is_valid_email(email: str | None) -> bool:
    """基本 RFC 形式校验，不依赖 email-validator。

    MySQL users.email 是 utf8mb4_unicode_ci（大小写不敏感），写入前必须
    已经 normalize_email 过；这里也兼容直接传大写。
    """
    email = normalize_email(email)
    if not email or len(email) > 254 or email.count("@") != 1:
        return False
    local, domain = email.rsplit("@", 1)
    if not local or len(local) > 64:
        return False
    if local.startswith(".") or local.endswith(".") or ".." in local:
        return False
    if not _LOCAL_RE.match(local):
        return False
    if not domain or len(domain) > 253 or ".." in domain:
        return False
    labels = domain.split(".")
    if len(labels) < 2:
        return False
    for label in labels:
        if not label or len(label) > 63:
            return False
        if label.startswith("-") or label.endswith("-"):
            return False
        if not _DOMAIN_LABEL_RE.match(label):
            return False
    tld = labels[-1]
    return len(tld) >= 2 and tld.isalpha()


def mask_email(email: str | None) -> str:
    """a***@example.com —— 接口和日志里只出这个形式。"""
    email = normalize_email(email)
    if "@" not in email:
        return "***"
    local, domain = email.rsplit("@", 1)
    shown = local[0] + "***" if len(local) > 1 else "***"
    return f"{shown}@{domain}"


# ── 每日发信额度 ─────────────────────────────────────────
_quota_lock = threading.Lock()
_quota_mem = {"day": "", "count": 0}


def _quota_key(day: str) -> str:
    return f"mail:sent:{day}"


def _today() -> str:
    return datetime.now().strftime("%Y%m%d")


def _quota_used() -> int:
    day = _today()
    r = get_redis()
    if r:
        try:
            return int(r.get(_quota_key(day)) or 0)
        except Exception as e:
            logger.warning(f"[mail] 读取每日额度失败，改用内存计数: {e}")
    with _quota_lock:
        if _quota_mem["day"] != day:
            return 0
        return _quota_mem["count"]


def _quota_incr() -> None:
    day = _today()
    r = get_redis()
    if r:
        try:
            n = r.incr(_quota_key(day))
            if n == 1:
                r.expire(_quota_key(day), 86400)
            return
        except Exception as e:
            logger.warning(f"[mail] 写每日额度失败，改用内存计数: {e}")
    with _quota_lock:
        if _quota_mem["day"] != day:
            _quota_mem["day"] = day
            _quota_mem["count"] = 0
        _quota_mem["count"] += 1


def _send_console(to: str, subject: str, text: str) -> None:
    if settings.app_env == "master":
        # 线上绝不能把验证码写进日志
        raise MailError("线上环境未配置邮件服务（MAIL_BACKEND=console），已拒绝发信")
    logger.info(
        "[mail][console] to={} subject={}\n{}",
        mask_email(to), subject, text,
    )


def _send_resend(to: str, subject: str, text: str, html: str | None) -> None:
    if not settings.resend_api_key:
        raise MailError("RESEND_API_KEY 未配置")
    limit = max(1, int(settings.mail_daily_limit or 100))
    if _quota_used() >= limit:
        raise MailQuotaExceeded(f"今日发信已达上限 {limit}")

    payload = {
        "from": settings.mail_from,
        "to": [to],
        "subject": subject,
        "text": text,
    }
    if settings.mail_reply_to:
        payload["reply_to"] = settings.mail_reply_to
    if html:
        payload["html"] = html

    try:
        # trust_env=False：本机系统代理经常指向死端口，httpx 会读、curl 不读。
        # 与体彩/DeepSeek 的请求保持一致，别让代理把发信拖死。
        with httpx.Client(trust_env=False, timeout=10.0) as client:
            resp = client.post(
                RESEND_URL,
                headers={
                    "Authorization": f"Bearer {settings.resend_api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
    except Exception as e:
        logger.warning(f"[mail] Resend 请求异常 to={mask_email(to)}: {e}")
        raise MailError("邮件服务暂时不可用") from e

    if resp.status_code >= 300:
        # 响应体不含验证码，可以记；限制长度防上游返回大段 HTML
        logger.warning(
            "[mail] Resend 发送失败 to={} status={} body={}",
            mask_email(to), resp.status_code, (resp.text or "")[:500],
        )
        raise MailError(f"邮件发送失败（HTTP {resp.status_code}）")

    _quota_incr()
    try:
        mail_id = resp.json().get("id", "")
    except Exception:
        mail_id = ""
    logger.info(f"[mail] 已发送 to={mask_email(to)} id={mail_id}")


def send_email(to: str, subject: str, text: str, html: str | None = None) -> None:
    """发送一封纯文本邮件；失败抛 MailError。"""
    to = normalize_email(to)
    if not is_valid_email(to):
        raise MailError("收件人邮箱格式不正确")
    backend = (settings.mail_backend or "console").strip().lower()
    if backend == "console":
        _send_console(to, subject, text)
    elif backend == "resend":
        _send_resend(to, subject, text, html)
    else:
        raise MailError(f"未知的邮件后端：{backend}")
