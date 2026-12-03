# -*- coding: utf-8 -*-
"""V4.181 · 模仿创作视频：脚本预检与自动修复（script doctor）。

为什么需要这一层
----------------
从 V4.177 到 V4.180，用户连续撞到四道出片闸门（4 段时码 / 时长合计 /
运镜角度数字 / 策划文案长度），每一道都是「生成时不校验、出片时才拦」，
导致「修一个撞下一个」。这些修复器（normalize_timeline_to_target /
repair_video_plan / repair_video_text）其实早就存在，但只在出片桥接
build_render_snapshot 里临时生效，脚本生成阶段从未跑过。

本模块把这些确定性修复**前移到脚本落库前**，并统一分类处置，让新任务
从源头就是可出片脚本。三处共用同一口径：
  1) 生成出口 generate_and_store —— 修复后写回脚本，内容类问题自动重生成；
  2) 确认入口 confirm_creation_script —— 存量脚本确认前兜底修复；
  3) 出片桥接（V4.182）—— 存量已确认脚本出片前只读修复（不改库、不改幂等键）。

红线（不可越过）
----------------
* 只做**确定性修复**：时长归一、删掉无证据数字句、修正错拼/截断文字。
  修复前后画面结构、镜头数量、结构角色、品牌合规语义不变。
* 「真实无证据数字 / 上屏品牌违规 / 绝对化用语 / 逐字复制」不自动放行，
  而是归入 REGENERATE：让文案模型重新生成合规脚本，最多 N 次；
  仍失败则如实标记 creation_failed，绝不静默当成可出片。
* 配置 / 建单参数问题（视频模型未就绪、目标时长缺失、分析脚本缺失）
  归入 BLOCK：不是脚本能修的，给精确人工动作，不重生成、不放行。
* 纯函数：不写库、不调模型、不设置任何 provider 字段、不产生费用。
"""
from __future__ import annotations

import copy
import re
from typing import Any, Optional

DOCTOR_VERSION = "imitate-doctor/1.0"

# 处置动作
ACTION_FIXED = "auto_fixed"       # 已确定性修复，写入脚本
ACTION_REGENERATE = "regenerate"  # 脚本内容问题，需文案模型重新生成
ACTION_BLOCK = "block"            # 环境/配置/建单问题，需人工，不动脚本

# 终检项 → 处置分类
_REGENERATE_CODES = {
    "EVIDENCE_NUMBER",       # 数字在原文找不到（真实商业数字，非角度）
    "EVIDENCE_QUALIFIER",    # 缺限定词
    "TEXT_BLOCK",            # 上屏文字不可读/错拼/未批准且修不掉
    "COMPLIANCE_BLOCK",      # C7 合规红线（逐字复制/绝对化/承诺数字）
    "FIDELITY_MISMATCH",     # 脚本结构不符合所选档位
    "NO_SHOTS",              # 无可出片镜头
    "TIMELINE_UNPARSABLE",   # 时码不可解析且归一修不掉
    "TIMELINE_NONPOSITIVE",  # 时长非正/倒挂
}
_BLOCK_CODES = {
    "NO_ANALYSIS",           # 未挂载分析脚本
    "NO_TARGET_DURATION",    # 建单未冻结目标时长
    "VIDEO_MODEL_NOT_READY", # 视频模型未就绪（由调用端点判定，不在此模块）
}


def _plan_from_script(script: dict) -> dict:
    """构造最小 plan，只含数字/文字审计关心的字段（与 build_render_snapshot 同构）。"""
    c2 = script.get("C2") or {}
    shots = [s for s in ((script.get("C3") or {}).get("shots") or [])
             if isinstance(s, dict) and s.get("keep") is not False]
    return {
        "hook": str(c2.get("hook") or ""),
        "cta": str(c2.get("cta") or ""),
        "shots": [
            {"visual": str(s.get("visual_prompt") or ""), "vo": ""}
            for s in shots
        ],
    }


def _apply_plan_to_script(script: dict, plan: dict) -> dict:
    """把审计 plan 的修复写回脚本副本（只写审计字段，其余结构不动）。"""
    out = copy.deepcopy(script)
    c2 = out.get("C2") or {}
    if str(plan.get("hook") or ""):
        c2["hook"] = plan["hook"]
    if str(plan.get("cta") or ""):
        c2["cta"] = plan["cta"]
    live = [s for s in ((out.get("C3") or {}).get("shots") or [])
            if isinstance(s, dict) and s.get("keep") is not False]
    for shot, fixed in zip(live, (plan.get("shots") or [])):
        if isinstance(fixed, dict) and "visual" in fixed:
            shot["visual_prompt"] = fixed["visual"]
    return out


def _evidence_analysis(script: dict, analysis: dict, req: dict, meta: Optional[dict]) -> dict:
    """与出片桥接同源的证据快照：优先用脚本冻结的创作上下文，缺失时现场重建。"""
    from imitate_creative_brief import creation_evidence_adapter, resolve_creation_context
    ctx = meta.get("creation_context") if isinstance(meta, dict) else None
    has_facts = (isinstance(ctx, dict) and any(
        k in ctx for k in ("user_facts", "observed_facts", "claims_needing_review")))
    if not has_facts:
        ctx = resolve_creation_context(req.get("product_brief"),
                                       analysis if isinstance(analysis, dict) else None)
    return creation_evidence_adapter(ctx)


def _user_selling_points(req: Optional[dict], meta: Optional[dict]) -> list[str]:
    """只取用户主动提供的卖点，不含原片观察/推断，避免无简报任务被误判。"""
    ctx = meta.get("creation_context") if isinstance(meta, dict) else None
    facts = ctx.get("user_facts") if isinstance(ctx, dict) else None
    points: list[str] = []
    for f in facts if isinstance(facts, list) else []:
        if isinstance(f, dict) and str(f.get("kind") or "") == "selling_point" and f.get("value"):
            points.append(str(f["value"])[:160])
    if not points:
        brief = (req or {}).get("product_brief") or {}
        if isinstance(brief, dict):
            points = [str(x) for x in (brief.get("selling_points") or []) if str(x).strip()]
    return points


def _quality_warnings(script: dict, req: Optional[dict], meta: Optional[dict]) -> list[dict]:
    """V4.184：内容质量提示（不阻断、不自动放行；仅随 Doctor 快照留痕）。"""
    from imitate_creative_brief import parse_timecode, narrative_coverage, NARRATIVE_ROLES
    warnings: list[dict] = []
    shots = [s for s in ((script.get("C3") or {}).get("shots") or [])
             if isinstance(s, dict) and s.get("keep") is not False]
    for s in shots:
        idx = int(s.get("index") or 0) or shots.index(s) + 1
        try:
            dur = float(parse_timecode(s.get("duration") or 0))
        except (TypeError, ValueError):
            dur = 0.0
        has_motion = any(str(s.get(k) or "").strip() for k in
                         ("camera", "movement_path", "transition"))
        if not has_motion and dur > 6:
            warnings.append({"code": "STATIC_SHOT_TOO_LONG", "shot": idx,
                             "detail": f"第 {idx} 镜 {dur:g}s 无运镜/主体动作，超过 6 秒静态镜上限"})
        elif not has_motion:
            warnings.append({"code": "MISSING_SHOT_MOTION", "shot": idx,
                             "detail": f"第 {idx} 镜未标注运镜或主体动作"})
    points = _user_selling_points(req, meta)
    if points:
        visuals = " ".join(str(s.get("visual_prompt") or "") for s in shots)
        covered = False
        for p in points:
            tokens = [t for t in re.split(r"[\s,，、；;。·（）()]+", p) if len(t) >= 2]
            if any(str(t) in visuals for t in tokens[:5]):
                covered = True
                break
        if not covered:
            warnings.append({"code": "SELLING_POINT_NOT_COVERED", "shot": 0,
                             "detail": "用户提供的主推卖点没有专属镜头承接"})
    missing = [r for r in NARRATIVE_ROLES if r not in narrative_coverage(script)]
    if missing and shots:
        warnings.append({"code": "NARRATIVE_ROLES_INCOMPLETE", "shot": 0,
                         "detail": "五段叙事角色缺失：" + "、".join(missing)})
    return warnings


def preflight_script(script: Optional[dict], *, analysis: Optional[dict] = None,
                     req: Optional[dict] = None, meta: Optional[dict] = None,
                     target_duration_sec: int = 0,
                     regen_attempts: int = 0) -> dict:
    """脚本落库前的确定性预检 + 自动修复。纯函数，不改入参。

    返回：
      {
        "script": 修复后的脚本副本（深拷贝；入参非 dict 时原样返回）,
        "status": "ok" | "fixed" | "needs_regenerate" | "blocked",
        "fixed": [{"code","detail"}],    # 已自动修复项
        "issues": [{"code","action","reason"}],  # 未解决项
        "regen_hints": [str],            # 给文案模型重生成的中文修正指令
        "regen_attempts": int,
        "doctor_version": str,
      }
    """
    req = req or {}
    analysis = analysis or {}
    if not isinstance(script, dict):
        return {"script": script, "status": "blocked", "fixed": [],
                "issues": [{"code": "SCRIPT_NOT_OBJECT", "action": ACTION_BLOCK,
                            "reason": "脚本不是合法对象"}],
                "regen_hints": [], "regen_attempts": regen_attempts,
                "quality_warnings": [], "doctor_version": DOCTOR_VERSION}

    out = copy.deepcopy(script)
    fixed: list[dict] = []
    issues: list[dict] = []
    regen_hints: list[str] = []

    # ---- 阶段 0：前置阻断项（不是脚本能修的）----
    target = int(target_duration_sec or req.get("target_duration_sec")
                  or (out.get("C1") or {}).get("target_duration_sec") or 0)
    if target <= 0:
        issues.append({"code": "NO_TARGET_DURATION", "action": ACTION_BLOCK,
                       "reason": "建单未冻结目标时长，不能让模型自行填充"})
    if not analysis:
        issues.append({"code": "NO_ANALYSIS", "action": ACTION_BLOCK,
                       "reason": "缺少原片分析脚本 A1–A10，无法核对创作依据"})

    # ---- 阶段 1：确定性自动修复 ① 时长归一 ----
    from imitate_creative_brief import normalize_timeline_to_target
    if target > 0:
        normalized, changed = normalize_timeline_to_target(out, target)
        if changed:
            out = normalized
            fixed.append({"code": "TIMELINE_NORMALIZED",
                          "detail": f"逐镜时间轴已按比例缩放到目标 {target}s"})

    # ---- 阶段 2：证据快照 + 最小 plan ----
    ev = _evidence_analysis(out, analysis, req, meta)
    plan = _plan_from_script(out)
    try:
        from brand_lexicon import build_lexicon
        lexicon = build_lexicon(ev, plan, {})
    except Exception:
        lexicon = {}

    # ---- 阶段 3：确定性自动修复 ② 数字证据（删无证据数字句）----
    try:
        from video_claims import repair_video_plan, audit_video_plan
        repaired_plan, _claim_audit, n_claim = repair_video_plan(plan, ev, product="")
        if n_claim:
            out = _apply_plan_to_script(out, repaired_plan)
            plan = _plan_from_script(out)
            fixed.append({"code": "CLAIM_REPAIRED",
                          "detail": f"已保守移除 {n_claim} 处无原文依据的数字表述"})
    except Exception as exc:  # 修复器异常不当成功，交给终检如实报错
        issues.append({"code": "CLAIM_REPAIR_ERROR", "action": ACTION_REGENERATE,
                       "reason": f"数字证据修复器异常：{type(exc).__name__}"})

    # ---- 阶段 4：确定性自动修复 ③ 文字（错拼/截断/乱码）----
    try:
        from video_text_guard import repair_video_text
        repaired_plan, _text_guard, n_text = repair_video_text(plan, ev, {}, lexicon)
        if n_text:
            out = _apply_plan_to_script(out, repaired_plan)
            plan = _plan_from_script(out)
            fixed.append({"code": "TEXT_REPAIRED",
                          "detail": f"已保守修正 {n_text} 处上屏文字问题"})
    except Exception as exc:
        issues.append({"code": "TEXT_REPAIR_ERROR", "action": ACTION_REGENERATE,
                       "reason": f"文字修复器异常：{type(exc).__name__}"})

    # ---- 阶段 5：终检（与确认/出片同口径）----
    from imitate_creative_brief import validate_timeline, validate_migration
    if target > 0:
        for code in validate_timeline(out, target, strict_total=True):
            c = str(code).split(":")[0]
            if c in _REGENERATE_CODES or c.startswith("TIMELINE_"):
                issues.append({"code": c, "action": ACTION_REGENERATE,
                               "reason": _timeline_reason(c)})
    # 合规红线（C7）
    blocking = list(((out.get("C7") or {}).get("blocking_issues") or []))
    for b in blocking:
        issues.append({"code": "COMPLIANCE_BLOCK", "action": ACTION_REGENERATE,
                       "reason": f"合规红线未消除：{str(b)[:60]}"})
    # fidelity 档位
    fidelity = str((out.get("C2") or {}).get("fidelity") or "")
    if (out.get("C2") or {}).get("fidelity_rules") and validate_migration(out, fidelity):
        issues.append({"code": "FIDELITY_MISMATCH", "action": ACTION_REGENERATE,
                       "reason": f"脚本结构不符合所选档位 {fidelity or '未指定'}"})
    # 数字证据终检
    try:
        final_claim = audit_video_plan(plan, ev)
        for v in final_claim.get("violations") or []:
            if v.get("type") == "unsupported_number":
                issues.append({"code": "EVIDENCE_NUMBER", "action": ACTION_REGENERATE,
                               "reason": str(v.get("reason") or "数字无证据")[:120]})
            elif v.get("type") == "missing_qualifier":
                issues.append({"code": "EVIDENCE_QUALIFIER", "action": ACTION_REGENERATE,
                               "reason": str(v.get("reason") or "缺少限定词")[:120]})
    except Exception:
        pass
    # 文字终检
    try:
        from video_text_guard import audit_video_text
        final_text = audit_video_text(plan, ev, {}, lexicon)
        for v in final_text.get("violations") or []:
            if v.get("severity") == "block":
                issues.append({"code": "TEXT_BLOCK", "action": ACTION_REGENERATE,
                               "reason": f"{v.get('field')}：{str(v.get('reason') or '')[:100]}"})
    except Exception:
        pass

    # ---- 阶段 6：内容质量提示（V4.184，不阻断、不自动放行）----
    quality_warnings = _quality_warnings(out, req, meta)

    # ---- 阶段 7：去重 + 生成重生成修正指令 ----
    seen: set[str] = set()
    uniq: list[dict] = []
    for it in issues:
        key = (it["code"], it["reason"][:40])
        if key in seen:
            continue
        seen.add(key)
        uniq.append(it)
    issues = uniq
    regen_hints = [
        "上一版脚本未通过自动预检，请据此重新生成合规脚本 C1–C8（只输出 JSON）："
    ]
    for it in issues:
        if it["action"] == ACTION_REGENERATE:
            regen_hints.append(f"- {it['code']}：{it['reason']}")
    if len(regen_hints) == 1:
        regen_hints = []

    has_block = any(i["action"] == ACTION_BLOCK for i in issues)
    has_regen = any(i["action"] == ACTION_REGENERATE for i in issues)
    # 只有本来就需要重生成时才把质量提示塞进修正指令，避免无简报任务被迫重生成。
    if has_regen and quality_warnings:
        regen_hints.append("- 同时修正内容质量提示：" +
                           "；".join(str(w["code"]) for w in quality_warnings[:4]))
    if has_block:
        status = "blocked"
    elif has_regen:
        status = "needs_regenerate"
    elif fixed:
        status = "fixed"
    else:
        status = "ok"

    return {
        "script": out, "status": status, "fixed": fixed, "issues": issues,
        "regen_hints": regen_hints, "regen_attempts": regen_attempts,
        "quality_warnings": quality_warnings,
        "doctor_version": DOCTOR_VERSION,
    }


def _timeline_reason(code: str) -> str:
    return {
        "NO_SHOTS": "脚本没有可出片镜头",
        "TIMELINE_UNPARSABLE": "逐镜时码不可解析",
        "TIMELINE_NONPOSITIVE": "逐镜时长非正或时间轴倒挂",
        "TIMELINE_TOTAL_MISMATCH": "逐镜合计与目标时长不一致",
        "TIMELINE_END_MISMATCH": "末镜终点与目标时长不一致",
        "TIMELINE_START_NOT_ZERO": "首镜起点不是 0",
        "TIMELINE_OVERLAP": "镜头时间轴重叠",
        "TIMELINE_GAP": "镜头时间轴存在空隙",
    }.get(code, f"时间轴问题：{code}")


def doctor_summary(result: dict) -> dict:
    """给 meta 落库的精简快照（可追溯本次出片/确认做过哪些自动修复）。"""
    return {
        "version": str(result.get("doctor_version") or DOCTOR_VERSION),
        "status": str(result.get("status") or ""),
        "fixed": [str(x.get("code") or "") for x in (result.get("fixed") or [])],
        "issues": [{"code": str(x.get("code") or ""),
                    "action": str(x.get("action") or ""),
                    "reason": str(x.get("reason") or "")[:120]}
                   for x in (result.get("issues") or [])],
        "regen_attempts": int(result.get("regen_attempts") or 0),
        "quality_warnings": [{"code": str(w.get("code") or ""),
                              "shot": int(w.get("shot") or 0),
                              "detail": str(w.get("detail") or "")[:160]}
                             for w in (result.get("quality_warnings") or [])],
    }
