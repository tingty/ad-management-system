# -*- coding: utf-8 -*-
"""V4.148 · 模仿创作视频：创作脚本 C1–C8 + 确认闸门（不提交付费生成）。

职责：把已生成的分析脚本 A1–A10 与用户创作选项转成完整、系统、具象的创作脚本，
落 ``ImitateAnalysisScript.creation_json``；用户确认后冻结幂等键与成本预估，停在
creation_confirmed，交 V4.149 逐镜生成。本版绝不设置 provider_config_id /
provider_task_id / next_poll_at，worker 也绝不进入 _provider 提交分支。

真实模型红线：
- 复用系统统一 LLM 路由（copy 用途，必要时复用 analysis），**拒绝 Mock/Fallback**：
  调用后用 finalize_invocation 定稿，fallback 或 source!=llm 一律 unavailable。
- 端点执行严格模型门（copy 未测试通过 422）；worker 内二次校验，不臆造脚本。
- 商业信息只做「原文→改写后」对照并保持不逐字复制；承诺数字/绝对化用语阻断确认。
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Session

from models import ImitateAnalysisScript, ImitateCreationScript
from providers import get_llm_with_info, finalize_invocation
from imitate_creative_brief import (
    fidelity_rules, migration_plan, normalize_product_brief, product_claim_issues,
    shot_structure_role, validate_migration, normalize_timeline_to_target,
    narrative_role_for, NARRATIVE_ROLES,
)

FRAMEWORK_VERSION = "imitate-creation/1.3"
C_KEYS = ("C1", "C2", "C3", "C4", "C5", "C6", "C7", "C8")

# V4.168/P0-B：按真实失败原因给出可执行的唯一动作，不再把所有失败都指向「测试模型」。
def creation_error_action(reason: str) -> str:
    text = str(reason or "")
    if "回退到 Mock/Fallback" in text or "拒绝冒充真实创作脚本" in text:
        return ("文本模型回退到测试替身，不能作为真实创作脚本：请在「系统设置 → 大模型配置」"
                "完成 copy 用途模型测试（未配置时可复用已通过的 analysis）后重试")
    if "不是可解析 JSON" in text or "不是 JSON 对象" in text or "无结果" in text:
        return ("文本模型返回内容不是合法 JSON：请点「重试生成脚本」；若反复失败，"
                "请检查 copy 用途模型输出稳定性或简化创作要求后再试")
    if "模型未就绪" in text or "测试未通过" in text or "文案模型未就绪" in text:
        return "请在「系统设置 → 大模型配置」完成文案模型测试后重试（未配置时可复用已通过的 analysis）"
    if "统一模型路由失败" in text:
        return "统一模型路由失败：请检查「系统设置 → 大模型配置」的模型可用性后重试"
    if "分析脚本" in text:
        return "原片分析脚本缺失或无权访问：请重新分析原视频后再生成创作脚本"
    if "规格" in text:
        return "目标投放规格不可用：请重新选择规格后重试"
    if "调用失败" in text:
        return "文本模型调用失败：请点「重试生成脚本」；若反复失败请检查模型配置与网络"
    return "请点「重试生成脚本」；若反复失败请检查任务配置"
C_LABELS = {
    "C1": "目标规格", "C2": "结构方案", "C3": "逐镜生成指令", "C4": "风格方案",
    "C5": "商业信息方案", "C6": "字幕/话术方案", "C7": "合规标注", "C8": "生成参数",
}
COST_PER_SHOT_ESTIMATE = 0.45
COST_BASE_ESTIMATE = 0.08
ABSOLUTE_TERM_RE = re.compile(
    r"(最佳|最好|第一|唯一|全网|绝对|永久|彻底|保证|治愈|百分百|100%|顶尖|最强|史上最)",
    re.I,
)
PROMISE_NUMBER_RE = re.compile(
    r"(\d+(?:\.\d+)?\s*(?:%|％|倍|天|日|小时|个月|年|元|美元|USD|\$|€|£|人|次))", re.I)


def _uid(prefix: str = "") -> str:
    return prefix + uuid.uuid4().hex[:20]


def _s(v) -> str:
    return "" if v is None else str(v)


def _canon(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(value) -> str:
    return hashlib.sha256(_canon(value).encode("utf-8")).hexdigest()


def _as_list(value) -> list:
    if isinstance(value, list):
        return [x for x in value if isinstance(x, dict)]
    if isinstance(value, dict):
        return [value]
    return []


def _merge_dict(base: dict, value) -> dict:
    out = dict(base)
    if isinstance(value, dict):
        out.update({k: v for k, v in value.items() if k in base})
    return out


def _balanced_json_objects(text: str) -> list[str]:
    """V4.168/P1：按花括号配对切出候选 JSON 对象，兼容前后说明文字与嵌套。

    只做括号配对与字符串状态跟踪，不臆造内容；未闭合的尾部候选不返回。
    """
    out: list[str] = []
    depth = 0
    start = -1
    in_str = False
    esc = False
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            if depth > 0:
                depth -= 1
                if depth == 0 and start >= 0:
                    out.append(text[start:i + 1])
                    start = -1
    return out


def _try_repair_json(text: str) -> Optional[dict]:
    """V4.168/P1：对常见模型输出瑕疵做无损修复，仍失败返回 None。

    修复范围：尾随逗号、中文全角标点误用（仅限结构符号）、末尾多余逗号。
    不补齐被截断的 JSON（那会臆造脚本内容）。
    """
    candidate = str(text or "").strip()
    repaired = re.sub(r",\s*([}\]])", r"\1", candidate)
    for attempt in (candidate, repaired):
        try:
            data = json.loads(attempt)
            if isinstance(data, dict):
                return data
        except Exception:
            continue
    return None


def _parse_script(raw: str) -> tuple[dict, str]:
    """V4.168/P1：去围栏 → 直接解析 → 平衡花括号候选 → 无损修复。

    返回 (data, reason)；原始返回片段由 _summarize 单独脱敏留存供失败取证。
    """
    cleaned = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", str(raw or "").strip(), flags=re.I)
    candidates: list[str] = [cleaned]
    candidates.extend(_balanced_json_objects(cleaned))
    parsed: list[dict] = []
    for cand in candidates:
        data = _try_repair_json(cand)
        if isinstance(data, dict):
            parsed.append(data)
    if not parsed:
        return {}, "创作脚本不是可解析 JSON"
    # V4.168/P1：多候选时选 C1–C8 覆盖最多的对象，避免误取示例片段。
    def _score(d: dict) -> int:
        return sum(1 for k in C_KEYS if k in d) * 100 + len(d)
    return max(parsed, key=_score), ""


# ---------------------------------------------------------------------------
# C1 目标规格：前端零硬编码，唯一来源是 media_spec_library
# ---------------------------------------------------------------------------
def video_spec_options() -> list[dict]:
    """返回视频投放规格选项（稳定 spec_id + 平台/产品/比例/时长区间/核验状态）。"""
    from media_spec_library import LIBRARY, VERIFY_LABEL
    out: list[dict] = []
    seen: set[str] = set()
    for e in LIBRARY:
        if e.media != "video" or e.spec_id in seen:
            continue
        seen.add(e.spec_id)
        out.append({
            "spec_id": e.spec_id,
            "platform": e.platform,
            "ad_product": e.ad_product,
            "asset_role": e.asset_role,
            "aspect_ratios": list(e.aspect_ratios or ()),
            "sizes": list(e.sizes or ()),
            "duration_min": e.duration_min,
            "duration_max": e.duration_max,
            "verification": e.verification,
            "verification_label": VERIFY_LABEL.get(e.verification, "未标注"),
            "source_url": e.source_url,
            "note": e.note,
        })
    return out


def resolve_target_spec(job) -> tuple[dict, str]:
    """解析任务冻结的目标规格；未登记/未选择时不猜规格。"""
    import media_spec_library as msl
    req = job.request_json or {}
    sid = str(req.get("target_spec_id") or "").strip()
    if sid:
        e = msl.entry_for_spec_id(sid)
        if not e or e.media != "video":
            return {}, f"目标规格 {sid} 未在视频规格库登记"
        d = e.as_dict()
        return {"spec_id": e.spec_id, "platform": e.platform, "ad_product": e.ad_product,
                "asset_role": e.asset_role, "target_aspect": (e.aspect_ratios or [""])[0],
                "target_size": (e.sizes or [""])[0] if e.sizes else None,
                "duration_min": e.duration_min, "duration_max": e.duration_max,
                "verification": e.verification, "verification_label": d.get("verification_label") or "",
                "source_url": e.source_url, "note": e.note,
                "library_version": d.get("library_version") or ""}, ""
    platform = str(req.get("target_platform") or "").strip()
    if not platform:
        return {}, "请先选择目标投放平台与版位规格"
    aspect = str(req.get("target_aspect_ratio") or req.get("aspect_ratio") or "").strip()
    row = msl.video_target(platform, aspect, req.get("target_duration"),
                           str(req.get("target_ad_product") or ""))
    candidates = msl.entries_for(platform, "video", str(req.get("target_ad_product") or ""))
    hit = next((x for x in candidates
                if row.get("ad_product") and x.ad_product == row["ad_product"]), None)
    row["spec_id"] = hit.spec_id if hit else ""
    return row, ""


# ---------------------------------------------------------------------------
# 严格模型门：copy 未测试通过拦截；copy 未配置且 analysis 测试通过时允许复用
# ---------------------------------------------------------------------------
def creation_model_gate(db: Session) -> list[dict]:
    import workshop as cw_workshop
    st = cw_workshop.model_status(db)
    by = {i.get("usage"): i for i in st.get("items", [])}
    copy = by.get("copy") or {"usage": "copy", "label": "文案模型", "ready": False,
                              "candidates": 0, "reason": "未配置"}
    ana = by.get("analysis") or {"usage": "analysis", "label": "分析模型", "ready": False,
                                "candidates": 0, "reason": "未配置"}
    if copy.get("ready"):
        return []
    # 只有「copy 完全没有配置」才允许复用已测试通过的 analysis；
    # 已配置但测试失败的配置不能被另一用途偷偷绕过。
    if int(copy.get("candidates") or 0) == 0 and ana.get("ready"):
        return []
    missing = [copy]
    if not ana.get("ready"):
        missing.append(ana)
    return missing


def advance_after_analysis(db, job) -> dict:
    """V4.165/F05：分析完成后的统一推进入口，缓存命中与非缓存两路共用。

    只校验创作前置并把任务置到 creation_pending；绝不进入视频提交 / 付费分支。
    校验失败只标记 creation_unavailable 并写真实原因，绝不猜测或 Mock。
    """
    from models import SystemState
    from creative_tasks import _now

    req = job.request_json or {}
    if not req.get("auto_pipeline"):
        return {"ok": False, "reason": "非自动流水线任务，不需要推进"}
    try:
        gate = (db.query(SystemState)
                .filter(SystemState.key == "imitate_creation_enabled").first())
        if gate and str(gate.value) == "0":
            raise RuntimeError("创作脚本模块已关闭")
        sid = str((job.result_json or {}).get("analysis_script_id") or "")
        if not sid:
            raise RuntimeError("分析脚本未落库")
        if not req.get("target_spec_id") and not str(req.get("target_platform") or "").strip():
            raise RuntimeError("未选择媒体平台")
        missing = creation_model_gate(db)
        if missing:
            raise RuntimeError("文案模型未就绪：" + ",".join(map(str, missing)))
        job.stage, job.status = "creation_pending", "queued"
        job.progress = 50
        job.next_poll_at = _now()
        job.result_json = {**(job.result_json or {}),
                           "creation_status": "pending", "creation_cached": False}
        job.updated_at = _now()
        return {"ok": True}
    except Exception as exc:
        job.stage, job.status = "creation_unavailable", "needs_attention"
        job.error_code = job.error_stage = "CREATION_UNAVAILABLE"
        job.error_message = str(exc)[:500]
        # V4.168/P0-B：与 worker 走同一分流，避免同一失败原因出现两种误导文案。
        job.error_action = creation_error_action(str(exc)[:500])
        job.next_poll_at = None
        return {"ok": False, "reason": str(exc)[:500]}


# ---------------------------------------------------------------------------
# C1–C8 归一化：模型只负责创作表达，规格/合规/幂等字段由代码冻结
# ---------------------------------------------------------------------------
def _base_shots(analysis: dict, fidelity: str) -> list[dict]:
    src = _as_list((analysis.get("A4") or {}).get("shots"))
    out: list[dict] = []
    for i, shot in enumerate(src or [{}], start=1):
        out.append({
            "index": shot.get("index") or i,
            "tc_start": shot.get("tc_start") or "",
            "tc_end": shot.get("tc_end") or "",
            "duration": shot.get("duration") or "",
            "visual_prompt": " ".join(str(shot.get(k) or "") for k in
                                      ("shot_size", "subject_action", "shooting", "props")).strip(),
            "negative_prompt": "画面零文字、零 logo、零水印、零价格标签；额外手指、粘连手指、多余肢体、脸部漂移、重复人物、不可能动作",
            "shot_size": shot.get("shot_size") or "",
            "camera": shot.get("camera") or "",
            "movement_path": shot.get("movement_path") or "",
            "transition": shot.get("transition") or "",
            "first_frame_ref": "",
            "keep": True,
            # V4.167/E02：档位不是标签，逐镜结构角色由同一套规则生成，供确认闸门复核。
            "structure_role": shot_structure_role(fidelity, index=i, total=len(src) or 1),
            # V4.184：五段叙事角色与 fidelity 解耦，只服务于推广叙事完整性。
            "narrative_role": narrative_role_for(i, len(src) or 1),
        })
    return out


def _commercial_items(analysis: dict, model_c5: dict, toggles: dict) -> list[dict]:
    a7 = analysis.get("A7") or {}
    occurrences = _as_list(a7.get("occurrences"))
    model_items = {str(i.get("type") or ""): i
                   for i in _as_list(model_c5.get("items"))}
    out: list[dict] = []
    for typ in ("brand", "copy", "sales", "promotion"):
        original = _s(a7.get(typ) or "")
        if not original:
            hit = next((o for o in occurrences if str(o.get("type") or "") == typ), None)
            original = _s(hit.get("text") or "") if hit else ""
        mi = model_items.get(typ) or {}
        retain = bool(toggles.get(typ, mi.get("retain", False)))
        rewritten = _s(mi.get("rewritten") or "")
        out.append({
            "type": typ,
            "original": original,
            "rewritten": rewritten if retain else "",
            "retain": retain,
            "burn_in": retain,  # C-M1：改写后文字由播放层/烧录层受控呈现，不由模型画字
            "not_verbatim": bool(original and rewritten and rewritten != original),
            "reason": _s(mi.get("reason") or "") or ("保留但已改写" if retain else "用户选择不保留"),
        })
    return out


def _cost_estimate(shots: list[dict], spec: dict) -> dict:
    count = max(1, len(shots))
    amount = round(COST_BASE_ESTIMATE + COST_PER_SHOT_ESTIMATE * count, 2)
    return {
        "currency": "USD",
        "amount": amount,
        "is_estimate": True,
        "shot_count": count,
        "basis": f"{count} 镜 × ${COST_PER_SHOT_ESTIMATE:.2f}/镜 + ${COST_BASE_ESTIMATE:.2f} 基础文本成本",
        "note": "工程预估，非供应商报价；实际以模型配置与供应商结算为准。",
        "spec_id": str(spec.get("spec_id") or ""),
    }


def _compliance_issues(script: dict, analysis: dict, spec: dict) -> list[str]:
    issues: list[str] = []
    c5 = script.get("C5") or {}
    for item in _as_list(c5.get("items")):
        if item.get("retain") and item.get("original") and item.get("rewritten") == item.get("original"):
            issues.append("VERBATIM_COMMERCIAL_TEXT:" + str(item.get("type") or ""))
    texts: list[str] = []
    for item in _as_list(c5.get("items")):
        if item.get("retain"):
            texts.append(_s(item.get("rewritten")))
    c6 = script.get("C6") or {}
    texts.append(_s(c6.get("voiceover_text")))
    for sub in _as_list(c6.get("subtitles")):
        texts.append(_s(sub.get("text")))
    joined = " ".join(t for t in texts if t)
    if ABSOLUTE_TERM_RE.search(joined):
        issues.append("ABSOLUTE_TERM_UNREMOVED")
    if PROMISE_NUMBER_RE.search(joined):
        issues.append("PROMISE_NUMBER_UNREMOVED")
    if spec.get("verification") == "C" or not spec.get("spec_id"):
        issues.append("TARGET_SPEC_UNREGISTERED")
    a9 = analysis.get("A9") or {}
    if a9.get("needs_evidence"):
        issues.append("EVIDENCE_REQUIRED")
    return issues


def normalize_creation(data: dict, *, analysis: dict, job, spec: dict,
                       meta: Optional[dict] = None) -> dict:
    """把模型输出 / 用户编辑统一归一化为 C1–C8 完整脚本。"""
    req = job.request_json or {}
    c2in = data.get("C2") or {}
    c3in = data.get("C3") or {}
    c4in = data.get("C4") or {}
    c5in = data.get("C5") or {}
    c6in = data.get("C6") or {}
    c7in = data.get("C7") or {}
    # 用户建任务时选择的结构保持度是硬约束；模型输出不能改写。
    # 用户后续在确认页调整时，revise_creation_script 会把新档位写回 job.request_json。
    fidelity = str(req.get("structure_fidelity") or c2in.get("fidelity") or "medium")[:16]
    if fidelity not in ("high", "medium", "low"):
        fidelity = "medium"
    rules = fidelity_rules(fidelity)
    # 兼容直接调用 normalize_creation 的测试 / 历史数据：这里同样走一次归一化。
    brief = normalize_product_brief(req.get("product_brief")) if "product_brief" in req else None
    plan = migration_plan(fidelity, brief, analysis)
    shots = _as_list(c3in.get("shots"))
    # V4.173/R07：区分真实模型输出与回退补镜头——回退不作为"有效再创作"标成功。
    shots_from_fallback = not bool(shots)
    if not shots:
        shots = _base_shots(analysis, fidelity)
    else:
        norm: list[dict] = []
        for i, s in enumerate(shots, start=1):
            norm.append(_merge_dict({
                "index": i, "tc_start": "", "tc_end": "", "duration": "",
                "visual_prompt": "", "negative_prompt": "画面零文字、零 logo、零水印、零价格标签；额外手指、粘连手指、多余肢体、脸部漂移、重复人物、不可能动作",
                "shot_size": "", "camera": "", "movement_path": "", "transition": "",
                "first_frame_ref": "", "keep": True,
                "structure_role": shot_structure_role(fidelity, index=i, total=len(shots)),
                "narrative_role": narrative_role_for(i, len(shots)),
            }, s))
        norm = [s for s in norm if s.get("keep", True)]
        for i, s in enumerate(norm, start=1):
            s["index"] = i
            role = str(s.get("narrative_role") or "")
            s["narrative_role"] = role if role in NARRATIVE_ROLES else narrative_role_for(i, len(norm))
        shots = norm
    a6 = analysis.get("A6") or {}
    toggles_in = c5in.get("toggles") or req.get("commercial_options") or {}
    if not isinstance(toggles_in, dict):
        toggles_in = {}
    toggles = {k: bool(toggles_in.get(k, False))
               for k in ("brand", "copy", "sales", "promotion")}
    items = _commercial_items(analysis, c5in, toggles)
    out = {
        "C1": _merge_dict({
            "spec_id": "", "platform": "", "ad_product": "", "asset_role": "",
            "target_aspect": "", "target_size": "", "duration_min": None,
            "duration_max": None, "verification": "", "verification_label": "",
            "source_url": "", "note": "", "library_version": "",
            # V4.173/R04：目标制作时长由建单冻结，代码写死，模型不能覆盖；不是 duration_max。
            "target_duration_sec": req.get("target_duration_sec") or 0,
        }, spec),
        "C2": _merge_dict({
            "fidelity": fidelity,
            # V4.167/E02–E03：规则与迁移计划是 C2 的一部分，模型输出不能覆盖为另一个档位。
            "fidelity_rules": rules,
            "migration_plan": plan,
            "hook": "", "cta": "", "retention_note": "",
            "shots": [{"index": s.get("index"), "duration": s.get("duration"),
                       "structure_role": s.get("structure_role"),
                       "narrative_role": s.get("narrative_role")} for s in shots],
        }, c2in),
        "C3": {"shots": shots},
        "C4": _merge_dict({
            "primary": a6.get("primary") or "", "secondary": a6.get("secondary") or "",
            "accent": a6.get("accent") or "", "tone": a6.get("tone") or "",
            "light_type": a6.get("light_type") or "", "inherit_from_A6": True,
            "brand_color_correction": _s(c4in.get("brand_color_correction")),
            "style_note": _s(c4in.get("style_note")),
        }, c4in),
        "C5": {
            "toggles": toggles, "items": items,
            "not_verbatim_statement": "保留项均须改写，不逐字复制原片商业信息",
        },
        "C6": _merge_dict({
            "subtitles": [], "voiceover_text": "",
            "voiceover_note": "口播仅交付改写文案，人工配音；不引入 TTS/数字人",
            "subtitle_style": _s((analysis.get("A7") or {}).get("subtitle_style")),
        }, c6in),
        "C7": _merge_dict({
            "removed_claims": [], "absolute_terms": [], "evidence_refs": [],
            "promise_number_action": "承诺数字与绝对化用语默认剔除，需人工核实后方可补充",
            "blocking_issues": [],
            # V4.167/E01：产品事实边界由代码冻结，模型不得替新产品编造承诺。
            "product_brief_status": str((brief or {}).get("status") or "needs_input"),
            "product_claim_boundary": plan["source_boundary"],
            "creative_direction_note": str(req.get("creative_direction") or "")[:1000],
        }, c7in),
        "C8": {
            "idempotency_key": _s((meta or {}).get("idempotency_key")),
            "estimated_cost": _cost_estimate(shots, spec),
            "model_usage": "copy",
            "shot_count": len(shots),
            "spec_id": str(spec.get("spec_id") or ""),
            "created_by": "imitate-creation/1.0",
        },
    }
    out["C2"]["fidelity"] = fidelity
    # 档位规则、迁移计划、产品事实边界均由代码冻结，不采信模型覆盖值。
    out["C2"]["fidelity_rules"] = rules
    out["C2"]["migration_plan"] = plan
    out["C7"]["product_brief_status"] = str((brief or {}).get("status") or "needs_input")
    # V4.169：记录用户是否主动提供产品事实，供出片闸门区分「填了但不足」与「纯结构模仿」。
    _b = brief or {}
    _declared = bool(_b.get("product_url") or _b.get("product_analysis") or _b.get("selling_points"))
    out["C7"]["product_brief_declared"] = "user_provided" if _declared else "none"
    out["C7"]["product_claim_boundary"] = plan["source_boundary"]
    out["C1"] = _merge_dict(out["C1"], spec)  # 规格由代码冻结，模型不能改写
    out["C7"]["blocking_issues"] = _compliance_issues(out, analysis, spec)
    # V4.173/R07：如实标注镜头来源——fallback 表示模型未给可执行镜头、补了默认结构，
    # 不作为"真实再创作成功"；确认区据此提示人工核对，不静默当成功交付。
    out["C7"]["shots_source"] = "fallback" if shots_from_fallback else "model"
    if shots_from_fallback:
        out["C7"]["output_quality_note"] = "模型未给出可执行逐镜，已用原片结构回退补全；需人工核对后再确认"
    if brief is not None:
        for issue in product_claim_issues(out, brief, analysis):
            if issue not in out["C7"]["blocking_issues"]:
                out["C7"]["blocking_issues"].append(issue)
    # V4.178/R01：模型照抄原片时码会使逐镜合计与建单冻结目标不符（实测 34.9s vs 15s），
    # 而前端没有时码编辑入口。生成阶段就按目标重排时间轴，避免"确认通过、出片被拒"。
    out, _timeline_normalized = normalize_timeline_to_target(
        out, (out.get("C1") or {}).get("target_duration_sec") or 0)
    if _timeline_normalized:
        out["C8"]["estimated_cost"] = _cost_estimate(out["C3"]["shots"], spec)
    return {k: out[k] for k in C_KEYS}


def validate_for_confirm(script: dict, target_duration_sec: int = 0) -> list[str]:
    """V4.172/R06 + V4.173/R04：确认闸门由共享 validate_ready_to_render 给出一致结论。

    保留 NO_COST_ESTIMATE（成本预估是本确认环节特有，不属于出片硬门），
    其余无镜头 / 无时长 / 结构非法 / 档位规则统一走共享函数；产品简报不足不再阻断。
    target_duration_sec 由 confirm_creation_script 从建单冻结的 request_json 传入。
    """
    from imitate_creative_brief import validate_ready_to_render, validate_timeline
    if not isinstance(script, dict):
        return ["SCRIPT_NOT_OBJECT"]
    _dur = target_duration_sec or (script.get("C1") or {}).get("target_duration_sec") or 0
    issues = validate_ready_to_render(script, target_duration_sec=_dur)
    # V4.178/R02：确认闸门与出片统一口径——时码可解析、非正时长、合计一致、首尾对齐、
    # 无重叠/空隙全部在确认阶段拦截，不再让用户"确认通过后才在出片被拒"。
    # 合计不一致的脚本已在 confirm_creation_script 入口按目标归一化，这里只做终检。
    issues.extend(x for x in validate_timeline(script, _dur, strict_total=True)
                  if str(x).startswith("TIMELINE_"))
    if isinstance(script, dict) and not ((script.get("C8") or {}).get("estimated_cost") or {}).get("amount"):
        issues.append("NO_COST_ESTIMATE")
    return issues


# ---------------------------------------------------------------------------
# 真实文本模型：统一路由 + 严格拒绝 Mock/Fallback
# ---------------------------------------------------------------------------
_CREATION_SYSTEM = """你是专业广告视频的再创作策划。只依据提供的分析脚本 A1–A10、目标投放规格与用户选项，输出严格 JSON，不解释、不 Markdown、不编造原片没有的事实。
V4.168 输出硬约束：只输出一个以 { 开头、以 } 结尾的 JSON 对象；不得在 JSON 前后写任何说明、前言、结语或分析过程；不得使用 markdown 代码块；JSON 必须完整闭合，不要中途截断。
顶层键必须完整包含 C1..C8：
C1 {spec_id,platform,ad_product,target_aspect,target_size,duration_min,duration_max,verification}
C2 {fidelity,fidelity_rules,migration_plan:{keep,change,prove,action,verify},hook,cta,retention_note,shots:[{index,duration,structure_role}]}
C3 {shots:[{index,tc_start,tc_end,duration,visual_prompt,negative_prompt,shot_size,camera,movement_path,transition,first_frame_ref,keep,narrative_role}]}
C4 {primary,secondary,accent,tone,light_type,brand_color_correction,style_note}
C5 {toggles:{brand,copy,sales,promotion},items:[{type,original,rewritten,retain,reason}],not_verbatim_statement}
C6 {subtitles:[{text,duration_sec,style}],voiceover_text,voiceover_note,subtitle_style}
C7 {removed_claims,absolute_terms,evidence_refs,promise_number_action}
C8 {estimated_cost,model_usage,shot_count,spec_id}
硬要求：1) C1/C8 的规格与成本字段由系统代码冻结，模型只需回显；2) C3 逐镜必须具体可执行，visual_prompt 不写任何文字/logo/水印/价格；3) C5 保留项必须改写，不得与 original 相同，不新增未核实事实；4) A9 标记的承诺数字、绝对化用语、未核实声明一律不写进 C5/C6；5) C2.fidelity 必须等于用户选项；6) C6 口播只给改写文案，不做 TTS；7) 删镜用 keep=false，排序用 index；8) 原片只提供创作机制，产品功能/外观/价格/承诺只取自目标产品简报，原片品牌促销与效果承诺不得迁移；9) C2.migration_plan 必须写清保留、改变、如何证明目标产品价值、期待什么行动；10) A10 的「为什么有效」是创意假设，不是转化结论；11) V4.184 每镜必须标注 narrative_role（hook/scene/proof/lifestyle/cta），镜头数不足时至少覆盖 hook 与 cta，且不得改写 structure_role；12) V4.188 视觉安全：人物保持自然比例与稳定五官，手部不稳定时用中景/持物/遮挡/出画规避，特写不与快速动作或手部交互同框；同一画面只保留明确数量与身份的角色，背景不出现同脸同服装的重复人物；动作、接触与光影符合生活常理。"""

_CREATION_USER_TMPL = """请基于以下证据生成完整创作脚本 C1–C8 的 JSON。

【分析脚本 A1–A10】{analysis}
【冻结目标规格 C1】{spec}
【用户创作选项】{options}
【结构保持度与可执行规则】{fidelity}
【统一创作上下文（source / 可见事实 / 待核项 / 溯源，唯一事实来源）】{context}
【用户原始产品简报（供对照，不单独作为硬门）】{brief}
【用户自由创作要求】{direction}

再次强调：模仿方法论，不复制原片品牌、具体文案、销售说辞与促销数字；保留项必须改写并标注不逐字复制。创作上下文 source=user_brief 时产品功能/价格/承诺只取用户资料；source=reference_video 时只使用原片画面可见的产品事实（observed_facts），不得从品牌/域名推断不可见的性能、疗效、排名、折扣或评价；claims_needing_review 仅作来源观察，不作确定卖点。产品信息不足不阻断创作，按纯结构演绎并如实标注。
"""


def _raw_excerpt(raw: str, limit: int = 600) -> str:
    """V4.168/P1：留存取证片段，剥离可能的密钥式长串，避免敏感信息入库。"""
    text = str(raw or "").strip()
    text = re.sub(r"(sk-[A-Za-z0-9_\-]{8,}|Bearer\s+[A-Za-z0-9._\-]{8,})", "[redacted]", text)
    return text[:limit]


async def _summarize(system: str, user_text: str, llm_pair) -> tuple[dict, str, dict]:
    llm, info = llm_pair
    try:
        # V4.168/P1：C1–C8 结构化输出较长，按调用点抬升 max_tokens，防止截断。
        raw = await llm.chat(system, user_text, max_tokens=8192, temperature=0.2)
    except Exception as e:
        return {}, "文本归纳调用失败：" + type(e).__name__ + ": " + str(e)[:120], info
    data, reason = _parse_script(raw)
    # V4.168/P1：按真实解析结果定稿，解析失败不得记为 parsed_ok=True 的成功调用。
    final = finalize_invocation(info, llm, parsed_ok=bool(data))
    final["raw_excerpt"] = _raw_excerpt(raw) if not data else ""
    if final.get("fallback") or final.get("source") != "llm":
        return {}, "文本模型回退到 Mock/Fallback，拒绝冒充真实创作脚本", final
    if not data:
        return {}, reason, final
    return data, "", final


# ---------------------------------------------------------------------------
# 落库 / 读取 / 缓存
# ---------------------------------------------------------------------------
def creation_view(row: ImitateAnalysisScript) -> Optional[dict]:
    payload = row.creation_json or {}
    if not payload:
        return None
    return {
        "script_id": row.script_id,
        "job_id": getattr(row, "job_id", "") or "",
        "status": str(payload.get("status") or "ready"),
        "script_json": payload.get("script_json") or {},
        "meta_json": payload.get("meta_json") or {},
        # V4.173/R10：revision 随视图下发，供前端下一次编辑做乐观锁比对。
        "revision": int(getattr(row, "revision", 0) or payload.get("revision") or 0),
        "created_at": payload.get("generated_at") or (
            row.created_at.isoformat() if row.created_at else ""),
    }


def get_creation_script(db: Session, owner_id: int | None, script_id: str) -> Optional[dict]:
    # V4.174/R09：优先按专属创作行 ID 查；再按分析行 ID 降级查旧共享数据。
    q = db.query(ImitateCreationScript).filter(ImitateCreationScript.script_id == script_id)
    if owner_id is not None:
        q = q.filter(ImitateCreationScript.owner_id == owner_id)
    row = q.first()
    if row and row.creation_json:
        return creation_view(row)
    q2 = db.query(ImitateAnalysisScript).filter(ImitateAnalysisScript.script_id == script_id)
    if owner_id is not None:
        q2 = q2.filter(ImitateAnalysisScript.owner_id == owner_id)
    legacy = q2.first()
    return creation_view(legacy) if legacy else None


def _write_creation(db: Session, row: ImitateAnalysisScript, *, script: dict, meta: dict,
                    status: str) -> dict:
    payload = {"status": status, "script_json": script, "meta_json": meta,
               "generated_at": meta.get("generated_at") or (
                   row.updated_at.isoformat() if row.updated_at else datetime.utcnow().isoformat() + "Z")}
    row.creation_json = payload
    row.updated_at = datetime.utcnow()
    db.commit()
    return creation_view(row) or {"script_id": row.script_id, "status": status,
                                  "script_json": script, "meta_json": meta}


def _analysis_row(db: Session, job, script_id: str) -> Optional[ImitateAnalysisScript]:
    q = db.query(ImitateAnalysisScript).filter(ImitateAnalysisScript.script_id == script_id)
    if getattr(job, "owner_id", None) is not None:
        q = q.filter(ImitateAnalysisScript.owner_id == job.owner_id)
    return q.first()


def _job_id_of(job) -> str:
    return str(getattr(job, "job_id", "") or "")


def _creation_row_for_job(db: Session, job, analysis_script_id: str) -> Optional[ImitateCreationScript]:
    """V4.174/R09：按 job_id + 分析脚本 ID 取任务专属创作行；无则返回 None。"""
    jid = _job_id_of(job)
    if not jid:
        return None
    q = db.query(ImitateCreationScript).filter(ImitateCreationScript.job_id == jid)
    if getattr(job, "owner_id", None) is not None:
        q = q.filter(ImitateCreationScript.owner_id == job.owner_id)
    if analysis_script_id:
        q = q.filter(ImitateCreationScript.source_analysis_script_id == analysis_script_id)
    return q.order_by(ImitateCreationScript.revision.desc()).first()


def _creation_row_by_id(db: Session, job, script_id: str) -> Optional[ImitateCreationScript]:
    """V4.174/R09：按对外 creation_script_id 取任务专属行（owner + job 双重隔离）。"""
    if not script_id:
        return None
    q = db.query(ImitateCreationScript).filter(ImitateCreationScript.script_id == script_id)
    if getattr(job, "owner_id", None) is not None:
        q = q.filter(ImitateCreationScript.owner_id == job.owner_id)
    q = q.filter(ImitateCreationScript.job_id == _job_id_of(job))
    return q.first()


def _resolve_creation_source(db: Session, job, rid: str):
    """V4.174/R09：解析创作脚本来源——优先任务专属行；旧任务降级读共享分析行（标 needs_review）。

    rid 可能是新专属行 script_id（job.result_json.creation_script_id），也可能是旧分析行
    script_id。两条路径都要覆盖，否则确认后的专属脚本在出片/编辑时会找不到。
    返回 (携带 creation_json 的 row, 是否旧共享数据)。
    """
    owned = _creation_row_by_id(db, job, rid)
    if owned is None:
        owned = _creation_row_for_job(db, job, rid)
    if owned is not None and owned.creation_json:
        return owned, False
    # 旧数据兼容：仅当专属行不存在时读共享分析行的 creation_json，且标为待核对。
    legacy = _analysis_row(db, job, rid)
    if legacy is not None and legacy.creation_json:
        return legacy, True
    return None, False


def _write_creation_for_job(db: Session, job, analysis_script_id: str, *, script: dict,
                            meta: dict, status: str) -> dict:
    """V4.174/R09：写入任务专属创作行（revision 递增 + script_hash），不再改共享分析行。"""
    jid = _job_id_of(job)
    row = _creation_row_for_job(db, job, analysis_script_id)
    if row is None:
        row = ImitateCreationScript(
            script_id=_uid("ics_"),
            owner_id=getattr(job, "owner_id", None),
            owner_name=getattr(job, "owner_name", "") or "",
            job_id=jid,
            source_analysis_script_id=analysis_script_id,
            revision=1,
        )
        db.add(row)
    else:
        row.revision = int(row.revision or 1) + 1
    payload = {"status": status, "script_json": script, "meta_json": meta,
               "generated_at": meta.get("generated_at") or datetime.utcnow().isoformat() + "Z",
               "revision": row.revision, "legacy_shared": False}
    row.creation_json = payload
    row.script_hash = _digest(script)
    row.status = status
    if status == "confirmed":
        row.confirm_state = "confirmed"
    elif status == "ready":
        row.confirm_state = "draft"   # 编辑后旧确认作废，需重新确认（V4.173/R10 服务端侧）
    row.updated_at = datetime.utcnow()
    db.commit()
    return creation_view(row) or {}


async def generate_and_store(db: Session, job, *, llm_pair=None) -> dict:
    """worker 编排：取分析脚本 → 冻结规格 → 真实 LLM 归纳 C1–C8 → 落库。"""
    req = job.request_json or {}
    sid = str(((job.result_json or {}).get("analysis_script_id")) or req.get("analysis_script_id") or "")
    if not sid:
        return {"status": "unavailable", "reason": "任务未挂载分析脚本，无法生成创作脚本"}
    row = _analysis_row(db, job, sid)
    if not row or not row.script_json:
        return {"status": "unavailable", "reason": "分析脚本不存在或无权访问"}
    analysis = row.script_json
    spec, spec_reason = resolve_target_spec(job)
    if not spec:
        return {"status": "unavailable", "reason": spec_reason or "目标规格不可用"}
    opts = dict(req.get("creation_options") or {})
    cache_key = _digest({"v": FRAMEWORK_VERSION, "analysis": analysis,
                         "spec": spec, "options": opts, "fidelity": req.get("structure_fidelity"),
                         "brief": req.get("product_brief"),
                         "direction": req.get("creative_direction")})
    # V4.174/R09：缓存只读本任务专属创作行，不再读共享分析行的 creation_json。
    owned = _creation_row_for_job(db, job, sid)
    existing = (owned.creation_json if owned else None) or {}
    emeta = existing.get("meta_json") or {}
    if emeta.get("cache_key") == cache_key and existing.get("script_json"):
        return {**(creation_view(owned) or {}), "status": "ok", "cached": True}
    if llm_pair is None:
        if creation_model_gate(db):
            return {"status": "unavailable", "reason": "文案模型未就绪或测试未通过，拒绝生成脚本"}
        try:
            llm_pair = get_llm_with_info(db, "copy", allow_reuse=True)
        except Exception as e:
            return {"status": "unavailable", "reason": "统一模型路由失败：" + type(e).__name__}
    # V4.172/N02：统一创作上下文——原片可见产品观察 + 用户可选资料，供提示词/确认/出片共用。
    from imitate_creative_brief import resolve_creation_context
    context = resolve_creation_context(req.get("product_brief"), analysis)
    user_text = _CREATION_USER_TMPL.format(
        analysis=json.dumps(analysis, ensure_ascii=False)[:9000],
        spec=json.dumps(spec, ensure_ascii=False),
        options=json.dumps(opts, ensure_ascii=False),
        fidelity=json.dumps(fidelity_rules(req.get("structure_fidelity")), ensure_ascii=False),
        context=json.dumps(context, ensure_ascii=False)[:5000],
        brief=json.dumps(req.get("product_brief") or {}, ensure_ascii=False)[:4000],
        direction=str(req.get("creative_direction") or "")[:1000] or "（无）",
    )
    data, reason, info = await _summarize(_CREATION_SYSTEM, user_text, llm_pair)
    if not data:
        # V4.168/P1：把原始返回片段留到任务事实里，供失败取证；不臆造脚本内容。
        return {"status": "unavailable", "reason": reason or "创作脚本无结果",
                "raw_excerpt": str(info.get("raw_excerpt") or "")[:600]}
    script = normalize_creation(data, analysis=analysis, job=job, spec=spec, meta=emeta)
    meta = {
        "framework_version": FRAMEWORK_VERSION,
        # V4.181：creation_context 先于预检构造，供 doctor 复用同一证据快照口径。
        "cache_key": cache_key,
        "analysis_script_id": sid,
        "model": str(info.get("model") or ""),
        "provider": str(info.get("provider") or ""),
        "config_id": info.get("config_id"),
        "role": "copy",
        "resolved_from": str(info.get("resolved_from") or ""),
        "request_id": str(info.get("request_id") or ""),
        "fallback": False,
        "generated_at": datetime.utcnow().isoformat() + "Z",
        "target_spec_id": str(spec.get("spec_id") or ""),
        # V4.167：简报状态与档位规则版本随脚本冻结，出片时二次核对。
        "product_brief_status": (
            normalize_product_brief(req.get("product_brief")).get("status")
            if "product_brief" in req else "needs_input"),
        # V4.169：简报是否由用户主动提供（纯结构模仿 vs 事实驱动创作）随脚本留痕。
        "product_brief_declared": (
            "user_provided" if any((req.get("product_brief") or {}).get(k)
                                   for k in ("product_url", "product_analysis", "selling_points"))
            else "none"),
        "fidelity_rules_version": FRAMEWORK_VERSION,
        # V4.172/N02 + V4.174/R12：统一创作上下文快照随脚本冻结。
        # 必须保留用户事实/可见观察/待核项，出片证据适配层才能区分事实与推断；
        # 旧版只存计数摘要，无法支撑 R12，已从本版起改为完整结构化快照。
        "creation_context": {
            "framework_version": context.get("framework_version"),
            "source": context.get("source"),
            "user_facts": list(context.get("user_facts") or []),
            "observed_facts": list(context.get("observed_facts") or []),
            "claims_needing_review": list(context.get("claims_needing_review") or []),
            "warnings": list(context.get("warnings") or []),
            "source_refs": context.get("source_refs") or {},
            "summary": {
                "observed_count": len(context.get("observed_facts") or []),
                "user_fact_count": len(context.get("user_facts") or []),
            },
        },
    }
    # V4.181：生成出口预检闭环——确定性修复（时长/数字/文字）直接写回；
    # 仅当仍有「内容类」问题（真实无证据数字/合规/fidelity）时，让文案模型
    # 带修正指令重新生成脚本，最多 2 次；仍不通过则如实标记，不静默当成功。
    # 重生成只调 copy 文本模型，不触碰任何视频付费字段。
    from imitate_script_doctor import preflight_script, doctor_summary
    _dur = int(req.get("target_duration_sec") or (spec or {}).get("target_duration_sec") or 0)
    doctor = preflight_script(script, analysis=analysis, req=req, meta=meta,
                              target_duration_sec=_dur, regen_attempts=0)
    _regen_max = 2
    while doctor["status"] == "needs_regenerate" and int(doctor["regen_attempts"]) < _regen_max:
        retry_text = user_text + "\n\n" + "\n".join(doctor["regen_hints"])
        data2, reason2, info2 = await _summarize(_CREATION_SYSTEM, retry_text, llm_pair)
        if not data2:
            break
        script = normalize_creation(data2, analysis=analysis, job=job, spec=spec, meta=emeta)
        doctor = preflight_script(script, analysis=analysis, req=req, meta=meta,
                                  target_duration_sec=_dur,
                                  regen_attempts=int(doctor["regen_attempts"]) + 1)
    script = doctor["script"]
    meta["script_doctor"] = doctor_summary(doctor)
    # 预检终态如实随脚本冻结：needs_regenerate 表示重生成 2 次仍有内容问题，
    # blocked 表示环境/配置问题；确认区据此提示人工核对，不冒充「可直接出片」。
    meta["preflight_status"] = str(doctor["status"])
    # V4.174/R09：写任务专属行，分析行保持不可变；不同任务不再互相覆盖。
    out = _write_creation_for_job(db, job, sid, script=script, meta=meta, status="ready")
    return {**out, "status": "ok", "cached": False,
            "preflight_status": str(doctor["status"]),
            "preflight_fixed": [str(x.get("code") or "") for x in doctor["fixed"]]}


def revise_creation_script(db: Session, job, *, patch: dict, note: str = "",
                           expected_revision: int | None = None) -> dict:
    """用户编辑后重新归一化：规格仍由代码冻结，成本按新镜数重算。

    V4.173/R10：expected_revision 乐观锁——冲突返回 revision_conflict，由路由转 409。
    """
    rid = str(((job.result_json or {}).get("creation_script_id")) or
              ((job.result_json or {}).get("analysis_script_id")) or "")
    row, _legacy = _resolve_creation_source(db, job, rid)
    if not row or not row.creation_json:
        return {"status": "unavailable", "reason": "创作脚本不存在或无权访问"}
    # 乐观锁：编辑基于的 revision 必须与当前一致，避免连续快速保存后写覆盖。
    current_rev = int(getattr(row, "revision", 0) or 0)
    if expected_revision is not None and current_rev and int(expected_revision) != current_rev:
        return {"status": "blocked", "reason": "创作脚本已被更新，请刷新后重试",
                "blocked": "revision_conflict", "current_revision": current_rev}
    payload = row.creation_json
    # 归一化所需的 A1–A10 分析来源：专属行按 source_analysis_script_id 取，旧共享行即自身。
    a_sid = str(getattr(row, "source_analysis_script_id", "") or
                (job.result_json or {}).get("analysis_script_id") or rid)
    analysis_row = _analysis_row(db, job, a_sid)
    analysis_with = (analysis_row.script_json if analysis_row else None) or {}
    script = dict(payload.get("script_json") or {})
    incoming = patch.get("script_json") if isinstance(patch, dict) and "script_json" in patch else patch
    if isinstance(incoming, dict):
        for k in C_KEYS:
            if isinstance(incoming.get(k), dict):
                script[k] = copy.deepcopy(incoming[k])
        c2_patch = incoming.get("C2")
        if isinstance(c2_patch, dict) and c2_patch.get("fidelity") in ("high", "medium", "low"):
            req = dict(job.request_json or {})
            req["structure_fidelity"] = c2_patch["fidelity"]
            job.request_json = req
    spec, spec_reason = resolve_target_spec(job)
    if not spec:
        return {"status": "unavailable", "reason": spec_reason or "目标规格不可用"}
    meta = dict(payload.get("meta_json") or {})
    if note:
        meta["last_edit_note"] = str(note)[:500]
    meta["revised_at"] = datetime.utcnow().isoformat() + "Z"
    # 修改后旧幂等键失效；V4.149 提交前必须重新确认生成新键。
    meta.pop("idempotency_key", None)
    script = normalize_creation(script, analysis=analysis_with, job=job,
                                spec=spec, meta=meta)
    # V4.174/R09：写回任务专属行（revision 递增），旧共享行只读不写。
    out = _write_creation_for_job(db, job, a_sid, script=script, meta=meta, status="ready")
    return {**out, "status": "ok"}


def confirm_creation_script(db: Session, job, *, fee_ack: bool = False) -> dict:
    """确认闸门：冻结脚本与幂等键；本版绝不提交供应商、不设置付费字段。"""
    if not fee_ack:
        return {"status": "blocked", "reason": "请确认已知晓成本预估后再提交生成"}
    rid = (job.result_json or {}).get("creation_script_id") or (job.result_json or {}).get("analysis_script_id")
    row, legacy = _resolve_creation_source(db, job, str(rid or ""))
    if not row or not row.creation_json:
        return {"status": "blocked", "reason": "创作脚本不存在或无权访问"}
    payload = row.creation_json
    script = payload.get("script_json") or {}
    # 旧共享数据带 needs_review 标记，不自动带入新费用确认；提示用户重新生成专属脚本。
    _legacy_warn = bool(legacy)
    req = getattr(job, "request_json", None) or {}
    # V4.178/R02：存量脚本（部署前生成、合计=原片时长）在确认入口按冻结目标归一化，
    # 只改时间轴不改创意内容；归一化后重算幂等键，避免出片仍拿旧时长被拒。
    _target = int(req.get("target_duration_sec") or
                  (script.get("C1") or {}).get("target_duration_sec") or 0)
    # V4.181：确认入口用 doctor 做完整确定性预检（时长/无证据数字/文字一次修齐），
    # 只做自动修复、不在此同步重生成（重生成是异步 worker 的职责）。
    # 存量脚本因此不必等出片才逐道撞闸门；内容类违规仍如实拦截并给可执行指引。
    from imitate_script_doctor import preflight_script, doctor_summary
    _src_row = _analysis_row(db, job, str((job.result_json or {}).get("analysis_script_id") or ""))
    _analysis = (_src_row.script_json if _src_row and _src_row.script_json else {})
    _doctor = preflight_script(script, analysis=_analysis, req=req,
                               meta=payload.get("meta_json") or {},
                               target_duration_sec=_target, regen_attempts=0)
    script = _doctor["script"]
    issues = validate_for_confirm(script, target_duration_sec=_target)
    # 把 doctor 没能自动修的「内容类」问题并入确认闸门，给一体化指引，
    # 避免「确认通过、出片才被拒」的断裂（V4.177–V4.180 反复出现的根因）。
    _regen_reasons = [f"{x['code']}：{x['reason']}" for x in _doctor["issues"]
                      if x.get("action") == "regenerate"]
    if _regen_reasons and not issues:
        issues = _regen_reasons
    if issues:
        return {"status": "blocked", "reason": "创作脚本未通过确认闸门：" + "、".join(issues[:5]),
                "issues": issues, "preflight_status": str(_doctor["status"]),
                "retry_action": "重试生成脚本（将自动带上预检修正指令）；或到出片区直接点「继续出片」自动修复"}
    meta = dict(payload.get("meta_json") or {})
    meta["script_doctor"] = doctor_summary(_doctor)
    # V4.174/R09：旧共享数据首次确认会迁到任务专属行，若用行自身 ID 做幂等键，
    # 迁移前后会出现两个键，导致重复确认/重复计费。锚点固定为分析脚本 ID。
    a_sid = str(getattr(row, "source_analysis_script_id", "") or
                meta.get("analysis_script_id") or
                (job.result_json or {}).get("analysis_script_id") or rid)
    # 幂等键排除它自己，避免第一次确认写入 C8.idempotency_key 后第二次算出不同 key。
    key_script = copy.deepcopy(script)
    if isinstance(key_script.get("C8"), dict):
        key_script["C8"].pop("idempotency_key", None)
    key = _digest({"job_id": job.job_id, "script_id": a_sid,
                   "script": key_script, "v": FRAMEWORK_VERSION})
    if meta.get("status") == "confirmed" and meta.get("idempotency_key") == key:
        return {"status": "ok", "idempotent": True, "idempotency_key": key,
                "cost_estimate": (script.get("C8") or {}).get("estimated_cost") or {}}
    meta["status"] = "confirmed"
    meta["idempotency_key"] = key
    meta["confirmed_at"] = datetime.utcnow().isoformat() + "Z"
    if _legacy_warn:
        meta["legacy_shared_needs_review"] = True
    script = copy.deepcopy(script)
    script.setdefault("C8", {})["idempotency_key"] = key
    # V4.174/R09：确认写任务专属行，分析行保持不可变。
    out = _write_creation_for_job(db, job, a_sid, script=script, meta=meta, status="confirmed")
    return {**out, "status": "ok", "idempotent": False, "idempotency_key": key,
            "cost_estimate": (script.get("C8") or {}).get("estimated_cost") or {}}


# ---------------------------------------------------------------------------
# V4.182：已确认脚本的出片前自动修复（不动幂等键，不重复扣费）
# ---------------------------------------------------------------------------

def repair_confirmed_script(db: Session, job) -> dict:
    """V4.182：对「已确认」脚本做确定性修复并写回，供 render 失败时一键自动修复重出片。

    红线：
    * 只接受 meta.status=confirmed 的脚本；未确认不修。
    * 只做 doctor 的确定性修复（时长/无证据数字句/可修文字），不改创意实质。
    * **沿用原幂等键**：修复不得产生新 key，否则同一次确认会被当成新出片重复扣费。
      因此写回时保留 meta.idempotency_key 与 C8.idempotency_key 原值。
    * 内容类问题（needs_regenerate / block）不在此修：返回 needs_regenerate 指引重生成，
      绝不静默放行红线。
    """
    rid = (job.result_json or {}).get("creation_script_id") or (job.result_json or {}).get("analysis_script_id")
    row, legacy = _resolve_creation_source(db, job, str(rid or ""))
    if not row or not row.creation_json:
        return {"status": "blocked", "reason": "创作脚本不存在或无权访问"}
    payload = row.creation_json
    meta = dict(payload.get("meta_json") or {})
    if str(meta.get("status") or "") != "confirmed" or not meta.get("idempotency_key"):
        return {"status": "blocked", "reason": "脚本尚未确认或缺少幂等键，请先完成确认闸门"}
    old_key = str(meta.get("idempotency_key"))
    script = payload.get("script_json") or {}
    req = getattr(job, "request_json", None) or {}
    _target = int(req.get("target_duration_sec") or
                  (script.get("C1") or {}).get("target_duration_sec") or 0)
    from imitate_script_doctor import preflight_script, doctor_summary
    _src_row = _analysis_row(db, job, str((job.result_json or {}).get("analysis_script_id") or ""))
    _analysis = (_src_row.script_json if _src_row and _src_row.script_json else {})
    doctor = preflight_script(script, analysis=_analysis, req=req, meta=payload.get("meta_json") or {},
                              target_duration_sec=_target, regen_attempts=0)
    if doctor["status"] in ("needs_regenerate", "blocked"):
        return {"status": doctor["status"], "reason": "；".join(
            f"{x['code']}：{x['reason']}" for x in doctor["issues"])[:300],
            "retry_action": "regenerate", "issues": doctor["issues"]}
    fixed_script = copy.deepcopy(doctor["script"])
    # 红线：沿用原幂等键，不因修复变 key（避免重复计费）。
    if isinstance(fixed_script.get("C8"), dict):
        fixed_script["C8"]["idempotency_key"] = old_key
    meta["idempotency_key"] = old_key
    meta["script_doctor"] = doctor_summary(doctor)
    meta["repair_count"] = int(meta.get("repair_count") or 0) + 1
    meta["repaired_at"] = datetime.utcnow().isoformat() + "Z"
    a_sid = str(getattr(row, "source_analysis_script_id", "") or
                meta.get("analysis_script_id") or
                (job.result_json or {}).get("analysis_script_id") or rid)
    out = _write_creation_for_job(db, job, a_sid, script=fixed_script, meta=meta, status="confirmed")
    return {**out, "status": "ok", "idempotency_key": old_key,
            "fixed": [str(x.get("code") or "") for x in doctor["fixed"]]}
