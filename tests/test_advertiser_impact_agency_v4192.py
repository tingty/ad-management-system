# -*- coding: utf-8 -*-
"""Impact 唯一模板专项测试（V4.194 起仅 Partner API Reference）。

全部使用隔离 SQLite 与模拟上游响应，不触达真实 API，不写入真实凭据。
覆盖：模板声明 / Basic 凭据脱敏 / 北京日期窗口 / Partner ReportExport → Jobs → Download /
Jobs 无权限回退同步报表 / 双路径失败如实报错 / 字段映射迁移 / 前端契约。
"""
import asyncio
import os
import sys
import tempfile
import unittest
from datetime import datetime
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import advertiser_api  # noqa: E402
import advertiser_impact_agency as impact  # noqa: E402
from database import Base  # noqa: E402
from migrations import (  # noqa: E402
    IMPACT_AGENCY_FIELD_MAP_SEED, IMPACT_AGENCY_TEMPLATE_ID,
    IMPACT_TEMPLATE_ID, _migrate_v4192_1,
)
from models import ApiConnection, ApiFieldMap  # noqa: E402


def _read(rel: str) -> str:
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class _Resp:
    def __init__(self, status: int, payload=None, text: str = ""):
        self.status_code = status
        self._payload = payload
        self.text = text if text else str(payload or "")

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class _FakeClient:
    """按 URL 片段返回模拟响应；实例构造参数会被记录以验证 Basic Auth。"""

    calls = []
    routes = []
    init_kwargs = None

    def __init__(self, *args, **kwargs):
        _FakeClient.init_kwargs = kwargs
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        _FakeClient.calls.append((url, kwargs))
        for fragment, response in self.routes:
            if fragment in url:
                return response
        return _Resp(404, {"error": "no route"})


def _patch_client(routes, calls):
    calls.clear()
    _FakeClient.routes = routes
    _FakeClient.calls = calls
    return mock.patch.object(impact.httpx, "AsyncClient", side_effect=_FakeClient)


CSV_TEXT = (
    "\ufeffaction_id,action_date,Status,Campaign,sale_amount,Payout\r\n"
    "58348.6909.2389429,2026-12-02T08:49:06+08:00,Pending,BrandA,725.99,58.6700\r\n"
    "\r\n"
)
SKU_CSV_TEXT = (
    "\ufeffActionId,SKU,ItemName,Quantity,SaleAmount,Earnings\r\n"
    "58348.6909.2389429,SKU-1,Test Product,1,725.99,58.6700\r\n"
    "\r\n"
)
JSON_RECORD = {
    "Action_Date": "2026-12-02T08:49:06+08:00",
    "Action_Id": "58348.6909.2389429",
    "Campaign": "BrandA",
    "Event_Type": "Online Sale",
    "Status": "Pending",
    "Sale_Amount": "725.99",
    "Payout": "58.6700",
    "SubId1": "20008936",
}
SKU_JSON_RECORD = {
    "ActionId": "58348.6909.2389429",
    "SKU": "SKU-1",
    "ItemName": "Test Product",
    "Quantity": "1",
    "SaleAmount": "725.99",
    "Earnings": "58.6700",
}


def _fetch(**kwargs):
    defaults = dict(
        template_code=IMPACT_AGENCY_TEMPLATE_ID, endpoint="",
        token="basic:SID123|TOKEN456",
        since_event_date="2026-12-01T16:00:00Z",
        before_event_date="2026-12-08T16:00:00Z",
        full_records=True,
    )
    defaults.update(kwargs)
    return impact.fetch_window(**defaults)


class TestImpactTemplate(unittest.TestCase):
    def test_only_partner_template_exists(self):
        self.assertIsNone(advertiser_api.template_by_code("impact"))
        tpl = advertiser_api.template_by_code(IMPACT_AGENCY_TEMPLATE_ID)
        self.assertIsNotNone(tpl)
        self.assertEqual(tpl["name"], "Impact Partner 报表")
        self.assertEqual(tpl["auth_type"], "basic")
        self.assertFalse(advertiser_api.requires_cid(IMPACT_AGENCY_TEMPLATE_ID))
        self.assertEqual(tpl["credential_compose"]["parts"], ["sid", "auth_token"])
        proto = tpl["protocol"]
        self.assertEqual(proto["style"], "async_report")
        self.assertEqual(proto["api_scope"], "partner_api_reference")
        self.assertEqual(proto["account_path"], "Mediapartners")
        self.assertEqual(proto["report_id"], "mp_action_listing_sku")
        self.assertEqual(proto["sku_report_id"], "mp_action_sku_listing")
        self.assertNotIn("account_paths", proto)
        self.assertNotIn("Agencies", str(proto))

    def test_credential_split_and_redaction(self):
        sid, secret = impact._credential("basic:SID123|TOKEN456")
        self.assertEqual((sid, secret), ("SID123", "TOKEN456"))
        out, secrets, _, _ = asyncio.run(advertiser_api.resolve_credential(
            IMPACT_AGENCY_TEMPLATE_ID, "basic:SID123|TOKEN456"))
        self.assertEqual(out, "basic:SID123|TOKEN456")
        self.assertIn("SID123", secrets)
        self.assertIn("TOKEN456", secrets)
        self.assertNotIn("SID123", advertiser_api._redact_text(
            "/Mediapartners/SID123/x", "", secrets))

    def test_beijing_inclusive_date_window(self):
        params = impact._date_params("2026-12-01T16:00:00Z", "2026-12-08T16:00:00Z")
        self.assertEqual(params, {"START_DATE": "2026-12-02", "END_DATE": "2026-12-08"})

    def test_csv_parser_skips_bom_and_blank_line(self):
        rows = impact._parse_csv(CSV_TEXT)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["action_id"], "58348.6909.2389429")


class TestImpactFetch(unittest.TestCase):
    def setUp(self):
        self.calls = []

    def _assert_partner_only(self):
        urls = " ".join(u for u, _ in self.calls)
        self.assertIn("/Mediapartners/SID123/", urls)
        self.assertNotIn("/Agencies/", urls)
        self.assertNotIn("SID123|TOKEN456", urls)

    def test_partner_async_export_full_chain(self):
        routes = [
            ("/Mediapartners/SID123/ReportExport/mp_action_listing_sku", _Resp(200, {
                "Status": "QUEUED",
                "QueuedUri": "/Mediapartners/SID123/Jobs/JOB-1"})),
            ("/Mediapartners/SID123/Jobs/JOB-1/Download", _Resp(200, text=CSV_TEXT)),
            ("/Mediapartners/SID123/Jobs/JOB-1", _Resp(200, {
                "Status": "COMPLETED", "PercentageComplete": 100})),
            ("/Mediapartners/SID123/ReportExport/mp_action_sku_listing", _Resp(200, {
                "Status": "QUEUED",
                "QueuedUri": "/Mediapartners/SID123/Jobs/JOB-2"})),
            ("/Mediapartners/SID123/Jobs/JOB-2/Download", _Resp(200, text=SKU_CSV_TEXT)),
            ("/Mediapartners/SID123/Jobs/JOB-2", _Resp(200, {"Status": "COMPLETED"})),
        ]
        with _patch_client(routes, self.calls), mock.patch.object(
                impact.asyncio, "sleep", new=mock.AsyncMock()):
            out = asyncio.run(_fetch())
        self.assertTrue(out["ok"], out.get("error"))
        self.assertEqual(out["mode"], "async_export")
        self.assertEqual(out["account_type"], "Mediapartners")
        self.assertEqual(out["report_id"], "mp_action_listing_sku")
        self.assertEqual(out["sku_report_id"], "mp_action_sku_listing")
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["merge_stats"]["matched_sku_rows"], 1)
        self.assertIn("ReportExport 异步导出成功", out["hint"])
        self.assertEqual(_FakeClient.init_kwargs["auth"], ("SID123", "TOKEN456"))
        self._assert_partner_only()

    def test_jobs_forbidden_falls_back_to_partner_sync(self):
        routes = [
            ("/Mediapartners/SID123/ReportExport/", _Resp(200, {
                "Status": "QUEUED",
                "QueuedUri": "/Mediapartners/SID123/Jobs/JOB-3"})),
            ("/Mediapartners/SID123/Jobs/JOB-3", _Resp(403, {"status": 403})),
            ("/Mediapartners/SID123/Reports/mp_action_listing_sku", _Resp(200, {
                "@total": "1", "@numpages": "1", "Records": [JSON_RECORD]})),
            ("/Mediapartners/SID123/Reports/mp_action_sku_listing", _Resp(200, {
                "@total": "1", "@numpages": "1", "Records": [SKU_JSON_RECORD]})),
        ]
        with _patch_client(routes, self.calls), mock.patch.object(
                impact.asyncio, "sleep", new=mock.AsyncMock()):
            out = asyncio.run(_fetch())
        self.assertTrue(out["ok"], out.get("error"))
        self.assertEqual(out["mode"], "sync_report")
        self.assertEqual(out["account_type"], "Mediapartners")
        self.assertEqual(out["all_records"][0]["action_id"], "58348.6909.2389429")
        self.assertEqual(out["all_records"][0]["product_names"], "Test Product")
        self.assertTrue(any("Jobs 无权限" in n for n in out["notes"]))
        self.assertEqual(out["count"], 1)
        self._assert_partner_only()

    def test_both_partner_paths_unavailable_reports_failure(self):
        routes = [
            ("/Mediapartners/SID123/ReportExport/", _Resp(403, {"status": 403})),
            ("/Mediapartners/SID123/Reports/", _Resp(403, {"status": 403})),
        ]
        with _patch_client(routes, self.calls), mock.patch.object(
                impact.asyncio, "sleep", new=mock.AsyncMock()):
            out = asyncio.run(_fetch())
        self.assertFalse(out["ok"])
        self.assertIn("均不可用", out["error"])
        self.assertIn("接口权限", out["hint"])
        self._assert_partner_only()

    def test_test_connection_routes_to_partner_engine(self):
        routes = [
            ("/Mediapartners/SID123/ReportExport/mp_action_listing_sku", _Resp(200, {
                "Status": "QUEUED",
                "QueuedUri": "/Mediapartners/SID123/Jobs/JOB-4"})),
            ("/Mediapartners/SID123/Jobs/JOB-4/Download", _Resp(200, text=CSV_TEXT)),
            ("/Mediapartners/SID123/Jobs/JOB-4", _Resp(200, {"Status": "COMPLETED"})),
            ("/Mediapartners/SID123/ReportExport/mp_action_sku_listing", _Resp(403, {
                "status": 403})),
            ("/Mediapartners/SID123/Reports/mp_action_sku_listing", _Resp(200, {
                "@total": "1", "@numpages": "1", "Records": [SKU_JSON_RECORD]})),
        ]
        with _patch_client(routes, self.calls), mock.patch.object(
                impact.asyncio, "sleep", new=mock.AsyncMock()):
            out = asyncio.run(advertiser_api.test_connection(
                template_code=IMPACT_AGENCY_TEMPLATE_ID, endpoint="",
                token="basic:SID123|TOKEN456", cid="",
                since_event_date="2026-12-01T16:00:00Z",
                before_event_date="2026-12-08T16:00:00Z", full_records=True))
        self.assertTrue(out["ok"], out.get("error"))
        self.assertEqual(out["record_object"], "Action")
        self.assertEqual(out["all_records"][0]["action_id"], "58348.6909.2389429")
        self._assert_partner_only()


class TestImpactMigration(unittest.TestCase):
    def test_real_column_mapping_and_template_migration(self):
        targets = {row[1] for row in IMPACT_AGENCY_FIELD_MAP_SEED}
        for required in ("source_record.external_id", "fact.commission_id",
                         "fact.order_id", "fact.advertiser_name", "fact.event_date",
                         "fact.action_status", "fact.event_name",
                         "fact.sale_amount_usd", "fact.commission_amount_usd",
                         "fact.is_void"):
            self.assertIn(required, targets)
        sources = {row[0] for row in IMPACT_AGENCY_FIELD_MAP_SEED}
        self.assertIn("action_id", sources)
        self.assertIn("Campaign", sources)
        self.assertIn("Payout", sources)
        self.assertNotIn("Action ID", sources)

        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        try:
            engine = create_engine("sqlite:///" + tmp.name)
            Base.metadata.create_all(engine)
            session = sessionmaker(bind=engine)()
            try:
                session.add(ApiFieldMap(
                    template_id=IMPACT_TEMPLATE_ID, source_path="Action ID",
                    target_field="source_record.external_id", transform="direct",
                    version=1, enabled=1))
                session.add(ApiConnection(
                    name="旧 Impact 连接", template_code=IMPACT_TEMPLATE_ID,
                    token_enc="", status="draft", created_at=datetime.utcnow(),
                    updated_at=datetime.utcnow(), config_updated_at=datetime.utcnow()))
                session.commit()
                with engine.begin() as conn:
                    note = _migrate_v4192_1(conn)
                self.assertIn(IMPACT_AGENCY_TEMPLATE_ID, note)
                self.assertEqual(session.query(ApiFieldMap).filter_by(
                    template_id=IMPACT_TEMPLATE_ID).count(), 0)
                self.assertGreater(session.query(ApiFieldMap).filter_by(
                    template_id=IMPACT_AGENCY_TEMPLATE_ID).count(), 0)
                conn_row = session.query(ApiConnection).first()
                self.assertEqual(conn_row.template_code, IMPACT_AGENCY_TEMPLATE_ID)
                with engine.begin() as conn:
                    _migrate_v4192_1(conn)
                self.assertEqual(session.query(ApiFieldMap).filter_by(
                    template_id=IMPACT_AGENCY_TEMPLATE_ID).count(),
                    len(IMPACT_AGENCY_FIELD_MAP_SEED))
            finally:
                session.close()
                engine.dispose()
        finally:
            os.remove(tmp.name)

    def test_no_old_impact_template_in_frontend_hardcode(self):
        page = _read("frontend/src/pages/AdvertiserApi.tsx")
        self.assertNotIn("key === 'impact'", page)
        self.assertIn("auth_token: ''", page)

    def test_no_agency_api_reference_in_runtime_code(self):
        """运行链路上不得出现 Agency API 路径或历史 agency_* 报表 ID。"""
        runtime = "\n".join(_read(p) for p in (
            "backend/advertiser_api.py",
            "backend/advertiser_impact_agency.py",
            "frontend/src/pages/AdvertiserApi.tsx",
        ))
        self.assertNotIn("/Agencies/", runtime)
        self.assertNotIn('"Agencies"', runtime)
        self.assertNotIn("agency_action_listing", runtime)
        self.assertNotIn("agency_action_sku_listing", runtime)
        self.assertNotIn("优先 Agency", runtime)


if __name__ == "__main__":
    unittest.main()
