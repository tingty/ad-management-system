# -*- coding: utf-8 -*-
"""V4.202 · 转化汇总表：显示字段可选 + 勾选即聚合 + 币种多选 专项测试。

覆盖：
1. 动态分组：group_dims 决定哪些可选维度进 GROUP BY，勾选越少组数越少（合并）；
2. 固定维度（广告主 connection_name / 模板 template_name）恒定进分组，不可移除；
3. 默认维度：default_group_dims=['advertiser_name']；不传 group_dims 仍按全维度兼容旧调用；
4. 联动：未勾选的维度不进 group_dims、columns、rows；
5. 币种多选 currency_codes（IN 过滤），与单值 currency_code 并存；
6. options 返回 fixed/optional/default_group_dims 与 currencies 候选；
7. 前端契约：显示字段勾选区、常用/更多筛选分层、联动、api.ts 新参数。
不触达真实上游、不写任何凭据。
"""
import os
import sys
import tempfile
import unittest
from datetime import date

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import advertiser_reports  # noqa: E402
from database import Base  # noqa: E402
from models import ApiConnection, ApiUnifiedFact  # noqa: E402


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
        self.db.add(ApiConnection(id=1, owner_id=1, name="Conn-A",
                                  template_code="cj_affiliate", status="active"))
        self.db.commit()
        # 4 行：Nike 两天各两笔（不同事件），Adidas 一笔 EUR
        rows = [
            ("a", "Nike", "Sale", "NikeBrand", "100", "USD", date(2026, 12, 1)),
            ("b", "Nike", "Sale", "NikeBrand", "200", "USD", date(2026, 12, 1)),
            ("c", "Nike", "Lead", "NikeBrand", "50", "USD", date(2026, 12, 15)),
            ("d", "Adi", "Sale", "AdiBrand", "30", "EUR", date(2026, 12, 15)),
        ]
        for ext, name, ev, brand, amt, cur, d in rows:
            self.db.add(ApiUnifiedFact(
                external_id=ext, connection_id=1, template_id="cj_affiliate",
                advertiser_name=name, advertiser_id="ID-" + name, event_name=ev,
                campaign_name=brand, connection_name="Conn-A", template_name="CJ",
                sale_amount_usd=amt, commission_amount_usd=str(float(amt) / 10),
                currency_code=cur, event_date=d))
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        if os.path.exists(self.tmp):
            os.unlink(self.tmp)


class TestDynamicGrouping(_DB):
    def test_default_all_dims_backward_compatible(self):
        # 不传 group_dims → 全维度（V4.199 旧行为）
        res = advertiser_reports.summary(self.db, 1, grain="day")
        self.assertEqual(len(res["group_dims"]), 6)
        self.assertEqual(res["total"], 3)

    def test_group_dims_narrows_grouping(self):
        # 只勾 advertiser_name：固定(2)+可选(1)，Nike 同天两笔合并 → 3 组
        res = advertiser_reports.summary(self.db, 1, grain="day",
                                         group_dims=["advertiser_name"])
        self.assertEqual(res["group_dims"],
                         ["connection_name", "template_name", "advertiser_name"])
        self.assertEqual(res["total"], 3)
        # 列只含固定+勾选维度+数值
        self.assertEqual([c["column_key"] for c in res["columns"]], [
            "time_bucket", "connection_name", "template_name", "advertiser_name",
            "sale_amount_usd", "commission_amount_usd"])

    def test_fewer_dims_merge_more(self):
        # 只勾固定维度（无可选）：Nike 12-01 两笔 Sale 合并、12-15 Lead、Adi → 3 组，
        # 但事件/品牌/ID/名称都不进列
        res = advertiser_reports.summary(self.db, 1, grain="day", group_dims=[])
        self.assertEqual(res["group_dims"], ["connection_name", "template_name"])
        self.assertNotIn("advertiser_name", [c["column_key"] for c in res["columns"]])
        self.assertNotIn("event_name", res["rows"][0])

    def test_more_dims_split_more(self):
        # 全可选维度：Nike 12-01 的 Sale 两笔同维度仍合并（同 name/event/brand/id）
        all_dims = list(advertiser_reports.SUMMARY_OPTIONAL_DIMENSIONS)
        res = advertiser_reports.summary(self.db, 1, grain="day", group_dims=all_dims)
        self.assertEqual(set(res["group_dims"]), set(advertiser_reports.SUMMARY_DIMENSIONS))
        self.assertEqual(res["total"], 3)

    def test_group_dims_json_string(self):
        # 路由传进来的是 JSON 数组字符串，_parse_multi 应能解析
        import json
        res = advertiser_reports.summary(
            self.db, 1, grain="day", group_dims=json.dumps(["advertiser_name", "event_name"]))
        self.assertEqual(res["group_dims"],
                         ["connection_name", "template_name", "advertiser_name", "event_name"])

    def test_unknown_group_dims_ignored(self):
        res = advertiser_reports.summary(
            self.db, 1, grain="day", group_dims=["advertiser_name", "not_a_dim"])
        self.assertNotIn("not_a_dim", res["group_dims"])


class TestCurrencyMulti(_DB):
    def test_currency_codes_multi(self):
        res = advertiser_reports.summary(self.db, 1, grain="year",
                                         group_dims=["advertiser_name"],
                                         currency_codes=["USD", "EUR"])
        self.assertEqual(res["total"], 2)  # Nike + Adi 两组
        usd = advertiser_reports.summary(self.db, 1, grain="year",
                                         group_dims=["advertiser_name"],
                                         currency_codes=["USD"])
        self.assertEqual(usd["total"], 1)
        self.assertEqual(usd["rows"][0]["advertiser_name"], "Nike")

    def test_currency_multi_json_string(self):
        import json
        res = advertiser_reports.summary(self.db, 1, grain="year",
                                         group_dims=["advertiser_name"],
                                         currency_codes=json.dumps(["EUR"]))
        self.assertEqual(res["total"], 1)
        self.assertEqual(res["rows"][0]["advertiser_name"], "Adi")

    def test_single_currency_still_works(self):
        res = advertiser_reports.summary(self.db, 1, grain="year",
                                         group_dims=["advertiser_name"], currency_code="USD")
        self.assertEqual(res["total"], 1)


class TestOptions(_DB):
    def test_options_expose_field_config_and_currencies(self):
        opts = advertiser_reports.summary_options(self.db, 1)
        self.assertEqual(opts["fixed_dimensions"], ["connection_name", "template_name"])
        self.assertEqual(opts["default_group_dims"], ["advertiser_name"])
        self.assertEqual(set(opts["optional_dimensions"]),
                         {"advertiser_name", "advertiser_id", "event_name", "campaign_name"})
        self.assertIn("USD", opts["options"]["currency_code"])
        self.assertIn("EUR", opts["options"]["currency_code"])


class TestFrontendContract(unittest.TestCase):
    def test_summary_page_field_picker_and_filter_layers(self):
        page = _read("frontend/src/pages/ConversionSummary.tsx")
        # 显示字段勾选区：固定维度锁定 + 可选维度 + 三选一粒度
        self.assertIn("FIXED_DIMS", page)
        self.assertIn("OPTIONAL_DIMS", page)
        self.assertIn("showDims", page)
        self.assertIn("toggleDim", page)
        self.assertIn('disabled', page)  # 固定维度 checkbox 禁用
        self.assertIn("必选", page)
        # 联动：取消勾选清除筛选值 + 只传勾选维度
        self.assertIn("setMultiDraft(prev => ({ ...prev, [key]: [] }))", page)
        self.assertIn("if (!isShown(d.key)) continue", page)
        self.assertIn("group_dims: JSON.stringify(chosen)", page)
        # 常用 / 更多筛选分层
        self.assertIn("PRIMARY_DIMS", page)
        self.assertIn("showMore", page)
        self.assertIn("ad-more-toggle", page)
        self.assertIn("更多筛选", page)
        # 币种多选
        self.assertIn("currencyDraft", page)
        self.assertIn("currency_codes: currencyDraft.length ? JSON.stringify(currencyDraft)", page)

    def test_api_types_include_new_params(self):
        api = _read("frontend/src/api.ts")
        self.assertIn("fixed_dimensions: string[]", api)
        self.assertIn("optional_dimensions: string[]", api)
        self.assertIn("default_group_dims: string[]", api)
        self.assertIn("currency_codes?: string", api)
        self.assertIn("group_dims?: string", api)

    def test_css_has_new_styles(self):
        css = _read("frontend/src/styles.css")
        for cls in (".ad-summary-fields", ".ad-fields-row", ".ad-grain-opt",
                    ".ad-field-check", ".ad-more-toggle", ".ad-more-body"):
            self.assertIn(cls, css)


if __name__ == "__main__":
    unittest.main()
