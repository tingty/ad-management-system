# -*- coding: utf-8 -*-
"""V4.190 · Impact（impact.com）Partner Report API 模板专项测试。

全部使用隔离 SQLite 与模拟上游响应，不触达真实 API，不写入真实凭据。
覆盖：Basic Auth 构造 / date_only 北京边界 / 报表响应解析 / 幂等键 /
组合凭据脱敏 / 端到端 test_connection / 字段映射 / 前端采集守约。
"""
import asyncio
import base64
import os
import sys
import tempfile
import unittest
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import advertiser_api  # noqa: E402
import advertiser_protocol  # noqa: E402
from database import Base  # noqa: E402
from migrations import IMPACT_FIELD_MAP_SEED, IMPACT_TEMPLATE_ID  # noqa: E402
from models import ApiFieldMap  # noqa: E402


def _read(rel: str) -> str:
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _record(action_id="ACT-1", commission="2.50"):
    return {
        "Action ID": action_id,
        "Advertiser Name": "BrandA",
        "Campaign Name": "Summer",
        "Order ID": "ORD-9",
        "Action Date": "2026-12-05T10:00:00Z",
        "Action Status": "locked",
        "Action Type": "Sale",
        "Sale Amount": "50.00",
        "Commission Amount": commission,
        "Currency": "USD",
    }


class _Resp:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload
        self.text = str(payload)

    def json(self):
        return self._payload


class TestImpactTemplate(unittest.TestCase):
    def test_template_declaration(self):
        tpl = advertiser_api.template_by_code(IMPACT_TEMPLATE_ID)
        self.assertIsNotNone(tpl)
        self.assertEqual(tpl["code"], "impact")
        self.assertEqual(tpl["name"], "Impact")
        self.assertEqual(tpl["auth_type"], "basic")
        proto = tpl["protocol"]
        self.assertEqual(proto["style"], "rest")
        self.assertEqual(proto["auth"], "basic")
        self.assertEqual(proto["cid_in"], "none")
        self.assertEqual(proto["records_path"], "Records")
        self.assertEqual(proto["date_value_format"], "date_only")
        self.assertEqual(proto["path_values"]["report_id"], "mp_action_listing_fast")
        self.assertEqual(proto["external_id_path"], "Action ID")

    def test_required_fields_only_sid_and_token(self):
        tpl = advertiser_api.template_by_code(IMPACT_TEMPLATE_ID)
        keys = [f["key"] for f in tpl["required_fields"]]
        self.assertEqual(keys, ["sid", "auth_token"])
        self.assertFalse(advertiser_api.requires_cid(IMPACT_TEMPLATE_ID))
        compose = tpl["credential_compose"]
        self.assertEqual(compose["prefix"], "basic:")
        self.assertEqual(compose["parts"], ["sid", "auth_token"])

    def test_other_templates_unaffected(self):
        for code in ("cj_publisher_commissions", "awin_publisher_transactions",
                     "partnerstack", "rakuten_advertising"):
            proto = advertiser_protocol.protocol_of(code)
            self.assertIn(proto.get("auth", "bearer"), ("bearer", "query_param"))
        req = advertiser_protocol.build_request(
            template_code="partnerstack", endpoint="", token="PK", cid="",
            since_event_date="2026-12-01T00:00:00Z",
            before_event_date="2026-12-08T00:00:00Z")
        self.assertIn("Bearer", req["headers"].get("Authorization", ""))


class TestImpactProtocol(unittest.TestCase):
    def test_basic_auth_header_and_url_path(self):
        req = advertiser_protocol.build_request(
            template_code="impact", endpoint="", token="basic:ACCT123|TOK456", cid="",
            since_event_date="2026-12-01T00:00:00Z",
            before_event_date="2026-12-08T16:00:00Z")
        self.assertEqual(req["method"], "GET")
        self.assertEqual(
            req["url"],
            "https://api.impact.com/Mediapartners/ACCT123/Reports/mp_action_listing_fast")
        scheme, encoded = req["headers"]["Authorization"].split(" ", 1)
        self.assertEqual(scheme, "Basic")
        self.assertEqual(base64.b64decode(encoded).decode(), "ACCT123:TOK456")

    def test_date_only_beijing_boundary(self):
        req = advertiser_protocol.build_request(
            template_code="impact", endpoint="", token="basic:SID|TOK", cid="",
            since_event_date="2026-12-01T16:00:00Z",   # 北京 12-02 00:00
            before_event_date="2026-12-08T16:00:00Z")  # 北京 12-09 00:00 (exclusive)
        self.assertEqual(req["params"]["START_DATE"], "2026-12-02")
        self.assertEqual(req["params"]["END_DATE"], "2026-12-08")

    def test_parse_records_and_external_id(self):
        body = {"Records": [_record()]}
        parsed = advertiser_protocol.parse_response(template_code="impact", body=body)
        self.assertEqual(parsed["count"], 1)
        self.assertTrue(parsed["complete"])
        self.assertEqual(len(parsed["records"]), 1)
        self.assertEqual(
            advertiser_protocol.external_id_of(parsed["records"][0], "impact"), "ACT-1")

    def test_credential_secrets_split_for_redaction(self):
        raw = "basic:ACCT123|TOK456"
        out_token, secrets, note, headers = asyncio.run(
            advertiser_api.resolve_credential("impact", raw))
        self.assertEqual(out_token, raw)
        self.assertIn("ACCT123", secrets)
        self.assertIn("TOK456", secrets)
        self.assertIn("Basic", note)
        self.assertEqual(headers, {})

    def test_display_url_redacts_sid(self):
        raw = "basic:ACCT123|TOK456"
        _, secrets, _, _ = asyncio.run(advertiser_api.resolve_credential("impact", raw))
        display = advertiser_protocol.request_display(
            method="GET",
            url="https://api.impact.com/Mediapartners/ACCT123/Reports/mp_action_listing_fast",
            params={})
        redacted = advertiser_api._redact_text(display, raw, secrets)
        self.assertNotIn("ACCT123", redacted)
        self.assertIn("***", redacted)


class TestImpactEndToEnd(unittest.TestCase):
    def test_test_connection_full_chain(self):
        captured = {}

        class _Client:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return None

            async def request(self, method, url, **kwargs):
                captured["method"] = method
                captured["url"] = url
                captured["headers"] = kwargs.get("headers") or {}
                captured["params"] = kwargs.get("params") or {}
                return _Resp(200, {"Records": [_record()]})

            async def post(self, *a, **kw):
                return _Resp(200, {"Records": []})

        with mock.patch.object(advertiser_api.httpx, "AsyncClient", side_effect=_Client):
            out = asyncio.run(advertiser_api.test_connection(
                template_code="impact", endpoint="", token="basic:SID1|TOKEN1", cid="",
                since_event_date="2026-12-01T16:00:00Z",
                before_event_date="2026-12-08T16:00:00Z"))
        self.assertTrue(out["ok"], out.get("error"))
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["record_count"], 1)
        self.assertEqual(captured["url"],
                         "https://api.impact.com/Mediapartners/SID1/Reports/mp_action_listing_fast")
        self.assertEqual(captured["params"]["START_DATE"], "2026-12-02")
        self.assertEqual(captured["params"]["END_DATE"], "2026-12-08")
        self.assertTrue(captured["headers"]["Authorization"].startswith("Basic "))

    def test_field_map_seed_unified_columns(self):
        targets = {row[1] for row in IMPACT_FIELD_MAP_SEED}
        for required in ("fact.commission_id", "source_record.external_id",
                         "fact.advertiser_name", "fact.order_id", "fact.event_date",
                         "fact.commission_amount_usd", "fact.sale_amount_usd",
                         "fact.action_status", "fact.is_void"):
            self.assertIn(required, targets)

    def test_field_map_seeds_into_db(self):
        tmp = tempfile.mktemp(suffix=".db")
        engine = create_engine(f"sqlite:///{tmp}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
        session = sessionmaker(bind=engine)()
        try:
            from migrations import _seed_field_map
            added = _seed_field_map(session, IMPACT_TEMPLATE_ID, IMPACT_FIELD_MAP_SEED)
            self.assertGreater(added, 0)
            self.assertEqual(_seed_field_map(session, IMPACT_TEMPLATE_ID, IMPACT_FIELD_MAP_SEED), 0)
            self.assertGreater(session.query(ApiFieldMap).filter_by(
                template_id=IMPACT_TEMPLATE_ID).count(), 0)
        finally:
            session.close()
            engine.dispose()
            if os.path.exists(tmp):
                os.remove(tmp)


class TestImpactFrontendContract(unittest.TestCase):
    def test_frontend_renders_compose_fields(self):
        page = _read("frontend/src/pages/AdvertiserApi.tsx")
        self.assertIn("auth_token: ''", page)
        self.assertIn("composeKeys", page)
        # Impact 凭据由模板声明驱动，前端不得写死 impact 渠道分支。
        self.assertNotIn("key === 'impact'", page)

    def test_api_template_forwards_compose_and_auth(self):
        src = _read("backend/routers.py")
        self.assertIn('"credential_compose": t.get("credential_compose")', src)
        self.assertIn('"auth_type": t.get("auth_type"', src)


if __name__ == "__main__":
    unittest.main()
