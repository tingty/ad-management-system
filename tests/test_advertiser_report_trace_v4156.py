# -*- coding: utf-8 -*-
"""V4.156 · 广告主报表新增「广告主（连接名）」「模板」溯源列专项测试。

覆盖：
1. api_field_label 两列可见、中文名正确、位置紧跟「广告主名称」；
2. ingest_records 落库时写入 connection_name / template_name（按连接与模板反查）；
3. 报表 details / export_rows 含两列且值正确；
4. 历史数据回填迁移：老事实行两列从 connection_id / template_id 补齐；
5. 静态守约：前端仍零硬编码字段名，报表层只读事实表列。
全部使用全新隔离 SQLite + 种子数据，不触达真实 API。
"""
import os
import sys
import tempfile
import unittest

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import advertiser_api  # noqa: E402
import advertiser_ingest  # noqa: E402
import advertiser_reports  # noqa: E402
import migrations  # noqa: E402
from database import Base  # noqa: E402
from models import (ApiConnection, ApiFieldMap, ApiUnifiedFact,  # noqa: E402
                    ApiSourceRecord, ApiFactExt, ApiFactItem)

PS = "partnerstack"
CJ = "cj_publisher_commissions"


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _ps_reward(key="rwrd_v4156_1"):
    return {
        "key": key, "amount": 1250, "currency": "usd", "reward_status": "approved",
        "created_at": 1793491200000, "updated_at": 1793491200000,
        "company": {"key": "c1", "name": "Acme Corp"},
        "customer": {"key": "cu1", "name": "John"},
        "source": {"key": "txn_v4156_1", "type": "transaction"},
        "transaction": {"amount_usd": 25000, "amount": 25000, "currency": "usd"},
    }


class TraceBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mktemp(suffix=".db")
        self.engine = create_engine(
            f"sqlite:///{self.tmp}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        with self.engine.begin() as conn:
            conn.execute(text(migrations.ORDER_VIEW_SQL))
            migrations._seed_field_labels(conn)
        self.Session = sessionmaker(bind=self.engine)
        self.db = self.Session()
        for seed in (migrations.CJ_FIELD_MAP_SEED, migrations.PARTNERSTACK_FIELD_MAP_SEED):
            for source, target, transform, note in seed:
                tpl = CJ if seed is migrations.CJ_FIELD_MAP_SEED else PS
                if not self.db.query(ApiFieldMap).filter_by(
                        template_id=tpl, source_path=source, target_field=target).first():
                    self.db.add(ApiFieldMap(template_id=tpl, source_path=source,
                                            target_field=target, transform=transform,
                                            version=1, enabled=True, note=note))
        self.conn = ApiConnection(
            owner_id=1, name="PartnerStack 主账号", template_code=PS, cid="",
            endpoint="https://api.partnerstack.com/api",
            token_enc=advertiser_api.encrypt_token("k"), token_mask="k", status="active")
        self.db.add(self.conn)
        self.db.commit()
        self.db.refresh(self.conn)

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        try:
            os.remove(self.tmp)
        except OSError:
            pass


class TestLabelColumns(TraceBase):
    def test_two_trace_columns_visible_and_ordered(self):
        labels = advertiser_reports.field_labels(self.db, "fact")
        keys = [c["column_key"] for c in labels["columns"]]
        self.assertIn("connection_name", keys)
        self.assertIn("template_name", keys)
        by_key = {c["column_key"]: c for c in labels["all"]}
        self.assertEqual(by_key["connection_name"]["label"], "广告主")
        self.assertEqual(by_key["template_name"]["label"], "模板")
        self.assertTrue(by_key["connection_name"]["visible"])
        self.assertTrue(by_key["template_name"]["visible"])
        # 位置紧跟 advertiser_name
        self.assertEqual(keys.index("connection_name"), keys.index("advertiser_name") + 1)
        self.assertEqual(keys.index("template_name"), keys.index("advertiser_name") + 2)


class TestIngestAndReport(TraceBase):
    def test_ingest_fills_trace_columns(self):
        stats = advertiser_ingest.ingest_records(
            self.db, records=[_ps_reward()], connection_id=self.conn.id, template_id=PS)
        self.assertEqual(stats["inserted"], 1)
        fact = self.db.query(ApiUnifiedFact).filter_by(template_id=PS).first()
        self.assertEqual(fact.connection_name, "PartnerStack 主账号")
        self.assertEqual(fact.template_name, "PartnerStack")

    def test_details_and_export_show_trace_columns(self):
        advertiser_ingest.ingest_records(
            self.db, records=[_ps_reward()], connection_id=self.conn.id, template_id=PS)
        detail = advertiser_reports.details(self.db, 1, connection_id=self.conn.id, page=1)
        self.assertIn("connection_name", [c["column_key"] for c in detail["columns"]])
        row = detail["rows"][0]
        self.assertEqual(row["connection_name"], "PartnerStack 主账号")
        self.assertEqual(row["template_name"], "PartnerStack")
        exported = advertiser_reports.export_rows(self.db, 1, connection_id=self.conn.id)
        self.assertIn("广告主", exported["header"])
        self.assertIn("模板", exported["header"])
        idx = exported["header"].index("广告主")
        self.assertEqual(exported["rows"][0][idx], "PartnerStack 主账号")

    def test_connection_rename_reflected_on_next_ingest(self):
        """连接改名后新落库行用新名；旧行保留快照（溯源语义）。"""
        advertiser_ingest.ingest_records(
            self.db, records=[_ps_reward("r1")], connection_id=self.conn.id, template_id=PS)
        self.conn.name = "PartnerStack 改名后"
        self.db.commit()
        advertiser_ingest.ingest_records(
            self.db, records=[_ps_reward("r2")], connection_id=self.conn.id, template_id=PS)
        r1 = self.db.query(ApiUnifiedFact).filter_by(external_id="r1").first()
        r2 = self.db.query(ApiUnifiedFact).filter_by(external_id="r2").first()
        self.assertEqual(r1.connection_name, "PartnerStack 主账号")
        self.assertEqual(r2.connection_name, "PartnerStack 改名后")


class TestHistoricalBackfill(unittest.TestCase):
    def test_migration_backfills_legacy_facts(self):
        """老库事实行两列为空时，V4.156.1 迁移按 connection_id/template_id 回填。"""
        tmp = tempfile.mktemp(suffix=".db")
        engine = create_engine(f"sqlite:///{tmp}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
        Session = sessionmaker(bind=engine)
        db = Session()
        try:
            with engine.begin() as conn:
                conn.execute(text(migrations.ORDER_VIEW_SQL))
                migrations._seed_field_labels(conn)
            conn_row = ApiConnection(
                owner_id=1, name="老连接", template_code=PS, cid="", endpoint="",
                token_enc="x", token_mask="x", status="active")
            db.add(conn_row)
            db.commit()
            db.refresh(conn_row)
            # 模拟老事实行：两列为空
            fact = ApiUnifiedFact(
                template_id=PS, connection_id=conn_row.id, external_id="legacy_1",
                order_id="O-legacy", commission_amount_usd=12.5)
            db.add(fact)
            db.commit()
            # 只跑 V4.156.1 迁移
            with engine.begin() as conn:
                migrations._migrate_v4156_1(conn)
            db.expire_all()
            got = db.query(ApiUnifiedFact).filter_by(external_id="legacy_1").first()
            self.assertEqual(got.connection_name, "老连接")
            self.assertEqual(got.template_name, "PartnerStack")
        finally:
            db.close()
            engine.dispose()
            try:
                os.remove(tmp)
            except OSError:
                pass


class TestStaticContract(unittest.TestCase):
    def test_no_hardcoded_template_name_in_frontend(self):
        page = _read("frontend/src/pages/AdvertiserReports.tsx")
        for tpl in ("PartnerStack", "Rakuten", "CJ Publisher"):
            self.assertNotIn(tpl, page)

    def test_report_reads_fact_columns(self):
        src = _read("backend/advertiser_reports.py")
        self.assertIn("_DETAIL_TECH_COLUMNS", src)
        # 两列由 api_field_label 可见配置驱动，不在查询层硬编码业务语义
        self.assertNotIn("connection_name =", src)


if __name__ == "__main__":
    unittest.main()
