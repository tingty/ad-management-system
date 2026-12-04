"""V4.185：创意工作台「视频创意规划」新增 30 秒时长可选项。

验证：
- 前端 DURATION_OPTS 含 30，默认仍 15；
- 目标时长以用户选项为唯一事实源：cw_target_duration / cw_duration_beats 按目标等比生成；
- 生成时长选项优先于模型返回值（options.duration=30 时不被 plan 的 15 覆盖）；
- 兜底模板按目标时长生成四镜时码，deliverables/回复文案同步；
- 规划提示词不再写死 0-15s，改为动态时码注入；
- 时码拉伸只在模型没覆盖目标时发生，正常时码不动。
"""
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import _bootstrap  # noqa: E402
from _bootstrap import BACKEND, ROOT  # noqa: E402
sys.path.insert(0, str(BACKEND))

import routers  # noqa: E402


SRC_VS = ROOT / "frontend" / "src" / "pages" / "VideoStudio.tsx"


class TestDuration30Frontend(unittest.TestCase):
    def test_01_duration_opts_include_30(self):
        src = SRC_VS.read_text(encoding="utf-8")
        self.assertIn("const DURATION_OPTS = [5, 10, 15, 30]", src)

    def test_02_default_still_15(self):
        src = (ROOT / "frontend" / "src" / "pages" / "CreativeWorkbench.tsx").read_text(encoding="utf-8")
        self.assertIn("duration: 15, aspect: '9:16'", src)


class TestDurationHelpers(unittest.TestCase):
    def test_03_target_duration_source_and_clamp(self):
        self.assertEqual(routers.cw_target_duration({"duration": 30}), 30)
        self.assertEqual(routers.cw_target_duration({"duration": 15}), 15)
        self.assertEqual(routers.cw_target_duration({}), 15)
        self.assertEqual(routers.cw_target_duration({"duration": 999}), 300)
        self.assertEqual(routers.cw_target_duration({"duration": 1}), 5)

    def test_04_beats_15_and_30_cover_full_range(self):
        b15 = routers.cw_duration_beats(15, 5)
        b30 = routers.cw_duration_beats(30, 5)
        self.assertEqual(b15[0], "0-3s")
        self.assertEqual(b15[-1].split("-")[1], "15s")
        self.assertEqual(b30[0], "0-6s")
        self.assertEqual(b30[-1], "26-30s")
        self.assertEqual(len(b30), 5)

    def test_05_four_beats_end_at_target(self):
        b30 = routers.cw_duration_beats(30, 4)
        self.assertEqual(b30[0], "0-6s")
        self.assertEqual(b30[-1], "24-30s")
        self.assertEqual(len(b30), 4)

    def test_06_rescale_only_when_not_covering(self):
        # 模型照抄 15s 时码，用户选 30s → 等比拉伸到 30s
        shots15 = [{"t": "0-3s"}, {"t": "3-8s"}, {"t": "8-12s"}, {"t": "12-15s"}]
        routers._rescale_shot_timecodes(shots15, 30)
        self.assertEqual(shots15[0]["t"], "0-6s")
        self.assertEqual(shots15[-1]["t"], "24-30s")

        # 已覆盖目标的时码不动
        shots30 = [{"t": "0-8s"}, {"t": "8-22s"}, {"t": "22-30s"}]
        before = [s["t"] for s in shots30]
        routers._rescale_shot_timecodes(shots30, 30)
        self.assertEqual([s["t"] for s in shots30], before)

        # 无法解析的时码整批跳过
        shots_bad = [{"t": "开头"}, {"t": "结尾"}]
        routers._rescale_shot_timecodes(shots_bad, 30)
        self.assertEqual([s["t"] for s in shots_bad], ["开头", "结尾"])


class TestDurationWiring(unittest.TestCase):
    def test_07_plan_prompt_uses_dynamic_beats(self):
        src = Path(routers.__file__).read_text(encoding="utf-8")
        self.assertIn('"target_duration_sec": target_duration', src)
        self.assertIn('"target_duration_beats": target_beats', src)
        self.assertNotIn('"duration_sec": 15,', src.split("_CW_VIDEO_PLAN_SYS = (")[1].split("\"\"\"")[0][:3000])

    def test_08_generate_duration_prefers_options(self):
        src = Path(routers.__file__).read_text(encoding="utf-8")
        self.assertIn("cw_target_duration(options) if explicit_duration", src)
        self.assertIn("plan.get(\"duration_sec\") or 15", src)

    def test_09_fallback_uses_target_duration(self):
        src = Path(routers.__file__).read_text(encoding="utf-8")
        self.assertIn('"duration_sec": target_duration,', src)
        self.assertIn('f"{target_duration}s 主片"', src)
        self.assertIn("fb_beats = cw_duration_beats(target_duration, 4)", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
