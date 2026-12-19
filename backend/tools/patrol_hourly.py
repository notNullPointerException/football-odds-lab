#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""线上整点巡检：以 cheng（admin）身份跑全量只读检查 + 一场真实预测。

设计口径（2026-12-17）：
- 只跑真实链路：HTTP 打 127.0.0.1:8000 / nginx:8080 / 公网 https://zq168ai.com，
  预测走 POST /api/predict/{fixture_id}，烧方舟额度，不做 mock。
- 管理员身份不落密码：每次运行用 create_token(cheng.id, hours=0.25) 现签一个短 token。
- 结果写 JSONL + 人读 log；失败发邮件到 PATROL_ALERT_TO，同名失败 6 小时内只发一次，
  恢复后再发一封恢复邮件；首次成功运行发一封「巡检上线」。
- 每小时的 cron 在 :07，日报在 09:05（--digest）。

运行身份：football（cron），工作目录 /opt/ai-football/backend，APP_ENV=master。
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import traceback
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
os.chdir(BACKEND_DIR)
sys.path.insert(0, str(BACKEND_DIR))
os.environ.setdefault("APP_ENV", "master")

import httpx  # noqa: E402

BASE = os.environ.get("PATROL_BASE", "http://127.0.0.1:8000")
NGINX_BASE = os.environ.get("PATROL_NGINX_BASE", "http://127.0.0.1:8080")
PUBLIC_BASE = os.environ.get("PATROL_PUBLIC_BASE", "https://zq168ai.com")
ALERT_TO = os.environ.get("PATROL_ALERT_TO", "contact@zq168ai.com")
LOG_DIR = Path(os.environ.get("PATROL_LOG_DIR", "/var/log/ai-football/patrol"))
LOCK_PATH = LOG_DIR / ".lock"
STATE_PATH = LOG_DIR / "state.json"

DEDUP_HOURS = 6
RETENTION_DAYS = 45
# 慢接口记录阈值：>= 该耗时写进 JSONL 的 slow 字段，并在 09:05 日报里聚合，
# 供以后一起优化（不在巡检里自动优化）。
SLOW_MS = int(os.environ.get("PATROL_SLOW_MS", "1000"))
PREDICT_TIMEOUT = 150.0
PREDICT_BUDGET = 300.0
BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
ADMIN_USERNAME = "cheng"

PAGES = [
    ("/", ["AI Football", 'id="jc-out"']),
    ("/login.html", ["登录"]),
    ("/center.html", ["个人中心"]),
    ("/audit.html", ["操作日志"]),
    ("/cs-admin.html", ["客服"]),
    ("/legal.html", ["关于我们"]),
    ("/maintenance.html", ["contact@zq168ai.com"]),
    ("/welcome.html", ["contact@zq168ai.com"]),
    ("/bind-email.html", ["个人中心"]),
    ("/change-password.html", ["个人中心"]),
    ("/cs-support.svg", ["<svg"]),
    ("/favicon.svg", ["<svg"]),
]

UNITS = [
    "football-backend.service",
    "nginx.service",
    "cloudflared-named.service",
    "mysql.service",
    "redis-server.service",
    "fail2ban.service",
]


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------
def now_cst() -> datetime:
    return datetime.now()


def short(text, limit=300) -> str:
    text = "" if text is None else str(text)
    text = " ".join(text.split())
    return text[:limit]


def json_or_none(resp):
    try:
        return resp.json()
    except Exception:
        return None


def write_line(path: Path, line: str) -> None:
    try:
        with path.open("a", encoding="utf-8") as f:
            f.write(line.rstrip("\n") + "\n")
    except Exception as e:
        print(f"[patrol] 写日志失败 {path}: {e}", file=sys.stderr)


def load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(state: dict) -> None:
    try:
        tmp = STATE_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(STATE_PATH)
    except Exception as e:
        print(f"[patrol] 写 state 失败: {e}", file=sys.stderr)


def prune_old_logs() -> None:
    cutoff = time.time() - RETENTION_DAYS * 86400
    for p in LOG_DIR.glob("patrol-*.jsonl"):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
        except Exception:
            pass


# --------------------------------------------------------------------------
# 检查结果容器
# --------------------------------------------------------------------------
class Runner:
    def __init__(self):
        self.checks: list[dict] = []

    def add(self, group: str, name: str, ok: bool, detail: str = "",
            ms: int | None = None, status: int | None = None,
            skipped: bool = False) -> None:
        self.checks.append({
            "g": group, "n": name, "ok": bool(ok), "skip": bool(skipped),
            "ms": ms, "s": status, "d": short(detail),
        })

    def ok_count(self) -> int:
        return sum(1 for c in self.checks if c["ok"] and not c["skip"])

    def fail_count(self) -> int:
        return sum(1 for c in self.checks if not c["ok"])

    def skip_count(self) -> int:
        return sum(1 for c in self.checks if c["ok"] and c["skip"])

    def failures(self) -> list[dict]:
        return [c for c in self.checks if not c["ok"]]


# --------------------------------------------------------------------------
# 各类检查
# --------------------------------------------------------------------------
def http_check(runner: Runner, client: httpx.Client, group: str, name: str,
               path: str, validate=None, timeout: float = 30.0,
               skip_if=None, retry_stale: bool = False,
               retry_times: int = 2, retry_wait: float = 4.0) -> dict | None:
    """retry_stale：stale=true 且 refreshing=true 时等后台刷新完再判一次。

    后端每次重启，内存缓存为空，第一个请求会拿 Redis 旧快照并标 stale
    （快照超过 120s），几秒后后台刷新成功就恢复。这不是故障，不重试会让
    每次发布后的下一轮巡检都误报 stale（2026-12-19 两次实锤）。
    真上游故障重试后仍然是 stale，照常失败。
    """
    t0 = time.time()
    last_err = None
    for attempt in range(retry_times + 1):
        attempt_t0 = time.time()
        try:
            resp = client.get(path, timeout=timeout)
        except Exception as e:
            ms = int((time.time() - t0) * 1000)
            runner.add(group, name, False, f"{type(e).__name__}: {short(e, 200)}", ms=ms)
            return None
        ms = int((time.time() - attempt_t0) * 1000)
        if resp.status_code != 200:
            reason = skip_if(resp, None) if skip_if else None
            if reason:
                runner.add(group, name, True, reason, ms=ms,
                           status=resp.status_code, skipped=True)
                return None
            runner.add(group, name, False, f"HTTP {resp.status_code}: {short(resp.text, 200)}",
                       ms=ms, status=resp.status_code)
            return None
        data = None
        if validate is not None:
            try:
                data = resp.json() if "json" in resp.headers.get("content-type", "") else None
            except Exception:
                data = None
            err = validate(resp, data)
            if err:
                last_err = err
                if (retry_stale and attempt < retry_times and isinstance(data, dict)
                        and data.get("stale") and data.get("refreshing")):
                    time.sleep(retry_wait)
                    continue
                runner.add(group, name, False, err, ms=ms, status=resp.status_code)
                return data
        detail = f"经历了旧快照 stale，{retry_wait:g}s 后已恢复" if last_err else ""
        runner.add(group, name, True, detail, ms=ms, status=resp.status_code)
        return data
    return None


def status_check(runner: Runner, client: httpx.Client, group: str, name: str,
                  path: str, expected: int, timeout: float = 15.0) -> None:
    """只校验状态码，用于确认某个路径仍然不可公开访问。"""
    t0 = time.time()
    try:
        resp = client.get(path, timeout=timeout)
        ms = int((time.time() - t0) * 1000)
        ok = resp.status_code == expected
        runner.add(group, name, ok,
                   "" if ok else f"HTTP {resp.status_code}（期望 {expected}）",
                   ms=ms, status=resp.status_code)
    except Exception as e:
        ms = int((time.time() - t0) * 1000)
        runner.add(group, name, False, f"{type(e).__name__}: {short(e, 200)}", ms=ms)


def expect_dict(*keys):
    def _v(resp, data):
        if not isinstance(data, dict):
            return "返回不是 JSON 对象"
        missing = [k for k in keys if k not in data]
        if missing:
            return f"缺少字段: {','.join(missing)}"
        return None
    return _v


def expect_list(min_len=0):
    def _v(resp, data):
        if not isinstance(data, list):
            return "返回不是 JSON 数组"
        if len(data) < min_len:
            return f"数组长度为 {len(data)}，期望至少 {min_len}"
        return None
    return _v


def v_health(resp, data):
    if not isinstance(data, dict) or data.get("status") != "ok":
        return f"健康检查异常: {short(data)}"
    return None


def v_jc_matches(resp, data):
    if not isinstance(data, dict):
        return "返回不是 JSON 对象"
    if data.get("error"):
        return f"抓取报错: {short(data.get('error'))}"
    if data.get("stale"):
        return "盘口数据 stale=true（回退旧缓存）"
    days = data.get("days")
    if not isinstance(days, list):
        return "缺少 days 数组"
    if not isinstance(data.get("total_count"), int):
        return "缺少 total_count"
    return None


def v_jc_history(resp, data):
    if not isinstance(data, dict):
        return "返回不是 JSON 对象"
    if not isinstance(data.get("data"), list):
        return "缺少 data 数组"
    if not isinstance(data.get("total"), int):
        return "缺少 total"
    if data["total"] <= 0:
        return "历史总数 total=0"
    return None


def v_jc_history_meta(resp, data):
    if not isinstance(data, dict):
        return "返回不是 JSON 对象"
    if not isinstance(data.get("total"), int) or data["total"] <= 0:
        return "total 异常"
    if not data.get("first_date") or not data.get("last_date"):
        return "缺少首末日期"
    return None


def v_sfc_issues(resp, data):
    if not isinstance(data, dict):
        return "返回不是 JSON 对象"
    if not isinstance(data.get("data"), list) or not isinstance(data.get("total"), int):
        return "缺少 data/total"
    if data["total"] <= 0:
        return "期次总数 total=0"
    return None


def v_sfc_recent(resp, data):
    if not isinstance(data, dict):
        return "返回不是 JSON 对象"
    if not isinstance(data.get("data"), list) or not data["data"]:
        return "近期期次为空"
    return None


def v_sfc_review(resp, data):
    if not isinstance(data, dict):
        return "返回不是 JSON 对象"
    if not isinstance(data.get("latest"), dict):
        return "缺少 latest"
    if not isinstance(data.get("undrawn"), list):
        return "缺少 undrawn"
    return None


def v_sfc_check_text(resp, data):
    text = resp.text or ""
    if "json" in resp.headers.get("content-type", ""):
        return "期望纯文本，返回了 JSON"
    if len(text) < 200 or "=" not in text[:10]:
        return f"校验文本异常(len={len(text)}): {short(text, 120)}"
    return None


def v_sfc_ticket_text(resp, data):
    text = resp.text or ""
    if len(text) < 100:
        return f"票面文本过短(len={len(text)})"
    return None


SFC_TICKET_NOT_READY = re.compile(r"只有\s*\d+/\d+\s*场有赔率")


def skip_sfc_ticket_not_ready(resp, data=None):
    """在售期赔率未齐时票面 404 是业务门槛，不是故障（2026-12-18 23:07 复核口径）。"""
    if resp.status_code != 404:
        return None
    m = SFC_TICKET_NOT_READY.search(resp.text or "")
    if not m:
        return None
    return f"在售期赔率未齐（{m.group(0)}），票面按门槛未生成"


def v_sfc_rules(resp, data):
    if not isinstance(data, dict):
        return "返回不是 JSON 对象"
    rules = data.get("rules")
    if not isinstance(rules, list) or len(rules) < 10:
        return f"rules 数量异常: {len(rules) if isinstance(rules, list) else 'n/a'}"
    if not isinstance(data.get("count"), int):
        return "缺少 count"
    return None


def v_sfc_matches(resp, data):
    if not isinstance(data, dict):
        return "返回不是 JSON 对象"
    if "total_count" not in data or "issue" not in data:
        return "缺少 issue/total_count"
    return None


def v_captcha(resp, data):
    ct = resp.headers.get("content-type", "")
    if "image/png" not in ct:
        return f"验证码不是 PNG: {ct}"
    if not resp.content.startswith(b"\x89PNG"):
        return "验证码内容不是 PNG 头"
    return None


def v_guest_status(resp, data):
    if not isinstance(data, dict) or not isinstance(data.get("online"), bool):
        return "缺少 online"
    return None


def v_ticker(resp, data):
    if not isinstance(data, list):
        return "返回不是 JSON 数组"
    return None


def v_me(resp, data):
    if not isinstance(data, dict):
        return "返回不是 JSON 对象"
    if data.get("username") != ADMIN_USERNAME:
        return f"登录身份异常: {data.get('username')}"
    if data.get("role") != "admin":
        return f"角色不是 admin: {data.get('role')}"
    if not data.get("is_active"):
        return "账号被禁用"
    if not data.get("is_member"):
        return "admin 未被识别为会员"
    return None


def v_menus(resp, data):
    if not isinstance(data, list) or not data:
        return "菜单为空"
    return None


def v_admin_users(resp, data):
    if not isinstance(data, list) or not data:
        return "用户列表为空"
    names = {u.get("username") for u in data if isinstance(u, dict)}
    if ADMIN_USERNAME not in names:
        return f"用户列表里没有 {ADMIN_USERNAME}"
    return None


def v_scheduler(resp, data):
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
        return "缺少 tasks"
    tasks = data["tasks"]
    enabled = [t for t in tasks if isinstance(t, dict) and t.get("is_enabled")]
    if not enabled:
        return "没有启用的定时任务"
    now = now_cst()
    past_due = []
    for t in enabled:
        raw = t.get("next_run")
        if not raw:
            continue
        try:
            nxt = datetime.fromisoformat(str(raw))
        except Exception:
            continue
        if nxt < now - timedelta(hours=3):
            past_due.append(f"{t.get('task_id')}@{raw}")
    if past_due:
        return f"{len(past_due)} 个任务 next_run 超期 3h 以上: {', '.join(past_due[:5])}"
    return None


def v_page_logs(resp, data):
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        return "缺少 data 数组"
    return None


def v_audit(resp, data):
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return "缺少 items 数组"
    return None


def v_unread(resp, data):
    if not isinstance(data, dict) or not isinstance(data.get("count"), int):
        return "缺少 count"
    return None


def v_predictions(resp, data):
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        return "缺少 data 数组"
    if not isinstance(data.get("total"), int):
        return "缺少 total"
    return None


def v_sfc_current(resp, data):
    if not isinstance(data, dict):
        return "返回不是 JSON 对象"
    for k in ("issue", "visible", "locked"):
        if k not in data:
            return f"缺少 {k}"
    return None


def v_sfc_review_stats(resp, data):
    if not isinstance(data, dict) or not isinstance(data.get("issues"), int):
        return "缺少 issues"
    return None


def v_guest_denied(statuses=(401, 403)):
    def _v(resp, data):
        if resp.status_code in statuses:
            return None
        return f"游客应被拒绝，实际 HTTP {resp.status_code}"
    return _v


def check_pages(runner: Runner, client: httpx.Client) -> None:
    for path, markers in PAGES:
        t0 = time.time()
        try:
            resp = client.get(path, timeout=20.0)
            ms = int((time.time() - t0) * 1000)
            if resp.status_code != 200:
                runner.add("页面", path, False, f"HTTP {resp.status_code}", ms=ms,
                           status=resp.status_code)
                continue
            text = resp.text or ""
            missing = [m for m in markers if m not in text]
            if missing:
                runner.add("页面", path, False,
                           f"缺少标记 {missing} (len={len(text)})", ms=ms,
                           status=resp.status_code)
            else:
                runner.add("页面", path, True, "", ms=ms, status=resp.status_code)
        except Exception as e:
            runner.add("页面", path, False, f"{type(e).__name__}: {short(e, 160)}",
                       ms=int((time.time() - t0) * 1000))


def check_public(runner: Runner, public_client: httpx.Client,
                 nginx_client: httpx.Client) -> None:
    http_check(runner, nginx_client, "公网", "nginx:8080 /", "/",
               validate=lambda r, d: None if r.status_code == 200 and "AI Football" in r.text else "页面异常",
               timeout=20.0)
    http_check(runner, nginx_client, "公网", "nginx:8080 /api/health", "/api/health",
               validate=v_health, timeout=15.0)
    http_check(runner, public_client, "公网", "https://zq168ai.com /api/health", "/api/health",
               validate=v_health, timeout=20.0)


def check_security(runner: Runner, nginx_client: httpx.Client,
                   public_client: httpx.Client) -> None:
    """安全回归：API schema 不公开、SSH 密码登录已关。"""
    for client, label in ((nginx_client, "nginx:8080"), (public_client, "公网")):
        status_check(runner, client, "安全", f"{label} /docs", "/docs", 404)
        status_check(runner, client, "安全", f"{label} /openapi.json", "/openapi.json", 404)
    try:
        cfg = Path("/etc/ssh/sshd_config.d/99-ai-football-hardening.conf").read_text(encoding="utf-8")
        ok = ("PasswordAuthentication no" in cfg and
              "PermitRootLogin prohibit-password" in cfg)
        runner.add("安全", "SSH 密码登录", ok,
                   "已关闭，仅公钥" if ok else "配置未生效")
    except Exception as e:
        runner.add("安全", "SSH 密码登录", False,
                   f"{type(e).__name__}: {short(e, 200)}")


def check_system(runner: Runner) -> None:
    for unit in UNITS:
        try:
            out = subprocess.check_output(
                ["systemctl", "is-active", unit], text=True,
                stderr=subprocess.STDOUT, timeout=10,
            ).strip()
        except subprocess.CalledProcessError as e:
            out = (e.output or "").strip() or "inactive"
        except Exception as e:
            out = f"ERR {type(e).__name__}"
        runner.add("系统", f"{unit}", out == "active", f"状态={short(out, 120)}")

    try:
        du = shutil.disk_usage("/")
        used_pct = du.used / du.total * 100
        detail = f"根分区已用 {used_pct:.1f}%（剩余 {du.free / 1e9:.1f} GB）"
        runner.add("系统", "磁盘空间", used_pct < 90, detail)
    except Exception as e:
        runner.add("系统", "磁盘空间", False, f"{type(e).__name__}: {e}")

    try:
        mem = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, _, rest = line.partition(":")
            mem[key] = int(rest.strip().split()[0])
        avail_pct = mem.get("MemAvailable", 0) / max(1, mem.get("MemTotal", 1)) * 100
        runner.add("系统", "内存", avail_pct >= 8,
                   f"可用内存 {avail_pct:.1f}%")
    except Exception as e:
        runner.add("系统", "内存", False, f"{type(e).__name__}: {e}")

    try:
        load1, _, _ = os.getloadavg()
        cpus = os.cpu_count() or 1
        runner.add("系统", "负载", load1 <= max(8.0, cpus * 4),
                   f"load1={load1:.2f} cpus={cpus}")
    except Exception as e:
        runner.add("系统", "负载", False, f"{type(e).__name__}: {e}")

    try:
        out = subprocess.check_output(
            ["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
            text=True, stderr=subprocess.STDOUT, timeout=10,
        ).strip()
        runner.add("系统", "时间同步", out == "yes", f"NTPSynchronized={out}")
    except Exception as e:
        runner.add("系统", "时间同步", False, f"{type(e).__name__}: {e}")


def _status_info(data: dict) -> dict:
    """API-Football /status 的 response 兼容 list（文档示例）与 dict（现网返回）。

    2026-12-19 续费 Pro 后接口返回 `response: {account, subscription, requests}`，
    旧代码直接 `resp_list[0]` 会抛 KeyError: 0，导致巡检误报。
    """
    resp_data = data.get("response")
    if isinstance(resp_data, list):
        return resp_data[0] if resp_data and isinstance(resp_data[0], dict) else {}
    if isinstance(resp_data, dict):
        return resp_data
    return {}


def check_vendors(runner: Runner) -> None:
    """外部订阅/额度告警（用户 2026-12-19 要求到期/没额度发邮箱）。

    - API-Football /status：日额度用尽、Key/订阅失效、3 天内到期、当日用量 >=90%。
    - LLM：生产方舟等 OpenAI 兼容端点没有公开余额接口，用 /models 探 Key；
      DeepSeek 直连时额外查 /user/balance，余额 < 5 元告警。
    """
    from app.core.config import settings

    # ---- API-Football ----
    t0 = time.time()
    try:
        resp = httpx.get(
            settings.api_football_base_url.rstrip("/") + "/status",
            headers={"x-apisports-key": settings.api_football_key},
            timeout=20.0, trust_env=False,
        )
        ms = int((time.time() - t0) * 1000)
        data = json_or_none(resp) or {}
        errors = data.get("errors") or {}
        if resp.status_code != 200:
            runner.add("外部服务", "API-Football 订阅/额度", False,
                       f"HTTP {resp.status_code}: {short(resp.text, 200)}",
                       ms=ms, status=resp.status_code)
        elif errors:
            hard, soft = [], []
            # 额度报错有多种来源：Pro 用尽（7500/天）与订阅到期降级 Free
            # （100/天）返回的 errors.requests 文案一模一样，必须看响应头区分。
            limit_raw = resp.headers.get("x-ratelimit-requests-limit")
            try:
                day_limit = int(limit_raw) if limit_raw is not None else None
            except ValueError:
                day_limit = None
            for key, msg in errors.items():
                msg = short(msg, 160)
                if key == "requests":
                    if day_limit is not None and day_limit <= 100:
                        hard.append(
                            f"Pro 订阅已到期/账号已降级 Free（日额度 {day_limit} 次/天），"
                            "请到 dashboard.api-football.com 续费"
                        )
                    elif day_limit is not None and day_limit < 7500:
                        hard.append(
                            f"今日额度已用尽，且当前套餐日额度仅 {day_limit} 次/天，"
                            "请确认订阅"
                        )
                    else:
                        hard.append("今日日额度已用尽（北京时间次日 08:00 重置）")
                elif key in ("token", "access", "subscription", "plan", "key"):
                    hard.append(f"订阅/Key 异常: {msg}")
                elif key == "rateLimit":
                    soft.append(f"分钟级限流: {msg}")
                else:
                    hard.append(f"{key}: {msg}")
            runner.add("外部服务", "API-Football 订阅/额度",
                       not hard, "；".join(hard or soft), ms=ms,
                       status=resp.status_code)
        else:
            info = _status_info(data)
            sub = info.get("subscription") or {}
            req = info.get("requests") or {}
            problems, details = [], []
            if sub.get("active") is False:
                problems.append("订阅未激活")
            end = str(sub.get("end") or "")[:10]
            if end:
                details.append(f"订阅到 {end}")
                try:
                    days = (datetime.strptime(end, "%Y-%m-%d").date()
                            - now_cst().date()).days
                    if days <= 3:
                        problems.append(f"订阅将在 {days} 天内到期")
                except ValueError:
                    pass
            current, limit_day = req.get("current"), req.get("limit_day")
            # Free 档也是 active=true，光看 subscription.active 发现不了降级；
            # 日额度 100 是 Free 的硬标志（Pro 7500）。
            if isinstance(limit_day, int) and 0 < limit_day <= 100:
                problems.append(f"当前为 Free 档（{limit_day} 次/天），Pro 可能已到期，请续费")
            if isinstance(current, int) and isinstance(limit_day, int) and limit_day > 0:
                details.append(f"今日用量 {current}/{limit_day}")
                if current / limit_day >= 0.9:
                    problems.append(f"今日额度已用 {current / limit_day:.0%}")
            runner.add("外部服务", "API-Football 订阅/额度", not problems,
                       "；".join(problems + details) if (problems or details) else "正常",
                       ms=ms, status=resp.status_code)
    except Exception as e:
        ms = int((time.time() - t0) * 1000)
        runner.add("外部服务", "API-Football 订阅/额度", False,
                   f"{type(e).__name__}: {short(e, 200)}", ms=ms)

    # ---- LLM ----
    t0 = time.time()
    base = str(getattr(settings, "deepseek_base_url", "") or "").rstrip("/")
    key = str(getattr(settings, "deepseek_api_key", "") or "")
    model = str(getattr(settings, "deepseek_model", "") or "")
    if not base:
        runner.add("外部服务", "LLM Key/余额", False, "未配置 LLM 地址")
        return
    try:
        if "api.deepseek.com" in base:
            resp = httpx.get(base + "/user/balance",
                             headers={"Authorization": f"Bearer {key}"},
                             timeout=20.0, trust_env=False)
            ms = int((time.time() - t0) * 1000)
            data = json_or_none(resp) or {}
            if resp.status_code != 200:
                runner.add("外部服务", "DeepSeek Key/余额", False,
                           f"HTTP {resp.status_code}: {short(resp.text, 200)}",
                           ms=ms, status=resp.status_code)
                return
            infos = data.get("balance_infos") or []
            balance, currency = None, "CNY"
            if infos and isinstance(infos[0], dict):
                currency = infos[0].get("currency") or currency
                try:
                    balance = float(infos[0].get("total_balance"))
                except (TypeError, ValueError):
                    balance = None
            if not data.get("is_available", False):
                runner.add("外部服务", "DeepSeek Key/余额", False,
                           "账户不可用（欠费或 Key 失效）",
                           ms=ms, status=resp.status_code)
            elif balance is not None and balance < 5:
                runner.add("外部服务", "DeepSeek Key/余额", False,
                           f"余额偏低：{balance:.2f} {currency}",
                           ms=ms, status=resp.status_code)
            else:
                runner.add("外部服务", "DeepSeek Key/余额", True,
                           (f"余额 {balance:.2f} {currency}"
                            if balance is not None else "可用"),
                           ms=ms, status=resp.status_code)
        else:
            # 火山方舟等 OpenAI 兼容端点：没有公开余额接口，用 /models 探 Key。
            resp = httpx.get(base + "/models",
                             headers={"Authorization": f"Bearer {key}"},
                             timeout=20.0, trust_env=False)
            ms = int((time.time() - t0) * 1000)
            ok = resp.status_code == 200
            detail = (f"Key 可用（{model}）" if ok
                      else f"HTTP {resp.status_code}: {short(resp.text, 200)}")
            runner.add("外部服务", "LLM Key/余额", ok, detail,
                       ms=ms, status=resp.status_code)
    except Exception as e:
        ms = int((time.time() - t0) * 1000)
        runner.add("外部服务", "LLM Key/余额", False,
                   f"{type(e).__name__}: {short(e, 200)}", ms=ms)


def check_admin_token(runner: Runner) -> tuple[str | None, dict | None]:
    from app.api.auth import create_token
    from app.db.session import SessionLocal
    from app.models.user import User

    db = SessionLocal()
    try:
        user = (
            db.query(User)
            .filter(User.username == ADMIN_USERNAME,
                    User.role == "admin",
                    User.is_active == True)  # noqa: E712
            .first()
        )
        if not user:
            runner.add("系统", "管理员 token", False,
                       f"找不到可用的 admin 账号 {ADMIN_USERNAME}")
            return None, None
        token = create_token(user.id, hours=0.25)
        info = {"id": user.id, "username": user.username}
        runner.add("系统", "管理员 token", True, f"user_id={user.id} ttl=15min")
        return token, info
    except Exception as e:
        runner.add("系统", "管理员 token", False,
                   f"{type(e).__name__}: {short(e, 200)}")
        return None, None
    finally:
        db.close()


def check_apis(runner: Runner, guest: httpx.Client,
               admin: httpx.Client | None) -> None:
    http_check(runner, guest, "API", "健康检查", "/api/health", validate=v_health, timeout=15.0)
    http_check(runner, guest, "API", "竞彩实时盘口", "/api/jc/matches",
               validate=v_jc_matches, retry_stale=True)
    http_check(runner, guest, "API", "竞彩历史", "/api/jc/history?page=1&page_size=5",
               validate=v_jc_history)
    http_check(runner, guest, "API", "竞彩历史区间", "/api/jc/history/meta",
               validate=v_jc_history_meta)
    http_check(runner, guest, "API", "胜负彩期次", "/api/sfc/issues?page=1&page_size=5",
               validate=v_sfc_issues)
    http_check(runner, guest, "API", "胜负彩近期", "/api/sfc/issues/recent?limit=12",
               validate=v_sfc_recent)
    http_check(runner, guest, "API", "胜负彩复盘", "/api/sfc/review", validate=v_sfc_review)
    http_check(runner, guest, "API", "胜负彩体检文本", "/api/sfc/check?format=text",
               validate=v_sfc_check_text, timeout=40.0)
    http_check(runner, guest, "API", "胜负彩票面文本", "/api/sfc/ticket?format=text",
               validate=v_sfc_ticket_text, timeout=40.0,
               skip_if=skip_sfc_ticket_not_ready)
    http_check(runner, guest, "API", "胜负彩规则", "/api/sfc/check/rules", validate=v_sfc_rules)
    http_check(runner, guest, "API", "胜负彩规则变更", "/api/sfc/check/changelog?limit=5",
               validate=lambda r, d: None if isinstance(d, dict) and isinstance(d.get("changes"), list)
               else "缺少 changes")
    http_check(runner, guest, "API", "胜负彩当前期", "/api/sfc/matches", validate=v_sfc_matches)
    http_check(runner, guest, "API", "登录验证码", "/api/auth/captcha", validate=v_captcha)
    http_check(runner, guest, "API", "客服在线状态", "/api/cs/guest/service-status",
               validate=v_guest_status)
    http_check(runner, guest, "API", "充值跑马灯", "/api/auth/recharge-ticker",
               validate=v_ticker)

    # 权限：游客必须被挡（/api/sfc/current 本身是公开只读，别拿来当反例）
    for path in ("/api/auth/admin/users", "/api/cs/contacts", "/api/scheduler/status"):
        try:
            resp = guest.get(path, timeout=15.0)
            ok = resp.status_code in (401, 403)
            runner.add("权限", f"游客禁止 {path}", ok,
                       "" if ok else f"实际 HTTP {resp.status_code}，游客未被拒绝",
                       status=resp.status_code)
        except Exception as e:
            runner.add("权限", f"游客禁止 {path}", False,
                       f"{type(e).__name__}: {short(e, 160)}")

    if admin is None:
        runner.add("API", "管理员接口", False, "无管理员 token，跳过所有 admin 接口")
        return

    http_check(runner, admin, "API", "当前用户", "/api/auth/me", validate=v_me)
    http_check(runner, admin, "API", "管理菜单", "/api/auth/menus", validate=v_menus)
    http_check(runner, admin, "API", "用户管理", "/api/auth/admin/users",
               validate=v_admin_users)
    http_check(runner, admin, "API", "调度器状态", "/api/scheduler/status",
               validate=v_scheduler)
    http_check(runner, admin, "API", "调度器日志", "/api/scheduler/logs?page=1&page_size=5",
               validate=v_page_logs)
    http_check(runner, admin, "API", "操作日志", "/api/audit/logs?days=1&page=1&page_size=5",
               validate=v_audit)
    http_check(runner, admin, "API", "客服会话", "/api/cs/contacts", validate=expect_list())
    http_check(runner, admin, "API", "客服评价", "/api/cs/ratings", validate=expect_list())
    http_check(runner, admin, "API", "客服未读", "/api/cs/ratings/unread?after_id=0",
               validate=v_unread)
    http_check(runner, admin, "API", "客服管理状态", "/api/cs/service-status",
               validate=v_guest_status)
    http_check(runner, admin, "API", "历史预测", "/api/predictions?page=1&page_size=5",
               validate=v_predictions)
    http_check(runner, admin, "API", "胜负彩当前(admin)", "/api/sfc/current",
               validate=v_sfc_current)
    http_check(runner, admin, "API", "胜负彩复盘统计", "/api/sfc/review/stats?limit=5",
               validate=v_sfc_review_stats)


def pick_prediction_candidates(guest: httpx.Client) -> list[tuple[datetime, int, str]]:
    resp = guest.get("/api/jc/matches", timeout=30.0)
    resp.raise_for_status()
    data = resp.json()
    now = now_cst()
    out = []
    for day in data.get("days") or []:
        for m in day.get("matches") or []:
            fid = m.get("fixture_id")
            kickoff = m.get("kickoff")
            if not fid or not kickoff:
                continue
            try:
                kt = datetime.strptime(str(kickoff), "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
            if kt <= now + timedelta(minutes=10):
                continue
            label = f"{m.get('match_num') or ''} {m.get('home') or ''} vs {m.get('away') or ''}".strip()
            out.append((kt, int(fid), label))
    out.sort(key=lambda x: (x[0], x[1]))
    return out


def run_real_prediction(runner: Runner, admin: httpx.Client,
                        state: dict) -> dict:
    """跑一场真实预测；返回给邮件/日志用的摘要。"""
    result = {"status": "skip", "attempts": [], "fixture_id": None,
              "label": None, "elapsed_s": None, "detail": "", "probs": {}}
    try:
        candidates = pick_prediction_candidates(admin)
    except Exception as e:
        result.update(status="fail", detail=f"取在售场次失败: {type(e).__name__}: {short(e, 160)}")
        runner.add("预测", "真实预测", False, result["detail"])
        return result

    if not candidates:
        result.update(status="skip", detail="当前没有带 fixture 的未开赛场次")
        runner.add("预测", "真实预测", True, result["detail"], skipped=True)
        return result

    last_fid = state.get("last_prediction_fixture")
    base_idx = (now_cst().timetuple().tm_yday * 24 + now_cst().hour) % len(candidates)
    ordered = candidates[base_idx:] + candidates[:base_idx]
    if last_fid and len(ordered) > 1 and ordered[0][1] == last_fid:
        ordered = ordered[1:] + ordered[:1]
    attempts = ordered[:3]

    t_start = time.time()
    for kt, fid, label in attempts:
        if time.time() - t_start > PREDICT_BUDGET:
            break
        attempt = {"fixture_id": fid, "label": label, "kickoff": kt.isoformat(sep=" "),
                   "http": None, "elapsed_s": None, "error": None}
        t0 = time.time()
        try:
            resp = admin.post(
                f"/api/predict/{fid}",
                timeout=httpx.Timeout(connect=5.0, read=PREDICT_TIMEOUT,
                                      write=10.0, pool=10.0),
            )
            elapsed = round(time.time() - t0, 1)
            attempt["http"] = resp.status_code
            attempt["elapsed_s"] = elapsed
            data = json_or_none(resp)
            if resp.status_code == 200 and isinstance(data, dict) and data.get("status") == "ok" \
                    and isinstance(data.get("result"), dict):
                res = data["result"]
                probs = {}
                for key, short_key in (("win_home", "h"), ("win_draw", "d"), ("win_away", "a")):
                    val = res.get(key)
                    if isinstance(val, (int, float)):
                        probs[short_key] = round(float(val) * 100, 1)
                missing = [k for k in ("win_home", "win_draw", "win_away") if k not in res]
                llm = res.get("llm")
                if missing or not isinstance(llm, dict) or not llm:
                    attempt["error"] = f"返回结构不完整 missing={missing} llm={type(llm).__name__}"
                    result["attempts"].append(attempt)
                    continue
                result.update(
                    status="ok", fixture_id=fid, label=label, elapsed_s=elapsed,
                    detail=f"主 {probs.get('h', '?')}% 平 {probs.get('d', '?')}% 负 {probs.get('a', '?')}%"
                           f" · model_group={res.get('model_group')}",
                    probs=probs,
                )
                result["attempts"].append(attempt)
                result["kickoff"] = kt.isoformat(sep=" ")
                state["last_prediction_fixture"] = fid
                runner.add("预测", "真实预测", True,
                           f"{label} (fid={fid}) {elapsed}s · {result['detail']}",
                           ms=int(elapsed * 1000), status=200)
                return result
            attempt["error"] = (
                f"HTTP {resp.status_code} "
                f"{short(data if data is not None else resp.text, 200)}"
            )
        except Exception as e:
            elapsed = round(time.time() - t0, 1)
            attempt["elapsed_s"] = elapsed
            attempt["error"] = f"{type(e).__name__}: {short(e, 160)}"
        result["attempts"].append(attempt)

        # 网络超时 / 鉴权 / 限流：换场次也无意义，直接停
        if attempt["http"] in (401, 403, 429) or attempt["http"] is None:
            break

    last_err = ""
    for a in reversed(result["attempts"]):
        if a.get("error"):
            last_err = a["error"]
            break
    result.update(status="fail", detail=short(last_err or "所有候选场次预测失败", 300))
    runner.add("预测", "真实预测", False,
               f"{len(result['attempts'])} 次尝试均失败: {result['detail']}")
    return result


# --------------------------------------------------------------------------
# 邮件
# --------------------------------------------------------------------------
def mail_kind_title(kind: str, fail_count: int, ok_count: int) -> str:
    if kind == "alert":
        return f"【巡检告警】AI Football 线上 {fail_count} 项异常"
    if kind == "recovery":
        return f"【巡检恢复】AI Football 线上 {ok_count} 项全部通过"
    return f"【巡检上线】AI Football 线上整点巡检已接班（{ok_count} 项通过）"


def render_check_lines(checks: list[dict]) -> str:
    lines = []
    for c in checks:
        if c["skip"]:
            tag = "[SKIP]"
        elif c["ok"]:
            tag = "[ OK ]"
        else:
            tag = "[FAIL]"
        ms = f" {c['ms']}ms" if c.get("ms") is not None else ""
        d = f" — {c['d']}" if c.get("d") else ""
        lines.append(f"{tag} [{c['g']}] {c['n']}{ms}{d}")
    return "\n".join(lines)


def build_mail_body(kind: str, start: datetime, checks: list[dict],
                    prediction: dict, run_meta: dict) -> str:
    failures = [c for c in checks if not c["ok"]]
    ok_count = sum(1 for c in checks if c["ok"] and not c["skip"])
    skip_count = sum(1 for c in checks if c["skip"])
    header = [
        "AI Football 线上整点巡检",
        "",
        f"时间：{start.strftime('%Y-%m-%d %H:%M:%S')} CST",
        f"主机：{socket.gethostname()}",
        f"结果：{len(checks)} 项检查，{ok_count} 通过，{len(failures)} 失败，{skip_count} 跳过",
    ]
    if prediction.get("status") == "ok":
        header.append(
            f"真实预测：OK · {prediction.get('label')} (fid={prediction.get('fixture_id')})"
            f" · {prediction.get('elapsed_s')}s · {prediction.get('detail')}"
        )
    elif prediction.get("status") == "skip":
        header.append(f"真实预测：SKIP · {prediction.get('detail')}")
    else:
        header.append(f"真实预测：FAIL · {prediction.get('detail')}")
        for a in prediction.get("attempts") or []:
            header.append(
                f"  - fid={a.get('fixture_id')} http={a.get('http')} "
                f"{a.get('elapsed_s')}s {a.get('error') or ''}"
            )

    if kind == "alert" and failures:
        header += ["", "失败项："]
        header += [f"- [{c['g']}] {c['n']}：{c['d'] or '无详情'}" for c in failures]

    header += ["", "全部检查：", render_check_lines(checks), "",
               f"日志目录：{LOG_DIR}", f"运行耗时：{run_meta.get('duration_s')}s"]
    return "\n".join(header)


def send_mail(kind: str, subject: str, body: str) -> tuple[bool, str]:
    try:
        from app.services.mail_service import send_email
        send_email(ALERT_TO, subject, body)
        return True, ""
    except Exception as e:
        return False, f"{type(e).__name__}: {short(e, 300)}"


def maybe_send_mail(kind: str, start: datetime, checks: list[dict],
                    prediction: dict, run_meta: dict, state: dict) -> dict:
    """按 6h 去重 + 恢复/上线逻辑决定要不要发信；返回发信结果。"""
    failures = [c for c in checks if not c["ok"]]
    ok_count = sum(1 for c in checks if c["ok"] and not c["skip"])
    alert_state = state.get("alert") or {}

    sig = ""
    if failures:
        sig = hashlib.sha1(
            "\n".join(sorted(f"{c['g']}/{c['n']}" for c in failures)).encode("utf-8")
        ).hexdigest()[:12]

    decision = None
    if failures:
        if sig != alert_state.get("sig") or \
                time.time() - float(alert_state.get("ts") or 0) > DEDUP_HOURS * 3600:
            decision = "alert"
    elif alert_state.get("sig"):
        decision = "recovery"
    elif not state.get("online_mail_sent"):
        decision = "online"

    if decision is None:
        return {"sent": False, "kind": None, "error": ""}

    subject = mail_kind_title(decision, len(failures), ok_count)
    subject += f" · {start.strftime('%m-%d %H:%M')}"
    body = build_mail_body(decision, start, checks, prediction, run_meta)
    sent, err = send_mail(decision, subject, body)

    if sent:
        state["online_mail_sent"] = True
        if decision == "alert":
            state["alert"] = {"sig": sig, "ts": time.time(),
                              "names": [f"{c['g']}/{c['n']}" for c in failures],
                              "since": start.isoformat(timespec="seconds")}
        elif decision == "recovery":
            state["alert"] = {}
    return {"sent": sent, "kind": decision, "error": err}


# --------------------------------------------------------------------------
# 日报
# --------------------------------------------------------------------------
def load_recent_records(hours: int = 24) -> list[dict]:
    cutoff = now_cst() - timedelta(hours=hours)
    recs = []
    for path in sorted(LOG_DIR.glob("patrol-*.jsonl"))[-3:]:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except Exception:
            continue
        for line in lines:
            try:
                rec = json.loads(line)
                started = datetime.fromisoformat(rec.get("start", ""))
            except Exception:
                continue
            if started >= cutoff:
                recs.append(rec)
    recs.sort(key=lambda r: r.get("start", ""))
    return recs


def build_digest(recs: list[dict]) -> tuple[str, str]:
    """生成 24h 日报的 (subject, body)；纯函数，便于不发信地试跑。"""
    now = now_cst()
    lines = [f"AI Football 巡检日报（最近 24 小时）", "",
             f"生成时间：{now.strftime('%Y-%m-%d %H:%M:%S')} CST", ""]
    if not recs:
        subject = "【巡检日报】最近 24h 没有巡检记录（请检查 cron）"
        lines += ["⚠️ 最近 24 小时没有任何巡检记录。",
                  "请检查 /etc/cron.d/ai-football-patrol 与 /var/log/ai-football/patrol/cron.log。"]
        return subject, "\n".join(lines)

    failed_runs = [r for r in recs if r.get("fail", 0) > 0]
    pred_counter = Counter((r.get("prediction") or {}).get("status") for r in recs)
    pred_times = [
        float(r["prediction"]["elapsed_s"])
        for r in recs
        if (r.get("prediction") or {}).get("status") == "ok"
        and isinstance((r.get("prediction") or {}).get("elapsed_s"), (int, float))
    ]
    fail_names = Counter()
    for r in recs:
        for c in r.get("checks") or []:
            if not c.get("ok"):
                fail_names[f"{c.get('g')}/{c.get('n')}"] += 1

    # 慢接口聚合（排除「预测」：真实预测含 LLM，天然就是秒级，不能和页面接口混在一起）
    slow = {}
    for r in recs:
        entries = r.get("slow")
        if not isinstance(entries, list):
            entries = [
                c for c in (r.get("checks") or [])
                if isinstance(c.get("ms"), (int, float)) and c["ms"] >= SLOW_MS
            ]
        for c in entries:
            if c.get("g") == "预测":
                continue
            ms = c.get("ms")
            if not isinstance(ms, (int, float)):
                continue
            key = f"{c.get('g')}/{c.get('n')}"
            st = slow.setdefault(key, {"n": 0, "sum": 0.0, "max": 0})
            st["n"] += 1
            st["sum"] += ms
            st["max"] = max(st["max"], ms)

    last = recs[-1]
    last_start = datetime.fromisoformat(last.get("start"))
    age_min = int((now - last_start).total_seconds() / 60)
    lines += [
        f"巡检次数：{len(recs)} 次（失败 {len(failed_runs)} 次）",
        f"最后一次：{last.get('start')}（{age_min} 分钟前）",
        f"真实预测：成功 {pred_counter.get('ok', 0)} / 失败 {pred_counter.get('fail', 0)} "
        f"/ 跳过 {pred_counter.get('skip', 0)}"
        + (f"（成功场次平均 {sum(pred_times) / len(pred_times):.1f}s）" if pred_times else ""),
        f"平均耗时：{sum(float(r.get('duration_s') or 0) for r in recs) / len(recs):.1f}s",
        "",
    ]
    if fail_names:
        lines.append("失败项统计：")
        lines += [f"- {name}：{count} 次" for name, count in fail_names.most_common(20)]
    else:
        lines.append("失败项：无")

    lines.append("")
    if slow:
        lines.append(f"慢接口（>={SLOW_MS}ms，按最大耗时排序，供后续一起优化）：")
        for name, st in sorted(slow.items(), key=lambda kv: (-kv[1]["max"], -kv[1]["n"]))[:10]:
            lines.append(
                f"- {name}: max {int(st['max'])}ms · avg {int(st['sum'] / st['n'])}ms · {st['n']} 次"
            )
    else:
        lines.append(f"慢接口（>={SLOW_MS}ms）：无")

    if age_min > 90:
        lines += ["", f"⚠️ 最后一次巡检距今 {age_min} 分钟，整点 cron 可能停摆。"]
        subject = f"【巡检日报】24h {len(recs)} 次 · 巡检可能停摆"
    else:
        subject = (f"【巡检日报】24h {len(recs)} 次 · 异常 {len(failed_runs)} 次"
                   f" · 预测成功 {pred_counter.get('ok', 0)}")

    return subject, "\n".join(lines)


def run_digest() -> int:
    recs = load_recent_records(24)
    subject, body = build_digest(recs)
    sent, err = send_mail("digest", subject, body)
    failed_runs = sum(1 for r in recs if r.get("fail", 0) > 0)
    pred_counter = Counter((r.get("prediction") or {}).get("status") for r in recs)
    print(f"[digest] runs={len(recs)} failed_runs={failed_runs} "
          f"pred={dict(pred_counter)} mail_sent={sent} err={err}")
    return 0 if sent else 1


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------
def run_patrol() -> int:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    lock_file = open(LOCK_PATH, "w")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("[patrol] 上一次巡检还在跑，跳过本次")
        return 0

    start = now_cst()
    t_start = time.time()
    state = load_state()
    runner = Runner()
    prediction: dict = {"status": "skip", "detail": "未执行"}

    guest = httpx.Client(base_url=BASE, timeout=30.0, trust_env=False,
                         follow_redirects=True,
                         headers={"User-Agent": "AI-Football-Patrol/1.0"})
    nginx = httpx.Client(base_url=NGINX_BASE, timeout=30.0, trust_env=False,
                         follow_redirects=True,
                         headers={"User-Agent": "AI-Football-Patrol/1.0"})
    public = httpx.Client(base_url=PUBLIC_BASE, timeout=25.0, trust_env=False,
                          follow_redirects=True,
                          headers={"User-Agent": BROWSER_UA})

    try:
        check_system(runner)
        check_vendors(runner)
        check_pages(runner, guest)
        check_public(runner, public, nginx)
        check_security(runner, nginx, public)

        token, admin_info = check_admin_token(runner)
        admin = None
        if token:
            admin = httpx.Client(base_url=BASE, timeout=60.0, trust_env=False,
                                 follow_redirects=True,
                                 headers={"Authorization": f"Bearer {token}",
                                          "User-Agent": "AI-Football-Patrol/1.0"})
        check_apis(runner, guest, admin)

        if admin is not None:
            prediction = run_real_prediction(runner, admin, state)
        else:
            runner.add("预测", "真实预测", False, "无管理员 token，无法跑真实预测")
            prediction = {"status": "fail", "detail": "无管理员 token", "attempts": []}
    except Exception as e:
        runner.add("巡检", "未捕获异常", False,
                   f"{type(e).__name__}: {short(e, 300)}")
        print(traceback.format_exc(), file=sys.stderr)
    finally:
        for c in (guest, nginx, public):
            try:
                c.close()
            except Exception:
                pass

    end = now_cst()
    duration_s = round(time.time() - t_start, 1)
    run_meta = {"duration_s": duration_s}
    failures = runner.failures()
    mail_result = {"sent": False, "kind": None, "error": ""}
    try:
        mail_result = maybe_send_mail("auto", start, runner.checks,
                                      prediction, run_meta, state)
    except Exception as e:
        mail_result = {"sent": False, "kind": "error",
                       "error": f"{type(e).__name__}: {short(e, 300)}"}
        print(f"[patrol] 邮件逻辑异常: {e}", file=sys.stderr)

    state["last_run"] = end.isoformat(timespec="seconds")
    save_state(state)

    # 慢接口留档：只记接口/页面检查，不记真实预测（LLM 天然秒级，单独统计）
    slow_entries = [
        {"g": c["g"], "n": c["n"], "ms": c["ms"], "s": c["s"]}
        for c in runner.checks
        if isinstance(c.get("ms"), (int, float)) and c["ms"] >= SLOW_MS and c["g"] != "预测"
    ]

    record = {
        "start": start.isoformat(timespec="seconds"),
        "end": end.isoformat(timespec="seconds"),
        "duration_s": duration_s,
        "host": socket.gethostname(),
        "ok": runner.ok_count(),
        "fail": runner.fail_count(),
        "skip": runner.skip_count(),
        "checks": runner.checks,
        "slow": slow_entries,
        "prediction": prediction,
        "mail": mail_result,
    }
    write_line(LOG_DIR / f"patrol-{start.strftime('%Y%m%d')}.jsonl",
               json.dumps(record, ensure_ascii=False))

    pred_tag = prediction.get("status")
    if pred_tag == "ok":
        pred_tag = f"ok {prediction.get('elapsed_s')}s fid={prediction.get('fixture_id')}"
    elif pred_tag == "fail":
        pred_tag = f"FAIL {prediction.get('detail')}"
    else:
        pred_tag = f"skip {prediction.get('detail')}"
    line = (f"{start.strftime('%Y-%m-%d %H:%M:%S')} | ok={runner.ok_count()} "
            f"fail={runner.fail_count()} skip={runner.skip_count()} | "
            f"predict={pred_tag} | mail={mail_result.get('kind') or '-'}"
            f"{'(发送失败:' + mail_result.get('error', '') + ')' if mail_result.get('error') else ''} | "
            f"{duration_s}s")
    if slow_entries:
        line += (f" | slow={len(slow_entries)}"
                 f"(max {int(max(x['ms'] for x in slow_entries))}ms)")
    if failures:
        line += " | FAIL: " + "; ".join(
            f"[{c['g']}]{c['n']}({c['d']})" for c in failures[:10]
        )
    write_line(LOG_DIR / "patrol.log", line)
    print(line)

    prune_old_logs()
    try:
        lock_file.close()
    except Exception:
        pass
    return 0 if runner.fail_count() == 0 else 2


def main() -> int:
    parser = argparse.ArgumentParser(description="AI Football 线上整点巡检")
    parser.add_argument("--digest", action="store_true", help="发最近 24h 巡检日报")
    args = parser.parse_args()
    if args.digest:
        return run_digest()
    return run_patrol()


if __name__ == "__main__":
    sys.exit(main())
