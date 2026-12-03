# -*- coding: utf-8 -*-
"""V4.180 · 模仿创作视频：策划意图文案不得按上屏文字长度拦截。

V4.179 修掉运镜角度误判后，本地对线上真实脚本做端到端验证又撞到第三道闸门：
「出片文字未通过预检：文字过长（强度 103）」。违规字段是 C2.hook：
「static full-form reveal of L-shaped sofa in neutral studio setting —
immediate spatial recognition without text or voice」。

hook / cta 在 plan 里的 kind 是 planning，代码注释与提示词都明确「不作为上屏文字」，
但 _check_candidate 对所有候选一视同仁做 72 强度硬拦。本版把 planning 超长降为提示，
onscreen / quoted 的 block 红线完全不变。
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


ONLINE_HOOK = (
    "static full-form reveal of L-shaped sofa in neutral studio setting — "
    "immediate spatial recognition without text or voice"
)
LONG_TEXT = "这是一段非常长的上屏文字用来测试超出安全区后无法清晰阅读的情况" * 2


class TestPlanningTextNotBlocked(unittest.TestCase):
    def test_online_hook_passes(self):
        from video_text_guard import audit_video_text
        report = audit_video_text({"hook": ONLINE_HOOK, "cta": "Tap to explore configurations"})
        self.assertNotEqual("needs_revision", report["status"], report["violations"])
        self.assertTrue(any(v.get("type") == "long_planning_text"
                            for v in report["violations"]), report["violations"])

    def test_cta_planning_passes(self):
        from video_text_guard import audit_video_text
        report = audit_video_text({"cta": LONG_TEXT})
        self.assertNotEqual("needs_revision", report["status"], report["violations"])

    def test_onscreen_long_text_still_blocked(self):
        """红线：真正上屏文字超长仍必须 block。"""
        from video_text_guard import audit_video_text
        report = audit_video_text({"shots": [{"text": LONG_TEXT}]})
        self.assertEqual("needs_revision", report["status"])
        self.assertTrue(any(v.get("type") == "too_long" for v in report["violations"]))

    def test_quoted_long_text_still_blocked(self):
        """红线：画面描述里带引号的上屏文字超长仍必须 block。"""
        from video_text_guard import audit_video_text
        report = audit_video_text({"shots": [{"visual": f'画面出现"{LONG_TEXT}"'}]})
        self.assertEqual("needs_revision", report["status"])
        self.assertTrue(any(v.get("type") == "too_long" for v in report["violations"]))

    def test_visible_plan_keys_still_blocked(self):
        """subtitle/title_text 等显式上屏键不属于 planning，长度仍需拦截。"""
        from video_text_guard import audit_video_text
        for key in ("subtitle", "title_text", "cta_text", "brand_text"):
            report = audit_video_text({key: LONG_TEXT})
            self.assertEqual("needs_revision", report["status"], (key, report["violations"]))
            self.assertTrue(any(v.get("type") == "too_long" for v in report["violations"]), key)


class TestSourceContract(unittest.TestCase):
    def test_planning_branch_in_guard(self):
        src = _read("backend/video_text_guard.py")
        self.assertIn('candidate.get("kind") == "planning"', src)
        self.assertIn("long_planning_text", src)
        self.assertIn('add("too_long", "block"', src)

    def test_changelog_has_v4180(self):
        self.assertIn("## V4.180", _read("CHANGELOG.md"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
