# -*- coding: utf-8 -*-
"""用户侧错误话术：只出人话、不泄露系统细节（2026-12-07）。"""
import unittest
from unittest.mock import Mock, patch

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.core.error_handlers import (
    SERVER_ERROR_MSG,
    VALIDATION_ERROR_MSG,
    register_exception_handlers,
)
from prediction.errors import (
    PredictError,
    LLM_BAD_RESPONSE_REASON,
    LLM_BUSY_REASON,
    LLM_TIMEOUT_REASON,
    LLM_UNAVAILABLE_REASON,
    llm_failure_reason,
)


class LlmReasonTest(unittest.TestCase):
    def test_status_mapping(self):
        self.assertEqual(llm_failure_reason(429), LLM_BUSY_REASON)
        for code in (401, 402, 403, 500, 502, 503, None):
            self.assertEqual(llm_failure_reason(code), LLM_UNAVAILABLE_REASON)

    def test_no_technical_details(self):
        for msg in (LLM_BUSY_REASON, LLM_UNAVAILABLE_REASON):
            self.assertIn("客服", msg)
            lowered = msg.lower()
            for leaked in ("llm", "deepseek", "key", "api", "401", "402",
                           "429", "500", "余额", "http"):
                self.assertNotIn(leaked, lowered, (msg, leaked))


class CallLlmFailureTest(unittest.TestCase):
    """DeepSeek 额度/key/限流失败 → PredictError 里必须是用户话术。"""

    @classmethod
    def setUpClass(cls):
        from prediction.predict import _call_llm
        cls.call = staticmethod(_call_llm)

    def _reason(self, response=None, error=None):
        ctx = (patch("httpx.post", side_effect=error) if error is not None
               else patch("httpx.post", return_value=response))
        with ctx:
            with self.assertRaises(PredictError) as cm:
                self.call("prompt")
        return cm.exception.reason

    def test_402_balance_exhausted(self):
        resp = Mock(status_code=402, text="Insufficient Balance")
        self.assertEqual(self._reason(resp), LLM_UNAVAILABLE_REASON)

    def test_401_invalid_key(self):
        resp = Mock(status_code=401, text="Invalid API key")
        self.assertEqual(self._reason(resp), LLM_UNAVAILABLE_REASON)

    def test_429_rate_limited(self):
        resp = Mock(status_code=429, text="Too Many Requests")
        self.assertEqual(self._reason(resp), LLM_BUSY_REASON)

    def test_timeout(self):
        reason = self._reason(error=httpx.TimeoutException("read timeout"))
        self.assertEqual(reason, LLM_TIMEOUT_REASON)

    def test_network_error(self):
        reason = self._reason(error=httpx.ConnectError("connection refused"))
        self.assertEqual(reason, LLM_UNAVAILABLE_REASON)

    def test_bad_response_shape(self):
        resp = Mock(status_code=200, text="not json")
        resp.json.side_effect = ValueError("bad json")
        self.assertEqual(self._reason(resp), LLM_BAD_RESPONSE_REASON)

    def test_incomplete_content_returns_none(self):
        resp = Mock(status_code=200)
        resp.json.return_value = {
            "choices": [{"message": {"content": '{"win": "主胜"}'}}]}
        with patch("httpx.post", return_value=resp):
            self.assertIsNone(self.call("prompt"))


class GlobalHandlerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app = FastAPI()
        register_exception_handlers(app)

        @app.get("/boom")
        def boom():
            raise RuntimeError("secret internal detail: db password=123456")

        @app.get("/cases/{n}")
        def case(n: int):
            return {"n": n}

        @app.get("/biz-error")
        def biz_error():
            raise HTTPException(502, "AI 预测服务暂时不可用，请稍后重试；如持续失败，请联系客服处理")

        @app.get("/internal-en")
        def internal_en():
            raise HTTPException(500, "database connection refused")

        cls.client = TestClient(app, raise_server_exceptions=False)

    def test_404_is_chinese(self):
        r = self.client.get("/no-such-path")
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.json()["detail"], "你访问的页面或接口不存在")
        self.assertNotIn("Not Found", r.text)

    def test_405_is_chinese(self):
        r = self.client.post("/cases/1")
        self.assertEqual(r.status_code, 405)
        self.assertEqual(r.json()["detail"], "请求方式不正确")

    def test_validation_error_is_friendly(self):
        r = self.client.get("/cases/not-a-number")
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["detail"], VALIDATION_ERROR_MSG)
        self.assertIn("客服", r.text)

    def test_unhandled_error_hides_internal_detail(self):
        r = self.client.get("/boom")
        self.assertEqual(r.status_code, 500)
        self.assertEqual(r.json()["detail"], SERVER_ERROR_MSG)
        self.assertNotIn("secret", r.text)
        self.assertNotIn("Traceback", r.text)
        self.assertNotIn("db password", r.text)

    def test_business_chinese_detail_preserved(self):
        r = self.client.get("/biz-error")
        self.assertEqual(r.status_code, 502)
        self.assertIn("请联系客服", r.json()["detail"])

    def test_english_5xx_detail_rewritten(self):
        r = self.client.get("/internal-en")
        self.assertEqual(r.status_code, 500)
        self.assertEqual(r.json()["detail"], SERVER_ERROR_MSG)
        self.assertNotIn("database", r.text)


class MaintenancePageTest(unittest.TestCase):
    def test_page_has_contact_and_auto_refresh(self):
        from pathlib import Path
        html = (Path(__file__).resolve().parent.parent
                / "static" / "maintenance.html").read_text(encoding="utf-8")
        self.assertIn("contact@zq168ai.com", html)
        self.assertIn("自动", html)
        self.assertIn("location.reload", html)
        self.assertIn("维护", html)


if __name__ == "__main__":
    unittest.main()
