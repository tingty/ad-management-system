# -*- coding: utf-8 -*-
"""V4.170 · 模仿创作视频「产品链接输入后自动解析」静态 + 契约回归。

背景：V4.169 产品简报改为选填后，用户在线上填产品链接期望自动解析出产品事实，
但旧实现必须手动点「分析产品链接」按钮，否则不做任何解析 → 被判定为「没有正确解析」。

本版修复（仅前端交互，不改后端契约）：
1. 输入形如 http(s):// 的链接后经防抖自动调用落地页分析，无需点按钮；
2. 同一 URL 去重 + 竞态序号，避免重复/乱序结果覆盖；
3. 失败不弹全局红字（局部 ui-message 提示），保留「重新解析」按钮手动兜底；
4. 不覆盖用户已粘贴的手填事实；
5. 全部沿用 ui.tsx 的 Ui* 组件与既有样式类，不引入原生控件 / 自造 class。
"""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAGE = ROOT / "frontend" / "src" / "pages" / "ImitateVideo.tsx"
UI = ROOT / "frontend" / "src" / "ui.tsx"
CSS = ROOT / "frontend" / "src" / "styles.css"


def page():
    return PAGE.read_text(encoding="utf-8")


class TestProductUrlAutoParseV4170(unittest.TestCase):
    def test_01_version_header_annotated(self):
        self.assertIn("V4.170", page())
        self.assertIn("自动解析", page())

    def test_02_autoparse_effect_exists_and_debounced(self):
        """必须存在监听 productUrl 的 useEffect，并带防抖 setTimeout。"""
        txt = page()
        self.assertIn("useEffect(() => {", txt)
        self.assertIn("}, [productUrl])", txt)
        self.assertIn("setTimeout(", txt)
        # 防抖时长存在（700ms），避免边输入边请求
        self.assertRegex(txt, r"setTimeout\([\s\S]{0,200}?\b700\b")

    def test_03_url_shape_gate_present(self):
        """只在形如 http(s):// 的链接时自动触发，避免对中文/短文本误触发。"""
        txt = page()
        self.assertIn("looksLikeUrl", txt)
        self.assertIn("https?:\\/\\/", txt)

    def test_04_dedup_and_race_guards(self):
        """同 URL 去重 + 竞态序号 + AbortController 取消，防止重复调用与乱序结果覆盖。"""
        txt = page()
        # V4.172/R02：ref 更名，并新增 AbortController 取消在飞请求。
        self.assertIn("analyzedUrlRef", txt)
        self.assertIn("analyzeSeqRef", txt)
        self.assertIn("analyzedUrlRef.current === url", txt)
        self.assertIn("seq !== analyzeSeqRef.current", txt)
        self.assertIn("AbortController", txt)
        self.assertIn(".abort()", txt)

    def test_05_manual_button_kept_as_fallback(self):
        """失败后可手动重试：按钮仍调用 analyzeProduct，且文案为重新解析。"""
        txt = page()
        self.assertIn("const analyzeProduct = () =>", txt)
        self.assertIn("重新解析", txt)
        self.assertIn("onClick={() => analyzeProduct()}", txt)

    def test_06_failure_degrades_locally_not_global(self):
        """自动失败走局部状态提示（analysisState=failed），不弹全局 setMsg 红字打断录入。"""
        txt = page()
        self.assertIn("setAutoAnalyzeHint", txt)
        # V4.172/R01/R02：失败以状态机 + 具体原因展示，文案改为「未解析成功」，局部提示在右区内。
        self.assertIn("analysisState === 'failed'", txt)
        self.assertIn("未解析成功", txt)
        self.assertIn("ui-imv-hint-warn", txt)

    def test_07_mock_result_never_treated_as_fact(self):
        """与既有红线一致：source!=llm 或 fallback 时不写入产品事实。"""
        txt = page()
        self.assertIn("a?.source !== 'llm'", txt)
        self.assertIn("a?.model_info?.fallback", txt)

    def test_08_no_native_form_controls_in_page(self):
        """UI 契约：业务页不得出现原生 input/select/textarea/button 标签。"""
        txt = page()
        for tag in ("<input", "<select", "<textarea", "<button"):
            self.assertNotIn(tag, txt, "业务页出现原生控件 %s" % tag)

    def test_09_only_shared_ui_components_used(self):
        txt = page()
        for comp in ("UiInput", "UiFormRow", "UiActionRow", "UiButton"):
            self.assertIn("<%s" % comp, txt)

    def test_10_no_undefined_css_class(self):
        """失败提示用的 class 必须在 styles.css 有定义（样式集中管理，禁内联）。"""
        txt = page()
        css = CSS.read_text(encoding="utf-8")
        # V4.172：ui-imv-hint-warn 为集中定义的新语义类，允许使用且必须在 css 中有定义。
        if "ui-imv-hint-warn" in txt:
            self.assertIn(".ui-imv-hint-warn", css)
        self.assertIn("ui-message", css)

    def test_11_autoparse_uses_landing_analysis_api(self):
        """自动解析复用既有落地页分析接口，不新造后端契约；透传 AbortSignal。"""
        txt = page()
        self.assertIn("api.landingAnalysis({ url: targetUrl }", txt)
        self.assertIn("signal: controller.signal", txt)

    def test_12_reset_dedup_on_clear(self):
        """链接被清空/改写时重置去重并 abort 在飞请求，便于重新填入后再次自动解析。"""
        txt = page()
        self.assertIn("analyzedUrlRef.current = ''", txt)
        self.assertIn("analyzeSeqRef.current += 1", txt)


if __name__ == "__main__":
    unittest.main(verbosity=2)
