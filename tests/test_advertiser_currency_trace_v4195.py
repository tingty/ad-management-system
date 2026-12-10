# -*- coding: utf-8 -*-
"""V4.195 · 真实币种字段 + 多接口测试链路专项测试。

覆盖：
1. 五个模板 currency_fields 声明与缺失默认 USD；
2. 销售/佣金币种分列落库，商品子表带币种；
3. 报表标签/导出按行使用真实币种，不再固定 USD；
4. 测试链路 request_calls 脱敏、截断、保留现有顶层契约；
5. 前端抽屉新增链路卡片、CSV 预览，报表新增币种筛选与符号展示。
"""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import advertiser_api  # noqa: E402
import advertiser_ingest  # noqa: E402
import advertiser_protocol  # noqa: E402
import advertiser_reports  # noqa: E402
import advertiser_trace  # noqa: E402
import migrations  # noqa: E402
from database import Base  # noqa: E402
from models import ApiFieldMap, ApiFactItem, ApiUnifiedFact  # noqa: E402


def _read(rel: str) -> str:
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class TestCurrencyResolution(unittest.TestCase):
    def test_template_currency_sources(self):
        cases = [
            ("cj_publisher_commissions", {}, ("USD", "USD")),
            ("awin_publisher_transactions",
             {"saleAmount": {"currency": "EUR"}, "commissionAmount": {"currency": "GBP"}},
             ("EUR", "GBP")),
            ("partnerstack", {"currency": "CAD", "transaction": {"currency": "USD"}},
             ("USD", "CAD")),
            ("rakuten_advertising", {"currency": "JPY"}, ("JPY", "JPY")),
            ("impact_agency", {"original_currency": "EUR"}, ("EUR", "EUR")),
            ("impact_agency", {}, ("USD", "USD")),
            ("rakuten_advertising", {"currency": "bad"}, ("USD", "USD")),
        ]
        for template, record, expected in cases:
            with self.subTest(template=template, record=record):
                sale, commission, _ = advertiser_protocol.currency_of(record, template)
                self.assertEqual((sale, commission), expected)

    def test_all_templates_declare_currency_fields(self):
        for tpl in advertiser_api.PRESET_TEMPLATES:
            self.assertIn("currency_fields", tpl["protocol"], tpl["code"])
            self.assertIn("sale", tpl["protocol"]["currency_fields"])
            self.assertIn("commission", tpl["protocol"]["currency_fields"])


class TestCurrencyIngest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mktemp(suffix=".db")
        self.engine = create_engine(
            f"sqlite:///{self.tmp}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.db = self.Session()
        for source, target, transform, note in migrations.CJ_FIELD_MAP_SEED:
            self.db.add(ApiFieldMap(template_id=migrations.CJ_TEMPLATE_ID,
                                    source_path=source, target_field=target,
                                    transform=transform, version=1, enabled=True, note=note))
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        try:
            os.remove(self.tmp)
        except OSError:
            pass

    def test_fact_and_item_currency_written(self):
        record = {
            "commissionId": "C-CUR-1", "orderId": "O-CUR-1",
            "eventDate": "2026-12-01T10:00:00Z", "saleAmountUsd": "10.00",
            "pubCommissionAmountUsd": "1.00", "actionStatus": "new",
            "items": [{"sku": "SKU-1", "quantity": 1,
                       "perItemSaleAmountUsd": "10.00", "totalCommissionUsd": "1.00"}],
        }
        stats = advertiser_ingest.ingest_records(
            self.db, records=[record], connection_id=1,
            template_id=migrations.CJ_TEMPLATE_ID)
        self.assertEqual(stats["inserted"], 1)
        fact = self.db.query(ApiUnifiedFact).first()
        item = self.db.query(ApiFactItem).first()
        self.assertEqual(fact.currency_code, "USD")
        self.assertFalse(hasattr(fact, "commission_currency_code"))  # V4.197：已物理合并
        self.assertEqual(fact.currency_source, "const:USD")
        self.assertEqual(item.currency_code, "USD")

    def test_labels_and_export_symbol(self):
        self.db.execute(text(migrations.ORDER_VIEW_SQL))
        migrations._seed_field_labels(self.db)
        labels = advertiser_reports.field_labels(self.db, "fact")["all"]
        by_key = {c["column_key"]: c for c in labels}
        self.assertEqual(by_key["currency_code"]["label"], "币种")
        self.assertEqual(by_key["currency_code"]["format"], "currency")
        self.assertTrue(by_key["currency_code"]["visible"])
        self.assertIsNone(by_key["sale_amount_usd"]["unit"])
        self.assertEqual(advertiser_reports.currency_symbol("EUR"), "€")
        self.assertEqual(advertiser_reports.currency_symbol("USD"), "💲")
        self.assertEqual(advertiser_reports.currency_symbol("XYZ"), "XYZ")
        self.assertEqual(advertiser_reports._csv_value(
            "USD", {"format": "currency"}), "USD")
        self.assertEqual(advertiser_reports._csv_value(
            "10.00", {"format": "decimal2"}, "EUR"), "10.00 €")


class TestCallTrace(unittest.TestCase):
    def test_trace_redacts_and_caps(self):
        trace = advertiser_trace.CallTrace(["SECRET"], max_chars=120)
        trace.add(label="接口 SECRET", kind="report", url="https://x.test/?token=SECRET",
                  params={"token": "SECRET"}, headers={"Authorization": "Bearer SECRET"},
                  response={"value": "SECRET" * 100}, response_text="SECRET")
        calls = trace.to_list()
        self.assertEqual(len(calls), 1)
        self.assertNotIn("SECRET", json.dumps(calls, ensure_ascii=False))
        self.assertTrue(calls[0]["response"]["truncated"])
        self.assertEqual(calls[0]["headers"]["Authorization"], "***")

    def test_test_connection_returns_call_chain(self):
        body = {"data": {"publisherCommissions": {
            "count": 1, "payloadComplete": True, "maxCommissionId": "1", "records": [],
        }}}
        response = mock.MagicMock()
        response.status_code = 200
        response.text = json.dumps(body)
        response.json.return_value = body
        with mock.patch.object(advertiser_api.httpx.AsyncClient, "post",
                               new=mock.AsyncMock(return_value=response)):
            out = asyncio.run(advertiser_api.test_connection(
                template_code="cj_publisher_commissions",
                endpoint="https://commissions.api.cj.com/query",
                token="SUPER_SECRET_TOKEN", cid="12345",
                since_event_date="2026-12-01T00:00:00Z",
                before_event_date="2026-12-02T00:00:00Z"))
        self.assertTrue(out["ok"])
        self.assertEqual(len(out["request_calls"]), 1)
        call = out["request_calls"][0]
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["kind"], "report")
        self.assertIn("publisherCommissions", call["request_body"]["query"])
        self.assertNotIn("SUPER_SECRET_TOKEN", json.dumps(out, ensure_ascii=False))


class TestFrontendContract(unittest.TestCase):
    def test_test_drawer_shows_call_chain(self):
        page = _read("frontend/src/pages/AdvertiserApi.tsx")
        for token in ("接口请求链路", "ad-call-card", "csvPreview", "UiJsonView value={call.response}"):
            self.assertIn(token, page)
        api = _read("frontend/src/api.ts")
        self.assertIn("request_calls: ApiTestCall[]", api)

    def test_reports_show_real_currency(self):
        page = _read("frontend/src/pages/AdvertiserReports.tsx")
        for token in ("CURRENCY_SYMBOLS", "currencySymbol(", "currency_code", "原币未换算"):
            self.assertIn(token, page)


if __name__ == "__main__":
    unittest.main()
