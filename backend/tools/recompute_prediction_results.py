# -*- coding: utf-8 -*-
"""一次性重算历史结算标记（大小球 / 让球）。

【为什么】
2026-12-05 修了 prediction_result_service 的两处结算 bug，但只影响以后回填：
  1. 大小球写死「总进球 >= 3」当大球，LLM 选 2 / 3 / 3.5 等线时判错；
  2. 平手盘直接跳过，handicap_correct 永远 NULL。
另外 2026-06 那批老数据只有结构化字段（llm_ou_line/llm_ou_type、
llm_handicap_num/llm_handicap_team），自由文本为空，旧逻辑也判不了。

【口径】（2026-12-06 用户确认）
- 有预测就按这条预测自己的盘口线/让球重新判；判对了记 1，判错了记 0。
- 完全没预测（大小球 4 条、让球 6 条；这 4 条连 llm_win/llm_score 也没有）
  → 对应列 NULL，不参与命中率分母。win_correct / score_in_top3 只在
  llm_win / llm_score 为空时置 NULL，不重算对错。
- 走水仍算正确（与现有口径一致）。
- --fill-win-score：只补历史遗留的 NULL（有 llm_win/llm_score 却从没判过），
  已有 0/1 一律不动。同时把 model_compare_logs 里对应的 53 条（已结算但
  actual_*、三个命中标记全是 NULL）按各自文本补齐。

【安全】
默认 dry-run，只打印不写库。--apply 会先把旧值写 JSON 备份，再在事务里更新。
model_compare_logs 只同步 ou_correct（它没有 handicap_correct 列），且按它自己
的 llm_over_under 重算，不复制 predictions 的值；--fill-win-score 才补
actual_* / win_correct / score_correct，且只补 NULL。

用法(cwd = backend):
    .venv/bin/python tools/recompute_prediction_results.py              # dry-run
    .venv/bin/python tools/recompute_prediction_results.py --show=20    # 多看几条
    .venv/bin/python tools/recompute_prediction_results.py --fill-win-score
    .venv/bin/python tools/recompute_prediction_results.py --fill-win-score --apply
"""
import argparse
import json
import os
import sys
from collections import Counter
from datetime import datetime

sys.path.insert(0, ".")

from sqlalchemy import text  # noqa: E402

from app.db.session import SessionLocal  # noqa: E402
from app.services.prediction_result_service import (  # noqa: E402
    judge_handicap,
    judge_ou,
    judge_score_top3,
    judge_win,
    parse_handicap,
    parse_ou_prediction,
)

PRED_SQL = """
SELECT fixture_id, actual_home_goals, actual_away_goals,
       win_correct, over25_correct, handicap_correct, score_in_top3,
       llm_win, llm_over_under, llm_handicap, llm_score,
       llm_ou_line, llm_ou_type, llm_handicap_num, llm_handicap_team
FROM predictions
WHERE actual_home_goals IS NOT NULL AND actual_away_goals IS NOT NULL
ORDER BY fixture_id
"""

MODEL_SQL = """
SELECT l.id, l.fixture_id, l.llm_over_under, l.ou_correct,
       l.llm_win, l.llm_score, l.win_correct, l.score_correct,
       l.actual_home_goals AS log_gh, l.actual_away_goals AS log_ga,
       COALESCE(l.actual_home_goals, p.actual_home_goals) AS actual_home_goals,
       COALESCE(l.actual_away_goals, p.actual_away_goals) AS actual_away_goals
FROM model_compare_logs l
LEFT JOIN predictions p ON p.fixture_id = l.fixture_id
WHERE COALESCE(l.actual_home_goals, p.actual_home_goals) IS NOT NULL
  AND COALESCE(l.actual_away_goals, p.actual_away_goals) IS NOT NULL
ORDER BY l.id
"""


def _label(v):
    return "NULL" if v is None else str(v)


def _fmt_change(counter):
    return "，".join(f"{k} {v}" for k, v in sorted(counter.items()))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="正式写库（默认只 dry-run）")
    ap.add_argument("--backup", default="", help="备份 JSON 路径（默认 /tmp/...）")
    ap.add_argument("--show", type=int, default=10, help="dry-run 展示前 N 条差异")
    ap.add_argument("--fill-win-score", action="store_true",
                    help="只补历史 NULL 的 win_correct/score_in_top3，并补齐 model_compare_logs")
    args = ap.parse_args()

    db = SessionLocal()
    try:
        preds = db.execute(text(PRED_SQL)).mappings().all()
        models = db.execute(text(MODEL_SQL)).mappings().all()
        if not args.fill_win_score:
            # 默认只处理日志自己有赛果的行；跨表借 predictions 赛果是补数模式的事
            models = [r for r in models
                      if r["log_gh"] is not None and r["log_ga"] is not None]

        pred_diffs = []
        ou_change, hc_change = Counter(), Counter()
        wc_change, sc_change = Counter(), Counter()
        ou_judged = hc_judged = 0
        for r in preds:
            gh, ga = r["actual_home_goals"], r["actual_away_goals"]
            total = gh + ga
            line, typ = parse_ou_prediction(
                r["llm_over_under"], r["llm_ou_line"], r["llm_ou_type"])
            new_oc = judge_ou(total, line, typ)
            hc_val = parse_handicap(
                r["llm_handicap"], r["llm_handicap_num"], r["llm_handicap_team"])
            new_hc = judge_handicap(gh, ga, hc_val)
            # 没有胜平负/比分预测的行，不应计数；有预测的行默认不重算对错，
            # --fill-win-score 只补从没判过的 NULL。
            has_win = bool((r["llm_win"] or "").strip())
            has_score = bool((r["llm_score"] or "").strip())
            new_wc = r["win_correct"] if has_win else None
            new_sc = r["score_in_top3"] if has_score else None
            if args.fill_win_score:
                if has_win and new_wc is None:
                    new_wc = judge_win(r["llm_win"], gh, ga)
                if has_score and new_sc is None:
                    new_sc = judge_score_top3(r["llm_score"], gh, ga)

            if new_oc is not None:
                ou_judged += 1
            if new_hc is not None:
                hc_judged += 1
            if new_oc != r["over25_correct"]:
                ou_change[f"{_label(r['over25_correct'])}->{_label(new_oc)}"] += 1
            if new_hc != r["handicap_correct"]:
                hc_change[f"{_label(r['handicap_correct'])}->{_label(new_hc)}"] += 1
            if new_wc != r["win_correct"]:
                wc_change[f"{_label(r['win_correct'])}->{_label(new_wc)}"] += 1
            if new_sc != r["score_in_top3"]:
                sc_change[f"{_label(r['score_in_top3'])}->{_label(new_sc)}"] += 1
            if (new_oc != r["over25_correct"] or new_hc != r["handicap_correct"]
                    or new_wc != r["win_correct"] or new_sc != r["score_in_top3"]):
                pred_diffs.append({
                    "fixture_id": r["fixture_id"],
                    "old_oc": r["over25_correct"], "new_oc": new_oc,
                    "old_hc": r["handicap_correct"], "new_hc": new_hc,
                    "old_wc": r["win_correct"], "new_wc": new_wc,
                    "old_sc": r["score_in_top3"], "new_sc": new_sc,
                    "score": f"{gh}-{ga}",
                    "ou_text": r["llm_over_under"] or "",
                    "ou_line": line, "ou_type": typ,
                    "hc_text": r["llm_handicap"] or "",
                    "hc_num": r["llm_handicap_num"] or "",
                    "hc_team": r["llm_handicap_team"] or "",
                })

        model_diffs = []
        model_change = Counter()
        model_fill = Counter()
        for r in models:
            gh, ga = r["actual_home_goals"], r["actual_away_goals"]
            total = gh + ga
            line, typ = parse_ou_prediction(r["llm_over_under"], None, None)
            judged = judge_ou(total, line, typ)
            # 判不了（没文本）就保留旧值，别把已有记录洗成 NULL
            new_oc = r["ou_correct"] if judged is None else judged
            new_gh, new_ga = r["log_gh"], r["log_ga"]
            new_wc, new_sc = r["win_correct"], r["score_correct"]
            if args.fill_win_score:
                new_gh = gh if new_gh is None else new_gh
                new_ga = ga if new_ga is None else new_ga
                if new_wc is None:
                    new_wc = judge_win(r["llm_win"], gh, ga)
                if new_sc is None:
                    new_sc = judge_score_top3(r["llm_score"], gh, ga)
            if new_oc != r["ou_correct"]:
                model_change[f"{_label(r['ou_correct'])}->{_label(new_oc)}"] += 1
            if (new_gh != r["log_gh"] or new_ga != r["log_ga"]
                    or new_wc != r["win_correct"] or new_sc != r["score_correct"]):
                model_fill["补 actual/胜平负/比分"] += 1
            if (new_oc != r["ou_correct"] or new_gh != r["log_gh"]
                    or new_ga != r["log_ga"] or new_wc != r["win_correct"]
                    or new_sc != r["score_correct"]):
                model_diffs.append({
                    "id": r["id"], "fixture_id": r["fixture_id"],
                    "ou_text": r["llm_over_under"] or "",
                    "old": r["ou_correct"], "new": new_oc,
                    "gh": new_gh, "ga": new_ga,
                    "wc": new_wc, "sc": new_sc,
                })

        print(f"已结算 predictions: {len(preds)}")
        print(f"  大小球: 可判 {ou_judged} / 无预测 {len(preds) - ou_judged}；"
              f"变更 {sum(ou_change.values())} 行"
              + (f"（{_fmt_change(ou_change)}）" if ou_change else ""))
        print(f"  让球:   可判 {hc_judged} / 无预测 {len(preds) - hc_judged}；"
              f"变更 {sum(hc_change.values())} 行"
              + (f"（{_fmt_change(hc_change)}）" if hc_change else ""))
        print(f"  胜平负: 变更 {sum(wc_change.values())} 行"
              + (f"（{_fmt_change(wc_change)}）" if wc_change else ""))
        print(f"  比分:   变更 {sum(sc_change.values())} 行"
              + (f"（{_fmt_change(sc_change)}）" if sc_change else ""))
        print(f"model_compare_logs: 已结算 {len(models)}；"
              f"ou_correct 变更 {sum(model_change.values())} 行"
              + (f"（{_fmt_change(model_change)}）" if model_change else "")
              + f"；actual/胜平负/比分补 {sum(model_fill.values())} 行")

        if pred_diffs and args.show:
            print(f"\n前 {min(args.show, len(pred_diffs))} 条 predictions 差异：")
            for d in pred_diffs[:args.show]:
                print(f"  #{d['fixture_id']} {d['score']} | "
                      f"大小球 {d['ou_text']!r} line={d['ou_line']} {d['ou_type']} "
                      f"{_label(d['old_oc'])}->{_label(d['new_oc'])} | "
                      f"让球 {d['hc_text']!r} num={d['hc_num']} {d['hc_team']} "
                      f"{_label(d['old_hc'])}->{_label(d['new_hc'])} | "
                      f"胜平负 {_label(d['old_wc'])}->{_label(d['new_wc'])} | "
                      f"比分 {_label(d['old_sc'])}->{_label(d['new_sc'])}")
        if model_diffs and args.show:
            print(f"\n前 {min(args.show, len(model_diffs))} 条 model_compare_logs 差异：")
            for d in model_diffs[:args.show]:
                print(f"  id={d['id']} fixture={d['fixture_id']} "
                      f"{d['ou_text']!r} ou {_label(d['old'])}->{_label(d['new'])} | "
                      f"{d['gh']}-{d['ga']} 胜平负->{_label(d['wc'])} 比分->{_label(d['sc'])}")

        if not args.apply:
            print("\nDRY-RUN：未写库。确认后加 --apply 执行。")
            return

        if not pred_diffs and not model_diffs:
            print("\n没有需要更新的行。")
            return

        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup_path = args.backup or f"/tmp/predictions_results_backup_{ts}.json"
        backup = {
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "predictions": [
                {"fixture_id": r["fixture_id"],
                 "win_correct": r["win_correct"],
                 "over25_correct": r["over25_correct"],
                 "handicap_correct": r["handicap_correct"],
                 "score_in_top3": r["score_in_top3"]}
                for r in preds
            ],
            "model_compare_logs": [
                {"id": r["id"],
                 "actual_home_goals": r["log_gh"],
                 "actual_away_goals": r["log_ga"],
                 "win_correct": r["win_correct"],
                 "ou_correct": r["ou_correct"],
                 "score_correct": r["score_correct"]}
                for r in models
            ],
        }
        os.makedirs(os.path.dirname(os.path.abspath(backup_path)), exist_ok=True)
        with open(backup_path, "w", encoding="utf-8") as f:
            json.dump(backup, f, ensure_ascii=False, indent=1)
        print(f"\n备份已写入：{backup_path}")

        for d in pred_diffs:
            db.execute(text(
                "UPDATE predictions SET win_correct=:wc, over25_correct=:oc, "
                "handicap_correct=:hc, score_in_top3=:sc WHERE fixture_id=:fid"
            ), {"wc": d["new_wc"], "oc": d["new_oc"], "hc": d["new_hc"],
                "sc": d["new_sc"], "fid": d["fixture_id"]})
        for d in model_diffs:
            db.execute(text(
                "UPDATE model_compare_logs SET actual_home_goals=:gh, "
                "actual_away_goals=:ga, win_correct=:wc, ou_correct=:oc, "
                "score_correct=:sc WHERE id=:id"
            ), {"gh": d["gh"], "ga": d["ga"], "wc": d["wc"],
                "oc": d["new"], "sc": d["sc"], "id": d["id"]})
        db.commit()

        # 写后复核
        after = db.execute(text(PRED_SQL)).mappings().all()
        bad_ou = bad_hc = bad_wc = bad_sc = 0
        for r in after:
            total = r["actual_home_goals"] + r["actual_away_goals"]
            line, typ = parse_ou_prediction(
                r["llm_over_under"], r["llm_ou_line"], r["llm_ou_type"])
            if r["over25_correct"] != judge_ou(total, line, typ):
                bad_ou += 1
            hc_val = parse_handicap(
                r["llm_handicap"], r["llm_handicap_num"], r["llm_handicap_team"])
            if r["handicap_correct"] != judge_handicap(
                    r["actual_home_goals"], r["actual_away_goals"], hc_val):
                bad_hc += 1
            if r["win_correct"] != judge_win(
                    r["llm_win"], r["actual_home_goals"], r["actual_away_goals"]):
                bad_wc += 1
            if r["score_in_top3"] != judge_score_top3(
                    r["llm_score"], r["actual_home_goals"], r["actual_away_goals"]):
                bad_sc += 1
        remaining = db.execute(text("""
            SELECT SUM(win_correct IS NULL AND COALESCE(llm_win,'')<>'') AS wc_missing,
                   SUM(score_correct IS NULL AND COALESCE(llm_score,'')<>'') AS sc_missing,
                   SUM(ou_correct IS NULL AND COALESCE(llm_over_under,'')<>'') AS ou_missing
            FROM model_compare_logs
            WHERE actual_home_goals IS NOT NULL AND actual_away_goals IS NOT NULL
        """)).mappings().one()
        print(f"已写入：predictions {len(pred_diffs)} 行，"
              f"model_compare_logs {len(model_diffs)} 行")
        print(f"写后复核：大小球不一致 {bad_ou} 行，让球不一致 {bad_hc} 行，"
              f"胜平负不一致 {bad_wc} 行，比分不一致 {bad_sc} 行")
        print(f"model_compare_logs 仍可补 NULL：胜平负 {remaining['wc_missing'] or 0}，"
              f"比分 {remaining['sc_missing'] or 0}，"
              f"大小球 {remaining['ou_missing'] or 0}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
