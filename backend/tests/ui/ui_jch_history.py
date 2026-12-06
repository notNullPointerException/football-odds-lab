"""竞彩历史（历史分析）UI 冒烟：菜单/分类命名、汇总、年份筛选、关键词、分页、手机布局。"""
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


def desktop_test():
    pg = Page(9334, "/tmp/jch-ui-desktop")
    try:
        pg.goto("/")
        check("首页加载", bool(pg.wait("!!document.querySelector('nav button[data-tab=history]')", 15)))
        time.sleep(1.2)   # 等动态菜单/事件绑定完成
        opened = False
        for _ in range(5):
            pg.js("document.querySelector('nav button[data-tab=history]').click(); 1")
            if pg.wait("!document.getElementById('tab-history').hidden", 2):
                opened = True
                break
        check("历史页打开", opened)

        # 命名口径：菜单=竞彩/胜负14场，分类下拉=全部/竞彩/胜负14场
        navs = pg.js("[...document.querySelectorAll('nav button[data-tab]')].map(b=>b.textContent.trim())")
        check("菜单显示竞彩/胜负14场", "竞彩" in navs and "胜负14场" in navs and "体彩" not in "".join(navs), navs)
        cats = pg.js("[...document.querySelectorAll('#h-cat option')].map(o=>o.textContent.trim())")
        check("分类下拉=全部/竞彩/胜负14场", cats == ["全部", "竞彩", "胜负14场"], cats)

        # 切到竞彩历史
        pg.js("""(() => {
          const s = document.getElementById('h-cat');
          s.value = 'jch';
          s.dispatchEvent(new Event('change', {bubbles: true}));
          return 1;
        })()""")
        ok = pg.wait("document.querySelectorAll('#history-out table.rtable tbody tr').length >= 10", 20)
        check("竞彩历史列表加载", bool(ok),
              pg.js("document.querySelectorAll('#history-out table.rtable tbody tr').length"))
        check("年份选择器出现", pg.js("!document.getElementById('h-range').hidden"))
        check("搜索框出现", pg.js("!document.getElementById('h-q').hidden"))
        years = pg.js("document.querySelectorAll('#h-range option').length")
        check("年份选项已按库覆盖生成（>=12）", (years or 0) >= 12, years)
        txt = pg.js("document.querySelector('#history-out').textContent")
        check("汇总含主胜/平/客胜", all(k in txt for k in ("主胜", "平", "客胜")), txt[:120])
        check("汇总含场均进球/大2.5", ("场均" in txt and "2.5" in txt), txt[:160])
        check("总条数显示为「共 N 场」", "场" in (pg.js("document.querySelector('#h-total').textContent") or ""),
              pg.js("document.querySelector('#h-total').textContent"))
        headers = pg.js("[...document.querySelectorAll('#history-out thead th')].map(x=>x.textContent)")
        check("表头齐全", headers == ["日期", "场次", "联赛", "主队", "比分", "客队", "赛果", "竞彩赔率", "让球"],
              headers)
        row1 = pg.js("""(() => {
          const td = [...document.querySelectorAll('#history-out tbody tr:first-child td')];
          return td.map(x => x.textContent.trim().replace(/\\s+/g,' '));
        })()""")
        check("首行有日期与赔率格式", bool(row1) and len(row1[0]) == 10 and "·" in row1[7], row1)
        check("默认只看完赛：首行有比分", bool(row1) and row1[4] != "–", row1[4] if row1 else None)
        check("默认只看完赛：首行有赛果", bool(row1) and row1[6] in ("主胜", "平局", "客胜"),
              row1[6] if row1 else None)
        pg.shot("/tmp/jch-desktop.png")

        # 年份筛选：2025
        pg.js("""(() => {
          const s = document.getElementById('h-range');
          s.value = '2025';
          s.dispatchEvent(new Event('change', {bubbles: true}));
          return 1;
        })()""")
        dated = pg.wait("(() => {const r=[...document.querySelectorAll('#history-out tbody tr td:first-child')]; return r.length && r.every(td=>td.textContent.startsWith('2025-'));})()", 15)
        check("年份=2025 后全部行都是 2025", bool(dated),
              pg.js("document.querySelector('#history-out tbody tr:first-child td')?.textContent"))
        total2025 = pg.js("document.querySelector('#h-total').textContent")
        check("年份筛选后条数变化", "共" in (total2025 or ""), total2025)

        # 关键词：英超
        pg.js("""(() => {
          const q = document.getElementById('h-q');
          q.value = '英超';
          q.dispatchEvent(new Event('input', {bubbles: true}));
          return 1;
        })()""")
        kw = pg.wait("(() => {const r=[...document.querySelectorAll('#history-out tbody tr')]; return r.length && r.every(tr=>tr.textContent.includes('英超')||tr.textContent.includes('–'));})()", 15)
        check("关键词=英超 列表已过滤", bool(kw))
        first_league = pg.js("document.querySelector('#history-out tbody tr td:nth-child(3)')?.textContent")
        check("关键词结果显示英超", "英超" in (first_league or ""), first_league)

        # 重置回全部
        pg.js("document.getElementById('h-reset').click(); 1")
        reset_ok = pg.wait("(document.getElementById('h-cat').value === '' && document.getElementById('h-total').textContent.includes('条')) || document.getElementById('h-total').textContent.includes('共 0 条')", 15)
        check("重置后回到默认分类", bool(reset_ok), pg.js("document.querySelector('#h-total').textContent"))
        check("重置后年份/搜索控件收起",
              pg.js("document.getElementById('h-range').hidden && document.getElementById('h-q').hidden"))

        # 胜负14场历史：只显示已开奖的期号（接口已过滤未开奖）
        try:
            with urllib.request.urlopen(BASE + "/api/sfc/issues?page=1&page_size=20", timeout=20) as r:
                api_total = json.load(r).get("total")
        except Exception as e:
            api_total = None
            check("胜负14场历史接口可访问", False, e)
        pg.js("""(() => {
          const s = document.getElementById('h-cat');
          s.value = 'sfc14';
          s.dispatchEvent(new Event('change', {bubbles: true}));
          return 1;
        })()""")
        loaded = pg.wait("document.querySelectorAll('#history-out .card.rev').length > 0", 20)
        check("胜负14场复盘加载", bool(loaded),
              pg.js("document.querySelectorAll('#history-out .card.rev').length"))
        total_txt = pg.js("document.getElementById('h-total').textContent")
        check("胜负14场期数与接口一致",
              api_total is not None and f"共 {api_total} 期" in (total_txt or ""), (total_txt, api_total))
        check("胜负14场分类不显示年份/搜索",
              pg.js("document.getElementById('h-range').hidden && document.getElementById('h-q').hidden"))
        pg.shot("/tmp/sfc-history.png")
    finally:
        pg.close()


def mobile_test():
    pg = Page(9335, "/tmp/jch-ui-mobile", width=390, height=844, mobile=True)
    try:
        pg.goto("/")
        pg.wait("!!document.querySelector('nav button[data-tab=history]')", 15)
        pg.js("document.querySelector('nav button[data-tab=history]').click(); 1")
        pg.js("""(() => {
          const s = document.getElementById('h-cat');
          s.value = 'jch';
          s.dispatchEvent(new Event('change', {bubbles: true}));
          return 1;
        })()""")
        ok = pg.wait("document.querySelectorAll('#history-out table.rtable tbody tr').length >= 10", 20)
        check("手机端竞彩历史加载", bool(ok))
        # 手机端表格应转成卡片（td 带 data-label，display:block）
        td_display = pg.js("getComputedStyle(document.querySelector('#history-out tbody td')).display")
        check("手机端表格已转卡片", td_display == "block", td_display)
        pg.shot("/tmp/jch-mobile.png")
    finally:
        pg.close()


def main():
    desktop_test()
    mobile_test()
    fails = [r for r in results if not r[1]]
    print("\n==== 结果：%d 通过 / %d 失败 ====" % (len(results) - len(fails), len(fails)))
    for n, ok, d in fails:
        print("FAIL:", n, d)
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
