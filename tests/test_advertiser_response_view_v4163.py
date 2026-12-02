# -*- coding: utf-8 -*-
"""V4.163 · API 测试抽屉「响应结果」JSON 可读视图回归。

背景：测试抽屉把上游响应以 pretty(response_text) 塞进纯 <pre>，没有层级、
类型区分、折叠与复制；Rakuten / Awin 等 REST 顶层数组响应尤其难读。

本测试锁定：
1. 共享层新增 UiJsonView，树形折叠 + 类型着色 + 树形/原文切换 + 复制；
2. 抽屉优先消费结构化 response，response_text 仅作原文降级；
3. V4.159 既有抽屉结构契约不被破坏；
4. 后端 response 仍可为 dict / list / 标量，结构化数据可安全前端渲染。
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import advertiser_api  # noqa: E402
import schemas  # noqa: E402


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class TestResponseViewV4163(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ui = _read("frontend/src/ui.tsx")
        cls.page = _read("frontend/src/pages/AdvertiserApi.tsx")
        cls.css = _read("frontend/src/styles.css")
        cls.schemas = _read("backend/schemas.py")

    def test_01_shared_json_view_exported(self):
        self.assertIn("export function UiJsonView", self.ui)
        for token in ("ui-json-tree", "ui-json-toggle", "ui-json-badge",
                      "navigator.clipboard.writeText"):
            self.assertIn(token, self.ui)

    def test_02_drawer_uses_structured_response_first(self):
        self.assertIn("<UiJsonView", self.page)
        self.assertIn("value={drawerResult?.response}", self.page)
        self.assertIn("text={pretty(drawerResult?.response_text)}", self.page)
        self.assertNotIn('className="ad-response"', self.page)

    def test_03_old_drawer_contract_kept(self):
        for token in ('className="ad-drawer" role="dialog"', "ad-drawer-sec-head",
                      "ad-sample-table", "pretty(drawerResult?.response_text)"):
            self.assertIn(token, self.page)

    def test_04_json_kind_and_scalar_helpers(self):
        for token in ("function uiJsonKindOf", "function uiJsonScalar",
                      "Array(${entries.length})", "Object(${entries.length})"):
            self.assertIn(token, self.ui)

    def test_05_tree_default_open_two_levels(self):
        self.assertIn("openDepth = 2", self.ui)
        self.assertIn("depth < openDepth", self.ui)

    def test_06_non_json_fallback(self):
        for token in ("JSON.parse(text)", "非 JSON 原文", 'className="ui-json-raw"'):
            self.assertIn(token, self.ui)

    def test_07_tree_raw_toggle(self):
        self.assertIn("setMode(m => m === 'tree' ? 'raw' : 'tree')", self.ui)
        self.assertIn("{mode === 'tree' ? '原文' : '树形'}", self.ui)

    def test_08_copy_feedback(self):
        self.assertIn("setCopied(true)", self.ui)
        self.assertIn("{copied ? '已复制' : '复制'}", self.ui)

    def test_09_styles_defined(self):
        for token in (".ui-json-view", ".ui-json-toolbar", ".ui-json-key",
                      ".ui-json-val.ui-json-string", ".ui-json-val.ui-json-number",
                      "--ui-json-indent"):
            self.assertIn(token, self.css)

    def test_10_backend_response_contract_allows_any(self):
        self.assertIn("response: Optional[Any] = None", self.schemas)

    def test_11_envelope_keeps_top_level_list(self):
        env = advertiser_api._test_envelope(
            ok=True, error="", count=2, http_code=200,
            response=[{"id": 1}, {"id": 2}])
        self.assertEqual(env["response"], [{"id": 1}, {"id": 2}])
        out = schemas.ApiTestOut(**env)
        self.assertIsInstance(out.response, list)
        self.assertEqual(len(out.response), 2)

    def test_12_envelope_keeps_scalar_wrapped(self):
        env = advertiser_api._test_envelope(
            ok=True, error="", count=0, http_code=200, response="plain text")
        self.assertEqual(env["response"], {"value": "plain text"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
