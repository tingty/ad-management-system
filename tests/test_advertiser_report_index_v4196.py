# -*- coding: utf-8 -*-
"""V4.196 · 广告主报表新增序号列与左下角当前加载条数专项。

覆盖：
1. 明细列表第一列为「序号」，按当前页 rows 下标从 1 自增；
2. 不使用跨页累计序号，翻页后从 1 重新开始；
3. 空态 colSpan 计入新增序号列；
4. 列表左下角展示当前加载条数与总条数，分页器仍在右侧；
5. 样式走统一 CSS 类与变量，不改后端报表接口契约。
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

PAGE = "frontend/src/pages/AdvertiserReports.tsx"
CSS = "frontend/src/styles.css"
API = "frontend/src/api.ts"


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class TestReportIndexContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page = _read(PAGE)
        cls.css = _read(CSS)
        cls.api = _read(API)

    def test_index_column_is_first_and_resets_each_page(self):
        index_th = '<th className="ad-row-index">序号</th>'
        col_th = '{details.columns.map((c) => <th key={c.column_key}>'
        self.assertIn(index_th, self.page)
        self.assertIn(col_th, self.page)
        self.assertLess(self.page.index(index_th), self.page.index(col_th))
        self.assertIn("details.rows.map((row, i) => (", self.page)
        self.assertIn('<td className="ad-row-index">{i + 1}</td>', self.page)
        # 序号只取当前页下标，不用 (page - 1) * page_size 做跨页累计。
        self.assertNotIn("(page - 1) * details.page_size", self.page)

    def test_empty_row_colspan_includes_index_column(self):
        self.assertIn("colSpan={details.columns.length + 2}", self.page)
        self.assertNotIn("colSpan={details.columns.length + 1}", self.page)

    def test_loaded_count_is_bottom_left(self):
        foot = '<div className="ad-list-foot">'
        pager = '<div className="ad-pager">'
        self.assertIn(foot, self.page)
        self.assertIn('className="ad-list-count"', self.page)
        self.assertIn("当前加载 {details.rows.length} 条 / 共 {details.total} 条", self.page)
        self.assertLess(self.page.index(foot), self.page.index(pager))

    def test_style_contract(self):
        self.assertIn(".ad-row-index { width: 56px;", self.css)
        self.assertIn(".ad-list-foot { display: flex;", self.css)
        self.assertIn("justify-content: space-between;", self.css)
        self.assertIn("gap: var(--ui-gap-tight);", self.css)
        self.assertIn(".ad-pager { display: flex;", self.css)
        self.assertIn("margin-top: 0;", self.css)

    def test_backend_contract_unchanged(self):
        # 序号与条数均由前端基于既有 rows/total 计算，不改 details 接口。
        self.assertIn("export interface ReportDetails {", self.api)
        self.assertIn("rows: Record<string, unknown>[]", self.api)
        self.assertIn("total: number", self.api)
        self.assertIn("advertiserApi.reportExport(applied)", self.page)


if __name__ == "__main__":
    unittest.main()
