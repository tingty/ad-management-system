# -*- coding: utf-8 -*-
"""V4.158 · 模仿创作视频：任务列表只展示最新一条任务的唯一流程子模块。

背景：V4.157 把五阶段工作流 <WorkflowSteps> 放进 items.map 的每个任务卡片，
任务列表有多条任务时就渲染出多条一模一样的进度条 + 五段折叠面板。
本版改为只渲染 items[0]（list_tasks 按 created_at.desc 排序，即最新任务），
任务列表从此只有一个流程子模块，展示当前（最新）任务的流程与状态。

覆盖：
- 前端不再对每条任务 map 渲染整卡；改为 slice(0,1) 取最新任务；
- 仍保留五阶段进度条与 ①–⑤ 折叠内容，且进度由服务端 workflow_step 驱动；
- 保留确认闸门与异常态，不改动出片/费用链路；
- 遵循 UI 契约（无原生表单标签、复用 ui.tsx 共享组件）。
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


class TestSingleFlowV4158(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page = _read("frontend/src/pages/ImitateVideo.tsx")
        cls.ui = _read("frontend/src/ui.tsx")

    def test_01_only_latest_task_rendered(self):
        # 任务列表区不再逐条 map 渲染整卡（V4.157 的重复流程根因）
        self.assertNotIn("{items.map(t => (", self.page)
        # V4.166/F09：仍是单流程区，但按 job_id 选择任务，不再固定只看最新一条。
        self.assertIn("visibleTask ? [visibleTask].map(t => (", self.page)
        self.assertIn("items.find(t => t.job_id === selectedJobId) || items[0] || null", self.page)
        self.assertIn("V4.166/F09：单流程区 + 轻量任务选择器", self.page)

    def test_02_single_workflow_still_present(self):
        # 唯一流程子模块仍完整：五阶段进度条 + 五段折叠面板
        self.assertIn("<WorkflowSteps step={t.workflow_step || 1} status={t.status} />", self.page)
        self.assertIn("function WorkflowSteps(", self.page)
        for label in ("① 原视频分析", "② 结果输出", "③ 新视频脚本", "④ 新视频创作", "⑤ 新视频创作完成"):
            self.assertIn(label, self.page)

    def test_03_workflow_step_from_server(self):
        # 进度由服务端下发，前端不自行推断
        self.assertIn("step 由服务端 task.workflow_step 下发", self.page)
        self.assertIn("t.workflow_step || 1", self.page)

    def test_04_fee_gate_and_error_state_kept(self):
        # 确认闸门 / 出片一键操作 / 异常态不被本版移除
        self.assertIn("confirmAndRender(t)", self.page)
        self.assertIn("将产生费用", self.page)
        self.assertIn("t.error_message", self.page)

    def test_05_ui_contract_kept(self):
        # 页面无原生表单标签；单选仍走共享组件
        for tag in ("<input", "<select", "<textarea"):
            self.assertNotIn(tag, self.page)
        self.assertIn("UiRadioRow", self.page)
        self.assertIn("export function UiRadioRow", self.ui)

    def test_06_backend_list_tasks_ordered_desc(self):
        src = _read("backend/imitate_video.py")
        self.assertIn("order_by(GenerationJob.created_at.desc())", src)


if __name__ == "__main__":
    unittest.main()
