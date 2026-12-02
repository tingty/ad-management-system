# -*- coding: utf-8 -*-
"""V4.154 · 模仿创作视频界面布局与自动流水线专项测试。

覆盖：二选一来源、字段重命名与默认值、两两成组布局、一次提交自动串联
分析→创作脚本→确认闸门，且全程不进入任何付费提交分支。
"""
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class TestImitateUiV4154(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page = _read("frontend/src/pages/ImitateVideo.tsx")
        cls.css = _read("frontend/src/styles.css")
        cls.video = _read("backend/imitate_video.py")
        cls.tasks = _read("backend/creative_tasks.py")
        # V4.165/F05：自动推进逻辑抽到共享函数，旧约束改指向新位置（不删用例）。
        cls.creation = _read("backend/imitate_creation_script.py")

    def test_01_source_toggle_and_defaults(self):
        # V4.157 / 需求1：来源二选一从分段按钮改为单选按钮（默认视频链接）。
        self.assertIn("UiRadioRow", self.page)
        self.assertIn("{ value: 'url', label: '视频链接' }", self.page)
        self.assertIn("{ value: 'upload', label: '本地上传' }", self.page)
        self.assertIn("useState<Tab>('url')", self.page)  # 默认视频链接
        self.assertIn("useState('high')", self.page)  # 类型默认高
        self.assertIn("跟随原片", self.page)          # 语言默认跟随原片
        self.assertIn("媒体平台", self.page)
        self.assertIn("/stories|reels/i", self.page)  # Meta 默认匹配规则

    def test_02_compact_grouped_layout(self):
        self.assertIn("ui-form-grid", self.page)
        self.assertIn("ui-form-grid { display: grid", self.css)
        self.assertIn("grid-template-columns: repeat(2", self.css)
        self.assertIn("@media (max-width: 720px)", self.css)
        self.assertIn("ui-segmented", self.css)

    def test_03_one_click_flow(self):
        # V4.172/U05：主按钮统一「开始创作」（启动分析与策划，非立即付费渲染）。
        self.assertIn("开始创作", self.page)
        self.assertIn("auto_pipeline: true", self.page)
        self.assertIn("确认生成", self.page)
        # 任务卡片不再出现手动逐阶段触发按钮（脚本区空状态提示文案不算触发入口）
        self.assertNotIn('onClick={() => void triggerAnalyze(t)}>生成分析脚本', self.page)
        # V4.168：失败态新增「重试生成脚本」专用按钮，但仅存在于 creation_failed 分支内；
        # 正常自动流水线仍不出现手动逐阶段触发入口。
        self.assertIn("t.creation_failed ? (", self.page)
        failed_block = self.page.split("t.creation_failed ? (", 1)[1].split(
            ") : t.stage === 'awaiting_confirm'", 1)[0]
        self.assertIn('onClick={() => void triggerCreation(t)}>', failed_block)
        self.assertIn('重试生成脚本', failed_block)

    def test_04_auto_pipeline_contract(self):
        self.assertIn('"auto_pipeline": bool(opt.get("auto_pipeline"))', self.video)
        self.assertIn('(job.request_json or {}).get("auto_pipeline")', self.tasks)
        self.assertIn("ics.advance_after_analysis(db, job)", self.tasks)
        self.assertIn('"creation_pending", "queued"', self.creation)
        self.assertIn("awaiting_confirm", self.tasks)

    def test_05_no_paid_fields_in_auto_pipeline(self):
        # 自动流水线只在分析/创作脚本分支推进，不设置任何 provider 计费字段。
        # V4.165：推进函数搬进 imitate_creation_script，守约同步指向新位置。
        start = self.creation.index("def advance_after_analysis")
        end = self.creation.index("\ndef ", start + 10)
        block = self.creation[start:end]
        for banned in ("submit_job", "provider_config_id", "provider_task_id"):
            self.assertNotIn(banned, block)


if __name__ == "__main__":
    unittest.main(verbosity=2)
