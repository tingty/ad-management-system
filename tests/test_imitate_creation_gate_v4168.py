# -*- coding: utf-8 -*-
"""V4.168 · 模仿创作视频创作受阻与出片闸门可见性专项。

覆盖：
- P0-A 创作脚本失败在服务端标记为 creation_failed，前端显示「创作受阻」不再「等待中」；
- P0-B error_action 按真实失败原因分流，不再把所有失败指向「测试模型」；
- P0-C 确认/继续出片按钮位于阶段④折叠区内，失败态有「重试生成脚本」专用按钮；
- P1 解析容错（前后说明文字/尾逗号/多候选）、原始返回留存取证、parsed_ok 按真实结果、max_tokens 调用点覆盖。
"""
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import _bootstrap  # noqa: E402


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class TestParseRobustness(unittest.TestCase):
    def test_01_parse_pure_json(self):
        import imitate_creation_script as ics
        data, reason = ics._parse_script('{"C1": {}, "C8": {}}')
        self.assertEqual(reason, "")
        self.assertIn("C1", data)

    def test_02_parse_surrounding_text(self):
        import imitate_creation_script as ics
        raw = '好的，这是脚本：\n{"C1": {"a": 1}, "C3": {"shots": [1,2]}}\n希望有帮助。'
        data, reason = ics._parse_script(raw)
        self.assertEqual(reason, "")
        self.assertEqual(data["C3"]["shots"], [1, 2])

    def test_03_parse_trailing_comma(self):
        import imitate_creation_script as ics
        raw = '{"C1": {}, "C2": {"fidelity": "high",},}'
        data, reason = ics._parse_script(raw)
        self.assertEqual(reason, "")
        self.assertEqual(data["C2"]["fidelity"], "high")

    def test_04_parse_multiple_candidates_prefers_full(self):
        import imitate_creation_script as ics
        raw = '示例 {"demo": 1} 正式 {"C1": {}, "C2": {}, "C8": {}}'
        data, reason = ics._parse_script(raw)
        self.assertEqual(reason, "")
        self.assertIn("C8", data)

    def test_05_parse_broken_returns_reason(self):
        import imitate_creation_script as ics
        data, reason = ics._parse_script('这是一段没有 JSON 的说明文字')
        self.assertEqual(data, {})
        self.assertIn("不是可解析 JSON", reason)

    def test_06_parse_keeps_nested_braces(self):
        import imitate_creation_script as ics
        raw = '前言 {"C3": {"shots": [{"index": 1, "keep": true}]}} 后记'
        data, reason = ics._parse_script(raw)
        self.assertEqual(reason, "")
        self.assertEqual(data["C3"]["shots"][0]["index"], 1)


class TestErrorActionRouting(unittest.TestCase):
    def test_07_json_error_not_blamed_on_model_config(self):
        import imitate_creation_script as ics
        action = ics.creation_error_action("创作脚本不是可解析 JSON")
        self.assertIn("重试生成脚本", action)
        self.assertNotIn("测试 copy 用途", action)
        self.assertNotIn("完成文案模型测试", action)

    def test_08_model_not_ready_still_points_to_config(self):
        import imitate_creation_script as ics
        action = ics.creation_error_action("文案模型未就绪：copy")
        self.assertIn("大模型配置", action)

    def test_09_fallback_points_to_real_model(self):
        import imitate_creation_script as ics
        action = ics.creation_error_action("文本模型回退到 Mock/Fallback，拒绝冒充真实创作脚本")
        self.assertIn("测试替身", action)
        self.assertIn("大模型配置", action)

    def test_10_missing_analysis_points_to_analyze(self):
        import imitate_creation_script as ics
        action = ics.creation_error_action("任务未挂载分析脚本，无法生成创作脚本")
        self.assertIn("重新分析", action)

    def test_11_worker_uses_routing_not_fixed_text(self):
        source = _read("backend/creative_tasks.py")
        self.assertIn("creation_error_action(reason)", source)
        self.assertNotIn("请在「系统设置 → 大模型配置」测试 copy 用途（未配置时可复用已通过的 analysis）后重试", source)


class TestStateFactAndUI(unittest.TestCase):
    def test_12_task_view_exposes_creation_failed(self):
        source = _read("backend/imitate_video.py")
        self.assertIn('"creation_failed": (j.stage or "") == "creation_unavailable"', source)

    def test_13_stage_four_shows_blocked_not_waiting(self):
        page = _read("frontend/src/pages/ImitateVideo.tsx")
        self.assertIn("t.creation_failed ? '创作受阻'", page)
        self.assertNotIn(": <div className=\"ui-empty\">确认并授权出片后，系统将自动开始整片生成</div>", page)

    def test_14_retry_creation_button_in_stage_four(self):
        page = _read("frontend/src/pages/ImitateVideo.tsx")
        self.assertIn("'重试生成脚本'", page)
        self.assertIn("void triggerCreation(t)", page)
        self.assertIn("creation_raw_excerpt", page)

    def test_15_confirm_buttons_inside_details(self):
        page = _read("frontend/src/pages/ImitateVideo.tsx")
        stage_four_start = page.index("④ 新视频创作 ·")
        stage_four_end = page.index("⑤ 新视频创作完成")
        stage_four = page[stage_four_start:stage_four_end]
        self.assertIn("void confirmAndRender(t)", stage_four)
        self.assertIn("void renderOnly(t)", stage_four)

    def test_16_no_duplicate_buttons_outside_details(self):
        page = _read("frontend/src/pages/ImitateVideo.tsx")
        stage_four_end = page.index("⑤ 新视频创作完成")
        after = page[stage_four_end:]
        self.assertNotIn("void confirmAndRender(t)", after)
        self.assertNotIn("void renderOnly(t)", after)

    def test_17_api_type_exposes_fields(self):
        api = _read("frontend/src/api.ts")
        self.assertIn("creation_failed?: boolean", api)
        self.assertIn("creation_raw_excerpt?: string", api)


class TestEvidenceAndInvocation(unittest.TestCase):
    def test_18_raw_excerpt_redacts_secret(self):
        import imitate_creation_script as ics
        text = '模型说：sk-abcdefgh12345678 不是 JSON'
        excerpt = ics._raw_excerpt(text)
        self.assertIn("[redacted]", excerpt)
        self.assertNotIn("sk-abcdefgh12345678", excerpt)

    def test_19_parsed_ok_follows_parse_result(self):
        source = _read("backend/imitate_creation_script.py")
        self.assertIn("finalize_invocation(info, llm, parsed_ok=bool(data))", source)
        self.assertNotIn("finalize_invocation(info, llm, parsed_ok=True)", source)

    def test_20_call_site_overrides_max_tokens(self):
        source = _read("backend/imitate_creation_script.py")
        self.assertIn("max_tokens=8192", source)
        providers = _read("backend/providers.py")
        self.assertIn('kw.get("max_tokens") or self.params.get("max_tokens", 4096)', providers)

    def test_21_failure_returns_raw_excerpt(self):
        source = _read("backend/imitate_creation_script.py")
        self.assertIn('"raw_excerpt": str(info.get("raw_excerpt") or "")[:600]', source)
        tasks = _read("backend/creative_tasks.py")
        self.assertIn('"creation_raw_excerpt": excerpt', tasks)


if __name__ == "__main__":
    unittest.main(verbosity=2)
