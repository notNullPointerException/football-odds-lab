"""客服会话接口"""
import hashlib
import secrets
import uuid
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from loguru import logger
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.api.auth import require_login, require_admin, is_member, hash_password
from app.core.presence import online_user_ids
from app.core.rate_limit import client_ip, hit
from app.core.redis_client import get_redis
from app.db.session import get_db
from app.models.user import User
from app.models.cs_session import CsSession, CsMessage
from app.models.cs_rating import CsRating
from app.models.cs_guest import CsGuest

router = APIRouter()

# 会员主动结束会话时写入的系统提示（sender=system）。
# 老数据里这条是 sender=bot；判断「待回复」时两种都按会话事件处理。
CLOSE_NOTICE = "本次会话已结束，感谢您的咨询。"

# 用户点开聊天框时，系统以「提示」身份自动发一条欢迎语。
# 只在这一下点击时触发：登录、刷新首页都不会建会话，更不会给用户推消息。
# 节流：同一个用户 10 分钟内最多发一条，反复开关聊天窗不会连着轰炸。
WELCOME = "您好，请直接留言，客服看到后会尽快回复。"
GREET_INTERVAL = timedelta(minutes=10)

# 3 分钟只在前端关窗（停止轮询、省资源），服务端会话保持进行中：
# 用户再打开会接回同一段会话，历史不会因为关窗而断掉。
# 服务端只在长时间没人用后归档；归档不删除消息，待回复标记也继续保留。
CS_ARCHIVE_HOURS = 24

# 聊天框上方的快捷问题：只有用户主动点才给对应提示，不接普通消息的自动回复。
FAQ_ANSWERS = {
    "open": "【会员开通】登录后进入「个人中心」，选择套餐并扫码支付；支付后在这里留言或联系管理员，管理员核对到账后会为你开通。",
    "price": "【价格】周卡 ¥188 / 月卡 ¥588 / 季卡 ¥1488 / 年卡 ¥4888。可在「个人中心」选择套餐扫码支付。",
    "pay": "【支付方式】目前支持支付宝和微信扫码支付（个人中心 → 选择套餐 → 扫码）。支付后请在这里留言，管理员核对到账后会为你开通。",
    "how": "【使用方法】首页可在「竞彩」和「胜负14场」之间切换；点场次查看分析，胜负14场可点「跑14场预测」。预测功能需要会员。",
    "qq": "【联系QQ】3340427397，添加好友时请备注来意。",
}


def _archive_idle_sessions(db: Session, user_id: Optional[int] = None) -> None:
    """把长时间没有新消息的进行中会话归档（closed）。

    归档只影响联系人的「进行中」状态，不删消息、也不清待回复：
    如果最后一条仍是用户留言，列表会继续红点提醒，直到客服回复或手动删除。
    """
    cutoff = datetime.utcnow() - timedelta(hours=CS_ARCHIVE_HOURS)
    q = db.query(CsSession).filter(
        CsSession.status == "open",
        or_(CsSession.updated_at == None, CsSession.updated_at < cutoff),  # noqa: E711
    )
    if user_id is not None:
        q = q.filter(CsSession.user_id == user_id)
    q.update({CsSession.status: "closed"}, synchronize_session=False)
    # 即使这次一条都没归档也要提交：UPDATE 的扫描会留下间隙锁，
    # 不释放的话，并发打开聊天框时后面的建会话插入会和这些锁互相等待（1213 死锁）。
    db.commit()


def _new_session(db: Session, user: User) -> CsSession:
    # 这里只建空会话，不直接 commit：调用方还握着用户行锁，
    # 会话和后续内容（欢迎语/用户第一条消息）要一起提交，锁才放得干净。
    # 未登录客服统一显示「游客」（影子 User.username 仍唯一，只在库里做映射）。
    display_name = "游客" if user.role == "guest" else user.username
    sess = CsSession(user_id=user.id, username=display_name)
    db.add(sess)
    db.flush()   # 先拿到 id
    db.refresh(sess)
    return sess


def _ensure_open_session(db: Session, user: User) -> CsSession:
    """返回该用户进行中的会话；没有才新建。

    先锁用户行，把同一用户的「查-建」串行化：否则同时打开客服窗
    （或并发发消息）会一次建出多个 open 会话，联系人和未读数都会重复计。
    """
    db.query(User.id).filter(User.id == user.id).with_for_update().first()
    # 这里必须是锁定读：等了用户行锁之后，普通 SELECT 可能仍用事务开始时的
    # 快照，看不到前一个请求刚提交的会话，于是一次并发点开会建出多段会话。
    sess = (db.query(CsSession)
            .filter(CsSession.user_id == user.id, CsSession.status == "open")
            .order_by(CsSession.updated_at.desc(), CsSession.id.desc())
            .with_for_update()
            .first())
    return sess or _new_session(db, user)


class MsgIn(BaseModel):
    content: str = Field(min_length=1, max_length=2000)
    session_id: Optional[int] = None


class CloseIn(BaseModel):
    session_id: Optional[int] = None


class RatingIn(BaseModel):
    session_id: int
    rating: int = Field(ge=1, le=5)
    comment: str = Field(default="", max_length=500)


class FaqIn(BaseModel):
    key: str
    session_id: Optional[int] = None


class GuestMsgIn(BaseModel):
    content: str = Field(min_length=1, max_length=2000)
    session_id: Optional[int] = None


def _greet_token(db: Session, user_id: int, now: datetime) -> Optional[str]:
    """欢迎语节流：同一个用户 10 分钟内最多发一条。

    返回 None = 这次不发；返回字符串 = 可以发（非空字符串是抢到的节流令牌，
    Redis 不可用时返回空串）。先看库里最近一条欢迎语（持久，重启后也算数），
    再用 Redis 的 NX 键抢一次：并发点开聊天框时只有第一个请求能发。
    """
    last = (db.query(func.max(CsMessage.created_at))
            .join(CsSession, CsMessage.session_id == CsSession.id)
            .filter(CsSession.user_id == user_id,
                    CsMessage.sender == "bot",
                    CsMessage.content == WELCOME)
            .scalar())
    if last is not None and now - last < GREET_INTERVAL:
        return None
    r = get_redis()
    if r:
        try:
            token = uuid.uuid4().hex
            if r.set(f"cs:greet:{user_id}", token, nx=True,
                     ex=int(GREET_INTERVAL.total_seconds())):
                return token
            return None
        except Exception as e:
            logger.warning(f"客服欢迎语节流键写入失败: {e}")
    return ""   # Redis 不可用：退化成只靠库里的时间判断


def _release_greet_token(user_id: int, token: Optional[str]) -> None:
    """事务失败时把这次抢到的节流键还回去（只删自己写的那个值）。"""
    if not token:
        return
    r = get_redis()
    if not r:
        return
    try:
        key = f"cs:greet:{user_id}"
        if r.get(key) == token:
            r.delete(key)
    except Exception as e:
        logger.warning(f"客服欢迎语节流键回滚失败: {e}")


def _open_session(db: Session, user: User) -> dict:
    _archive_idle_sessions(db, user.id)
    sess = _ensure_open_session(db, user)
    now = datetime.utcnow()
    # 节流按「这个用户最后一条欢迎语」算，而不是看当前会话：
    # 老会话可能已有聊天记录但没有欢迎语，用户进入时同样要打招呼。
    token = _greet_token(db, user.id, now)
    try:
        if token is not None:
            db.add(CsMessage(session_id=sess.id, sender="bot", content=WELCOME))
            sess.updated_at = now
        # 走到这里可能仍握着用户行锁，显式提交释放；欢迎语随这次提交落库
        db.commit()
    except Exception:
        _release_greet_token(user.id, token)
        raise
    return {"session_id": sess.id, "username": sess.username, "status": sess.status}


def _is_lock_conflict(exc: OperationalError) -> bool:
    code = getattr(getattr(exc, "orig", None), "args", (None,))[0]
    return code in (1205, 1213)   # 锁等待超时 / 死锁


def _open_session_with_retry(db: Session, user: User) -> dict:
    """不同用户同时点开时，建会话的锁定读偶尔会撞上别人的插入（1213）。

    整段重试即可；同一次请求失败后事务已回滚，不会留下半截数据。
    """
    for attempt in range(3):
        try:
            return _open_session(db, user)
        except OperationalError as e:
            db.rollback()
            if _is_lock_conflict(e) and attempt < 2:
                logger.warning(f"客服会话并发锁冲突，重试第 {attempt + 1} 次")
                continue
            raise
    raise RuntimeError("unreachable")


# ── 未登录访客客服 ──────────────────────────────────────
# 访客在浏览器生成随机 token（localStorage），服务端只存 SHA-256，并映射到
# 一个 role=guest 的影子用户。这样现有会话、管理端联系人/回复/删除逻辑都能
# 原样复用；影子用户不能登录，也不能拿 Bearer token 调普通用户接口。

_GUEST_TOKEN_HEX = set("0123456789abcdef")
_GUEST_PASSWORD_HASH: Optional[str] = None


def _guest_token_hash(token: Optional[str]) -> str:
    token = (token or "").strip().lower()
    if not (32 <= len(token) <= 128) or any(c not in _GUEST_TOKEN_HEX for c in token):
        raise HTTPException(401, "访客标识无效，请刷新页面后重试")
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _guest_password_hash() -> str:
    """所有影子访客共用一个随机 bcrypt 摘要。

    访客本来就没有密码（登录/鉴权都会拒绝 role=guest），没必要每个访客花
    200ms 跑一次 bcrypt。摘要只在进程内生成一次，原文不落盘。
    """
    global _GUEST_PASSWORD_HASH
    if _GUEST_PASSWORD_HASH is None:
        _GUEST_PASSWORD_HASH = hash_password(secrets.token_urlsafe(32))
    return _GUEST_PASSWORD_HASH


def _new_guest_user(db: Session) -> User:
    for _ in range(5):
        username = "游客-" + secrets.token_hex(3).upper()
        if not db.query(User.id).filter(User.username == username).first():
            user = User(username=username, password_hash=_guest_password_hash(),
                        role="guest", is_active=True)
            db.add(user)
            db.flush()   # 先拿到 id；随后的 cs_guests 映射一起提交
            return user
    raise HTTPException(503, "客服暂时无法建立会话，请稍后重试")


def _resolve_guest(db: Session, token: Optional[str], request: Optional[Request] = None,
                   create: bool = False) -> Optional[User]:
    token_hash = _guest_token_hash(token)
    row = db.query(CsGuest).filter(CsGuest.token_hash == token_hash).first()
    if row:
        user = db.query(User).filter(User.id == row.user_id).first()
        if user and user.is_active and user.role == "guest":
            return user
        # 影子用户被清掉/禁用：删除孤儿映射，下面按需重建
        db.delete(row)
        db.commit()
    if not create:
        return None
    if request is not None:
        # 访客创建接口不需要登录，限制每 IP 每天最多建多少个临时身份，防刷表
        if not hit(f"cs-guest-new:{client_ip(request)}", 50, 86400):
            raise HTTPException(
                429, "今天的临时客服会话已达上限，请明天再试；如急需处理，请发邮件联系客服")
    user = _new_guest_user(db)
    try:
        db.add(CsGuest(token_hash=token_hash, user_id=user.id))
        db.commit()
        return user
    except IntegrityError:
        # 同一 token 并发首次打开：另一个请求已经建好，回滚后接回它的影子用户
        db.rollback()
        row = db.query(CsGuest).filter(CsGuest.token_hash == token_hash).first()
        if row:
            user = db.query(User).filter(User.id == row.user_id).first()
            if user and user.is_active and user.role == "guest":
                return user
        raise


@router.post("/cs/session")
def get_or_create_session(user: User = Depends(require_login), db: Session = Depends(get_db)):
    """获取或创建当前用户的客服会话；关窗不换会话，长时间没消息才归档。

    用户点开聊天框时自动发一条欢迎语；同一用户 10 分钟内最多一条
    （会话断开后重新进入会再发，但只要没超过 10 分钟就不会重复）。
    """
    return _open_session_with_retry(db, user)


# ── 访客客服端点（无需登录） ────────────────────────────

@router.post("/cs/guest/session")
def guest_session(request: Request,
                  x_cs_guest: Optional[str] = Header(None),
                  db: Session = Depends(get_db)):
    """未登录访客打开客服窗：创建/接回一段访客会话。"""
    if not hit(f"cs-guest-session:{client_ip(request)}", 30, 600):
        raise HTTPException(429, "操作太频繁，请稍后再试")
    user = _resolve_guest(db, x_cs_guest, request=request, create=True)
    return _open_session_with_retry(db, user)


@router.get("/cs/guest/history")
def guest_history(request: Request, after_id: int = 0,
                  x_cs_guest: Optional[str] = Header(None),
                  db: Session = Depends(get_db)):
    """访客轮询自己的消息（跨多次会话合并）。没有身份时返回空列表。"""
    if not hit(f"cs-guest-read:{client_ip(request)}", 600, 60):
        raise HTTPException(429, "操作太频繁，请稍后再试")
    user = _resolve_guest(db, x_cs_guest, create=False)
    if not user:
        return []
    return _history_rows(db, user.id, after_id)


@router.get("/cs/guest/unread")
def guest_unread(request: Request, after: int = 0,
                 x_cs_guest: Optional[str] = Header(None),
                 db: Session = Depends(get_db)):
    """访客关着客服窗时轮询：客服又回复了几条。"""
    if not hit(f"cs-guest-read:{client_ip(request)}", 600, 60):
        raise HTTPException(429, "操作太频繁，请稍后再试")
    user = _resolve_guest(db, x_cs_guest, create=False)
    if not user:
        return {"count": 0}
    n = db.query(func.count(CsMessage.id)).join(
        CsSession, CsSession.id == CsMessage.session_id
    ).filter(
        CsSession.user_id == user.id,
        CsMessage.sender == "admin",
        CsMessage.id > after,
    ).scalar() or 0
    return {"count": n}


@router.get("/cs/guest/service-status")
def guest_service_status(db: Session = Depends(get_db)):
    """访客端看客服是否在线（只暴露在线状态，不暴露账号信息）。"""
    admin_ids = [row[0] for row in db.query(User.id).filter(
        User.role == "admin", User.is_active == True).all()]
    online = online_user_ids(admin_ids)
    return {"online": bool(online), "count": len(online)}


@router.post("/cs/guest/message")
def guest_message(body: GuestMsgIn, request: Request,
                  x_cs_guest: Optional[str] = Header(None),
                  db: Session = Depends(get_db)):
    """访客发消息；无需登录，凭浏览器里的随机 token 认领自己的会话。"""
    token_hash = _guest_token_hash(x_cs_guest)
    ip = client_ip(request)
    if not hit(f"cs-guest-msg-ip:{ip}", 120, 600):
        raise HTTPException(429, "消息发送太频繁，请稍后再试；如持续失败，请联系客服")
    if not hit(f"cs-guest-msg:{token_hash[:16]}", 40, 600):
        raise HTTPException(429, "消息发送太频繁，请稍后再试")
    content = (body.content or "").strip()
    if not content:
        raise HTTPException(400, "请输入要发送的内容")
    user = _resolve_guest(db, x_cs_guest, request=request, create=True)
    sess = None  # 先按前端传来的会话找；换新会话时下面统一走 _ensure_open_session
    if body.session_id:
        sess = db.query(CsSession).filter(
            CsSession.id == body.session_id,
            CsSession.user_id == user.id,
        ).first()
        if not sess:
            raise HTTPException(404, "客服会话不存在，请刷新页面后重试")
        idle_archived = (sess.status == "open" and sess.updated_at
                         and datetime.utcnow() - sess.updated_at
                         > timedelta(hours=CS_ARCHIVE_HOURS))
        if sess.status != "open" or idle_archived:
            # 已结束/超时归档：关掉旧会话，按现有逻辑接回或新开一段
            sess.status = "closed"
            db.commit()
            sess = None
    if sess is None:
        _archive_idle_sessions(db, user.id)
        sess = _ensure_open_session(db, user)
    msg = CsMessage(session_id=sess.id, sender="user", content=content)
    db.add(msg)
    sess.updated_at = datetime.utcnow()
    db.commit()
    return {"ok": True, "message_id": msg.id, "session_id": sess.id,
            "status": sess.status}


@router.get("/cs/messages")
def list_messages(session_id: int, user: User = Depends(require_login), db: Session = Depends(get_db)):
    """获取会话消息"""
    sess = db.query(CsSession).filter(CsSession.id == session_id).first()
    if not sess:
        raise HTTPException(404, "会话不存在")
    if user.role != "admin" and sess.user_id != user.id:
        raise HTTPException(403, "无权查看")
    msgs = db.query(CsMessage).filter(CsMessage.session_id == session_id).order_by(CsMessage.created_at).all()
    return [{"id": m.id, "sender": m.sender, "content": m.content, "created_at": m.created_at.isoformat()} for m in msgs]


@router.post("/cs/message")
def send_message(body: MsgIn, user: User = Depends(require_login), db: Session = Depends(get_db)):
    """发送消息；用户端会话被主动结束或长时间归档后，再发会换新会话。"""
    sender = "admin" if user.role == "admin" else "user"
    if body.session_id:
        sess = db.query(CsSession).filter(CsSession.id == body.session_id).first()
        if not sess:
            # 管理员删除了这段记录：会员那边不用报错，直接开一个新会话接着聊
            if sender == "admin":
                raise HTTPException(404, "会话不存在")
            sess = _ensure_open_session(db, user)
        if user.role != "admin" and sess.user_id != user.id:
            raise HTTPException(403, "无权发送")
        if sender == "admin" and sess.status != "open":
            # 客服主动联系：该用户若已有进行中的新会话，就发到新会话；
            # 否则重新激活这段历史会话，用户下次打开就能看到。
            # 必须和 _ensure_open_session 用同一把用户行锁：用户在客服点发送的
            # 同一瞬间打开客服窗，若这里不锁，两边会各自建/开一个 open 会话。
            db.query(User.id).filter(User.id == sess.user_id).with_for_update().first()
            db.refresh(sess)
            if sess.status != "open":
                alt = db.query(CsSession).filter(
                    CsSession.user_id == sess.user_id,
                    CsSession.status == "open",
                    CsSession.id != sess.id,
                ).order_by(CsSession.updated_at.desc(), CsSession.id.desc()).first()
                if alt:
                    sess = alt
                else:
                    sess.status = "open"
                    sess.updated_at = datetime.utcnow()
                    # 不单独 commit：和消息一起提交，同时释放用户行锁

        idle_archived = (sender == "user" and sess.status == "open" and sess.updated_at
                         and datetime.utcnow() - sess.updated_at
                         > timedelta(hours=CS_ARCHIVE_HOURS))
        if sender == "user" and (sess.status != "open" or idle_archived):
            # 已主动结束/长时间归档：旧会话关闭，接回其他进行中的会话或新开一段。
            # 单纯关窗不再换会话（前端 3 分钟只是停止轮询），下次打开接回原会话。
            sess.status = "closed"
            db.commit()
            sess = _ensure_open_session(db, user)
    else:
        _archive_idle_sessions(db, user.id)
        sess = _ensure_open_session(db, user)
    msg = CsMessage(session_id=sess.id, sender=sender, content=body.content)
    db.add(msg)
    sess.updated_at = datetime.utcnow()
    db.commit()
    return {"ok": True, "message_id": msg.id, "session_id": sess.id,
            "status": sess.status}


@router.post("/cs/faq")
def send_faq(body: FaqIn, user: User = Depends(require_login), db: Session = Depends(get_db)):
    """用户点快捷问题时，把对应提示作为「提示」消息写进会话（不做通用自动回复）。"""
    answer = FAQ_ANSWERS.get(body.key)
    if not answer:
        raise HTTPException(400, "未知问题")
    if body.session_id:
        sess = db.query(CsSession).filter(CsSession.id == body.session_id).first()
        if not sess:
            raise HTTPException(404, "会话不存在")
        if user.role != "admin" and sess.user_id != user.id:
            raise HTTPException(403, "无权操作")
        idle_archived = (sess.status == "open" and sess.updated_at
                         and datetime.utcnow() - sess.updated_at
                         > timedelta(hours=CS_ARCHIVE_HOURS))
        if sess.status != "open" or idle_archived:
            sess.status = "closed"
            db.commit()
            sess = _ensure_open_session(db, user)
    else:
        _archive_idle_sessions(db, user.id)
        sess = _ensure_open_session(db, user)
    db.add(CsMessage(session_id=sess.id, sender="bot", content=answer))
    sess.updated_at = datetime.utcnow()
    db.commit()
    return {"ok": True, "session_id": sess.id, "answer": answer}


@router.post("/cs/close")
def close_session(body: CloseIn, user: User = Depends(require_login), db: Session = Depends(get_db)):
    """会员主动结束会话；结束后可以评价客服。"""
    if body.session_id:
        sess = db.query(CsSession).filter(CsSession.id == body.session_id).first()
        if not sess:
            raise HTTPException(404, "会话不存在")
        if user.role != "admin" and sess.user_id != user.id:
            raise HTTPException(403, "无权操作")
    else:
        sess = db.query(CsSession).filter(
            CsSession.user_id == user.id,
            CsSession.status == "open",
        ).order_by(CsSession.created_at.desc()).first()
        if not sess:
            return {"ok": True, "session_id": None}
    if sess.status != "closed":
        sess.status = "closed"
        sess.updated_at = datetime.utcnow()
        # 用 system 而不是 bot：bot 是快捷问题提示，不该把「待回复」顶掉；
        # system 表示会话事件，显式结束后管理端就不再亮红点。
        db.add(CsMessage(session_id=sess.id, sender="system",
                         content=CLOSE_NOTICE))
        db.commit()
    return {"ok": True, "session_id": sess.id}


@router.post("/cs/rating")
def submit_rating(body: RatingIn, user: User = Depends(require_login),
                  db: Session = Depends(get_db)):
    """会员给本次客服服务打分（1~5 星，可附选填评价）。"""
    sess = db.query(CsSession).filter(CsSession.id == body.session_id).first()
    if not sess:
        raise HTTPException(404, "会话不存在")
    if sess.user_id != user.id:
        raise HTTPException(403, "无权评价")
    if sess.status != "closed":
        raise HTTPException(400, "请先结束会话再评价")
    rating = db.query(CsRating).filter(CsRating.session_id == sess.id).first()
    if rating:
        rating.rating = body.rating
        rating.comment = body.comment
        rating.created_at = datetime.utcnow()
    else:
        db.add(CsRating(session_id=sess.id, user_id=user.id,
                        username=user.username, rating=body.rating,
                        comment=body.comment))
    db.commit()
    return {"ok": True, "session_id": sess.id, "rating": body.rating}


@router.get("/cs/ratings")
def list_ratings(user: User = Depends(require_admin), db: Session = Depends(get_db)):
    """管理员查看最近的客服评价。"""
    rows = db.query(CsRating).order_by(CsRating.id.desc()).limit(100).all()
    return [{
        "id": r.id,
        "session_id": r.session_id,
        "username": r.username,
        "rating": r.rating,
        "comment": r.comment or "",
        "created_at": r.created_at.isoformat(),
    } for r in rows]


@router.get("/cs/ratings/unread")
def ratings_unread(after_id: int = 0, user: User = Depends(require_admin),
                   db: Session = Depends(get_db)):
    """评价角标：id > after_id 的评价条数。点了「评价」以后前端才推进 after_id。"""
    count, max_id = (
        db.query(func.count(CsRating.id), func.max(CsRating.id))
        .filter(CsRating.id > after_id)
        .one()
    )
    return {"count": int(count or 0), "max_id": int(max_id or 0)}


class ClientLogIn(BaseModel):
    kind: str = Field("", max_length=40)
    message: str = Field("", max_length=1000)
    page: str = Field("", max_length=300)
    url: str = Field("", max_length=500)
    status: int = Field(0, ge=0, le=599)
    extra: str = Field("", max_length=200)


@router.post("/cs/client-log")
def client_log(body: ClientLogIn, request: Request):
    """管理端页面把前端异常/非 JSON 响应回传到这里。

    不依赖登录态：401、页面脚本错误这类问题发生时 token 可能已经不可用，
    正是最需要日志的时候。按 IP 限流，防止被当成公开写日志的入口刷屏。
    """
    ip = client_ip(request)
    if not hit(f"cs-client-log:{ip}", 20, 300):
        return {"ok": False}
    ua = (request.headers.get("user-agent") or "")[:160]
    logger.warning(
        "[cs-client] kind={} ip={} status={} page={} url={} ua={} extra={} msg={}",
        body.kind, ip, body.status, body.page, body.url, ua, body.extra, body.message,
    )
    return {"ok": True}


@router.get("/cs/contacts")
def list_contacts(user: User = Depends(require_admin), db: Session = Depends(get_db)):
    """工作台联系人：一个用户只出现一次，历史会话合并显示。"""
    _archive_idle_sessions(db)
    # 500 个用户可能各有多次会话；按最近活跃抓足够多的会话再归并
    sessions = db.query(CsSession).order_by(
        CsSession.updated_at.desc(), CsSession.id.desc()
    ).limit(5000).all()
    if not sessions:
        return []

    last_id_by_sess = dict(
        db.query(CsMessage.session_id, func.max(CsMessage.id))
        .group_by(CsMessage.session_id).all()
    )
    last_user = dict(
        db.query(CsMessage.session_id, func.max(CsMessage.id))
        .filter(CsMessage.sender == "user")
        .group_by(CsMessage.session_id).all()
    )
    last_admin = dict(
        db.query(CsMessage.session_id, func.max(CsMessage.id))
        .filter(CsMessage.sender == "admin")
        .group_by(CsMessage.session_id).all()
    )
    last_ids = list(last_id_by_sess.values())
    lasts = {
        m.session_id: m
        for m in db.query(CsMessage).filter(CsMessage.id.in_(last_ids)).all()
    } if last_ids else {}
    # 「待回复」看最后一条“会话事件”：用户/客服/系统结束提示。
    # 普通 bot 提示（快捷问题答案；老数据里还有欢迎语）不算事件，不能把用户留言顶掉。
    last_event = dict(
        db.query(CsMessage.session_id, func.max(CsMessage.id))
        .filter(or_(
            CsMessage.sender.in_(["user", "admin", "system"]),
            and_(CsMessage.sender == "bot", CsMessage.content == CLOSE_NOTICE),  # 兼容老数据
        ))
        .group_by(CsMessage.session_id).all()
    )
    event_ids = list(last_event.values())
    events = {
        m.id: m
        for m in db.query(CsMessage).filter(CsMessage.id.in_(event_ids)).all()
    } if event_ids else {}
    # 按用户归并；只保留有真实对话（用户或客服发过言）的会话
    groups = {}
    for s in sessions:
        if last_user.get(s.id) or last_admin.get(s.id):
            groups.setdefault(s.user_id, []).append(s)

    # 在线/会员状态（在线来自 Redis TTL，会员以 DB expires_at 为准）
    contact_uids = list(groups.keys())
    users_by_id = {
        u.id: u for u in db.query(User).filter(User.id.in_(contact_uids)).all()
    } if contact_uids else {}
    online_ids = online_user_ids(contact_uids)

    # 未读数一次聚合算完（按会话分组），避免 500 个在线用户时每个联系人一次查询
    all_session_ids = [s.id for sess in groups.values() for s in sess]
    unread_by_sess = {}
    if all_session_ids:
        la = (
            db.query(CsMessage.session_id.label("sid"),
                     func.max(CsMessage.id).label("mid"))
            .filter(CsMessage.sender == "admin")
            .group_by(CsMessage.session_id)
            .subquery()
        )
        unread_by_sess = dict(
            db.query(CsMessage.session_id, func.count(CsMessage.id))
            .join(CsSession, CsSession.id == CsMessage.session_id)
            .outerjoin(la, la.c.sid == CsMessage.session_id)
            .filter(
                CsMessage.sender == "user",
                CsMessage.session_id.in_(all_session_ids),
                CsMessage.id > func.coalesce(la.c.mid, 0),
                # 客服已经查看过的消息不再算未读，即使还没回复
                CsMessage.id > func.coalesce(CsSession.admin_read_id, 0),
            )
            .group_by(CsMessage.session_id)
            .all()
        )

    def sess_ts(s):
        return s.updated_at or s.created_at or datetime.utcnow()

    out = []
    for uid, sess in groups.items():
        open_sess = [s for s in sess if s.status == "open"]
        status = "open" if open_sess else "closed"
        current = max(open_sess or sess, key=sess_ts)
        last_sess = max(sess, key=lambda s: last_id_by_sess.get(s.id) or 0)
        last = lasts.get(last_sess.id)
        # 联系人按用户合并，逐会话判断：
        # 最后一条会话事件是用户留言，且这条留言在客服已读位置之后 → 待回复。
        # 客服查看历史会推进 admin_read_id，所以看过但没回复的留言不再亮红点；
        # 用户之后发的新消息 id 更大，会重新变回待回复。
        waiting_sids = set()
        for s in sess:
            mid = last_event.get(s.id)
            ev = events.get(mid) if mid else None
            if (ev and ev.sender == "user"
                    and mid > (s.admin_read_id or 0)):
                waiting_sids.add(s.id)
        waiting = bool(waiting_sids)
        unread = sum(unread_by_sess.get(s.id, 0)
                     for s in sess if s.id in waiting_sids) if waiting else 0
        u = users_by_id.get(uid)
        out.append({
            "user_id": uid,
            "username": current.username,
            "status": status,
            "session_id": current.id,
            "session_count": len(sess),
            "updated_at": (last.created_at if last else sess_ts(current)).isoformat(),
            "last_sender": last.sender if last else None,
            "last_content": (last.content[:80] if last else ""),
            "waiting": waiting,
            "unread": unread,
            "online": uid in online_ids,
            "role": u.role if u else "user",
            "member": bool(u and is_member(u)),
        })

    out.sort(key=lambda c: c["updated_at"], reverse=True)
    # 待回复优先 → 进行中 → 已结束；同档内保持最近消息时间倒序
    out.sort(key=lambda c: (0 if c["waiting"] else 1,
                            0 if c["status"] == "open" else 1))
    return out


def _history_rows(db: Session, user_id: int, after_id: int = 0):
    sessions = db.query(CsSession).filter(CsSession.user_id == user_id).all()
    if not sessions:
        return []
    sids = [s.id for s in sessions]
    q = db.query(CsMessage).filter(CsMessage.session_id.in_(sids))
    if after_id:
        q = q.filter(CsMessage.id > after_id)
    msgs = q.order_by(CsMessage.id).all()
    return [{
        "id": m.id,
        "session_id": m.session_id,
        "sender": m.sender,
        "content": m.content,
        "created_at": m.created_at.isoformat(),
    } for m in msgs]


def _mark_history_read(db: Session, user_id: int, rows: list[dict]) -> None:
    """管理员已经打开并看到历史消息：推进每个会话的已读位置。

    用原生 UPDATE 只改 admin_read_id，避免 ORM 的 onupdate 把 updated_at
    当成新活动时间，否则「看一眼」会把 24 小时归档计时和联系人排序重置。
    """
    max_by_sess: dict[int, int] = {}
    for m in rows:
        sid, mid = m["session_id"], m["id"]
        if mid > max_by_sess.get(sid, 0):
            max_by_sess[sid] = mid
    if not max_by_sess:
        return
    for sid, mid in max_by_sess.items():
        db.execute(text(
            "UPDATE cs_sessions SET admin_read_id = :mid "
            "WHERE id = :sid AND user_id = :uid "
            "AND COALESCE(admin_read_id, 0) < :mid"
        ), {"mid": mid, "sid": sid, "uid": user_id})
    db.commit()


@router.get("/cs/history")
def list_history(user_id: int, user: User = Depends(require_admin),
                 db: Session = Depends(get_db)):
    """管理员查看某个用户的全部历史消息（跨多次会话合并）。

    这个 GET 同时是「已读」动作：工作台把消息显示出来，主页面/工作台
    的待回复红点就应该消失；用户再发新消息（id 更大）时才重新亮起。
    """
    rows = _history_rows(db, user_id)
    _mark_history_read(db, user_id, rows)
    return rows


@router.delete("/cs/history")
def delete_history(user_id: int, user: User = Depends(require_admin),
                   db: Session = Depends(get_db)):
    """管理员删除某个用户的全部客服记录：会话、消息、评价。

    联系人按 user_id 归并，删的就是与这个用户的整段客服记录；
    用户之后再留言会重新建新会话、重新出现在联系人列表。
    """
    sess_ids = [row[0] for row in db.query(CsSession.id).filter(
        CsSession.user_id == user_id).all()]
    msgs = 0
    if sess_ids:
        msgs = db.query(CsMessage).filter(
            CsMessage.session_id.in_(sess_ids)).delete(synchronize_session=False)
        db.query(CsRating).filter(
            CsRating.session_id.in_(sess_ids)).delete(synchronize_session=False)
        db.query(CsSession).filter(
            CsSession.user_id == user_id).delete(synchronize_session=False)
    db.commit()
    return {"ok": True, "deleted_sessions": len(sess_ids), "deleted_messages": msgs}


@router.get("/cs/my-history")
def my_history(after_id: int = 0, user: User = Depends(require_login),
               db: Session = Depends(get_db)):
    """会员查看自己的全部历史消息；轮询时带 after_id 只拉增量。"""
    return _history_rows(db, user.id, after_id)


@router.get("/cs/my-unread")
def my_unread(after: int = 0, user: User = Depends(require_login),
              db: Session = Depends(get_db)):
    """会员在客服窗关闭时轮询：最近一条已读之后，客服又发了几条。"""
    n = db.query(func.count(CsMessage.id)).join(
        CsSession, CsSession.id == CsMessage.session_id
    ).filter(
        CsSession.user_id == user.id,
        CsMessage.sender == "admin",
        CsMessage.id > after,
    ).scalar() or 0
    return {"count": n}


@router.get("/cs/service-status")
def service_status(user: User = Depends(require_login),
                   db: Session = Depends(get_db)):
    """会员端查看是否有客服在线（只看最近活跃，不代表承诺秒回）。"""
    admin_ids = [row[0] for row in db.query(User.id).filter(
        User.role == "admin", User.is_active == True).all()]
    online = online_user_ids(admin_ids)
    return {"online": bool(online), "count": len(online)}


@router.get("/cs/sessions")
def list_sessions(user: User = Depends(require_admin), db: Session = Depends(get_db)):
    """管理员查看会话记录：待回复/进行中的排前面，已结束/归档的也保留。"""
    _archive_idle_sessions(db)
    sessions = db.query(CsSession).order_by(
        (CsSession.status == "open").desc(),   # 进行中优先，其次按最近更新
        CsSession.updated_at.desc(),
    ).limit(200).all()

    # 每个会话最后一条消息 / 最后一条用户消息 / 最后一条管理员回复，各一条聚合查询
    last_id_by_sess = dict(
        db.query(CsMessage.session_id, func.max(CsMessage.id))
        .group_by(CsMessage.session_id).all()
    )
    last_user = dict(
        db.query(CsMessage.session_id, func.max(CsMessage.id))
        .filter(CsMessage.sender == "user")
        .group_by(CsMessage.session_id).all()
    )
    last_admin = dict(
        db.query(CsMessage.session_id, func.max(CsMessage.id))
        .filter(CsMessage.sender == "admin")
        .group_by(CsMessage.session_id).all()
    )
    # 只显示有真实对话的会话：空会话/只点了快捷问题（只有 bot 提示）不占工作台
    sessions = [s for s in sessions if last_user.get(s.id) or last_admin.get(s.id)]
    last_ids = list(last_id_by_sess.values())
    lasts = {
        m.session_id: m
        for m in db.query(CsMessage).filter(CsMessage.id.in_(last_ids)).all()
    } if last_ids else {}
    # 「待回复」看最后一条“会话事件”：用户/客服/系统结束提示。
    # 普通 bot 提示（快捷问题答案；老数据里还有欢迎语）不算事件，不能把用户留言顶掉。
    last_event = dict(
        db.query(CsMessage.session_id, func.max(CsMessage.id))
        .filter(or_(
            CsMessage.sender.in_(["user", "admin", "system"]),
            and_(CsMessage.sender == "bot", CsMessage.content == CLOSE_NOTICE),  # 兼容老数据
        ))
        .group_by(CsMessage.session_id).all()
    )
    event_ids = list(last_event.values())
    events = {
        m.id: m
        for m in db.query(CsMessage).filter(CsMessage.id.in_(event_ids)).all()
    } if event_ids else {}
    read_by_sess = {s.id: (s.admin_read_id or 0) for s in sessions}
    waiting_by_sess = {
        sid: bool(events.get(mid) and events[mid].sender == "user"
                  and mid > read_by_sess.get(sid, 0))
        for sid, mid in last_event.items()
    }

    # 未读数：最近一次管理员回复之后、且客服尚未查看过的用户消息数
    la = (
        db.query(CsMessage.session_id.label("sid"), func.max(CsMessage.id).label("mid"))
        .filter(CsMessage.sender == "admin")
        .group_by(CsMessage.session_id)
        .subquery()
    )
    session_ids = [s.id for s in sessions]
    unread_rows = (
        db.query(CsMessage.session_id, func.count(CsMessage.id))
        .join(CsSession, CsSession.id == CsMessage.session_id)
        .outerjoin(la, la.c.sid == CsMessage.session_id)
        .filter(
            CsMessage.sender == "user",
            CsMessage.session_id.in_(session_ids),
            CsMessage.id > func.coalesce(la.c.mid, 0),
            # 客服已经查看过的消息不再算未读，即使还没回复
            CsMessage.id > func.coalesce(CsSession.admin_read_id, 0),
        )
        .group_by(CsMessage.session_id)
        .all()
    ) if session_ids else []
    unread = {sid: n for sid, n in unread_rows}

    out = []
    for s in sessions:
        last = lasts.get(s.id)
        out.append({
            "id": s.id,
            "username": s.username,
            "status": s.status,
            "updated_at": s.updated_at.isoformat(),
            "last_sender": last.sender if last else None,
            "last_content": (last.content[:80] if last else ""),
            # 待回复 = 最后一条会话事件是用户留言；归档不丢这个标记，
            # 显式结束会写 system 提示，所以主动结束的不会误报
            "waiting": waiting_by_sess.get(s.id, False),
            "unread": unread.get(s.id, 0) if waiting_by_sess.get(s.id) else 0,
        })
    out.sort(key=lambda s: s["updated_at"], reverse=True)
    out.sort(key=lambda s: (0 if s["waiting"] else 1,
                            0 if s["status"] == "open" else 1))
    return out
