# -*- coding: utf-8 -*-
"""500彩票网「平均欧赔」—— 竞彩页的免费实时欧赔源。

为什么不用 API-Football 取欧赔：
  · 体彩官网 getMatchCalculatorV1 只给竞彩盘 had/hhad，【没有欧赔】；
  · API-Football /odds 按场计费，要做成实时（几十场 × 几分钟一刷）会烧额度；
  · 500 的 ouzhi 接口是公开 JSON，一场一个 fid，最新一条在最前，几分钟一更。

口径：
  · 默认（不带 cid）= 500 的【平均值】。页面原文：排除交易所后的所有公司
    指数平均数，是市场对这场态度的集合反映。不是某一家公司，也不是竞彩盘。
  · 返回 [主胜, 平, 客胜, 返还率%, 更新时间, ...]；我们只取最新一条。
  · 去水概率用等比归一化，和 jc.py 的 _devig 同口径，仅用于 tooltip。

映射：
  · 竞彩：trade.500.com/jczq/ 一页给当前 3 个销售日，每行带 data-matchnum
    （"周五002"）和 data-fixtureid（500 自己的 fid）。按 match_num 对齐，不靠队名猜。
  · 胜负14：trade.500.com/sfc/?expect=期号 一页给 14 场，行里的
    td-no / data-cid 就是体彩官网的 matchNum（1..14），同样不靠队名猜。
    竞彩与胜负彩是两批比赛，不能拿竞彩的 match_num 去套胜负彩。

边界：
  · 只做增强列。任何失败都让 eu 为空（页面显示「欧 –」），不拿存档价冒充，
    绝不让欧赔拖垮盘口页。
  · 500 要 UA + Referer，裸请求会吃 EdgeOne 567；Referer 只要 500 系域名即可。
  · 境外直连 500 会超时/567：显式走 EU_ODDS_PROXY（大陆中转，留空回退
    SPORTTERY_PROXY），刷新按 60s 一轮，不跟竞彩盘 15s 的频率打上游。
  · 限流处理：429/403/567/HTML 挑战页立即熔断（认 Retry-After），期间显示空；
    5xx 只快速重试一次；限流类绝不原地重试，避免把短期限流打成长期封禁。
"""
import concurrent.futures
import json
import random
import re
import threading
import time
import urllib.error
import urllib.request

from loguru import logger

from app.core.config import settings

_TRADE_URL = "https://trade.500.com/jczq/"
_SFC_URL = "https://trade.500.com/sfc/"
_ODDS_URL = "https://odds.500.com/fenxi1/json/ouzhi.php?fid={fid}"
_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36")

# 欧赔不跟竞彩盘的 15s 缓存同频：500 是第三方免费源，按「分钟」更新，
# 15s 一轮 37 个请求会把大陆中转和 500 一起打限流（实测 567/超时 → 熔断整列空白）。
# 60s 足够跟住盘口变化，也把请求量压到原来的 1/4。
_MAP_TTL = 300.0
_MAP_FAIL_TTL = 300.0
_ODDS_TTL = 60.0
_ODDS_FAIL_TTL = 60.0
# 胜负14 的欧赔只做「有参考价」用，变化比竞彩盘慢；14 场一轮请求不跟 15s
# 的赛事缓存同频，避免把 500 打出限流。映射页跟着期号走，5 分钟足够。
_SFC_MAP_TTL = 300.0
_SFC_MAP_FAIL_TTL = 60.0
_SFC_ODDS_TTL = 120.0
_SFC_ODDS_FAIL_TTL = 30.0
_CIRCUIT_TTL = 600.0
_MAP_TIMEOUT = 8.0
_ODDS_TIMEOUT = 5.0
_MAX_WORKERS = 10
# 一整波都是失败（且至少这么多场）就认为上游被挡，直接熔断，别让每场都等超时。
_BLOCK_AFTER = 6
# 429/403/567 是「限流/被挡」而不是「这场没盘」：命中一个就立即熔断。
_RATE_LIMIT_STATUS = {403, 429, 567}
# 5xx 多为瞬时故障，快速重试一次；限流类绝不原地重试（越重试越封）。
_RETRY_STATUS = {500, 502, 504}
_RETRY_DELAY = 0.5
# 刚预热/刚抓过时 manual refresh 也不再重复打上游（预热与 attach 是同一次构建）。
_FORCE_MIN_AGE = 1.0

def _proxy_url() -> str:
    """500 的大陆中转。显式配置优先，其次复用体彩中转；都空 = 直连。

    ⚠️ 只读配置里的中转，绝不读系统代理/环境变量：本机系统代理曾指向死端口，
    urllib 默认会读，导致 500 请求绕进一个不可控的出口。香港直连 500 会超时/567，
    大陆中转实测 1~2s 且稳定。
    """
    return (settings.eu_odds_proxy or settings.sporttery_proxy or "").strip()


def _opener():
    proxy = _proxy_url()
    if proxy:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


_lock = threading.Lock()
_map_cache = {"at": 0.0, "rows": {}, "ok": False}
_odds_cache = {}          # fid -> {"at": float, "data": dict | None}
_circuit = {"until": 0.0, "why": ""}

# 胜负14 的映射/赔率单独缓存：期号不同、TTL 也不同，不能和竞彩的
# 「当天 3 个销售日」共用一份。_sfc_lock 只保护这两张表，不阻塞竞彩映射。
_sfc_lock = threading.Lock()
_sfc_map_cache = {}       # issue -> {"at": float, "rows": dict, "ok": bool}
_sfc_odds_cache = {}      # fid -> {"at": float, "data": dict | None}

_TR_RE = re.compile(r"<tr\b([^>]*)>", re.I | re.S)
_SFC_ROW_RE = re.compile(r"<tr\b([^>]*)>(.*?)</tr>", re.I | re.S)
_INPUT_RE = re.compile(r"<input\b([^>]*)>", re.I)
_SFC_NO_RE = re.compile(r'class="[^"]*td-no[^"]*"\s*>\s*(\d+)\s*<', re.I)
_SFC_FID_RE = re.compile(r"ouzhi-(\d+)\.shtml", re.I)
_SFC_END_RE = re.compile(r'class="[^"]*td-endtime[^"]*"[^>]*>(.*?)</td>', re.I | re.S)
_ATTR_RE = re.compile(r'data-([a-z0-9_-]+)="([^"]*)"', re.I)


def _get(url: str, referer: str, timeout: float) -> bytes:
    req = urllib.request.Request(url, headers={
        "User-Agent": _UA,
        "Referer": referer,
        "Accept": "application/json, text/html, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
    })
    with _opener().open(req, timeout=timeout) as r:
        return r.read()


def parse_trade_page(text: str) -> dict:
    """把 500 竞彩在售页解析成 match_num -> 500 场次信息。纯函数，便于单测。"""
    out = {}
    for tag in _TR_RE.finditer(text or ""):
        attrs = {k.lower(): v for k, v in _ATTR_RE.findall(tag.group(1))}
        num = (attrs.get("matchnum") or "").strip()
        fid = (attrs.get("fixtureid") or "").strip()
        if not num or not fid.isdigit():
            continue
        out[num] = {
            "fid": fid,
            "home": attrs.get("homesxname") or "",
            "away": attrs.get("awaysxname") or "",
            "date": attrs.get("matchdate") or "",
            "time": attrs.get("matchtime") or "",
            "league": attrs.get("simpleleague") or "",
        }
    return out


def parse_sfc_issue(text: str) -> str | None:
    """从 500 胜负彩页面抓当前/请求期号（hidden input name=expect）。

    页面里的 `expect` 会回显请求的期号，`curexp` 才是当前在售期；这里只要
    `expect`，用来确认上游确实给了我们要的那一期，防止拿错期次的队名去挂赔率。
    """
    for tag in _INPUT_RE.finditer(text or ""):
        # 普通属性（name/type/id/value）没有 data- 前缀，单独抓。
        plain = dict(re.findall(r'([a-z0-9_-]+)="([^"]*)"', tag.group(1), re.I))
        if (plain.get("name") or "").lower() == "expect":
            v = (plain.get("value") or "").strip()
            return v if v.isdigit() else None
    return None


def parse_sfc_page(text: str) -> dict:
    """把 500 胜负彩页面解析成 场次号 -> {fid, vs, end}。

    场次号优先取行上的 data-cid，其次取 `td-no`；两者都是体彩官网的
    matchNum（1..14），直接和 `/api/sfc/matches` 的 `no` 对齐。
    `vs`/`end` 只用于调试和日期兜底，不参与匹配。
    """
    out = {}
    for m in _SFC_ROW_RE.finditer(text or ""):
        attrs = {k.lower(): v for k, v in _ATTR_RE.findall(m.group(1))}
        body = m.group(2)
        fid_m = _SFC_FID_RE.search(body)
        if not fid_m:
            continue
        no = (attrs.get("cid") or "").strip()
        if not no:
            no_m = _SFC_NO_RE.search(body)
            no = no_m.group(1) if no_m else ""
        if not no.isdigit():
            continue
        end_m = _SFC_END_RE.search(body)
        end = re.sub(r"<[^>]+>", "", end_m.group(1)).strip() if end_m else ""
        out[no] = {
            "fid": fid_m.group(1),
            "vs": attrs.get("vs") or "",
            "end": end,
        }
    return out


def parse_odds(raw) -> dict | None:
    """解析 ouzhi.php 返回的历史数组，取最新一条；无效/不足三项返回 None。"""
    try:
        data = json.loads(raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, list) or not data:
        return None
    latest = data[0]
    if not isinstance(latest, (list, tuple)) or len(latest) < 5:
        return None
    try:
        h, d, a = float(latest[0]), float(latest[1]), float(latest[2])
        payback = float(latest[3])
    except (TypeError, ValueError):
        return None
    # 1.01 以下不是正常欧赔；上限只防脏数据，不参与业务判断。
    if not all(1.01 <= x <= 1000 for x in (h, d, a)):
        return None
    inv = [1 / h, 1 / d, 1 / a]
    total = sum(inv)
    if not (0.5 < total < 2.0):
        return None
    return {
        "h": h, "d": d, "a": a,
        "p_h": round(inv[0] / total, 4),
        "p_d": round(inv[1] / total, 4),
        "p_a": round(inv[2] / total, 4),
        "payback": round(payback, 2),
        "snapshot": str(latest[4] or ""),
        "bookmaker": "平均欧赔",
        "source": "500",
    }


def _brief(raw, limit: int = 160) -> str:
    if not raw:
        return ""
    text = raw[:limit].decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)[:limit]
    return " ".join(text.split())


def _retry_after(headers) -> float:
    """Retry-After 只认秒数（HTTP-date 少见，解析失败按 0）。"""
    try:
        raw = headers.get("Retry-After") if headers else None
        return max(0.0, min(float(str(raw).strip()), 3600.0)) if raw else 0.0
    except (TypeError, ValueError):
        return 0.0


def _classify_http(status: int, body: bytes = b""):
    """HTTP 失败分类 -> (kind, blocked, rate_limit)。纯函数，便于单测。"""
    if status in _RATE_LIMIT_STATUS:
        return f"HTTP{status}", True, True
    html = (body or b"").lstrip()[:1] == b"<"
    if html and status < 500:
        # 4xx 却是 HTML = 多半是 WAF/挑战页；5xx 的 HTML 只是错误页，按普通故障处理。
        return f"HTTP{status}+HTML挑战页", True, True
    return f"HTTP{status}", status >= 500, False


_CHALLENGE_MARKERS = ("captcha", "人机验证", "安全验证", "访问过于频繁",
                      "请求过于频繁", "edgeone", "访问被拦截")


def _looks_like_challenge(text: str) -> bool:
    low = (text or "")[:6000].lower()
    return any(m in low for m in _CHALLENGE_MARKERS)


def _trip_circuit(why: str, retry_after: float = 0.0) -> float:
    """打开熔断，返回实际熔断秒数；Retry-After 更长时听上游的。"""
    ttl = max(_CIRCUIT_TTL, retry_after)
    _circuit.update(until=time.time() + ttl, why=why)
    return ttl


def _fail(fid, kind: str, *, status=None, body=b"", retry_after: float = 0.0,
          blocked: bool = True, rate_limit: bool = False) -> dict:
    return {"fid": fid, "kind": kind, "status": status, "body": _brief(body),
            "retry_after": retry_after, "blocked": blocked,
            "rate_limit": rate_limit}


def _load_map(force: bool = False) -> dict:
    now = time.time()
    with _lock:
        if _map_cache["at"]:
            age = now - _map_cache["at"]
            ttl = _MAP_TTL if _map_cache["ok"] else _MAP_FAIL_TTL
            if not force and age < ttl:
                return _map_cache["rows"]
            # warm_map() 刚抓过，紧接着 attach(force=True) 直接用，别重复请求。
            if force and age < _FORCE_MIN_AGE:
                return _map_cache["rows"]
        try:
            raw = _get(_TRADE_URL, "https://www.500.com/", _MAP_TIMEOUT)
        except urllib.error.HTTPError as e:
            try:
                body = e.read(200)
            except Exception:
                body = b""
            kind, _, rate = _classify_http(e.code, body)
            ra = _retry_after(e.headers)
            ttl = _trip_circuit(f"映射页 {kind}", ra) if rate else 0.0
            _map_cache.update(at=now, rows={}, ok=False)
            logger.warning(
                f"500欧赔映射抓取失败(欧赔列降级): {kind}"
                + (f" Retry-After={ra:.0f}s" if ra else "")
                + (f" body={_brief(body, 80)!r}" if body else "")
                + (f"（熔断 {ttl:.0f}s）" if ttl else ""))
            return {}
        except Exception as e:
            _map_cache.update(at=now, rows={}, ok=False)
            logger.warning(f"500欧赔映射抓取失败(欧赔列降级): {type(e).__name__}: {e}")
            return {}

        text = raw.decode("gb18030", errors="replace")
        rows = parse_trade_page(text)
        if not rows:
            if _looks_like_challenge(text):
                # EdgeOne 挑战页也会回 200，不能只看状态码。
                ttl = _trip_circuit("映射页 HTML 挑战页")
                logger.warning(f"500欧赔映射被挡(HTML 挑战页，熔断 {ttl:.0f}s)")
            else:
                logger.warning("500欧赔映射解析不到任何场次(上游改版?)")
            _map_cache.update(at=now, rows={}, ok=False)
            return {}
        _map_cache.update(at=now, rows=rows, ok=True)
        return rows


def warm_map(force: bool = False) -> None:
    """预热映射页（可在线程里跑）。失败已由 _load_map 降级，这里只兜底异常。"""
    try:
        _load_map(force=force)
    except Exception as e:
        logger.debug(f"500欧赔映射预热失败(忽略): {type(e).__name__}: {e}")


def _fetch_one(fid: str):
    """返回 (data, fail)。fail=None 为成功；rate_limit=True 要立即熔断。

    重试策略：5xx 快速重试一次；429/403/567/挑战页【绝不原地重试】，
    否则只会把短期限流打成长期封禁。网络超时也不重试，交给整轮熔断判断。
    """
    url = _ODDS_URL.format(fid=fid)
    referer = f"https://odds.500.com/fenxi/ouzhi-{fid}.shtml"
    last = None
    for attempt in (1, 2):
        try:
            raw = _get(url, referer, _ODDS_TIMEOUT)
        except urllib.error.HTTPError as e:
            try:
                body = e.read(200)
            except Exception:
                body = b""
            kind, blocked, rate = _classify_http(e.code, body)
            ra = _retry_after(e.headers)
            if e.code == 503 and ra:
                rate = True  # 503 + Retry-After 是明确的上游过载信号
            last = _fail(fid, kind, status=e.code, body=body, retry_after=ra,
                         blocked=blocked, rate_limit=rate)
            if attempt == 1 and e.code in _RETRY_STATUS and not rate:
                time.sleep(_RETRY_DELAY + random.random() * 0.2)
                continue
            return None, last
        except Exception as e:
            return None, _fail(fid, type(e).__name__,
                               body=str(e)[:120].encode("utf-8", "replace"))
        text = raw[:4000].decode("utf-8", "replace")
        if raw.lstrip()[:1] == b"<" or _looks_like_challenge(text):
            return None, _fail(fid, "HTML挑战页", status=200, body=raw[:200],
                               rate_limit=True)
        data = parse_odds(raw)
        if data is None:
            return None, _fail(fid, "坏JSON/空数据", status=200, body=raw[:200],
                               blocked=False)
        return data, None
    return None, last


def _load_many(fids: list, force: bool = False, *, cache=None,
               ttl: float | None = None, fail_ttl: float | None = None,
               label: str = "500欧赔") -> dict:
    """按 fid 取平均欧赔，带内存缓存 + 限流识别 + 熔断。返回 fid -> 数据。

    cache/ttl/fail_ttl/label 让胜负彩能用独立缓存与更慢的刷新节奏；竞彩不传，
    行为与以前完全一致。
    """
    now = time.time()
    cache = _odds_cache if cache is None else cache
    ttl = _ODDS_TTL if ttl is None else ttl
    fail_ttl = _ODDS_FAIL_TTL if fail_ttl is None else fail_ttl
    with _lock:
        # 熔断期间手工刷新也不放行：限流时立刻重打只会把短期封禁变长期。
        if now < _circuit["until"]:
            return {}
        out, need = {}, []
        for fid in dict.fromkeys(fids):
            c = cache.get(fid)
            cur_ttl = ttl if (c and c.get("data")) else fail_ttl
            if not force and c and now - c["at"] < cur_ttl:
                if c.get("data"):
                    out[fid] = c["data"]
            else:
                need.append(fid)
        if not need:
            return out

        fails = 0
        blocked = 0
        rate_hits = 0
        rate_first = None
        first = None
        kinds: dict = {}
        circuited = 0.0
        with concurrent.futures.ThreadPoolExecutor(
                max_workers=min(_MAX_WORKERS, len(need))) as ex:
            futs = {ex.submit(_fetch_one, fid): fid for fid in need}
            for fut in concurrent.futures.as_completed(futs):
                fid = futs[fut]
                try:
                    data, fail = fut.result()
                except Exception as e:
                    data = None
                    fail = _fail(fid, type(e).__name__,
                                 body=str(e)[:120].encode("utf-8", "replace"))
                cache[fid] = {"at": time.time(), "data": data}
                if data:
                    out[fid] = data
                    continue
                fails += 1
                kinds[fail["kind"]] = kinds.get(fail["kind"], 0) + 1
                blocked += 1 if fail["blocked"] else 0
                if first is None:
                    first = fail
                # 限流/被挡：本轮已经提交的请求让它跑完，尽量多拿几场。
                # 单个 567 很常见（尤其胜负彩里某一两场），此时整轮往往已有
                # 几十场成功；如果一见 567 就把整列熔断 600s，会把 36/37 场
                # 的成功结果一起连坐成空白。有成功结果就只记失败缓存、不熔断，
                # 缺的下一轮再补；整轮一场都没成功才按「上游把 IP 挡了」熔断。
                if fail["rate_limit"]:
                    rate_hits += 1
                    if rate_first is None:
                        rate_first = fail
                # 前几场全是网络层失败 = 上游不是「个别场次没盘」，而是被挡了。
                if not out and blocked >= _BLOCK_AFTER:
                    circuited = _trip_circuit(f"连续 {blocked} 场网络失败")
                    for f in futs:
                        f.cancel()
                    break
        # 整轮没有任何成功、且至少有一场是限流/挑战页 -> 才熔断。
        if rate_hits and not out and not circuited:
            circuited = _trip_circuit(
                f"{rate_first['kind']} (fid={rate_first['fid']})",
                rate_first.get("retry_after", 0.0))
        if fails:
            detail = "、".join(f"{k} x{v}" for k, v in
                               sorted(kinds.items(), key=lambda kv: -kv[1]))
            sample = ""
            if first:
                bits = [f"fid={first['fid']}", first["kind"]]
                if first.get("status") is not None:
                    bits.append(f"status={first['status']}")
                if first.get("retry_after"):
                    bits.append(f"Retry-After={first['retry_after']:.0f}s")
                if first.get("body"):
                    bits.append(f"body={first['body'][:80]!r}")
                sample = "；首条 " + " ".join(bits)
            tail = f"（熔断 {circuited:.0f}s，期间显示空）" if circuited else ""
            logger.warning(f"{label}失败 {fails} 场(本轮 {len(need)} 场): {detail}{sample}{tail}")
        return out


def _date_ok(m: dict, row: dict) -> bool:
    """开球日期对齐护栏：match_num 是外部编号，万一 500 改了期次，不能错挂。"""
    kick = str(m.get("kickoff") or "")[:10]
    day = str(row.get("date") or "")[:10]
    return not kick or not day or kick == day


def attach(days: list, force: bool = False) -> None:
    """给赛事 payload 里的每场挂 eu；抓不到就保持原样（页面显示「欧 –」）。"""
    nums = [m.get("match_num") for d in days for m in d.get("matches") or []
            if m.get("match_num")]
    if not nums:
        return

    mapping = _load_map(force=force)
    if (not force and any(n not in mapping for n in nums)
            and time.time() - _map_cache["at"] > 60):
        # 新场次可能刚上架；最多每 60s 补刷一次，别让一个长期缺号把上游打爆。
        mapping = _load_map(force=True)
    if not mapping:
        return

    fids = []
    for d in days:
        for m in d.get("matches") or []:
            if m.get("eu"):
                continue
            row = mapping.get(m.get("match_num"))
            if row and _date_ok(m, row):
                fids.append(row["fid"])
    if not fids:
        return

    odds = _load_many(fids, force=force)
    if not odds:
        return
    for d in days:
        for m in d.get("matches") or []:
            if m.get("eu"):
                continue
            row = mapping.get(m.get("match_num"))
            if not row or not _date_ok(m, row):
                continue
            data = odds.get(row["fid"])
            if data:
                m["eu"] = dict(data)


def _load_sfc_map(issue: str, force: bool = False) -> dict:
    """500 胜负彩页面：期号 -> {场次号: {fid, vs, end}}。

    胜负14 是独立彩种，不能复用竞彩的 match_num 映射（两批比赛）。这里按
    `?expect=期号` 拉对应期，再用页面 hidden `expect` 回显确认，防止上游
    不认参数时把当前期的 14 场错挂到别的期号上。
    """
    issue = str(issue or "").strip()
    if not issue or not issue.isdigit():
        return {}
    now = time.time()
    with _sfc_lock:
        c = _sfc_map_cache.get(issue)
        ttl = _SFC_MAP_TTL if (c and c.get("ok")) else _SFC_MAP_FAIL_TTL
        if not force and c and now - c["at"] < ttl:
            return c["rows"]
    # 赔率端已被限流/挑战页挡住时，不要再拿映射页去撞上游；熔断期间整列留空。
    with _lock:
        if now < _circuit["until"]:
            return {}

    try:
        raw = _get(_SFC_URL + "?expect=" + issue, "https://www.500.com/", _MAP_TIMEOUT)
    except urllib.error.HTTPError as e:
        try:
            body = e.read(200)
        except Exception:
            body = b""
        kind, _, rate = _classify_http(e.code, body)
        ra = _retry_after(e.headers)
        ttl = _trip_circuit(f"胜负彩映射页 {kind}", ra) if rate else 0.0
        with _sfc_lock:
            _sfc_map_cache[issue] = {"at": now, "rows": {}, "ok": False}
        logger.warning(
            f"500胜负彩映射抓取失败(欧赔列降级): {kind}"
            + (f" Retry-After={ra:.0f}s" if ra else "")
            + (f"（熔断 {ttl:.0f}s）" if ttl else ""))
        return {}
    except Exception as e:
        with _sfc_lock:
            _sfc_map_cache[issue] = {"at": now, "rows": {}, "ok": False}
        logger.warning(f"500胜负彩映射抓取失败(欧赔列降级): {type(e).__name__}: {e}")
        return {}

    text = raw.decode("gb18030", errors="replace")
    page_issue = parse_sfc_issue(text)
    rows = parse_sfc_page(text)
    if not rows or (page_issue and page_issue != issue):
        if _looks_like_challenge(text):
            # EdgeOne 挑战页也会回 200，不能只看状态码。
            ttl = _trip_circuit("胜负彩映射页 HTML 挑战页")
            logger.warning(f"500胜负彩映射被挡(HTML 挑战页，熔断 {ttl:.0f}s)")
        else:
            logger.warning(
                f"500胜负彩映射解析不到期号 {issue} 的有效场次"
                f"（页面期号 {page_issue or '缺失'}，上游改版?）")
        with _sfc_lock:
            _sfc_map_cache[issue] = {"at": now, "rows": {}, "ok": False}
        return {}

    with _sfc_lock:
        _sfc_map_cache[issue] = {"at": now, "rows": rows, "ok": True}
    return rows


def _sfc_row_ok(m: dict, row: dict) -> bool:
    """日期护栏：期号页面若被上游串期，场次号仍可能撞上，但开球日期不会。

    500 的 `td-endtime` 是 "MM-DD HH:MM"，官网 `match_date` 是 "YYYY-MM-DD"；
    两边都有日期时只比 MM-DD（跨年也成立）。字段缺失就放行，不因格式差异漏挂。
    """
    md = str(m.get("match_date") or "")[:10]
    end = str(row.get("end") or "")[:5]
    return not (len(md) == 10 and len(end) == 5) or md[5:10] == end


def attach_sfc(payload: dict, force: bool = False) -> int:
    """给胜负14 payload 的每场挂 eu（500 平均欧赔）；抓不到保持原样。

    对齐键是 期号 + 场次号（1..14）。500 的胜负彩页面和体彩官网是同一期
    同一编号体系，队名只作调试信息，不参与匹配。返回挂上的场数。
    """
    if not isinstance(payload, dict):
        return 0
    issue = str(payload.get("issue") or "").strip()
    matches = payload.get("matches") or []
    if not issue or not matches:
        return 0

    mapping = _load_sfc_map(issue, force=force)
    if not mapping:
        return 0

    targets = []
    for m in matches:
        if not isinstance(m, dict):
            continue
        if m.get("eu") and not force:
            continue
        row = mapping.get(str(m.get("no") or "").strip())
        if row and row.get("fid") and _sfc_row_ok(m, row):
            targets.append((m, row))
    if not targets:
        return 0

    odds = _load_many(
        [row["fid"] for _, row in targets], force=force,
        cache=_sfc_odds_cache, ttl=_SFC_ODDS_TTL,
        fail_ttl=_SFC_ODDS_FAIL_TTL, label="500胜负彩欧赔")
    if not odds:
        return 0

    n = 0
    for m, row in targets:
        data = odds.get(row["fid"])
        if data:
            m["eu"] = dict(data)
            n += 1
    return n
