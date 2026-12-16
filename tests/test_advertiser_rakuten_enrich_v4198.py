# -*- coding: utf-8 -*-
"""V4.198 · Rakuten Advertising 字段补齐专项测试。

覆盖三处断点修复：
  ① 广告主名称：协议声明补查 + 持久缓存 + 失败降级保留 MID；
  ② 产品名称：映射键名 product_names（报表商品摘要可读）；
  ③ 商品子表：flat_item 组装 items[] 让 item.* 映射生效。
不触达真实上游、不写任何凭据；补查用 mock httpx。
"""
import asyncio
import json
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import _bootstrap  # noqa: F401,E402
import advertiser_api  # noqa: E402
import advertiser_enrich  # noqa: E402
import advertiser_reports  # noqa: E402
import advertiser_ingest  # noqa: E402
import migrations  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
import models  # noqa: E402
from models import ApiAdvertiserName, ApiUnifiedFact, ApiFactItem, ApiFactExt  # noqa: E402

RAKUTEN = "rakuten_advertising"


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class _FakeResp:
    def __init__(self, payload, status=200):
        self.status_code = status
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


class _FakeClient:
    """按 URL 里的 mid 返回广告主名称；mid=999 返回 403 模拟失败。"""
    calls = []

    def __init__(self, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, headers=None):
        _FakeClient.calls.append((url, headers))
        mid = url.rstrip("/").split("/")[-1]
        if mid == "999":
            return _FakeResp({"error": "forbidden"}, status=403)
        return _FakeResp({"advertiser": {"id": int(mid) if mid.isdigit() else mid,
                                         "name": f"Advertiser {mid}"}})


class TestProtocolDeclaration(unittest.TestCase):
    def test_rakuten_declares_enrich_and_flat_item(self):
        tpl = advertiser_api.template_by_code(RAKUTEN)
        proto = tpl["protocol"]
        cfg = proto.get("enrich_advertiser") or {}
        self.assertEqual(cfg.get("id_field"), "advertiser_id")
        self.assertEqual(cfg.get("name_field"), "advertiser_name")
        self.assertEqual(cfg.get("name_path"), "advertiser.name")
        self.assertIn("v2/advertisers/{mid}", cfg.get("endpoint_path", ""))
        self.assertTrue(proto.get("flat_item"))

    def test_other_templates_do_not_declare_enrich(self):
        for code in ("cj_publisher_commissions", "awin_publisher_transactions",
                     "partnerstack", "impact_agency"):
            tpl = advertiser_api.template_by_code(code)
            self.assertFalse((tpl.get("protocol") or {}).get("enrich_advertiser"), code)
            self.assertFalse((tpl.get("protocol") or {}).get("flat_item"), code)


class TestFlatItemAssembly(unittest.TestCase):
    def test_flat_record_becomes_items(self):
        rec = {"sku_number": "TI0000990", "product_name": "Worry-Free Purchase",
               "quantity": 2, "sale_amount": 7.15, "commissions": 0.35,
               "etransaction_id": "abc"}
        out = asyncio.run(advertiser_enrich.enrich_records(
            [dict(rec)], template_code=RAKUTEN, effective_token="", endpoint="",
            credential_headers=None, trace=None, db=None, timeout_sec=1))
        enriched = out["enriched"][0]
        self.assertEqual(len(enriched["items"]), 1)
        item = enriched["items"][0]
        # 保留原始 key，供 items[].sku_number / items[].product_name 等映射读取
        self.assertEqual(item["sku_number"], "TI0000990")
        self.assertEqual(item["product_name"], "Worry-Free Purchase")
        self.assertEqual(item["quantity"], 2)
        self.assertEqual(out["stats"]["items_assembled"], 1)

    def test_existing_items_not_overwritten(self):
        rec = {"items": [{"sku": "original"}], "sku_number": "flat"}
        out = asyncio.run(advertiser_enrich.enrich_records(
            [dict(rec)], template_code=RAKUTEN, effective_token="", endpoint="",
            credential_headers=None, trace=None, db=None, timeout_sec=1))
        self.assertEqual(out["enriched"][0]["items"][0]["sku"], "original")
        self.assertEqual(out["stats"]["items_assembled"], 0)


class TestAdvertiserEnrich(unittest.TestCase):
    def setUp(self):
        _FakeClient.calls = []
        self.engine = create_engine("sqlite:///:memory:")
        models.Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine)()
        self.db.query(ApiAdvertiserName).delete()
        self.db.commit()

    def tearDown(self):
        self.db.query(ApiAdvertiserName).delete()
        self.db.commit()
        self.db.close()

    def _records(self):
        return [
            {"advertiser_id": "53552", "etransaction_id": "t1", "sku_number": "s1"},
            {"advertiser_id": "53552", "etransaction_id": "t2", "sku_number": "s2"},
            {"advertiser_id": "999", "etransaction_id": "t3", "sku_number": "s3"},
        ]

    def test_fetch_name_cache_and_failure_fallback(self):
        from advertiser_trace import CallTrace
        trace = CallTrace(["secret-token"])
        with mock.patch("httpx.AsyncClient", _FakeClient):
            out = asyncio.run(advertiser_enrich.enrich_records(
                self._records(), template_code=RAKUTEN,
                effective_token="secret-token",
                endpoint="https://api.linksynergy.com",
                credential_headers={"x-rm-preferred-sid": "4752032"},
                trace=trace, db=self.db, timeout_sec=1))
        enriched = out["enriched"]
        # 成功补查的 MID 写真实名称
        self.assertEqual(enriched[0]["advertiser_name"], "Advertiser 53552")
        self.assertEqual(enriched[1]["advertiser_name"], "Advertiser 53552")
        # V4.200：失败(403)名称留空，不再写 MID（ID 仍在 advertiser_id 字段独立落列）
        self.assertEqual(enriched[2]["advertiser_name"], "")
        self.assertEqual(enriched[2]["advertiser_id"], "999")
        self.assertEqual(out["stats"]["advertiser_fetched"], 1)
        self.assertEqual(out["stats"]["advertiser_failed"], 1)
        # 缓存表只落成功项
        cached = {r.mid: r.name for r in self.db.query(ApiAdvertiserName).all()}
        self.assertEqual(cached, {"53552": "Advertiser 53552"})
        # trace 记录补查链路且不泄露 token
        call_js = json.dumps(trace.to_list(), ensure_ascii=False)
        self.assertIn("广告主名称补查", call_js)
        self.assertNotIn("secret-token", call_js)
        h = _FakeClient.calls[0][1]
        self.assertEqual(h["Authorization"], "Bearer secret-token")
        self.assertEqual(h["x-rm-preferred-sid"], "4752032")

    def test_cache_hit_skips_http(self):
        self.db.add(ApiAdvertiserName(template_id=RAKUTEN, mid="53552",
                                      name="Cached Name", source="api"))
        self.db.commit()
        with mock.patch("httpx.AsyncClient", _FakeClient):
            out = asyncio.run(advertiser_enrich.enrich_records(
                [{"advertiser_id": "53552", "etransaction_id": "t1"}],
                template_code=RAKUTEN, effective_token="x",
                endpoint="https://api.linksynergy.com", credential_headers=None,
                trace=None, db=self.db, timeout_sec=1))
        self.assertEqual(out["enriched"][0]["advertiser_name"], "Cached Name")
        self.assertEqual(out["stats"]["advertiser_cached"], 1)
        self.assertEqual(out["stats"]["advertiser_fetched"], 0)
        self.assertEqual(len(_FakeClient.calls), 0)


class TestMappingAndReport(unittest.TestCase):
    def test_seed_uses_visible_product_key_and_advertiser_name(self):
        src = _read("backend/migrations.py")
        self.assertIn('("product_name",              "ext.product_names"', src)
        self.assertIn('("advertiser_name",           "fact.advertiser_name"', src)
        self.assertIn('("items[].product_name",      "item.item_name"', src)

    def test_migration_removes_stale_mapping(self):
        src = _read("backend/migrations.py")
        self.assertIn('("V4.198.1", "advertiser_rakuten_enrich", _migrate_v4198_1)', src)
        self.assertIn('("advertiser_id", "fact.advertiser_name")', src)

    def test_report_reads_product_names_key(self):
        self.assertIn("product_names", advertiser_reports.PRODUCT_SUMMARY_KEYS)
        cols = {c["column_key"]: c["label"] for c in advertiser_reports.PRODUCT_SUMMARY_COLUMNS}
        self.assertEqual(cols.get("product_names"), "产品名称")


class TestEndToEndIngest(unittest.TestCase):
    """enrich 后的 record 经 ingest 落库：广告主名称 + 商品子表 + 产品摘要都可见。"""

    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        models.Base.metadata.create_all(self.engine)
        # 用内存库跑字段映射 seed（ensure_schema 会建视图/种子，这里只需 field_map）
        import os
        old = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = "sqlite:///:memory:"
        self.db = sessionmaker(bind=self.engine)()
        # 直接写入 Rakuten seed 映射（避免依赖全局 engine 的迁移）
        from migrations import RAKUTEN_FIELD_MAP_SEED
        for source, target, transform, note in RAKUTEN_FIELD_MAP_SEED:
            self.db.execute(text(
                "INSERT INTO api_field_map(template_id,source_path,target_field,transform,version,enabled,note) "
                "VALUES(:t,:s,:g,:r,1,1,:n)"),
                {"t": RAKUTEN, "s": source, "g": target, "r": transform, "n": note})
        self.db.commit()
        if old is not None:
            os.environ["DATABASE_URL"] = old

    def test_enriched_record_lands_name_item_and_product(self):
        rec = {
            "etransaction_id": "E2E-001", "order_id": "ORD-1", "advertiser_id": "53552",
            "advertiser_name": "Worry-Free Store",  # 补查层写入
            "sku_number": "TI0000990", "product_name": "Worry-Free Purchase",
            "quantity": 2, "sale_amount": 7.15, "commissions": 0.35,
            "currency": "USD", "transaction_type": "realtime", "is_event": "N",
            "transaction_date": "Tue Nov 24 2026 20:33:08 GMT+0000 (UTC)",
            "process_date": "Thu Nov 26 2026 07:02:32 GMT+0000 (UTC)",
        }
        # 模拟 test_connection 里 enrich 已完成 flat_item 组装
        rec["items"] = advertiser_enrich._flat_items(rec)
        stats = advertiser_ingest.ingest_records(
            self.db, records=[rec], template_id=RAKUTEN, connection_id=None)
        self.assertEqual(stats["inserted"], 1)
        fact = self.db.query(ApiUnifiedFact).filter_by(external_id="E2E-001").first()
        self.assertIsNotNone(fact)
        self.assertEqual(fact.advertiser_name, "Worry-Free Store")
        # V4.200：广告主ID 独立落列，与名称拆开
        self.assertEqual(fact.advertiser_id, "53552")
        items = self.db.query(ApiFactItem).filter_by(fact_id=fact.id).all()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].sku, "TI0000990")
        self.assertEqual(items[0].item_name, "Worry-Free Purchase")
        ext = self.db.query(ApiFactExt).filter_by(fact_id=fact.id).first()
        self.assertIsNotNone(ext)
        ext_data = json.loads(ext.data_json) if isinstance(ext.data_json, str) else ext.data_json
        self.assertEqual(ext_data.get("product_names"), "Worry-Free Purchase")


class TestFrontendContract(unittest.TestCase):
    def test_api_test_out_exposes_enrich_stats(self):
        src = _read("backend/schemas.py")
        self.assertIn("enrich_stats: dict = {}", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
