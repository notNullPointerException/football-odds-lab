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

        # 五项统计：只展示昨日 T-30 定版，不用收盘回放补数
        stats = pg.js("document.querySelector('#history-out .five-stats')?.textContent || ''")
        check("昨日五项玩法统计卡存在", "昨日五项玩法历史统计" in stats, stats[:160])
        check("五项统计只用昨日定版",
              "旧历史 · 非定版" not in stats and "T-30 定版" not in stats
              and "不用收盘回放补数" in stats, stats[:260])
        check("五项统计有样本或明确写无",
              ("n=" in stats and "胜平负" in stats)
              or "昨日没有可统计的赛前定版记录" in stats, stats[:220])
        five = pg.js("document.querySelector('#history-out details.card .five-wrap')?.textContent || ''")
        check("历史卡显示五项回放与打勾口径",
              "五项玩法概率" in five
              and ("收盘回放" in five or "赛前定版" in five)
              and "五项覆盖" in five, five[-220:])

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
        check("最近比赛日卡已删除，只保留五项统计",
              not pg.js("!!document.querySelector('#history-out .daysum')"))
        check("五项统计排在比赛列表上方",
              bool(pg.js("""(() => {
                const s = document.querySelector('#history-out .five-stats');
                const d = document.querySelector('#history-out details.card');
                return !!s && !!d
                  && !!(s.compareDocumentPosition(d) & Node.DOCUMENT_POSITION_FOLLOWING);
              })()""")))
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

        # 日期筛选只筛比赛列表；最近比赛日卡已删除，不能再出现
        pg.set_value("#h-date", "2026-12-06")
        miss_loaded = pg.wait("""(() => {
          const cs = [...document.querySelectorAll('#history-out details.card')];
          return cs.length > 0 && cs.every(c => c.dataset.date === '2026-12-06');
        })()""", 20)
        check("按日期筛选后列表只剩当天", bool(miss_loaded),
              pg.js("document.querySelector('#h-total').textContent"))
        check("日期筛选后不再出现比赛日回顾卡",
              not pg.js("!!document.querySelector('#history-out .daysum')"))
        check("日期筛选后五项统计仍在",
              bool(pg.js("!!document.querySelector('#history-out .five-stats')")))
        check("单场卡片市场块保留冷门复盘",
              bool(pg.js("""[...document.querySelectorAll('#history-out details.card .bd')]
                .some(b => b.textContent.includes('属于赔率已定价的冷门'))""")))
        pg.shot("/tmp/jch-date-filter.png")

        # 2026-12-09 有两场体彩没开售胜平负（拜仁/比利亚雷亚尔）：
        # 卡片必须标「无胜平负赔率」，不能笼统写「缺收盘赔率」。
        pg.set_value("#h-date", "2026-12-09")
        no_had = pg.wait("""(() => {
          const cs = [...document.querySelectorAll('#history-out details.card')];
          if (cs.length !== 10 || !cs.every(c => c.dataset.date === '2026-12-09')) return false;
          const bad = cs.filter(c => {
            const t = c.querySelector('summary').textContent;
            return (t.includes('拜仁') && t.includes('斯拉维亚'))
                || (t.includes('比利亚雷亚尔') && t.includes('萨巴赫'));
          });
          return bad.length === 2 && bad.every(c => {
            const t = c.querySelector('summary').textContent;
            return t.includes('无胜平负赔率') && !t.includes('缺收盘赔率');
          });
        })()""", 20)
        check("未开售胜平负的场次标注无", bool(no_had),
              pg.js("document.querySelector('#h-total').textContent"))
        pg.js("""(() => {
          const c = [...document.querySelectorAll('#history-out details.card')]
            .find(x => x.querySelector('summary').textContent.includes('拜仁'));
          if (c) c.open = true;
          return 1;
        })()""")
        no_had_body = pg.js("""(() => {
          const c = [...document.querySelectorAll('#history-out details.card')]
            .find(x => x.querySelector('summary').textContent.includes('拜仁'));
          return c ? c.querySelector('.bd').textContent : '';
        })()""")
        check("无胜平负赔率卡片说明原因",
              "胜平负赔率" in no_had_body and "无" in no_had_body
              and "没有开售胜平负" in no_had_body and "不是抓取遗漏" in no_had_body,
              no_had_body[:240])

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
        check("首卡带模型状态（市场回放/真实记录/无赔率）",
              bool(first) and any(k in first["txt"] for k in
                                  ("市场模型", "真实预测记录", "无胜平负赔率")), first)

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
            const b = document.querySelector('#history-out #sfc-latest .sfc-latest:not(.sfc-undrawn)');
            return !!b && !b.querySelector('.spin');
        })()""", 30)
        check("上一期复盘卡独立显示在列表上方", bool(rev_loaded),
              pg.js("document.querySelector('#history-out #sfc-latest')?.textContent?.slice(0,80) || ''"))
        check("上一期复盘卡不放进可折叠期卡",
              pg.js("document.querySelectorAll('#history-out details.sfc-issue .sfc-latest').length") == 0)
        # 2026-12-11 用户口径：整页按期号倒序。复盘卡属于最近已开奖期，
        # 必须排在比它新的未开奖期后面，不能置顶。
        if sfc_data:
            check("历史首卡=接口第一张（最新期号）",
                  pg.js("document.querySelector('#history-out details.sfc-issue')?.dataset.issue || ''")
                  == str(sfc_data[0].get("issue") or ""),
                  pg.js("document.querySelector('#history-out details.sfc-issue')?.dataset.issue || ''"))
        newer_undrawn = [d for d in sfc_data
                         if not d.get("drawn")
                         and str(d.get("issue") or "") > str(latest.get("issue") or "")]
        if newer_undrawn:
            check("复盘卡排在更新的未开奖期之后",
                  pg.js("""(() => {
                    const box = document.querySelector('#history-out #sfc-latest');
                    const first = document.querySelector('#history-out details.sfc-issue');
                    if (!box || !first) return false;
                    return !!(first.compareDocumentPosition(box)
                              & Node.DOCUMENT_POSITION_FOLLOWING);
                  })()"""))
        check("桌面端复盘卡无横向溢出",
              pg.js("document.documentElement.scrollWidth <= window.innerWidth + 1"),
              pg.js("[document.documentElement.scrollWidth, window.innerWidth]"))
        if latest.get("status") == "ready":
            iss = str(latest.get("issue") or "")
            check("复盘卡显示期号与14场票面",
                  pg.js("""(() => {
                    const b = document.querySelector('#history-out #sfc-latest .sfc-latest:not(.sfc-undrawn)');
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
                    const b = document.querySelector('#history-out #sfc-latest .sfc-latest:not(.sfc-undrawn)');
                    return !!b && b.textContent.includes('错因统计')
                      && b.querySelectorAll('.sfc-tags .tag').length >= 1;
                  })()"""))
        hist_latest_txt = pg.js("document.querySelector('#history-out #sfc-latest')?.textContent || ''")
        check("历史页只留上一期复盘，不再展示本期复式",
              "本期复式" not in hist_latest_txt and "停售前 1 小时" not in hist_latest_txt,
              hist_latest_txt[:200])

        # 历史回测复式：用赛前收盘赔率事后复算，必须标明“非当时公布”，只核对覆盖场数。
        first_bt = (sfc_data[0].get("backtest") or {}) if sfc_data else {}
        check("回测摘要不返回奖金金额", "prize_amount" not in first_bt)
        if first_bt.get("status") == "ready":
            check("首期历史卡有回测复式并标非当时公布",
                  pg.js("""(() => {
                    const b = document.querySelector(
                      '#history-out details.sfc-issue .sfc-backtest');
                    return !!b && b.textContent.includes('非当时公布')
                      && b.querySelectorAll('.sfc-ticket-chip').length === 14;
                  })()"""), first_bt.get("issue"))
            check("回测复式标注赔率来源与票面金额",
                  pg.js("""(() => {
                    const b = document.querySelector(
                      '#history-out details.sfc-issue .sfc-backtest');
                    return !!b && b.textContent.includes(%s)
                      && b.textContent.includes('注 / ¥');
                  })()""" % json.dumps(str(first_bt.get("source_label") or ""))),
                  first_bt.get("source_label"))
            if first_bt.get("actual_hits") is not None:
                check("回测复式显示实际覆盖场数",
                      "实际覆盖 %s/14" % first_bt["actual_hits"]
                      in (pg.js("document.querySelector("
                                "'#history-out details.sfc-issue .sfc-backtest')"
                                "?.textContent || ''") or ""),
                      first_bt.get("actual_hits"))
            if first_bt.get("prize_level"):
                check("回测复式不折算奖金",
                      pg.js("""(() => {
                        const b = document.querySelector(
                          '#history-out details.sfc-issue .sfc-backtest');
                        return !!b && b.textContent.includes('不折算奖金')
                          && !b.textContent.includes('奖金 ¥');
                      })()"""))
        elif first_bt.get("status") == "missing":
            check("回测复式缺赔率时如实说明",
                  pg.js("""(() => {
                    const b = document.querySelector(
                      '#history-out details.sfc-issue .sfc-backtest');
                    return !!b && b.textContent.includes('赔率不全');
                  })()"""), first_bt.get("error"))

        # 未开奖推荐：开奖前从历史页能看到当时公布的原票（直接渲染假数据，不写库）
        und_per = [{"match_no": i, "selection": ["3", "1"] if i <= 6 else ["3"]}
                   for i in range(1, 15)]
        und_matches = [{"match_no": i, "home": "主队%d" % i, "away": "客队%d" % i}
                       for i in range(1, 15)]
        und_fake = {"issue": "26181", "status": "ready", "source": "auto",
                    "sale_end": "2026-12-10 22:00:00", "draw_time": "2026-12-11 20:00:00",
                    "published_at": "2026-12-10 21:00:00",
                    "updated_at": "2026-12-10 21:00:00", "version": 3, "late": False,
                    "ticket": {"notes": 64, "cost": 128, "n_double": 6, "n_triple": 0,
                               "n_single": 8, "expected_hits": 11.1,
                               "per_match": und_per},
                    "matches": und_matches,
                    "note": "停售前公布的原票，已定版；开奖后进入复盘，不会按赛果修改。"}
        pg.js("""(() => {
            const w = document.createElement('div');
            w.id = 'undrawn-test';
            w.innerHTML = renderSfcUndrawn([%s]);
            document.body.appendChild(w);
            return 1;
        })()""" % json.dumps(und_fake, ensure_ascii=False))
        und_txt = pg.js("document.querySelector('#undrawn-test')?.textContent || ''")
        check("未开奖推荐卡显示期号与14场票面",
              "未开奖推荐" in und_txt and "第 26181 期" in und_txt
              and pg.js("document.querySelectorAll('#undrawn-test .sfc-ticket-chip').length") == 14,
              und_txt[:200])
        check("未开奖推荐卡保留公布时间与版本",
              "公布于" in und_txt and "版本 v3" in und_txt and "赛前定版" in und_txt,
              und_txt[:240])
        check("未开奖推荐卡有14场明细且声明不会按赛果修改",
              pg.js("document.querySelectorAll('#undrawn-test .sfc-undrawn-detail tbody tr').length") == 14
              and "不会按赛果修改" in und_txt, und_txt[-200:])
        check("未开奖推荐空列表不渲染任何卡",
              pg.js("renderSfcUndrawn([]) === '' && renderSfcUndrawn(null) === ''"))
        pg.js("document.querySelector('#undrawn-test')?.remove(); 1")
        # 原票卡要按期号插到对应期存档卡前面，而不是堆在列表顶部/复盘后面。
        pg.js("""mountSfcUndrawn([%s]); 1"""
              % json.dumps({**und_fake, "issue": "26180"}, ensure_ascii=False))
        check("未开奖原票按期号插到对应存档卡前",
              pg.js("""(() => {
                const pub = document.querySelector(
                  '#history-out section.sfc-undrawn[data-issue="26180"]');
                const own = document.querySelector(
                  '#history-out details.sfc-issue[data-issue="26180"]');
                const newer = document.querySelector(
                  '#history-out details.sfc-issue[data-issue="26181"]');
                if (!pub || !own) return false;
                const beforeOwn = !!(pub.compareDocumentPosition(own)
                                     & Node.DOCUMENT_POSITION_FOLLOWING);
                const afterNewer = !newer || !!(newer.compareDocumentPosition(pub)
                                                & Node.DOCUMENT_POSITION_FOLLOWING);
                return beforeOwn && afterNewer;
              })()"""))
        # 复盘 running 会定时重拉，同一期原票卡不能越插越多。
        pg.js("""mountSfcUndrawn([%s]); 1"""
              % json.dumps({**und_fake, "issue": "26180"}, ensure_ascii=False))
        check("重复刷新不重复插入原票卡",
              pg.js("""document.querySelectorAll(
                '#history-out section.sfc-undrawn[data-issue="26180"]').length""") == 1)
        pg.js("""document.querySelector(
          '#history-out section.sfc-undrawn[data-issue="26180"]')?.remove(); 1""")

        # 2026-12-11：已停售（含停售等开奖）的期只进历史，不再出现在胜负14场期号条
        strip = pg.js("""(() => {
          const oldP = sfc.payload, oldI = sfc.issues, oldS = sfc.selected;
          sfc.payload = {issue: "90002", sale_end: "2099-01-02 22:00:00",
                         live_issues: [
                           {issue: "90001", sale_end: "2000-01-01 22:00:00",
                            current: false, drawn: false},
                           {issue: "90002", sale_end: "2099-01-02 22:00:00",
                            current: true, drawn: false},
                           {issue: "90003", sale_end: "2099-01-03 22:00:00",
                            current: false, drawn: false}]};
          sfc.issues = [
            {issue: "90000", sale_end: "2000-01-01 22:00:00", drawn: true},
            {issue: "90001", sale_end: "2000-01-01 22:00:00", drawn: false}];
          sfc.selected = null;
          const box = document.querySelector("#sfc-issue-days");
          renderSfcIssueDays();
          const out = {
            issues: Array.from(box.querySelectorAll("button[data-issue]"))
                          .map(b => b.dataset.issue),
            text: box.textContent || ""};
          sfc.payload = oldP; sfc.issues = oldI; sfc.selected = oldS;
          renderSfcIssueDays();
          return JSON.stringify(out);
        })()""")
        strip = json.loads(strip or "{}")
        check("胜负14场期号条不显示已停售期",
              strip.get("issues") == ["90002", "90003"]
              and "已停售" not in (strip.get("text") or ""), strip)

        # 开奖后复盘还没生成/生成失败：也要显示“当时公布的原票”并逐场对赛果
        off_fake = {"version": 3, "source": "auto",
                    "published_at": "2026-12-10 21:00:00", "late": False,
                    "ticket": {"notes": 64, "cost": 128, "n_double": 6,
                               "n_triple": 0, "n_single": 8,
                               "expected_hits": 11.1, "per_match": und_per},
                    "settle": {"actual_hits": 10, "prize_level": "未中奖",
                               "prize_amount": None, "settled": True}}
        miss_fake = {"latest": {"issue": "26181", "status": "missing",
                                "error": "复盘尚未生成", "official": off_fake,
                                "matches": [dict(m, actual_result="3") for m in und_matches]}}
        pg.js("""(() => {
            const w = document.createElement('div');
            w.id = 'review-missing-test';
            w.innerHTML = renderSfcLatest(%s);
            document.body.appendChild(w);
            return 1;
        })()""" % json.dumps(miss_fake, ensure_ascii=False))
        miss_txt = pg.js("document.querySelector('#review-missing-test')?.textContent || ''")
        check("复盘未生成时仍显示当时公布的原票与赛果",
              "复盘还没有生成" in miss_txt and "当时公布给会员的票" in miss_txt
              and "实际中 10 场" in miss_txt and "未中奖" in miss_txt, miss_txt[:260])
        check("复盘未生成时原票14场逐场打勾",
              pg.js("document.querySelectorAll('#review-missing-test .sfc-official .sfc-ticket-chip').length") == 14
              and pg.js("document.querySelectorAll('#review-missing-test .sfc-official .sfc-ticket-chip.hit').length") == 14)
        pg.js("document.querySelector('#review-missing-test')?.remove(); 1")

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
            return !!a && a.getAttribute('href') === '/login.html?v=22#register';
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
        check("手机端不再显示最近比赛日卡",
              not pg.js("!!document.querySelector('#history-out .daysum')"))
        check("手机端五项统计可见",
              "昨日五项玩法历史统计" in
              (pg.js("document.querySelector('#history-out .five-stats')?.textContent") or ""))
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
            const b = document.querySelector('#history-out #sfc-latest .sfc-latest:not(.sfc-undrawn)');
            return !!b && !b.querySelector('.spin');
        })()""", 30)
        mobile_chips = pg.js("document.querySelectorAll('#history-out #sfc-latest .sfc-latest:not(.sfc-undrawn) .sfc-ticket-chip').length")
        if mobile_chips:
            check("手机端上一期复盘卡显示14场票面", mobile_chips == 14, mobile_chips)
        else:
            # 刚开奖、复盘还没生成时不能空白：必须给明确提示（管理员还会有生成按钮）。
            check("手机端最新开奖期复盘未生成时有明确提示",
                  "复盘还没有生成" in pg.js(
                      "document.querySelector('#history-out #sfc-latest')?.textContent || ''"))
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
