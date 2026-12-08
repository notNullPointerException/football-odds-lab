# -*- coding: utf-8 -*-
"""胜负14公共结果：发布窗口、可见性、覆盖规则、自动任务止损。

用户口径（2026-12-08，含两次追加修正）：
  · 只有 admin 能手动跑 14 场；【实际停售时间】前 1 小时自动出公共结果
    （停售 21/22/23 点都可能，不写死钟点）。
  · 所有会员看到同一份；到点前不泄露票面。
  · 截止投注前官网覆盖 admin：准备窗口强制重跑 14 场，用最新赔率/伤停
    覆盖早期 ready 票（每期只强制一次，失败不重复烧钱）。
  · 到了截止时间后 admin 覆盖官网：auto 停止；admin 仍可重跑并覆盖最终版。
  · 自动任务不无限重试：error 行冷却 5 分钟、最多 3 次。
"""
import unittest
from datetime import datetime, timedelta
from unittest import mock

from app.services import sfc_publish_service as pub
from app.services import sfc_review_service as svc


class _FakeDB:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, *a, **kw):
        return self


class _FakeFirst:
    def __init__(self, row):
        self.row = row

    def first(self):
        return self.row


class _FirstDB(_FakeDB):
    def __init__(self, row):
        self.row = row

    def execute(self, *a, **kw):
        return _FakeFirst(self.row)


def _meta(sale_end: datetime) -> dict:
    return {"issue": "26180", "sale_end": sale_end.strftime("%Y-%m-%d %H:%M:%S")}


def _row(status="ready", version=1, payload=None, error=None,
         publish_at=None, published_at=None, updated_at=None) -> dict:
    now = datetime.now()
    return {
        "issue": "26180",
        "status": status,
        "source": "admin",
        "version": version,
        "publish_at": publish_at or now + timedelta(hours=1),
        "published_at": published_at or now,
        "updated_at": updated_at or now,
        "error": error,
        "payload": payload or {},
    }


def _ticket() -> dict:
    return {
        "notes": 64, "cost": 128, "n_double": 6, "n_triple": 0, "n_single": 8,
        "expected_hits": 11.1, "p_all": 0.0123,
        "per_match": [{"match_no": i, "k": 1, "selection": ["3"],
                       "cover_prob": 0.8} for i in range(1, 15)],
    }


class PublicationWindowTest(unittest.TestCase):
    def test_publish_at_is_one_hour_before_sale_end(self):
        sale_end = datetime(2026, 12, 8, 22, 0)
        self.assertEqual(svc.sale_end_for(_meta(sale_end)), sale_end)
        self.assertEqual(svc.publish_at_for(_meta(sale_end)),
                         sale_end - timedelta(hours=1))
        self.assertIsNone(svc.publish_at_for({}))

    def _state(self, row, now, is_admin=False, meta=None):
        with mock.patch.object(svc, "_ensure_once"), \
                mock.patch.object(svc, "SessionLocal", lambda: _FakeDB()), \
                mock.patch.object(svc, "_issue_meta",
                                  lambda db, issue: meta or _meta(now + timedelta(hours=3))), \
                mock.patch.object(svc, "_publication_row",
                                  lambda db, issue: row):
            return svc.publication_state("26180", is_admin, now=now)

    def test_before_publish_no_row_is_pending_for_member(self):
        now = datetime(2026, 12, 8, 20, 0)
        d = self._state(None, now, meta=_meta(now + timedelta(hours=2)))
        self.assertEqual(d["status"], "pending")
        self.assertFalse(d["visible"])
        self.assertEqual(d["seconds_until_publish"], 3600)
        self.assertNotIn("ticket", d)

    def test_ready_row_hidden_from_member_before_publish(self):
        now = datetime(2026, 12, 8, 20, 0)
        row = _row(payload={"ticket": _ticket(), "p_all": 0.0123,
                            "pred_at": "2026-12-08 19:00:00"})
        d = self._state(row, now)
        self.assertEqual(d["status"], "pending")
        self.assertNotIn("ticket", d)

    def test_admin_can_preview_ready_row_before_publish(self):
        now = datetime(2026, 12, 8, 20, 0)
        row = _row(payload={"ticket": _ticket(), "p_all": 0.0123})
        d = self._state(row, now, is_admin=True)
        self.assertEqual(d["status"], "ready")
        self.assertTrue(d["preview"])
        self.assertTrue(d["ticket"]["per_match"])

    def test_ready_row_visible_after_publish(self):
        now = datetime(2026, 12, 8, 21, 5)
        row = _row(payload={"ticket": _ticket(), "p_all": 0.0123})
        meta = _meta(now + timedelta(minutes=30))
        d = self._state(row, now, meta=meta)
        self.assertEqual(d["status"], "ready")
        self.assertFalse(d["preview"])
        self.assertTrue(d["visible"])
        self.assertEqual(d["version"], 1)

    def test_no_row_after_publish_member_generating_admin_missing(self):
        now = datetime(2026, 12, 8, 21, 5)
        meta = _meta(now + timedelta(minutes=30))
        self.assertEqual(self._state(None, now, meta=meta)["status"], "generating")
        self.assertEqual(
            self._state(None, now, is_admin=True, meta=meta)["status"], "missing")

    def test_error_row_hidden_before_publish(self):
        now = datetime(2026, 12, 8, 20, 0)
        row = _row(status="error", error="还差第 8 场没有预测",
                   payload={"missing_nos": [8]})
        self.assertEqual(self._state(row, now)["status"], "pending")
        d = self._state(row, now, is_admin=True)
        self.assertEqual(d["status"], "error")
        self.assertTrue(d["preview"])
        self.assertEqual(d["missing_nos"], [8])

    def test_error_row_visible_after_publish(self):
        now = datetime(2026, 12, 8, 21, 5)
        row = _row(status="error", error="还差第 8 场没有预测")
        d = self._state(row, now, meta=_meta(now + timedelta(minutes=30)))
        self.assertEqual(d["status"], "error")
        self.assertIn("第 8 场", d["error"])

    def test_locked_after_sale_end(self):
        now = datetime(2026, 12, 8, 22, 5)
        row = _row(payload={"ticket": _ticket(), "p_all": 0.0123})
        d = self._state(row, now, meta=_meta(now - timedelta(minutes=5)))
        self.assertEqual(d["status"], "ready")
        self.assertTrue(d["locked"])

    def test_no_issue(self):
        with mock.patch.object(svc, "_ensure_once"):
            d = svc.publication_state(None)
        self.assertEqual(d["status"], "missing")
        self.assertIsNone(d["issue"])


class PublishRulesTest(unittest.TestCase):
    """publish_current：auto 默认不覆盖、refresh 可覆盖、admin 停售后可覆盖。"""

    def _publish(self, *, source="admin", existing=None, probs=True,
                 missing=None, meta=None, now=None, refresh=False):
        now = now or datetime.now()
        meta = meta or _meta(now + timedelta(hours=2))
        save = mock.MagicMock()
        patches = [
            mock.patch.object(svc, "_ensure_once"),
            mock.patch.object(svc, "SessionLocal", lambda: _FakeDB()),
            mock.patch.object(svc, "_issue_meta", lambda db, issue: meta),
            mock.patch.object(svc, "_match_rows", lambda db, issue: []),
            mock.patch.object(svc, "_publication_row",
                              lambda db, issue: existing),
            mock.patch.object(svc, "_save_publication", save),
            mock.patch.object(svc, "load_prediction_probs",
                              return_value=({
                                  "probs": [[0.5, 0.3, 0.2]] * 14,
                                  "pred_coverage": 14, "missing_nos": missing or [],
                                  "fallback_nos": [], "lam_nos": [], "weak_nos": [],
                                  "pred_at": "2026-12-08 19:00:00",
                                  "src": "pred", "coverage": 14,
                              } if probs else {
                                  "probs": None, "error": "还差第 8 场没有预测",
                                  "missing_nos": missing or [8],
                                  "fallback_nos": [], "lam_nos": [], "weak_nos": [],
                                  "pred_coverage": 13, "pred_at": None,
                                  "src": None, "coverage": 13,
                              })),
            mock.patch.object(svc, "build_ticket",
                              return_value=_ticket()),
            mock.patch.object(svc, "publication_state",
                              return_value={"status": "ready"}),
        ]
        for p in patches:
            p.start()
        try:
            return svc.publish_current("26180", source, 1,
                                       refresh=refresh), save
        finally:
            for p in reversed(patches):
                p.stop()

    def test_auto_never_overwrites_ready(self):
        r, save = self._publish(source="auto", existing=_row())
        self.assertEqual(r["skipped"], "already_published")
        save.assert_not_called()

    def test_auto_refresh_overwrites_ready_before_cutoff(self):
        r, save = self._publish(source="auto", existing=_row(version=2),
                                refresh=True)
        self.assertEqual(r["status"], "ready")
        save.assert_called_once()
        args = save.call_args[0]
        self.assertEqual(args[1], "ready")
        self.assertEqual(args[2], "auto")
        self.assertEqual(args[3], 3)          # version = existing + 1

    def test_auto_after_cutoff_is_locked(self):
        now = datetime.now()
        r, save = self._publish(
            source="auto", refresh=True,
            meta=_meta(now - timedelta(minutes=5)))
        self.assertTrue(r["locked"])
        save.assert_not_called()

    def test_admin_after_cutoff_overwrites_official(self):
        # 用户 2026-12-08：「到了截止时间后 admin 覆盖官网的」——
        # 收盘赔率最终版，不再锁死。
        now = datetime.now()
        r, save = self._publish(
            existing=_row(version=4),
            meta=_meta(now - timedelta(minutes=5)))
        self.assertEqual(r["status"], "ready")
        save.assert_called_once()
        args = save.call_args[0]
        self.assertEqual(args[2], "admin")
        self.assertEqual(args[3], 5)
        self.assertTrue(args[-1]["late"])

    def test_admin_failure_keeps_existing_ticket(self):
        r, save = self._publish(existing=_row(), probs=False)
        self.assertEqual(r["error"], "还差第 8 场没有预测")
        self.assertTrue(r["kept_existing"])
        save.assert_not_called()

    def test_failure_without_existing_writes_error_row(self):
        r, save = self._publish(existing=None, probs=False)
        self.assertEqual(r["status"], "error")
        self.assertEqual(r["version"], 1)
        save.assert_called_once()
        args = save.call_args[0]
        self.assertEqual(args[1], "error")
        self.assertEqual(args[2], "admin")

    def test_success_bumps_version(self):
        r, save = self._publish(existing=_row(version=2))
        self.assertEqual(r["status"], "ready")
        save.assert_called_once()
        args = save.call_args[0]
        self.assertEqual(args[1], "ready")
        self.assertEqual(args[3], 3)          # version = existing + 1
        payload = args[-1]
        self.assertEqual(payload["ticket"]["notes"], 64)
        self.assertGreater(payload["p_all"], 0)

    def test_late_initial_publish_allowed(self):
        now = datetime.now()
        r, save = self._publish(
            source="admin", existing=None,
            meta=_meta(now - timedelta(minutes=5)))
        self.assertEqual(r["status"], "ready")
        save.assert_called_once()
        payload = save.call_args[0][-1]
        self.assertTrue(payload["late"])


class PublishJobTest(unittest.TestCase):
    """自动任务：窗口前不动、陈旧 ready 强制刷新一次、error 冷却/次数上限。"""

    def _job(self, meta, state, predict=None, publish=None, refreshed=None):
        refreshed = set() if refreshed is None else refreshed
        with mock.patch.object(pub, "_LOCK", mock.MagicMock(
                acquire=mock.MagicMock(return_value=True),
                release=mock.MagicMock())), \
                mock.patch.object(pub, "_REFRESH_DONE", refreshed), \
                mock.patch.object(svc, "latest_current_issue", return_value="26180"), \
                mock.patch.object(svc, "get_issue_meta", return_value=meta), \
                mock.patch.object(svc, "publication_state", return_value=state), \
                mock.patch("app.services.sfc_predict_service.sfc_predict_job",
                           return_value=predict or {}) as pj, \
                mock.patch.object(svc, "publish_current",
                                  return_value=publish or {"status": "ready"}) as pc:
            r = pub.sfc_publish_job()
        return r, pj, pc, refreshed

    def test_too_early_does_nothing(self):
        now = datetime.now()
        r, pj, pc, _ = self._job(_meta(now + timedelta(hours=3)),
                                 {"status": "pending"})
        self.assertEqual(r["status"], "too_early")
        pj.assert_not_called()
        pc.assert_not_called()

    def test_closed_does_nothing(self):
        now = datetime.now()
        r, pj, pc, _ = self._job(_meta(now - timedelta(minutes=1)),
                                 {"status": "missing"})
        self.assertEqual(r["status"], "closed")
        pj.assert_not_called()
        pc.assert_not_called()

    def test_fresh_ready_is_not_overwritten(self):
        # pred_at 晚于准备窗口（publish_at - 20min）→ 已经是新数据，不重跑
        now = datetime.now()
        state = {"status": "ready", "version": 1,
                 "pred_at": now.strftime("%Y-%m-%d %H:%M:%S")}
        r, pj, pc, done = self._job(_meta(now + timedelta(hours=1)), state)
        self.assertEqual(r["status"], "already_published")
        pj.assert_not_called()
        pc.assert_not_called()
        self.assertNotIn("26180", done)

    def test_stale_ready_is_refreshed_and_overwritten(self):
        # admin 提前几小时跑 → 准备窗口强制重跑 14 场，refresh=True 覆盖
        now = datetime.now()
        old = (now - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
        state = {"status": "ready", "version": 1, "pred_at": old}
        r, pj, pc, done = self._job(
            _meta(now + timedelta(hours=1)), state,
            predict={"issue": "26180", "total": 14, "predicted": 14,
                     "forced": True},
            publish={"status": "ready", "version": 2})
        self.assertEqual(r["status"], "ready")
        pj.assert_called_once_with(force=True)
        pc.assert_called_once_with("26180", "auto", refresh=True)
        self.assertIn("26180", done)

    def test_refresh_failure_keeps_old_ticket_and_stops(self):
        # 第一次强制刷新后发布失败（旧票保留）→ 下一轮不能再烧 14 场
        now = datetime.now()
        old = (now - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
        state = {"status": "ready", "version": 2, "pred_at": old}
        done = set()
        r1, pj1, pc1, done = self._job(
            _meta(now + timedelta(hours=1)), state, refreshed=done,
            predict={"issue": "26180", "total": 14, "predicted": 14},
            publish={"status": "error", "kept_existing": True,
                     "error": "预测不齐"})
        self.assertTrue(r1["kept_existing"])
        pj1.assert_called_once_with(force=True)
        self.assertIn("26180", done)

        r2, pj2, pc2, done = self._job(
            _meta(now + timedelta(hours=1)), state, refreshed=done)
        self.assertEqual(r2["status"], "refresh_skipped")
        pj2.assert_not_called()
        pc2.assert_not_called()

    def test_predict_fetch_failed_does_not_publish_or_burn_marker(self):
        # 上游拉列表就失败了：不能拿库里的旧预测冒充刷新结果，也不算用掉刷新机会
        now = datetime.now()
        state = {"status": "missing", "version": None, "updated_at": None}
        done = set()
        r, pj, pc, done = self._job(
            _meta(now + timedelta(hours=1)), state, refreshed=done,
            predict={"issue": None, "total": 0, "predicted": 0, "failed": 0})
        self.assertEqual(r["status"], "predict_failed")
        pc.assert_not_called()
        self.assertNotIn("26180", done)

    def test_error_cooldown(self):
        now = datetime.now()
        state = {"status": "error", "version": 1,
                 "updated_at": now.strftime("%Y-%m-%d %H:%M:%S")}
        r, pj, pc, _ = self._job(_meta(now + timedelta(hours=1)), state)
        self.assertEqual(r["status"], "cooldown")
        pj.assert_not_called()
        pc.assert_not_called()

    def test_error_attempts_exhausted(self):
        now = datetime.now()
        state = {"status": "error", "version": 3,
                 "updated_at": (now - timedelta(minutes=30)).strftime(
                     "%Y-%m-%d %H:%M:%S")}
        r, pj, pc, _ = self._job(_meta(now + timedelta(hours=1)), state)
        self.assertEqual(r["status"], "attempts_exhausted")
        pj.assert_not_called()
        pc.assert_not_called()

    def test_predict_busy_does_not_publish_half_set(self):
        now = datetime.now()
        state = {"status": "missing", "version": None, "updated_at": None}
        done = set()
        r, pj, pc, done = self._job(
            _meta(now + timedelta(hours=1)), state, refreshed=done,
            predict={"skipped": "busy"})
        self.assertEqual(r["status"], "predict_busy")
        pc.assert_not_called()
        # 预测忙不算刷新完成，下一轮还要再试
        self.assertNotIn("26180", done)

    def test_window_predicts_then_publishes(self):
        now = datetime.now()
        state = {"status": "missing", "version": None, "updated_at": None}
        r, pj, pc, done = self._job(
            _meta(now + timedelta(hours=1)), state,
            predict={"issue": "26180", "total": 14, "predicted": 14},
            publish={"status": "ready", "version": 1})
        self.assertEqual(r["status"], "ready")
        # 没有 ready 行也要 force：库里可能存着 admin 几小时前的预测
        pj.assert_called_once_with(force=True)
        pc.assert_called_once_with("26180", "auto", refresh=True)
        self.assertIn("26180", done)


class CurrentFixtureStateTest(unittest.TestCase):
    def _state(self, fid, hit, sale_end):
        with mock.patch.object(svc, "_ensure_once"), \
                mock.patch.object(svc, "latest_current_issue",
                                  return_value="26180"), \
                mock.patch.object(svc, "SessionLocal",
                                  lambda: _FirstDB(hit)), \
                mock.patch.object(svc, "_issue_meta",
                                  lambda db, issue: {"sale_end": sale_end}):
            return svc.current_sfc_fixture_state(fid)

    def test_current_open_match(self):
        sale_end = datetime.now() + timedelta(hours=2)
        d = self._state(123, (5,), sale_end.strftime("%Y-%m-%d %H:%M:%S"))
        self.assertTrue(d["is_current"])
        self.assertFalse(d["closed"])
        self.assertEqual(d["match_no"], 5)

    def test_current_closed_match(self):
        sale_end = datetime.now() - timedelta(minutes=5)
        d = self._state(123, (5,), sale_end.strftime("%Y-%m-%d %H:%M:%S"))
        self.assertTrue(d["is_current"])
        self.assertTrue(d["closed"])

    def test_not_in_current_issue(self):
        sale_end = datetime.now() + timedelta(hours=2)
        d = self._state(999, None, sale_end.strftime("%Y-%m-%d %H:%M:%S"))
        self.assertFalse(d["is_current"])
        self.assertIsNone(d["match_no"])


if __name__ == "__main__":
    unittest.main()
