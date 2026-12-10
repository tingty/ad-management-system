# -*- coding: utf-8 -*-
"""V4.193 · Impact 双报表字段与推广归因专项测试。

全部使用隔离 SQLite 和模拟上游响应；不触达真实 API，不写入任何真实凭据。
"""
import asyncio
import os
import sys
import tempfile
import unittest
from datetime import datetime
from unittest import mock

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import advertiser_api  # noqa: E402
import advertiser_impact_agency as impact  # noqa: E402
import advertiser_ingest  # noqa: E402
import advertiser_reports  # noqa: E402
from database import Base  # noqa: E402
from migrations import (  # noqa: E402
    IMPACT_AGENCY_TEMPLATE_ID, IMPACT_DUAL_REPORT_FIELD_MAP_SEED,
    _migrate_v4193_1,
)
from models import ApiConnection, ApiFactExt, ApiFactItem, ApiUnifiedFact  # noqa: E402

ORDER_ROWS = [{
    "Action_Date": "2026-12-02T08:49:06+08:00",
    "Action_Id": "58348.6909.2389429",
    "Campaign": "INMO INTERNATIONAL TECHNOLOGY LIMITED",
    "Event_Type": "Online Sale",
    "Status": "Pending",
    "Sale_Amount": "725.99",
    "Payout": "58.6700",
    "VAT": "0.0000",
    "Promo_Code": "",
    "SubId1": "20008936",
    "SubId2": "",
    "SubId3": "",
    "SharedId": "shared-abc",
    "Oid": "",
    "Notes": "",
}]
SKU_ROWS = [
    {
        "ActionId": "58348.6909.2389429", "SKU": "GO3002",
        "ItemName": "Prescription Lenses for INMO GO3",
        "Category": "Prescription Lenses for INMO GO3", "Quantity": "1",
        "SaleAmount": "711.17", "Earnings": "56.8900",
        "PayableStatus": "Pending", "PromoCode": "",
    },
    {
        "ActionId": "58348.6909.2389429", "SKU": "SEEL-WFP",
        "ItemName": "Worry-Free Purchase", "Category": "Worry-Free Purchase",
        "Quantity": "1", "SaleAmount": "14.82", "Earnings": "1.7800",
        "PayableStatus": "Pending", "PromoCode": "",
    },
]


class _Resp:
    def __init__(self, status, payload=None, text=""):
        self.status_code = status
        self._payload = payload
        self.text = text or str(payload or "")

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class _FakeClient:
    instances = []

    def __init__(self, *args, **kwargs):
        self.auth = kwargs.get("auth")
        self.calls = []
        _FakeClient.instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url, **kwargs):
        self.calls.append(url)
        if "ReportExport/mp_action_listing_sku" in url:
            return _Resp(403, {"status": 403})
        if "ReportExport/mp_action_sku_listing" in url:
            return _Resp(403, {"status": 403})
        if "/Reports/mp_action_listing_sku" in url:
            return _Resp(200, {"@total": "1", "@numpages": "1", "Records": ORDER_ROWS})
        if "/Reports/mp_action_sku_listing" in url:
            return _Resp(200, {"@total": "2", "@numpages": "1", "Records": SKU_ROWS})
        return _Resp(404, {"error": "no route"})


class TestImpactDualReport(unittest.TestCase):
    def test_template_declares_both_reports(self):
        tpl = advertiser_api.template_by_code(IMPACT_AGENCY_TEMPLATE_ID)
        self.assertEqual(tpl["protocol"]["api_scope"], "partner_api_reference")
        self.assertEqual(tpl["protocol"]["account_path"], "Mediapartners")
        self.assertEqual(tpl["protocol"]["report_id"], "mp_action_listing_sku")
        self.assertEqual(tpl["protocol"]["sku_report_id"], "mp_action_sku_listing")
        self.assertEqual(tpl["protocol"]["join_key"], "ActionId")

    def test_merge_produces_one_action_with_items_and_evidence(self):
        records, stats = impact._merge_reports(ORDER_ROWS, SKU_ROWS)
        self.assertEqual(len(records), 1)
        self.assertEqual(stats["order_count"], 1)
        self.assertEqual(stats["matched_sku_rows"], 2)
        self.assertEqual(stats["unmatched_sku_rows"], 0)
        self.assertEqual(stats["covered_actions"], 1)
        self.assertEqual(stats["product_coverage"], 1.0)
        row = records[0]
        self.assertEqual(row["action_id"], "58348.6909.2389429")
        self.assertEqual(row["OID"], "58348.6909.2389429")
        self.assertEqual(row["event_at_utc"], "2026-12-02T00:49:06")
        self.assertEqual(row["order_completion_time"], "2026-12-02T08:49:06+08:00")
        self.assertIn("INMO", row["promotion_evidence"])
        self.assertIn("20008936", row["promotion_evidence"])
        self.assertEqual(row["item_sale_amount"], "725.99")
        self.assertEqual(row["item_commission"], "58.6700")
        self.assertEqual(row["product_names"],
                         "Prescription Lenses for INMO GO3；Worry-Free Purchase")

    def test_fetch_window_merges_realistic_report_shape(self):
        _FakeClient.instances.clear()
        with mock.patch.object(impact.httpx, "AsyncClient", side_effect=_FakeClient):
            out = asyncio.run(impact.fetch_window(
                template_code=IMPACT_AGENCY_TEMPLATE_ID, endpoint="",
                token="basic:SID123|TOKEN456",
                since_event_date="2026-12-01T16:00:00Z",
                before_event_date="2026-12-08T16:00:00Z", full_records=True))
        self.assertTrue(out["ok"], out.get("error"))
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["merge_stats"]["matched_sku_rows"], 2)
        self.assertEqual(out["sku_report_id"], "mp_action_sku_listing")
        self.assertEqual(len(out["all_records"][0]["items"]), 2)
        self.assertIn("商品级报表", out["hint"])
        self.assertNotIn("TOKEN456", str(out))

    def test_mapping_and_ingest_product_columns(self):
        targets = {row[1] for row in IMPACT_DUAL_REPORT_FIELD_MAP_SEED}
        for required in ("item.item_name", "item.sku", "item.quantity",
                         "item.unit_price_usd", "item.commission_usd",
                         "fact.event_at_utc", "ext.product_names",
                         "ext.promotion_evidence"):
            self.assertIn(required, targets)
        records, _ = impact._merge_reports(ORDER_ROWS, SKU_ROWS)

        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp.close()
        try:
            engine = create_engine("sqlite:///" + tmp.name)
            Base.metadata.create_all(engine)
            with engine.begin() as conn:
                note = _migrate_v4193_1(conn)
            self.assertIn("双报表", note)
            session = sessionmaker(bind=engine)()
            try:
                conn_row = ApiConnection(
                    name="Impact 双报表", template_code=IMPACT_AGENCY_TEMPLATE_ID,
                    token_enc="", status="draft", created_at=datetime.utcnow(),
                    updated_at=datetime.utcnow(), config_updated_at=datetime.utcnow())
                session.add(conn_row)
                session.commit()
                session.refresh(conn_row)
                unknown = set()
                for record in records:
                    unknown |= set(advertiser_ingest.check_coverage(
                        record, session, IMPACT_AGENCY_TEMPLATE_ID))
                self.assertEqual(unknown, set())
                stats = advertiser_ingest.ingest_records(
                    session, records=records, connection_id=conn_row.id,
                    template_id=IMPACT_AGENCY_TEMPLATE_ID)
                self.assertEqual(stats["inserted"], 1)
                self.assertEqual(stats["warnings"], [])
                fact = session.query(ApiUnifiedFact).first()
                self.assertEqual(fact.order_id, "58348.6909.2389429")
                self.assertEqual(fact.event_at_utc.isoformat(), "2026-12-02T00:49:06")
                items = session.query(ApiFactItem).filter_by(fact_id=fact.id).all()
                self.assertEqual(len(items), 2)
                self.assertTrue(any("Prescription Lenses" in (i.item_name or "")
                                    for i in items))
                ext = session.query(ApiFactExt).filter_by(fact_id=fact.id).first()
                self.assertEqual(ext.data_json["product_names"],
                                 "Prescription Lenses for INMO GO3；Worry-Free Purchase")
                cols = advertiser_reports._display_columns([])
                keys = {c["column_key"] for c in cols}
                self.assertIn("product_names", keys)
                self.assertIn("order_completion_time", keys)
                summaries = advertiser_reports._product_summaries(session, [fact.id])
                self.assertEqual(summaries[fact.id]["sku_summary"],
                                 "GO3002、SEEL-WFP")
            finally:
                session.close()
                engine.dispose()
        finally:
            os.remove(tmp.name)


if __name__ == "__main__":
    unittest.main()
