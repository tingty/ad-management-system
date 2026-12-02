# -*- coding: utf-8 -*-
"""V4.171 · 模仿创作视频「源视频预览与元数据右侧抽屉 + 权利声明默认确认」静态契约回归。

背景：用户要求把预览与元数据从新建卡片内移到右侧滑出抽屉（复用 ctd 抽屉样式），
并把权利声明改为默认勾选、隐藏原文案，仅在抽屉内显示「已默认确认」只读标记。

约束：
1. 抽屉形态 = 点击触发 + 遮罩 + 右侧滑出（ctd-mask / ctd / ctd-head / ctd-body）；
2. 权利声明默认 true、不再渲染勾选框原文案；
3. 后端留痕 rights_ack 仍以 true 传入，不削弱留痕链路；
4. 业务页无原生表单控件，样式集中在 styles.css，不内联 grid/flex。
"""
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAGE = ROOT / "frontend" / "src" / "pages" / "ImitateVideo.tsx"
CSS = ROOT / "frontend" / "src" / "styles.css"


def page():
    return PAGE.read_text(encoding="utf-8")


class TestSourceDrawerV4171(unittest.TestCase):
    def test_01_version_header(self):
        txt = page()
        self.assertIn("V4.171", txt)
        self.assertIn("源视频预览与元数据", txt)

    def test_02_drawer_state_and_trigger(self):
        txt = page()
        self.assertIn("sourceDrawerOpen", txt)
        self.assertIn("setSourceDrawerOpen(true)", txt)
        self.assertIn("查看源视频预览与元数据", txt)

    def test_03_reuses_ctd_drawer_shell(self):
        """复用既有 ctd 抽屉样式：遮罩 + 右侧栏 + 头 + 内容区。"""
        txt = page()
        for token in ('className="ctd-mask"', 'className="ctd"',
                      'className="ctd-head"', 'className="ctd-title"', 'className="ctd-body"'):
            self.assertIn(token, txt)
        self.assertIn('role="dialog"', txt)
        self.assertIn('aria-label="源视频预览与元数据"', txt)

    def test_04_drawer_closes_on_mask_and_button(self):
        txt = page()
        self.assertEqual(txt.count('onClick={() => setSourceDrawerOpen(false)}'), 2,
                         "遮罩与关闭按钮都应能关闭抽屉")

    def test_05_rights_default_true(self):
        txt = page()
        self.assertIn("useState(true)", txt)
        self.assertIn("rightsAck", txt)
        # 提交后恢复默认态（不是 false）
        self.assertIn("setRightsAck(true)", txt)
        self.assertNotIn("setRightsAck(false)", txt)

    def test_06_original_rights_text_removed(self):
        txt = page()
        self.assertNotIn("我已获得该视频的使用授权", txt)
        self.assertIn("权利声明：已默认确认", txt)

    def test_07_rights_still_recorded_to_backend(self):
        """留痕未削弱：createJob 仍传 rights_ack: rightsAck（默认 true）。"""
        txt = page()
        self.assertIn("rights_ack: rightsAck", txt)
        self.assertIn("if (!rightsAck)", txt)

    def test_08_preview_no_longer_inline_in_card(self):
        """主卡片内不再直接渲染 UiPanel 预览；改为触发按钮。"""
        txt = page()
        self.assertNotIn('<UiPanel title="源视频预览与元数据"', txt)

    def test_09_video_and_metadata_in_drawer(self):
        txt = page()
        # 抽屉内保留视频与元数据行
        self.assertIn('<video className="ui-video"', txt)
        for label in ("分辨率", "画幅比", "时长", "帧率", "音轨", "大小"):
            self.assertIn('label="%s"' % label, txt)

    def test_10_no_native_form_controls(self):
        txt = page()
        for tag in ("<input", "<select", "<textarea", "<button"):
            self.assertNotIn(tag, txt)

    def test_11_styles_centralized(self):
        txt = page()
        self.assertNotIn("style={{", txt, "禁止内联样式")
        css = CSS.read_text(encoding="utf-8")
        self.assertIn("V4.171", css)
        self.assertIn(".ui-btn.ivsd-close", css)

    def test_12_close_button_uses_shared_component(self):
        txt = page()
        self.assertIn('className="ivsd-close"', txt)
        self.assertIn("<UiButton", txt)


if __name__ == "__main__":
    unittest.main(verbosity=2)
