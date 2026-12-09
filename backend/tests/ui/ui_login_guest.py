# -*- coding: utf-8 -*-
"""登录页 UI 冒烟：验证码转圈占位、注册邮箱/邮箱码相邻、未登录访客客服。"""
import hashlib
import sys
import time

sys.path.insert(0, ".")
sys.path.insert(0, "tests/ui")

from ui_cs_chat import Page, check, results  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402
from app.models.user import User  # noqa: E402
from app.models.cs_guest import CsGuest  # noqa: E402
from app.models.cs_session import CsSession, CsMessage  # noqa: E402
from app.models.cs_rating import CsRating  # noqa: E402


def main():
    pg = Page(9339, "/tmp/login-guest-ui", width=1440, height=1000)
    guest_uid = None
    guest_token = None
    try:
        # 1) 验证码加载失败时只转圈，不能先露出破图
        pg.cmd("Network.setBlockedURLs", {"urls": ["*api/auth/captcha*"]})
        pg.goto("/login.html")
        check("登录页加载完成", bool(pg.wait("document.readyState==='complete'", 15)))
        time.sleep(1.0)
        check("验证码未加载时图片透明",
              pg.js("getComputedStyle(document.getElementById('login-captcha-img')).opacity") == "0")
        check("验证码未加载时显示转圈",
              pg.js("getComputedStyle(document.querySelector('#login-captcha-box .captcha-spinner')).display") != "none")
        check("验证码框未标记 ready",
              pg.js("document.getElementById('login-captcha-box').classList.contains('ready')") is False)

        # 2) 解除拦截后点验证码：加载完成才淡入图片、隐藏转圈
        pg.cmd("Network.setBlockedURLs", {"urls": []})
        pg.js("document.getElementById('login-captcha-box').click(); 1")
        check("验证码恢复后图片显示",
              bool(pg.wait("document.getElementById('login-captcha-box').classList.contains('ready')", 10)))
        check("验证码恢复后转圈隐藏",
              pg.js("getComputedStyle(document.querySelector('#login-captcha-box .captcha-spinner')).display") == "none")
        check("验证码图片已解码",
              pg.js("document.getElementById('login-captcha-img').naturalWidth > 0") is True)

        # 3) 注册表单：邮箱和邮箱验证码在 DOM 里紧挨着
        pg.js("document.getElementById('tab-register').click(); 1")
        check("注册面板已显示",
              bool(pg.wait("getComputedStyle(document.getElementById('panel-register')).display !== 'none'", 8)))
        reg_text = pg.js("document.getElementById('panel-register').textContent") or ""
        check("注册协议写清仅提供建议、不构成实际投注",
              "《服务条款》" in reg_text and "不构成实际投注" in reg_text
              and "不参与投注" in reg_text, reg_text[:160])
        ids = pg.js(
            "Array.from(document.querySelectorAll('#panel-register input'))"
            ".map(el => el.id).filter(Boolean)")
        i_email = ids.index("reg-email")
        i_code = ids.index("reg-email-code")
        check("邮箱和邮箱验证码相邻", i_code == i_email + 1, ids)
        check("邮箱与邮箱码之间没有密码框", "reg-pass" not in ids[i_email:i_code + 1])

        # 4) 手机宽度不横向溢出
        pg.cmd("Emulation.setDeviceMetricsOverride", {
            "width": 390, "height": 844, "deviceScaleFactor": 1, "mobile": True})
        pg.goto("/login.html")
        pg.wait("document.readyState==='complete'", 15)
        overflow = pg.js("document.documentElement.scrollWidth - window.innerWidth")
        check("390px 宽度无横向溢出", overflow <= 1, overflow)

        # 5) 未登录访客客服：自动打开 → 显示游客 → 能发消息
        pg.js("localStorage.removeItem('cs_guest_token'); 1")
        pg.goto("/login.html?cs=1")
        check("访客客服窗自动打开",
              bool(pg.wait("getComputedStyle(document.getElementById('cs-guest-modal')).display !== 'none'", 10)))
        check("客服窗标明游客咨询",
              bool(pg.wait("document.getElementById('cs-guest-sub').textContent.includes('游客咨询')", 8)))
        pg.js(
            "const i=document.getElementById('cs-guest-input');"
            "i.value='你好，注册后登录不上';"
            "document.getElementById('cs-guest-send').click(); 1")
        check("访客消息出现在聊天窗",
              bool(pg.wait("document.getElementById('cs-guest-msgs').textContent.includes('你好，注册后登录不上')", 10)))
        check("访客消息已进服务端",
              bool(pg.wait(
                  "fetch('/api/cs/guest/history',{headers:{'X-CS-Guest':localStorage.getItem('cs_guest_token')}})"
                  ".then(r=>r.json()).then(a=>a.some(m=>m.content==='你好，注册后登录不上'))", 10)))
        guest_token = pg.js("localStorage.getItem('cs_guest_token')")
        check("访客 token 是 32-128 位十六进制",
              bool(guest_token) and 32 <= len(guest_token) <= 128
              and all(c in "0123456789abcdef" for c in guest_token))
    finally:
        pg.close()
        db = SessionLocal()
        try:
            # 用浏览器里的 token 哈希精确定位本次测试的访客，只删它自己的数据
            if guest_token:
                row = db.query(CsGuest).filter(
                    CsGuest.token_hash == hashlib.sha256(guest_token.encode()).hexdigest()).first()
                if row:
                    guest_uid = row.user_id
            if guest_uid:
                sids = [r[0] for r in db.query(CsSession.id).filter(
                    CsSession.user_id == guest_uid).all()]
                if sids:
                    db.query(CsMessage).filter(
                        CsMessage.session_id.in_(sids)).delete(synchronize_session=False)
                    db.query(CsRating).filter(
                        CsRating.session_id.in_(sids)).delete(synchronize_session=False)
                    db.query(CsSession).filter(
                        CsSession.id.in_(sids)).delete(synchronize_session=False)
                db.query(CsGuest).filter(CsGuest.user_id == guest_uid).delete(
                    synchronize_session=False)
                db.query(User).filter(User.id == guest_uid).delete(
                    synchronize_session=False)
                db.commit()
        finally:
            db.close()

    fails = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(fails)}/{len(results)} passed")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
