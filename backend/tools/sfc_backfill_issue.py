# -*- coding: utf-8 -*-
"""历史胜负14期补关联 / 补预测 / 重发公共结果。

2026-12-17 的 26185 事故：第 9/10 场的中文全称在 `teams.name_zh` 里查不到
（北西兰/库奥皮/帕福斯/哈茨），`fixture_id` 为 NULL → 这两场没法预测 →
21:00 自动发布拒绝出票（“还差第 9,10 场没有预测”）→ 历史页“赛前”列显示「–」。

本工具按顺序做四件事（默认全部 dry-run，只有 --apply 才写库/跑预测）：

  1. 补关联：对 `fixture_id IS NULL` 的场次，用比赛日全天候选 + 队名别名
     （tools/team_aliases.json）/ overrides 重新解析，写回 fixture_id + kickoff_at。
  2. 补预测：对已关联但 predictions 里没有行的场次，走 HTTP
     `POST /api/predict/{fixture_id}`（[[接口调用铁律]]：不 import predict_fixture）。
  3. 回档：把 predictions 的头块（prob/lambda/llm）COALESCE 回
     sfc_issue_matches（走 archive_payload，与定时存档同一条路径）。
  4. 重发：`publish_current(issue, source="admin")` —— 停售后仍可覆盖，
     payload 会自动带 late=True 和 late_pred_nos（首次预测晚于停售的场次）。

安全红线：
  · 只补【还没开球】的场次（kickoff > now + 30 分钟），绝不拿赛果喂模型。
  · 只补「没有预测」的场次；已有预测不重跑（要重跑请用页面上的按钮）。
  · 补出来的预测会在票面标「补」；这是 provenance，不是“当时预测”。

用法（cwd = backend）：
  .venv/bin/python tools/sfc_backfill_issue.py --issue 26185
  .venv/bin/python tools/sfc_backfill_issue.py --issue 26185 --apply
  .venv/bin/python tools/sfc_backfill_issue.py --issue 26185 --apply --predict
  .venv/bin/python tools/sfc_backfill_issue.py --issue 26185 --apply --predict --publish
  .venv/bin/python tools/sfc_backfill_issue.py --issue 26185 --apply --publish  # 只补关联+重发

只补指定场次：
  .venv/bin/python tools/sfc_backfill_issue.py --issue 26185 --only 9,10 --apply --predict
"""
import argparse
import os
import sys
from datetime import datetime, timedelta

import httpx

sys.path.insert(0, ".")

from sqlalchemy import text  # noqa: E402

from app.db.session import SessionLocal  # noqa: E402
from app.services import jc_match_service, sfc_review_service  # noqa: E402
from app.services.sfc_archive_service import archive_payload, kickoff_map  # noqa: E402

BASE_URL = os.getenv("SFC_API_BASE", "http://127.0.0.1:8000")
SAFETY_MINUTES = 30          # 与 sfc_predict_service 一致：开球前 30 分钟停手
PREDICT_TIMEOUT = httpx.Timeout(600.0, connect=10.0)

_DIR_BACK = {"home": "3", "draw": "1", "away": "0"}


def _parse_only(raw: str | None) -> set[int] | None:
    if not raw:
        return None
    out = set()
    for part in str(raw).split(","):
        part = part.strip()
        if part.isdigit():
            out.add(int(part))
    return out or None


def _load(issue: str) -> tuple[dict | None, list[dict]]:
    meta = sfc_review_service.get_issue_meta(issue)
    with SessionLocal() as db:
        rows = db.execute(text("""
            SELECT no, fixture_id, league, home, away, match_date, kickoff_at,
                   had_h, had_d, had_a, cz_result, cz_score
            FROM sfc_issue_matches
            WHERE issue = :i
            ORDER BY no
        """), {"i": issue}).mappings().all()
    return meta, [dict(r) for r in rows]


def _pred_fids(issue: str) -> set[int]:
    with SessionLocal() as db:
        fids = db.execute(text("""
            SELECT m.fixture_id
            FROM sfc_issue_matches m
            JOIN predictions p ON p.fixture_id = m.fixture_id
            WHERE m.issue = :i AND m.fixture_id IS NOT NULL
        """), {"i": issue}).scalars().all()
    return {int(x) for x in fids if x}


def link_missing(issue: str, rows: list[dict], apply: bool) -> list[dict]:
    """给没有 fixture_id 的场次补关联；返回更新后的 rows。"""
    todo = [r for r in rows if not r["fixture_id"]]
    if not todo:
        print("[关联] 所有场次都已有 fixture_id")
        return rows
    aliases = jc_match_service.load_team_aliases()
    print(f"[关联] {len(todo)} 场缺 fixture_id；"
          f"已加载别名 {len(aliases)} 条 {list(aliases)}")
    changed = []
    for r in todo:
        day = str(r.get("match_date") or "")[:10]
        if not day:
            print(f"  第{r['no']:>2}场 {r['home']}-{r['away']}: 没有比赛日，跳过")
            continue
        with SessionLocal() as db:
            res = jc_match_service.resolve_by_day(
                db, r["home"], r["away"], day, num=str(r["no"]),
                aliases=aliases)
        fid = res.get("fixture_id")
        mark = "→" if fid else "✗"
        print(f"  {mark} 第{r['no']:>2}场 {r['home']}-{r['away']} "
              f"({day}): {res.get('how')}")
        if not fid:
            continue
        with SessionLocal() as db:
            kick = kickoff_map(db, [int(fid)]).get(int(fid))
        if apply:
            with SessionLocal() as db:
                db.execute(text("""
                    UPDATE sfc_issue_matches
                    SET fixture_id=:f, kickoff_at=COALESCE(:k, kickoff_at)
                    WHERE issue=:i AND no=:n
                """), {"f": int(fid), "k": kick, "i": issue, "n": int(r["no"])})
                db.commit()
        r["fixture_id"] = int(fid)
        if kick:
            r["kickoff_at"] = kick
        changed.append(r)
    if not apply and changed:
        print(f"[关联] dry-run：{len(changed)} 场可补，加 --apply 写库")
    return rows


def predict_missing(issue: str, rows: list[dict], only: set[int] | None,
                    apply: bool) -> list[dict]:
    """对已关联但没有 predictions 行的场次走 HTTP 预测。"""
    had_pred = _pred_fids(issue)
    now = datetime.now()
    targets = []
    for r in rows:
        no = int(r["no"])
        if only and no not in only:
            continue
        if not r.get("fixture_id"):
            print(f"[预测] 第{no:>2}场 没有 fixture_id，无法预测")
            continue
        if int(r["fixture_id"]) in had_pred:
            print(f"[预测] 第{no:>2}场 已有预测，跳过（不重跑）")
            continue
        kick = r.get("kickoff_at")
        if kick is None:
            print(f"[预测] 第{no:>2}场 没有开球时间，跳过")
            continue
        if kick <= now + timedelta(minutes=SAFETY_MINUTES):
            print(f"[预测] 第{no:>2}场 开球 {kick} 已进入安全垫，跳过")
            continue
        targets.append(r)

    if not targets:
        print("[预测] 没有需要补的场次")
        return rows

    print(f"[预测] 待补 {len(targets)} 场；"
          f"{'dry-run，不调用 HTTP' if not apply else '开始调用 ' + BASE_URL}")
    if not apply:
        return rows

    with httpx.Client(base_url=BASE_URL, trust_env=False) as client:
        for r in targets:
            fid = int(r["fixture_id"])
            label = f"第{r['no']}场 {r['home']}-{r['away']} fixture={fid}"
            try:
                resp = client.post(f"/api/predict/{fid}", timeout=PREDICT_TIMEOUT)
            except Exception as e:
                print(f"  FAIL {label}: {type(e).__name__}: {e}")
                continue
            if resp.status_code != 200:
                print(f"  FAIL {label}: HTTP {resp.status_code} {resp.text[:200]}")
                continue
            try:
                llm = ((resp.json().get("result") or {}).get("llm") or {})
            except ValueError:
                llm = {}
            print(f"  OK   {label}  LLM {llm.get('win') or '?'} "
                  f"{llm.get('score') or ''}".rstrip())
    return _load(issue)[1]


def build_payload(issue: str, meta: dict, rows: list[dict]) -> dict:
    """按 /api/sfc/matches 的 payload 形状拼一期，供 archive_payload 使用。

    pred/book/llm 直接取 predictions 表（与页面/存档同一套字段），
    cz_result 的 "home/draw/away" 要转回体彩的 "3/1/0" 再写库。
    """
    from app.api.sfc import _pred_rows      # 复用同一套映射，别手写第二份

    fids = [int(r["fixture_id"]) for r in rows if r.get("fixture_id")]
    recs = _pred_rows(fids)
    matches = []
    for r in rows:
        fid = int(r["fixture_id"]) if r.get("fixture_id") else None
        rec = recs.get(fid) or {}
        res = (r.get("cz_result") or "").strip() or None
        matches.append({
            "no": int(r["no"]),
            "league": r.get("league") or "",
            "home": r.get("home") or "",
            "away": r.get("away") or "",
            "match_date": str(r.get("match_date") or "")[:10],
            "kickoff": (r["kickoff_at"].strftime("%Y-%m-%d %H:%M:%S")
                        if r.get("kickoff_at") else None),
            "fixture_id": fid,
            "had": (None if all(r.get(k) is None for k in ("had_h", "had_d", "had_a"))
                    else {"h": float(r["had_h"]) if r.get("had_h") is not None else None,
                          "d": float(r["had_d"]) if r.get("had_d") is not None else None,
                          "a": float(r["had_a"]) if r.get("had_a") is not None else None}),
            "book": rec.get("book"),
            "pred": rec.get("pred"),
            "llm": rec.get("llm"),
            "result": _DIR_BACK.get(res) if res else None,
            "score": r.get("cz_score") or None,
        })
    return {
        "lottery_name": (meta or {}).get("lottery_name") or "胜负14",
        "issue": issue,
        "sale_begin": (meta or {}).get("sale_begin"),
        "sale_end": (meta or {}).get("sale_end"),
        "draw_time": (meta or {}).get("draw_time"),
        "matches": matches,
    }


def main():
    ap = argparse.ArgumentParser(description="历史胜负14期补关联/补预测/重发公共结果")
    ap.add_argument("--issue", required=True, help="期号，如 26185")
    ap.add_argument("--only", help="只处理这些场次号，逗号分隔（默认全部）")
    ap.add_argument("--apply", action="store_true", help="真正写库/调用预测（默认 dry-run）")
    ap.add_argument("--predict", action="store_true", help="对缺预测的场次调用 HTTP 预测")
    ap.add_argument("--publish", action="store_true", help="回档并重发公共结果")
    args = ap.parse_args()

    issue = str(args.issue).strip()
    only = _parse_only(args.only)
    meta, rows = _load(issue)
    if not meta:
        print(f"期号 {issue} 不存在")
        return 2
    if len(rows) != 14:
        print(f"期号 {issue} 只有 {len(rows)} 场数据，先确认存档是否完整")
        return 2
    sale_end = meta.get("sale_end")
    print(f"期号 {issue} · 停售 {sale_end} · 开奖 {meta.get('draw_time')} · "
          f"当前 {datetime.now():%Y-%m-%d %H:%M:%S}")

    rows = link_missing(issue, rows, apply=args.apply)
    if args.predict:
        rows = predict_missing(issue, rows, only=only, apply=args.apply)

    if not args.publish:
        return 0

    missing_fid = [r["no"] for r in rows if not r.get("fixture_id")]
    if missing_fid:
        print(f"[发布] 还有第 {missing_fid} 场没有 fixture_id，先补关联；不发布")
        return 1
    if not args.apply:
        print("[发布] dry-run：加 --apply 才会回档并发布")
        return 0

    stats = archive_payload(build_payload(issue, meta, rows))
    print(f"[回档] 期 {stats.get('issue')} / {stats.get('matches')} 场 / "
          f"有预测 {stats.get('with_pred')}")
    out = sfc_review_service.publish_current(issue, source="admin")
    print(f"[发布] status={out.get('status')} version={out.get('version')} "
          f"late={out.get('late')} "
          f"late_pred_nos={out.get('late_pred_nos')}")
    if out.get("status") != "ready":
        print(f"[发布] 失败：{out.get('error')}")
        return 1
    # 历史列表是 300s 快照缓存，不 bump 的话页面还会显示旧的无票面版本。
    try:
        from app.services import history_cache_service
        history_cache_service.bump("sfc:issues")
        print("[发布] 历史缓存已作废")
    except Exception as e:
        print(f"[发布] 历史缓存 bump 失败(不影响数据): {type(e).__name__}: {e}")
    print(f"[发布] 注数 {out.get('ticket', {}).get('notes')} / "
          f"¥{out.get('ticket', {}).get('cost')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
