"""竞彩历史（历史分析）UI 冒烟：菜单/分类命名、卡片布局、市场/模型块、汇总、筛选、手机布局。"""
import base64, json, os, re, subprocess, sys, time, urllib.parse, urllib.request
import websocket

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
BASE = os.environ.get("UI_BASE", "http://127.0.0.1:8000")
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
    hdr = pg.js("""(() => {
      const h = document.querySelector('.hdr-hint');
      if (!h) return null;
      const r = h.getBoundingClientRect();
      const h1 = document.querySelector('header h1').getBoundingClientRect();
      return {txt: h.textContent.trim(), h: r.height,
              fs: parseFloat(getComputedStyle(h).fontSize),
              inBrand: !!h.parentElement && h.parentElement.classList.contains('brand'),
              brandHasH1: !!(h.parentElement && h.parentElement.querySelector('h1')),
              top: r.top, h1b: h1.bottom};
    })()""")
    check("顶部合规小字缩短为一行并位于分析台标题正下方",
          bool(hdr) and hdr["txt"] == "仅供体育数据分析与模型研究，不提供彩票销售和博彩服务"
          and hdr["h"] <= hdr["fs"] * 2.2
          and hdr["inBrand"] and hdr["brandHasH1"]
          and hdr["top"] >= hdr["h1b"] - 1, hdr)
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

        # 五项统计：每个日期块各一份，只展示该日期的 T-30 定版，不用收盘回放补数。
        stats = pg.js("document.querySelector('#history-out .hist-day .five-stats')?.textContent || ''")
        check("每个日期块都有五项统计", "五项玩法命中情况" in stats, stats[:160])
        check("五项统计只认赛前锁定预测",
              "旧历史 · 非定版" not in stats and "T-30 定版" not in stats
              and ("无（该日期没有赛前锁定记录）" in stats
                   or "场中" in stats), stats[:260])
        # 2026-12-16 用户口径：不出现 n= 这类统计符号，样本直接写「8 场中 4 场」。
        check("五项统计不出现 n= 且说清样本",
              "n=" not in stats
              and (("场中" in stats and "胜平负" in stats)
                   or "无（该日期没有赛前锁定记录）" in stats), stats[:220])
        # 2026-12-16 用户口径：统计块恢复展示全部五项，含波胆/半全场。
        check("五项统计展示波胆/半全场",
              "无（该日期没有赛前锁定记录）" in stats
              or ("波胆" in stats and "半全场" in stats), stats[:260])
        note = pg.js("document.querySelector('#history-out .five-stats-page-note')?.textContent") or ""
        check("统计口径说明全页只出现一次",
              pg.js("document.querySelectorAll('#history-out .five-stats-page-note').length") == 1
              and "有赛前 30 分钟锁定记录" in note and "按最终赔率倒推" in note)
        # 竞彩延期/取消：不能显示「未完赛/待定」，不判命中；补赛后接口状态自动变回 finished。
        jc_post = pg.js("""(() => {
          const r = {
            date: "2026-12-05", num: "周六005", league: "英超",
            home: "测试主队", away: "测试客队",
            odds: {h: 2.1, d: 3.3, a: 3.4}, line: -1,
            score: null, half_score: null, result: null,
            status: "postponed", status_label: "延期", postponed: true,
            market: {odds: {h: 2.1, d: 3.3, a: 3.4},
                     prob: {h: 0.45, d: 0.30, a: 0.25}, payback: 0.9,
                     fav: "h", fav_label: "主胜", fav_odds: 2.1, hit: null},
            eu: null, model: null, prediction: null
          };
          const w = document.createElement('div');
          w.id = 'jc-post-test';
          w.innerHTML = renderJcHistoryGroups([r], {});
          document.body.appendChild(w);
          const d = w.querySelector('details.card');
          const sum = d.querySelector('summary').textContent.replace(/\\s+/g, ' ').trim();
          // 历史卡正文改为展开时渲染；测试里主动补一次，模拟已展开的卡片。
          fillLazyDetail(d);
          d.open = true;
          return {
            sum, status: d.dataset.status,
            body: d.querySelector('.bd').textContent.replace(/\\s+/g, ' ').trim(),
            hasScore: /\\d+:\\d+/.test(sum)
          };
        })()""")
        check("延期场卡片标延期且不写未完赛/待定",
              "延期" in jc_post["sum"] and "未完赛" not in jc_post["sum"]
              and "待定" not in jc_post["sum"] and "未中" not in jc_post["sum"],
              jc_post["sum"])
        check("延期场卡片不显示比分/不做命中判定",
              jc_post["status"] == "postponed" and not jc_post["hasScore"]
              and "不计入统计" in jc_post["body"]
              and "没有正常比赛结果" in jc_post["body"], jc_post)
        # 2026-12-19 用户口径：已完场但官方赛果还没同步，标「赛果未出」，
        # 不能继续写「未完赛」。
        jc_wait = pg.js("""(() => {
          const r = {
            date: "2026-12-19", num: "周六001", league: "日职",
            home: "水户蜀葵", away: "东京FC",
            odds: {h: 2.1, d: 3.3, a: 3.4}, line: 0,
            score: null, half_score: null, result: null,
            status: "awaiting_result", status_label: "赛果未出", postponed: false,
            market: null, eu: null, model: null, prediction: null
          };
          const w = document.createElement('div');
          w.id = 'jc-wait-test';
          w.innerHTML = renderJcHistoryGroups([r], {});
          document.body.appendChild(w);
          const d = w.querySelector('details.card');
          const sum = d.querySelector('summary').textContent.replace(/\\s+/g, ' ').trim();
          fillLazyDetail(d);
          d.open = true;
          return {
            sum, status: d.dataset.status,
            body: d.querySelector('.bd').textContent.replace(/\\s+/g, ' ').trim(),
            hasScore: /\\d+:\\d+/.test(sum)
          };
        })()""")
        check("赛果未出卡片标赛果未出且不写未完赛",
              "赛果未出" in jc_wait["sum"] and "未完赛" not in jc_wait["sum"]
              and jc_wait["status"] == "awaiting_result"
              and not jc_wait["hasScore"], jc_wait)
        jc_post_stats = pg.js("""(() => {
          const mk = (n, pending, postponed) => jcPlaysStatsHtml({
            official_plays: {date: "2026-12-15", n, pending, postponed,
              with_snapshot: 3, plays: [], covered: {},
              full: {n: 0, hits: 0, rate: null}}
          }).replace(/\\s+/g, ' ').trim();
          return {empty: mk(0, 0, 2), mixed: mk(5, 1, 2)};
        })()""")
        check("五项统计把延期/取消单列，不混进待结算",
              "延期/取消 2 场" in jc_post_stats["empty"]
              and "待结算 0 场" not in jc_post_stats["empty"]
              and "延期/取消 2 场" in jc_post_stats["mixed"]
              and "待结算 1 场" in jc_post_stats["mixed"], jc_post_stats)
        day_stats = pg.js("""(() => {
          const mk = b => {
            const h = document.createElement('div');
            h.innerHTML = jcDayPlaysStatsHtml(b);
            return h.textContent.replace(/\\s+/g, ' ').trim();
          };
          return {
            none: mk(null),
            stats: mk({date: "2026-12-15", n: 5, pending: 1, postponed: 2,
              with_snapshot: 8, covered: {},
              plays: [{key: "had", label: "胜平负", n: 5, hits: 3,
                       top_hits: 2, rate: 0.6, top_rate: 0.4},
                      {key: "hhad", label: "让球胜平负", n: 5, hits: 4,
                       rate: 0.8},
                      {key: "ttg", label: "总进球", n: 5, hits: 2, rate: 0.4},
                      {key: "crs", label: "波胆", n: 5, hits: 1, rate: 0.2},
                      {key: "hafu", label: "半全场", n: 5, hits: 2, rate: 0.4}],
              full: {n: 5, hits: 0, rate: 0},
              full_top: {n: 5, hits: 0, rate: 0}})
          };
        })()""")
        check("日期块没有锁定预测就明确写无",
              "五项玩法命中情况" in day_stats["none"]
              and "无（该日期没有赛前锁定记录）" in day_stats["none"],
              day_stats["none"])
        check("日期块只写每项中没中，不写首选/复式全中",
              "已结算 5 场" in day_stats["stats"]
              and "延期/取消 2 场" in day_stats["stats"]
              and "待结算 1 场" in day_stats["stats"]
              and "胜平负 60%（5 场中 3 场）" in day_stats["stats"]
              and "让球胜平负 80%（5 场中 4 场）" in day_stats["stats"]
              and "总进球 40%（5 场中 2 场）" in day_stats["stats"]
              and "波胆 20%（5 场中 1 场）" in day_stats["stats"]
              and "半全场 40%（5 场中 2 场）" in day_stats["stats"]
              and all(k not in day_stats["stats"] for k in
                      ("首选", "复式覆盖", "五项全中",
                       "五项首选全中", "五项复式覆盖"))
              and "8 场有赛前锁定记录" in day_stats["stats"], day_stats["stats"])
        # 2026-12-18 用户口径：五项命中不再一律白色，按命中率高低上色。
        color_cls = pg.js("""(() => {
          const h = document.createElement('div');
          h.innerHTML = jcDayPlaysStatsHtml({date: "2026-12-15", n: 5, pending: 0,
            postponed: 0, with_snapshot: 5, covered: {},
            plays: [{key: "had", label: "胜平负", n: 5, hits: 3, rate: 0.6},
                    {key: "hhad", label: "让球胜平负", n: 5, hits: 4, rate: 0.8},
                    {key: "ttg", label: "总进球", n: 5, hits: 2, rate: 0.4},
                    {key: "crs", label: "波胆", n: 5, hits: 1, rate: 0.2},
                    {key: "hafu", label: "半全场", n: 5, hits: 2, rate: 0.4}],
            full: {n: 5, hits: 0, rate: 0}, full_top: {n: 5, hits: 0, rate: 0}});
          return [...h.querySelectorAll('.five-stat')].map(x => x.className)
            .map(c => c.replace('five-stat', '').trim());
        })()""")
        check("五项命中按命中率上色",
              color_cls == ["ok", "ok", "warn", "bad", "warn"], color_cls)
        pg.js("document.querySelector('#jc-post-test')?.remove(); 1")
        # 默认首屏是最新几天；新日期可能还没有五项记录。筛到有回放的比赛日取样本，
        # 再清掉筛选继续后面的默认列表检查。
        pg.set_value("#h-date", "2026-12-09")
        pg.wait("""(() => {
          const cs=[...document.querySelectorAll('#history-out details.card')];
          return cs.length && cs.every(c=>c.dataset.date==='2026-12-09')
            && !!document.querySelector('#history-out .five-wrap');
        })()""", 20)
        five = pg.js("document.querySelector('#history-out details.card .five-wrap')?.textContent || ''")
        five_basis = pg.js("""(() => {
          const w=document.querySelector('#history-out .five-wrap');
          return w ? (w.closest('details')?.querySelector('.five-basis')?.textContent || '') : '';
        })()""")
        check("历史卡显示五项回放与打勾口径",
              "五项玩法概率" in five
              and ("按最终赔率倒推" in five or "赛前锁定" in five)
              and "复式覆盖" not in five
              and ("✓" in five or "✗" in five), five[-220:])
        # 不止五项后面的 ✓/✗ 汇总标签：概率选项本身也要勾出赛前推荐项，
        # 历史复算日期（没有 T-30 定版）同样适用。
        hist_marks = pg.js("""(() => {
          const w=document.querySelector('#history-out .five-wrap');
          return w ? [...w.querySelectorAll('.prob.hit .lbl,.five-chip.hit>span:first-child')]
            .map(x=>x.textContent.replace(/\\s+/g,'').replace('✓','')) : [];
        })()""")
        check("历史复算卡也勾选推荐选项", len(hist_marks) >= 2, hist_marks)
        pg.set_value("#h-date", "")
        pg.wait("document.querySelectorAll('#history-out details.card').length === 20", 20)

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
        team_color = pg.js("""(() => {
          const el = document.querySelector('#history-out .hist-day-cards>.card .teams .vs');
          if (!el) return null;
          const probe = document.createElement('span');
          probe.style.color = 'var(--acc)';
          document.body.appendChild(probe);
          const want = getComputedStyle(probe).color;
          probe.remove();
          return {got: getComputedStyle(el).color, want};
        })()""")
        check("历史竞彩队名改成强调蓝（不再是白色）",
              bool(team_color) and team_color["got"] == team_color["want"]
              and team_color["got"] != "rgb(230, 233, 239)", team_color)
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
                .some(b => b.textContent.includes('正好落在小概率一侧'))""")))
        pg.shot("/tmp/jch-date-filter.png")

        # 2026-12-09 有两场体彩没开售胜平负（拜仁/比利亚雷亚尔）：
        # 卡片头只留联赛/比分；缺赔率的原因放在展开内容里，不能笼统写「缺收盘赔率」。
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
            return !t.includes('无胜平负赔率') && !t.includes('缺收盘赔率');
          });
        })()""", 20)
        check("未开售胜平负的场次卡片头不显示缺赔率小标签", bool(no_had),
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
        # 2026-12-17 用户口径：缺数据只显示「无」，不写上游/抓取这类解释。
        check("无五项回放时只显示无",
              "数据" in no_had_body and "无" in no_had_body
              and all(k not in no_had_body for k in
                      ("上游", "没有开售胜平负", "不是抓取遗漏", "无法回放")),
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
        check("首卡有日期/比分/主客队",
              bool(first) and len(first["date"]) == 10
              and first["result"] in ("3", "1", "0")
              and bool(re.search(r"\d+:\d+", first["txt"])), first)
        # 2026-12-16 用户要求：卡片头只留联赛/比分/市场热门，去掉技术小标签。
        check("首卡保留赔率最看好并去掉赛果/模型小标签",
              bool(first) and "赔率最看好" in first["txt"]
              and not any(k in first["txt"] for k in
                          ("FT", "历史回放", "MARKET", "赛果",
                           "五项定版", "市场模型", "未中")), first)
        # 2026-12-16 用户要求：五项命中情况从半全场下面移到卡片头，
        # 市场热门下面换一行，不展开也能快速看。
        head_eval = pg.js("""(() => {
          const c = [...document.querySelectorAll('#history-out details.card')]
            .find(x => x.querySelector('summary .hist-eval-line'));
          const line = c && c.querySelector('summary .hist-eval-line');
          if (!line) return null;
          return {
            txt: line.textContent.replace(/\\s+/g,' ').trim(),
            basis: getComputedStyle(line).flexBasis,
            inBody: !!document.querySelector('#history-out details.card .bd .hist-eval-line')
          };
        })()""")
        check("五项命中在卡片头市场热门下面换行显示",
              bool(head_eval) and head_eval["basis"] == "100%"
              and not head_eval["inBody"]
              and "胜平负" in head_eval["txt"]
              and ("✓" in head_eval["txt"] or "✗" in head_eval["txt"]),
              head_eval)
        check("历史卡不再加载队徽图片（省外部请求）",
              pg.js("document.querySelectorAll('#history-out details.card img').length") == 0)
        mc = pg.js("""(() => {
          const cs=[...document.querySelectorAll('#history-out details.card')];
          const withColor=cs.filter(c=>c.classList.contains('hist-mc'));
          return {n:cs.length, colored:withColor.length,
                  bad:cs.filter(c=>{
                    const v=getComputedStyle(c).getPropertyValue('--mc').trim();
                    return c.classList.contains('hist-mc') !== !!v;
                  }).length,
                  inset:withColor.every(c=>getComputedStyle(c).boxShadow.includes('inset'))};
        })()""")
        check("历史卡联赛色条只走本地 CSS",
              mc["bad"] == 0 and mc["inset"], mc)

        pg.js("document.querySelector('#history-out details.card').open = true; 1")
        body = pg.js("document.querySelector('#history-out details.card .bd').textContent")
        check("展开后显示竞彩赔率块", "竞彩赔率" in body and "比赛前最终赔率" in body, body[:200])
        check("市场块明确标记不是模型",
              "不是模型预测" in body and "换算" in body and "平均返还比例" in body
              and "长期平均每投 100 元" in body and "去水" not in body, body[:400])
        # 欧赔：赛前实时抓到的 500 平均欧赔要落存档，变成历史后仍能看到；
        # 没存档的场次显示「–」，不能拿竞彩收盘价冒充。
        eu_ui = pg.js("""(() => {
          const c=document.querySelector('#history-out details.card');
          const row=[...(c?c.querySelectorAll('.bd .row'):[])]
            .find(x=>(x.querySelector('.k')?.textContent||'').includes('欧洲平均赔率'));
          return {has:!!row, txt:(row?.textContent||'').replace(/\\s+/g,' ').trim()};
        })()""")
        check("历史卡有欧洲平均赔率行", bool(eu_ui["has"]), eu_ui)
        check("历史卡欧赔写清来源或没有存档留–",
              ("欧洲平均赔率" in eu_ui["txt"]) or ("–" in eu_ui["txt"]), eu_ui)
        try:
            with urllib.request.urlopen(BASE + "/api/jc/history?page=1&page_size=1",
                                        timeout=20) as r:
                first_api = (json.load(r).get("data") or [{}])[0]
            want_eu = first_api.get("eu")
        except Exception as e:
            want_eu = None
            check("历史接口欧赔字段可读", False, e)
        if want_eu:
            vals = [f"{float(want_eu[k]):.2f}" for k in ("h", "d", "a")]
            check("历史卡欧赔三项与接口存档一致",
                  all(v in eu_ui["txt"] for v in vals), (vals, eu_ui["txt"]))
        else:
            check("首条历史无欧赔存档时显示–（不冒充）", "–" in eu_ui["txt"], eu_ui["txt"])
        check("展开后显示模型块",
              ("数据模型" in body or "市场赔率模型" in body or "历史回放" in body),
              body[:400])
        has_model = pg.js("document.querySelector('#history-out details.card').dataset.model === '1'")
        if has_model:
            check("真实预测记录仍保留当时预测/对应方式",
                  "当时真实预测" in body and "对应方式" in body
                  and "AI 分析方向" in body, body[:500])
        else:
            # 没有真实模型的场次用收盘回放补五项；说明必须写清来源，
            # 样本从上面筛出的 2026-12-09 卡上取（首屏当天不一定有回放）。
            check("市场回放说明来源（按最终赔率倒推）",
                  "按最终赔率倒推" in (five_basis or ""), five_basis[:500])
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

        # 短名：皇马 -> 皇家马德里（不能只靠子序列，别名表兜底）
        pg.js("""(() => {
          const q = document.getElementById('h-q');
          q.value = '皇马';
          q.dispatchEvent(new Event('input', {bubbles: true}));
          return 1;
        })()""")
        kw_rm = pg.wait("""(() => {
          const cs=[...document.querySelectorAll('#history-out details.card')];
          return cs.length && cs.every(c=>c.textContent.includes('皇家马德里'));
        })()""", 15)
        check("关键词=皇马（中文短名）卡片已过滤", bool(kw_rm),
              pg.js("document.getElementById('h-total').textContent"))

        # 英文：Barcelona -> 巴塞罗那
        pg.js("""(() => {
          const q = document.getElementById('h-q');
          q.value = 'Barcelona';
          q.dispatchEvent(new Event('input', {bubbles: true}));
          return 1;
        })()""")
        kw_en = pg.wait("""(() => {
          const cs=[...document.querySelectorAll('#history-out details.card')];
          return cs.length && cs.every(c=>c.textContent.includes('巴塞罗那'));
        })()""", 15)
        check("关键词=Barcelona（英文）卡片已过滤", bool(kw_en),
              pg.js("document.getElementById('h-total').textContent"))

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
        caret = pg.js("""(() => {
          const c = document.querySelector(
            '#history-out details.sfc-issue summary .caret');
          if (!c) return null;
          return {txt: c.textContent.trim(), color: getComputedStyle(c).color};
        })()""")
        check("胜负14期卡有白色右三角展开图标",
              bool(caret) and caret["txt"] == "▶"
              and caret["color"] == "rgb(230, 233, 239)", caret)
        total_txt = pg.js("document.getElementById('h-total').textContent")
        check("胜负14场期数与接口一致",
              api_total is not None and f"共 {api_total} 期" in (total_txt or ""), (total_txt, api_total))
        check("胜负14场分类也显示关键词搜索、保留日期",
              pg.js("""!document.getElementById('h-q-fld').hidden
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

        # 胜负14场也能按期内球队搜索：短名 / 英文都走同一套扩词。
        def _sfc_search_total(q):
            try:
                with urllib.request.urlopen(
                        BASE + "/api/sfc/issues?page=1&page_size=20&q="
                        + urllib.parse.quote(q), timeout=20) as r:
                    return (json.load(r) or {}).get("total")
            except Exception:
                return None

        sfc_rm_total = _sfc_search_total("皇马")
        pg.js("""(() => {
          const q = document.getElementById('h-q');
          q.value = '皇马';
          q.dispatchEvent(new Event('input', {bubbles: true}));
          return 1;
        })()""")
        sfc_rm_ok = pg.wait(
            "document.getElementById('h-total').textContent.includes(%s)"
            % json.dumps("共 %s 期" % sfc_rm_total if sfc_rm_total else "共"), 20)
        check("胜负14关键词=皇马（短名）可搜", bool(sfc_rm_ok and sfc_rm_total),
              (sfc_rm_total, pg.js("document.getElementById('h-total').textContent")))
        pg.js("document.querySelector('#history-out details.sfc-issue').open = true; 1")
        sfc_rm_body = pg.wait("""(() => {
          const b = document.querySelector('#history-out details.sfc-issue .bd');
          return !!b && b.textContent.includes('皇马');
        })()""", 10)
        check("胜负14皇马搜索结果展开含皇马", bool(sfc_rm_body))

        sfc_en_total = _sfc_search_total("Real Madrid")
        pg.js("""(() => {
          const q = document.getElementById('h-q');
          q.value = 'Real Madrid';
          q.dispatchEvent(new Event('input', {bubbles: true}));
          return 1;
        })()""")
        sfc_en_ok = pg.wait(
            "document.getElementById('h-total').textContent.includes(%s)"
            % json.dumps("共 %s 期" % sfc_en_total if sfc_en_total else "共"), 20)
        check("胜负14关键词=Real Madrid（英文）可搜",
              bool(sfc_en_ok and sfc_en_total == sfc_rm_total),
              (sfc_en_total, sfc_rm_total))

        # 清空关键词，恢复全量视图给后面的复盘断言用。
        pg.js("""(() => {
          const q = document.getElementById('h-q');
          q.value = '';
          q.dispatchEvent(new Event('input', {bubbles: true}));
          return 1;
        })()""")
        full_ok = pg.wait(
            "document.getElementById('h-total').textContent.includes(%s)"
            % json.dumps("共 %s 期" % api_total if api_total else "共"), 20)
        check("清空胜负14关键词恢复全量", bool(full_ok),
              pg.js("document.getElementById('h-total').textContent"))
        # 胜负14只展示自己的：不再嵌竞彩预测卡 / 竞彩市场块
        check("胜负14场不再混入竞彩预测卡",
              pg.js("document.querySelectorAll('#history-out .sfc-preds').length") == 0)
        sfc_text = pg.js("document.querySelector('#history-out').textContent || ''")
        check("胜负14场不含竞彩市场/逐场模型字样",
              "竞彩市场" not in sfc_text and "逐场模型" not in sfc_text, sfc_text[:200])
        # 2026-12-11 用户口径：历史页不再单独放“上一期复盘”卡，
        # 复盘直接进每一期的已出赛果卡。
        check("历史页不再单独放上一期复盘卡",
              pg.js("document.querySelectorAll('#history-out #sfc-latest').length") == 0)
        check("复盘内容放进可折叠期卡",
              pg.js("""(() => {
                // 正文默认延迟渲染；测试先把期卡正文补齐再断言。
                document.querySelectorAll('#history-out details.sfc-issue')
                  .forEach(fillLazyDetail);
                return document.querySelectorAll(
                  '#history-out details.sfc-issue .sfc-review-item.miss').length > 0;
              })()"""))
        check("桌面端历史期卡无横向溢出",
              pg.js("document.documentElement.scrollWidth <= window.innerWidth + 1"),
              pg.js("[document.documentElement.scrollWidth, window.innerWidth]"))

        # 历史期卡里的“本期复式”：按赛前收盘赔率回算的票面，只核对命中场数。
        first_bt = (sfc_data[0].get("backtest") or {}) if sfc_data else {}
        check("回测摘要不返回奖金金额", "prize_amount" not in first_bt)
        if first_bt.get("status") == "ready":
            check("首期历史卡有本期复式与14场票面",
                  pg.js("""(() => {
                    const b = document.querySelector(
                      '#history-out details.sfc-issue .sfc-backtest');
                    return !!b && b.textContent.includes('本期复式')
                      && b.querySelectorAll('.sfc-ticket-chip').length === 14;
                  })()"""), first_bt.get("issue"))
            want_src = str(first_bt.get("source_label") or "")
            if "pinnacle" in want_src.lower() or "庄家" in want_src:
                want_src = "赛前收盘赔率"
            check("回测复式标注赔率来源与票面金额",
                  pg.js("""(() => {
                    const b = document.querySelector(
                      '#history-out details.sfc-issue .sfc-backtest');
                    return !!b && b.textContent.includes(%s)
                      && b.textContent.includes('注 / ¥');
                  })()""" % json.dumps(want_src)),
                  want_src)
            if first_bt.get("actual_hits") is not None:
                check("回测复式显示实际命中场数",
                      "实际命中 %s/14" % first_bt["actual_hits"]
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

        # 逐场复盘来自后端 sfc_match_reviews：只展开没兜住的场次，讲清为什么输。
        first_issue = str(sfc_data[0].get("issue") or "") if sfc_data else ""
        if first_issue == "26181":
            check("首期历史卡复盘标题写明输在哪",
                  pg.js("""(() => {
                    const d = document.querySelector('#history-out details.sfc-issue');
                    return !!d && d.textContent.includes('复盘 · 输在哪');
                  })()"""))
            got_miss = pg.js("""(() => {
                const d = document.querySelector('#history-out details.sfc-issue');
                return d ? d.querySelectorAll('.sfc-review-item.miss').length : 0;
              })()""")
            check("首期历史卡复盘3场输因", got_miss == 3, got_miss)
            check("复盘写清票面选择与输因",
                  pg.js("""(() => {
                    const d = document.querySelector('#history-out details.sfc-issue');
                    const it = d && d.querySelector('.sfc-review-item.miss');
                    if (!it) return false;
                    const prose = it.querySelector('.prose');
                    const hint = (it.querySelector('.hint')?.textContent || '')
                      .replace(/\\s+/g, ' ');
                    return /比分 \\d+:\\d+ · 赛前 [310] · 赛后 [310]/.test(hint)
                      && (prose?.textContent.trim().length || 0) >= 40;
                  })()"""))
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
              "公布于" in und_txt and "版本 v3" in und_txt and "赛前锁定" in und_txt,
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

        # 复盘已生成、其中一场官方彩果为 *：标注延期，不能算错，也不能打 ✗。
        post_matches = [{"match_no": i, "home": "主队%d" % i, "away": "客队%d" % i,
                         "actual_result": "3", "actual_score": "2:1",
                         "review_type": "ok", "ticket_selection_labels": "3",
                         "top_pick_label": "主胜"} for i in range(1, 15)]
        post_matches[9].update({"actual_result": None, "actual_score": None,
                                "review_type": "postponed"})
        post_ticket = {
            "notes": 14, "cost": 28, "n_double": 0, "n_triple": 0, "n_single": 14,
            "expected_hits": 9, "review_basis": "official", "actual_hits": None,
            "odds_src": "official", "official_version": 3,
            "per_match": [{"match_no": i, "k": 1, "selection": ["3"]}
                          for i in range(1, 15)],
            "review_note": "第 10 场官方彩果为延期/取消，票面不判对错。",
            "settle": {"actual_hits": None, "prize_level": None,
                       "prize_amount": None, "settled": False,
                       "reason": "含延期场次，未结算"},
        }
        post_fake = {"latest": {
            "issue": "26181", "status": "ready", "official": off_fake,
            "sale_end": "2026-12-10 22:00:00", "draw_time": "2026-12-11 20:00:00",
            "ticket": post_ticket, "matches": post_matches,
            "stats": {}, "facts_coverage": {}}}
        pg.js("""(() => {
            const w = document.createElement('div');
            w.id = 'review-post-test';
            w.innerHTML = renderSfcLatest(%s);
            document.body.appendChild(w);
            return 1;
        })()""" % json.dumps(post_fake, ensure_ascii=False))
        post_rev_txt = pg.js("document.querySelector('#review-post-test')?.textContent || ''")
        check("复盘里的延期场标成延期且不计对错",
              "第 10 场官方彩果为延期/取消" in post_rev_txt
              and "延期 1" in post_rev_txt, post_rev_txt[:260])
        check("复盘延期场的票面 chip 不打勾叉",
              pg.js("""(() => {
                const c = document.querySelectorAll(
                  '#review-post-test .sfc-ticket-chips .sfc-ticket-chip')[9];
                return !!c && !c.classList.contains('hit')
                  && !c.classList.contains('miss') && !c.querySelector('.mark');
              })()"""))
        pg.js("document.querySelector('#review-post-test')?.remove(); 1")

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
              "模型全中概率" in fake_txt and "进球预期" in fake_txt
              and "赛事盘补位" in fake_txt, fake_txt[:220])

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

        # 一期一张可折叠卡：summary 只给赛事盘对错，默认收起。
        # 最新几期可能没有赛前赔率/票面（赛事盘只能是「–」），
        # 用页内真正带对错的卡做格式断言，找不到才算失败。
        check("胜负14场每期一张可折叠卡且默认收起",
              pg.js("""(() => {
                const ds=[...document.querySelectorAll('#history-out details.sfc-issue')];
                const d=ds.find(x=>{
                  const tags=x.querySelectorAll('.sfc-hheads .tag');
                  if (tags.length !== 1) return false;
                  const t=tags[0].textContent;
                  return /(赛事盘|票面)/.test(t) && t.includes('✓') && t.includes('✗')
                    && !t.includes('已判') && !t.includes('对 ') && !t.includes('错 ');
                });
                return !!d && d.tagName === 'DETAILS' && d.open === false;
              })()"""))
        # 票面/对错用一条回测已就绪的期做样本（逐场选号来自 backtest.face）
        sfc_ref = next((x for x in sfc_data
                        if (x.get("backtest") or {}).get("status") == "ready"
                        and (x.get("backtest") or {}).get("face")), None)
        ref_issue = str((sfc_ref or {}).get("issue") or "")
        ref_card = "#history-out details.sfc-issue[data-issue=%s]" % json.dumps(ref_issue)
        check("找到回测已就绪的历史期卡", bool(ref_issue), ref_issue)
        n_rows = pg.js("""(() => {
          const d = document.querySelector(%s);
          if (d) fillLazyDetail(d);   // 正文延迟渲染，先补齐再数行
          return d ? d.querySelectorAll('.rtable tbody tr').length : 0;
        })()""" % json.dumps(ref_card))
        want_rows = len((sfc_ref or {}).get("matches") or [])
        check("胜负14场回测期明细行数=本期场数", want_rows > 0 and n_rows == want_rows,
              (n_rows, want_rows))
        pg.js("document.querySelector(%s).open = true; 1" % json.dumps(ref_card))
        opened = pg.js("document.querySelector(%s)?.querySelector('.bd')?.textContent || ''"
                       % json.dumps(ref_card))
        check("展开后复盘/明细可见且赛事盘不重复",
              "赛事盘" not in opened and "复盘" in opened and "明细" in opened, opened[:200])
        check("明细列顺序=场次/对阵/比分/赛前/赛后（历史不显示欧赔）",
              pg.js("""(() => {
                const d = document.querySelector(%s);
                const ths = d ? [...d.querySelectorAll('.rtable thead th')].map(x => x.textContent.trim()) : [];
                return ths.length === 5 && ths[0] === '场次' && ths[1] === '对阵'
                  && ths[2] === '比分' && ths[3] === '赛前' && ths[4] === '赛后'
                  && !ths.some(x => x.includes('欧赔'));
              })()""" % json.dumps(ref_card)))
        check("明细不再显示欧赔列",
              pg.js("""(() => {
                const d = document.querySelector(%s);
                return !!d && !d.querySelector('td[data-label="欧赔"]')
                  && !d.textContent.includes('欧赔');
              })()""" % json.dumps(ref_card)))
        # 2026-12-11 用户口径：对错按 14 场复式票面算，✓+✗ 必须等于 14；
        # 选号/赛果一律用官方 310，明细每场都要带比分。
        stat = pg.js("document.querySelector(%s)?.querySelector('.sfc-hheads .tag')?.textContent || ''"
                     % json.dumps(ref_card))
        nums = [int(x) for x in re.findall(r'[✓✗]\s*(\d+)', stat or '')]
        act = (sfc_ref or {}).get("backtest", {}).get("actual_hits")
        check("回测票面对错合计=14", len(nums) == 2 and sum(nums) == 14, stat)
        check("回测票面对错=实际命中/未中",
              act is not None and nums == [act, 14 - act], (nums, act, stat))
        check("明细赛果全部用官方310",
              pg.js("""(() => {
                const d = document.querySelector(%s);
                const v = d ? [...d.querySelectorAll('.rtable tbody tr')].map(tr =>
                  tr.querySelector('td[data-label="赛后"]')?.textContent.trim() || '') : [];
                return v.length === 14 && v.every(x => ['3', '1', '0'].includes(x));
              })()""" % json.dumps(ref_card)))
        check("明细每场都有比分",
              pg.js("""(() => {
                const d = document.querySelector(%s);
                const v = d ? [...d.querySelectorAll('.rtable tbody tr')].map(tr =>
                  tr.querySelector('td[data-label="比分"]')?.textContent.trim() || '') : [];
                return v.length === 14 && v.every(x => /^\\d+:\\d+$/.test(x));
              })()""" % json.dumps(ref_card)))
        check("明细票面只写310且每场都有对错",
              pg.js("""(() => {
                const d = document.querySelector(%s);
                const rows = d ? [...d.querySelectorAll('.rtable tbody tr')] : [];
                return rows.length === 14 && rows.every(tr => {
                  const pk = tr.querySelector('td[data-label="赛前"] .pk');
                  return !!pk && /^[310]+$/.test(pk.textContent.trim())
                    && (pk.classList.contains('hit') || pk.classList.contains('miss'));
                });
              })()""" % json.dumps(ref_card)))
        check("展开后不再出现模型头/庄家盘名词",
              pg.js("""(() => {
                const d = document.querySelector(%s);
                const txt = d ? d.textContent : '';
                return !['prob头', 'λ头', 'LLM头', '庄家盘', 'Pinnacle', '已判', '✅', '❌'].some(w => txt.includes(w));
              })()""" % json.dumps(ref_card)))
        # 有停售前原票的期：页头 ✓/✗、明细「赛前」、复盘必须同源。
        # 26184 曾出现页头“对3错8未出3”、复盘“错5场”、赛前 3 个「–」，
        # 根因是历史卡退回体彩盘 + 复盘另算收盘赔率票。
        # 只挑已开奖的原票期：未开奖的期还有「未出」场次，
        # 页头和明细本来就不会给未出赛果打 ✓/✗，不能拿它验完整票面。
        sfc_off = next((x for x in sfc_data
                        if (x.get("official") or {}).get("face") and x.get("drawn")), None)
        if sfc_off:
            off_card = "#history-out details.sfc-issue[data-issue=%s]" % json.dumps(
                str(sfc_off["issue"]))
            off_tag = pg.js(
                "document.querySelector(%s)?.querySelector('.sfc-hheads .tag')?.textContent || ''"
                % json.dumps(off_card))
            off_nums = [int(x) for x in re.findall(r'[✓✗]\s*(\d+)', off_tag or '')]
            check("原票期页头按票面计对错",
                  "票面" in off_tag and len(off_nums) == 2 and sum(off_nums) == 14,
                  off_tag)
            pg.js("document.querySelector(%s).open = true; 1" % json.dumps(off_card))
            off_ok = pg.js("""(() => {
                const d = document.querySelector(%s);
                if (!d) return false;
                const bd = d.querySelector('.bd');
                const pk = [...d.querySelectorAll(
                  '.rtable tbody tr td[data-label="赛前"] .pk')];
                return !!bd && bd.textContent.includes('当时公布给会员的票')
                  && pk.length === 14 && pk.every(x =>
                    /^[310]+$/.test(x.textContent.trim())
                    && (x.classList.contains('hit') || x.classList.contains('miss')));
              })()""" % json.dumps(off_card))
            check("原票期明细14场赛前全部有选号", off_ok)
            check("原票期不显示回测复式",
                  pg.js("document.querySelector(%s)?.querySelector('.sfc-backtest') === null"
                        % json.dumps(off_card)))
        # 官方彩果 *（取消/延期）：标注延期，不能算已出赛果，也不能标成 ✗。
        sfc_post = next((x for x in sfc_data
                         if any(m.get("postponed") for m in (x.get("matches") or []))), None)
        if sfc_post:
            post_card = "#history-out details.sfc-issue[data-issue=%s]" % json.dumps(
                str(sfc_post["issue"]))
            post_sum = pg.js("document.querySelector(%s)?.querySelector('summary')?.textContent || ''"
                             % json.dumps(post_card))
            check("延期期页头标出延期场数",
                  f"延期 {sfc_post.get('postponed_count') or len(sfc_post['matches'])}" in post_sum
                  and f"{sfc_post['scored_count']}/{sfc_post['total_count']}" in post_sum,
                  post_sum[:200])
            pg.js("document.querySelector(%s).open = true; 1" % json.dumps(post_card))
            post_row = pg.js("""(() => {
                const d = document.querySelector(%s);
                const nos = %s;
                if (!d) return null;
                const tr = d.querySelectorAll('.rtable tbody tr')[nos - 1];
                if (!tr) return null;
                return {
                  after: tr.querySelector('td[data-label="赛后"]')?.textContent.trim() || '',
                  score: tr.querySelector('td[data-label="比分"]')?.textContent.trim() || '',
                  hit: [...tr.querySelectorAll('td[data-label="赛前"] .pk')].some(x =>
                    x.classList.contains('hit') || x.classList.contains('miss')),
                  text: tr.textContent || '',
                };
              })()""" % (json.dumps(post_card),
                         json.dumps(next(m["no"] for m in sfc_post["matches"]
                                         if m.get("postponed")))))
            check("延期场赛后写延期、比分不冒充官方彩果",
                  bool(post_row) and "延期" in post_row["after"]
                  and post_row["score"] == "–", post_row)
            check("延期场赛前不判对错", bool(post_row) and not post_row["hit"]
                  and "✗" not in post_row["text"], post_row)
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
        check("手机端日期块五项统计可见",
              "五项玩法命中情况" in
              (pg.js("document.querySelector('#history-out .hist-day .five-stats')?.textContent") or ""))
        check("手机端日期分组是大字",
              pg.js("""(() => {
                const b = document.querySelector('#history-out .hist-day-col b');
                return !!b && parseFloat(getComputedStyle(b).fontSize) >= 20;
              })()"""))
        pg.js("document.querySelector('#history-out details.card').open = true; 1")
        mb = pg.js("document.querySelector('#history-out details.card .bd').textContent") or ""
        check("手机端展开后模型块可见",
              ("数据模型" in mb or "市场赔率模型" in mb or "历史回放" in mb), mb[:200])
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
        check("手机端历史页不再单独放上一期复盘卡",
              pg.js("document.querySelectorAll('#history-out #sfc-latest').length") == 0)
        # 最新几期可能没有票面；挑页内真正带 14 场复式票的期卡来验证版式。
        has_chips = pg.js("""(() => {
            // 正文默认延迟渲染；先补齐所有期卡正文再找带 14 场票面的卡。
            document.querySelectorAll('#history-out details.sfc-issue')
              .forEach(fillLazyDetail);
            const d=[...document.querySelectorAll('#history-out details.sfc-issue')]
              .find(x=>x.querySelectorAll('.sfc-backtest .sfc-ticket-chip').length===14);
            if (!d) return false;
            d.open=true;
            return true;
          })()""")
        check("手机端找到带14场复式票的历史期卡", bool(has_chips))
        check("手机端本期复式与复盘在期卡内",
              pg.js("""(() => {
                const d=[...document.querySelectorAll('#history-out details.sfc-issue')]
                  .find(x=>x.querySelectorAll('.sfc-backtest .sfc-ticket-chip').length===14);
                if (!d) return false;
                const t = d.textContent || '';
                return t.includes('本期复式') && t.includes('复盘');
              })()"""))
        mobile_chips = pg.js("""(() => {
            const d=[...document.querySelectorAll('#history-out details.sfc-issue')]
              .find(x=>x.querySelectorAll('.sfc-backtest .sfc-ticket-chip').length===14);
            return d ? d.querySelectorAll('.sfc-backtest .sfc-ticket-chip').length : 0;
          })()""")
        check("手机端本期复式显示14场票面", mobile_chips == 14, mobile_chips)
        check("手机端期卡展开无横向溢出",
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
        # 2026-12-16 用户口径：历史明细不显示欧赔；比分/赛前/赛后必须不横滚就在首屏。
        check("手机端胜负14场明细不横滚且比分/赛果在首屏",
              pg.js("""(() => {
                const d = document.querySelector('#history-out details.sfc-issue[open]');
                const t = d && d.querySelector('.tscroll');
                const tr = t && t.querySelector('tbody tr');
                const last = tr && tr.querySelector('td[data-label="赛后"]');
                const score = tr && tr.querySelector('td[data-label="比分"]');
                if (!t || !tr || !last || !score) return false;
                const tb = t.getBoundingClientRect();
                return t.scrollWidth <= t.clientWidth + 1
                  && score.getBoundingClientRect().right <= tb.right + 1
                  && last.getBoundingClientRect().right <= tb.right + 1;
              })()"""))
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
