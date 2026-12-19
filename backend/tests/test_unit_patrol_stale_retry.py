# -*- coding: utf-8 -*-
"""巡检：/api/jc/matches 重启后首个请求 stale 的短重试（不访问网络/DB）。"""
import os
import unittest

os.environ.setdefault("APP_ENV", "test")  # 防止 patrol 模块把 APP_ENV 设成 master

from tools.patrol_hourly import Runner, http_check, v_jc_matches  # noqa: E402


class _Resp:
    status_code = 200
    headers = {"content-type": "application/json"}
    text = ""

    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


class _Client:
    def __init__(self, payloads):
        self.payloads = list(payloads)
        self.calls = 0

    def get(self, path, timeout=None):
        self.calls += 1
        i = min(self.calls - 1, len(self.payloads) - 1)
        return _Resp(self.payloads[i])


def _payload(stale=False, refreshing=False):
    return {"stale": stale, "refreshing": refreshing,
            "days": [], "total_count": 0}


class StaleRetryTest(unittest.TestCase):
    def _run(self, client):
        r = Runner()
        data = http_check(r, client, "API", "竞彩实时盘口", "/api/jc/matches",
                          validate=v_jc_matches, retry_stale=True, retry_wait=0)
        return r, data

    def test_restart_snapshot_recovers_on_retry(self):
        client = _Client([_payload(stale=True, refreshing=True), _payload()])
        r, _ = self._run(client)
        self.assertEqual(client.calls, 2)
        self.assertEqual(len(r.checks), 1)
        self.assertTrue(r.checks[0]["ok"])
        self.assertIn("恢复", r.checks[0]["d"])

    def test_real_upstream_failure_still_fails(self):
        client = _Client([_payload(stale=True, refreshing=True)])
        r, _ = self._run(client)
        self.assertEqual(client.calls, 3)  # retry_times=2 -> 共 3 次
        self.assertFalse(r.checks[0]["ok"])

    def test_stale_without_refreshing_is_not_retried(self):
        # 同步拉取失败走 stale 兜底（没有 refreshing）-> 直接失败，不重试
        client = _Client([_payload(stale=True, refreshing=False)])
        r, _ = self._run(client)
        self.assertEqual(client.calls, 1)
        self.assertFalse(r.checks[0]["ok"])

    def test_normal_response_single_call(self):
        client = _Client([_payload()])
        r, _ = self._run(client)
        self.assertEqual(client.calls, 1)
        self.assertTrue(r.checks[0]["ok"])


if __name__ == "__main__":
    unittest.main()
