# -*- coding: utf-8 -*-
"""V4.172 · 提交一：产品输入可选专项（N01 / N02 / R01 / R02 / R03 / R06）。

覆盖：
- N01 A7 产品观察白名单：可见/推断分栏、置信度分档、未知项、框架版本 1.2；
- N02 resolve_creation_context：source 三态、可见事实/待核项/警告/溯源；
- R01 landing_failure：错误归类，不泄露密钥/上游原文；
- R02 前端：URL 变更立即失效 + AbortController + 写前核对 + 手工字段保护 + 状态机；
- R03 前端：结构化摘要替代长 JSON 截断；
- R06 validate_ready_to_render：确认/出片一致，仅四类硬阻断，简报可选；
- 界面简化第一批：两栏、设置折叠摘要、主按钮「开始创作」。
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class TestN01ProductObservations(unittest.TestCase):
    def test_framework_version_bumped(self):
        import imitate_analysis_script as ias
        self.assertEqual(ias.FRAMEWORK_VERSION, "imitate-analysis/1.3")
        self.assertIn("product_observations", ias._ANALYSIS_SYSTEM)

    def test_observations_visible_inferred_split(self):
        import imitate_analysis_script as ias
        data = {"A7": {"product_observations": [
            {"category": "便携咖啡机", "appearance": "银色金属", "visibility": "visible", "confidence": "high"},
            {"action": "单手按压", "visibility": "inferred", "confidence": "high"},
            {"parts": "折叠手柄", "visibility": "visible"},
        ], "product_unknowns": ["价格不可见"]}}
        out = ias._normalize_script(data)
        obs = out["A7"]["product_observations"]
        self.assertEqual(len(obs), 3)
        vis = [o for o in obs if o["visibility"] == "visible"]
        inf = [o for o in obs if o["visibility"] == "inferred"]
        self.assertEqual(len(vis), 2)
        self.assertEqual(len(inf), 1)
        # 合法置信度原样保留；非法置信度降级为 low；可见项缺省为 medium。
        self.assertEqual(inf[0]["confidence"], "high")
        self.assertTrue(all(o["confidence"] in ("low", "medium", "high") for o in vis))
        default_conf = next(o for o in vis if o["parts"] == "折叠手柄")
        self.assertEqual(default_conf["confidence"], "medium")
        self.assertIn("价格不可见", out["A7"]["product_unknowns"])

    def test_observations_no_fabrication_fields(self):
        import imitate_analysis_script as ias
        out = ias._normalize_script({"A7": {"product_observations": [
            {"brand_hint": "画面可见 logo"}]}})
        o = out["A7"]["product_observations"][0]
        for k in ("category", "appearance", "parts", "action", "brand_hint",
                  "on_screen_text", "visibility", "confidence", "evidence_tc", "frame_index"):
            self.assertIn(k, o)
        self.assertEqual(o["evidence_tc"], "unverified")


class TestN02CreationContext(unittest.TestCase):
    def test_source_reference_only(self):
        from imitate_creative_brief import resolve_creation_context
        ctx = resolve_creation_context(None, {"A7": {"product_observations": [
            {"appearance": "银色机身", "visibility": "visible"}]}})
        self.assertEqual(ctx["source"], "reference_video")
        self.assertEqual(len(ctx["observed_facts"]), 1)
        # 有原片可见事实时不应出现"无产品事实来源"警告。
        self.assertFalse(any("无产品事实来源" in w for w in ctx["warnings"]))

    def test_source_user_brief_only(self):
        from imitate_creative_brief import resolve_creation_context
        ctx = resolve_creation_context({"selling_points": ["可折叠"], "audience": "旅行者"})
        self.assertEqual(ctx["source"], "user_brief")
        self.assertEqual(len(ctx["user_facts"]), 2)

    def test_source_mixed_and_review_claims(self):
        from imitate_creative_brief import resolve_creation_context
        ctx = resolve_creation_context(
            {"selling_points": ["新品卖点"]},
            {"A7": {"product_observations": [
                {"appearance": "银色", "visibility": "visible"},
                {"action": "推测可用", "visibility": "inferred"}],
                "brand": "原片品牌", "sales": "原价999"}})
        self.assertEqual(ctx["source"], "mixed")
        self.assertEqual(len(ctx["observed_facts"]), 1)
        kinds = {c["kind"] for c in ctx["claims_needing_review"]}
        self.assertIn("observed_product", kinds)     # 推断项
        self.assertIn("reference_commercial", kinds)  # 原片商业信息
        self.assertTrue(any("原片观察与用户资料" in w for w in ctx["warnings"]))

    def test_empty_context_not_blocking(self):
        from imitate_creative_brief import resolve_creation_context
        ctx = resolve_creation_context()
        self.assertEqual(ctx["source"], "reference_video")
        self.assertEqual(ctx["user_facts"], [])
        self.assertTrue(any("无产品事实来源" in w for w in ctx["warnings"]))


class TestR01LandingFailure(unittest.TestCase):
    def test_failure_types(self):
        from services import landing_failure
        cases = [
            ({"source": "blocked", "gate_status": "needs_input", "blocked_reasons": ["正文不足"]},
             "evidence_insufficient"),
            ({"source": "local", "model_info": {"provider": "", "fallback": True}},
             "model_not_configured"),
            ({"source": "local", "model_info": {"provider": "openai", "fallback": True, "error_type": "auth"}},
             "auth"),
            ({"source": "llm", "model_info": {"fallback": False}}, None),
        ]
        for result, expected in cases:
            f = landing_failure(result)
            if expected is None:
                self.assertEqual(f, {})
            else:
                self.assertEqual(f["error_type"], expected)
                self.assertTrue(f["reason"])

    def test_no_secret_leak(self):
        from services import landing_failure
        f = landing_failure({"source": "local", "model_info": {
            "provider": "openai", "error_type": "auth", "api_key": "sk-secret123",
            "base_url": "https://secret.internal"}})
        blob = str(f)
        self.assertNotIn("sk-secret", blob)
        self.assertNotIn("secret.internal", blob)


class TestR06UnifiedGate(unittest.TestCase):
    def _valid_script(self):
        return {
            "C1": {}, "C2": {"fidelity": "medium"},
            "C3": {"shots": [{"index": 1, "tc_start": "0", "tc_end": "5", "duration": 5}]},
            "C5": {}, "C6": {}, "C7": {}, "C8": {},
        }

    def test_no_hard_block_for_brief(self):
        from imitate_creative_brief import validate_ready_to_render
        s = self._valid_script()
        s["C7"] = {"product_brief_status": "needs_input", "product_brief_declared": "user_provided"}
        issues = validate_ready_to_render(s, target_duration_sec=15)
        self.assertEqual(issues, [])  # 简报不足不再是硬门

    def test_four_hard_blocks(self):
        from imitate_creative_brief import validate_ready_to_render
        # 未确认
        self.assertIn("NOT_CONFIRMED", validate_ready_to_render(self._valid_script(), confirmed=False))
        # 无镜头
        s = self._valid_script(); s["C3"] = {"shots": []}
        self.assertIn("NO_SHOTS", validate_ready_to_render(s, target_duration_sec=15))
        # 无时长
        self.assertIn("NO_TARGET_DURATION", validate_ready_to_render(self._valid_script()))
        # 结构非法
        s = self._valid_script(); del s["C8"]
        self.assertTrue(any(x.startswith("MISSING_SECTIONS") for x in validate_ready_to_render(s, target_duration_sec=15)))

    def test_confirm_and_render_share_gate(self):
        src = _read("backend/imitate_creation_script.py")
        self.assertIn("validate_ready_to_render", src)
        # V4.173/R04：确认闸门已从建单冻结值强制目标时长，check_duration 开关保留默认 True。
        self.assertIn("target_duration_sec=", src)
        render = _read("backend/imitate_render.py")
        self.assertNotIn('brief_declared == "user_provided"', render)


class TestR02R03Frontend(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page = _read("frontend/src/pages/ImitateVideo.tsx")

    def test_abort_on_url_change(self):
        self.assertIn("AbortController", self.page)
        self.assertIn(".abort()", self.page)
        self.assertIn("signal: controller.signal", self.page)

    def test_verify_url_and_seq_before_write(self):
        self.assertIn("seq !== analyzeSeqRef.current", self.page)
        self.assertIn("targetUrl !== productUrl.trim()", self.page)
        self.assertIn("submitFrozenRef.current", self.page)

    def test_manual_fields_protected(self):
        self.assertIn("manualEditRef.current.analysis", self.page)
        self.assertIn("manualEditRef.current.selling", self.page)
        self.assertIn("manualEditRef.current.audience", self.page)

    def test_analysis_state_machine(self):
        for state in ("idle", "running", "succeeded", "failed", "skipped"):
            self.assertIn("'%s'" % state, self.page)
        self.assertIn("analysisState === 'failed'", self.page)

    def test_structured_summary_not_long_json(self):
        self.assertIn("summarizeProduct", self.page)
        self.assertIn("productSummary", self.page)
        self.assertIn("selling", self.page)

    def test_specific_reason_displayed(self):
        self.assertIn("reasonOf", self.page)
        self.assertIn("evidence_insufficient", self.page)
        self.assertIn("未解析成功", self.page)


class TestUIFirstBatch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page = _read("frontend/src/pages/ImitateVideo.tsx")
        cls.css = _read("frontend/src/styles.css")

    def test_two_pane_layout(self):
        self.assertIn("ui-imv-create-grid", self.page)
        self.assertIn('aria-label="原视频"', self.page)
        self.assertIn('aria-label="产品信息"', self.page)
        self.assertIn(".ui-imv-create-grid", self.css)

    def test_settings_collapsed_summary(self):
        self.assertIn("setSettingsOpen", self.page)
        self.assertIn("调整设置", self.page)
        self.assertIn("specLabel", self.page)

    def test_primary_button_label(self):
        self.assertIn("'开始创作'", self.page)
        self.assertNotIn("提交并自动解析", self.page)
        self.assertIn("非立即付费渲染", self.page)

    def test_optional_hint_no_red_requirement(self):
        self.assertIn("不填则根据原视频中的产品创作", self.page)
        self.assertNotIn("产品信息不足", self.page)

    def test_native_controls_forbidden(self):
        for tag in ("<input", "<select", "<textarea", "<button"):
            self.assertNotIn(tag, self.page, "业务页出现原生控件 %s" % tag)


if __name__ == "__main__":
    unittest.main(verbosity=2)
