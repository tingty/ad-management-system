# -*- coding: utf-8 -*-
"""V4.188 · 图片/视频视觉安全契约（提示层 + 验收层，不改模型权重）。

设计来源：Google Veo / OpenAI Sora 2 / Kling / Midjourney 官方提示词指南，
以及 VBench-2.0 关于人体保真度与解剖正确性的公开结论。核心原则：

1. 不堆通用负面词；按风险标签只选 3–6 个具体瑕疵。
2. 有负向字段的模型走字段，Midjourney 走 ``--no``，其余模型改成正面状态描述。
3. 构图规避优先：手/特写/快速动作不稳定时，先中景、持物、遮挡或分镜，不靠反复重抽。
4. 验收只标 ``needs_review``，不冒充自动通过，不自动重渲染（避免二次扣费）。

本模块是纯函数，不访问数据库、不调用模型、不修改既有流程。
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Iterable, Optional

CONTRACT_VERSION = "visual-safety/1.0"
MAX_NEGATIVE_TERMS = 6

RISK_LABELS = {
    "person": "人物出镜",
    "hands": "手部可见或持物交互",
    "closeup": "特写 / 近景",
    "fast": "快速动作或大幅运镜",
    "multi_person": "多角色同框",
    "mirror_screen": "镜子 / 屏幕 / 照片中的人像",
    "crowd": "人群背景",
    "product_interaction": "产品使用动作",
}

_RISK_PATTERNS = {
    "person": r"人物|真人|模特|演员|人脸|面孔|脸|人像|女人|男人|女孩|男孩|selfie|portrait|woman|man|person|human|face",
    "hands": r"手|手指|五指|握住|拿起|抓取|持物|组装|手势|hand|finger|grip|hold",
    "closeup": r"特写|近景|极近|微距|close.?up|macro|extreme",
    "fast": r"快速|奔跑|跑动|旋转|甩|跳跃|飞快|fast|rapid|running|spin|swift",
    "multi_person": r"两个|双人|多人|情侣|两人|two people|multiple people|couple",
    "mirror_screen": r"镜子|倒影|屏幕|照片|镜像|mirror|reflection|screen|photo",
    "crowd": r"人群|路人|街景|宴会|crowd|pedestrian|street",
    "product_interaction": r"产品|设备|使用|拿着|举起|试用|product|device|using",
}

_MODEL_RULES = (
    (r"midjourney|\bmj\b", "midjourney_no"),
    (r"veo|vertex|gemini|google", "negative_field"),
    (r"kling|keling|wan2|wanx|sdapi|stable.?diffusion|sdxl", "negative_field"),
    (r"runway|seedance|hailuo|minimax|sora|openai|dall|qwen|dashscope|generic|gateway",
     "positive_rewrite"),
)

_POSITIVE_BASE = (
    "构图稳定：单一视觉焦点；主体与背景边界清楚；场景延伸至画幅四边。",
    "风格一致：只用一种主导写实风格；材质、光线和透视来自同一场景逻辑。",
)

_POSITIVE_IMAGE = (
    "人物可见时保持自然人体比例、五官稳定、肢体连接自然；"
    "手部优先采用自然放置、部分遮挡、持物或出画构图。"
)

_POSITIVE_VIDEO = (
    "先以中景建立主体，再缓慢推进；每个镜头只安排一个主体动作和一次运镜；"
    "动作按可数节拍完成，接触点、重量和阴影可见；镜头间使用硬切，不用炫目转场掩盖问题。"
)

_POSITIVE_BY_RISK = {
    "person": "人物身份稳定：全程同一张脸、自然人体比例、两条手臂两条腿十根手指；服装与发型保持一致。",
    "hands": "手部可见时五指自然分离、与手腕连续连接，动作放慢并保持在画面中部。",
    "closeup": "特写只在主体已在较宽画幅稳定后出现，推进缓慢。",
    "fast": "快速动作使用中景或全景，手臂与腿部按关节自然摆动。",
    "multi_person": "多角色用年龄、轮廓、服装颜色和画面焦点明确区分；每个角色有唯一称呼与职责。",
    "mirror_screen": "镜面或屏幕中的人像明确标注为画面内影像，并与主体服装颜色区分。",
    "crowd": "背景人群作为不可辨识的远景处理，与主体保持明显空间距离。",
    "product_interaction": "产品结构、接口与按键保持同一形态，接触点与投影连续。",
}

# 风险标签 -> (负向字段词条, 无负向字段时的正面状态改写)
_NEGATIVE_BY_RISK = {
    "hands": (
        ("extra fingers", "fused fingers", "missing fingers", "deformed hands"),
        ("可见手部保持五指自然分离并与手腕连续连接",),
    ),
    "person": (
        ("extra limbs", "face morphing", "distorted facial features"),
        ("人物保持四肢、单一稳定面部与自然比例",),
    ),
    "multi_person": (
        ("duplicated person", "duplicated face", "extra people"),
        ("画面只呈现已明确标注的角色，背景保持为可区分的环境",),
    ),
    "closeup": (
        ("identity drift", "warped limbs"),
        ("面部特征与肢体比例在推进过程中保持一致",),
    ),
    "fast": (
        ("impossible motion", "motion smear", "frame tearing"),
        ("动作沿可预测轨迹完成，帧间轮廓清晰且接触关系连续",),
    ),
    "mirror_screen": (
        ("duplicated crowd figures", "morphing"),
        ("镜面影像与主体保持清晰边界和稳定位置",),
    ),
    "crowd": (
        ("distorted background faces", "duplicated crowd figures"),
        ("远景人群轮廓稳定且彼此分离",),
    ),
    "product_interaction": (
        ("object teleportation", "phase-through", "floating props"),
        ("道具与产品保持可见接触点和可信重量",),
    ),
}

_ALWAYS_NEGATIVE = {
    "image": ("impossible shadows",),
    "video": ("flicker", "temporal inconsistency"),
}


def normalize_model_family(model_family: str | None) -> str:
    """把供应商/模型标识归一成四种提示词编译模式。"""
    text = str(model_family or "").lower()
    for pattern, mode in _MODEL_RULES:
        if re.search(pattern, text):
            return mode
    return "positive_rewrite"


def infer_risk_tags(source_text: str | None,
                    explicit: Optional[Iterable[str]] = None) -> list[str]:
    """从简报/脚本文本推断风险标签；显式标签只增不减，便于调用方强制收紧。"""
    text = str(source_text or "")
    tags: list[str] = []
    for tag, pattern in _RISK_PATTERNS.items():
        if re.search(pattern, text, flags=re.I):
            tags.append(tag)
    for tag in (explicit or ()):
        key = str(tag).strip()
        if key in RISK_LABELS and key not in tags:
            tags.append(key)
    return tags


def _qa_expectations(media_type: str, tags: list[str]) -> list[dict]:
    expectations: list[dict] = []
    face_relevant = {"person", "multi_person", "mirror_screen"} & set(tags)
    if face_relevant:
        expectations.append({
            "check": "face_count",
            "method": "每 0.5 秒抽帧，全尺寸数脸；背景/半透明/半张脸都计入",
            "pass_rule": "过半抽样帧脸数等于出场人数；镜子/照片/屏幕允许 +1；人群镜头不数",
            "status": "needs_review",
        })
    if {"person", "hands", "closeup"} & set(tags):
        expectations.append({
            "check": "limb_geometry",
            "method": "仅在手/肢体清晰可见时检查关键点与比例",
            "pass_rule": "手指长度与关节方向自然、手腕连续、前臂上臂比例合理；看不清不算不合格",
            "status": "needs_review",
        })
    if media_type == "video" or "fast" in tags or "product_interaction" in tags:
        expectations.append({
            "check": "physical_plausibility",
            "method": "1/4 速完整复看，并比对首尾帧",
            "pass_rule": "无瞬移、穿模、漂浮道具、闪烁拖影；动作因果与接触阴影连续",
            "status": "needs_review" if media_type == "video" else "not_applicable",
        })
    return expectations


def compile_visual_contract(media_type: str,
                            model_family: str | None = None,
                            source_text: str | None = None,
                            explicit_risk_tags: Optional[Iterable[str]] = None) -> dict:
    """编译视觉安全契约。纯函数；同一输入得到同一输出，便于回溯。"""
    media = "video" if str(media_type).lower() == "video" else "image"
    mode = normalize_model_family(model_family)
    tags = infer_risk_tags(source_text, explicit_risk_tags)

    positive = list(_POSITIVE_BASE)
    positive.append(_POSITIVE_VIDEO if media == "video" else _POSITIVE_IMAGE)
    if "closeup" in tags and ({"fast", "hands"} & set(tags)):
        positive.insert(2, "安全构图优先：快速动作与手部特写分开处理；风险镜头降级为中景。")
    for tag in tags:
        line = _POSITIVE_BY_RISK.get(tag)
        if line and line not in positive:
            positive.append(line)

    candidates: list[tuple[str, str]] = []
    for tag in ("hands", "multi_person", "person", "fast", "closeup",
                "product_interaction", "mirror_screen", "crowd"):
        if tag not in tags:
            continue
        field_terms, rewrites = _NEGATIVE_BY_RISK[tag]
        for term in field_terms:
            if all(term != t for t, _ in candidates):
                candidates.append((term, rewrites[0] if rewrites else ""))
    for term in _ALWAYS_NEGATIVE[media]:
        if all(term != t for t, _ in candidates):
            candidates.append((term, ""))
    candidates = candidates[:MAX_NEGATIVE_TERMS]

    negative_terms = [t for t, _ in candidates]
    positive_rewrites = []
    for _, rewrite in candidates:
        if rewrite and rewrite not in positive_rewrites:
            positive_rewrites.append(rewrite)

    expectations = _qa_expectations(media, tags)
    digest_src = {
        "v": CONTRACT_VERSION, "m": media, "mode": mode,
        "tags": tags, "positive": positive, "negative": negative_terms,
    }
    contract_id = "VS-" + hashlib.sha256(json.dumps(
        digest_src, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:10]
    return {
        "version": CONTRACT_VERSION,
        "contract_id": contract_id,
        "media_type": media,
        "model_mode": mode,
        "risk_tags": tags,
        "positive_constraints": positive,
        "negative_terms": negative_terms,
        "positive_rewrites": positive_rewrites,
        "qa_expectations": expectations,
        "needs_review": bool(expectations),
        "review_note": ("本任务包含人物/动作/多人风险，按验收规则标 needs_review；"
                        "不自动判定通过，不自动重渲染。"),
    }


def render_visual_contract_block(contract: dict) -> str:
    """生成追加到出片提示词末尾的视觉安全块。"""
    if not isinstance(contract, dict):
        return ""
    lines = [
        "[VISUAL-SAFETY-1 · 视觉安全契约]",
        "执行优先级：本块高于泛化质量词；与上文动作或景别冲突时，采用本块的安全构图。",
        "正向约束：" + " ".join(str(x) for x in (contract.get("positive_constraints") or []) if x),
    ]
    terms = [str(x) for x in (contract.get("negative_terms") or []) if x]
    mode = str(contract.get("model_mode") or "positive_rewrite")
    if terms and mode == "midjourney_no":
        lines.append("模型负向参数：--no " + ", ".join(terms))
    elif terms and mode == "negative_field":
        lines.append("模型负向字段：" + ", ".join(terms))
    else:
        rewrites = [str(x) for x in (contract.get("positive_rewrites") or []) if x]
        lines.append("正面状态：" + ("；".join(rewrites) if rewrites
                                     else "主体结构、接触关系与光线保持一致"))
    lines.append("验收纪律：按 qa_expectations 留 needs_review；看不清不判错，不达标只返工不自动重渲染。")
    return "\n".join(lines)
