# -*- coding: utf-8 -*-
"""巡检：API-Football /status 的 response 同时兼容 dict 与 list。"""
import os
import unittest
from unittest.mock import patch

os.environ.setdefault("APP_ENV", "test")

from app.core.config import settings  # noqa: E402
from tools.patrol_hourly import Runner, check_vendors  # noqa: E402


class _Resp:
    status_code = 200
    text = ""

    def __init__(self, data, headers=None):
        self._data = data
        self.headers = headers or {}

    def json(self):
        return self._data


class VendorStatusShapeTest(unittest.TestCase):
    def _check(self, status_payload):
        calls = [
            _Resp(status_payload, {"x-ratelimit-requests-limit": "7500"}),
            _Resp({"data": []}),  # 火山方舟等 OpenAI 兼容端点的 /models
        ]
        with patch.multiple(
                settings,
                api_football_base_url="https://v3.football.api-sports.io",
                api_football_key="k",
                deepseek_base_url="https://ark.example.com/api/v3",
                deepseek_api_key="k",
                deepseek_model="m"), \
             patch("tools.patrol_hourly.httpx.get", side_effect=calls):
            runner = Runner()
            check_vendors(runner)
        return next(c for c in runner.checks if c["n"] == "API-Football 订阅/额度")

    def test_dict_response_current_api(self):
        # 2026-12-19 续费 Pro 后现网返回 dict；旧代码 resp_list[0] -> KeyError: 0
        check = self._check({"errors": [], "response": {
            "subscription": {"active": True,
                             "end": "2027-01-19T09:18:05+00:00"},
            "requests": {"current": 1, "limit_day": 7500},
        }})
        self.assertTrue(check["ok"], check)
        self.assertIn("订阅到 2027-01-19", check["d"])

    def test_list_response_docs_shape(self):
        check = self._check({"errors": [], "response": [{
            "subscription": {"active": True,
                             "end": "2027-01-19T09:18:05+00:00"},
            "requests": {"current": 1, "limit_day": 7500},
        }]})
        self.assertTrue(check["ok"], check)

    def test_missing_response_is_safe(self):
        check = self._check({"errors": [], "response": None})
        self.assertTrue(check["ok"], check)
        self.assertIn("正常", check["d"])


if __name__ == "__main__":
    unittest.main()
