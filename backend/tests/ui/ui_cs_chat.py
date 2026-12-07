"""客服聊天窗 UI 冒烟：登录不产生消息；首次打开聊天框自动收到一条欢迎语。"""
import base64, json, subprocess, sys, time, urllib.request, uuid
from datetime import datetime, timedelta
import websocket

sys.path.insert(0, ".")
from app.api.auth import hash_password, create_token, revoke_user_tokens
from app.core.redis_client import get_redis
from app.db.session import SessionLocal
from app.models.user import User
from app.models.cs_session import CsSession, CsMessage
from sqlalchemy import text

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
BASE = "http://127.0.0.1:8000"
WELCOME = "您好，请直接留言，客服看到后会尽快回复。"
results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(("PASS " if ok else "FAIL ") + name + ((" | " + str(detail)) if detail else ""))


class Page:
    def __init__(self, port, profile, width=1440, height=1000):
        subprocess.run(["rm", "-rf", profile])
        self.proc = subprocess.Popen(
            [CHROME, "--headless=new", f"--remote-debugging-port={port}",
             f"--user-data-dir={profile}", "--no-first-run", "--disable-gpu",
             "--remote-allow-origins=*", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        pages = None
        for _ in range(100):
            try:
                pages = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/json"))
                if pages:
                    break
            except Exception:
                pass
            time.sleep(0.2)
        page = next(p for p in pages if p["type"] == "page")
        self.ws = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=30,
                                              origin=f"http://127.0.0.1:{port}")
        self.n = 0
        self.cmd("Page.enable")
        self.cmd("Runtime.enable")
        self.cmd("Network.enable")
        self.cmd("Network.setCacheDisabled", {"cacheDisabled": True})
        self.cmd("Emulation.setDeviceMetricsOverride", {
            "width": width, "height": height, "deviceScaleFactor": 1, "mobile": False})

    def cmd(self, method, params=None):
        self.n += 1
        self.ws.send(json.dumps({"id": self.n, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == self.n:
                if "error" in msg:
                    raise RuntimeError(msg["error"])
                return msg.get("result", {})

    def js(self, expr):
        r = self.cmd("Runtime.evaluate", {"expression": expr, "awaitPromise": True,
                                          "returnByValue": True})
        if r.get("exceptionDetails"):
            raise RuntimeError(r["exceptionDetails"].get("text"))
        return r.get("result", {}).get("value")

    def goto(self, path):
        self.cmd("Page.navigate", {"url": BASE + path})

    def wait(self, expr, timeout=15):
        end = time.time() + timeout
        last = None
        while time.time() < end:
            try:
                last = self.js(expr)
                if last:
                    return last
            except Exception as e:
                last = "err:" + str(e)
            time.sleep(0.25)
        return last

    def shot(self, path):
        r = self.cmd("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": True})
        open(path, "wb").write(base64.b64decode(r["data"]))

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass
        self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()


def session_messages(uid):
    db = SessionLocal()
    try:
        sids = [r[0] for r in db.query(CsSession.id).filter(CsSession.user_id == uid).all()]
        if not sids:
            return []
        return db.execute(text("SELECT sender, content FROM cs_messages WHERE session_id IN :s"),
                          {"s": tuple(sids)}).all()
    finally:
        db.close()


def main():
    db = SessionLocal()
    uid = None
    try:
        u = User(username="__cs_ui_" + uuid.uuid4().hex[:8],
                 password_hash=hash_password("Tmp!Pass2026"), role="user", is_active=True)
        db.add(u)
        db.commit()
        db.refresh(u)
        uid = u.id
    finally:
        db.close()
    token = create_token(uid)

    pg = Page(9338, "/tmp/cs-chat-ui")
    try:
        # 先打开同源页面写入 token，再刷新进入首页
        pg.goto("/login.html")
        pg.wait("document.readyState==='complete'", 10)
        pg.js("localStorage.setItem('token', %s); localStorage.removeItem('cs_sid'); localStorage.removeItem('cs_last_seen'); 1" % json.dumps(token))
        pg.goto("/")
        check("首页加载完成", bool(pg.wait("!!document.querySelector('nav button[data-tab]')", 20)))

        # 登录、进首页本身不能建会话，也不能有未读/弹窗
        time.sleep(3.0)
        before = session_messages(uid)
        check("登录进首页不建客服会话/不发消息", before == [], before)
        check("聊天窗保持关闭",
              pg.js("getComputedStyle(document.getElementById('cs-modal')).display === 'none'"),
              pg.js("document.getElementById('cs-modal').style.display"))
        check("没有未读红点",
              pg.js("getComputedStyle(document.getElementById('cs-unread')).display === 'none'"))

        pg.js("document.getElementById('cs-btn').click(); 1")
        check("聊天窗弹出", bool(pg.wait("getComputedStyle(document.getElementById('cs-modal')).display !== 'none'", 8)))
        check("首次进入自动收到欢迎语",
              bool(pg.wait(f"document.getElementById('cs-msgs').textContent.includes({json.dumps(WELCOME)})", 8)))
        # 等一次轮询（3 秒）跑完，确认不会补发第二条
        time.sleep(4.0)

        txt = pg.js("document.getElementById('cs-msgs').textContent") or ""
        bubbles = pg.js("document.querySelectorAll('#cs-msgs span[style*=\"border-radius\"]').length")
        check("欢迎语是一条消息气泡（标为提示）", "提示" in txt and bubbles == 1, (bubbles, txt.strip()))
        after = session_messages(uid)
        check("服务端只有 1 条 bot 欢迎语",
              [tuple(r) for r in after] == [("bot", WELCOME)], after)
        pg.shot("/tmp/cs-chat-welcome.png")

        # 再发一条：输入框 + 发送按钮
        pg.js("(() => {const i=document.getElementById('cs-input'); i.value='你好'; return 1;})()")
        pg.js("document.getElementById('cs-send').click(); 1")
        ok = pg.wait(f"document.getElementById('cs-msgs').textContent.includes('你好')", 8)
        check("点发送后消息出现", bool(ok))
        sent = session_messages(uid)
        check("服务端消息 = 欢迎语 + 用户的 1 条",
              [tuple(r) for r in sent] == [("bot", WELCOME), ("user", "你好")], sent)
        pg.shot("/tmp/cs-chat-sent.png")

        # 10 分钟内再开：节流生效，不再发第二条欢迎语
        pg.js("document.getElementById('cs-close').click(); 1")
        time.sleep(0.5)
        pg.js("document.getElementById('cs-msgs').innerHTML = ''; 1")
        pg.js("document.getElementById('cs-btn').click(); 1")
        check("重开聊天窗会加载历史",
              bool(pg.wait(f"document.getElementById('cs-msgs').textContent.includes('你好')", 8)))
        time.sleep(3.0)
        mid = session_messages(uid)
        check("10 分钟内重开不重复发欢迎语",
              [tuple(r) for r in mid] == [("bot", WELCOME), ("user", "你好")], mid)

        # 把欢迎语拨回 11 分钟前：再点开，超过节流窗口，应再发一条
        # （Redis 节流键同步清掉，模拟 10 分钟已经过去）
        rr = get_redis()
        if rr:
            rr.delete(f"cs:greet:{uid}")
        db = SessionLocal()
        try:
            # created_at 存的是 UTC（datetime.utcnow），不能用 NOW()（库的本地时区）
            db.execute(text(
                "UPDATE cs_messages SET created_at = :t "
                "WHERE sender='bot' AND content=:w "
                "AND session_id IN (SELECT id FROM cs_sessions WHERE user_id=:u)"),
                {"t": datetime.utcnow() - timedelta(minutes=11), "w": WELCOME, "u": uid})
            db.commit()
        finally:
            db.close()
        pg.js("document.getElementById('cs-close').click(); 1")
        time.sleep(0.5)
        pg.js("document.getElementById('cs-msgs').innerHTML = ''; 1")
        pg.js("document.getElementById('cs-btn').click(); 1")
        check("超过 10 分钟再点开：再发一条欢迎语",
              bool(pg.wait(
                  "document.getElementById('cs-msgs').textContent.split(%s).length - 1 === 2"
                  % json.dumps(WELCOME), 8)),
              pg.js("document.getElementById('cs-msgs').textContent"))
        after2 = session_messages(uid)
        check("服务端消息 = 欢迎语 + 用户 + 新欢迎语",
              [tuple(r) for r in after2] == [("bot", WELCOME), ("user", "你好"), ("bot", WELCOME)],
              after2)
        time.sleep(4.0)
        check("轮询后不再多发", len(session_messages(uid)) == 3, session_messages(uid))
        pg.shot("/tmp/cs-chat-welcome-back.png")
    finally:
        pg.close()
        db = SessionLocal()
        try:
            sids = [r[0] for r in db.query(CsSession.id).filter(CsSession.user_id == uid).all()]
            if sids:
                db.execute(text("DELETE FROM cs_messages WHERE session_id IN :s"), {"s": tuple(sids)})
                db.query(CsSession).filter(CsSession.id.in_(sids)).delete(synchronize_session=False)
            db.query(User).filter(User.id == uid).delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()
        try:
            revoke_user_tokens(uid)
        except Exception:
            pass
        try:
            rr = get_redis()
            if rr:
                rr.delete(f"cs:greet:{uid}")
        except Exception:
            pass

    fails = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(fails)}/{len(results)} passed")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
