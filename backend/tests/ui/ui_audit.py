"""操作日志（用户行为）UI 冒烟：只看菜单/按钮/登录、分页、筛选、手机布局。

跑法（cwd = backend）：
    APP_ENV=test .venv/bin/python tests/ui/ui_audit.py
"""
import base64, json, os, subprocess, sys, time, urllib.request

import httpx
import websocket

sys.path.insert(0, ".")
os.environ.setdefault("APP_ENV", "test")

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
BASE = "http://127.0.0.1:8000"
results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(("PASS " if ok else "FAIL ") + name + ((" | " + str(detail)) if detail else ""))


def admin_token():
    from app.api.auth import create_token
    from app.db.session import SessionLocal
    from app.models.user import User
    db = SessionLocal()
    try:
        u = db.query(User).filter(User.role == "admin").order_by(User.id).first()
        if not u:
            raise RuntimeError("本地没有 admin 账号")
        return create_token(u.id), u.username
    finally:
        db.close()


class Page:
    def __init__(self, port, profile, width=1440, height=1000, mobile=False):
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
            "width": width, "height": height, "deviceScaleFactor": 1, "mobile": mobile})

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

    def wait(self, expr, timeout=12):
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

    def set_value(self, sel, value):
        return self.js("""(() => {
          const el = document.querySelector(%s);
          el.value = %s;
          el.dispatchEvent(new Event('change', {bubbles: true}));
          return 1;
        })()""" % (json.dumps(sel), json.dumps(value)))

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


def login_js(token):
    return "localStorage.setItem('token', %s); 1" % json.dumps(token)


def open_audit(pg, token):
    pg.goto("/login.html?v=22")
    pg.wait("document.readyState === 'complete'", 10)
    pg.js(login_js(token))
    pg.goto("/audit.html")
    return bool(pg.wait("document.querySelectorAll('#feed .log-row').length > 0", 20))


def desktop_test(token):
    pg = Page(9336, "/tmp/audit-ui-desktop")
    c = httpx.Client(base_url=BASE, timeout=15,
                     headers={"Authorization": "Bearer " + token})
    try:
        check("操作日志页加载", open_audit(pg, token))

        check("页头是操作日志且标明三类行为",
              "菜单浏览 · 按钮点击 · 登录记录" in pg.js("document.body.innerText"))

        feed = pg.js("document.querySelector('#feed').innerText")
        check("列表里不出现接口地址", "/api/" not in feed and "HTTP" not in feed, feed[:180])
        check("不再展示接口/耗时/状态等列",
              all(k not in pg.js("document.body.innerText") for k in ("动作 / 路径", "耗时", "参数")))
        chips = pg.js("[...document.querySelectorAll('#feed .chip')].map(e=>e.textContent)")
        check("行为用中文标签展示", any(x in chips for x in ("菜单", "登录/账号", "按钮")), chips[:12])
        check("有按天分组", pg.js("!!document.querySelector('#feed .day')"))

        info = pg.js("document.querySelector('#page-info').textContent")
        check("分页显示总条数与页码", "第 1 /" in info and "共 " in info, info)

        # 第二页
        pg.js("""(() => {
          const b = document.querySelector('#pager-btns button[data-page="2"]');
          if (b) b.click();
          return !!b;
        })()""")
        ok2 = pg.wait("document.querySelector('#page-info').textContent.includes('第 2 /')", 10)
        check("可翻到第 2 页", bool(ok2))
        check("第 2 页仍没有接口地址",
              "/api/" not in pg.js("document.querySelector('#feed').innerText"))

        # 末页
        pg.js("""(() => {
          const bs = [...document.querySelectorAll('#pager-btns button')];
          const b = bs[bs.length - 1]; b.click(); return b.textContent;
        })()""")
        last = pg.wait("document.querySelector('#page-info').textContent.match(/第 (\\d+) \\/ \\1 页/)", 10)
        check("可跳到末页", bool(last))
        check("末页时下一页/末页禁用",
              pg.js("""(() => {
                const bs = [...document.querySelectorAll('#pager-btns button')];
                return bs[bs.length - 2].disabled && bs[bs.length - 1].disabled;
              })()"""))

        # 类型筛选：菜单浏览
        pg.js("document.querySelector('#kinds .kind[data-kind=nav]').click(); 1")
        nav_ok = pg.wait("""(() => {
          const feed = document.querySelector('#feed');
          return feed.querySelectorAll('.chip.nav').length > 0
            && !feed.querySelector('.chip.auth')
            && !feed.querySelector('.chip.button')
            && !feed.querySelector('.chip.admin');
        })()""", 10)
        check("「菜单浏览」只显示菜单", bool(nav_ok))
        check("菜单浏览里没有接口地址",
              "/api/" not in pg.js("document.querySelector('#feed').innerText"))

        # 类型筛选：按钮点击
        pg.js("document.querySelector('#kinds .kind[data-kind=button]').click(); 1")
        btn_ok = pg.wait("""(() => {
          const feed = document.querySelector('#feed');
          return feed.querySelectorAll('.chip.button').length > 0
            && !feed.querySelector('.chip.nav')
            && !feed.querySelector('.chip.auth');
        })()""", 10)
        check("「按钮点击」只显示按钮", bool(btn_ok))
        check("按钮行为是「点击了 …」",
              "点击了" in pg.js("document.querySelector('#feed').innerText"))

        # 类型筛选：登录
        pg.js("document.querySelector('#kinds .kind[data-kind=auth]').click(); 1")
        auth_ok = pg.wait("""(() => {
          const feed = document.querySelector('#feed');
          return feed.querySelectorAll('.chip.auth').length > 0
            && !feed.querySelector('.chip.nav')
            && !feed.querySelector('.chip.button');
        })()""", 10)
        check("「登录 / 账号」只显示登录记录", bool(auth_ok))

        # 用户名筛选
        pg.js("document.querySelector('#kinds .kind[data-kind=activity]').click(); 1")
        pg.wait("document.querySelector('#feed .log-row')", 10)
        pg.set_value("#f-user", "cheng")
        pg.js("document.querySelector('#btn-search').click(); 1")
        user_ok = pg.wait("""(() => {
          const rows = [...document.querySelectorAll('#feed .log-user')];
          return rows.length > 0 && rows.every(e => e.textContent.trim() === 'cheng');
        })()""", 10)
        check("可按用户名筛选", bool(user_ok))

        # 重置 + 关键词
        pg.js("document.querySelector('#btn-reset').click(); 1")
        pg.wait("document.querySelector('#feed .log-row')", 10)
        pg.set_value("#f-keyword", "历史")
        pg.js("document.querySelector('#btn-search').click(); 1")
        kw_ok = pg.wait("""(() => {
          const rows = [...document.querySelectorAll('#feed .log-act')];
          return rows.length > 0 && rows.every(e => e.textContent.includes('历史'));
        })()""", 10)
        check("可按菜单名/操作关键词搜索", bool(kw_ok))

        # 每页条数
        pg.js("document.querySelector('#btn-reset').click(); 1")
        pg.wait("document.querySelector('#feed .log-row')", 10)
        pg.set_value("#f-size", "50")
        size_ok = pg.wait("""(() => {
          const n = document.querySelectorAll('#feed .log-row').length;
          return n > 0 && n <= 50
            && document.querySelector('#page-info').textContent.includes('共 ');
        })()""", 10)
        check("可切换每页条数", bool(size_ok))

        # 用户列表里的「操作日志」入口 ?user= 仍要能按人查
        pg.goto("/audit.html?user=cheng")
        user_ok = pg.wait("""(() => {
          const rows = [...document.querySelectorAll('#feed .log-user')];
          return rows.length > 0 && rows.every(e => e.textContent.trim() === 'cheng')
            && document.querySelector('#f-user').value === 'cheng';
        })()""", 15)
        check("?user= 入口按用户过滤", bool(user_ok))
        pg.shot("/tmp/audit-desktop.png")

        # 日志页自身的查询不应写日志
        before = c.get("/api/audit/logs", params={"kind": "activity", "days": 1}).json()["total"]
        pg.goto("/audit.html")
        pg.wait("document.querySelector('#feed .log-row')", 15)
        after = c.get("/api/audit/logs", params={"kind": "activity", "days": 1}).json()["total"]
        check("查看日志不会把自己刷进日志", before == after, f"{before} -> {after}")

        # 菜单浏览上报：进入首页默认记「浏览：竞彩」，切历史再记一条
        def nav_total(word):
            return c.get("/api/audit/logs", params={
                "kind": "nav", "days": 1, "keyword": word}).json()["total"]

        jc0 = nav_total("浏览：竞彩")
        hist0 = nav_total("浏览：历史分析")
        old0 = nav_total("菜单：历史分析")
        pg.goto("/")
        if pg.wait("!!document.querySelector('nav button[data-tab=history]')", 15):
            time.sleep(2.2)
            jc1 = nav_total("浏览：竞彩")
            check("默认落地页记一次「浏览：竞彩」", jc1 >= jc0 + 1, f"{jc0} -> {jc1}")
            pg.js("document.querySelector('nav button[data-tab=history]').click(); 1")
            time.sleep(2.2)
            hist1 = nav_total("浏览：历史分析")
            check("切菜单记「浏览：历史分析」", hist1 >= hist0 + 1, f"{hist0} -> {hist1}")
            old1 = nav_total("菜单：历史分析")
            check("不再写旧的「菜单：」点击记录", old1 == old0, f"{old0} -> {old1}")
        else:
            check("首页菜单加载", False)
    finally:
        c.close()
        pg.close()


def mobile_test(token):
    pg = Page(9337, "/tmp/audit-ui-mobile", width=390, height=844, mobile=True)
    try:
        check("手机端日志页加载", open_audit(pg, token))
        check("手机端无横向溢出",
              pg.js("document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1"),
              pg.js("[document.documentElement.scrollWidth, document.documentElement.clientWidth]"))
        check("手机端行为列表可见", pg.js("document.querySelectorAll('#feed .log-row').length") > 0)
        check("手机端分页可见", pg.js("document.querySelectorAll('#pager-btns button').length") > 3)
        check("手机端筛选按钮可见",
              pg.js("document.querySelectorAll('#kinds .kind').length") == 5)
        check("手机端没有接口地址",
              "/api/" not in pg.js("document.querySelector('#feed').innerText"))
        pg.shot("/tmp/audit-mobile.png")
    finally:
        pg.close()


if __name__ == "__main__":
    tok, username = admin_token()
    print(f"admin = {username}")
    desktop_test(tok)
    mobile_test(tok)
    ok = sum(1 for _, v, _ in results if v)
    bad = len(results) - ok
    print(f"\n==== 结果：{ok} 通过 / {bad} 失败 ====")
    sys.exit(1 if bad else 0)
