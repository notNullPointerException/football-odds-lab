# -*- coding: utf-8 -*-
"""胜负14场：赔率对游客公开，且只显示赔率（无百分比 / 无 @）。

2026-12-15 用户要求：
  · 「胜负14场赔率也可以这样做吗」= 与竞彩主表同口径：只显示赔率、16px、无 @。
  · 游客也能看赔率；只锁「模型分析」列，不锁「胜平负」「欧赔对照」。

本脚本不依赖当天是否有盘：直接注入一份 guest-locked payload 再 renderSfc()。
"""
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


INJECT = """
(() => {
  const p = {
    issue: "26185", total_count: 2, detail_locked: true, detail_lock: "guest",
    matches: [{
      no: 12, league: "测试联赛", home: "主队", away: "客队",
      kickoff: "2026-12-17 03:30:00", fixture_id: null,
      had: {h: 1.9, d: 3.1, a: 3.45, p_h: .46, p_d: .28, p_a: .25},
      eu: {h: 1.7, d: 3.5, a: 4.2, p_h: .54, p_d: .26, p_a: .20,
           bookmaker: "平均欧赔", snapshot: "2026-12-15 17:00:00"},
      book: {h: 1.85, d: 3.2, a: 3.6, bookmaker: "Pinnacle",
             devig: [.52, .28, .20], snapshot: "2026-12-15"},
      pred: {prob: [.5, .3, .2]}, llm: {win: "主胜"}
    }, {
      no: 13, league: "测试联赛", home: "主二", away: "客二",
      kickoff: "2026-12-17 04:00:00", fixture_id: null,
      had: {h: 2.1, d: 3.2, a: 3.1, p_h: .43, p_d: .28, p_a: .29},
      book: {h: 2.0, d: 3.25, a: 3.15, bookmaker: "Pinnacle",
             devig: [.45, .28, .27], snapshot: "2026-12-15"},
      pred: {prob: [.45, .28, .27]}, llm: {win: "主胜"}
    }]
  };
  sfc.payload = p;
  sfc.selected = null;
  document.querySelector('nav button[data-tab="sfc"]').click();
  renderSfc();
  return true;
})()
"""

READ = """
(() => {
  const rows = [...document.querySelectorAll('#sfc-out table.rtable tbody tr')];
  const tr = rows[0], tr2 = rows[1];
  const cell = (row, name) => row.querySelector(`td[data-label="${name}"]`);
  const had = cell(tr, "胜平负"), book = cell(tr, "欧赔对照"), pd = cell(tr, "模型分析");
  const book2 = tr2 ? cell(tr2, "欧赔对照") : null;
  const odd = sel => [...sel.querySelectorAll('.odds-jc .o-odds')];
  return {
    headers: [...document.querySelectorAll('#sfc-out thead th')].map(x => x.innerText),
    hadText: had.innerText.trim(),
    bookText: book.innerText.trim(),
    pdText: pd.innerText.trim(),
    fallbackText: book2 ? book2.innerText.trim() : "",
    hadOdds: odd(had).map(x => x.innerText),
    bookOdds: odd(book).map(x => x.innerText),
    fallbackOdds: book2 ? odd(book2).map(x => x.innerText) : null,
    hadFont: odd(had)[0] ? getComputedStyle(odd(had)[0]).fontSize + '/'
      + getComputedStyle(odd(had)[0]).fontWeight : null,
    bookFont: odd(book)[0] ? getComputedStyle(odd(book)[0]).fontSize + '/'
      + getComputedStyle(odd(book)[0]).fontWeight : null,
    hadAt: (had.innerText.match(/@/g) || []).length,
    bookAt: (book.innerText.match(/@/g) || []).length,
    fallbackAt: book2 ? (book2.innerText.match(/@/g) || []).length : 0,
    bookLocked: !!book.querySelector('.sfc-locked'),
    pdLocked: !!pd.querySelector('.sfc-locked'),
    locks: [...document.querySelectorAll('#sfc-out [data-lock]')].length,
    hadCols: [...had.querySelectorAll('.odds-jc .odd')].map(e => Math.round(e.getBoundingClientRect().left)),
    bookCols: [...book.querySelectorAll('.odds-jc .odd')].map(e => Math.round(e.getBoundingClientRect().left)),
  };
})()
"""


def run(mobile=False, port=9351, width=1440, height=1000):
    tag = "手机端" if mobile else "桌面端"
    pg = Page(port, f"/tmp/chrome-sfc-guest-{port}", width=width, height=height, mobile=mobile)
    try:
        pg.goto("/")
        ok = pg.wait("typeof sfc !== 'undefined' && !!document.getElementById('sfc-out')", 20)
        check(f"{tag} 页面加载", bool(ok))
        pg.js(INJECT)
        d = pg.js(READ) or {}
    finally:
        pg.close()

    heads = [str(x).lower() for x in (d.get("headers") or [])]
    check(f"{tag} 表头三列", heads == ["场次 / id", "联赛", "对阵 / 开球",
                                      "胜平负", "欧赔对照", "模型分析"],
          d.get("headers"))
    check(f"{tag} 游客能看胜平负赔率", d.get("hadOdds") == ["1.9", "3.1", "3.45"], d.get("hadOdds"))
    check(f"{tag} 游客能看 500 平均欧赔、不被锁", not d.get("bookLocked")
          and d.get("bookOdds") == ["1.70", "3.50", "4.20"]
          and "平均欧赔" in (d.get("bookText") or ""), d.get("bookOdds"))
    check(f"{tag} 没有 eu 时退回 Pinnacle 市场盘",
          d.get("fallbackOdds") == ["2", "3.25", "3.15"]
          and "Pinnacle" in (d.get("fallbackText") or ""),
          (d.get("fallbackOdds"), d.get("fallbackText")))
    check(f"{tag} 只锁模型分析列（锁文字写明“分析”）",
          d.get("pdLocked") and d.get("locks") == 2
          and "分析" in (d.get("pdText") or "")
          and "注册后查看" in (d.get("pdText") or ""), d.get("pdText"))
    check(f"{tag} 两个赔率列都没有 @", d.get("hadAt") == 0 and d.get("bookAt") == 0
          and d.get("fallbackAt") == 0, d)
    check(f"{tag} 赔率 16px/600", d.get("hadFont") == "16px/600"
          and d.get("bookFont") == "16px/600",
          (d.get("hadFont"), d.get("bookFont")))
    if mobile:
        check(f"{tag} 两列三格像素对齐", d.get("hadCols") == d.get("bookCols"),
              (d.get("hadCols"), d.get("bookCols")))


run(mobile=False, port=9351)
run(mobile=True, port=9352, width=390, height=844)

print(f"\n==== 结果：{sum(1 for _, ok, _ in results if ok)} 通过 / "
      f"{sum(1 for _, ok, _ in results if not ok)} 失败 ====")
sys.exit(1 if any(not ok for _, ok, _ in results) else 0)
