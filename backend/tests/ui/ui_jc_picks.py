"""赛事页「高命中精选」UI 冒烟：PC 卡片/角标/点击进入预测页，手机端卡片收起但角标在。"""
import base64, json, subprocess, sys, time, urllib.request
import websocket

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
BASE = "http://127.0.0.1:8000"
results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(("PASS " if ok else "FAIL ") + name + ((" | " + str(detail)) if detail else ""))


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


def open_jc(pg):
    pg.goto("/")
    ok = pg.wait("!!document.getElementById('jc-out')", 15)
    # 默认页就是赛事分析（tab-jc），等首屏盘口渲染
    ok = pg.wait("document.querySelectorAll('#jc-out table.rtable tbody tr').length > 0", 20)
    return ok


def desktop():
    pg = Page(9337, "/tmp/jc-picks-desktop")
    try:
        check("赛事页盘口加载", bool(open_jc(pg)))
        navs = pg.js("[...document.querySelectorAll('nav button[data-tab]')].map(b=>b.textContent.trim())")
        check("菜单显示竞彩/胜负14场", "竞彩" in navs and "胜负14场" in navs and "体彩" not in "".join(navs), navs)
        check("客服按钮是耳机客服图标",
              pg.js("(() => {const i=document.querySelector('#cs-btn img');"
                    "return !!i && i.getAttribute('src').indexOf('cs-support.svg')>=0"
                    " && i.complete && i.naturalWidth>0;})()"),
              pg.js("document.querySelector('#cs-btn img')?.getAttribute('src')"))
        check("精选卡出现", bool(pg.wait("!!document.querySelector('#jc-picks .picks')", 15)))
        n = pg.js("document.querySelectorAll('#jc-picks .pick').length")
        check("精选卡片数量 = 接口返回", n == pg.js("(jc.payload.picks||[]).length"), n)
        check("精选卡有样本说明", "样本" in (pg.js("document.querySelector('#jc-picks .picks-head')?.textContent") or ""))
        check("精选卡有免责声明", "不构成投注建议" in (pg.js("document.querySelector('#jc-picks .picks-foot')?.textContent") or ""))
        foot = pg.js("document.querySelector('#jc-picks .picks-foot')?.textContent") or ""
        check("精选卡写清足球是圆的", "足球是圆的" in foot and "稳赢" not in foot and "包赢" not in foot, foot)
        tier_text = pg.js("[...document.querySelectorAll('#jc-picks .tier')].map(e=>e.textContent).join(' ')") or ""
        check("精选档位不写稳/包/必承诺",
              not any(w in tier_text for w in ("稳", "包赢", "必中")), tier_text)
        first = pg.js("""(() => {const c=document.querySelector('#jc-picks .pick');
          return {txt:c.textContent.replace(/\\s+/g,' ').trim(), fid:c.dataset.fid,
                  tier:c.querySelector('.tier')?.textContent.trim()};})()""")
        check("首张卡有档位/对阵/赔率/命中率",
              bool(first) and first["tier"] and "历史命中" in first["txt"] and "vs" in first["txt"], first)
        check("精选卡单关角标数量 = 接口返回",
              pg.js("document.querySelectorAll('#jc-picks .single-badge').length") ==
              pg.js("(jc.payload.picks||[]).filter(p=>p.single).length") and
              pg.js("document.querySelectorAll('#jc-picks .single-note').length") == 0,
              (pg.js("document.querySelectorAll('#jc-picks .single-badge').length"),
               pg.js("document.querySelectorAll('#jc-picks .single-note').length")))
        check("比赛行有精选角标", pg.js("document.querySelectorAll('#jc-out .pick-badge').length") >= 1,
              pg.js("document.querySelectorAll('#jc-out .pick-badge').length"))
        badges = pg.js("document.querySelectorAll('#jc-out .pick-badge').length")
        picks = pg.js("(jc.payload.picks||[]).length")
        # 角标只加在当前销售日里出现的精选场次上，所以 <= 精选总数
        check("角标数不超过精选数且都带提示",
              badges <= picks and pg.js("[...document.querySelectorAll('#jc-out .pick-badge')].every(b=>b.title.includes('同赔区间历史'))"), (badges, picks))
        exp_single = pg.js("(jc.payload.days||[]).flatMap(d=>d.matches||[]).filter(m=>(m.single_pools||[]).length).length")
        got_single = pg.js("document.querySelectorAll('#jc-out .single-badge').length")
        check("比赛行单关角标数量 = 接口返回", (got_single or 0) == exp_single, (got_single, exp_single))
        check("单关角标提示写清单关玩法",
              pg.js("[...document.querySelectorAll('#jc-out .single-badge')].every(b=>b.title.startsWith('单关'))"))
        check("单关角标是红色",
              pg.js("(() => {const b=document.querySelector('#jc-out .single-badge');"
                    "return !b || getComputedStyle(b).color==='rgb(255, 95, 109)';})()"))
        pg.shot("/tmp/jc-picks-desktop.png")

        # 点首张卡 → 预测页 + 填入 fixture id（会员门槛在这里已被 ensureMember 拦，
        # 本测试 stub 成已登录会员，单独验证点击接线；门槛本身在会员测试覆盖）
        fid = first["fid"]
        pg.js("window.ensureMember = async () => ({ok: true}); 1")
        pg.js("document.querySelector('#jc-picks .pick').click(); 1")
        ok = pg.wait(f"(document.getElementById('fid').value === '{fid}' && !document.getElementById('tab-predict').hidden)", 8)
        check("点精选卡进入预测页并载入 fixture", bool(ok),
              pg.js("document.getElementById('fid')?.value"))
    finally:
        pg.close()


def mobile():
    pg = Page(9338, "/tmp/jc-picks-mobile", width=390, height=844, mobile=True)
    try:
        check("手机端盘口加载", bool(open_jc(pg)))
        check("手机端精选卡收起（首屏只留核心三样）",
              pg.wait("!!document.querySelector('#jc-out .rtable tbody tr')", 10) and
              pg.js("getComputedStyle(document.getElementById('jc-picks')).display") == "none",
              pg.js("document.getElementById('jc-picks') ? getComputedStyle(document.getElementById('jc-picks')).display : null"))
        n = pg.js("document.querySelectorAll('#jc-out .pick-badge').length")
        check("手机端仍有精选角标", (n or 0) >= 1, n)
        exp_single = pg.js("(jc.payload.days||[]).flatMap(d=>d.matches||[]).filter(m=>(m.single_pools||[]).length).length")
        got_single = pg.js("document.querySelectorAll('#jc-out .single-badge').length")
        check("手机端单关角标数量 = 接口返回", (got_single or 0) == exp_single, (got_single, exp_single))
        pg.shot("/tmp/jc-picks-mobile.png")
    finally:
        pg.close()


def main():
    desktop()
    mobile()
    fails = [r for r in results if not r[1]]
    print("\n==== 结果：%d 通过 / %d 失败 ====" % (len(results) - len(fails), len(fails)))
    for n, ok, d in fails:
        print("FAIL:", n, d)
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
