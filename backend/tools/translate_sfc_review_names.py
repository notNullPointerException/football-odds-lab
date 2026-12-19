# -*- coding: utf-8 -*-
"""把已生成的胜负14复盘摘要里的英文球员名翻成中文。

复盘摘要是 DeepSeek 依据 facts_json 写的历史文本。facts_json 里已有真实
球员名，但从 2026-12-19 起 facts 才在生成前做中文名解析；更早的摘要会保留
"Moussa Soumano" 这类英文名。这里不重新调用复盘 LLM，只把摘要中能对应到
facts 的球员名替换成中文，翻译失败的名字保留英文。

用法：
  .venv/bin/python tools/translate_sfc_review_names.py            # 预览
  .venv/bin/python tools/translate_sfc_review_names.py --apply    # 写库
  .venv/bin/python tools/translate_sfc_review_names.py --issue 26186 --apply
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from sqlalchemy import text

from app.db.session import SessionLocal
from prediction.predict import _translate_player_names

_INITIAL = re.compile(r"^(?:[A-Z]\.\s*)+")
_BOUNDARY = r"(?<![A-Za-z]){}(?![A-Za-z])"


def _names_from_facts(facts: dict) -> set[str]:
    names: set[str] = set()
    for ev in facts.get("events") or []:
        for key in ("player", "assist"):
            v = str(ev.get(key) or "").strip()
            if v:
                names.add(v)
    for side in ("home", "away"):
        lineup = (facts.get("lineups") or {}).get(side) or {}
        for p in (lineup.get("startXI") or []) + (lineup.get("subs") or []):
            v = str(p.get("name") or "").strip()
            if v:
                names.add(v)
        for p in (facts.get("players") or {}).get(side, []):
            v = str(p.get("name") or "").strip()
            if v:
                names.add(v)
    return names


def _aliases(name: str) -> set[str]:
    """全名 + 去掉首字母缩写后的名字 + 首/尾单词。

    摘要里同一名球员可能写全名、姓氏或昵称（Gabriel / Cucho / Treichel），
    多给几个别名才能都替换到；真正替换前仍会用整词边界检查。
    """
    out = {name}
    rest = _INITIAL.sub("", name).strip()
    if rest:
        out.add(rest)
    words = re.findall(r"[A-Za-z][A-Za-z'’.-]+", name)
    if words:
        out.add(words[0])
        out.add(words[-1])
    return {x for x in out if len(x) >= 3 and re.search(r"[A-Za-z]", x)}


def _in_summary(alias: str, summary: str) -> bool:
    return bool(re.search(_BOUNDARY.format(re.escape(alias)), summary))


def _replace_names(summary: str, mapping: dict[str, str]) -> str:
    for alias in sorted(mapping, key=len, reverse=True):
        summary = re.sub(_BOUNDARY.format(re.escape(alias)),
                         lambda _m, z=mapping[alias]: z, summary)
    return summary


def run(issues: list[str] | None, apply: bool) -> int:
    db = SessionLocal()
    try:
        where = ""
        params = {}
        if issues:
            keys = []
            for i, issue in enumerate(issues):
                k = f"i{i}"
                keys.append(f":{k}")
                params[k] = issue
            where = f"WHERE issue IN ({','.join(keys)})"
        rows = db.execute(text(f"""
            SELECT id, issue, match_no, summary, facts_json
            FROM sfc_match_reviews
            {where}
            ORDER BY issue, match_no
        """), params).mappings().all()
        if not rows:
            print("没有可处理的复盘记录")
            return 0

        pending: list[tuple[dict, dict[str, str]]] = []
        aliases: set[str] = set()
        for r in rows:
            summary = str(r["summary"] or "")
            if not summary or not re.search(r"[A-Za-z]", summary):
                continue
            try:
                facts = json.loads(r["facts_json"] or "{}")
            except Exception:
                facts = {}
            if not isinstance(facts, dict):
                continue
            found: dict[str, str] = {}
            for name in _names_from_facts(facts):
                for alias in _aliases(name):
                    if _in_summary(alias, summary):
                        found[alias] = name
                        aliases.add(alias)
            if found:
                pending.append((dict(r), found))

        if not aliases:
            print("没有需要翻译的英文球员名")
            return 0

        print(f"待处理 {len(pending)} 条复盘，英文名 {len(aliases)} 个")
        translated = _translate_player_names(sorted(aliases))
        print(f"翻译成功 {len(translated)}/{len(aliases)}")
        changed = 0
        for r, found in pending:
            mapping = {a: translated[a] for a in found if a in translated}
            if not mapping:
                continue
            new_summary = _replace_names(str(r["summary"]), mapping)
            if new_summary == r["summary"]:
                continue
            changed += 1
            if apply:
                db.execute(text("""
                    UPDATE sfc_match_reviews SET summary=:s WHERE id=:id
                """), {"s": new_summary, "id": r["id"]})
            print(f"{r['issue']} 第 {r['match_no']} 场: {len(mapping)} 个名字")
            print("  " + new_summary[:160])
        if apply and changed:
            db.commit()
        print(f"{'已更新' if apply else '预计更新'} {changed} 条")
        return 0
    finally:
        db.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--issue", action="append", help="只处理指定期号，可重复")
    ap.add_argument("--apply", action="store_true", help="写库；不加只预览")
    args = ap.parse_args()
    sys.exit(run(args.issue, args.apply))


if __name__ == "__main__":
    main()
