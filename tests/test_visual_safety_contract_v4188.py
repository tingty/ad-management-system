"""V4.188：图片/视频视觉安全契约专项测试。

覆盖用户反馈的三类错误：
1) 多指/少指/脸变形/多余身体部位；
2) 同一画面重复人物；
3) 夸张或不符合生活常理。

同时验证按模型能力编译，以及 needs_review 只提示复核、不自动放行。
"""
import asyncio
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import _bootstrap  # noqa: E402
from _bootstrap import BACKEND  # noqa: E402
sys.path.insert(0, str(BACKEND))

import visual_contract as vc  # noqa: E402
import video_quality_report as vqr  # noqa: E402
import imitate_creation_script as ics  # noqa: E402
from prompt_contract import build_prompt_contract, render_video_contract_block  # noqa: E402


class TestVisualSafetyContractV4188(unittest.TestCase):
    def test_01_risk_tags_from_chinese_and_english_text(self):
        tags = vc.infer_risk_tags(
            "一个女人举起陶瓷杯，双手特写，快速旋转，镜子里出现倒影，背景有路人")
        self.assertIn("person", tags)
        self.assertIn("hands", tags)
        self.assertIn("closeup", tags)
        self.assertIn("fast", tags)
        self.assertIn("mirror_screen", tags)
        self.assertIn("crowd", tags)
        tags2 = vc.infer_risk_tags("two people holding hands", explicit=["person"])
        self.assertIn("multi_person", tags2)
        self.assertEqual(len(tags2), len(set(tags2)))

    def test_02_negative_field_models_get_short_noun_list(self):
        c = vc.compile_visual_contract(
            "video", model_family="kling-v4", source_text="女人抓起杯子，快速转身，特写")
        self.assertEqual(c["model_mode"], "negative_field")
        self.assertLessEqual(len(c["negative_terms"]), vc.MAX_NEGATIVE_TERMS)
        self.assertTrue(c["negative_terms"])
        for term in c["negative_terms"]:
            self.assertFalse(term.lower().startswith("no "))
        block = vc.render_visual_contract_block(c)
        self.assertIn("模型负向字段：", block)
        self.assertNotIn("--no ", block)

    def test_03_midjourney_uses_no_parameter(self):
        c = vc.compile_visual_contract("image", model_family="midjourney-v8",
                                       source_text="portrait of a woman holding a cup")
        self.assertEqual(c["model_mode"], "midjourney_no")
        block = vc.render_visual_contract_block(c)
        self.assertIn("--no ", block)
        self.assertIn("extra fingers", block)

    def test_04_positive_rewrite_for_runway_and_sora(self):
        for family in ("runway-gen4", "sora-2", "openai-image"):
            c = vc.compile_visual_contract("video", model_family=family,
                                           source_text="woman holding a cup")
            self.assertEqual(c["model_mode"], "positive_rewrite")
            block = vc.render_visual_contract_block(c)
            self.assertIn("正面状态：", block)
            self.assertNotIn("模型负向字段：", block)
            self.assertNotIn("--no ", block)

    def test_05_composition_avoidance_precedes_negative_words(self):
        c = vc.compile_visual_contract(
            "video", model_family="kling", source_text="手部特写快速组装手表")
        self.assertIn("hands", c["risk_tags"])
        self.assertIn("closeup", c["risk_tags"])
        positive = " ".join(c["positive_constraints"])
        self.assertIn("安全构图优先", positive)
        self.assertIn("中景", positive)

    def test_06_duplicate_person_expectation(self):
        c = vc.compile_visual_contract("video", model_family="auto",
                                       source_text="两个穿红衣的男人同框")
        self.assertIn("multi_person", c["risk_tags"])
        self.assertTrue(c["needs_review"])
        checks = {x["check"]: x for x in c["qa_expectations"]}
        self.assertIn("face_count", checks)
        self.assertIn("过半抽样帧", checks["face_count"]["pass_rule"])
        self.assertIn("+1", checks["face_count"]["pass_rule"])

    def test_07_plain_scene_has_no_forced_review(self):
        c = vc.compile_visual_contract("image", model_family="auto",
                                       source_text="空旷的自然风景，远山和湖泊")
        self.assertEqual(c["risk_tags"], [])
        self.assertFalse(c["needs_review"])
        self.assertEqual(c["qa_expectations"], [])

    def test_08_prompt_contract_no_long_global_negative_list(self):
        contract = build_prompt_contract(media_type="video", analysis={})
        block = render_video_contract_block(contract)
        self.assertNotIn("负向约束：", block)
        self.assertIn("VISUAL-SAFETY-1", block)

    def test_09_quality_report_carries_needs_review(self):
        c = vc.compile_visual_contract("video", model_family="auto",
                                       source_text="一个女人快速奔跑")
        report = asyncio.run(vqr.quality_report("", visual_contract=c))
        self.assertEqual(report["status"], "unavailable")
        self.assertTrue(report["needs_review"])
        self.assertEqual(report["visual_safety"]["status"], "needs_review")
        self.assertEqual(report["visual_safety"]["contract_id"], c["contract_id"])
        self.assertIn("face_count",
                      [x["check"] for x in report["visual_safety"]["expectations"]])

    def test_10_creation_script_system_prompt_has_visual_safety(self):
        self.assertIn("V4.188 视觉安全", ics._CREATION_SYSTEM)
        self.assertIn("重复人物", ics._CREATION_SYSTEM)
        self.assertIn("生活常理", ics._CREATION_SYSTEM)


if __name__ == "__main__":
    unittest.main(verbosity=2)
