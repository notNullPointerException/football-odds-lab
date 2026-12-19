"""竞彩单关高亮 UI：只圈对应玩法的赔率格，并显示红色「单」。"""
import importlib.util
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

spec = importlib.util.spec_from_file_location("ui_jc_picks", HERE / "ui_jc_picks.py")
base = importlib.util.module_from_spec(spec)
spec.loader.exec_module(base)

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(("PASS " if ok else "FAIL ") + name + ((" | " + str(detail)) if detail else ""))


def switch_to_single_day(pg):
    """切到第一个有单关的销售日；没有单关数据时注入一场，专测渲染。"""
    idx = pg.js("(jc.payload.days||[]).findIndex(d=>"
                "(d.matches||[]).some(m=>m.single||(m.single_pools||[]).length))")
    injected = False
    if idx is None or idx < 0:
        idx = 0
        pg.js("""(() => {
          const d=(jc.payload.days||[])[0]; const ms=(d&&d.matches)||[];
          const m=ms.find(x=>x.had) || ms.find(x=>x.hhad) || ms[0];
          if (!m) return 0;
          if (m.had) { m.single_pools=['had']; m.had.single=true; }
          else if (m.hhad) { m.single_pools=['hhad']; m.hhad.single=true; }
          m.single=true;
          return 1;
        })()""")
        injected = True
    pg.js(f"jc.day={idx}; renderJcDays(); renderJcMatches(); 1")
    return idx, injected


def single_info(pg):
    return pg.js("""(() => {
      const d=currentJcDay()||{matches:[]};
      const ms=d.matches||[];
      const rows=[...document.querySelectorAll('#jc-out tbody tr')];
      let expected=0, wrong=0, badBox=0, badBadge=0, rowOutline=0, numBadge=0;
      const cells=[];
      rows.forEach((r,i) => {
        const m=ms[i]||{};
        const pools=(m.single_pools||[]).map(x=>String(x).toLowerCase());
        expected += pools.length;
        const tdMap={
          had:r.querySelector('td[data-label="胜平负"]'),
          hhad:r.querySelector('td[data-label="让球胜平负"]')
        };
        for (const k of ['had','hhad']) {
          const td=tdMap[k], should=pools.includes(k);
          const box=!!td && td.classList.contains('jc-single-cell');
          if (box !== should) wrong++;
          if (box) {
            const b=td.querySelector('.single-badge');
            const cs=getComputedStyle(td), bs=b?getComputedStyle(b):null;
            const rect=b?b.getBoundingClientRect():null;
            const tdRect=td.getBoundingClientRect();
            if (!b || b.textContent.trim() !== '单') badBadge++;
            if (!cs.boxShadow.includes('inset') || !cs.boxShadow.includes('255, 95, 109')) badBox++;
            cells.push({num:m.match_num, pool:k, label:td.dataset.label,
              shadow:cs.boxShadow, badgeText:b?.textContent.trim(),
              badgeTitle:b?.title, badgePos:bs?.position,
              badgeColor:bs?.color, badgeBorder:bs?.borderTopColor,
              badgeBox:rect?{w:+rect.width.toFixed(1),h:+rect.height.toFixed(1)}:null,
              badgeOffset:rect?{left:+(rect.left-tdRect.left).toFixed(1),
                                top:+(rect.top-tdRect.top).toFixed(1)}:null});
          }
        }
        if (r.classList.contains('jc-single')) rowOutline++;
        if (r.querySelector('.mnum .single-badge')) numBadge++;
      });
      return {n:ms.length, rows:rows.length, expected, cells,
              wrong, badBox, badBadge, rowOutline, numBadge};
    })()""")


def assert_single(pg, where):
    info = single_info(pg)
    cells = info.get("cells") or []
    check(where + "单关场次存在", (info.get("expected") or 0) >= 1, info)
    check(where + "单关赔率格数量 = 接口返回",
          (info.get("expected") or 0) == len(cells) and info.get("wrong") == 0, info)
    check(where + "只圈对应赔率格，不圈整场比赛、不在编号旁挂单",
          info.get("rowOutline") == 0 and info.get("numBadge") == 0, info)
    check(where + "红框是红色内描边", info.get("badBox") == 0, info)
    check(where + "每个红框都有红色「单」方框",
          info.get("badBadge") == 0
          and all("255, 95, 109" in (c.get("badgeColor") or "") for c in cells)
          and all("255, 95, 109" in (c.get("badgeBorder") or "") for c in cells)
          and all((c.get("badgeBox") or {}).get("w", 0) >= 17 for c in cells)
          and all((c.get("badgeBox") or {}).get("h", 0) >= 17 for c in cells), info)
    check(where + "「单」写明是胜平负还是让球",
          all(str(c.get("badgeTitle") or "").startswith("单关：") for c in cells), info)
    check(where + "「单」浮在赔率格上，不挤动赔率",
          all(c.get("badgePos") == "absolute" for c in cells), info)
    # 2026-12-19 用户要求：单关角标靠左，不再挂右侧。
    check(where + "「单」在赔率格左上角",
          all(0 <= (c.get("badgeOffset") or {}).get("left", 999) <= 20
              and -15 <= (c.get("badgeOffset") or {}).get("top", 999) <= 0
              for c in cells), info)


def hhad_only_check(pg):
    """模拟「没开胜平负，只有让球单关」：只许圈让球格，胜平负格显示未开。"""
    got = pg.js("""(() => {
      const d=currentJcDay()||{matches:[]};
      const rows=[...document.querySelectorAll('#jc-out tbody tr')];
      const i=(d.matches||[]).findIndex(x=>x.hhad);
      if (i < 0) return null;
      const m=d.matches[i];
      m.had=null;                      // 模拟上游没开胜平负
      m.single=true; m.single_pools=['hhad'];
      m.hhad.single=true;
      renderJcMatches();
      const r=[...document.querySelectorAll('#jc-out tbody tr')][i];
      const had=r.querySelector('td[data-label="胜平负"]');
      const hhad=r.querySelector('td[data-label="让球胜平负"]');
      const b=hhad.querySelector('.single-badge');
      const expAll=(d.matches||[]).reduce((n,x)=>n+(x.single_pools||[]).length,0);
      const expHhad=(d.matches||[]).reduce((n,x)=>
        n+(x.single_pools||[]).filter(p=>String(p).toLowerCase()==='hhad').length,0);
      return {
        num:m.match_num,
        hadBox:had.classList.contains('jc-single-cell'),
        hhadBox:hhad.classList.contains('jc-single-cell'),
        hadText:had.textContent.replace(/\\s+/g,' ').trim(),
        hhadBadge:b?.textContent.trim(),
        hhadTitle:b?.title,
        shadow:getComputedStyle(hhad).boxShadow,
        boxes:document.querySelectorAll('#jc-out td.jc-single-cell').length,
        hhadBoxes:document.querySelectorAll(
          '#jc-out td.jc-single-cell[data-label="让球胜平负"]').length,
        expAll, expHhad
      };
    })()""")
    check("让球单关：只圈让球赔率格", bool(got) and not got["hadBox"] and got["hhadBox"], got)
    check("让球单关：胜平负未开、不被圈", bool(got) and "未开" in got["hadText"], got)
    check("让球单关：「单」落在让球格",
          bool(got) and got["hhadBadge"] == "单"
          and str(got["hhadTitle"]).startswith("单关：让球"), got)
    check("让球单关：红框数量仍与接口一致",
          bool(got) and got["boxes"] == got["expAll"]
          and got["hhadBoxes"] == got["expHhad"], got)


def desktop():
    pg = base.Page(9342, "/tmp/jc-single-desktop-profile")
    try:
        check("桌面端盘口加载", bool(base.open_jc(pg)))
        idx, injected = switch_to_single_day(pg)
        check("切入单关销售日", idx is not None and idx >= 0, {"day": idx, "injected": injected})
        time.sleep(0.3)
        assert_single(pg, "桌面端")
        pg.shot("/tmp/jc-single-desktop.png")
        hhad_only_check(pg)
    finally:
        pg.close()


def mobile():
    pg = base.Page(9343, "/tmp/jc-single-mobile-profile", width=390, height=844, mobile=True)
    try:
        check("手机端盘口加载", bool(base.open_jc(pg)))
        idx, injected = switch_to_single_day(pg)
        check("手机端切入单关销售日", idx is not None and idx >= 0, {"day": idx, "injected": injected})
        time.sleep(0.3)
        assert_single(pg, "手机端")
        pg.shot("/tmp/jc-single-mobile.png")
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
