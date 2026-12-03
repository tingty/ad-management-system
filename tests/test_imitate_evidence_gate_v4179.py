# -*- coding: utf-8 -*-
"""V4.179 · 模仿创作视频：运镜角度不得被当成无证据商业数字。

线上实测：已确认脚本 imv_700c858e3f5a483e8e53 的 C3.shots[1].visual_prompt 为
「same L-shaped sectional sofa, identical framing, slight clockwise rotation (~5°)
applied smoothly between 2.97s–3.0s ...」。出片闸门 A06/N01 把 `~5°` 提取为数字 5，
而创作上下文没有落地页可定位原文快照，判为「数字在本次页面原文中找不到」，
已确认脚本无法出片。

5° 是运镜几何参数，不是价格/评分/效果承诺。本版只清理带角度单位的数字，
不放松 5%、5 倍、5 元、5 星等真实商业量化的拦截。
"""
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


ONLINE_VISUAL = (
    "same L-shaped sectional sofa, identical framing, slight clockwise rotation "
    "(~5°) applied smoothly between 2.97s–3.0s, revealing gentle curve of chaise "
    "and armrest profile"
)


def _audit(visual, *, hook="", cta=""):
    from video_claims import audit_video_plan
    from imitate_creative_brief import creation_evidence_adapter
    # 用户只提供了产品 URL，没有可定位原文快照：evidence_gate=needs_input
    ctx = {"source": "mixed", "user_facts": [
        {"kind": "product_url", "value": "https://example.com/products/sofa-3-seater",
         "visibility": "user_provided", "confidence": "high"}]}
    plan = {"hook": hook, "cta": cta,
            "shots": [{"visual": visual, "text": "", "vo": ""}]}
    return audit_video_plan(plan, creation_evidence_adapter(ctx))


class TestAngleIsNotClaim(unittest.TestCase):
    def test_online_visual_prompt_passes(self):
        result = _audit(ONLINE_VISUAL)
        self.assertNotEqual("needs_revision", result["status"], result["violations"])
        self.assertEqual([], result["violations"])

    def test_angle_units_cleaned(self):
        from video_claims import _clean_claim_text
        for text in ("rotation ~5°", "旋转5度", "45° clockwise", "12.5度倾斜"):
            cleaned = _clean_claim_text(text)
            self.assertNotIn("5°", cleaned)
            self.assertNotIn("5度", cleaned)
            self.assertNotIn("45°", cleaned)
            self.assertNotIn("12.5度", cleaned)

    def test_business_numbers_still_blocked(self):
        """红线：真实商业量化没有原文证据仍必须拦，不因角度修复而放宽。"""
        for text in ("5% off", "5 倍效果", "仅 5 元", "5星好评", "100K+ users"):
            result = _audit(text)
            self.assertEqual("needs_revision", result["status"], (text, result["violations"]))
            self.assertTrue(any(v.get("type") == "unsupported_number"
                                for v in result["violations"]), (text, result["violations"]))

    def test_time_and_dimension_still_cleaned(self):
        from video_claims import _clean_claim_text
        cleaned = _clean_claim_text("2.97s–3.0s at 1080x1920, 0.5s before end")
        self.assertNotIn("2.97", cleaned)
        self.assertNotIn("1080", cleaned)
        self.assertNotIn("0.5", cleaned)


class TestRenderBridge(unittest.TestCase):
    def test_confirmed_script_uses_real_audit_and_passes(self):
        """已确认脚本走真实 build_render_snapshot + 真实 audit，不再被证据闸门拦下。"""
        import imitate_render as ir
        import imitate_creative_brief as icb
        script = {
            "C1": {"target_duration_sec": 15, "platform": "Meta",
                   "target_aspect": "9:16", "ad_product": "Reels"},
            "C2": {"fidelity": "high", "hook": "static full-form reveal",
                   "cta": "Tap to explore configurations"},
            "C3": {"shots": [
                {"index": 1, "tc_start": "00:00:00:00", "tc_end": "00:00:02:29",
                 "duration": 2.29, "visual_prompt": ONLINE_VISUAL, "keep": True},
                {"index": 2, "tc_start": "00:00:02:29", "tc_end": "00:00:15:00",
                 "duration": 12.71, "visual_prompt": "product resting on neutral surface",
                 "keep": True},
            ]},
            "C5": {"items": []}, "C6": {"voiceover_text": ""},
            "C7": {"blocking_issues": []},
        }
        ctx = {"source": "mixed", "user_facts": [
            {"kind": "product_url", "value": "https://example.com/products/sofa-3-seater",
             "visibility": "user_provided", "confidence": "high"}]}
        job = SimpleNamespace(
            job_id="imv_test", owner_id=1,
            result_json={"analysis_script_id": "a1", "creation_script_id": "c1"},
            request_json={"target_platform": "Meta", "target_aspect_ratio": "9:16",
                          "target_duration_sec": 15},
        )
        row = SimpleNamespace(
            creation_json={"status": "confirmed", "script_json": script,
                           "meta_json": {"status": "confirmed", "idempotency_key": "k1",
                                         "creation_context": ctx}},
            script_json={"A1": {}},
        )
        db = mock.Mock()
        with mock.patch.object(ir.ics, "_resolve_creation_source", return_value=(row, False)), \
             mock.patch.object(ir.ics, "_analysis_row", return_value=row):
            out = ir.build_render_snapshot(db, job)
        self.assertEqual("ok", out["status"], out.get("reason"))
        self.assertNotIn("证据校验", str(out.get("reason") or ""))
        self.assertEqual(15, out["plan"]["duration_sec"])
        self.assertEqual("00:00:00:00", out["plan"]["shots"][0]["t"])
        self.assertEqual(2, len(out["plan"]["shots"]))


class TestSourceContract(unittest.TestCase):
    def test_angle_regex_in_cleaner(self):
        src = _read("backend/video_claims.py")
        self.assertIn("_ANGLE_RE", src)
        self.assertIn("(_TIME_RE, _DUR_RE, _DIM_RE, _ANGLE_RE)", src)
        self.assertIn("商业量化", src)

    def test_changelog_has_v4179(self):
        self.assertIn("## V4.179", _read("CHANGELOG.md"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
