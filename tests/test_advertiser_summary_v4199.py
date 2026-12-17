# -*- coding: utf-8 -*-
"""V4.199 · 转化日志更名 + 转化汇总表专项测试。

覆盖：
1. summary() 按天 / 月 / 年时间桶 + 维度组合聚合销售 / 佣金金额；
2. 维度多选 IN 过滤（多值 OR）、owner 隔离、连接 / 币种 / 关键词筛选；
3. 本页合计只对数值字段求和（销售 / 佣金），维度组合数与分页正确；
4. 明细 details() 返回 page_totals，且只对数值字段求和；
5. summary_options() 返回各维度候选值与截断标记；
6. 前端契约：菜单更名「转化日志」+ 新增「转化汇总表」、多选控件、两张表末行合计。
"""
import os
import sys
import tempfile
import unittest
from datetime import date
from decimal import Decimal

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import advertiser_reports  # noqa: E402
from database import Base  # noqa: E402
from models import ApiConnection, ApiFieldLabel, ApiUnifiedFact  # noqa: E402


def _read(rel: str) -> str:
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class TestSummaryBackend(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mktemp(suffix=".db")
        self.engine = create_engine(
            f"sqlite:///{self.tmp}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.db = self.Session()
        # 两条连接：owner 1（本人）+ owner 2（他人，用于隔离验证）
        self.db.add_all([
            ApiConnection(id=1, owner_id=1, name="Conn-A", template_code="cj_affiliate", status="active"),
            ApiConnection(id=2, owner_id=1, name="Conn-B", template_code="cj_affiliate", status="active"),
            ApiConnection(id=3, owner_id=2, name="Conn-Other", template_code="cj_affiliate", status="active"),
        ])
        self.db.commit()
        rows = [
            self._fact("C1", 1, "Nike", "Conn-A", "CJ", "Sale", "NikeBrand", "2026-12-01", "100", "10", "USD"),
            self._fact("C2", 1, "Nike", "Conn-A", "CJ", "Sale", "NikeBrand", "2026-12-15", "200", "20", "USD"),
            self._fact("C3", 2, "Adidas", "Conn-B", "CJ", "Lead", "AdiBrand", "2026-11-20", "50", "5", "EUR"),
            self._fact("C4", 1, "Nike", "Conn-A", "CJ", "Sale", "NikeBrand", "2026-12-15", "300", "30", "USD"),
            # 他人数据，owner=2，不应出现在 owner=1 的任何汇总
            self._fact("C5", 3, "Nike", "Conn-Other", "CJ", "Sale", "NikeBrand", "2026-12-15", "999", "99", "USD"),
        ]
        self.db.add_all(rows)
        # details() 的展示列读 api_field_label，补两个数值字段种子
        self.db.add_all([
            ApiFieldLabel(scope="fact", column_key="sale_amount_usd", label="销售金额",
                          format="decimal2", sort_no=8, visible=True),
            ApiFieldLabel(scope="fact", column_key="commission_amount_usd", label="佣金金额",
                          format="decimal2", sort_no=9, visible=True),
        ])
        self.db.commit()

    @staticmethod
    def _fact(cid, conn, adv, conn_name, tpl, event, campaign, day, sale, comm, cur):
        return ApiUnifiedFact(
            external_id=cid, commission_id=cid, connection_id=conn,
            connection_name=conn_name, template_name=tpl,
            advertiser_name=adv, campaign_name=campaign, event_name=event,
            event_date=date.fromisoformat(day),
            sale_amount_usd=Decimal(sale), commission_amount_usd=Decimal(comm),
            currency_code=cur, original=True,
        )

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        try:
            os.remove(self.tmp)
        except OSError:
            pass

    def test_day_grain_groups_and_owner_isolation(self):
        res = advertiser_reports.summary(self.db, 1, grain="day")
        # owner=1 共 4 行，按 (天, 广告主名称, 广告主, 模板, 事件, 品牌) 分组：
        # 2026-12-01 Nike/Conn-A/... 1 组；2026-11-20 Adidas/Conn-B 1 组；
        # 2026-12-15 Nike/Conn-A/Sale 1 组（C2+C4 合并）；他人 C5 不计。
        self.assertEqual(res["total"], 3)
        self.assertEqual(res["grain"], "day")
        self.assertNotIn("999", [str(r["sale_amount_usd"]) for r in res["rows"]])
        dec15 = [r for r in res["rows"] if r["time_bucket"] == "2026-12-15"]
        self.assertEqual(len(dec15), 1)
        # C2(200/20) + C4(300/30) = 500/50
        self.assertEqual(dec15[0]["sale_amount_usd"], 500.0)
        self.assertEqual(dec15[0]["commission_amount_usd"], 50.0)

    def test_month_and_year_grain(self):
        month = advertiser_reports.summary(self.db, 1, grain="month")
        buckets = {r["time_bucket"] for r in month["rows"]}
        self.assertIn("2026-12", buckets)
        self.assertIn("2026-11", buckets)
        self.assertTrue(all(len(b) == 7 for b in buckets))
        year = advertiser_reports.summary(self.db, 1, grain="year")
        self.assertEqual({r["time_bucket"] for r in year["rows"]}, {"2026"})

    def test_dimension_multi_select_in(self):
        # day 粒度：Nike 跨 12-01 / 12-15 两天 → 2 组；Adidas 11-20 → 1 组
        # 广告主名称多选 Nike + Adidas → 3 组
        res = advertiser_reports.summary(
            self.db, 1, grain="day",
            multi={"advertiser_name": ["Nike", "Adidas"]})
        self.assertEqual(res["total"], 3)
        # 只选 Nike → 2 组
        res2 = advertiser_reports.summary(
            self.db, 1, grain="day", multi={"advertiser_name": ["Nike"]})
        self.assertEqual(res2["total"], 2)
        self.assertTrue(all(r["advertiser_name"] == "Nike" for r in res2["rows"]))

    def test_connection_and_currency_filter(self):
        by_conn = advertiser_reports.summary(self.db, 1, grain="year", connection_id=2)
        self.assertEqual(by_conn["total"], 1)
        self.assertEqual(by_conn["rows"][0]["advertiser_name"], "Adidas")
        by_cur = advertiser_reports.summary(self.db, 1, grain="year", currency_code="USD")
        # year 粒度下 Nike/Conn-A/Sale/NikeBrand 同组 → 1 组；Adidas 是 EUR 被排除
        self.assertEqual(by_cur["total"], 1)
        self.assertEqual(by_cur["rows"][0]["advertiser_name"], "Nike")

    def test_page_totals_numeric_only(self):
        res = advertiser_reports.summary(self.db, 1, grain="year", page_size=100)
        expected_sale = 100 + 200 + 50 + 300  # 650，他人 999 不计
        expected_comm = 10 + 20 + 5 + 30      # 65
        self.assertEqual(res["page_totals"]["sale_amount_usd"], float(expected_sale))
        self.assertEqual(res["page_totals"]["commission_amount_usd"], float(expected_comm))
        # page_totals 只有两个数值字段，维度列不参与
        self.assertEqual(set(res["page_totals"]), {"sale_amount_usd", "commission_amount_usd"})

    def test_pagination(self):
        p1 = advertiser_reports.summary(self.db, 1, grain="day", page=1, page_size=2)
        self.assertEqual(len(p1["rows"]), 2)
        self.assertEqual(p1["total_pages"], 2)
        p2 = advertiser_reports.summary(self.db, 1, grain="day", page=2, page_size=2)
        self.assertEqual(len(p2["rows"]), 1)

    def test_details_page_totals(self):
        det = advertiser_reports.details(self.db, 1)
        self.assertEqual(det["total"], 4)  # owner 隔离
        self.assertEqual(det["page_totals"]["sale_amount_usd"], 650.0)
        self.assertEqual(det["page_totals"]["commission_amount_usd"], 65.0)
        self.assertEqual(set(det["page_totals"]), {"sale_amount_usd", "commission_amount_usd"})

    def test_summary_options(self):
        opts = advertiser_reports.summary_options(self.db, 1)
        # V4.200：新增广告主ID 独立维度
        self.assertEqual({d["key"] for d in opts["dimensions"]},
                         {"advertiser_name", "advertiser_id", "connection_name", "template_name",
                          "event_name", "campaign_name"})
        self.assertIn("Nike", opts["options"]["advertiser_name"])
        self.assertIn("Adidas", opts["options"]["advertiser_name"])
        # 他人广告主（本例也是 Nike）不产生额外值；Conn-Other 不应出现
        self.assertNotIn("Conn-Other", opts["options"]["connection_name"])
        self.assertEqual(opts["source_table"], "api_unified_fact")


class TestFrontendContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _read("frontend/src/App.tsx")
        cls.page = _read("frontend/src/pages/ConversionSummary.tsx")
        cls.detail = _read("frontend/src/pages/AdvertiserReports.tsx")
        cls.api = _read("frontend/src/api.ts")
        cls.ui = _read("frontend/src/ui.tsx")
        cls.css = _read("frontend/src/styles.css")
        cls.routers = _read("backend/routers.py")

    def test_menu_rename_and_new_entry(self):
        self.assertIn("label: '转化日志'", self.app)
        self.assertNotIn("label: '广告主报表'", self.app)
        self.assertIn("label: '转化汇总表'", self.app)
        self.assertIn("key: 'conversionsummary'", self.app)
        self.assertIn("tab === 'conversionsummary'", self.app)
        self.assertIn("import ConversionSummary from './pages/ConversionSummary'", self.app)

    def test_summary_page_contract(self):
        self.assertIn("UiMultiSelect", self.page)
        self.assertIn("grainDraft", self.page)  # 天/月/年粒度
        self.assertIn("ad-total-row", self.page)
        self.assertIn("NUMERIC_KEYS", self.page)
        # 维度由后端配置驱动：V4.202 改为 renderDimFilter 统一生成 UiMultiSelect，
        # 候选值取 options?.options?.[key]；提交仍按 d.key 序列化多选值。
        self.assertIn("dims.filter", self.page)
        self.assertIn("renderDimFilter", self.page)
        self.assertIn("options?.options?.[key]", self.page)
        self.assertIn("(f as any)[d.key] = JSON.stringify(vals)", self.page)
        self.assertIn("当前加载 {summary.rows.length} 组", self.page)

    def test_detail_total_row_contract(self):
        self.assertIn("ad-total-row", self.detail)
        self.assertIn("DETAIL_NUMERIC_KEYS", self.detail)
        self.assertIn("details.page_totals", self.detail)

    def test_api_and_ui_contract(self):
        self.assertIn("reportSummary", self.api)
        self.assertIn("reportSummaryOptions", self.api)
        self.assertIn("export interface ReportSummary", self.api)
        self.assertIn("page_totals?:", self.api)
        self.assertIn("export function UiMultiSelect", self.ui)

    def test_backend_routes(self):
        self.assertIn('/advertiser-data/reports/summary"', self.routers)
        self.assertIn('/advertiser-data/reports/summary/options"', self.routers)

    def test_style_contract(self):
        self.assertIn(".ad-table .ad-total-row", self.css)
        self.assertIn(".ui-multiselect.ad-multiselect", self.css)


if __name__ == "__main__":
    unittest.main()
