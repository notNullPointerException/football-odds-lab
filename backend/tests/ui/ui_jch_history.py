"""竞彩历史（历史分析）UI 冒烟：菜单/分类命名、卡片布局、市场/模型块、汇总、筛选、手机布局。"""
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

    def set_value(self, sel, value):
        pg = self
        return pg.js("""(() => {
          const el = document.querySelector(%s);
          el.value = %s;
          el.dispatchEvent(new Event('change', {bubbles: true}));
          return 1;
        })()""" % (json.dumps(sel), json.dumps(value)))

    def check_box(self, sel, checked):
        return self.js("""(() => {
          const el = document.querySelector(%s);
          el.checked = %s;
          el.dispatchEvent(new Event('change', {bubbles: true}));
          return 1;
        })()""" % (json.dumps(sel), "true" if checked else "false"))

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


def open_jc_history(pg):
    pg.goto("/")
    if not pg.wait("!!document.querySelector('nav button[data-tab=history]')", 15):
        return False
    time.sleep(1.2)   # 等动态菜单/事件绑定完成
    pg.js("document.querySelector('nav button[data-tab=history]').click(); 1")
    if not pg.wait("!document.getElementById('tab-history').hidden", 5):
        return False
    pg.set_value("#h-cat", "jch")
    return bool(pg.wait("document.querySelectorAll('#history-out details.card').length >= 10", 20))


def desktop_test():
    pg = Page(9334, "/tmp/jch-ui-desktop")
    try:
        check("竞彩历史卡片加载", open_jc_history(pg))

        # 命名口径：菜单=竞彩/胜负14场，分类下拉=全部/竞彩/胜负14场
        navs = pg.js("[...document.querySelectorAll('nav button[data-tab]')].map(b=>b.textContent.trim())")
        check("菜单显示竞彩/胜负14场", "竞彩" in navs and "胜负14场" in navs and "体彩" not in "".join(navs), navs)
        cats = pg.js("[...document.querySelectorAll('#h-cat option')].map(o=>o.textContent.trim())")
        check("分类下拉=全部/竞彩/胜负14场", cats == ["全部", "竞彩", "胜负14场"], cats)

        check("年份选择器出现", pg.js("!document.getElementById('h-range').hidden"))
        check("搜索框出现", pg.js("!document.getElementById('h-q').hidden"))
        check("只看有模型开关出现", pg.js("!document.getElementById('h-model-lab').hidden"))
        years = pg.js("document.querySelectorAll('#h-range option').length")
        check("年份选项已按库覆盖生成（>=12）", (years or 0) >= 12, years)

        txt = pg.js("document.querySelector('#history-out').textContent")
        check("汇总含主胜/平/客胜", all(k in txt for k in ("主胜", "平", "客胜")), txt[:120])
        check("汇总含场均进球/大2.5", ("场均" in txt and "2.5" in txt), txt[:160])
        check("汇总含市场热门命中", "市场热门命中" in txt, txt[:220])
        check("汇总含模型真实记录", "模型记录" in txt, txt[:260])
        check("高命中档位 S/A+/A/B 齐全",
              all(k in txt for k in ("S < 1.10", "A+ 1.10-1.20", "A 1.20-1.30", "B 1.30-1.40")),
              txt[:260])
        check("档位标注真实统计/不构成建议",
              ("历史统计" in txt and "不构成投注建议" in txt and "档内" in txt))
        check("总条数显示为「共 N 场」", "场" in (pg.js("document.querySelector('#h-total').textContent") or ""),
              pg.js("document.querySelector('#h-total').textContent"))

        # 卡片与「全部」同款：details.card + summary + 展开后的 market/model 两栏
        first = pg.js("""(() => {
          const c = document.querySelector('#history-out details.card');
          return {date: c.dataset.date, result: c.dataset.result, model: c.dataset.model,
                  txt: c.querySelector('summary').textContent.replace(/\\s+/g,' ').trim()};
        })()""")
        check("竞彩历史是卡片而不是表格",
              pg.js("document.querySelectorAll('#history-out table').length") == 0)
        check("首卡有日期/赛果/主客队",
              bool(first) and len(first["date"]) == 10
              and first["result"] in ("3", "1", "0")
              and "赛果" in first["txt"] and "市场热门" in first["txt"], first)
        check("首卡带模型状态（记录或未跑模型）",
              bool(first) and ("模型记录" in first["txt"] or "未跑模型" in first["txt"]), first)

        pg.js("document.querySelector('#history-out details.card').open = true; 1")
        body = pg.js("document.querySelector('#history-out details.card .bd').textContent")
        check("展开后显示竞彩市场块", "竞彩市场" in body and "收盘赔率" in body, body[:200])
        check("市场块明确标记不是模型",
              "不是模型预测" in body and "去水" in body and "返还率" in body, body[:300])
        check("展开后显示 XGBoost 模型块", "XGBoost 模型" in body, body[:400])
        has_model = pg.js("document.querySelector('#history-out details.card').dataset.model === '1'")
        if has_model:
            check("有模型记录卡显示真实记录/匹配键",
                  "真实记录" in body and "匹配键" in body and "LLM 方向" in body, body[:500])
        else:
            check("未跑模型卡说明不补数",
                  "未跑模型" in body and "不补数" in body and "不按赛果反推" in body, body[:500])
        pg.shot("/tmp/jch-desktop.png")

        # 只看有模型：条数与接口一致，所有卡都有模型记录
        with urllib.request.urlopen(
                BASE + "/api/jc/history?page=1&page_size=20&settled=1&model_only=1",
                timeout=20) as r:
            api_model = json.load(r)
        pg.check_box("#h-model", True)
        ok = pg.wait("document.querySelector('#h-total').textContent.includes('只看有模型')", 15)
        check("只看有模型筛选生效", bool(ok), pg.js("document.querySelector('#h-total').textContent"))
        check("模型筛选后条数与接口一致",
              f"共 {api_model['total']} 场" in (pg.js("document.querySelector('#h-total').textContent") or ""),
              (pg.js("document.querySelector('#h-total').textContent"), api_model["total"]))
        n_cards = pg.js("document.querySelectorAll('#history-out details.card').length")
        all_model = pg.js("[...document.querySelectorAll('#history-out details.card')].every(c=>c.dataset.model==='1')")
        check("模型筛选后每张卡都有模型记录", bool(all_model), n_cards)
        check("模型筛选后不再出现「未跑模型」",
              "未跑模型" not in (pg.js("document.querySelector('#history-out').textContent") or ""))
        pg.js("document.querySelector('#history-out details.card').open = true; 1")
        mbody = pg.js("document.querySelector('#history-out details.card .bd').textContent")
        check("模型卡展示真实概率/λ/匹配键",
              "真实记录" in mbody and "预期进球" in mbody and "匹配键" in mbody, mbody[:500])
        pg.shot("/tmp/jch-model-only.png")

        # 年份筛选：先取消模型筛选，2025 年的历史没有模型记录
        pg.check_box("#h-model", False)
        pg.set_value("#h-range", "2025")
        dated = pg.wait("""(() => {
          const cs=[...document.querySelectorAll('#history-out details.card')];
          return cs.length && cs.every(c=>c.dataset.date.startsWith('2025-'));
        })()""", 15)
        check("年份=2025 后全部卡片都是 2025", bool(dated),
              pg.js("document.querySelector('#history-out details.card')?.dataset.date"))
        total2025 = pg.js("document.querySelector('#h-total').textContent")
        check("年份筛选后条数变化", "2025 年" in (total2025 or ""), total2025)

        # 关键词：英超（搜索框走 input 防抖，不是 change）
        pg.set_value("#h-range", "")
        pg.js("""(() => {
          const q = document.getElementById('h-q');
          q.value = '英超';
          q.dispatchEvent(new Event('input', {bubbles: true}));
          return 1;
        })()""")
        kw = pg.wait("""(() => {
          const cs=[...document.querySelectorAll('#history-out details.card')];
          return cs.length && cs.every(c=>c.textContent.includes('英超'));
        })()""", 15)
        check("关键词=英超 卡片已过滤", bool(kw))
        first_league = pg.js("document.querySelector('#history-out details.card summary .tag.acc')?.textContent")
        check("关键词结果显示英超", "英超" in (first_league or ""), first_league)

        # 重置回全部
        pg.js("document.getElementById('h-reset').click(); 1")
        reset_ok = pg.wait("(document.getElementById('h-cat').value === '' && document.getElementById('h-total').textContent.includes('条')) || document.getElementById('h-total').textContent.includes('共 0 条')", 15)
        check("重置后回到默认分类", bool(reset_ok), pg.js("document.querySelector('#h-total').textContent"))
        check("重置后年份/搜索/模型控件收起",
              pg.js("""document.getElementById('h-range').hidden
                       && document.getElementById('h-q').hidden
                       && document.getElementById('h-model-lab').hidden
                       && !document.getElementById('h-model').checked"""))

        # 胜负14场历史：只显示已开奖的期号（接口已过滤未开奖）
        try:
            with urllib.request.urlopen(BASE + "/api/sfc/issues?page=1&page_size=20", timeout=20) as r:
                api_total = json.load(r).get("total")
        except Exception as e:
            api_total = None
            check("胜负14场历史接口可访问", False, e)
        pg.set_value("#h-cat", "sfc14")
        loaded = pg.wait("document.querySelectorAll('#history-out .card.rev').length > 0", 20)
        check("胜负14场复盘加载", bool(loaded),
              pg.js("document.querySelectorAll('#history-out .card.rev').length"))
        total_txt = pg.js("document.getElementById('h-total').textContent")
        check("胜负14场期数与接口一致",
              api_total is not None and f"共 {api_total} 期" in (total_txt or ""), (total_txt, api_total))
        check("胜负14场分类不显示年份/搜索/模型",
              pg.js("""document.getElementById('h-range').hidden
                       && document.getElementById('h-q').hidden
                       && document.getElementById('h-model-lab').hidden"""))
        pg.shot("/tmp/sfc-history.png")
    finally:
        pg.close()


def mobile_test():
    pg = Page(9335, "/tmp/jch-ui-mobile", width=390, height=844, mobile=True)
    try:
        check("手机端竞彩历史卡片加载", open_jc_history(pg))
        check("手机端无横向溢出",
              pg.js("document.documentElement.scrollWidth <= window.innerWidth + 1"),
              pg.js("[document.documentElement.scrollWidth, window.innerWidth]"))
        check("手机端汇总仍在", "市场热门命中" in (pg.js("document.querySelector('#history-out').textContent") or ""))
        pg.js("document.querySelector('#history-out details.card').open = true; 1")
        check("手机端展开后模型块可见",
              "XGBoost 模型" in (pg.js("document.querySelector('#history-out details.card .bd').textContent") or ""))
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
