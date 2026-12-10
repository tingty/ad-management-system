# -*- coding: utf-8 -*-
"""V4.197 · 币种合并与金额符号专项测试。

覆盖：
1. commission_currency_code 物理列与展示标签已移除；
2. 报表币种列显示 ISO 简称，金额数字后使用真实符号（USD=💲）；
3. ingest 只写单一 currency_code，极少数不同佣金币种归档到 api_fact_ext；
4. V4.197.1 迁移能归档历史差异并安全删列；
5. 前端契约不再引用双币种列。
"""
import json
import os
import sys
import tempfile
import unittest

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import advertiser_ingest  # noqa: E402
import advertiser_reports  # noqa: E402
import migrations  # noqa: E402
from database import Base  # noqa: E402
from models import ApiFactExt, ApiFieldMap, ApiUnifiedFact  # noqa: E402


def _read(rel: str) -> str:
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class TestSchemaAndFormat(unittest.TestCase):
    def test_commission_currency_column_removed(self):
        cols = {c.name for c in ApiUnifiedFact.__table__.columns}
        self.assertIn("currency_code", cols)
        self.assertIn("currency_source", cols)
        self.assertNotIn("commission_currency_code", cols)

    def test_seed_and_migration_registry(self):
        keys = [row[0] for row in migrations.FIELD_LABEL_SEED]
        self.assertIn("currency_code", keys)
        self.assertNotIn("commission_currency_code", keys)
        versions = [v for v, _, _ in migrations.MIGRATIONS]
        self.assertIn("V4.197.1", versions)

    def test_currency_code_and_symbol(self):
        self.assertEqual(advertiser_reports.currency_code(" usd "), "USD")
        self.assertEqual(advertiser_reports.currency_symbol("USD"), "💲")
        self.assertEqual(advertiser_reports.currency_symbol("EUR"), "€")
        self.assertEqual(advertiser_reports.currency_symbol("XYZ"), "XYZ")
        self.assertEqual(advertiser_reports._csv_value(
            "USD", {"format": "currency"}), "USD")
        self.assertEqual(advertiser_reports._csv_value(
            "12.30", {"format": "decimal2"}, "USD"), "12.30 💲")


class TestIngestMerge(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mktemp(suffix=".db")
        self.engine = create_engine(
            f"sqlite:///{self.tmp}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.db = self.Session()
        for seed in (migrations.CJ_FIELD_MAP_SEED, migrations.AWIN_FIELD_MAP_SEED):
            for source, target, transform, note in seed:
                self.db.add(ApiFieldMap(
                    template_id=(migrations.CJ_TEMPLATE_ID if seed is migrations.CJ_FIELD_MAP_SEED
                                 else migrations.AWIN_TEMPLATE_ID),
                    source_path=source, target_field=target, transform=transform,
                    version=1, enabled=True, note=note))
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        try:
            os.remove(self.tmp)
        except OSError:
            pass

    def test_single_currency_written(self):
        record = {
            "commissionId": "C-MERGE-1", "orderId": "O-MERGE-1",
            "eventDate": "2026-12-01T10:00:00Z", "saleAmountUsd": "10.00",
            "pubCommissionAmountUsd": "1.00", "actionStatus": "new",
        }
        stats = advertiser_ingest.ingest_records(
            self.db, records=[record], connection_id=1,
            template_id=migrations.CJ_TEMPLATE_ID)
        self.assertEqual(stats["inserted"], 1)
        fact = self.db.query(ApiUnifiedFact).first()
        self.assertEqual(fact.currency_code, "USD")
        self.assertFalse(hasattr(fact, "commission_currency_code"))

    def test_different_commission_currency_archived(self):
        record = {
            "id": "AWIN-MERGE-1", "orderRef": "O-AWIN-MERGE", "campaign": "Brand",
            "transactionDate": "2026-12-01T10:00:00Z", "commissionStatus": "approved",
            "saleAmount": {"amount": "10.00", "currency": "EUR"},
            "commissionAmount": {"amount": "1.00", "currency": "GBP"},
        }
        stats = advertiser_ingest.ingest_records(
            self.db, records=[record], connection_id=1,
            template_id=migrations.AWIN_TEMPLATE_ID)
        self.assertEqual(stats["inserted"], 1)
        fact = self.db.query(ApiUnifiedFact).first()
        ext = self.db.query(ApiFactExt).first()
        self.assertEqual(fact.currency_code, "EUR")
        self.assertIsNotNone(ext)
        self.assertEqual(ext.data_json["commission_currency_code"], "GBP")


class TestLegacyMigration(unittest.TestCase):
    def test_migration_archives_and_drops_column(self):
        tmp = tempfile.mktemp(suffix=".db")
        engine = create_engine(f"sqlite:///{tmp}", connect_args={"check_same_thread": False})
        try:
            Base.metadata.create_all(engine)
            with engine.begin() as conn:
                conn.execute(text(
                    "ALTER TABLE api_unified_fact ADD COLUMN commission_currency_code VARCHAR(8)"))
                conn.execute(text("""INSERT INTO api_unified_fact
                    (id, template_id, external_id, currency_code, commission_currency_code,
                     currency_source, sale_amount_usd, commission_amount_usd)
                    VALUES (1, 'tpl', 'ext-1', 'EUR', 'GBP', 'path:currency', 10, 1)"""))
                conn.execute(text("""INSERT INTO api_unified_fact
                    (id, template_id, external_id, currency_code, commission_currency_code,
                     currency_source, sale_amount_usd, commission_amount_usd)
                    VALUES (2, 'tpl', 'ext-2', 'USD', 'USD', 'const:USD', 5, 0.5)"""))
                conn.execute(text("""INSERT INTO api_fact_ext(fact_id, template_id, data_json)
                    VALUES (1, 'tpl', :data)"""), {"data": json.dumps({"keep": "yes"})})
                conn.execute(text("""INSERT INTO api_field_label
                    (scope, column_key, label, format, sort_no, visible)
                    VALUES ('fact', 'commission_currency_code', '佣金币种', 'currency', 9, 1)"""))
                note = migrations._migrate_v4197_1(conn)
                self.assertIn("归档不同佣金币种 1 行", note)

            cols = {c["name"] for c in inspect(engine).get_columns("api_unified_fact")}
            self.assertNotIn("commission_currency_code", cols)

            with engine.connect() as conn:
                ext = conn.execute(text(
                    "SELECT data_json FROM api_fact_ext WHERE fact_id=1")).scalar()
                label = conn.execute(text("""SELECT COUNT(*) FROM api_field_label
                    WHERE column_key='commission_currency_code'""")).scalar()
                currencies = conn.execute(text(
                    "SELECT currency_code FROM api_unified_fact ORDER BY id")).scalars().all()
            data = json.loads(ext) if isinstance(ext, str) else ext
            self.assertEqual(data["keep"], "yes")
            self.assertEqual(data["commission_currency_code"], "GBP")
            self.assertEqual(label, 0)
            self.assertEqual(currencies, ["EUR", "USD"])
        finally:
            engine.dispose()
            try:
                os.remove(tmp)
            except OSError:
                pass


class TestFrontendContract(unittest.TestCase):
    def test_reports_use_single_currency_column_and_symbol(self):
        src = _read("frontend/src/pages/AdvertiserReports.tsx")
        self.assertNotIn("commission_currency_code", src)
        self.assertIn("USD: '💲'", src)
        self.assertIn("if (fmt === 'currency') return currencyCode(v)", src)
        self.assertIn("cell(row[c.column_key], c, row.currency_code)", src)
        self.assertIn("cell(fact[c.column_key], c, fact.currency_code)", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
