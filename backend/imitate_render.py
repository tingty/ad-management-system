# -*- coding: utf-8 -*-
"""V4.157 · 模仿创作视频：把已确认的 C1–C8 脚本桥接成视频出片快照。

职责边界：
- 只读「已确认」的创作脚本（meta.status=confirmed）+ 分析脚本 A1–A10，
  生成与「创意工作台 /cw-video/generate-jobs」同构的 ``prompt + meta``，
  写入 ``GenerationJob.request_json`` 并把任务推进到 ``submitting``，
  之后完全复用 creative_tasks 的成熟出片链路（提交 → 轮询 → 下载 → 复核 → 归档）。
- 防线复用（不另起炉灶）：品牌黄金词典、视频文字预检、证据契约、规格冻结、
  提示词契约、播放层叠加，全部调用既有纯函数，与手动出片口径一致。
- 费用红线：本模块**只在 render 端点内、用户完成确认闸门后**被调用；
  confirm 端点本身不调用、不设置任何 provider 字段。未确认脚本一律拒绝桥接。
"""
from __future__ import annotations

import copy
from typing import Optional

from sqlalchemy.orm import Session

# 防线纯函数（与 routers._cw_video_request_build 同源，避免出片口径漂移）
from brand_lexicon import build_lexicon, render_lexicon_block, build_text_overlay
from video_text_guard import repair_video_text, render_video_text_guard_block
from video_claims import video_evidence_context, audit_video_plan
from prompt_contract import build_prompt_contract, render_video_contract_block
from media_spec_library import video_target as spec_video_target

import imitate_creation_script as ics

# 桥接前的合规闸门：创作脚本 C7 的 blocking_issues 必须为空（确认时已校验，这里二次确认）
BRIDGE_VERSION = "imitate-render/1.0"


def build_render_snapshot(db: Session, job) -> dict:
    """从已确认脚本构造出片快照；返回 {status, prompt, meta, plan, ...}。

    失败一律返回 status=blocked/unavailable 且 reason 明确，**绝不**产出可提交快照。
    本函数只计算、不写库、不设置任何 provider 字段（写库由调用端点负责）。
    """
    res = job.result_json or {}
    req = job.request_json or {}
    rid = str(res.get("creation_script_id") or res.get("analysis_script_id") or "")
    if not rid:
        return {"status": "blocked", "reason": "任务未挂载创作脚本，无法出片"}
    row = ics._analysis_row(db, job, rid)
    if not row or not row.creation_json:
        return {"status": "blocked", "reason": "创作脚本不存在或无权访问"}
    payload = row.creation_json
    if str(payload.get("status") or "") != "confirmed":
        return {"status": "blocked", "reason": "创作脚本尚未通过确认闸门，未授权出片"}
    script = payload.get("script_json") or {}
    meta_json = payload.get("meta_json") or {}
    if str(meta_json.get("status") or "") != "confirmed" or not meta_json.get("idempotency_key"):
        return {"status": "blocked", "reason": "创作脚本缺少确认幂等键，未授权出片"}

    c1 = script.get("C1") or {}
    c2 = script.get("C2") or {}
    c3 = script.get("C3") or {}
    c5 = script.get("C5") or {}
    c6 = script.get("C6") or {}
    c7 = script.get("C7") or {}

    blocking = list(c7.get("blocking_issues") or [])
    if blocking:
        return {"status": "blocked", "reason": "创作脚本合规闸门未通过：" + "、".join(blocking[:5])}

    # ---- 分析脚本 A1–A10（证据契约 / 词典来源）----
    aid = str(res.get("analysis_script_id") or "")
    arow = ics._analysis_row(db, job, aid) if aid else None
    analysis = (arow.script_json if arow and arow.script_json else {})
    # 模仿创作的分析来自原片解构，不一定有落地页证据；video_evidence_context 对无证据
    # 的情况会返回「禁止量化承诺」硬约束，正是需要的保守口径，不臆造证据。

    platform = str(c1.get("platform") or req.get("target_platform") or "")
    aspect = str(c1.get("target_aspect") or req.get("target_aspect_ratio") or "9:16")
    ad_product = str(c1.get("ad_product") or req.get("target_ad_product") or "")
    duration_raw = c1.get("duration_max") or req.get("target_duration") or 15
    try:
        duration = int(duration_raw)
    except (TypeError, ValueError):
        duration = 15
    shots = list(c3.get("shots") or [])

    # ---- 构造 plan（与 VIDEO_JSON v2 同构：t/visual/camera/motion/vo）----
    plan = {
        "platform": platform,
        "aspect": aspect,
        "duration_sec": duration,
        "hook": str(c2.get("hook") or ""),
        "cta": str(c2.get("cta") or ""),
        "framework": str(c2.get("structure_role") or "") or "模仿重构",
        "shots": [],
    }
    for i, s in enumerate(shots, start=1):
        if s.get("keep") is False:
            continue
        plan["shots"].append({
            "t": str(s.get("tc_start") or s.get("index") or i),
            "visual": str(s.get("visual_prompt") or ""),
            "camera": str(s.get("camera") or s.get("movement_path") or ""),
            "motion": str(s.get("transition") or ""),
            # V4.88 无字策略：不把字幕/口播送进画面（品牌字由播放层叠加）
            "vo": "",
        })
    if not plan["shots"]:
        return {"status": "blocked", "reason": "创作脚本没有可出片镜头"}

    # ---- 品牌词典 / 文字预检 / 证据契约 / 规格冻结 ----
    lexicon = build_lexicon(analysis, plan, {})
    plan, text_guard, _repaired = repair_video_text(plan, analysis, {}, lexicon)
    claim_audit = audit_video_plan(plan, analysis)
    if claim_audit.get("status") == "needs_revision":
        bad = "；".join(str(v.get("reason") or v.get("field") or "")[:80]
                       for v in (claim_audit.get("violations") or [])[:3])
        return {"status": "blocked", "reason": "出片提示词未通过证据校验：" + bad}
    if text_guard.get("status") == "needs_revision":
        bad = "；".join(str(v.get("reason") or v.get("field") or "")[:80]
                       for v in (text_guard.get("violations") or [])[:3])
        return {"status": "blocked", "reason": "出片文字未通过预检：" + bad}

    spec_ref = spec_video_target(platform, aspect, duration, ad_product=ad_product)
    prompt_contract = build_prompt_contract(
        media_type="video", analysis=analysis, plan=plan,
        placement={"platform": platform, "ad_product": ad_product,
                   "target_aspect": aspect, "duration": duration,
                   "verification": spec_ref.get("verification")},
        text_policy=str(text_guard.get("text_policy") or "none"),
        approved_texts=list(text_guard.get("approved_texts") or []))

    parts: list[str] = []
    parts.append("产品：模仿创作视频重构（原片结构演绎，非复制原片素材）")
    parts.append(f"时长：{duration} 秒；比例：{aspect}")
    if plan.get("hook"):
        parts.append("开场钩子意图（用动作/反差表达，不作为上屏文字）：" + str(plan["hook"]))
    if plan.get("cta"):
        parts.append("收口动作意图（仅作为动作/叠加位，不绘制文字）：" + str(plan["cta"]))
    seg = []
    for s in plan["shots"]:
        line = "[%s] %s" % (s.get("t") or "", s.get("visual") or "")
        if s.get("camera"):
            line += "（运镜：%s）" % s["camera"]
        if s.get("motion"):
            line += "（动作/转场：%s）" % s["motion"]
        seg.append(line)
    if seg:
        parts.append("分镜：" + "；".join(seg))
    parts.append(video_evidence_context(analysis))
    parts.append(render_video_contract_block(prompt_contract))
    parts.append(render_lexicon_block(lexicon))
    parts.append(render_video_text_guard_block(text_guard))
    prompt = "\n".join(parts)

    meta = {
        "product": "模仿创作视频",
        "headline": plan.get("hook") or "模仿创作",
        "cta": plan.get("cta") or "立即下载",
        "spec": "1080x1920" if aspect == "9:16" else ("1080x1080" if aspect == "1:1" else "1920x1080"),
        "duration": duration,
        "aspect": aspect,
        "spec_ref": spec_ref,
        "prompt_contract_id": prompt_contract["prompt_id"],
        "prompt_contract": prompt_contract,
        "text_guard": text_guard,
        "text_policy": str(text_guard.get("text_policy") or "none"),
        "brand_lexicon": lexicon,
        "text_overlay": build_text_overlay(lexicon, plan, {}),
        "vision_audit": {"enabled": True, "frames": 3},
        # 溯源：脚本 id / 幂等键随出片任务冻结，便于核对本次出片用的是哪版脚本
        "imitate_script_id": rid,
        "imitate_idempotency_key": str(meta_json.get("idempotency_key") or ""),
        "imitate_bridge_version": BRIDGE_VERSION,
    }
    return {
        "status": "ok", "prompt": prompt, "meta": meta, "plan": plan,
        "platform": platform, "aspect": aspect, "duration": duration,
        "script_id": rid, "idempotency_key": str(meta_json.get("idempotency_key") or ""),
    }
