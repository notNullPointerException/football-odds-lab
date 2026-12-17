# -*- coding: utf-8 -*-
"""体彩场次 -> ai-football fixture_id 的解析。

【为什么要有这一层】
体彩给的是中文简称（荷兰 / 德国），而 fixtures 表里大量队名是拉丁文
（Netherlands vs Germany）。旧匹配拿体彩中文去比 fixture 的 home_name/away_name
—— 中文比拉丁，重合度恒为 0，算法在那个方向上根本没有信号。
2026-09-24 实测：8 场库里明明有货的欧国联/国际赛，全部因此配不上，页面
fixture_id 显示 null，点不进预测页。而页面上有这场比赛，就必须能预测。

【怎么修】换名源，不换算法。
teams 表同时有 name（拉丁）和 name_zh（中文）两列。拿体彩中文去比 teams.name_zh，
就是中文比中文；只有 name_zh 为空时才退回 fixtures.home_name（它有时也是中文）。
定位用 (home_id, away_id) —— 同一对主客队在同一时刻只可能有一场，不会像
「五场欧国联全排在 02:45」那样撞车。旧算法会被时间窗内的多场候选互相拉平。

【兜底一】teams.name_zh 覆盖率约 44%，中文比不出的走**体彩英文缩写码**（`_decide_by_code`）。
体彩的 `homeTeamCode` 与 `teams.code` 是两套约定，用公共前缀比 + 窗内唯一胜出。
2026-10-07 实测：在售 12 场里队名路线只配上 7 场，加码兜底后 10 场，逐场核验全对。

【兜底二】仍判不出的走 overrides 人工表，不猜。人工指定不仅用于「算法判不出」，
也用于「算法判错了」，所以它排在最前面。

【确定信号】除 overrides（一场一 id）外，还有 `team_aliases.json`（中文队名 -> teams.id）。
体彩可能给全称而 teams.name_zh 只有简称（西布罗姆维奇 vs 西布朗、国际米兰 vs 国米），
模糊重合度会卡在 0.5 上下；别名命中后直接按 teams.id 锁场，是人工确认过的确定映射，
不走 MIN_SCORE/MARGIN，也不猜。

【兜底三 · 自动学名】2026-12-17 起，从库里【已经关联过】的比赛反推中文队名：
odds_snapshots 的 "主 vs 客"、jc_play_snapshots、history_predictions、
sfc_issue_matches，加上 teams.name_zh，合成“某队历史上被叫过哪些中文名”。
候选队名不再只认 teams.name_zh，而是认这组名字；同一名字指向多支队时只保留
明显多数，并列/接近的一律丢弃（宁可判不出，不能锁错场）。这样 26185 那种
`teams.name_zh` 为空、全称又对不上的场次，只要这队以前在任意一个中文源里出现过，
就能自动关联，不必再手写别名。缓存 10 分钟，随关联数据增长自动扩充。

【兜底四 · 青年/女足标记】「荷兰」和「荷兰U17」的中文字集完全一样，原来会打平；
现在队名里的 U17/U19/U21/U23/女足/B队 等标记不一致时降权，避免把成年队和国家队
错配到青年队。

只读，不写任何表。
"""
import json
import re
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from loguru import logger
from sqlalchemy import text

# 开球时间容差（秒）。与 tools/build_jc_map.py 保持一致。
TIME_TOL = 600
# 队名重合度下限
MIN_SCORE = 0.50
# 第一名需领先第二名的分差，否则算平手未拉开
MARGIN = 0.25

_OVERRIDES_FILE = Path(__file__).resolve().parents[2] / "tools" / "jc_overrides.json"
# 中文队名 -> teams.id 的别名表。和 overrides（一场一 id）不同，这张表按【球队】记，
# 同一支队以后每次出现都能直接按 id 定位，不用再赌中文简称的重合度。
_TEAM_ALIASES_FILE = Path(__file__).resolve().parents[2] / "tools" / "team_aliases.json"

# 自动学名的缓存。库里已关联的比赛是不会今天写、明天就没的，10 分钟足够新数据
# 被看到；单进程一份，重建成本是几条只读查询（结果只有一两千个名字）。
_LEARNED_TTL = 600.0
_learned_cache = {"at": 0.0, "map": None}
_learned_lock = threading.Lock()

# 青年队/女足/预备队标记。中文比中文时「荷兰」和「荷兰U17」的汉字集合完全相同，
# 不加这条会被判成 1.00 平手；标记不一致就降权，成年队优先。
_AGE_MARK = re.compile(r"(U1[5-9]|U2[0-3]|女足|女子|女|B队|预备队|青年队)", re.I)

CJK = re.compile(r"[一-鿿]")


def _cjk_set(s: str) -> set:
    return set(CJK.findall(s or ""))


def _side_score(jc_name: str, db_name: str):
    """单侧中文重合度：交集 / 较长者长度。None = 这侧无从比较。

    两侧都是拉丁名时返回 None（不是 0 分）—— 那不是「不匹配」，是「没法比」，
    硬算 0 分会把正确候选压到阈值以下。返回 None 让调用方把该侧排除出均值。
    """
    sa, sb = _cjk_set(jc_name), _cjk_set(db_name)
    if not sb:
        return None
    if not sa:
        return 0.0
    return len(sa & sb) / max(len(sa), len(sb))


def _variant_names(c: dict, side: str, learned: dict) -> set:
    """某候选某一侧的队名集合：自动学名 + fixtures/teams 给的那一份。"""
    names = set(learned.get(c.get(f"{side}_id")) or ())
    base = c.get(f"{side}_zh")
    if base:
        names.add(base)
    return names


def _age_marks(name: str) -> set:
    """把队名里的青年/女足/预备队标记归一成一组可比较的符号。

    `女足`/`女子`/`女` 是同一个意思，必须归一成 W；否则「荷兰女足」和
    「荷兰女子」会被误判成标记不一致而白降权。
    """
    marks = set()
    for m in _AGE_MARK.findall(name or ""):
        m = m.upper()
        if m in ("女足", "女子", "女"):
            marks.add("W")
        elif m in ("B队", "预备队"):
            marks.add("B")
        elif m == "青年队":
            marks.add("Y")
        else:
            marks.add(m)
    return marks


def _variant_factor(sfc_name: str, db_name: str) -> float:
    """青年队/女足/预备队标记不一致时降权。

    「荷兰」和「荷兰U17」的汉字集合完全相同，_side_score 会给 1.00；但这是
    两支队。标记不一致就乘 0.25，让成年队/同名成年队明确胜出；两边标记相同
    （都是 U17，或都没有）则不动。
    """
    return 1.0 if _age_marks(sfc_name) == _age_marks(db_name) else 0.25


def _side_best(sfc_name: str, names: set):
    """在候选一侧的所有中文名里取最高分，返回 (分数, 名字)。"""
    best_s, best_name = None, None
    for name in names:
        s = _side_score(sfc_name, name)
        if s is None:
            continue
        s *= _variant_factor(sfc_name, name)
        if best_s is None or s > best_s:
            best_s, best_name = s, name
    return best_s, best_name


def _code_sim(a: str, b: str) -> float:
    """两个三字母码的【公共前缀比】。0.0 = 首字母就不同。

    体彩的 `homeTeamCode` 与 API-Football 的 `teams.code` 是**两套缩写约定**，
    只有一部分重合：

        相同: GNI=Gnistan  BOT..?  FLA=Flamengo  FLU=Fluminense  HJK  KUP
        不同: 体彩 SAT(桑托斯) vs 库 SAN   BOF(博塔弗戈) vs BOT   GRM(格雷米奥) vs GRE
              体彩 VTL(维多利亚) vs 库 VIT   CHC(沙佩科) vs CHA   PAE(帕尔梅拉斯) vs PAL

    所以**全等会漏掉一大半**，必须放宽到前缀。实测 2026-10-07 在售 12 场：
    全等只能定位 7 场，前缀比 >= 2/3 能定位 10 场，且逐场人工核对全部正确。
    """
    a, b = (a or "").strip().upper(), (b or "").strip().upper()
    if not a or not b:
        return 0.0
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n / max(len(a), len(b))


# 一对码要算「认得出这支队」的下限。2/3 是实测下限：GRM/GRE、VTL/VIT、BHA/BAH
# 都是 0.667 且逐场核验正确；再降到 1/3 就开始把无关球队认成一支。
MIN_CODE_SCORE = 0.66


def load_overrides() -> dict:
    """人工兜底表：{"<销售日> <体彩编号>": fixture_id}。读不到就当空表。"""
    try:
        raw = json.loads(_OVERRIDES_FILE.read_text(encoding="utf-8"))
        return {str(k): int(v) for k, v in raw.items() if v}
    except Exception as e:
        logger.debug(f"读取 jc_overrides.json 失败(不影响自动匹配): {e}")
        return {}


def _alias_key(name) -> str:
    """别名键只去掉排版空白；不做模糊归一化 —— 这是『确定信号』，必须精确命中。"""
    return re.sub(r"\s+", "", str(name or "")).strip()


def load_team_aliases() -> dict:
    """中文队名（全称/简称）-> teams.id 的人工别名表。

    为什么单开一张表：`teams.name_zh` 覆盖率只有约 44%，而且有值时也常是简称
    （西布朗 / 谢菲联 / 国米），体彩胜负彩却可能给全称（西布罗姆维奇 / 谢菲尔德联 /
    国际米兰）。中文比不中就只能猜，而猜错比配不上更危险（会把别场的赔率/预测
    贴到这场上）。别名是人工确认过的确定映射，命中后直接按 teams.id 锁场，
    完全不参与 MIN_SCORE / MARGIN 的模糊判定。

    文件格式：{"西布罗姆维奇": 60, "谢菲尔德联": 62, ...}，也兼容
    {"aliases": {...}} 包一层。键值都只去空白；值转不成 int 的行直接跳过。
    读不到/坏文件 = 空表，自动匹配照常走，绝不影响主流程。
    """
    try:
        raw = json.loads(_TEAM_ALIASES_FILE.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("aliases"), dict):
            raw = raw["aliases"]
        out = {}
        for k, v in (raw or {}).items():
            key = _alias_key(k)
            try:
                tid = int(v)
            except (TypeError, ValueError):
                continue
            if key and tid:
                out[key] = tid
        return out
    except Exception as e:
        logger.debug(f"读取 team_aliases.json 失败(不影响自动匹配): {e}")
        return {}


def _merge_name_rows(rows) -> dict:
    """(team_id, 中文名) 列表 -> {team_id: {中文名}}，歧义名直接丢掉。

    同一个中文名在库里可能指向两支队（实测「桑德兰」有 1 条错关联指向中日德兰，
    正确队有 39 条；「罗马」35:1）。规则：
      · 只指向一支队 -> 收；
      · 多支队 -> 必须「至少 3 次、且不少于第二名的 3 倍」，否则视为真歧义
        （例如同一个中文名对应两支不同球队，1:1）不收。
    宁可少认几个名字，也不能让一个歧义名把比赛锁到错误球队上。
    """
    counts: dict = {}
    for tid, name in rows:
        try:
            tid = int(tid)
        except (TypeError, ValueError):
            continue
        key = _alias_key(name)
        if not tid or not key:
            continue
        by_tid = counts.setdefault(key, {})
        by_tid[tid] = by_tid.get(tid, 0) + 1

    out: dict = {}
    for name, by_tid in counts.items():
        ranked = sorted(by_tid.items(), key=lambda x: -x[1])
        top, n = ranked[0]
        second = ranked[1][1] if len(ranked) > 1 else 0
        if len(ranked) == 1 or (n >= 3 and n >= 3 * second):
            out.setdefault(top, set()).add(name)
    return out


def _query_rows(db, sql: str):
    """自动学名是附加信号：任何一张表/列不存在都只记 debug，绝不影响主匹配。"""
    try:
        return db.execute(text(sql)).all()
    except Exception as e:
        logger.debug(f"自动学名查询失败(不影响匹配): {type(e).__name__}: {e}")
        return []


def _learned_team_names(db) -> dict:
    """team_id -> 这支队历史上出现过的中文名集合（10 分钟缓存）。

    数据源全部是【已经成功关联过 fixture】的行，所以名字和 team id 的对应
    来自实际比赛，而不是猜出来的；随着新的关联写回，覆盖会自动扩大。
    """
    now = time.time()
    cached = _learned_cache["map"]
    if cached is not None and now - _learned_cache["at"] < _LEARNED_TTL:
        return cached

    rows: list = []
    for r in _query_rows(db, """
        SELECT id, name_zh FROM teams
        WHERE name_zh IS NOT NULL AND TRIM(name_zh) <> ''
    """):
        rows.append((r[0], r[1]))
    for r in _query_rows(db, """
        SELECT DISTINCT f.home_id, f.away_id, o.match_label
        FROM odds_snapshots o JOIN fixtures f ON f.id = o.fixture_id
        WHERE o.fixture_id IS NOT NULL AND o.match_label LIKE '% vs %'
    """):
        home, _, away = str(r[2] or "").partition(" vs ")
        rows.append((r[0], home))
        rows.append((r[1], away))
    for r in _query_rows(db, """
        SELECT DISTINCT f.home_id, f.away_id, s.home, s.away
        FROM jc_play_snapshots s JOIN fixtures f ON f.id = s.fixture_id
        WHERE s.fixture_id IS NOT NULL
    """):
        rows.append((r[0], r[2]))
        rows.append((r[1], r[3]))
    for r in _query_rows(db, """
        SELECT DISTINCT f.home_id, f.away_id, hp.home, hp.away
        FROM history_predictions hp JOIN fixtures f ON f.id = hp.fixture_id
        WHERE hp.fixture_id IS NOT NULL
    """):
        rows.append((r[0], r[2]))
        rows.append((r[1], r[3]))
    for r in _query_rows(db, """
        SELECT DISTINCT f.home_id, f.away_id, m.home, m.away
        FROM sfc_issue_matches m JOIN fixtures f ON f.id = m.fixture_id
        WHERE m.fixture_id IS NOT NULL
    """):
        rows.append((r[0], r[2]))
        rows.append((r[1], r[3]))

    mapping = _merge_name_rows(rows)
    with _learned_lock:
        _learned_cache["at"] = time.time()
        _learned_cache["map"] = mapping
    return mapping


def invalidate_learned_names() -> None:
    """清掉自动学名缓存。工具/测试写完新关联后调一下，不必等 10 分钟。"""
    with _learned_lock:
        _learned_cache["at"] = 0.0
        _learned_cache["map"] = None


def _alias_narrow(cands: list, home_zh: str, away_zh: str, aliases: dict | None):
    """用人工别名把候选缩到这两支队；返回 (narrowed, 说明) 或 (None, None)。

    · 只有至少一侧命中别名才返回 narrowed，否则返回 None（调用方保持原候选）。
    · 单侧命中也可以缩：一支队同一天只会踢一场，缩完若只剩一场就是确定答案。
    · 两侧都命中却缩成空 = 别名和新候选矛盾（别名写错/日期不对）—— 返回 [] 让
      调用方退回原候选，不能因为一条坏别名把本来能匹配的比赛判死。
    """
    if not aliases:
        return None, None
    hid = aliases.get(_alias_key(home_zh))
    aid = aliases.get(_alias_key(away_zh))
    if not hid and not aid:
        return None, None
    out = cands
    desc = []
    if hid:
        out = [c for c in out if c["home_id"] == hid]
        desc.append(f"主 {home_zh}->#{hid}")
    if aid:
        out = [c for c in out if c["away_id"] == aid]
        desc.append(f"客 {away_zh}->#{aid}")
    return out, "、".join(desc)


def _parse_kickoff(s: str):
    s = (s or "").replace("T", " ")[:19]
    for f in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(s, f)
        except ValueError:
            pass
    return None


def _candidates_between(db, lo: datetime, hi: datetime):
    """[lo, hi] 区间内的候选 fixture，带两侧队名的中文。

    名源优先 teams.name_zh，为空才退回 fixtures 上的 home_name/away_name ——
    这一行就是整个修复的核心。
    """
    rows = db.execute(text("""
        SELECT f.id, f.league_name, f.date, f.home_id, f.away_id,
               f.home_name AS home_raw, f.away_name AS away_raw,
               COALESCE(th.name_zh, f.home_name) AS home_zh,
               COALESCE(ta.name_zh, f.away_name) AS away_zh,
               th.code AS home_code, ta.code AS away_code
        FROM fixtures f
        LEFT JOIN teams th ON th.id = f.home_id
        LEFT JOIN teams ta ON ta.id = f.away_id
        WHERE f.date >= :lo AND f.date <= :hi
        ORDER BY f.date
    """), {"lo": lo, "hi": hi}).mappings().all()

    # 候选带上「这支队历史上被叫过的所有中文名」：teams.name_zh 为空时，
    # 仍然可以用别处关联过的中文名做比较（见 _learned_team_names）。
    learned = _learned_team_names(db)
    out = []
    for row in rows:
        c = dict(row)
        c["home_zhs"] = _variant_names(c, "home", learned)
        c["away_zhs"] = _variant_names(c, "away", learned)
        out.append(c)
    return out


def _candidates(db, kickoff: datetime, tol: int = TIME_TOL):
    """竞彩用：开球时刻 ±tol 秒的候选。"""
    return _candidates_between(db, kickoff - timedelta(seconds=tol),
                               kickoff + timedelta(seconds=tol))


def _window(cands: list, kickoff: datetime, tol: int = TIME_TOL) -> list:
    """从预加载的大窗口候选里，筛出这一场自己的 ±tol 秒候选。

    批量解析（一个销售日 40+ 场）时原来每场都要单独打一次 DB —— 一页
    /api/jc/matches 会打出 100 多次往返，其中 99% 的查询范围互相重叠。
    改成整批拉一次、在 Python 里筛：候选行按 date 有序，单场窗口内通常是
    0~8 行，筛起来是纯内存操作。
    """
    lo = kickoff - timedelta(seconds=tol)
    hi = kickoff + timedelta(seconds=tol)
    return [c for c in cands if lo <= c["date"] <= hi]


def _parse_day(s: str):
    """"2026-09-29" / "2026-09-29 02:45:00" 都归零到当天 00:00。解不出返回 None。"""
    s = (s or "").strip().replace("T", " ")
    kt = _parse_kickoff(s)
    if kt is not None:
        return kt.replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        return datetime.strptime(s[:10], "%Y-%m-%d")
    except ValueError:
        return None


def _decide(cands: list, home_zh: str, away_zh: str,
            scope: str = "窗内", scope_long: str = "时间窗内") -> dict:
    """在有候选的前提下，按两侧中文名重合度挑一个。

    scope / scope_long 只影响【说明文字】：竞彩是「时间窗内」，胜负彩是「当日」——
    两者窗口宽度差 144 倍，理由里必须能看出是哪条路径判的，否则出事没法回溯。
    cands 必须非空（空候选由各自的调用方给更贴切的理由）。
    """
    scored = []
    for c in cands:
        h_names = c.get("home_zhs") or ({c["home_zh"]} if c.get("home_zh") else set())
        a_names = c.get("away_zhs") or ({c["away_zh"]} if c.get("away_zh") else set())
        sh, nh = _side_best(home_zh, h_names)
        sa, na = _side_best(away_zh, a_names)
        parts = [p for p in (sh, sa) if p is not None]
        s = sum(parts) / len(parts) if parts else None
        scored.append((s, c, nh, na))
    # None 排最后（当 -1 处理）
    scored.sort(key=lambda x: -(x[0] if x[0] is not None else -1))

    best_s, best, best_h, best_a = scored[0]
    second_s = scored[1][0] if len(scored) > 1 else None
    # 说明文字优先用真正对上的那个别名（可能来自历史学名，不是 c["home_zh"]）。
    best_h = best_h or best.get("home_zh")
    best_a = best_a or best.get("away_zh")

    if best_s is None:
        # 两侧的名字都无从比对（name_zh 为空且 fixture 上也是拉丁名）
        if len(cands) == 1:
            return {"fixture_id": best["id"],
                    "how": f"两侧拉丁名无从比对，{scope_long}唯一"}
        return {"fixture_id": None,
                "how": f"两侧拉丁名无从比对，且{scope_long}有 {len(cands)} 个候选，无法定"
                       f"（补 teams.name_zh 或写 overrides）"}

    if best_s < MIN_SCORE:
        return {"fixture_id": None,
                "how": f"最佳队名重合度仅 {best_s:.2f} < {MIN_SCORE}"
                       f"（{scope} {len(cands)} 个候选，最佳 {best_h} vs {best_a}）"
                       f" → 多半是 teams.name_zh 缺失，写 overrides"}

    if second_s is not None and (best_s - second_s) < MARGIN:
        second_h = scored[1][2] or scored[1][1].get("home_zh")
        return {"fixture_id": None,
                "how": f"平手未拉开：{best_s:.2f} vs {second_s:.2f}"
                       f"（{best_h} / {second_h}）"}

    tag = f"队名重合 {best_s:.2f}"
    if len(cands) == 1:
        tag += f"（{scope}唯一）"
    elif second_s is None:
        # 窗内还有候选，但它们两侧都没有中文名可比 —— 拿不到反证，只能靠这一侧的正证。
        # 明说，别让它看起来像「领先很多」。
        tag += f"（{scope} {len(cands)} 候选，其余无中文名可比，没验过）"
    else:
        # 打【次佳的分】而不是分差 —— 「领先 0.00」会被读成「并列」，实际是次佳那场
        # 一个汉字都没对上，两道差得远。
        tag += f"（{scope} {len(cands)} 候选，次佳 {second_s:.2f}）"
    return {"fixture_id": best["id"], "how": tag}


def _decide_by_code(cands: list, home_code: str, away_code: str,
                    scope_long: str = "时间窗内") -> dict | None:
    """队名判不出时的兜底：用体彩的英文缩写码定位。判不出返回 None。

    【为什么需要】体彩给的是中文简称，库里大量队名只有拉丁名（`teams.name_zh`
    覆盖约 44%，巴甲/芬超几乎全空）。中文比拉丁重合度恒为 0，算法在那个方向上
    根本没有信号 —— 2026-10-07 在售 12 场里 5 场因此配不上。码是独立于语言的一路。

    【为什么用前缀不用全等】见 `_code_sim`：两套缩写约定只有部分重合。

    【为什么安全】这些码在**全库**层面高度歧义（`COR` 命中 6 支队、`CHA` 6 支、
    `GRE` 6 支），但 ±10 分钟窗内通常只有 2~8 场，判别力足够。因此这里有两道闸：
    ① 最佳得分 >= MIN_CODE_SCORE  ② 必须**严格**领先次佳（并列一律不猜）。
    过不了就返回 None —— 宁可判不出（页面显示 null、写 overrides），也不能猜错
    （猜错会把别场的赔率/模型挂到这场上，比 null 危险得多）。
    """
    hc, ac = (home_code or "").strip().upper(), (away_code or "").strip().upper()
    if not hc and not ac:
        return None

    scored = []
    for c in cands:
        sh = _code_sim(hc, c["home_code"])
        sa = _code_sim(ac, c["away_code"])
        # (排序分, 最强单侧分, 候选)
        scored.append((round(sh + sa, 4), round(max(sh, sa), 4), c))
    scored.sort(key=lambda x: -x[0])
    best_s, best_side, best = scored[0]
    # 🔴 闸门判的是【最强单侧】，不是总和。MIN_CODE_SCORE 那 2/3 是拿单侧实测定的
    #    （GRM/GRE 就是一侧 0.667）；若拿总和去比，两侧各只共享首字母
    #    （各 1/3、和 0.667）也会过闸 —— 那等于「首字母同就算认得出」，太薄。
    #    这是合成用例实测抓出来的（AZZ/DZZ vs ABC/DEF 必须拒），别改回总分。
    if best_side < MIN_CODE_SCORE:
        return None

    second_s = scored[1][0] if len(scored) > 1 else None
    if second_s is not None and best_s <= second_s:
        return None

    tail = f"，次佳 {second_s:.2f}" if second_s is not None else ""
    return {"fixture_id": best["id"],
            "how": f"队名判不出，体彩码兜底 {hc}/{ac} ≈ 库里 "
                   f"{best['home_code']}/{best['away_code']}"
                   f"（相似 {best_s:.2f}，{scope_long} {len(cands)} 候选{tail}）"}



def resolve(db, home_zh: str, away_zh: str, kickoff_str: str,
            day: str = None, num: str = None, overrides: dict = None,
            home_code: str = None, away_code: str = None,
            cands: list = None, aliases: dict = None) -> dict:
    """把一场体彩比赛解析成 fixture_id。

    返回 {"fixture_id": int|None, "how": str}。how 是给人看的解析依据，
    配不上时也写清楚为什么 —— 页面/日志都靠它，别静默返回 None。

    三层，前一层判不出才走下一层，**下层绝不覆盖上层的成功结果**：
        0) 人工 overrides
        1) 队名中文重合度（_decide）
        2) 体彩英文缩写码（_decide_by_code）—— 中文比拉丁时队名那条恒无信号

    `cands` 是可选的大窗口预加载候选（`_candidates_between` 的结果）。
    传了就按本场开球时刻在内存里筛，不再单独查库 —— 批量解析时用。
    """
    kt = _parse_kickoff(kickoff_str)
    if kt is None:
        return {"fixture_id": None, "how": "体彩没给开球时间，无从匹配"}

    # 0) 人工兜底优先。不仅用于「算法判不出」，也用于「算法判错了」，
    #    所以必须能覆盖后面所有分支。
    ov = load_overrides() if overrides is None else overrides
    fid = ov.get(f"{day} {num}")
    if fid:
        return {"fixture_id": fid, "how": "人工指定"}

    cands = _candidates(db, kt) if cands is None else _window(cands, kt)
    if not cands:
        return {"fixture_id": None,
                "how": f"库里没有（{kt:%Y-%m-%d %H:%M} 前后 {TIME_TOL}s 内 0 场）→ 是同步问题，重建映射没用"}

    # 人工别名优先于模糊判定：别名是确定映射，命中就不需要再过 MIN_SCORE/MARGIN。
    # 缩窄后仍有多个候选时继续走 _decide（只缩小范围，不改变判定阈值）。
    aliases = load_team_aliases() if aliases is None else aliases
    narrowed, alias_why = _alias_narrow(cands, home_zh, away_zh, aliases)
    if narrowed is not None:
        if len(narrowed) == 1:
            c = narrowed[0]
            return {"fixture_id": c["id"],
                    "how": f"队名别名锁定（{alias_why}，±{TIME_TOL}s 窗内唯一）"}
        if narrowed:
            cands = narrowed

    r = _decide(cands, home_zh, away_zh)
    if r["fixture_id"]:
        return r

    rc = _decide_by_code(cands, home_code, away_code)
    if rc:
        # 把队名那次的判词接在理由后面 —— 两条信号打架时，回溯时必须看得见另一条。
        rc["how"] += f"；队名路线判词: {r['how']}"
        return rc
    return r


def resolve_by_day(db, home_zh: str, away_zh: str, day: str,
                   day_key: str = None, num: str = None, overrides: dict = None,
                   cands: list = None, aliases: dict = None) -> dict:
    """胜负彩专用：它【只给日期、不给开球时间】，走不了 resolve 的 ±10 分钟时间窗。

    实测（2026-09-28，期号 26134）：胜负彩的 startTime 与库里 fixtures.date 是
    同一个自然日 —— 9-29 那批 7 场全落在 9-29，9-30 那批 7 场全落在 9-30。
    所以窗口取整天。

    ⚠️ 当日候选有 170 场上下（是竞彩时间窗的几百倍），**完全靠 MIN_SCORE + MARGIN
    两道闸挡**。因此这条路径只在竞彩关联失败时才用（见 sfc.py），**永远不覆盖竞彩路径**，
    且 how 里写「当日」而不是「窗内」—— 两者窗口宽度差 144 倍，回溯时必须能分辨。

    overrides 的键：胜负彩没有「销售日」，用**比赛日**顶上，即
    `"2026-09-29 1"`（`<startTime 的日期> <matchNum>`）。
    🔴 别写成竞彩那种 `"2026-09-29 周日001"` —— 那是另一条路径的键，这里查不到。
    """
    d = _parse_day(day)
    if d is None:
        return {"fixture_id": None, "how": "胜负彩没给日期，无从匹配"}

    ov = load_overrides() if overrides is None else overrides
    # 🔴 day_key 不给就【退回解析出来的比赛日】。原来这里直接 f"{day_key} {num}"，
    #    而 sfc.py 不传 day_key → 键恒为 "None 1"，**人工指定这条路永远走不到**
    #    （overrides 里的键形如 "2026-09-20 周日024"，一个都对不上）。
    #    症状是「写了 overrides 却没生效」却没有任何报错，最难查的那种。
    key_day = day_key if day_key is not None else d.strftime("%Y-%m-%d")
    fid = ov.get(f"{key_day} {num}")
    if fid:
        return {"fixture_id": fid, "how": "人工指定"}

    if cands is None:
        cands = _candidates_between(db, d, d + timedelta(days=1) - timedelta(seconds=1))
    if not cands:
        return {"fixture_id": None,
                "how": f"库里没有（{d:%Y-%m-%d} 全天 0 场）→ 是同步问题，重建映射没用"}

    # 胜负彩的当日候选有 700+ 场，别名缩窄在这里价值最大：按 teams.id 一锁，
    # 后面就不必拿全称/简称去和几百个拉丁名拼重合度。
    aliases = load_team_aliases() if aliases is None else aliases
    narrowed, alias_why = _alias_narrow(cands, home_zh, away_zh, aliases)
    if narrowed is not None:
        if len(narrowed) == 1:
            c = narrowed[0]
            return {"fixture_id": c["id"],
                    "how": f"队名别名锁定（{alias_why}，当日唯一）"}
        if narrowed:
            cands = narrowed

    return _decide(cands, home_zh, away_zh, scope="当日", scope_long="当日")


def preload_day_candidates(db, days: list) -> dict:
    """一次查出多天的候选，返回 {"YYYY-MM-DD": [cand, ...]}。

    胜负彩的兜底路径是「按比赛日全天」逐个查 —— 一期最多 3 天、十几场没关联上
    就要打十几次 DB，每次返回 100~200 行且日期范围高度重叠。这里把整段日期
    一次拉回来再分组，调用方用 `resolve_by_day(..., cands=by_day.get(d))`。
    解析不出的日期直接跳过（`_parse_day` 返回 None 的属于上游脏数据）。
    """
    parsed = []
    for day in days:
        d = _parse_day(day)
        if d is not None and d not in parsed:
            parsed.append(d)
    if not parsed:
        return {}
    lo, hi = min(parsed), max(parsed) + timedelta(days=1) - timedelta(seconds=1)
    # 先给每个解析成功的日期建空桶：某天真的 0 场时调用方拿到 [] 就是
    # 「已经查过、确实没有」，不会因为 .get 返回 None 又单独查一次。
    out: dict = {d.strftime("%Y-%m-%d"): [] for d in parsed}
    for c in _candidates_between(db, lo, hi):
        out.setdefault(c["date"].strftime("%Y-%m-%d"), []).append(c)
    return out


def resolve_batch(db, matches: list, day: str) -> None:
    """就地给一批体彩 match dict 填上 fixture_id / fixture_match 说明。

    overrides 只读一次盘 —— 一场一读会把同一个文件读 50 遍，纯浪费。

    🔴 候选也整批只查一次。老版本每场各查一次 ±10 分钟（一个销售日 40+ 场
    = 40+ 次往返，范围大量重叠），/api/jc/matches 三个销售日合计上百次查询，
    这是该端点最大的本地耗时。现在按本批最早/最晚开球时间拉一个大窗口，
    每场在内存里 `_window` 筛自己的 ±10 分钟 —— 判定逻辑完全没动，
    只是把「查询」从 O(场次) 降到 O(1)。
    """
    ov = load_overrides()
    aliases = load_team_aliases()
    kts = [_parse_kickoff(m.get("kickoff", "")) for m in matches]
    ks = [k for k in kts if k is not None]
    wide = (_candidates_between(db, min(ks) - timedelta(seconds=TIME_TOL),
                                max(ks) + timedelta(seconds=TIME_TOL))
            if ks else [])
    for m, kt in zip(matches, kts):
        r = resolve(db, m.get("home", ""), m.get("away", ""), m.get("kickoff", ""),
                    day=day, num=m.get("match_num"), overrides=ov,
                    home_code=m.get("home_code"), away_code=m.get("away_code"),
                    cands=wide, aliases=aliases)
        m["fixture_id"] = r["fixture_id"]
        m["fixture_match"] = r["how"]
