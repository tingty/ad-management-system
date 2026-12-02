# -*- coding: utf-8 -*-
"""V4.159 · 广告主 API「测试接口 500」修复专项测试。

背景：Rakuten 对接测试抽屉曾在创建连接后请求失败 500，所有字段显示「—」。
排查结论：①运行中的旧后端缺 Rakuten 模板；②上游 REST 顶层数组响应经
ApiTestOut.response: Optional[dict] 序列化会抛 ValidationError → 500；
③测试抽屉文案硬编码 CJ（PublisherCommission / GraphQL / Bearer / 延迟提示）。

本测试锁定：
1. response 支持 dict / list / 标量，ApiTestOut 不再因 list 抛 500；
2. 失败路径也按模板注入 record_object / request_method，Rakuten 不再显示 CJ 文案；
3. 顶层数组响应在完整 test_connection 链路下安全返回；
4. 前端抽屉文案按模板动态推导，无硬编码 CJ 专属展示。
"""
import asyncio
import json
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import advertiser_api  # noqa: E402
import advertiser_protocol  # noqa: E402
import schemas  # noqa: E402


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _resp(status, body):
    r = mock.MagicMock()
    r.status_code = status
    r.text = json.dumps(body, ensure_ascii=False)
    r.json.return_value = body
    return r


class TestResponseSerialization(unittest.TestCase):
    def test_api_test_out_accepts_top_level_list(self):
        """顶层数组响应不能再触发 Pydantic ValidationError → HTTP 500。"""
        out = schemas.ApiTestOut(**{
            "ok": True, "response": [{"id": 1}, {"id": 2}], "request_body": {},
        })
        self.assertIsInstance(out.response, list)
        self.assertEqual(len(out.response), 2)

    def test_envelope_keeps_list_and_wraps_scalar(self):
        env = advertiser_api._test_envelope(
            ok=True, error="", count=2, http_code=200, response=[{"id": 1}])
        self.assertIsInstance(env["response"], list)
        scalar = advertiser_api._test_envelope(
            ok=True, error="", count=0, http_code=200, response="plain text")
        self.assertEqual(scalar["response"], {"value": "plain text"})

    def test_redact_record_supports_containers(self):
        self.assertEqual(
            advertiser_api._redact_record([{"token": "SECRET"}], "SECRET"),
            [{"token": "***"}])
        self.assertEqual(advertiser_api._redact_record("SECRET", "SECRET"), "***")


class TestFailurePathTemplateMetadata(unittest.TestCase):
    """失败路径也必须按模板返回对象名与方法，避免 Rakuten 显示 CJ 残留。"""

    def _run(self, template_code, token=""):
        return asyncio.run(advertiser_api.test_connection(
            template_code=template_code, endpoint="", token=token, cid="",
            since_event_date="2026-11-25T00:00:00Z",
            before_event_date="2026-12-02T23:59:59Z"))

    def test_rakuten_failure_shows_transaction_and_get(self):
        out = self._run("rakuten_advertising")
        self.assertFalse(out["ok"])
        self.assertEqual(out["record_object"], "Transaction")
        self.assertEqual(out["request_method"], "GET")
        self.assertNotIn("PublisherCommission", out["record_object"])

    def test_cj_failure_still_shows_publisher_commission_and_post(self):
        out = self._run("cj_publisher_commissions")
        self.assertFalse(out["ok"])
        self.assertEqual(out["record_object"], "PublisherCommission")
        self.assertEqual(out["request_method"], "POST")

    def test_unknown_template_has_no_cj_fallback(self):
        out = self._run("does_not_exist")
        self.assertFalse(out["ok"])
        self.assertEqual(out["record_object"], "")

    def test_every_failure_path_keeps_full_contract(self):
        for template_code in ("rakuten_advertising", "awin_publisher_transactions",
                              "partnerstack", "cj_publisher_commissions"):
            out = self._run(template_code)
            for key in ("record_object", "request_method", "window_since",
                        "window_before", "request_url", "request_body", "response"):
                self.assertIn(key, out)


class TestTopLevelArrayEndToEnd(unittest.TestCase):
    """mock 上游返回顶层数组，完整走通 test_connection 且可 Pydantic 序列化。"""

    def test_list_body_does_not_500(self):
        access = _resp(200, {"access_token": "ACCESS", "expires_in": 3600})
        business = _resp(200, [{"etransaction_id": "E1", "commission_amount": "1.25"}])

        shared = [access, business]

        class _Client:
            def __init__(self, responses, **kwargs):
                self.responses = responses  # 共享队列：换 token 与业务请求各建一个 client

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def request(self, *args, **kwargs):
                return self.responses.pop(0)

            async def post(self, *args, **kwargs):
                return self.responses.pop(0)

        with mock.patch.object(advertiser_api.httpx, "AsyncClient",
                               side_effect=lambda *a, **kw: _Client(shared, **kw)):
            with mock.patch.object(advertiser_protocol, "parse_response",
                                   return_value={"records": [{"etransaction_id": "E1"}],
                                                 "count": 1, "complete": True, "cursor": ""}):
                out = asyncio.run(advertiser_api.test_connection(
                    template_code="rakuten_advertising", endpoint="",
                    token="oauthcc:id|secret|4752032", cid="",
                    since_event_date="2026-11-25T00:00:00Z",
                    before_event_date="2026-12-02T23:59:59Z", timeout_sec=5))
        self.assertTrue(out["ok"])
        self.assertIsInstance(out["response"], list)
        schemas.ApiTestOut(**out)  # 不抛异常即通过


class TestFrontendDrawerDynamic(unittest.TestCase):
    """抽屉文案按模板动态，不再写死 CJ 的展示。"""

    @classmethod
    def setUpClass(cls):
        cls.page = _read("frontend/src/pages/AdvertiserApi.tsx")
        cls.api = _read("frontend/src/api.ts")

    def test_no_hardcoded_cj_drawer_copy(self):
        for stale in ("正在请求 CJ 接口", "PublisherCommission · 最多 10 条",
                      "<th>commissionId</th>", "<th>orderId</th>",
                      "CJ 佣金明细通常延迟 1–3 天，窗口太短"):
            self.assertNotIn(stale, self.page)

    def test_drawer_uses_template_metadata(self):
        for key in ("drawerTpl?.record_object", "drawerTpl?.record_object_desc",
                    "drawerTpl?.name", "drawerAuthText", "sampleColumns",
                    "isRestTpl", "drawerResult?.record_object"):
            self.assertIn(key, self.page)

    def test_response_type_allows_list(self):
        self.assertIn("response: Record<string, unknown> | unknown[] | null", self.api)

    def test_drawer_structure_contract_intact(self):
        for key in ('className="ad-drawer" role="dialog"', "ad-drawer-sec-head",
                    "pretty(drawerResult?.response_text)", "ad-sample-table"):
            self.assertIn(key, self.page)


if __name__ == "__main__":
    unittest.main()
