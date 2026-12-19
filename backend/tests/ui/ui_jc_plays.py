"""竞彩单场五项玩法 UI 冒烟：只给概率/复式覆盖，不给方向；PC 与 390px 手机不溢出。"""
import base64, json, os, subprocess, sys, time, urllib.request
import websocket

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
from app.services.jc_play_service import build_plays

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
BASE = "http://127.0.0.1:8000"
results = []

EASY_XGB = {"win_home": 0.82, "win_draw": 0.13, "win_away": 0.05,
            "lambda_home": 2.4, "lambda_away": 0.6, "handicap": "主让2球"}
EASY_JC = {"had": {"h": 1.25, "d": 5.2, "a": 9.0, "devig": [0.80, 0.14, 0.06]}}
HARD_XGB = {"win_home": 0.40, "win_draw": 0.28, "win_away": 0.32,
            "lambda_home": 1.45, "lambda_away": 1.30, "handicap": "主让0球"}
HARD_JC = {"had": {"h": 2.35, "d": 3.3, "a": 3.0, "devig": [0.39, 0.28, 0.33]},
           "hhad": {"line": -1, "side": "home"}}
# 新门槛（2026-12-19）只给最难 ~15% 出复式；这里补足极端赛前信息，
# 让 UI 冒烟仍然覆盖「高难度且确有复式」的渲染路径。
HARD_CTX = dict(
    injuries_text="伤停名单\n主队: A|B|C|D\n客队: E|F|G|H",
    lineups_text="暂无确认首发",
    context={"rest_days_home": 0, "rest_days_away": 5,
             "xg5_home": 1.5, "xg5_away": 1.5,
             "h2h": [{"result": "W"}, {"result": "D"}, {"result": "L"}]},
    home_stats="5胜3平2负", away_stats="5胜3平2负",
    home_standings="排名3", away_standings="排名3")
EASY_PLAYS = build_plays(EASY_XGB, EASY_JC)
HARD_PLAYS = build_plays(HARD_XGB, HARD_JC, **HARD_CTX)
MODEL_ONLY_PLAYS = build_plays(EASY_XGB, None)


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


EVAL = {
    "version": 1, "score": "2:1", "half_score": "1:0",
    "actual": {"had": "home", "hhad": "draw", "ttg": "3",
               "crs": "2-1", "hafu": "home_home"},
    "top": {"had": "home", "hhad": "away", "ttg": "2",
            "crs": "1-0", "hafu": "home_home"},
    "hits": {"had": 1, "hhad": 0, "ttg": 0, "crs": 0, "hafu": 1},
    "top_hits": {"had": 1, "hhad": 0, "ttg": 0, "crs": 0, "hafu": 1},
    "covered": 2,
}


def render(pg, plays, width=900, llm=None, ev=None):
    return pg.js(f"""(() => {{
      document.querySelectorAll('#plays-test').forEach(e => e.remove());
      const host = document.createElement('div');
      host.id = 'plays-test';
      host.style.cssText = 'width:{width}px;max-width:100%;';
      host.innerHTML = renderPlays({json.dumps(plays, ensure_ascii=False)},
                                   {json.dumps(llm, ensure_ascii=False)},
                                   {json.dumps(ev, ensure_ascii=False)});
      document.body.appendChild(host);
      return {{text: host.textContent.replace(/\\s+/g,' ').trim(),
               html: host.innerHTML,
               lineupOpen: (() => {{
                 const d = host.querySelector('details.lineup-block');
                 return d ? d.open : null;
               }})(),
               sw: host.scrollWidth, cw: host.clientWidth,
               atBottom: (() => {{
                 const r = host.getBoundingClientRect();
                 return r.width > 0 && r.height > 0;
               }})()}};
    }})()""")


def run(port, profile, width, mobile):
    pg = Page(port, profile, width=width, height=1000, mobile=mobile)
    try:
        pg.goto("/")
        ok = pg.wait("typeof renderPlays === 'function'", 20)
        check(f"{width}px 页面加载", bool(ok))

        easy = render(pg, EASY_PLAYS)
        check(f"{width}px 五项玩法都渲染",
              all(k in easy["text"] for k in
                  ("胜平负", "让球胜平负", "总进球", "波胆", "半全场")), easy["text"][:160])
        check(f"{width}px 波胆固定 2 选",
              easy["text"].count("2 选") >= 1 and len(EASY_PLAYS["crs"]["options"]) == 2)
        check(f"{width}px 强热门不显示额外复式说明",
              "其余玩法不做复式" not in easy["text"] and "本场难度" not in easy["text"],
              easy["text"][-120:])
        check(f"{width}px 不出现方向/信心/推荐/主推/包赢/稳赢",
              not any(w in easy["text"] for w in
                      ("方向 / 信心", "信心", "推荐", "主推", "包赢", "稳赢", "必中", "稳赚")),
              easy["text"])
        check(f"{width}px 卡内不再重复免责/不判断方向文案",
              "百分比只是概率参考" in easy["text"]
              and "不代表一定发生" in easy["text"]
              and "不构成实际投注" not in easy["text"]
              and "不判断投注方向" not in easy["text"],
              easy["text"][-160:])
        check(f"{width}px 用大白话说明胜平负概率来自竞彩赔率",
              "把竞彩官方赔率换算" in easy["text"]
              and "去水" not in easy["text"] and "锚" not in easy["text"],
              easy["text"][-200:])
        model_only = render(pg, MODEL_ONLY_PLAYS)
        check(f"{width}px 上游没返回胜平负时只显示「无」",
              "数据无" in model_only["text"]
              and not any(w in model_only["text"] for w in
                          ("上游", "顶替", "不用模型", "没有返回")),
              model_only["text"][-200:])
        check(f"{width}px 缺胜平负不丢其他四项",
              all(k in model_only["text"] for k in
                  ("胜平负", "让球胜平负", "总进球", "波胆", "半全场")),
              model_only["text"][:160])
        check(f"{width}px 五项概率已渲染百分比",
              easy["text"].count("%") >= 17, easy["text"].count("%"))
        # 2026-12-18 用户口径：赛前推荐项要默认勾选（蓝色方框），不能只给百分比。
        pre_pick = pg.js("""(() => {
          const host = document.getElementById('plays-test');
          return {
            boxes: host.querySelectorAll('.five-check').length,
            cells: host.querySelectorAll('.prob.picked,.five-chip.picked,.cell.picked').length,
            hits: host.querySelectorAll('.prob.hit,.five-chip.hit,.cell.hit').length
          };
        })()""")
        check(f"{width}px 赛前推荐项默认勾选",
              pre_pick["boxes"] >= 5 and pre_pick["cells"] >= 5
              and pre_pick["hits"] == 0, pre_pick)
        check(f"{width}px 波胆只有两个比分", len(EASY_PLAYS["crs"]["options"]) == 2)
        check(f"{width}px 页面不横向溢出",
              (easy["sw"] or 0) <= (easy["cw"] or 0) + 1, (easy["sw"], easy["cw"]))

        # 单场五项卡仍要展示伤停明细（事实信息），但不能带出方向/信心
        injury_text = "伤停名单:\n主队: A. Player - Injured - Knee Injury\n客队: B. Player - Suspended - Red Card"
        injured = render(pg, EASY_PLAYS, llm={"injuries": injury_text})
        check(f"{width}px 单场卡展示伤停明细",
              "伤停信息" in injured["text"] and "A. Player" in injured["text"]
              and "B. Player" in injured["text"]
              and "膝伤" in injured["text"] and "红牌停赛" in injured["text"],
              injured["text"][-220:])
        check(f"{width}px 伤停明细不带方向/信心",
              not any(w in injured["text"] for w in
                      ("方向 / 信心", "信心", "推荐", "主推")))

        # 首发：有确认名单就显示；没有就给一句人话说明，不渲染接口提示句
        lineup_text = ("确认首发:\n主队 主队名 4-3-3: A(G), B(D), C(M)\n"
                       "客队 客队名 4-2-3-1: D(G), E(D)")
        with_lineup = render(pg, EASY_PLAYS,
                             llm={"lineups": lineup_text, "injuries": injury_text})
        check(f"{width}px 首发折叠默认收起",
              with_lineup["lineupOpen"] is False, with_lineup["lineupOpen"])
        check(f"{width}px 确认首发显示球员和阵型",
              "首发名单" in with_lineup["text"] and "4-3-3" in with_lineup["text"]
              and "A(G)" in with_lineup["text"] and "D(G)" in with_lineup["text"],
              with_lineup["text"][-260:])
        check(f"{width}px 首发排在伤停上面",
              with_lineup["text"].index("首发名单")
              < with_lineup["text"].index("伤停信息"))
        empty_lineup = render(pg, EASY_PLAYS,
                              llm={"lineups": "未获取到确认首发。"})
        check(f"{width}px 无首发时用大白话说明",
              "首发名单" in empty_lineup["text"]
              and "赛前 1 小时左右公布" in empty_lineup["text"]
              and "未获取到确认首发" not in empty_lineup["text"],
              empty_lineup["text"][-160:])
        projected_text = ("预计首发（参考上一场，非官方确认）:\n"
                          "主队 主队名 4-3-3: A(张三)(G), B(D), C(M)\n"
                          "客队 客队名 4-2-3-1: D(李四)(G), E(D)")
        projected = render(pg, EASY_PLAYS, llm={"lineups": projected_text})
        check(f"{width}px 预计首发默认展开",
              projected["lineupOpen"] is True, projected["lineupOpen"])
        check(f"{width}px 预计首发显示球员和阵型",
              "预计首发" in projected["text"] and "非官方确认" in projected["text"]
              and "参考上一场阵容" in projected["text"]
              and "A(张三)(G)" in projected["text"]
              and "D(李四)(G)" in projected["text"],
              projected["text"][-220:])
        check(f"{width}px 翻译失败只显示英文、不留空括号",
              "B(D)" in projected["text"] and "B()" not in projected["text"],
              projected["text"][-220:])
        check(f"{width}px 预计首发不冒充确认名单",
              "首发名单" not in projected["text"], projected["text"][-160:])
        one_side = render(pg, EASY_PLAYS, llm={
            "lineups": ("预计首发（参考上一场，非官方确认）:\n"
                        "主队 主队名 4-3-3: A(G), B(D)")})
        check(f"{width}px 预计首发缺一方时明确说明",
              "只找到一方" in one_side["text"], one_side["text"][-160:])
        filtered = render(pg, EASY_PLAYS, llm={
            "lineups": ("预计首发（参考上一场，非官方确认，已剔除伤停/停赛 1 人，"
                        "并由上一场替补补位）:\n"
                        "主队 主队名 4-3-3: L. Mouquet(G/替), B(D), C(M)\n"
                        "客队 客队名 4-2-3-1: D(G), E(D)")})
        check(f"{width}px 预计首发剔除伤停时说明",
              "已按本场伤停/停赛名单剔除缺阵球员" in filtered["text"]
              and "上一场替补补位" in filtered["text"],
              filtered["text"][-200:])
        check(f"{width}px 预计首发显示替补补位球员",
              "L. Mouquet(G/替)" in filtered["text"],
              filtered["text"][-200:])

        hard = render(pg, HARD_PLAYS)
        check(f"{width}px 高难度显示复式覆盖",
              all(k in hard["text"] for k in ("胜平负", "让球复式", "总进球 2 选",
                                                "半全场 2 选", "波胆 2 选")),
              hard["text"][-220:])
        check(f"{width}px 高难度不写“不做复式”", "不做复式" not in hard["text"])
        def _top2_keys(play):
            return {o["key"] for o in
                    sorted(play["options"], key=lambda o: -o["prob"])[:2]}
        check(f"{width}px 双选按概率取前二（不强制含平/让平）",
              set((HARD_PLAYS["had"]["combo"] or {}).get("keys", []))
              == _top2_keys(HARD_PLAYS["had"])
              and set((HARD_PLAYS["hhad"]["combo"] or {}).get("keys", []))
              == _top2_keys(HARD_PLAYS["hhad"]),
              (HARD_PLAYS["had"]["combo"], HARD_PLAYS["hhad"]["combo"]))
        check(f"{width}px 高难度页面不横向溢出",
              (hard["sw"] or 0) <= (hard["cw"] or 0) + 1, (hard["sw"], hard["cw"]))

        # 历史/多场不传 showPlays：即使带 plays 也走旧卡片，不能把旧页面改掉
        legacy = pg.js(f"""(() => {{
          const rec = normalizePredict({{win_home:0.5, win_draw:0.3, win_away:0.2,
            lambda_home:1.4, lambda_away:1.1, over25_prob:0.5, top3:[],
            llm:{{win:'主胜', win_pct:'55%', score:'2-1', brief:'旧卡片'}},
            plays:{json.dumps(EASY_PLAYS, ensure_ascii=False)}}}, {{id:1}});
          const host = document.createElement('div');
          host.innerHTML = renderRecord(rec);
          return host.textContent.replace(/\\s+/g,' ').trim();
        }})()""")
        check(f"{width}px 历史卡片保持旧渲染", "方向 / 信心" in legacy and "五项" not in legacy,
              legacy[:120])

        # 胜负14「完整预测」卡：showLineup 也要出预计首发，并默认展开
        sfc_line = pg.js(f"""(() => {{
          const rec = normalizePredict({{win_home:0.5, win_draw:0.3, win_away:0.2,
            lambda_home:1.4, lambda_away:1.1, over25_prob:0.5, top3:[],
            llm:{{win:'主胜', win_pct:'55%', score:'2-1', brief:'文字',
                  lineups:{json.dumps(projected_text, ensure_ascii=False)},
                  injuries:'伤停名单:\\n主队: C. Player - Injured - Ankle Injury'}}}},
            {{id:1}});
          const host = document.createElement('div');
          host.innerHTML = renderRecord(rec, {{showLineup:true}});
          const d = host.querySelector('details.lineup-block');
          return {{text: host.textContent.replace(/\\s+/g,' ').trim(),
                   open: d ? d.open : null}};
        }})()""")
        check(f"{width}px 胜负14完整预测展示预计首发且默认展开",
              "预计首发" in sfc_line["text"]
              and "A(张三)(G)" in sfc_line["text"] and sfc_line["open"] is True,
              (sfc_line["open"], sfc_line["text"][-180:]))

        # 单场路径传 showPlays：旧的方向/信心/Top3/大小球必须消失
        single = pg.js(f"""(() => {{
          const rec = normalizePredict({{win_home:0.5, win_draw:0.3, win_away:0.2,
            lambda_home:1.4, lambda_away:1.1, over25_prob:0.5, top3:[{{score:'2-1',prob:0.12}}],
            llm:{{win:'主胜', win_pct:'55%', score:'2-1', brief:'旧卡片',
                  injuries:'伤停名单:\\n主队: C. Player - Injured - Ankle Injury'}},
            plays:{json.dumps(HARD_PLAYS, ensure_ascii=False)}}}, {{id:1}});
          const host = document.createElement('div');
          host.innerHTML = renderRecord(rec, {{showPlays:true}});
          return host.textContent.replace(/\\s+/g,' ').trim();
        }})()""")
        check(f"{width}px 单场只留五项玩法",
              "胜平负" in single and "复式覆盖" in single
              and "伤停信息" in single and "C. Player" in single
              and all(w not in single for w in
                      ("方向 / 信心", "最可能比分 Top3", "大小球 2.5", "旧卡片")),
              single[:160])

        missing = pg.js("""(() => {
          const rec = normalizePredict({win_home:0.5, win_draw:0.3, win_away:0.2,
            llm:{win:'主胜', win_pct:'55%', brief:'旧卡片'}}, {id:1});
          const host = document.createElement('div');
          host.innerHTML = renderRecord(rec, {showPlays:true});
          return host.textContent.replace(/\\s+/g,' ').trim();
        })()""")
        check(f"{width}px plays 缺失时明确显示「无」且不露出方向/信心",
              "五项玩法概率：无" in missing
              and all(w not in missing for w in ("方向 / 信心", "旧卡片")),
              missing[:120])

        # 历史页：有真实预测的 plays_json 就按预测显示；缺胜平负显示无，
        # 不能因为缺收盘回放就把整场丢掉。
        real_hist = pg.js(f"""(() => {{
          const realPlays = Object.assign({{}},
            {json.dumps(MODEL_ONLY_PLAYS, ensure_ascii=False)},
            {{origin:'real', source_label:'真实预测'}});
          const md = {{fixture_id:1, model_group:'L_1', match_source:'match_num',
            prob:{{home:0.5, draw:0.3, away:0.2}}, prob_pick:'home', prob_correct:true,
            top3:[], lambda:null, over25:null, handicap:null,
            llm:{{win:'主胜', win_pct:'50%'}}, plays:realPlays}};
          const r = {{date:'2026-12-09', home:'拜仁', away:'斯拉维亚', league:'欧冠',
            result:'3', score:'4:2', line:null, market:null, model:md, prediction:null}};
          const host = document.createElement('div');
          host.innerHTML = renderJcHistoryCard(r, {{}});
          // 历史卡正文默认延迟渲染；测试里补齐后再读全文。
          fillLazyDetail(host.querySelector('details'));
          return host.textContent.replace(/\\s+/g,' ').trim();
        }})()""")
        check(f"{width}px 历史无回放但有真实预测时展示五项",
              "五项按预测" not in real_hist and "真实预测" in real_hist
              and "数据无" in real_hist and "上游" not in real_hist
              and "无胜平负赔率" not in real_hist
              and all(k in real_hist for k in
                      ("胜平负", "让球胜平负", "总进球", "波胆", "半全场")),
              real_hist[:200])

        # 有 T-30 定版时优先定版；定版优先于真实预测原文。
        frozen_hist = pg.js(f"""(() => {{
          const frozenPlays = Object.assign({{}},
            {json.dumps(HARD_PLAYS, ensure_ascii=False)},
            {{origin:'frozen', basis:'t30', source:'model',
              source_label:'赛前定版', freeze_at:'2026-12-09 17:30'}});
          const realPlays = Object.assign({{}},
            {json.dumps(MODEL_ONLY_PLAYS, ensure_ascii=False)},
            {{origin:'real', source_label:'真实预测'}});
          const md = {{fixture_id:1, model_group:'L_1', match_source:'match_num',
            prob:{{home:0.5, draw:0.3, away:0.2}}, prob_pick:'home', prob_correct:true,
            top3:[], lambda:null, over25:null, handicap:null,
            llm:{{win:'主胜', win_pct:'50%'}}, plays:realPlays}};
          const r = {{date:'2026-12-09', home:'拜仁', away:'斯拉维亚', league:'欧冠',
            result:'3', score:'4:2', line:null, market:null, model:md,
            prediction:null, frozen:frozenPlays}};
          const host = document.createElement('div');
          host.innerHTML = renderJcHistoryCard(r, {{}});
          // 历史卡正文默认延迟渲染；测试里补齐后再读全文。
          fillLazyDetail(host.querySelector('details'));
          return host.textContent.replace(/\\s+/g,' ').trim();
        }})()""")
        check(f"{width}px 历史有赛前锁定预测时优先锁定版",
              "五项定版" not in frozen_hist and "赛前锁定" in frozen_hist
              and "按比赛截止前 30 分钟锁定预测" in frozen_hist
              and "五项按预测" not in frozen_hist
              and "上游没有返回胜平负赔率" not in frozen_hist,
              frozen_hist[:200])

        # 赛后只按推荐选项判每项中没中；不展示五项首选全中/五项复式覆盖，
        # 也不再单独列「复式覆盖」块，命中状态合并到选项打勾；
        # 五项汇总标签移到历史卡头（不展开也能看），renderPlays 本身不再重复。
        evd = render(pg, HARD_PLAYS, ev=EVAL)
        check(f"{width}px 赛后只显示每项中没中",
              "复式覆盖" not in evd["text"]
              and "five-eval" not in evd["html"]
              and all(k not in evd["text"] for k in
                      ("五项复式覆盖", "五项首选全中", "标签=首选命中")),
              evd["text"][-220:])
        ev_line = pg.js(f"fiveEvalLineHtml({{eval:{json.dumps(EVAL, ensure_ascii=False)}}})")
        check(f"{width}px 五项命中汇总按每项中没中渲染",
              bool(ev_line) and "hist-eval-line" in ev_line
              and "胜平负" in ev_line and "让球" in ev_line
              and "✓" in ev_line and "✗" in ev_line, ev_line)
        had_marks = pg.js("""(() => {
          const blocks = [...document.querySelectorAll('#plays-test .blk')];
          const b = blocks.find(x => (x.querySelector('h3')?.textContent || '')
                                      .startsWith('胜平负'));
          return b ? [...b.querySelectorAll('.prob.hit .lbl')]
            .map(x => x.textContent.replace(/\\s+/g, '').replace('✓', '')) : [];
        })()""")
        had_labels = {"home": "主胜", "draw": "平局", "away": "客胜"}
        had_combo_keys = (HARD_PLAYS["had"]["combo"] or {}).get("keys", [])
        check(f"{width}px 赛后双选的两个选项都打勾",
              had_marks[:2] == [had_labels[k] for k in
                                ("home", "draw", "away") if k in had_combo_keys],
              had_marks)
        miss_marks = pg.js("""(() => {
          const blocks = [...document.querySelectorAll('#plays-test .blk')];
          const b = blocks.find(x => (x.querySelector('h3')?.textContent || '')
                                      .startsWith('让球'));
          return b ? [...b.querySelectorAll('.prob.miss')].map(x => ({
            label: x.querySelector('.lbl')?.textContent.replace(/\\s+/g, ''),
            hasX: !!x.querySelector('.five-miss-x')
          })) : [];
        })()""")
        check(f"{width}px 没中的双选打叉",
              len(miss_marks) >= 2 and all(m["hasX"] for m in miss_marks),
              miss_marks)
        check(f"{width}px 推荐选项带勾选样式",
              bool(pg.js("""(() => {
                const host = document.getElementById('plays-test');
                return host && host.querySelectorAll('.prob.hit,.five-chip.hit,.cell.hit')
                  .length >= 3;
              })()""")))

        replay = dict(HARD_PLAYS)
        replay.update({"origin": "replay", "basis": "closing",
                       "source_label": "收盘回放"})
        rv = render(pg, replay, ev=EVAL)
        check(f"{width}px 回放卡用大白话说明是赛后复盘",
              "按最终赔率倒推" in rv["text"] and "不是我们赛前当时的预测" in rv["text"]
              and "只能用最终赔率倒推" in rv["text"]
              and "XGBoost" not in rv["text"], rv["text"][-300:])

        # 历史赛果只有开球日：卡上要先列比赛日期 + 推算的停售时间，
        # 没有开球时分就如实说没有，不拿 00:00 冒充。
        replay_times = dict(replay)
        replay_times.update({"match_date": "2026-12-15",
                             "sale_end_at": "2026-12-14 22:00"})
        rt = render(pg, replay_times, ev=EVAL)
        check(f"{width}px 回放卡列出比赛日期和停售时间",
              "比赛日期 2026-12-15 · 停售时间 2026-12-14 22:00" in rt["text"]
              and "历史记录只有比赛日期，没有开球时间" in rt["text"]
              and "比赛时间 2026-12-15 00:00" not in rt["text"],
              rt["text"][-320:])

        frozen = dict(HARD_PLAYS)
        frozen.update({"origin": "frozen", "basis": "t30", "source": "model",
                       "freeze_at": "2026-12-09 17:30",
                       "cutoff_at": "2026-12-09 18:00",
                       "cutoff_source": "kickoff",
                       "kickoff_at": "2026-12-09 18:00",
                       "sale_end_at": "2026-12-09 22:00"})
        fz = render(pg, frozen, ev=EVAL)
        check(f"{width}px 锁定卡先列比赛时间和停售时间",
              "赛前锁定" in fz["text"]
              and "比赛时间 2026-12-09 18:00 · 停售时间 2026-12-09 22:00；本场 2026-12-09 17:30 锁定" in fz["text"]
              and "取更早者减 30 分钟" not in fz["text"],
              fz["text"][-260:])

        frozen_window = dict(frozen)
        frozen_window.update({"freeze_at": "2026-12-09 21:30",
                              "cutoff_at": "2026-12-09 22:00",
                              "cutoff_source": "window",
                              "kickoff_at": "2026-12-09 23:00"})
        fw = render(pg, frozen_window, ev=EVAL)
        check(f"{width}px 凌晨场锁定卡按停售时间算",
              "比赛时间 2026-12-09 23:00 · 停售时间 2026-12-09 22:00；本场 2026-12-09 21:30 锁定" in fw["text"]
              and "取更早者减 30 分钟" not in fw["text"],
              fw["text"][-260:])

        frozen_market = dict(frozen_window)
        frozen_market.update({"source": "market", "source_label": "盘口定版"})
        fm = render(pg, frozen_market, ev=EVAL)
        check(f"{width}px 定版卡不再解释盘口兜底",
              "本场当时没有预测记录" not in fm["text"]
              and "竞彩盘口兜底" not in fm["text"],
              fm["text"][-260:])

        legacy = dict(frozen_window)
        legacy.update({"freeze_at": "2026-12-10 00:30",
                       "kickoff_at": "2026-12-10 01:00",
                       "freeze_rule": "legacy"})
        lg = render(pg, legacy, ev=EVAL)
        check(f"{width}px 旧规则锁定卡如实标晚于停售",
              "比赛时间 2026-12-10 01:00 · 停售时间 2026-12-09 22:00" in lg["text"]
              and "这是旧规则按开球前 30 分钟锁定" in lg["text"]
              and "晚于实际停售时间" in lg["text"]
              and "旧规则版本" in lg["text"]
              and "赛前锁定" not in lg["text"]
              and "取更早者减 30 分钟" not in lg["text"],
              lg["text"][-260:])

        stats = pg.js("""(() => {
          const host = document.createElement('div');
          host.style.width = '%dpx';
          host.innerHTML = jcPlaysStatsHtml({
            // 收盘回放即使有数据也不能出现在「昨日」卡里：历史预测按 T-30 定版来。
            plays: {basis: 'closing_replay', n: 100,
                    plays: [{label: '胜平负', rate: 0.75, n: 100}],
                    covered: {'5': 10}, pending: 0},
            official_plays: {basis: 't30_frozen', date: '2026-12-09',
                             n: 8, pending: 1, with_snapshot: 9,
                             plays: [{label: '胜平负', rate: 0.5, n: 8,
                                      hits: 4, top_hits: 2, top_rate: 0.25},
                                     {label: '让球胜平负', rate: 0.625, n: 8,
                                      hits: 5, top_hits: 3, top_rate: 0.375},
                                     {label: '总进球', rate: 0.375, n: 8,
                                      hits: 3, top_hits: 1, top_rate: 0.125},
                                     {label: '波胆', rate: 0.125, n: 8,
                                      hits: 1, top_hits: 0, top_rate: 0},
                                     {label: '半全场', rate: 0.25, n: 8,
                                      hits: 2, top_hits: 1, top_rate: 0.125}],
                             covered: {'5': 0},
                             // 8 场有定版里只有 6 场五项都能核；缺项不算输。
                             full: {n: 6, hits: 0, rate: 0},
                             full_top: {n: 6, hits: 0, rate: 0}}
          });
          document.body.appendChild(host);
          const over = host.scrollWidth - host.clientWidth;
          const text = host.textContent.replace(/\\s+/g,' ').trim();
          host.remove();
          return {text, over};
        })()""" % width)
        stats_txt = stats["text"]
        # 2026-12-16 用户口径：只看每项中没中，不显示首选/复式与五项全中。
        check(f"{width}px 昨日五项统计只展示定版和单项命中",
              all(k in stats_txt for k in
                  ("昨日五项玩法命中情况", "12-09", "已结算 8 场",
                   "胜平负 50%（8 场中 4 场）",
                   "让球胜平负 63%（8 场中 5 场）",
                   "总进球 38%（8 场中 3 场）",
                   "波胆 13%（8 场中 1 场）",
                   "半全场 25%（8 场中 2 场）",
                   "待结算 1 场", "昨日 9 场有赛前锁定记录",
                   "投注截止前 30 分钟自动预测并锁定",
                   "延期/取消的场次，补赛出结果后会自动补算"))
              and all(k not in stats_txt for k in
                      ("首选", "复式", "五项全中"))
              and "n=" not in stats_txt
              and "75.0%" not in stats_txt and "旧历史 · 非定版" not in stats_txt,
              stats_txt[:400])
        check(f"{width}px 昨日五项统计不横向溢出",
              stats["over"] <= 1, stats["over"])

        stats_empty = pg.js("""(() => {
          const host = document.createElement('div');
          host.innerHTML = jcPlaysStatsHtml({
            official_plays: {basis: 't30_frozen', date: '2026-12-09',
                             n: 0, pending: 2, plays: [], covered: {}}
          });
          return host.textContent.replace(/\\s+/g,' ').trim();
        })()""")
        check(f"{width}px 昨日没有锁定预测时明确写无",
              "昨日五项玩法命中情况" in stats_empty
              and "昨天没有可统计的场次" in stats_empty
              and "只统计停售前 30 分钟已经锁定的预测" in stats_empty
              and "待结算 2 场" in stats_empty
              and "旧历史 · 非定版" not in stats_empty,
              stats_empty[:200])

        stats_pending = pg.js("""(() => {
          const host = document.createElement('div');
          host.innerHTML = jcPlaysStatsHtml({
            official_plays: {basis: 't30_frozen', date: '2026-12-09',
                             n: 0, pending: 3, with_snapshot: 3,
                             plays: [], covered: {}}
          });
          return host.textContent.replace(/\\s+/g,' ').trim();
        })()""")
        check(f"{width}px 有锁定预测但未结算时说明待结算",
              "昨天有 3 场赛前锁定记录" in stats_pending
              and "暂时没有可计分的赛果" in stats_pending
              and "待结算 3 场" in stats_pending,
              stats_pending[:220])

        pg.shot(f"/tmp/jc-plays-{width}.png")
    finally:
        pg.close()


def main():
    run(9339, "/tmp/jc-plays-desktop", 900, False)
    run(9340, "/tmp/jc-plays-mobile", 390, True)
    bad = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(bad)}/{len(results)} passed")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
