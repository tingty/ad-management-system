# -*- coding: utf-8 -*-
"""V4.174 · 提交三：脚本隔离与交付证据专项（R08 / R09 / R10 / R11 / R12）。

覆盖：
- R09 共享分析行只读：两个任务共用分析脚本时创作脚本按 job_id 独立存储、互不覆盖；
- R10 revision 乐观锁：前端回传 expected_revision，冲突返回 409 语义；
- R11 C4 七个规范字段逐项进入出片提示词，旧字段仍兼容；
- R12 证据适配层只把用户资料/原片可见观察当事实，商业信息与推断进待核；
- R08 任务列表同时正确返回分析脚本与任务专属创作脚本。
"""
import asyncio
import copy
import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

import _bootstrap  # noqa: E402
import migrations  # noqa: E402
from models import GenerationJob, ImitateAnalysisScript, ImitateCreationScript  # noqa: E402


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _analysis():
    return {
        "A1": {"duration": 15, "aspect_ratio": "9:16", "resolution": "1080x1920"},
        "A4": {"shots": [
            {"index": 1, "tc_start": "00:00.0", "tc_end": "00:05.0", "duration": 5,
             "shot_size": "近景", "subject_action": "拿起设备", "camera": "推镜"},
            {"index": 2, "tc_start": "00:05.0", "tc_end": "00:15.0", "duration": 10,
             "shot_size": "中景", "subject_action": "完成一次操作", "camera": "跟拍"},
        ]},
        "A6": {"primary": "#112233", "secondary": "#445566",
               "accent": "#778899", "tone": "清爽", "light_type": "自然光"},
        "A7": {"brand": "OriginalBrand", "sales": "销量第一",
               "promotion": "买一送一", "copy": "限时半价抢购"},
        "A9": {"promise_numbers": [], "absolute_terms": [],
               "unverified_claims": [], "needs_evidence": []},
        "A10": {"why_effective": ["钩子前置"]},
    }


class _FakeLLM:
    def __init__(self, hook):
        out = {
            "C2": {"fidelity": "high", "hook": hook},
            "C3": {"shots": [
                {"visual_prompt": f"{hook}镜头一", "tc_start": 0, "tc_end": 5, "duration": 5},
                {"visual_prompt": f"{hook}镜头二", "tc_start": 5, "tc_end": 15, "duration": 10},
            ]},
            "C5": {"toggles": {"brand": True},
                   "items": [{"type": "brand", "rewritten": "NewBrand"}]},
            "C6": {"voiceover_text": "用更轻的方式开始一天"},
        }
        self.raw = "```json\n" + json.dumps(out, ensure_ascii=False) + "\n```"

    async def chat(self, system, user, **kw):
        return self.raw


def _llm_pair(hook):
    info = {"provider": "openai", "model": "text-real", "config_id": 9,
            "request_id": "req_v4174", "resolved_from": "", "source": "llm",
            "fallback": False, "role": "copy"}
    return _FakeLLM(hook), info


class TestScriptIsolation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.engine = create_engine(
            "sqlite:///" + self.tmp.name,
            connect_args={"check_same_thread": False, "timeout": 30}, future=True)
        self.Session = sessionmaker(bind=self.engine, autoflush=False,
                                    autocommit=False, future=True)
        self._p1 = mock.patch.object(migrations, "engine", self.engine)
        self._p2 = mock.patch.object(migrations, "SessionLocal", self.Session)
        self._p1.start()
        self._p2.start()
        migrations.ensure_schema()
        import imitate_creation_script as ics
        self.ics = ics
        opts = [o for o in ics.video_spec_options() if o["verification"] != "C"]
        opts = opts or ics.video_spec_options()
        self.spec, _ = ics.resolve_target_spec(SimpleNamespace(
            request_json={"target_spec_id": opts[0]["spec_id"]}))
        self.spec_id = self.spec["spec_id"]

    def tearDown(self):
        self._p2.stop()
        self._p1.stop()
        self.engine.dispose()
        if os.path.exists(self.tmp.name):
            os.unlink(self.tmp.name)

    def _db_with_analysis(self):
        db = self.Session()
        db.add(ImitateAnalysisScript(
            script_id="ias_shared", owner_id=7, owner_name="tester",
            job_id="imv_a", file_hash="hash_shared", status="analyzed",
            script_json=_analysis(), creation_json=None))
        db.commit()
        return db

    def _job(self, job_id):
        return SimpleNamespace(
            job_id=job_id, kind="imitate_video", owner_id=7, owner_name="tester",
            request_json={"target_spec_id": self.spec_id, "structure_fidelity": "high",
                          "target_duration_sec": 15, "creation_options": {}},
            result_json={"analysis_script_id": "ias_shared"},
            status="queued", stage="creation_pending", progress=50,
            error_code=None, error_stage=None, error_message=None, error_action=None,
            provider_config_id=None, provider_task_id=None, next_poll_at=None)

    def test_01_two_jobs_do_not_share_creation_row(self):
        db = self._db_with_analysis()
        job_a, job_b = self._job("imv_a"), self._job("imv_b")
        out_a = asyncio.run(self.ics.generate_and_store(db, job_a, llm_pair=_llm_pair("钩子甲")))
        out_b = asyncio.run(self.ics.generate_and_store(db, job_b, llm_pair=_llm_pair("钩子乙")))
        self.assertEqual("ok", out_a["status"])
        self.assertEqual("ok", out_b["status"])
        self.assertNotEqual(out_a["script_id"], out_b["script_id"])
        self.assertEqual("钩子甲", out_a["script_json"]["C2"]["hook"])
        self.assertEqual("钩子乙", out_b["script_json"]["C2"]["hook"])

        rows = db.query(ImitateCreationScript).filter(
            ImitateCreationScript.owner_id == 7,
            ImitateCreationScript.job_id.in_(["imv_a", "imv_b"])).all()
        self.assertEqual(2, len(rows))
        for row in rows:
            self.assertEqual("ias_shared", row.source_analysis_script_id)
            self.assertEqual(1, row.revision)
        # 分析行保持不可变：共享缓存不再承载任何任务的创作脚本。
        analysis = db.query(ImitateAnalysisScript).filter(
            ImitateAnalysisScript.script_id == "ias_shared").first()
        self.assertIsNone(analysis.creation_json)
        db.close()

    def test_02_revision_conflict_blocks_stale_save(self):
        db = self._db_with_analysis()
        job = self._job("imv_a")
        out = asyncio.run(self.ics.generate_and_store(db, job, llm_pair=_llm_pair("原始钩子")))
        job.result_json = {"analysis_script_id": "ias_shared",
                           "creation_script_id": out["script_id"]}
        self.assertEqual(1, out["revision"])

        stale = self.ics.revise_creation_script(
            db, job, patch={"C2": {"hook": "过期写入"}}, expected_revision=99)
        self.assertEqual("blocked", stale["status"])
        self.assertEqual("revision_conflict", stale["blocked"])
        self.assertEqual(1, stale["current_revision"])

        good = self.ics.revise_creation_script(
            db, job, patch={"C2": {"hook": "最新写入"}}, expected_revision=1)
        self.assertEqual("ok", good["status"])
        self.assertEqual(2, good["revision"])
        view = self.ics.get_creation_script(db, 7, out["script_id"])
        self.assertEqual(2, view["revision"])
        self.assertEqual("最新写入", view["script_json"]["C2"]["hook"])
        db.close()

    def test_03_legacy_shared_script_confirm_migrates_without_overwrite(self):
        db = self._db_with_analysis()
        valid = self.ics.normalize_creation(
            {"C5": {"toggles": {"brand": True},
                    "items": [{"type": "brand", "rewritten": "NewBrand"}]}},
            analysis=_analysis(), job=self._job("imv_a"), spec=self.spec)
        analysis = db.query(ImitateAnalysisScript).filter(
            ImitateAnalysisScript.script_id == "ias_shared").first()
        analysis.creation_json = {"status": "ready", "script_json": valid,
                                  "meta_json": {"model": "old-model"}}
        db.commit()
        before = copy.deepcopy(analysis.creation_json)

        job = self._job("imv_a")
        job.result_json = {"analysis_script_id": "ias_shared",
                           "creation_script_id": "ias_shared"}
        out = self.ics.confirm_creation_script(db, job, fee_ack=True)
        self.assertEqual("ok", out["status"])
        self.assertEqual(before, analysis.creation_json)

        dedicated = db.query(ImitateCreationScript).filter(
            ImitateCreationScript.job_id == "imv_a").first()
        self.assertIsNotNone(dedicated)
        self.assertTrue(dedicated.creation_json["meta_json"]["legacy_shared_needs_review"])

        # 幂等键锚定分析脚本 ID：从旧共享行迁到专属行后重复确认也命中同一把锁。
        job.result_json = {"analysis_script_id": "ias_shared",
                           "creation_script_id": out["script_id"]}
        again = self.ics.confirm_creation_script(db, job, fee_ack=True)
        self.assertTrue(again.get("idempotent"))
        self.assertEqual(out["idempotency_key"], again["idempotency_key"])
        db.close()

    def test_04_list_tasks_reads_analysis_and_creation_independently(self):
        db = self._db_with_analysis()
        out_a = asyncio.run(self.ics.generate_and_store(
            db, self._job("imv_a"), llm_pair=_llm_pair("甲镜头脚本")))
        out_b = asyncio.run(self.ics.generate_and_store(
            db, self._job("imv_b"), llm_pair=_llm_pair("乙镜头脚本")))
        for jid, out in (("imv_a", out_a), ("imv_b", out_b)):
            db.add(GenerationJob(
                job_id=jid, kind="imitate_video", owner_id=7, status="queued",
                stage="awaiting_confirm", request_json={},
                result_json={"analysis_script_id": "ias_shared",
                             "creation_script_id": out["script_id"]}))
        db.commit()

        import imitate_video as iv
        views = iv.list_tasks(db, SimpleNamespace(id=7))
        by_job = {v["job_id"]: v for v in views}
        self.assertEqual("甲镜头脚本", by_job["imv_a"]["creation_script_json"]["C2"]["hook"])
        self.assertEqual("乙镜头脚本", by_job["imv_b"]["creation_script_json"]["C2"]["hook"])
        for jid in ("imv_a", "imv_b"):
            self.assertEqual("15", str(by_job[jid]["analysis_script_json"]["A1"]["duration"]))
        db.close()

    def test_05_new_table_present(self):
        db = self.Session()
        row = db.execute(text(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name='imitate_creation_script'")).first()
        self.assertIsNotNone(row)
        db.close()


class TestEvidenceAndPrompt(unittest.TestCase):
    def test_06_evidence_adapter_separates_facts_and_claims(self):
        from imitate_creative_brief import creation_evidence_adapter
        ctx = {
            "source": "mixed",
            "user_facts": [{"kind": "brand", "value": "UserBrand"}],
            "observed_facts": [{"value": "画面可见白色杯体", "visibility": "observed"}],
            "claims_needing_review": [{"value": "原片销量第一",
                                       "visibility": "reference_commercial"}],
            "warnings": ["原片商业信息不自动成为新片事实"],
        }
        out = creation_evidence_adapter(ctx)
        self.assertEqual("", out["product"])
        self.assertIn("UserBrand", out["facts"])
        self.assertIn("画面可见白色杯体", out["facts"])
        self.assertNotIn("原片销量第一", out["facts"])
        self.assertIn("原片销量第一", out["assumptions"])
        self.assertIn("原片销量第一", out["needs_evidence"])
        self.assertEqual("creation_context", out["evidence_chain"][0]["kind"])

    def test_07_c4_seven_fields_in_render_prompt(self):
        import imitate_render as ir
        script = {
            "C1": {"platform": "Meta", "target_aspect": "9:16", "ad_product": "Reels"},
            "C2": {"fidelity": "high", "hook": "钩子", "cta": "立即下载"},
            "C3": {"shots": [{"index": 1, "tc_start": 0, "tc_end": 3,
                              "duration": 3, "visual_prompt": "镜头一", "keep": True}]},
            "C4": {"primary": "#111111", "secondary": "#222222", "accent": "#333333",
                   "tone": "清爽", "light_type": "自然光",
                   "brand_color_correction": "品牌蓝校正", "style_note": "纪实"},
            "C5": {"items": []}, "C6": {"voiceover_text": ""},
            "C7": {"blocking_issues": []},
        }
        row = SimpleNamespace(creation_json={
            "status": "confirmed", "script_json": script,
            "meta_json": {"status": "confirmed", "idempotency_key": "k1",
                          # V4.174/R12：出片只读冻结的完整创作上下文。
                          "creation_context": {"source": "user_brief",
                                               "user_facts": [{"value": "UserBrand"}],
                                               "observed_facts": [],
                                               "claims_needing_review": []}},
        }, script_json={"A1": {"product": "TestApp"}})
        job = SimpleNamespace(
            job_id="imv_1", owner_id=1,
            result_json={"analysis_script_id": "a1", "creation_script_id": "c1"},
            request_json={"target_platform": "Meta", "target_aspect_ratio": "9:16",
                          "target_duration_sec": 3, "language": "zh"})
        db = mock.Mock()
        with mock.patch.object(ir.ics, "_resolve_creation_source", return_value=(row, False)), \
             mock.patch.object(ir.ics, "_analysis_row", return_value=row), \
             mock.patch.object(ir, "repair_video_text",
                               side_effect=lambda p, a, o, l: (p, {"status": "ok"}, 0)), \
             mock.patch.object(ir, "audit_video_plan", return_value={"status": "ok"}):
            out = ir.build_render_snapshot(db, job)
        self.assertEqual("ok", out["status"])
        expected = {"primary": "主色", "secondary": "辅色", "accent": "点缀色",
                    "tone": "色调", "light_type": "光线类型",
                    "brand_color_correction": "品牌色校正", "style_note": "风格说明"}
        for key, label in expected.items():
            self.assertIn(f"{label}({key})=", out["prompt"])
        self.assertNotIn("产品：模仿创作视频重构", out["prompt"])
        self.assertIn("产品事实来源：user_brief", out["prompt"])


class TestFrontendAndApiContract(unittest.TestCase):
    def test_08_revision_saved_on_every_patch(self):
        page = _read("frontend/src/pages/ImitateVideo.tsx")
        api = _read("frontend/src/api.ts")
        router = _read("backend/routers.py")
        self.assertIn("expected_revision", api)
        self.assertIn("creation?.revision ?? null", page)
        self.assertIn("savingCreation", page)
        self.assertIn("revision_conflict", page)
        self.assertIn("expected_revision", router)
        self.assertIn("HTTPException(409, detail={", router)

    def test_09_render_uses_dedicated_creation_source(self):
        bridge = _read("backend/imitate_render.py")
        self.assertIn("ics._resolve_creation_source(db, job, rid)", bridge)
        self.assertIn("creation_evidence_adapter", bridge)
        self.assertNotIn("lexicon = build_lexicon(analysis, plan, {})", bridge)


if __name__ == "__main__":
    unittest.main(verbosity=2)
