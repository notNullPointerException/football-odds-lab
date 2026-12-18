# -*- coding: utf-8 -*-
"""历史赛果的关键词搜索：中文短名 / 英文队名 / 模糊匹配。

历史表（jc_history_matches / sfc_issue_matches）只存中文全称，用户却常搜
「皇马」「巴萨」「Real Madrid」。这里把查询词扩成若干个可以继续做 LIKE 的
片段，真正的过滤仍交给 SQL，避免把十几万行历史拉到 Python 里比对。

两条路：
1. 人工维护的别名表：高频短名、英文名、英文联赛名。命中后【只】用别名目标，
   不再拿原词做 LIKE —— 否则搜「曼联」会混进「安曼联」这种无关球队。
2. 动态扩词：没进别名表的词，中文按「有序子序列 + 长度差」在历史队名里模糊
   匹配；英文先查 teams 表翻成中文，再跑同一套模糊匹配。

结果只是候选片段；调用方负责拼 SQL 和使用参数，不在这里执行最终查询。
"""
from __future__ import annotations

import re
import time

from sqlalchemy import text

# 词 -> 历史表里出现的片段。英文键统一小写；中文原样。
# 值必须能在历史队名/联赛里直接 LIKE 到，改之前先跑 tools 或 SQL 核对。
_ALIASES: dict[str, list[str]] = {
    # ── 中文短名 / 常见别称 ──────────────────────────────────────────
    "皇马": ["皇家马德里"],
    "巴萨": ["巴塞罗那"],
    "红蓝军团": ["巴塞罗那"],
    "马竞": ["马德里竞技"],
    "曼联": ["曼彻斯特联"],
    "曼城": ["曼彻斯特城"],
    "热刺": ["托特纳姆热刺"],
    "国米": ["国际米兰"],
    "尤文": ["尤文图斯"],
    "拜仁": ["拜仁慕尼黑"],
    "多特": ["多特蒙德"],
    "大巴黎": ["巴黎圣日尔曼"],
    "蓝军": ["切尔西"],
    "枪手": ["阿森纳"],
    "红军": ["利物浦"],
    "红魔": ["曼彻斯特联"],
    "蓝月亮": ["曼彻斯特城"],
    "斑马军团": ["尤文图斯"],
    "药厂": ["勒沃库森"],
    "黄潜": ["比利亚雷亚尔"],
    "蝙蝠军团": ["巴伦西亚"],
    "皇社": ["皇家社会"],
    "毕巴": ["毕尔巴鄂竞技"],
    "毕包": ["毕尔巴鄂竞技"],
    "喜鹊": ["纽卡斯尔联"],
    "铁锤帮": ["西汉姆联"],
    "狼队": ["伍尔弗汉普顿"],
    "圣徒": ["南安普敦"],
    "太妃糖": ["埃弗顿"],
    "蓝狐": ["莱切斯特城"],

    # ── 英文队名（历史表没有英文，必须翻成中文全称）─────────────────
    "real madrid": ["皇家马德里"],
    "barcelona": ["巴塞罗那"],
    "barca": ["巴塞罗那"],
    "barça": ["巴塞罗那"],
    "atletico madrid": ["马德里竞技"],
    "atletico": ["马德里竞技"],
    "atlético": ["马德里竞技"],
    "bayern munich": ["拜仁慕尼黑"],
    "bayern": ["拜仁慕尼黑"],
    "borussia dortmund": ["多特蒙德"],
    "dortmund": ["多特蒙德"],
    "bvb": ["多特蒙德"],
    "manchester united": ["曼彻斯特联"],
    "man united": ["曼彻斯特联"],
    "man utd": ["曼彻斯特联"],
    "manchester utd": ["曼彻斯特联"],
    "manchester city": ["曼彻斯特城"],
    "man city": ["曼彻斯特城"],
    "tottenham": ["托特纳姆热刺"],
    "spurs": ["托特纳姆热刺"],
    "arsenal": ["阿森纳"],
    "liverpool": ["利物浦"],
    "chelsea": ["切尔西"],
    "inter milan": ["国际米兰"],
    "inter": ["国际米兰"],
    "ac milan": ["AC米兰"],
    "milan": ["AC米兰"],
    "juventus": ["尤文图斯"],
    "juve": ["尤文图斯"],
    "paris saint germain": ["巴黎圣日尔曼"],
    "paris saint-germain": ["巴黎圣日尔曼"],
    "psg": ["巴黎圣日尔曼"],
    "napoli": ["那不勒斯"],
    "roma": ["罗马"],
    "as roma": ["罗马"],
    "lazio": ["拉齐奥"],
    "atalanta": ["亚特兰大"],
    "fiorentina": ["佛罗伦萨"],
    "bayer leverkusen": ["勒沃库森"],
    "leverkusen": ["勒沃库森"],
    "rb leipzig": ["莱比锡红牛"],
    "leipzig": ["莱比锡红牛"],
    "eintracht frankfurt": ["法兰克福"],
    "frankfurt": ["法兰克福"],
    "stuttgart": ["斯图加特"],
    "wolfsburg": ["沃尔夫斯堡"],
    "monchengladbach": ["门兴格拉德巴赫"],
    "gladbach": ["门兴格拉德巴赫"],
    "werder bremen": ["云达不来梅"],
    "bremen": ["云达不来梅"],
    "hoffenheim": ["霍芬海姆"],
    "freiburg": ["弗赖堡"],
    "mainz": ["美因茨"],
    "newcastle": ["纽卡斯尔联"],
    "newcastle united": ["纽卡斯尔联"],
    "aston villa": ["阿斯顿维拉"],
    "west ham": ["西汉姆联"],
    "west ham united": ["西汉姆联"],
    "brighton": ["布赖顿"],
    "everton": ["埃弗顿"],
    "wolves": ["伍尔弗汉普顿"],
    "wolverhampton": ["伍尔弗汉普顿"],
    "fulham": ["富勒姆"],
    "brentford": ["布伦特福德"],
    "crystal palace": ["水晶宫"],
    "nottingham forest": ["诺丁汉森林"],
    "bournemouth": ["伯恩茅斯"],
    "leicester": ["莱切斯特城"],
    "leicester city": ["莱切斯特城"],
    "leeds": ["利兹联"],
    "leeds united": ["利兹联"],
    "southampton": ["南安普敦"],
    "burnley": ["伯恩利"],
    "watford": ["沃特福德"],
    "norwich": ["诺维奇"],
    "norwich city": ["诺维奇"],
    "middlesbrough": ["米德尔斯堡"],
    "blackburn": ["布莱克本"],
    "west brom": ["西布罗姆维奇"],
    "west bromwich albion": ["西布罗姆维奇"],
    "sheffield united": ["谢菲尔德联"],
    "benfica": ["本菲卡"],
    "porto": ["波尔图"],
    "fc porto": ["波尔图"],
    "sporting cp": ["里斯本竞技"],
    "sporting lisbon": ["里斯本竞技"],
    "braga": ["布拉加"],
    "celtic": ["凯尔特人"],
    "rangers": ["格拉斯哥流浪者"],
    "glasgow rangers": ["格拉斯哥流浪者"],
    "galatasaray": ["加拉塔萨雷"],
    "fenerbahce": ["费内巴切"],
    "fenerbahçe": ["费内巴切"],
    "besiktas": ["贝西克塔斯"],
    "beşiktaş": ["贝西克塔斯"],
    "river plate": ["河床"],
    "boca juniors": ["博卡青年"],
    "boca": ["博卡青年"],
    "flamengo": ["弗拉门戈"],
    "palmeiras": ["帕尔梅拉斯"],
    "corinthians": ["科林蒂安"],
    "sao paulo": ["圣保罗"],
    "são paulo": ["圣保罗"],
    "gremio": ["格雷米奥"],
    "grêmio": ["格雷米奥"],
    "internacional": ["巴西国际"],
    "al nassr": ["利雅得胜利"],
    "al hilal": ["利雅得新月"],
    "al ittihad": ["吉达联合"],
    "al ahli": ["吉达国民"],
    "inter miami": ["迈阿密国际"],
    "la galaxy": ["洛杉矶银河"],
    "los angeles galaxy": ["洛杉矶银河"],
    "kashima antlers": ["鹿岛鹿角"],
    "kawasaki frontale": ["川崎前锋"],
    "urawa red diamonds": ["浦和红钻"],
    "yokohama f marinos": ["横滨水手"],
    "vissel kobe": ["神户胜利船"],
    "sanfrecce hiroshima": ["广岛三箭"],
    "gamba osaka": ["大阪钢巴"],
    "kashiwa reysol": ["柏太阳神"],
    "ulsan hyundai": ["蔚山现代"],
    "jeonbuk hyundai": ["全北现代"],
    "fc seoul": ["首尔FC"],
    "pohang steelers": ["浦项制铁"],
    "melbourne city": ["墨尔本城"],
    "melbourne victory": ["墨尔本胜利"],
    "sydney fc": ["悉尼FC"],

    # ── 英文联赛名 ───────────────────────────────────────────────────
    "premier league": ["英超"],
    "epl": ["英超"],
    "championship": ["英冠"],
    "league one": ["英甲"],
    "la liga": ["西甲"],
    "laliga": ["西甲"],
    "serie a": ["意甲"],
    "bundesliga": ["德甲"],
    "ligue 1": ["法甲"],
    "ligue1": ["法甲"],
    "eredivisie": ["荷甲"],
    "primeira liga": ["葡超"],
    "mls": ["美职"],
    "j1 league": ["日职"],
    "j2 league": ["日乙"],
    "k league": ["韩职"],
    "a-league": ["澳超"],
    "a league": ["澳超"],
    "saudi pro league": ["沙职"],
    "champions league": ["欧冠"],
    "ucl": ["欧冠"],
    "europa league": ["欧罗巴"],
    "uel": ["欧罗巴"],
    "conference league": ["欧协联"],
    "fa cup": ["英足总杯"],
    "league cup": ["英联赛杯"],
    "carabao cup": ["英联赛杯"],
    "copa del rey": ["西国王杯"],
    "dfb pokal": ["德国杯"],
    "coupe de france": ["法国杯"],
    "coppa italia": ["意大利杯"],
    "copa libertadores": ["解放者杯"],
    "libertadores": ["解放者杯"],
    "world cup": ["世界杯"],
    "european championship": ["欧洲杯"],
}

_ALIAS_LOOKUP = {k.lower(): v for k, v in _ALIASES.items()}

# 胜负14存档的队名是为票面缩过的（皇马/巴萨/马竞/国米/勒沃…），不能拿全称直接套。
# 这里只维护常见球队的「全称/英文 -> 存档实际写法」；没列到的还能走原文和模糊匹配。
_SFC_ALIASES: dict[str, list[str]] = {
    "皇马": ["皇马"], "皇家马德里": ["皇马"], "real madrid": ["皇马"],
    "巴萨": ["巴萨", "巴萨B"], "巴塞罗那": ["巴萨", "巴萨B"],
    "barcelona": ["巴萨", "巴萨B"], "barca": ["巴萨", "巴萨B"],
    "马竞": ["马竞", "马竞技"], "马德里竞技": ["马竞", "马竞技"],
    "atletico madrid": ["马竞", "马竞技"], "atletico": ["马竞", "马竞技"],
    "曼联": ["曼联"], "曼彻斯特联": ["曼联"],
    "manchester united": ["曼联"], "man united": ["曼联"], "man utd": ["曼联"],
    "曼城": ["曼城"], "曼彻斯特城": ["曼城"],
    "manchester city": ["曼城"], "man city": ["曼城"],
    "热刺": ["热刺"], "托特纳姆热刺": ["热刺"], "tottenham": ["热刺"], "spurs": ["热刺"],
    "国米": ["国米"], "国际米兰": ["国米"], "inter": ["国米"], "inter milan": ["国米"],
    "尤文": ["尤文"], "尤文图斯": ["尤文"], "juventus": ["尤文"], "juve": ["尤文"],
    "拜仁": ["拜仁"], "拜仁慕尼黑": ["拜仁"], "bayern": ["拜仁"], "bayern munich": ["拜仁"],
    "多特": ["多特", "多特蒙"], "多特蒙德": ["多特", "多特蒙"],
    "dortmund": ["多特", "多特蒙"], "bvb": ["多特", "多特蒙"],
    "勒沃": ["勒沃", "勒沃库"], "勒沃库森": ["勒沃", "勒沃库"], "leverkusen": ["勒沃", "勒沃库"],
    "那不勒斯": ["那不勒"], "napoli": ["那不勒"],
    "亚特兰大": ["亚特兰"], "atalanta": ["亚特兰"],
    "阿贾克斯": ["阿贾克"], "ajax": ["阿贾克"],
    "凯尔特人": ["凯尔特"], "celtic": ["凯尔特"],
    "格拉斯哥流浪者": ["流浪者"], "rangers": ["流浪者"],
    "加拉塔萨雷": ["加拉塔"], "galatasaray": ["加拉塔"],
    "费内巴切": ["费内巴"], "fenerbahce": ["费内巴"],
    "皇家社会": ["社会"], "real sociedad": ["社会"],
    "比利亚雷亚尔": ["比利亚"], "villarreal": ["比利亚"],
    "巴伦西亚": ["巴伦西"], "valencia": ["巴伦西"],
    "西班牙人": ["西班人"], "espanyol": ["西班人"],
    "奥萨苏纳": ["奥萨苏"], "osasuna": ["奥萨苏"],
    "法兰克福": ["法兰克"], "frankfurt": ["法兰克"],
    "莱切斯特城": ["莱切城", "莱切斯"],
    "leicester": ["莱切城", "莱切斯"], "leicester city": ["莱切城", "莱切斯"],
    "谢菲尔德联": ["谢菲联"], "sheffield united": ["谢菲联"],
    "毕尔巴鄂竞技": ["毕尔巴"], "athletic bilbao": ["毕尔巴"],
    "纽卡斯尔联": ["纽卡斯"], "newcastle": ["纽卡斯"],
    "西汉姆联": ["西汉姆"], "west ham": ["西汉姆"],
    "南安普敦": ["南安普"], "southampton": ["南安普"],
    "布伦特福德": ["布伦特"], "brentford": ["布伦特"],
    "诺丁汉森林": ["诺丁汉"], "nottingham forest": ["诺丁汉"],
    "沃特福德": ["沃特福"], "watford": ["沃特福"],
    "米德尔斯堡": ["米德尔"], "middlesbrough": ["米德尔"],
    "西布罗姆维奇": ["西布罗"], "west brom": ["西布罗"],
}
_SFC_ALIAS_LOOKUP = {k.lower(): v for k, v in _SFC_ALIASES.items()}

# 历史队名缓存：搜索是低频操作，10 分钟内不必每次都扫两列全表。
_POOL_TTL = 600
_pool_cache: dict[str, tuple[float, list[str]]] = {}

_MAX_FRAGMENTS = 40


def _history_names(db, table: str) -> list[str]:
    if table not in ("jc_history_matches", "sfc_issue_matches"):
        return []
    now = time.time()
    hit = _pool_cache.get(table)
    if hit and now - hit[0] < _POOL_TTL:
        return hit[1]
    rows = db.execute(text(f"""
        SELECT DISTINCT n FROM (
            SELECT home AS n FROM {table} WHERE home IS NOT NULL AND home <> ''
            UNION
            SELECT away FROM {table} WHERE away IS NOT NULL AND away <> ''
        ) x
    """)).fetchall()
    names = [r[0] for r in rows]
    _pool_cache[table] = (now, names)
    return names


def _is_cjk(s: str) -> bool:
    return any("一" <= ch <= "鿿" for ch in s)


def _loose_match(q: str, name: str) -> bool:
    """有序子序列 + 长度差限制。

    皇马 -> 皇家马德里（跳过「家马德」里的 3 个字）；
    巴萨 -> 巴塞罗那 不成立（缺「萨」），这类别名只能走 _ALIASES。
    """
    if q in name:
        return True
    if len(q) < 2:
        return False
    # 允许跳过的字符数不超过 len(q)+2，避免「曼」匹配到所有带曼的球队。
    if len(name) - len(q) > len(q) + 2:
        return False
    i = 0
    for ch in name:
        if i < len(q) and ch == q[i]:
            i += 1
    return i == len(q)


def _english_candidates(db, q: str) -> list[str]:
    """英文词 -> teams 表的中文名（可能为空 / 多个）。"""
    tokens = [t for t in re.split(r"[\s.\-_/]+", q.lower()) if t]
    if not tokens:
        return []
    conds = " AND ".join(f"name LIKE :t{i}" for i in range(len(tokens)))
    params = {f"t{i}": f"%{t}%" for i, t in enumerate(tokens)}
    sql = f"SELECT name_zh, code FROM teams WHERE ({conds})"
    if 2 <= len(q) <= 5:
        sql += " OR UPPER(code) = :code"
        params["code"] = q.upper()
    sql += " LIMIT 30"
    try:
        rows = db.execute(text(sql), params).fetchall()
    except Exception:
        return []
    out: list[str] = []
    for name_zh, _code in rows:
        z = (name_zh or "").strip()
        if z and z not in out:
            out.append(z)
    return out


def expand(db, q: str, table: str) -> tuple[list[str], bool]:
    """把搜索词扩成 SQL LIKE 片段。

    返回 (fragments, exact)：
      exact=True  —— 命中人工别名，调用方只查这些片段（原词丢弃）；
      exact=False —— 原词照常查，再并上动态模糊得到的额外片段。
    """
    raw = (q or "").strip()
    if not raw:
        return [], False
    key = raw.lower()
    is_sfc = table == "sfc_issue_matches"

    if is_sfc:
        sfc_alias = _SFC_ALIAS_LOOKUP.get(key)
        if sfc_alias:
            return list(dict.fromkeys(sfc_alias))[:_MAX_FRAGMENTS], True

    alias = _ALIAS_LOOKUP.get(key)
    if alias:
        return list(dict.fromkeys(alias))[:_MAX_FRAGMENTS], True

    if len(raw) < 2:
        return [], False

    pool = _history_names(db, table)
    found: list[str] = []

    def add(names):
        for n in names:
            if n and n != raw and n not in found:
                found.append(n)

    if _is_cjk(raw):
        # 只做「查询词 -> 历史写法」的正向子序列，不在胜负14里反向硬套全称：
        # 反向会把「马德里」「马里」「皇家」这类碎片带进皇马的结果。
        add(n for n in pool if _loose_match(raw, n))
    else:
        # 英文：先翻成中文，再按中文全称做模糊匹配；z 本身可能就是存档写法。
        for z in _english_candidates(db, raw):
            add([z])
            if is_sfc:
                # 胜负14存缩写（拜仁慕尼黑 -> 拜仁），只认前缀，噪音最小。
                add(n for n in pool if len(n) >= 2 and z.startswith(n))
            else:
                targets = _ALIAS_LOOKUP.get(z.lower()) or [z]
                for t in targets:
                    add(n for n in pool if t in n or _loose_match(t, n))
    return found[:_MAX_FRAGMENTS], False
