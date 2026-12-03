# -*- coding: utf-8 -*-
"""V4.182 · 模仿创作视频：出片一键闭环（自动修复 + 结构化重试指引）。

核心断言：
1. render 失败时端点尝试 repair_confirmed_script 自动修复，沿用幂等键不重复扣费。
2. repair_confirmed_script 只修已确认脚本、只做确定性修复，内容类问题不静默放行。
3. 幂等键红线：修复前后 idempotency_key / C8.idempotency_key 不变（不产生新扣费）。
4. 结构化 detail 带 retry_action / blocked / auto_fixable，前端据此给可执行动作。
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


def _ctx_facts():
    return {"source": "reference_video", "user_facts": [], "observed_facts": [],
            "claims_needing_review": [], "warnings": [], "source_refs": {}}


def _confirmed_script(*, total=34.9, target=15):
    from imitate_creative_brief import fidelity_rules, migration_plan, format_timecode
    half = round(total / 2, 2)
    rules = fidelity_rules("high")
    plan = migration_plan("high", None, None)
    shots = [
        {"index": 1, "tc_start": "00:00:00:00", "tc_end": format_timecode(half),
         "duration": half, "visual_prompt": "产品外观在晨光下呈现", "keep": True,
         "structure_role": rules["structure_role"]},
        {"index": 2, "tc_start": format_timecode(half), "tc_end": format_timecode(total),
         "duration": round(total - half, 2), "visual_prompt": "第二镜产品细节", "keep": True,
         "structure_role": rules["structure_role"]},
    ]
    return {
        "C1": {"target_duration_sec": target, "target_aspect": "9:16"},
        "C2": {"fidelity": "high", "fidelity_rules": rules, "migration_plan": plan,
               "hook": "静态展示产品外观", "cta": "",
               "shots": [{"index": s["index"], "duration": s["duration"],
                          "structure_role": s["structure_role"]} for s in shots]},
        "C3": {"shots": shots},
        "C4": {"primary": "#fff"}, "C5": {"toggles": {}, "items": []},
        "C6": {"subtitles": [], "voiceover_text": ""},
        "C7": {"blocking_issues": [], "product_claim_boundary": "纯结构演绎"},
        "C8": {"estimated_cost": {"amount": 1.2, "currency": "CNY"},
               "model_usage": "copy", "idempotency_key": "ORIGINAL_KEY"},
    }


class TestRepairConfirmedScript(unittest.TestCase):
    def _job(self):
        return SimpleNamespace(
            job_id="imv_x", owner_id=1,
            result_json={"analysis_script_id": "a1", "creation_script_id": "c1"},
            request_json={"target_duration_sec": 15},
        )

    def test_unconfirmed_script_is_rejected(self):
        import imitate_creation_script as ics
        job = self._job()
        row = SimpleNamespace(creation_json={
            "status": "ready", "script_json": _confirmed_script(),
            "meta_json": {"status": "ready"}})
        db = mock.Mock()
        with mock.patch.object(ics, "_resolve_creation_source", return_value=(row, False)):
            r = ics.repair_confirmed_script(db, job)
        self.assertEqual("blocked", r["status"])
        self.assertIn("确认", r["reason"])

    def test_idempotency_key_preserved_after_repair(self):
        """红线：时长归一修复后，幂等键必须原样保留（不产生新扣费）。"""
        import imitate_creation_script as ics
        job = self._job()
        script = _confirmed_script(total=34.9, target=15)
        row = SimpleNamespace(source_analysis_script_id="a1", creation_json={
            "status": "confirmed", "script_json": script,
            "meta_json": {"status": "confirmed", "idempotency_key": "ORIGINAL_KEY",
                          "creation_context": _ctx_facts()}})
        db = mock.Mock()
        captured = {}

        def fake_write(db_, job_, sid, *, script, meta, status):
            captured["script"] = script
            captured["meta"] = meta
            captured["status"] = status
            return {"script_id": "c1"}

        arow = SimpleNamespace(script_json={"A6": {}, "A9": {}})
        with mock.patch.object(ics, "_resolve_creation_source", return_value=(row, False)), \
             mock.patch.object(ics, "_analysis_row", return_value=arow), \
             mock.patch.object(ics, "_write_creation_for_job", side_effect=fake_write):
            r = ics.repair_confirmed_script(db, job)
        self.assertEqual("ok", r["status"], r)
        self.assertEqual("ORIGINAL_KEY", captured["meta"]["idempotency_key"])
        self.assertEqual("ORIGINAL_KEY", captured["script"]["C8"]["idempotency_key"])
        self.assertEqual("confirmed", captured["status"])
        self.assertIn("TIMELINE_NORMALIZED", r["fixed"])

    def test_content_violation_not_auto_passed(self):
        """内容类问题（合规红线）不自动放行，返回 regenerate 指引。"""
        import imitate_creation_script as ics
        job = self._job()
        script = _confirmed_script(total=15, target=15)
        script["C7"]["blocking_issues"] = ["ABSOLUTE_TERM_UNREMOVED"]
        row = SimpleNamespace(creation_json={
            "status": "confirmed", "script_json": script,
            "meta_json": {"status": "confirmed", "idempotency_key": "ORIGINAL_KEY",
                          "creation_context": _ctx_facts()}})
        db = mock.Mock()
        arow = SimpleNamespace(script_json={"A6": {}, "A9": {}})
        with mock.patch.object(ics, "_resolve_creation_source", return_value=(row, False)), \
             mock.patch.object(ics, "_analysis_row", return_value=arow):
            r = ics.repair_confirmed_script(db, job)
        self.assertEqual("needs_regenerate", r["status"], r)
        self.assertEqual("regenerate", r["retry_action"])


class TestRenderEndpointWiring(unittest.TestCase):
    def test_render_auto_repair_wiring(self):
        src = _read("backend/routers.py")
        self.assertIn("ics.repair_confirmed_script(db, job)", src)
        self.assertIn("auto_repair = body.get(\"auto_repair\", True)", src)
        self.assertIn("retry_action", src)

    def test_frontend_reads_structured_detail(self):
        src = _read("frontend/src/pages/ImitateVideo.tsx")
        self.assertIn("detail?.retry_action === 'regenerate'", src)
        self.assertIn("detail?.blocked === 'model_not_ready'", src)
        self.assertIn("自动修复未能解决", src)

    def test_no_new_payment_field_in_render_repair(self):
        src = _read("backend/imitate_creation_script.py")
        fn = src.split("def repair_confirmed_script")[1]
        self.assertNotIn("provider_task_id", fn)
        self.assertNotIn("provider_config_id", fn)

    def test_confirmed_status_required(self):
        src = _read("backend/imitate_creation_script.py")
        fn = src.split("def repair_confirmed_script")[1]
        self.assertIn('meta.get("status")', fn)
        self.assertIn('meta.get("idempotency_key")', fn)


if __name__ == "__main__":
    unittest.main()
