# -*- coding: utf-8 -*-
"""V4.162 · 广告主报表精确时间口径专项（PartnerStack 毫秒 epoch）。

覆盖：
1. 北京月界两条反例：10-31 20:00Z 纳入 11 月、11-30 20:00Z 排除；
2. 11 月最后一毫秒纳入、12 月起始排除；
3. 查询 / 明细 / 导出 / 趋势 / KPI 同一口径，重跑不重复计佣；
4. 无精确时刻的 CJ/Awin/Rakuten 沿用 event_date 原口径；
5. 前端排他上界与后端字段链路静态契约。
"""
import os
import sys
import tempfile
import unittest
from datetime import date, datetime

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import advertiser_reports as reports  # noqa: E402
import migrations  # noqa: E402
from database import Base  # noqa: E402
from models import ApiConnection, ApiUnifiedFact  # noqa: E402

PS = "partnerstack"
CJ = migrations.CJ_TEMPLATE_ID

# 北京 2026-11-01 00:00 ~ 2026-12-01 00:00
DF = "2026-11-01T00:00:00+08:00"
DT = "2026-11-30T23:59:59+08:00"
DTX = "2026-12-01T00:00:00+08:00"


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class PreciseTimeBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mktemp(suffix="-v4162.db")
        self.engine = create_engine(
            f"sqlite:///{self.tmp}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        with self.engine.begin() as conn:
            conn.execute(text(migrations.ORDER_VIEW_SQL))
            migrations._seed_field_labels(conn)
        self.Session = sessionmaker(bind=self.engine)
        self.db = self.Session()
        self.ps = self._connection("PS 主账号", PS)
        self.cj = self._connection("CJ 主账号", CJ)

    def _connection(self, name, template):
        conn = ApiConnection(
            owner_id=1, name=name, template_code=template, cid="CID",
            endpoint="https://example.test/api", token_enc="enc", status="active")
        self.db.add(conn)
        self.db.commit()
        self.db.refresh(conn)
        return conn

    def _fact(self, conn, template, order, commission, utc_dt, *, precise=True):
        self.db.add(ApiUnifiedFact(
            template_id=template, connection_id=conn.id, external_id=order,
            commission_id=order, order_id=order, advertiser_name="Adv A",
            campaign_name="Brand A", event_name="purchase", action_status="new",
            event_date=utc_dt.date(),
            event_at_utc=utc_dt.replace(tzinfo=None) if precise else None,
            sale_amount_usd=commission * 10, commission_amount_usd=commission,
            original=True, is_void=False))

    def _seed_ps(self):
        # ① 10-31 20:00Z = 北京 11-01 04:00 → 纳入 11 月
        self._fact(self.ps, PS, "PS-OCT", 10, datetime(2026, 10, 31, 20, 0, 0))
        # ② 北京 11 月最后一毫秒 → 纳入
        self._fact(self.ps, PS, "PS-LAST-MS", 20,
                   datetime(2026, 11, 30, 15, 59, 59, 999999))
        # ③ 北京 12 月起始 00:00 → 排除
        self._fact(self.ps, PS, "PS-DEC", 40, datetime(2026, 11, 30, 16, 0, 0))
        # ④ 月内正常单
        self._fact(self.ps, PS, "PS-MID", 5, datetime(2026, 11, 15, 12, 0, 0))
        self.db.commit()

    def _filter(self):
        return dict(connection_id=self.ps.id, date_from=DF, date_to=DT,
                    date_to_exclusive=DTX)

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        try:
            os.remove(self.tmp)
        except OSError:
            pass


class TestPreciseMonthBoundary(PreciseTimeBase):
    def test_kpi_beijing_month_boundaries(self):
        self._seed_ps()
        k = reports.kpi(self.db, 1, **self._filter())
        self.assertEqual(k["order_count"], 3)
        self.assertEqual(k["net_commission_usd"], 35.0)
        self.assertEqual(k["net_sale_usd"], 350.0)

    def test_details_export_share_same_filter(self):
        self._seed_ps()
        flt = self._filter()
        d = reports.details(self.db, 1, **flt)
        e = reports.export_rows(self.db, 1, **flt)
        expected = {"PS-OCT", "PS-LAST-MS", "PS-MID"}
        self.assertEqual(d["total"], 3)
        self.assertEqual({r["order_id"] for r in d["rows"]}, expected)
        self.assertEqual(e["total"], 3)
        self.assertEqual(e["exported"], 3)
        self.assertFalse(e["truncated"])

    def test_exclusive_boundary_derived_without_explicit_param(self):
        self._seed_ps()
        flt = self._filter()
        flt.pop("date_to_exclusive")
        # 未传排他上界时由 inclusive date_to +1 秒兜底，毫秒单不漏、12 月单仍排除
        k = reports.kpi(self.db, 1, **flt)
        self.assertEqual(k["order_count"], 3)

    def test_display_event_date_uses_beijing_date(self):
        self._seed_ps()
        d = reports.details(self.db, 1, **self._filter())
        by_order = {r["order_id"]: r["event_date"] for r in d["rows"]}
        self.assertEqual(by_order["PS-OCT"], "2026-11-01")
        self.assertEqual(by_order["PS-LAST-MS"], "2026-11-30")

    def test_trend_groups_by_beijing_date(self):
        self._seed_ps()
        points = reports.trend(self.db, 1, **self._filter())["points"]
        days = {p["event_date"] for p in points}
        self.assertIn("2026-11-01", days)
        self.assertIn("2026-11-30", days)
        self.assertNotIn("2026-10-31", days)
        self.assertEqual(sum(p["order_count"] for p in points), 3)

    def test_rankings_use_same_precise_filter(self):
        self._seed_ps()
        r = reports.rankings(self.db, 1, dimension="advertiser_name", **self._filter())
        self.assertEqual(r["items"][0]["order_count"], 3)
        self.assertEqual(r["items"][0]["net_commission_usd"], 35.0)

    def test_rerun_does_not_double_count(self):
        self._seed_ps()
        first = reports.kpi(self.db, 1, **self._filter())
        second = reports.kpi(self.db, 1, **self._filter())
        self.assertEqual(first, second)
        self.assertEqual(second["order_count"], 3)


class TestLegacyChannels(PreciseTimeBase):
    def test_legacy_event_date_unchanged(self):
        self._fact(self.cj, CJ, "CJ-1", 8, datetime(2026, 11, 20, 11, 50), precise=False)
        self._fact(self.cj, CJ, "CJ-2", 9, datetime(2026, 11, 20, 23, 30), precise=False)
        self.db.commit()
        flt = dict(connection_id=self.cj.id, date_from="2026-11-20",
                   date_to="2026-11-20", date_to_exclusive=DTX)
        k = reports.kpi(self.db, 1, **flt)
        d = reports.details(self.db, 1, **flt)
        self.assertEqual(k["order_count"], 2)
        self.assertEqual(d["total"], 2)

    def test_mixed_channels_owner_isolation(self):
        self._seed_ps()
        self._fact(self.cj, CJ, "CJ-OTHER", 99, datetime(2026, 11, 15, 1, 0), precise=False)
        self.db.commit()
        k = reports.kpi(self.db, 1, date_from=DF, date_to=DT, date_to_exclusive=DTX)
        self.assertEqual(k["order_count"], 4)
        # 另一 owner 看不到任何数据
        self.assertEqual(reports.kpi(self.db, 2, date_from=DF, date_to=DT)["order_count"], 0)


class TestV4162StaticContract(unittest.TestCase):
    def test_migration_and_view_expose_precise_time(self):
        view = migrations.ORDER_VIEW_SQL
        self.assertIn("MIN(f.event_at_utc)", view)
        self.assertIn("AS first_event_at_utc", view)
        rows = [(s, g, x) for s, g, x, _ in migrations.PARTNERSTACK_FIELD_MAP_SEED]
        self.assertIn(("created_at", "fact.event_at_utc", "epoch_ms_datetime"), rows)
        self.assertIn(("V4.162.1", "advertiser_precise_event_time",
                       migrations._migrate_v4162_1), migrations.MIGRATIONS)

    def test_event_at_utc_is_technical_column(self):
        model = _read("backend/models.py")
        self.assertIn("event_at_utc = Column(DateTime, nullable=True, index=True)", model)
        code = _read("backend/migrations.py")
        self.assertIn('"connection_name", "template_name", "event_at_utc",', code)

    def test_backend_endpoint_accepts_exclusive_upper_bound(self):
        router = _read("backend/routers.py")
        self.assertGreaterEqual(router.count("date_to_exclusive: Optional[str] = None"), 5)
        code = _read("backend/advertiser_reports.py")
        self.assertIn("def _exclusive_boundary(", code)
        self.assertIn("first_event_at_utc < :dtx", code)
        self.assertIn("f.event_at_utc < :dtx", code)

    def test_frontend_sends_exclusive_upper_bound(self):
        util = _read("frontend/src/datetime.ts")
        self.assertIn("toExclusive: string", util)
        self.assertIn("utcIsoFromBeijing(shiftBeijingDate(toDate, 1), 0, 0, 0)", util)
        api = _read("frontend/src/api.ts")
        self.assertIn("date_to_exclusive?: string", api)
        page = _read("frontend/src/pages/AdvertiserReports.tsx")
        self.assertIn("date_to_exclusive: timeWindow.toExclusive || undefined", page)
        self.assertIn("date_to_exclusive: initialWindow.toExclusive || undefined", page)


if __name__ == "__main__":
    unittest.main()
