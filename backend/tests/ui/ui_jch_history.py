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

        # 命名口径：菜单=竞彩/胜负14场，分类下拉=竞彩/胜负14场（默认竞彩）
        navs = pg.js("[...document.querySelectorAll('nav button[data-tab]')].map(b=>b.textContent.trim())")
        check("菜单显示竞彩/胜负14场", "竞彩" in navs and "胜负14场" in navs and "体彩" not in "".join(navs), navs)
        cats = pg.js("[...document.querySelectorAll('#h-cat option')].map(o=>o.textContent.trim())")
        check("分类下拉=竞彩/胜负14场", cats == ["竞彩", "胜负14场"], cats)
        check("默认分类=竞彩", pg.js("document.getElementById('h-cat').value") == "jch")
        check("默认日期为空", pg.js("document.getElementById('h-date').value === ''"))
        check("搜索框出现", pg.js("!document.getElementById('h-q-fld').hidden"))
        check("年份/完赛/模型筛选已删除",
              pg.js("""!document.getElementById('h-range')
                       && !document.getElementById('h-settled')
                       && !document.getElementById('h-model')"""))
        search_w = pg.js("document.getElementById('h-q').getBoundingClientRect().width")
        check("搜索框已缩短（<=220px）", bool(search_w) and search_w <= 220, search_w)
        check("每页条数在底部分页区",
              pg.js("""!!document.querySelector('.pager-bar #h-size')
                       && !document.querySelector('.filter-bar #h-size')"""))

        txt = pg.js("document.querySelector('#history-out').textContent")
        review = pg.js("document.querySelector('#history-out .daysum')?.textContent || ''")
        check("比赛日回顾卡片存在", bool(review), review[:160])
        check("回顾含主胜/平局/客胜",
              all(k in review for k in ("主胜", "平局", "客胜")), review[:180])
        check("回顾含命中率/命中/未中/平均概率",
              all(k in review for k in ("收盘赔率命中率", "命中", "未中", "平均收盘概率")),
              review[:280])
        check("回顾标注实际赛果与口径说明",
              "实际赛果" in review and "口径说明" in review, review[:360])
        check("回顾声明不是赛前实时预测",
              all(k in review for k in
                  ("按收盘赔率统计", "不是赛前实时预测", "不按赛前预测改算")), review[:500])
        check("回顾不显示旧汇总/档位文案",
              all(k not in review for k in
                  ("有赛果", "方向命中", "市场热门命中", "S < 1.10")), review[:260])
        review_date = pg.js("document.querySelector('#history-out .daysum-date')?.textContent.trim()")
        check("回顾日期是完整比赛日", bool(review_date) and len(review_date) == 10, review_date)
        summary_txt = pg.js("document.querySelector('#history-out .daysum')?.textContent || ''")
        check("回顾不显示模型覆盖率", "模型记录" not in summary_txt, summary_txt[:260])
        check("回顾标注不构成投注建议", "不构成投注建议" in review)
        check("总条数显示为「共 N 场」", "场" in (pg.js("document.querySelector('#h-total').textContent") or ""),
              pg.js("document.querySelector('#h-total').textContent"))

        # 比赛日分组：日期单独成列、大字，且同一日期只出现一次
        groups = pg.js("""(() => {
          const gs = [...document.querySelectorAll('#history-out .hist-day')];
          const dates = [...new Set([...document.querySelectorAll('#history-out details.card')]
            .map(c => c.dataset.date))];
          return {
            n: gs.length, dates,
            labels: gs.map(g => g.querySelector('.hist-day-col b')?.textContent.trim()),
            fs: gs.length ? parseFloat(getComputedStyle(
              gs[0].querySelector('.hist-day-col b')).fontSize) : 0,
            colors: gs.length ? ['b', '.y', '.w'].map(sel => getComputedStyle(
              gs[0].querySelector('.hist-day-col ' + sel)).color) : [],
            firstSummary: document.querySelector('#history-out details.card summary')?.textContent || ''
          };
        })()""")
        check("历史按比赛日分组", groups["n"] == len(groups["dates"]) and groups["n"] >= 1,
              groups)
        check("日期列是大字", groups["fs"] >= 20, groups["fs"])
        check("日期/年份/星期同用竞彩红",
              groups["colors"] == ["rgb(255, 95, 109)"] * 3, groups["colors"])
        check("同一日期只在组头显示一次",
              bool(groups["dates"])
              and groups["dates"][0][5:] == groups["labels"][0]
              and groups["dates"][0] not in groups["firstSummary"], groups)

        # 冷门复盘：最新比赛日 12-08 收盘热门全中，应明确提示没有未中
        check("回顾含冷门复盘区", "冷门复盘" in review, review[-400:])
        check("全命中时说明无冷门", "本轮收盘热门全部命中" in review, review[-300:])

        # 选一个有未中的比赛日（12-06）：回顾卡逐场列出收盘热门 vs 实际赛果
        pg.set_value("#h-date", "2026-12-06")
        miss_loaded = pg.wait("""(() => {
          const s = document.querySelector('#history-out .daysum');
          const cs = [...document.querySelectorAll('#history-out details.card')];
          return !!s && s.querySelector('.daysum-upsets')
            && s.textContent.includes('场未中（收盘热门与实际赛果不一致）')
            && cs.length > 0 && cs.every(c => c.dataset.date === '2026-12-06');
        })()""", 20)
        check("按日期筛选后回顾显示冷门复盘", bool(miss_loaded),
              pg.js("document.querySelector('#history-out .daysum')?.textContent.slice(-500)"))
        mrev = pg.js("document.querySelector('#history-out .daysum-upsets')?.textContent || ''")
        check("冷门复盘声明预期与实际场次",
              "预计冷门约" in mrev and "实际" in mrev, mrev[:200])
        check("冷门复盘逐场给出收盘热门与实际赛果",
              bool(pg.js("""(() => {
                const l = document.querySelector('#history-out .daysum-upset .u-line');
                return !!l && l.textContent.includes('收盘热门')
                  && l.textContent.includes('实际');
              })()""")), mrev[:300])
        check("冷门较多时折叠并可展开",
              bool(pg.js("""(() => {
                const d = document.querySelector('#history-out details.daysum-upset-more');
                return !!d && d.querySelectorAll('.daysum-upset').length > 0
                  && d.querySelector('summary').textContent.includes('展开全部');
              })()""")))
        check("单场卡片市场块也有冷门复盘",
              bool(pg.js("""[...document.querySelectorAll('#history-out details.card .bd')]
                .some(b => b.textContent.includes('属于赔率已定价的冷门'))""")))
        pg.shot("/tmp/jch-miss-review.png")

        # 清掉日期筛选，回到默认列表，继续后面的卡片/分页检查
        pg.set_value("#h-date", "")
        pg.wait("document.querySelectorAll('#history-out details.card').length === 20", 20)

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
        check("首卡带模型状态（市场回放/真实记录/缺赔率）",
              bool(first) and any(k in first["txt"] for k in
                                  ("市场模型", "真实预测记录", "缺收盘赔率")), first)

        pg.js("document.querySelector('#history-out details.card').open = true; 1")
        body = pg.js("document.querySelector('#history-out details.card .bd').textContent")
        check("展开后显示竞彩市场块", "竞彩市场" in body and "收盘赔率" in body, body[:200])
        check("市场块明确标记不是模型",
              "不是模型预测" in body and "去水" in body and "返还率" in body, body[:300])
        check("展开后显示历史回放模型块",
              ("市场模型" in body or "XGBoost 模型" in body), body[:400])
        has_model = pg.js("document.querySelector('#history-out details.card').dataset.model === '1'")
        if has_model:
            check("真实预测记录仍保留真实记录/匹配键",
                  "真实记录" in body and "匹配键" in body and "LLM 方向" in body, body[:500])
        else:
            check("市场回放说明来源（不是 XGBoost/LLM）",
                  "属于市场模型" in body and "不是 XGBoost/LLM" in body, body[:500])
        pg.shot("/tmp/jch-desktop.png")

        # 页内汇总不再提示去勾选已删除的「只看有模型」
        check("不再提示已删除的模型筛选", "只看有模型" not in (txt or ""))

        # 每页条数（底部分页区）：改 50 后本页卡片数跟着变
        pg.set_value("#h-size", "50")
        size50 = pg.wait("document.querySelectorAll('#history-out details.card').length === 50", 15)
        check("每页 50 条生效", bool(size50),
              pg.js("document.querySelectorAll('#history-out details.card').length"))
        pg.set_value("#h-size", "20")
        pg.wait("document.querySelectorAll('#history-out details.card').length === 20", 15)

        # 关键词：英超（搜索框走 input 防抖，不是 change）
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

        # 重置回竞彩默认：日期空、不限完赛、不勾模型
        pg.js("document.getElementById('h-reset').click(); 1")
        reset_ok = pg.wait("""(() => {
          if (document.getElementById('h-cat').value !== 'jch') return false;
          if (document.getElementById('h-q').value !== '') return false;
          const cs = [...document.querySelectorAll('#history-out details.card')];
          return cs.length && cs.some(c => !c.textContent.includes('英超'));
        })()""", 15)
        check("重置后回到竞彩且关键词已清空", bool(reset_ok),
              pg.js("document.querySelector('#h-total').textContent"))
        check("重置后日期清空且搜索保留",
              pg.js("""document.getElementById('h-date').value === ''
                       && !document.getElementById('h-q-fld').hidden"""))
        check("重置后每页条数回到 20", pg.js("document.getElementById('h-size').value") == "20")

        # 胜负14场历史：只显示已开奖的期号（接口已过滤未开奖）
        sfc_data = []
        try:
            with urllib.request.urlopen(BASE + "/api/sfc/issues?page=1&page_size=20", timeout=20) as r:
                body = json.load(r)
                api_total = body.get("total")
                sfc_data = body.get("data") or []
        except Exception as e:
            api_total = None
            check("胜负14场历史接口可访问", False, e)
        pg.set_value("#h-cat", "sfc14")
        loaded = pg.wait("document.querySelectorAll('#history-out details.sfc-issue').length > 0", 20)
        check("胜负14场复盘加载", bool(loaded),
              pg.js("document.querySelectorAll('#history-out details.sfc-issue').length"))
        total_txt = pg.js("document.getElementById('h-total').textContent")
        check("胜负14场期数与接口一致",
              api_total is not None and f"共 {api_total} 期" in (total_txt or ""), (total_txt, api_total))
        check("胜负14场分类不显示关键词搜索、保留日期",
              pg.js("""document.getElementById('h-q-fld').hidden
                       && !document.getElementById('h-date').hidden"""))
        # 版式与竞彩历史一致：按停售日分组，左列大字日期
        check("胜负14场按停售日分组且有大字日期",
              pg.js("""(() => {
                const days = document.querySelectorAll('#history-out .hist-day');
                const b = document.querySelector('#history-out .hist-day-col b');
                return days.length >= 1 && !!b && parseFloat(getComputedStyle(b).fontSize) >= 20;
              })()"""),
              pg.js("document.querySelectorAll('#history-out .hist-day').length"))
        if sfc_data:
            want_day = str(sfc_data[0].get("sale_end") or "")[:10]
            got_day = pg.js("document.querySelector('#history-out .hist-day-col b')?.textContent || ''")
            check("胜负14场首个日期=最新一期停售日",
                  want_day[5:] in got_day, (want_day, got_day))
        # 胜负14只展示自己的：不再嵌竞彩预测卡 / 竞彩市场块
        check("胜负14场不再混入竞彩预测卡",
              pg.js("document.querySelectorAll('#history-out .sfc-preds').length") == 0)
        sfc_text = pg.js("document.querySelector('#history-out').textContent || ''")
        check("胜负14场不含竞彩市场/逐场模型字样",
              "竞彩市场" not in sfc_text and "逐场模型" not in sfc_text, sfc_text[:200])
        # 上一期复盘卡（独立 section，不放进可折叠期卡）
        latest = {}
        try:
            with urllib.request.urlopen(BASE + "/api/sfc/review", timeout=30) as r:
                rev_api = json.load(r)
                latest = rev_api.get("latest") or {}
        except Exception as e:
            check("胜负14场复盘接口可访问", False, e)
        rev_loaded = pg.wait("""(() => {
            const b = document.querySelector('#history-out #sfc-latest .sfc-latest');
            return !!b && !b.querySelector('.spin');
        })()""", 30)
        check("上一期复盘卡独立显示在列表上方", bool(rev_loaded),
              pg.js("document.querySelector('#history-out #sfc-latest')?.textContent?.slice(0,80) || ''"))
        check("上一期复盘卡不放进可折叠期卡",
              pg.js("document.querySelectorAll('#history-out details.sfc-issue .sfc-latest').length") == 0)
        check("桌面端复盘卡无横向溢出",
              pg.js("document.documentElement.scrollWidth <= window.innerWidth + 1"),
              pg.js("[document.documentElement.scrollWidth, window.innerWidth]"))
        if latest.get("status") == "ready":
            iss = str(latest.get("issue") or "")
            check("复盘卡显示期号与14场票面",
                  pg.js("""(() => {
                    const b = document.querySelector('#history-out #sfc-latest .sfc-latest');
                    return !!b && b.textContent.includes('第 ' + %s + ' 期')
                      && b.querySelectorAll('.sfc-ticket-chip').length === 14;
                  })()""" % json.dumps(iss)), iss)
            want_reviews = len([m for m in (latest.get("matches") or [])
                                if m.get("review_type") in ("miss", "saved", "data_gap")])
            got_reviews = pg.js("document.querySelectorAll('#history-out #sfc-latest .sfc-review-item').length")
            check("复盘错场卡片数=接口", got_reviews == want_reviews, (got_reviews, want_reviews))
            check("复盘摘要是实义文本而非占位",
                  pg.js("""(() => {
                    const it = document.querySelector('#history-out #sfc-latest .sfc-review-item .prose');
                    return !!it && it.textContent.trim().length >= 20;
                  })()"""))
            check("复盘卡有错因统计",
                  pg.js("""(() => {
                    const b = document.querySelector('#history-out #sfc-latest .sfc-latest');
                    return !!b && b.textContent.includes('错因统计')
                      && b.querySelectorAll('.sfc-tags .tag').length >= 1;
                  })()"""))
        hist_latest_txt = pg.js("document.querySelector('#history-out #sfc-latest')?.textContent || ''")
        check("历史页只留上一期复盘，不再展示本期复式",
              "本期复式" not in hist_latest_txt and "停售前 1 小时" not in hist_latest_txt,
              hist_latest_txt[:200])

        # 本期复式在胜负14 tab（不是历史页）：读按钮 predictions 组合票面，没有 9 点锁
        cur = {}
        try:
            with urllib.request.urlopen(BASE + "/api/sfc/current", timeout=30) as r:
                cur = json.load(r)
        except Exception as e:
            check("本期复式接口可访问", False, e)
        pg.js("loadSfcCurrent(); 1")
        cur_loaded = pg.wait("""(() => {
            const b = document.querySelector('#tab-sfc #sfc-current .sfc-latest');
            return !!b && !b.querySelector('.spin');
        })()""", 30)
        check("胜负14 tab 有本期复式面板", bool(cur_loaded),
              pg.js("document.querySelector('#tab-sfc #sfc-current')?.textContent?.slice(0,80) || ''"))
        cur_txt = pg.js("document.querySelector('#tab-sfc #sfc-current')?.textContent || ''")
        check("本期公共结果面板标出停售前1小时公布",
              "停售前 1 小时" in cur_txt, cur_txt[:200])
        if cur.get("status") == "ready":
            check("本期公共结果面板显示14场票面",
                  pg.js("document.querySelectorAll('#tab-sfc #sfc-current .sfc-ticket-chip').length") == 14)
            check("本期公共结果面板有模型全中概率与共享提示",
                  "模型全中概率" in cur_txt and "所有会员共享" in cur_txt, cur_txt[:200])
        elif cur.get("status") == "pending":
            check("本期公共结果公布前只显示倒计时，不泄露票面",
                  "公布前不展示票面详情" in cur_txt
                  and pg.js("document.querySelectorAll('#tab-sfc #sfc-current .sfc-ticket-chip').length") == 0,
                  cur_txt[:260])
        else:
            check("本期公共结果未就绪时给出稍后刷新提示",
                  ("稍后" in cur_txt or "未生成" in cur_txt), cur_txt[:200])

        # ready 分支：用假数据渲染，不写库；验证面板真能把 14 场票面/兜底说明画出来
        per = [{"match_no": i, "k": 2 if i <= 6 else 1,
                "selection": ["3", "1"] if i <= 6 else ["3"],
                "cover_prob": 0.78 if i <= 6 else 0.6} for i in range(1, 15)]
        fake = {"issue": "TEST", "sale_end": "2026-12-08 22:00:00",
                "status": "ready", "pred_coverage": 14, "odds_src": "pred+lam(1)+jc(1)",
                "fallback_nos": [8], "lam_nos": [3], "weak_nos": [],
                "pred_at": "2026-12-08 16:00:00",
                "ticket": {"notes": 64, "cost": 128, "n_double": 6, "n_triple": 0,
                           "n_single": 8, "expected_hits": 11.1, "p_all": 0.0123,
                           "per_match": per}}
        pg.js("document.querySelector('#tab-sfc #sfc-current').innerHTML = "
              "renderSfcCurrent(%s); 1" % json.dumps(fake, ensure_ascii=False))
        check("本期复式 ready 分支显示14场票面",
              pg.js("document.querySelectorAll('#tab-sfc #sfc-current .sfc-ticket-chip').length") == 14)
        fake_txt = pg.js("document.querySelector('#tab-sfc #sfc-current')?.textContent || ''")
        check("本期复式 ready 分支显示全中概率与兜底说明",
              "模型全中概率" in fake_txt and "λ" in fake_txt and "赛事盘补位" in fake_txt,
              fake_txt[:220])

        # 游客视角：公网匿名请求 401 → 整卡可点，直接去注册页（不是先给登录表单）
        pg.cmd("Network.setExtraHTTPHeaders",
               {"headers": {"CF-Connecting-IP": "198.51.100.77"}})
        pg.js("loadSfcCurrent(); 1")
        guest_ok = pg.wait("""(() => {
            const a = document.querySelector('#tab-sfc #sfc-current a.sfc-guest-card');
            return !!a && a.getAttribute('href') === '/login.html?v=21#register';
        })()""", 30)
        check("游客看本期公共结果=整卡跳注册", bool(guest_ok),
              pg.js("document.querySelector('#tab-sfc #sfc-current')?.textContent?.slice(0,100) || ''"))
        pg.cmd("Network.setExtraHTTPHeaders", {"headers": {}})
        pg.js("loadSfcCurrent(); 1")
        restored = pg.wait("""(() => {
            const b = document.querySelector('#tab-sfc #sfc-current .sfc-latest');
            return !!b && !b.querySelector('.spin')
              && !document.querySelector('#tab-sfc #sfc-current a.sfc-guest-card');
        })()""", 30)
        check("退出游客视角后本机视图恢复", bool(restored))

        # 一期一张可折叠卡：summary 给五个头战绩，默认收起
        check("胜负14场每期一张可折叠卡且默认收起",
              pg.js("""(() => {
                const d = document.querySelector('#history-out details.sfc-issue');
                return !!d && d.tagName === 'DETAILS' && d.open === false
                  && d.querySelectorAll('.sfc-hheads .tag').length === 5;
              })()"""))
        n_rows = pg.js("document.querySelectorAll('#history-out details.sfc-issue')[0].querySelectorAll('.rtable tbody tr').length")
        want_rows = len(sfc_data[0].get("matches") or []) if sfc_data else 0
        check("胜负14场首期明细行数=本期场数", want_rows > 0 and n_rows == want_rows, (n_rows, want_rows))
        pg.js("document.querySelector('#history-out details.sfc-issue').open = true; 1")
        opened = pg.js("document.querySelector('#history-out details.sfc-issue .bd')?.textContent || ''")
        check("展开后头级/复盘/明细可见",
              "头级" in opened and "复盘" in opened and "明细" in opened, opened[:200])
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
        check("手机端搜索框不占满整行",
              pg.js("document.getElementById('h-q').getBoundingClientRect().width < window.innerWidth * 0.7"),
              pg.js("document.getElementById('h-q').getBoundingClientRect().width"))
        check("手机端每页条数与页码同排",
              pg.js("""(() => {
                const p = document.getElementById('h-pager').getBoundingClientRect();
                const s = document.getElementById('h-size').getBoundingClientRect();
                return p.height > 0 && Math.abs((p.top + p.bottom) / 2 - (s.top + s.bottom) / 2) < 12;
              })()"""))
        check("手机端首末页/跳页收起",
              pg.js("getComputedStyle(document.querySelector('#h-pager .edge')).display === 'none'"))
        check("手机端查询按钮与分类同排",
              pg.js("""(() => {
                const c = document.getElementById('h-cat').getBoundingClientRect();
                const a = document.querySelector('.filter-actions').getBoundingClientRect();
                return Math.abs((c.top + c.bottom) / 2 - (a.top + a.bottom) / 2) < 20;
              })()"""))
        check("手机端比赛日回顾仍在",
              "收盘赔率命中率" in (pg.js("document.querySelector('#history-out .daysum')?.textContent") or ""))
        check("手机端冷门复盘可见",
              "冷门复盘" in (pg.js("document.querySelector('#history-out .daysum')?.textContent") or ""))
        check("手机端日期分组是大字",
              pg.js("""(() => {
                const b = document.querySelector('#history-out .hist-day-col b');
                return !!b && parseFloat(getComputedStyle(b).fontSize) >= 20;
              })()"""))
        pg.js("document.querySelector('#history-out details.card').open = true; 1")
        check("手机端展开后模型块可见",
              ("市场模型" in (pg.js("document.querySelector('#history-out details.card .bd').textContent") or "")
               or "XGBoost 模型" in (pg.js("document.querySelector('#history-out details.card .bd').textContent") or "")))
        pg.shot("/tmp/jch-mobile.png")

        # 胜负14场：与竞彩同款版式（默认收起、日期大字、无横向溢出）
        pg.set_value("#h-cat", "sfc14")
        ok_sfc = pg.wait("document.querySelectorAll('#history-out details.sfc-issue').length > 0", 20)
        check("手机端胜负14场加载", bool(ok_sfc))
        check("手机端胜负14场无横向溢出",
              pg.js("document.documentElement.scrollWidth <= window.innerWidth + 1"),
              pg.js("[document.documentElement.scrollWidth, window.innerWidth]"))
        check("手机端胜负14场日期大字",
              pg.js("""(() => {
                const b = document.querySelector('#history-out .hist-day-col b');
                return !!b && parseFloat(getComputedStyle(b).fontSize) >= 20;
              })()"""))
        pg.wait("""(() => {
            const b = document.querySelector('#history-out #sfc-latest .sfc-latest');
            return !!b && !b.querySelector('.spin');
        })()""", 30)
        check("手机端上一期复盘卡显示14场票面",
              pg.js("document.querySelectorAll('#history-out #sfc-latest .sfc-ticket-chip').length") == 14)
        check("手机端历史页不展示本期复式",
              "本期复式" not in (pg.js("document.querySelector('#history-out #sfc-latest')?.textContent || ''")))
        check("手机端复盘卡无横向溢出",
              pg.js("document.documentElement.scrollWidth <= window.innerWidth + 1"),
              pg.js("[document.documentElement.scrollWidth, window.innerWidth]"))
        # 本期复式面板在胜负14 tab；直接加载面板，避免依赖上游赛事接口
        pg.js("""document.getElementById('tab-history').hidden = true;
                 document.getElementById('tab-sfc').hidden = false;
                 loadSfcCurrent(); 1""")
        cur_ok = pg.wait("""(() => {
            const b = document.querySelector('#tab-sfc #sfc-current .sfc-latest');
            return !!b && !b.querySelector('.spin');
        })()""", 30)
        check("手机端本期复式面板加载", bool(cur_ok))
        check("手机端本期复式面板无横向溢出",
              pg.js("document.documentElement.scrollWidth <= window.innerWidth + 1"),
              pg.js("[document.documentElement.scrollWidth, window.innerWidth]"))
        cur_txt = pg.js("document.querySelector('#tab-sfc #sfc-current')?.textContent || ''")
        check("手机端本期公共结果显示14场票面或公布前提示",
              pg.js("document.querySelectorAll('#tab-sfc #sfc-current .sfc-ticket-chip').length") == 14
              or "公布前不展示票面详情" in cur_txt
              or "尚未生成" in cur_txt
              or "正在生成" in cur_txt, cur_txt[:160])
        pg.js("document.querySelector('#history-out details.sfc-issue').open = true; 1")
        check("手机端胜负14场展开明细无横向溢出",
              pg.js("document.documentElement.scrollWidth <= window.innerWidth + 1"),
              pg.js("[document.documentElement.scrollWidth, window.innerWidth]"))
        pg.shot("/tmp/sfc-history-mobile.png")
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
