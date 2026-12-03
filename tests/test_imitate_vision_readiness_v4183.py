# -*- coding: utf-8 -*-
"""V4.183 · 模仿创作视频：视觉模型预检不再假绿。

V4.176 的 model-readiness 把 vision 判 ready 只看「连通测试通过 + openai 协议」，
但 analysis 实际复用了纯文本模型（deepseek-flash），读不了原片抽帧——
预检全绿、真实分析却失败。本版新增视觉能力三态判定并纳入 vision 预检。
"""
import os
import sys
import unittest
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _cfg(model, provider="openai"):
    return SimpleNamespace(model=model, provider=provider, id=1, name="t",
                           is_active=True, last_test_ok=True, usages=["analysis"])


class TestVisionCapability(unittest.TestCase):
    def test_deepseek_is_text_only(self):
        from providers import vision_capability, is_vision_capable
        state, reason = vision_capability(_cfg("deepseek-flash", "deepseek"))
        self.assertEqual("no", state)
        self.assertFalse(is_vision_capable(_cfg("deepseek-flash", "deepseek")))
        self.assertIn("纯文本", reason)

    def test_known_vision_models(self):
        from providers import vision_capability
        for model, prov in [("qwen-plus", "dashscope"), ("qwen-vl-max", "dashscope"),
                            ("gpt-4o", "openai"), ("claude-3-sonnet", "anthropic"),
                            ("doubao-vision-pro-32k", "doubao")]:
            with self.subTest(model=model):
                self.assertEqual("yes", vision_capability(_cfg(model, prov))[0])

    def test_unknown_is_not_false_positive(self):
        from providers import vision_capability, is_vision_capable
        cfg = _cfg("custom-llm-x")
        state, reason = vision_capability(cfg)
        self.assertEqual("unknown", state)
        self.assertFalse(is_vision_capable(cfg), "未知模型不能冒充 ready")
        self.assertIn("无法确认", reason)

    def test_image_protocol_is_not_vision_analysis(self):
        """出图协议 ≠ 读图能力，别把 openai-image 当视觉分析模型。"""
        from providers import vision_capability
        state, _ = vision_capability(_cfg("dall-e-3", "openai-image"))
        self.assertEqual("unknown", state)


class TestReadinessWiring(unittest.TestCase):
    def test_vision_reason_uses_capability(self):
        src = _read("backend/imitate_model_readiness.py")
        self.assertIn("from providers import vision_capability", src)
        self.assertIn('v_state == "no"', src)
        self.assertIn("vision_reason", src)

    def test_hint_guides_vision_switch(self):
        src = _read("backend/imitate_model_readiness.py")
        self.assertIn("已检测到可用视觉配置", src)

    def test_frontend_shows_vision_note(self):
        src = _read("frontend/src/pages/ImitateVideo.tsx")
        # 前端已有模型预检展开区，确认它渲染 note/reason 字段即可
        self.assertIn("modelReadiness", src)
        self.assertIn("note", src)

    def test_no_db_schema_change(self):
        """本版不新增模型字段，纯代码判定。"""
        src = _read("backend/models.py")
        self.assertNotIn("vision_capable = Column", src)
        self.assertNotIn("supports_image = Column", src)


if __name__ == "__main__":
    unittest.main()
