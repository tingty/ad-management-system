# -*- coding: utf-8 -*-
"""V4.181 · 模仿创作视频：脚本预检与自动修复前移（script doctor）。

核心断言：
1. doctor 把「确定性修复」从出片桥接前移到生成出口——时长合计、无证据数字、
   可修文字在落库前就修好，新任务不再逐道撞闸门。
2. 问题按严重度分三类：auto_fixed（已修）/ regenerate（内容类重生成）/
   block（环境配置类人工）。
3. 红线不放行：真实无证据数字、合规红线、fidelity 不符不静默通过，
   归入 needs_regenerate 并给出中文修正指令。
4. 生成出口复用 doctor：确定性修复写回脚本、meta 冻结 preflight_status。
5. 纯函数：不改入参、不写库、不调模型。
"""
import copy
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))


def _script(*, duration_sec=15, total=15.0, hook="", visual="产品外观展示", c7=None,
            fidelity="high", visual2="第二镜产品细节展示"):
    """构造一份结构完整的 C1–C8 脚本；total 为逐镜 duration 之和（测试时长归一）。"""
    from imitate_creative_brief import fidelity_rules, migration_plan, format_timecode
    half = round(total / 2, 2)
    last = round(total - half, 2)
    rules = fidelity_rules(fidelity)
    plan = migration_plan(fidelity, None, None)
    shots = [
        {"index": 1, "tc_start": "00:00:00:00", "tc_end": format_timecode(half),
         "duration": half, "visual_prompt": visual, "keep": True,
         "structure_role": rules["structure_role"]},
        {"index": 2, "tc_start": format_timecode(half), "tc_end": format_timecode(total),
         "duration": last, "visual_prompt": visual2, "keep": True,
         "structure_role": rules["structure_role"]},
    ]
    return {
        "C1": {"target_duration_sec": duration_sec, "target_aspect": "9:16"},
        "C2": {"fidelity": fidelity, "fidelity_rules": rules, "migration_plan": plan,
               "hook": hook, "cta": "",
               "shots": [{"index": s["index"], "duration": s["duration"],
                          "structure_role": s["structure_role"]} for s in shots]},
        "C3": {"shots": shots},
        "C4": {"primary": "#fff"},
        "C5": {"toggles": {}, "items": []},
        "C6": {"subtitles": [], "voiceover_text": ""},
        "C7": {"blocking_issues": list(c7 or []), "product_claim_boundary": "纯结构演绎"},
        "C8": {"estimated_cost": {"amount": 1.2, "currency": "CNY"}, "model_usage": "copy"},
    }


def _ctx_facts():
    return {
        "source": "reference_video",
        "user_facts": [], "observed_facts": [], "claims_needing_review": [],
        "warnings": [], "source_refs": {},
    }


class TestScriptDoctorPure(unittest.TestCase):
    def test_timeline_normalized_is_auto_fixed(self):
        """时长合计 34.9s、目标 15s → 自动归一，status=fixed，不改入参。"""
        from imitate_script_doctor import preflight_script
        s = _script(duration_sec=15, total=34.9)
        before = copy.deepcopy(s)
        r = preflight_script(s, analysis={"A6": {}}, req={"target_duration_sec": 15},
                             meta={"creation_context": _ctx_facts()}, target_duration_sec=15)
        self.assertEqual("fixed", r["status"], r["issues"])
        self.assertTrue(any(x["code"] == "TIMELINE_NORMALIZED" for x in r["fixed"]))
        self.assertAlmostEqual(15.0, sum(x["duration"] for x in r["script"]["C3"]["shots"]), places=2)
        self.assertEqual(before, s, "doctor 不得修改入参脚本")

    def test_aligned_script_is_ok_no_fix(self):
        from imitate_script_doctor import preflight_script
        s = _script(duration_sec=15, total=15.0)
        r = preflight_script(s, analysis={"A6": {}}, req={"target_duration_sec": 15},
                             meta={"creation_context": _ctx_facts()}, target_duration_sec=15)
        self.assertEqual("ok", r["status"], r["issues"])
        self.assertEqual([], r["fixed"])
        self.assertEqual([], r["regen_hints"])

    def test_unsupported_number_is_auto_removed_not_passed(self):
        """真实无证据商业数字（5折/5星）不自动放行：确定性删句后脚本不再含该承诺。"""
        from imitate_script_doctor import preflight_script
        s = _script(duration_sec=15, total=15.0,
                    visual="画面展示限时5折优惠并标注好评5星；产品外观在晨光下呈现")
        r = preflight_script(s, analysis={"A6": {}}, req={"target_duration_sec": 15},
                             meta={"creation_context": _ctx_facts()}, target_duration_sec=15)
        fixed_codes = [x["code"] for x in r["fixed"]]
        self.assertIn("CLAIM_REPAIRED", fixed_codes, r["issues"])
        self.assertNotIn("5折", r["script"]["C3"]["shots"][0]["visual_prompt"])
        self.assertNotIn("5星", r["script"]["C3"]["shots"][0]["visual_prompt"])
        # 无 finally 未修问题：数字句被删后终检通过
        self.assertNotIn("needs_regenerate", r["status"])

    def test_angle_number_is_not_regenerate(self):
        """运镜角度 ~5° 是几何参数（V4.179 已剔除），不应触发重生成。"""
        from imitate_script_doctor import preflight_script
        s = _script(duration_sec=15, total=15.0, visual="镜头轻微顺时针旋转 ~5° 后定格")
        r = preflight_script(s, analysis={"A6": {}}, req={"target_duration_sec": 15},
                             meta={"creation_context": _ctx_facts()}, target_duration_sec=15)
        self.assertNotEqual("needs_regenerate", r["status"], r["issues"])

    def test_compliance_redline_is_regenerate(self):
        """C7 合规红线（绝对化用语）不静默通过，归入 regenerate。"""
        from imitate_script_doctor import preflight_script
        s = _script(duration_sec=15, total=15.0, c7=["ABSOLUTE_TERM_UNREMOVED"])
        r = preflight_script(s, analysis={"A6": {}}, req={"target_duration_sec": 15},
                             meta={"creation_context": _ctx_facts()}, target_duration_sec=15)
        self.assertEqual("needs_regenerate", r["status"])
        self.assertTrue(any(x["code"] == "COMPLIANCE_BLOCK" for x in r["issues"]))

    def test_no_target_duration_is_block(self):
        from imitate_script_doctor import preflight_script
        s = _script(duration_sec=0, total=15.0)
        r = preflight_script(s, analysis={"A6": {}}, req={}, meta={}, target_duration_sec=0)
        self.assertEqual("blocked", r["status"])
        self.assertTrue(any(x["code"] == "NO_TARGET_DURATION" and x["action"] == "block"
                            for x in r["issues"]))

    def test_no_analysis_is_block(self):
        from imitate_script_doctor import preflight_script
        s = _script(duration_sec=15, total=15.0)
        r = preflight_script(s, analysis={}, req={"target_duration_sec": 15},
                             meta={"creation_context": _ctx_facts()}, target_duration_sec=15)
        self.assertTrue(any(x["code"] == "NO_ANALYSIS" for x in r["issues"]))

    def test_doctor_summary_shape(self):
        from imitate_script_doctor import preflight_script, doctor_summary
        r = preflight_script(_script(total=34.9), analysis={"A6": {}},
                             req={"target_duration_sec": 15},
                             meta={"creation_context": _ctx_facts()}, target_duration_sec=15)
        d = doctor_summary(r)
        self.assertIn("version", d)
        self.assertIn("fixed", d)
        self.assertIn("status", d)


class TestDoctorVersionWiring(unittest.TestCase):
    def test_generate_wires_doctor(self):
        src = open(os.path.join(ROOT, "backend", "imitate_creation_script.py"), encoding="utf-8").read()
        self.assertIn("from imitate_script_doctor import preflight_script", src)
        self.assertIn("meta[\"script_doctor\"]", src)
        self.assertIn("needs_regenerate", src)

    def test_confirm_wires_doctor(self):
        src = open(os.path.join(ROOT, "backend", "imitate_creation_script.py"), encoding="utf-8").read()
        self.assertIn("preflight_script(script, analysis=_analysis", src)

    def test_no_provider_payment_field_in_doctor(self):
        src = open(os.path.join(ROOT, "backend", "imitate_script_doctor.py"), encoding="utf-8").read()
        self.assertNotIn("provider_task_id", src)
        self.assertNotIn("idempotency_key", src.split("def preflight_script")[1].split("def _timeline_reason")[0])


if __name__ == "__main__":
    unittest.main()
