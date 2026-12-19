"""赛事页「高命中精选」UI 冒烟：PC 卡片/角标/点击进入预测页，手机端卡片收起但角标在。"""
import base64, datetime, json, re, subprocess, sys, time, urllib.request
import websocket

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
BASE = "http://127.0.0.1:8000"
results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(("PASS " if ok else "FAIL ") + name + ((" | " + str(detail)) if detail else ""))


def expected_jc_sale_end(business_date):
    """独立按官网规则算停售：周一至周五 22:00、周六、周日 23:00。
    返回页面上 fmtDate 的写法（MM-DD HH:MM）。"""
    try:
        d = datetime.date.fromisoformat(str(business_date or "")[:10])
    except ValueError:
        return None
    hh = 23 if d.weekday() >= 5 else 22
    return f"{d.month:02d}-{d.day:02d} {hh:02d}:00"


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
        dl = pg.js("""(() => {
          paintJcDeadline();
          const items=[...document.querySelectorAll('#jc-dl-body .item')];
          const day=currentJcDay()||{};
          return {
            labels:items.map(x=>(x.querySelector('.k')?.textContent||'').trim()),
            texts:items.map(x=>x.textContent.replace(/\\s+/g,' ').trim()),
            businessDate:day.business_date||null
          };
        })()""")
        expect = expected_jc_sale_end((dl or {}).get("businessDate"))
        check("截止条第一格是竞彩停售（官网销售时间，非最后一场开球）",
              bool(dl) and len(dl.get("labels") or []) == 2
              and "竞彩停售" in dl["labels"][0]
              and "下一场截止" in dl["labels"][1]
              and "胜负14" not in (dl["texts"][0] if dl.get("texts") else "")
              and bool(dl.get("businessDate")) and dl["businessDate"] in dl["texts"][0]
              and bool(expect) and expect in dl["texts"][0], (dl, expect))
        second = (dl.get("texts") or ["", ""])[1] if dl else ""
        check("下一场截止显示可读时间（不是原始时间戳）",
              bool(re.search(r"\d{2}-\d{2} \d{2}:\d{2}", second or ""))
              and not re.search(r"\d{13}", second or ""), second)
        ends = pg.js("""({sat:jcDaySaleEnd({business_date:'2026-12-19'}),
                          mon:jcDaySaleEnd({business_date:'2026-12-21'})})""")
        check("竞彩停售工作日22:00、周末23:00",
              ends == {"sat": "2026-12-19 23:00:00", "mon": "2026-12-21 22:00:00"}, ends)
        meta_txt = pg.js("document.querySelector('#jc-meta').textContent.replace(/\\s+/g,' ').trim()")
        check("状态栏只留更新时间（无场次数/缓存）",
              "更新" in (meta_txt or "") and "共" not in (meta_txt or "")
              and "缓存" not in (meta_txt or ""), meta_txt)
        pg.wait("(() => {const i=document.querySelector('#jc-out tbody tr .lg-ico');"
                "return !i || (i.complete && i.naturalWidth>0);})()", 10)
        navs = pg.js("[...document.querySelectorAll('nav button[data-tab]')].map(b=>b.textContent.trim())")
        check("菜单显示竞彩/胜负14场", "竞彩" in navs and "胜负14场" in navs and "体彩" not in "".join(navs), navs)
        check("客服按钮是耳机客服图标",
              pg.js("(() => {const i=document.querySelector('#cs-btn img');"
                    "return !!i && i.getAttribute('src').indexOf('cs-support.svg')>=0"
                    " && i.complete && i.naturalWidth>0;})()"),
              pg.js("document.querySelector('#cs-btn img')?.getAttribute('src')"))
        theme = pg.js("""(() => {
          const ms=currentJcDay()?.matches||[];
          const rows=[...document.querySelectorAll('#jc-out tbody tr')];
          const r=rows[0], m=ms[0], img=r?.querySelector('.lg-ico');
          return {
            n:ms.length, rows:rows.length,
            withColor:ms.filter(x=>x.league_color).length,
            colored:rows.filter(x=>x.classList.contains('jc-mc')).length,
            tagged:rows.filter(x=>x.querySelector('.lg-tag')).length,
            firstColor:(m?.league_color||'').toUpperCase(),
            firstVar:(r?getComputedStyle(r).getPropertyValue('--mc').trim():'').toUpperCase(),
            firstLogo:img?.getAttribute('src')||null,
            firstLogoLoaded:!img || (img.complete && img.naturalWidth>0),
            firstDot:!!r?.querySelector('.lg-dot')
          };
        })()""")
        check("每场都有联赛专属色条",
              theme["colored"] == theme["withColor"] == theme["n"], theme)
        check("每场都有联赛小图标或色点",
              theme["tagged"] == theme["n"] and theme["rows"] == theme["n"]
              and (bool(theme["firstLogo"]) or theme["firstDot"]), theme)
        check("行首色条直接使用上游 backColor",
              bool(theme["firstColor"]) and theme["firstColor"] == theme["firstVar"], theme)
        check("联赛图标走本地静态地址且已加载",
              not theme["firstLogo"] or
              (theme["firstLogo"].startswith("/league-logos/")
               and theme["firstLogo"].endswith(".png")
               and theme["firstLogoLoaded"]), theme)
        # 欧赔独立一格，但顺序必须在让球后面（让胜在上面），并标主胜/平/客胜；
        # 字体与竞彩主胜/平/客胜一致，没抓到的场次写「欧 –」不冒充。
        eu = pg.js("""(() => {
          const ms=currentJcDay()?.matches||[];
          const rows=[...document.querySelectorAll('#jc-out tbody tr')];
          const ths=[...document.querySelectorAll('#jc-out thead th')].map(x=>x.textContent.trim());
          let bad=0, noCell=0, shown=0, orderBad=0, labelBad=0, fontBad=0;
          rows.forEach((r,i) => {
            const m=ms[i]||{};
            const td=r.querySelector('td[data-label="欧赔"]');
            if (!td) { noCell++; return; }
            const hhadTd=r.querySelector('td[data-label="让球胜平负"]');
            const cells=[...r.cells];
            if (!hhadTd || cells.indexOf(hhadTd) > cells.indexOf(td)) orderBad++;
            const tag=td.querySelector('.eu-tag');
            if (m.eu && m.eu.h != null) {
              shown++;
              const vals=[...td.querySelectorAll('.jc-eu .odd .o-odds')]
                .map(x=>x.textContent.trim());
              const want=[m.eu.h,m.eu.d,m.eu.a].map(v=>Number(v).toFixed(2));
              const labels=[...td.querySelectorAll('.jc-eu .odd .o-k')]
                .map(x=>x.textContent.trim());
              if (!tag || vals.join('|') !== want.join('|')) bad++;
              if (labels.join('|') !== '胜|平|负') labelBad++;
              const hadOdd=r.querySelector('td[data-label="胜平负"] .odd .o-odds');
              const euOdd=td.querySelector('.jc-eu .odd .o-odds');
              const hadLab=r.querySelector('td[data-label="胜平负"] .odd .o-k');
              const euLab=td.querySelector('.jc-eu .odd .o-k');
              if (hadOdd && euOdd && hadLab && euLab) {
                const cs=x=>getComputedStyle(x);
                if (cs(hadOdd).fontSize !== cs(euOdd).fontSize
                    || cs(hadOdd).fontWeight !== cs(euOdd).fontWeight
                    || cs(hadLab).fontSize !== cs(euLab).fontSize) fontBad++;
              }
            } else {
              if (!/欧\\s*–/.test(td.textContent) || tag) bad++;
            }
          });
          return {n:ms.length, rows:rows.length, withEu:ms.filter(m=>m.eu).length,
                  shown, bad, noCell, orderBad, labelBad, fontBad, ths};
        })()""")
        check("竞彩页有独立欧赔列且带「欧」标记",
              eu["ths"].count("欧赔") == 1 and eu["noCell"] == 0, eu)
        check("欧赔逐场与接口一致、没数据写「欧 –」",
              eu["bad"] == 0 and eu["shown"] == eu["withEu"]
              and eu["rows"] == eu["n"], eu)
        check("让球格排在欧赔前面（让胜在欧赔上面）", eu["orderBad"] == 0, eu)
        check("欧赔也标胜/平/负，字体与竞彩对齐",
              eu["labelBad"] == 0 and eu["fontBad"] == 0, eu)
        # 让球线必须压在让胜上方，不能落在赔率行下面。
        hl = pg.js("""(() => {
          const r=document.querySelector('#jc-out tbody tr');
          const td=r?.querySelector('td[data-label="让球胜平负"]');
          const line=td?.querySelector('.hind');
          const odd=td?.querySelector('.odds-jc .odd');
          if (!line || !odd) return null;
          return {lineBottom:+line.getBoundingClientRect().bottom.toFixed(1),
                  oddTop:+odd.getBoundingClientRect().top.toFixed(1)};
        })()""")
        check("让球线在让胜上方", bool(hl) and hl["lineBottom"] <= hl["oddTop"] + 1, hl)
        # 欧赔已经改成 500 的实时平均欧赔（不再靠 API-Football 预测快照）；
        # 页面必须把来源标出来，不能拿存档 Pinnacle 冒充实时源。
        src = pg.js("""(() => {
          const ms=currentJcDay()?.matches||[];
          const rows=[...document.querySelectorAll('#jc-out tbody tr')];
          let live=0, bad=0;
          rows.forEach((r,i) => {
            const e=(ms[i]||{}).eu;
            if (!e || e.source !== '500') return;
            live++;
            const td=r.querySelector('td[data-label="欧赔"]');
            if (!td || !td.textContent.includes('平均欧赔')) bad++;
          });
          return {live, bad, withEu: ms.filter(m=>m.eu).length};
        })()""")
        check("欧赔走500实时平均欧赔并标出来源",
              src["live"] > 0 and src["live"] == src["withEu"] and src["bad"] == 0, src)
        check("欧赔没有拿竞彩盘冒充",
              pg.js("""(() => {
                const ms=currentJcDay()?.matches||[];
                const rows=[...document.querySelectorAll('#jc-out tbody tr')];
                return rows.every((r,i) => {
                  const m=ms[i]||{};
                  const td=r.querySelector('td[data-label="欧赔"]');
                  if (!td) return false;
                  if (m.eu) return td.querySelectorAll('.jc-eu .odd .o-odds').length === 3;
                  return td.textContent.indexOf('@') < 0;
                });
              })()"""))
        check("竞彩胜平负/让球赔率不再带@前缀",
              pg.js("""(() => {
                const els=[...document.querySelectorAll(
                  '#jc-out td[data-label="胜平负"] .o-odds,' +
                  '#jc-out td[data-label="让球胜平负"] .o-odds')];
                return els.length > 0 && els.every(x => x.textContent.indexOf('@') < 0);
              })()"""))
        # 精选是按历史同赔区间算出来的，某些时段可能一场都不满足。
        # 没有精选时用当前销售日一场真实比赛造一张卡，专门验证卡片渲染接线；
        # 有精选就按真实数据测，不写库、不改接口。
        real_picks = pg.js("(jc.payload.picks||[]).length")
        if not real_picks:
            pg.js("""(() => {
              const d=currentJcDay();
              const m=(d?.matches||[]).find(x=>x.eu) || (d?.matches||[])[0];
              if (!m) return 0;
              jc.payload.picks=[{
                match_num:m.match_num, league:m.league, league_color:m.league_color,
                league_logo:m.league_logo, home:m.home, away:m.away, kickoff:m.kickoff,
                side_label:'主胜', odds:(m.had&&m.had.h)||2.0,
                tier:'A', tier_label:'高命中', hist_n:100, hist_rate:0.7,
                ci_low:0.6, ci_high:0.8, single:false, fixture_id:m.fixture_id
              }];
              renderJcPicks();
              renderJcMatches();   // 行内「精选」角标跟 picks 一起重画
              return 1;
            })()""")
        check("精选卡出现", bool(pg.wait("!!document.querySelector('#jc-picks .picks')", 15)),
              "真实精选 %s 张" % real_picks)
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
        pe = pg.js("""(() => {
          const p=(jc.payload.picks||[])[0]||{};
          const c=document.querySelector('#jc-picks .pick');
          const line=c?.querySelector('.p-eu');
          const eu=(jc.payload.days||[]).flatMap(d=>d.matches||[])
            .find(m=>m.match_num===p.match_num)?.eu;
          return {has:!!line,
                  vals:[...(line?line.querySelectorAll('b'):[])].map(x=>x.textContent.trim()),
                  want:eu?[eu.h,eu.d,eu.a].map(v=>Number(v).toFixed(2)):null,
                  src:line?.querySelector('.p-eu-src')?.textContent||''};
        })()""")
        check("精选卡欧赔与接口一致（无数据不显示空行）",
              (pe["want"] and pe["has"] and pe["vals"] == pe["want"]
               and "平均欧赔" in pe["src"])
              or (not pe["want"] and not pe["has"]), pe)
        pt = pg.js("""(() => {
          const p=(jc.payload.picks||[])[0]||{};
          const c=document.querySelector('#jc-picks .pick');
          const img=c?.querySelector('.lg-ico');
          return {color:(p.league_color||'').toUpperCase(),
                  varColor:(c?getComputedStyle(c).getPropertyValue('--mc').trim():'').toUpperCase(),
                  themed:!!c?.classList.contains('lg-themed'),
                  tag:!!c?.querySelector('.lg-tag'),
                  logo:img?.getAttribute('src')||null,
                  dot:!!c?.querySelector('.lg-dot')};
        })()""")
        check("精选卡也带联赛专属色与图标",
              pt["themed"] and pt["tag"] and bool(pt["color"])
              and pt["varColor"] == pt["color"]
              and (bool(pt["logo"]) or pt["dot"]), pt)
        check("精选卡单关角标数量 = 接口返回",
              pg.js("document.querySelectorAll('#jc-picks .single-badge').length") ==
              pg.js("(jc.payload.picks||[]).filter(p=>p.single).length") and
              pg.js("document.querySelectorAll('#jc-picks .single-note').length") == 0,
              (pg.js("document.querySelectorAll('#jc-picks .single-badge').length"),
               pg.js("document.querySelectorAll('#jc-picks .single-note').length")))
        # 角标只加在当前销售日里出现的精选场次上；精选可能来自别的销售日
        # （例如周末场），不能按全部 picks 断言必有一个角标。
        exp_badges = pg.js("""(() => {
          const cd=currentJcDay()||{matches:[]};
          const nums=new Set((cd.matches||[]).map(m=>m.match_num));
          return (jc.payload.picks||[]).filter(p=>nums.has(p.match_num)).length;
        })()""")
        badges = pg.js("document.querySelectorAll('#jc-out .pick-badge').length")
        picks = pg.js("(jc.payload.picks||[]).length")
        check("比赛行精选角标数量 = 当日精选", badges == exp_badges, (badges, exp_badges))
        # 角标只加在当前销售日里出现的精选场次上，所以 <= 精选总数
        check("角标数不超过精选数且都带提示",
              badges <= picks and pg.js("[...document.querySelectorAll('#jc-out .pick-badge')].every(b=>b.title.includes('同赔区间历史'))"), (badges, picks))
        exp_single = pg.js("(currentJcDay()?.matches||[]).reduce((n,m)=>n+(m.single_pools||[]).length,0)")
        got_single = pg.js("document.querySelectorAll('#jc-out .single-badge').length")
        check("单关赔率格数量 = 接口返回", (got_single or 0) == exp_single, (got_single, exp_single))
        check("单关角标提示写清单关玩法",
              pg.js("[...document.querySelectorAll('#jc-out .single-badge')].every(b=>b.title.startsWith('单关'))"))
        check("单关角标是红色",
              pg.js("(() => {const b=document.querySelector('#jc-out .single-badge');"
                    "return !b || getComputedStyle(b).color==='rgb(255, 95, 109)';})()"))
        pg.shot("/tmp/jc-picks-desktop.png")

        # 点首张卡 → 预测页 + 填入 fixture id（会员门槛在这里已被 ensureMember 拦，
        # 本测试 stub 成已登录会员，单独验证点击接线；门槛本身在会员测试覆盖）
        # 精选来自历史同赔场次，当前销售日里可能一个都没解析到 fixture_id，
        # 这时卡是 div、本来就不能点；用当前销售日的一场补一个 id 再渲染，
        # 保证无论数据如何都能测到「a.pick[data-fid] → 预测页」这根接线。
        link = pg.js("""(() => {
          const a=document.querySelector('#jc-picks a.pick[data-fid]');
          if (a) return {fid:a.dataset.fid};
          // 本地 fixture 没同步时（新销售日常见）用固定假 id，
          // 只验证 a[data-fid] → 预测页这根接线；预测请求本身不参与断言。
          const m=(jc.payload.days||[]).flatMap(d=>d.matches||[]).find(x=>x.fixture_id)
            || (jc.payload.days||[]).flatMap(d=>d.matches||[])[0];
          const p=(jc.payload.picks||[])[0];
          if (!m || !p) return null;
          p.fixture_id=m.fixture_id || 900001; renderJcPicks();
          return {fid:String(p.fixture_id)};
        })()""")
        check("精选卡点击接线可测", bool(link), link)
        if link:
            fid = link["fid"]
            pg.js("window.ensureMember = async () => ({ok: true}); 1")
            pg.js("document.querySelector('#jc-picks a.pick[data-fid]').click(); 1")
            ok = pg.wait(f"(document.getElementById('fid').value === '{fid}' && !document.getElementById('tab-predict').hidden)", 8)
            check("点精选卡进入预测页并载入 fixture", bool(ok),
                  pg.js("document.getElementById('fid')?.value"))
    finally:
        pg.close()


def mobile():
    pg = Page(9338, "/tmp/jc-picks-mobile", width=390, height=844, mobile=True)
    try:
        check("手机端盘口加载", bool(open_jc(pg)))
        md = pg.js("""(() => {
          paintJcDeadline();
          const items=[...document.querySelectorAll('#jc-dl-body .item')];
          const meta=document.querySelector('#jc-meta');
          const mr=meta.getBoundingClientRect();
          const dr=document.querySelector('#jc-dl').getBoundingClientRect();
          const bar=document.querySelector('#tab-jc .bar').getBoundingClientRect();
          const day=currentJcDay()||{};
          return {
            labels:items.map(x=>(x.querySelector('.k')?.textContent||'').trim()),
            texts:items.map(x=>x.textContent.replace(/\\s+/g,' ').trim()),
            businessDate:day.business_date||null,
            vis:items.map(x=>getComputedStyle(x).display !== 'none'),
            metaW:Math.round(mr.width), metaTxt:meta.textContent.replace(/\\s+/g,' ').trim(),
            metaBelow:mr.top >= dr.bottom - 1,
            metaRight:Math.round(mr.right), barRight:Math.round(bar.right),
            clipped:meta.scrollWidth > meta.clientWidth + 1,
            vw:innerWidth, docW:document.documentElement.scrollWidth
          };
        })()""")
        expect = expected_jc_sale_end((md or {}).get("businessDate"))
        check("手机端截止条是竞彩停售和下一场截止两格",
              bool(md) and len(md.get("vis") or []) == 2
              and all(md["vis"])
              and "竞彩停售" in (md.get("labels") or [""])[0]
              and "下一场截止" in (md.get("labels") or ["", ""])[1]
              and "胜负14" not in "".join(md.get("labels") or [])
              and bool(expect) and expect in (md.get("texts") or [""])[0], (md, expect))
        check("手机端更新时间完整可见且靠右",
              bool(md) and md["metaW"] >= 50
              and not md["clipped"]
              and md["metaRight"] <= md["barRight"] + 1
              and "更新" in md["metaTxt"] and md["docW"] <= md["vw"], md)
        check("手机端精选卡收起（首屏只留核心三样）",
              pg.wait("!!document.querySelector('#jc-out .rtable tbody tr')", 10) and
              pg.js("getComputedStyle(document.getElementById('jc-picks')).display") == "none",
              pg.js("document.getElementById('jc-picks') ? getComputedStyle(document.getElementById('jc-picks')).display : null"))
        mt = pg.js("""(() => {
          const ms=currentJcDay()?.matches||[];
          const rows=[...document.querySelectorAll('#jc-out tbody tr')];
          const r=rows[0], m=ms[0];
          return {n:ms.length,
                  colored:rows.filter(x=>x.classList.contains('jc-mc')).length,
                  tagged:rows.filter(x=>x.querySelector('.lg-tag')).length,
                  color:(m?.league_color||'').toUpperCase(),
                  varColor:(r?getComputedStyle(r).getPropertyValue('--mc').trim():'').toUpperCase(),
                  icon:!!r?.querySelector('.lg-ico, .lg-dot')};
        })()""")
        check("手机端也有联赛色条与图标",
              mt["colored"] == mt["n"] and mt["tagged"] == mt["n"] and mt["icon"]
              and bool(mt["color"]) and mt["color"] == mt["varColor"], mt)
        me = pg.js("""(() => {
          const ms=currentJcDay()?.matches||[];
          const rows=[...document.querySelectorAll('#jc-out tbody tr')];
          let worst=0, n=0, orderBad=0, labelBad=0;
          rows.forEach(r => {
            const had=r.querySelector('td[data-label="胜平负"]');
            const hhad=r.querySelector('td[data-label="让球胜平负"]');
            const td=r.querySelector('td[data-label="欧赔"]');
            if (!td) return;
            const cells=[...r.cells];
            if (!hhad || cells.indexOf(hhad) > cells.indexOf(td)) orderBad++;
            const labels=[...td.querySelectorAll('.jc-eu .odd .o-k')]
              .map(x=>x.textContent.trim());
            if (labels.join('|') !== '胜|平|负') labelBad++;
            const odds=[...had?.querySelectorAll('.odds-jc .odd') || []];
            const eus=[...td.querySelectorAll('.jc-eu .odd')];
            if (odds.length === 3 && eus.length === 3) {
              odds.forEach((o,j) => {
                worst = Math.max(worst,
                  Math.abs(o.getBoundingClientRect().left - eus[j].getBoundingClientRect().left));
                n++;
              });
            }
          });
          return {n:ms.length, rows:rows.length,
                  cells:rows.filter(r=>r.querySelector('td[data-label="欧赔"]')).length,
                  tags:rows.filter(r=>r.querySelector('td[data-label="欧赔"] .eu-tag')).length,
                  withEu:ms.filter(m=>m.eu).length, orderBad, labelBad,
                  worst:+worst.toFixed(2), alignN:n};
        })()""")
        check("手机端欧赔独立一格、有数据都带「欧」标记",
              me["cells"] == me["n"] and me["tags"] == me["withEu"], me)
        check("手机端让球在欧赔上面、欧赔标胜/平/负",
              me["orderBad"] == 0 and me["labelBad"] == 0, me)
        check("手机端欧赔三项分别对齐竞彩主胜/平/客胜",
              me["alignN"] >= 3 and me["worst"] <= 1, me)
        mh = pg.js("""(() => {
          const r=document.querySelector('#jc-out tbody tr');
          const td=r?.querySelector('td[data-label="让球胜平负"]');
          const line=td?.querySelector('.hind');
          const odd=td?.querySelector('.odds-jc .odd');
          if (!line || !odd) return null;
          return {lineBottom:+line.getBoundingClientRect().bottom.toFixed(1),
                  oddTop:+odd.getBoundingClientRect().top.toFixed(1)};
        })()""")
        check("手机端让球线在让胜上方", bool(mh) and mh["lineBottom"] <= mh["oddTop"] + 1, mh)
        n = pg.js("document.querySelectorAll('#jc-out .pick-badge').length")
        exp_badges = pg.js("""(() => {
          const cd=currentJcDay()||{matches:[]};
          const nums=new Set((cd.matches||[]).map(m=>m.match_num));
          return (jc.payload.picks||[]).filter(p=>nums.has(p.match_num)).length;
        })()""")
        check("手机端精选角标数量 = 当日精选", (n or 0) == exp_badges, (n, exp_badges))
        exp_single = pg.js("(currentJcDay()?.matches||[]).reduce((n,m)=>n+(m.single_pools||[]).length,0)")
        got_single = pg.js("document.querySelectorAll('#jc-out .single-badge').length")
        check("手机端单关赔率格数量 = 接口返回", (got_single or 0) == exp_single, (got_single, exp_single))
        jc_box = pg.js("""(() => {const b=document.querySelector('#jc-dl').getBoundingClientRect();
          return {w:+b.width.toFixed(1), h:+b.height.toFixed(1)};})()""")
        pg.js("[...document.querySelectorAll('nav button[data-tab]')]"
              ".find(b=>b.textContent.trim()==='胜负14场').click()")
        sfc_ok = pg.wait("(() => {const d=document.querySelector('#sfc-dl');"
                         "return !!d && !d.classList.contains('empty')"
                         " && d.getBoundingClientRect().width > 0;})()", 20)
        sfc_box = pg.js("""(() => {const b=document.querySelector('#sfc-dl').getBoundingClientRect();
          return {w:+b.width.toFixed(1), h:+b.height.toFixed(1)};})()""")
        check("手机端胜负14红框与竞彩红框同尺寸",
              bool(sfc_ok) and bool(jc_box) and bool(sfc_box)
              and abs(jc_box["w"] - sfc_box["w"]) <= 1
              and abs(jc_box["h"] - sfc_box["h"]) <= 1, (jc_box, sfc_box))
        pg.shot("/tmp/jc-picks-mobile.png")
    finally:
        pg.close()


def tab_persist():
    """刷新后留在原 tab：竞彩默认、切到胜负14/历史后刷新不跳回竞彩。"""
    pg = Page(9339, "/tmp/jc-tab-persist")
    try:
        pg.goto("/")
        pg.wait("!!document.querySelector('nav button[data-tab=sfc]')", 20)
        check("首次访问默认竞彩", pg.js("!document.getElementById('tab-jc').hidden"))
        pg.js("document.querySelector('nav button[data-tab=sfc]').click(); 1")
        check("切到胜负14场", pg.wait("!document.getElementById('tab-sfc').hidden", 10))
        pg.goto("/")
        check("刷新后仍停留在胜负14场",
              bool(pg.wait("!document.getElementById('tab-sfc').hidden"
                           " && document.querySelector('nav button[data-tab=sfc]')"
                           "?.classList.contains('on')", 20)))
        pg.js("document.querySelector('nav button[data-tab=history]').click(); 1")
        check("切到历史分析", pg.wait("!document.getElementById('tab-history').hidden", 10))
        pg.goto("/")
        check("刷新后仍停留在历史分析",
              bool(pg.wait("!document.getElementById('tab-history').hidden"
                           " && document.querySelector('nav button[data-tab=history]')"
                           "?.classList.contains('on')", 20)))
    finally:
        pg.close()


def main():
    desktop()
    mobile()
    tab_persist()
    fails = [r for r in results if not r[1]]
    print("\n==== 结果：%d 通过 / %d 失败 ====" % (len(results) - len(fails), len(fails)))
    for n, ok, d in fails:
        print("FAIL:", n, d)
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
