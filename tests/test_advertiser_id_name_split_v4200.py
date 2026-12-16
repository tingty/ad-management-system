# -*- coding: utf-8 -*-
"""V4.200 · 广告主ID 与 广告主名称拆成两个独立字段专项测试。

覆盖：
1. schema：advertiser_id 独立列 + 展示名种子「广告主ID」，仍不计入 20 业务字段；
2. 字段映射：CJ / Awin / PartnerStack / Rakuten 均把上游 ID 映射到 fact.advertiser_id；
3. 迁移 V4.200.1：从 api_fact_ext.data_json 回填历史 advertiser_id；
4. 补查层：失败时 advertiser_name 留空、不再写 MID；MID 仍在 advertiser_id；
5. 报表：汇总维度含 advertiser_id 且可多选过滤，关键词可按 ID 命中；
6. 补全模块：preview 识别「有ID无名称」，run 用解析结果回写名称（凭据不落库/不回显）。
"""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from unittest import mock

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import advertiser_enrich  # noqa: E402
import advertiser_reports  # noqa: E402
import migrations  # noqa: E402
from database import Base  # noqa: E402
from models import (ApiAdvertiserName, ApiConnection, ApiFactExt,  # noqa: E402
                    ApiFieldLabel, ApiUnifiedFact)


def _read(rel: str) -> str:
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class _DB(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mktemp(suffix=".db")
        self.engine = create_engine(
            f"sqlite:///{self.tmp}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.db = self.Session()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        if os.path.exists(self.tmp):
            os.unlink(self.tmp)


class TestSchemaAndMapping(unittest.TestCase):
    def test_model_has_independent_advertiser_id_column(self):
        # 直接审模型定义，避免依赖全局 engine
        src = _read("backend/models.py")
        self.assertIn("advertiser_id = Column(String(128)", src)
        self.assertIn("advertiser_name = Column(String(255)", src)
        # 展示名种子
        mg = _read("backend/migrations.py")
        self.assertIn('("advertiser_id",          "广告主ID"', mg)

    def test_all_templates_map_id_to_fact_column(self):
        mg = _read("backend/migrations.py")
        for needle in (
            '("advertiserId",                    "fact.advertiser_id"',   # CJ
            '("advertiserId",              "fact.advertiser_id"',         # Awin
            '("company.key",               "fact.advertiser_id"',         # PartnerStack
            '("advertiser_id",             "fact.advertiser_id"',         # Rakuten
        ):
            self.assertIn(needle, mg)
        # 旧的「advertiser_id 写进名称列」映射已移除（seed 中不再有）
        self.assertNotIn('("advertiser_id",             "fact.advertiser_name"', mg)

    def test_migration_registered(self):
        mg = _read("backend/migrations.py")
        self.assertIn('("V4.200.1", "advertiser_id_name_split", _migrate_v4200_1)', mg)


class TestMigrationBackfill(_DB):
    def test_backfills_id_from_ext(self):
        # 三行：分别用 advertiser_id / company_key / company_id 存于 ext
        c = ApiConnection(id=1, owner_id=1, name="C", template_code="rakuten_advertising",
                          status="active")
        self.db.add(c)
        self.db.commit()
        f1 = ApiUnifiedFact(external_id="f1", connection_id=1, template_id="rakuten_advertising",
                            advertiser_name="N1")
        f2 = ApiUnifiedFact(external_id="f2", connection_id=1, template_id="rakuten_advertising",
                            advertiser_name="N2")
        f3 = ApiUnifiedFact(external_id="f3", connection_id=1, template_id="rakuten_advertising",
                            advertiser_name="N3")
        self.db.add_all([f1, f2, f3])
        self.db.commit()
        for fact, data in (
            (f1, {"advertiser_id": "MID-1"}),
            (f2, {"company_key": "cmp_2"}),
            (f3, {"company_id": 333}),
        ):
            # data_json 是 JSON 列，直接传 dict
            self.db.add(ApiFactExt(fact_id=fact.id, template_id="rakuten_advertising",
                                   data_json=data))
        self.db.commit()
        with self.engine.begin() as conn:
            note = migrations._migrate_v4200_1(conn)
        self.db.expire_all()
        self.assertEqual(self.db.query(ApiUnifiedFact).filter_by(external_id="f1").one().advertiser_id, "MID-1")
        self.assertEqual(self.db.query(ApiUnifiedFact).filter_by(external_id="f2").one().advertiser_id, "cmp_2")
        self.assertEqual(self.db.query(ApiUnifiedFact).filter_by(external_id="f3").one().advertiser_id, "333")
        self.assertIn("历史回填 3 行", note)


class TestEnrichSplit(_DB):
    def _records(self):
        return [
            {"advertiser_id": "53201", "etransaction_id": "t1"},
            {"advertiser_id": "999", "etransaction_id": "t2"},  # 补查失败
        ]

    def test_failure_leaves_name_empty_and_keeps_id(self):
        class _Resp:
            def __init__(self, code, body):
                self.status_code = code
                self._body = body
            def json(self):
                return self._body

        class _Client:
            calls = []
            def __init__(self, *a, **k):
                pass
            async def __aenter__(self):
                return self
            async def __aexit__(self, *a):
                return False
            async def get(self, url, headers=None):
                _Client.calls.append(url)
                if "53201" in url:
                    return _Resp(200, {"advertiser": {"name": "Real Store"}})
                return _Resp(403, {})

        with mock.patch("httpx.AsyncClient", _Client):
            out = asyncio.run(advertiser_enrich.enrich_records(
                self._records(), template_code="rakuten_advertising",
                effective_token="tok", endpoint="https://api.linksynergy.com",
                credential_headers=None, trace=None, db=self.db, timeout_sec=1))
        rows = {r["etransaction_id"]: r for r in out["enriched"]}
        self.assertEqual(rows["t1"]["advertiser_name"], "Real Store")
        self.assertEqual(rows["t1"]["advertiser_id"], "53201")
        # 失败：名称留空，ID 独立保留，绝不写 MID 到名称列
        self.assertEqual(rows["t2"]["advertiser_name"], "")
        self.assertEqual(rows["t2"]["advertiser_id"], "999")


class TestReportsSplit(_DB):
    def setUp(self):
        super().setUp()
        self.db.add_all([
            ApiConnection(id=1, owner_id=1, name="A", template_code="rakuten_advertising",
                          status="active"),
            ApiConnection(id=2, owner_id=2, name="B", template_code="rakuten_advertising",
                          status="active"),
        ])
        self.db.commit()
        self.db.add_all([
            self._fact("x1", 1, "MID-1", "Nike", "100", "10"),
            self._fact("x2", 1, "MID-2", "Nike", "50", "5"),
            self._fact("x3", 1, "MID-1", "Adidas", "20", "2"),
            self._fact("x4", 2, "MID-9", "Other", "999", "99"),  # owner 2 隔离
        ])
        # details() 行字段由 field_label 决定，seed advertiser_id 展示名列
        self.db.add(ApiFieldLabel(scope="fact", column_key="advertiser_id", label="广告主ID",
                                  format="text", sort_no=2, visible=True))
        self.db.commit()

    def _fact(self, cid, conn, aid, aname, sale, comm):
        return ApiUnifiedFact(
            external_id=cid, connection_id=conn, template_id="rakuten_advertising",
            advertiser_id=aid, advertiser_name=aname, order_id=cid,
            event_date=__import__("datetime").date(2026, 12, 1),
            sale_amount_usd=__import__("decimal").Decimal(sale),
            commission_amount_usd=__import__("decimal").Decimal(comm),
            currency_code="USD")

    def test_summary_has_id_dimension_and_multi_filter(self):
        self.assertIn("advertiser_id", advertiser_reports.SUMMARY_DIMENSIONS)
        opts = advertiser_reports.summary_options(self.db, 1)
        keys = [d["key"] for d in opts["dimensions"]]
        self.assertIn("advertiser_id", keys)
        self.assertIn("MID-1", opts["options"]["advertiser_id"])
        self.assertNotIn("MID-9", opts["options"]["advertiser_id"])  # 他人隔离
        # 多选按 ID 过滤：只选 MID-1 → 两组（Nike + Adidas）
        res = advertiser_reports.summary(
            self.db, 1, grain="day", multi={"advertiser_id": ["MID-1"]})
        self.assertEqual(res["total"], 2)
        self.assertTrue(all(r["advertiser_id"] == "MID-1" for r in res["rows"]))

    def test_keyword_matches_advertiser_id(self):
        d = advertiser_reports.details(self.db, 1, keyword="MID-2")
        self.assertEqual(d["total"], 1)
        self.assertEqual(d["rows"][0]["advertiser_id"], "MID-2")


class TestBackfillModule(_DB):
    def setUp(self):
        super().setUp()
        # 连接里放一个 mock token_enc（后续 resolve/decrypt 都被 mock）
        self.db.add(ApiConnection(id=1, owner_id=1, name="A",
                                  template_code="rakuten_advertising",
                                  token_enc="ENC", endpoint="https://api.linksynergy.com",
                                  status="active"))
        self.db.commit()
        self.db.add_all([
            self._fact("b1", "MID-1", None),          # 无名称 → 待补
            self._fact("b2", "MID-2", "MID-2"),       # 名称=MID（历史降级）→ 待补
            self._fact("b3", "MID-3", "Real Name"),   # 已有名称 → 不补
        ])
        self.db.commit()

    def _fact(self, cid, aid, aname):
        return ApiUnifiedFact(external_id=cid, connection_id=1,
                              template_id="rakuten_advertising",
                              advertiser_id=aid, advertiser_name=aname,
                              event_date=date(2026, 12, 1))

    def test_preview_finds_pending(self):
        import advertiser_backfill
        p = advertiser_backfill.preview(self.db, 1)
        self.assertEqual(p["pending"], 2)  # b1 + b2
        self.assertEqual(p["by_template"].get("rakuten_advertising"), 2)

    def test_run_resolves_and_writes_names(self):
        import advertiser_backfill
        with mock.patch("advertiser_api.decrypt_token", return_value="plain-token"), \
             mock.patch("advertiser_api.resolve_credential",
                        new=mock.AsyncMock(return_value=("tok", ["plain-token"], "", None))), \
             mock.patch("advertiser_enrich.resolve_names",
                        new=mock.AsyncMock(return_value=(
                            {"MID-1": "Name One", "MID-2": "Name Two"},
                            {"advertiser_cached": 0, "advertiser_fetched": 2,
                             "advertiser_failed": 0}))):
            stats = asyncio.run(advertiser_backfill.backfill_advertiser_names(self.db, 1))
        self.assertEqual(stats["resolved"], 2)
        self.assertEqual(stats["scanned"], 2)
        b1 = self.db.query(ApiUnifiedFact).filter_by(external_id="b1").one()
        b2 = self.db.query(ApiUnifiedFact).filter_by(external_id="b2").one()
        self.assertEqual(b1.advertiser_name, "Name One")
        self.assertEqual(b2.advertiser_name, "Name Two")
        # 已补完后再次预览应为 0
        self.assertEqual(advertiser_backfill.preview(self.db, 1)["pending"], 0)

    def test_no_token_returns_error_flag(self):
        import advertiser_backfill
        with mock.patch("advertiser_api.decrypt_token", return_value=""):
            stats = asyncio.run(advertiser_backfill.backfill_advertiser_names(self.db, 1))
        self.assertEqual(stats["no_credential"], 1)
        self.assertEqual(stats["resolved"], 0)


if __name__ == "__main__":
    unittest.main()
