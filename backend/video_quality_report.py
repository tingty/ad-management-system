# -*- coding: utf-8 -*-
"""V4.184 · 成片质量报告（只报告，不改片、不重渲染、不二次扣费）。

复用成片视觉复核的抽帧通道与真实视觉模型四维质检：
- product_presence：产品是否清晰可辨；
- value_visibility：核心价值主张是否能被看见；
- visual_conflict：是否有明显视觉错误/拼接冲突；
- ocr：是否出现异常/错误文字。

设计红线：
* 无视觉模型 / 调用失败一律 `unavailable`，不冒充「已通过」；
* status=fail 只把交付等级降为 draft 并在任务结果中留报告，绝不自动重渲染（会二次扣费）；
* 只读取成片文件，不修改媒体。
"""
from __future__ import annotations

from typing import Optional

REPORT_VERSION = "video-quality-report/1.1"
DIMS = ("product_presence", "value_visibility", "visual_conflict", "ocr")


async def quality_report(video_path: str, duration_sec: float = 0,
                         model_cfg: Optional[dict] = None,
                         count: int = 3,
                         visual_contract: Optional[dict] = None) -> dict:
    """对成片抽 3 帧做四维质检，并附上视觉安全人工复核清单。"""
    import video_vision_audit as vva

    expectations = list((visual_contract or {}).get("qa_expectations") or [])
    visual_safety = {
        "status": "needs_review" if expectations else "not_applicable",
        "contract_id": str((visual_contract or {}).get("contract_id") or ""),
        "expectations": expectations,
        "needs_review": bool(expectations),
    }
    base = {"version": REPORT_VERSION, "frames_checked": 0, "checks": {},
            "note": "", "visual_safety": visual_safety,
            "needs_review": bool(expectations)}
    if not video_path:
        return {**base, "status": "unavailable", "reason": "成片路径为空"}
    try:
        frames, finfo = vva.extract_frames(video_path, duration_sec, count=count)
    except Exception as e:
        return {**base, "status": "unavailable",
                "reason": f"质量报告抽帧失败：{type(e).__name__}"}
    if not frames:
        return {**base, "status": "unavailable",
                "reason": str(finfo.get("reason") or "质量报告抽帧失败")[:160]}
    base["frames_checked"] = len(frames)
    base["times"] = finfo.get("times") or []

    collected: dict[str, list[str]] = {d: [] for d in DIMS}
    reasons: list[str] = []
    any_call = False
    for frame in frames:
        try:
            res = await vva.audit_image_quality(frame, model_cfg)
        except Exception as e:
            reasons.append(type(e).__name__)
            continue
        if res.get("status") == "unavailable":
            reasons.append(str(res.get("reason") or "视觉质检不可用")[:120])
            continue
        any_call = True
        for dim in DIMS:
            item = (res.get("checks") or {}).get(dim) or {}
            collected[dim].append(str(item.get("status") or "unverified"))
    if not any_call:
        return {**base, "status": "unavailable",
                "reason": ("视觉质检不可用：" + "；".join(reasons[:2])) if reasons
                          else "视觉质检未取得结论",
                "note": "未取得真实视觉质检结论；不冒充已通过，成片按未复核标注。"}

    checks: dict[str, dict] = {}
    for dim in DIMS:
        statuses = collected[dim] or ["unverified"]
        state = "fail" if "fail" in statuses else ("ok" if all(s == "ok" for s in statuses) else "unverified")
        checks[dim] = {"status": state, "frames": statuses}
    status = "fail" if any(c["status"] == "fail" for c in checks.values()) else (
        "ok" if all(c["status"] == "ok" for c in checks.values()) else "unverified")
    note = ("质量报告发现产品/价值/视觉/文字维度问题，已如实标 draft，不自动重渲染（会产生新费用）。"
            if status == "fail" else
            "质量报告未能覆盖全部维度，按 unverified 留痕。" if status == "unverified" else
            "质量报告四维均通过（仅代表模型可见判断，不替代人工投放验收）。")
    return {**base, "status": status, "checks": checks, "note": note}
