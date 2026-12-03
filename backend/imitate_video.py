# -*- coding: utf-8 -*-
"""V4.145 / V4.146 · 模仿创作视频。

V4.145：任务事实视图（只读列出 imitate_video 任务，owner 隔离）。
V4.146：源视频获取 —— 直链服务端代下载（SSRF 逐跳校验 + 200MB 流式落盘）+ 本地上传
复用 + ffmpeg 元数据（画幅/分辨率/帧率/音轨）+ 原片预览 + 任务创建（登记源视频快照）。

★ 费用红线：本模块绝不调用大模型、绝不提交视频生成。新建任务只写 GenerationJob
（kind='imitate_video'、stage='source_acquiring'、provider_config_id=None、
next_poll_at=None），worker 不会进入 submitting 分支。分析/创作/出片由 V4.147–V4.149 交付。

任务事实唯一来源：generation_jobs（kind='imitate_video'），复用 creative_tasks 租约
worker；本模块不维护任何进程内任务字典。
"""
from __future__ import annotations

import hashlib
import math
import os
import re
import uuid
from datetime import datetime

from sqlalchemy.orm import Session

from models import CreativeAssetSource, GenerationJob, User, ImitateAnalysisScript, ImitateCreationScript
from creative_tasks import VIDEO_KINDS

# 模仿创作视频在 generation_jobs.kind 中的取值
KIND = "imitate_video"
SOURCE_ACQUIRING = "source_acquiring"

# 落盘目录与静态前缀（与 routers.py / providers.py 同源）
UPLOAD_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "uploads")
FILES_PREFIX = "/files/"


def _uid(prefix: str = "") -> str:
    return prefix + uuid.uuid4().hex[:20]


# ---------------------------------------------------------------------------
# 元数据：用 imageio-ffmpeg 自带的 ffmpeg 解析（容器无 ffprobe，不依赖系统安装）
# ---------------------------------------------------------------------------
def probe_source_video(path: str) -> dict:
    """解析源视频元数据：时长/分辨率/画幅比/帧率/音轨有无。

    只用 imageio_ffmpeg 提供的 ffmpeg 二进制（无需 ffprobe）：执行 ``ffmpeg -i``
    解析 stderr 的 Duration / Stream 行。拿不到的字段留空字符串，不猜测（规格 §11.3）。
    """
    out: dict = {
        "duration_sec": None, "width": None, "height": None,
        "aspect_ratio": "", "fps": "", "has_audio": False, "codec": "", "raw": "",
    }
    try:
        import subprocess
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        proc = subprocess.run([exe, "-hide_banner", "-i", path],
                              capture_output=True, text=True, timeout=30)
        text = proc.stderr or ""
        out["raw"] = text[:2000]
    except Exception:
        return out
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
    if m:
        try:
            out["duration_sec"] = (int(m.group(1)) * 3600 + int(m.group(2)) * 60
                                   + float(m.group(3)))
        except (ValueError, TypeError):
            pass
    vline = ""
    for line in text.splitlines():
        if "Stream #" in line and "Video:" in line:
            vline = line
            break
    if vline:
        m = re.search(r"(\d{2,5})x(\d{2,5})", vline)
        if m:
            w, h = int(m.group(1)), int(m.group(2))
            out["width"], out["height"] = w, h
            g = math.gcd(w, h)
            if g:
                out["aspect_ratio"] = f"{w // g}:{h // g}"
        m = re.search(r"([\d.]+)\s*fps", vline)
        if m:
            out["fps"] = m.group(1)
        m = re.search(r"Video:\s*([A-Za-z0-9_-]+)", vline)
        if m:
            out["codec"] = m.group(1)
    out["has_audio"] = any("Stream #" in line and "Audio:" in line
                           for line in text.splitlines())
    return out


def file_sha256(path: str) -> str:
    """源视频 sha256（分块读，避免大文件一次性入内存）。"""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# 源视频登记（任务级快照写 GenerationJob.request_json；原件级复用 creative_asset_sources）
# ---------------------------------------------------------------------------
def _register_source(db: Session, user: User, *, path: str, source: str,
                     source_url: str, name: str, verdict: dict, meta: dict) -> dict:
    """把已落盘的源视频登记为 CreativeAssetSource（幂等：同 sha256 复用）。

    返回供 request_json / 预览使用的快照 dict。不改 /assets/upload-video 共享端点，
    避免影响现有素材库流程；登记失败不影响任务创建（降级为仅 request_json 快照）。
    """
    fname = os.path.basename(path)
    digest = ""
    try:
        digest = file_sha256(path)
    except Exception:
        pass
    snap = {
        "name": name or fname,
        "source": source,                       # url / upload
        "source_url": source_url or "",
        "file": FILES_PREFIX + fname,
        "file_path": path,
        "file_hash": digest,
        "container": verdict.get("container") or "",
        "bytes": verdict.get("bytes") or 0,
        "duration_sec": meta.get("duration_sec") or verdict.get("duration") or None,
        "width": meta.get("width") or verdict.get("width") or None,
        "height": meta.get("height") or verdict.get("height") or None,
        "aspect_ratio": meta.get("aspect_ratio") or "",
        "fps": meta.get("fps") or "",
        "has_audio": bool(meta.get("has_audio")),
        "codec": meta.get("codec") or "",
        "probe_available": bool(meta.get("duration_sec") or meta.get("width")),
    }
    # 只登记为「原件」，不参与素材库模板归并；同 hash 复用，避免重复落库。
    try:
        if digest and getattr(user, "id", None) is not None:
            existing = (db.query(CreativeAssetSource)
                        .filter(CreativeAssetSource.owner_id == user.id,
                                CreativeAssetSource.file_hash == digest)
                        .first())
            if not existing:
                db.add(CreativeAssetSource(
                    owner_id=user.id,
                    owner_name=getattr(user, "username", "") or "",
                    title=(name or fname)[:255],
                    source_type="url" if source == "url" else "video",
                    file=snap["file"],
                    source_url=(source_url or "")[:1024] or None,
                    media_kind="video",
                    width=snap["width"], height=snap["height"],
                    duration_sec=snap["duration_sec"],
                    file_hash=digest, status="imported",
                ))
                db.commit()
    except Exception:
        db.rollback()
    return snap


def create_task(db: Session, user: User, *, source_snapshot: dict,
                options: dict | None = None, rights_ack: bool = False) -> dict:
    """新建 imitate_video 任务：只写任务事实 + 源视频快照，不触发任何模型调用。

    费用安全：stage 停在 source_acquiring，provider_config_id / next_poll_at 均不设置，
    worker 不会领取（_claim 要求 next_poll_at 到期），更不会进入 submitting 分支。
    V4.147 把任务推进到分析阶段时才设置 next_poll_at。
    """
    opt = options or {}
    owner = getattr(user, "id", None)
    job_id = _uid("imv_")
    snap = dict(source_snapshot or {})
    # V4.165/F04：服务端按登记规格校验并冻结快照，不信任前端传入的平台 / 比例。
    spec_snapshot: dict = {}
    spec_id = str(opt.get("target_spec_id") or "").strip()
    if spec_id:
        from media_spec_library import entry_for_spec_id
        entry = entry_for_spec_id(spec_id)
        if not entry or entry.media != "video":
            raise ValueError(f"目标投放规格未在视频规格库登记：{spec_id}")
        spec_snapshot = {
            "target_spec_id": entry.spec_id,
            "target_platform": entry.platform,
            "target_ad_product": entry.ad_product,
            "target_aspect_ratio": (entry.aspect_ratios or [""])[0] or "",
            "target_duration_min": entry.duration_min,
            "target_duration_max": entry.duration_max,
            "spec_verification": entry.verification,
            "spec_version": "video/v1",
        }
    else:
        platform = str(opt.get("target_platform") or "").strip()
        if not platform:
            raise ValueError("请选择目标投放平台与版位规格")
        spec_snapshot = {"target_platform": platform[:64]}
    # V4.169：产品简报改为完全可选。V4.167 曾在建单时强制 require_brief，
    # 导致「上传参考视频 → 提交并自动分析」（本阶段不需要产品事实）被误拦 422。
    # 现在只做归一化冻结：填了就冻结并校验事实边界，没填则允许纯结构模仿并如实标注。
    # V4.173/R04：目标制作时长必须显式、有限、为正整数；默认 15 秒，且不得用 duration_max 冒充。
    try:
        target_duration_sec = int(opt.get("target_duration_sec") or 15)
    except (TypeError, ValueError):
        target_duration_sec = 0
    if target_duration_sec <= 0 or target_duration_sec > 300:
        raise ValueError("目标制作时长须为 1–300 秒的整数")
    # 规格登记了时长边界时，目标须落在区间内（不猜、不自动取上限）。
    _dmin = spec_snapshot.get("target_duration_min")
    _dmax = spec_snapshot.get("target_duration_max")
    try:
        if _dmin is not None and target_duration_sec < int(_dmin):
            raise ValueError(f"目标时长 {target_duration_sec}s 低于规格下限 {_dmin}s")
        if _dmax is not None and target_duration_sec > int(_dmax):
            raise ValueError(f"目标时长 {target_duration_sec}s 超过规格上限 {_dmax}s")
    except (TypeError, ValueError) as _e:
        if str(_e).startswith("目标时长"):
            raise
    from imitate_creative_brief import normalize_product_brief
    brief = normalize_product_brief(opt.get("product_brief"))
    creative_direction = str(opt.get("creative_direction") or "").strip()[:2000]
    req = {
        **snap,
        "name": snap.get("name") or "模仿创作视频",
        "rights_ack": bool(rights_ack),      # 权利声明留痕（规格 §11.2）
        **spec_snapshot,
        "target_duration": opt.get("target_duration") or "",
        "target_duration_sec": target_duration_sec,   # V4.173/R04：校验后冻结，权威目标时长
        "structure_fidelity": (opt.get("structure_fidelity") or "medium")[:16],
        "language": (opt.get("language") or "")[:32],
        "product_brief": brief,
        "creative_direction": creative_direction,
        # 原片只作为创作机制来源；具体产品事实一律以 product_brief 为准。
        "reference_analysis": {
            "source": "reference_video",
            "scope": "creative_mechanism_only",
            "analysis_script_id": "",   # 分析落库后由 result_json 的同一 id 追踪
        },
        # V4.154：一次提交后自动串联「分析 → 创作脚本 → 待确认」。
        # 仅作为任务标记；不设置任何 provider 字段，worker 分析/创作分支均不计费。
        "auto_pipeline": bool(opt.get("auto_pipeline")),
    }
    job = GenerationJob(
        job_id=job_id,
        kind=KIND,
        status="queued",
        stage=SOURCE_ACQUIRING,
        owner_id=owner,
        owner_name=getattr(user, "username", "") or "",
        request_json=req,
        progress=0,
        attempts=0,
        # 明确不设 provider_config_id / provider_task_id / next_poll_at
    )
    db.add(job)
    db.commit()
    return {"job_id": job_id, "status": job.status, "stage": job.stage}


# ---------------------------------------------------------------------------
# 任务事实视图
# ---------------------------------------------------------------------------
# V4.157 / 需求2：五阶段工作流。阶段由服务端按 stage/status 唯一推导，前端不自行推断。
_WORKFLOW_STEPS = ("原视频分析", "结果输出", "新视频脚本", "新视频创作", "创作完成")


def _public_status(status: str) -> str:
    """V4.175/R16：统一失败/停止态枚举，前端只认 cancelled，不再出现 canceled 原文。"""
    return "cancelled" if str(status or "") == "canceled" else str(status or "")


def _phase_of(stage: str, status: str) -> str:
    """面向用户的阶段事实；失败也停在发生阶段，不倒退也不伪装为生成中。"""
    st = str(stage or "")
    if st == "completed":
        return "completed"
    if st in ("submitting", "provider_pending", "downloading", "validating", "planning"):
        return "render"
    if st.startswith("creation") or st == "awaiting_confirm":
        return "creation"
    if st.startswith("analysis"):
        return "analysis"
    return "source"


def _workflow_step(stage: str, res: dict, status: str = "") -> tuple[int, str]:
    """返回 (当前阶段 1-5, 阶段名)。失败/取消停在发生阶段；成功末步才显示完成。"""
    # 保持 V4.157 既有口径：分析尚未出结果（含 analysis_pending）仍算第 1 步。
    if str(stage or "") in ("source_acquiring", "analysis_pending"):
        return 1, _WORKFLOW_STEPS[0]
    phase = _phase_of(stage, status)
    if phase == "completed":
        return 5, _WORKFLOW_STEPS[4]
    if phase == "render":
        return 4, _WORKFLOW_STEPS[3]
    if phase == "creation":
        return 3, _WORKFLOW_STEPS[2]
    if phase == "analysis":
        return 2, _WORKFLOW_STEPS[1]
    return 1, _WORKFLOW_STEPS[0]


_ACTIVE_PHASE_STAGES = {
    "source_acquiring", "analysis_pending", "creation_pending",
    "submitting", "provider_pending", "downloading", "validating",
}


def _can_poll(stage: str, status: str, cancel_requested: bool = False) -> bool:
    """V4.175/R16：只有真正能推进的任务才轮询，停态保留界面内容不再每 4 秒清空。"""
    if cancel_requested or _public_status(status) in (
            "succeeded", "failed", "cancelled", "needs_attention"):
        return False
    return str(stage or "") in _ACTIVE_PHASE_STAGES


def _task_view(j: GenerationJob) -> dict:
    req = j.request_json or {}
    res = j.result_json or {}
    public_status = _public_status(j.status or "")
    step, step_label = _workflow_step(j.stage or "", res, public_status)
    assets = [a for a in (res.get("assets") or []) if isinstance(a, dict)]
    final_url = ""
    for a in assets:
        if a.get("url"):
            final_url = str(a["url"])
            break
    now = datetime.utcnow()
    created = j.created_at
    submitted = getattr(j, "provider_submitted_at", None)
    total_elapsed = int((now - created).total_seconds()) if created else 0
    render_wait = int((now - submitted).total_seconds()) if submitted else None
    return {
        "job_id": j.job_id,
        "name": req.get("name") or req.get("source_name") or "",
        "status": public_status,
        "stage": j.stage or "",
        # V4.175/R16：阶段、状态、原因、可执行动作与可否下载统一由服务端下发。
        "phase": _phase_of(j.stage or "", public_status),
        "reason": j.error_message or str(res.get("note") or "")[:600],
        "retry_action": j.error_action or "",
        "can_download": bool(final_url or assets),
        "can_poll": _can_poll(j.stage or "", j.status or "", bool(getattr(j, "cancel_requested", False))),
        "deliverable_grade": str(res.get("deliverable_grade") or ""),
        "evidence_gate": str(res.get("evidence_gate") or ""),
        "provider_submitted_at": submitted.isoformat() if submitted else "",
        "render_wait_sec": render_wait,
        "total_elapsed_sec": total_elapsed,
        # 任务内只展示建单时冻结的资料来源，不混入顶部尚未提交的新任务表单。
        "frozen_material": {
            "source_name": str(req.get("source_name") or ""),
            "source_url": str(req.get("source_url") or ""),
            "product_brief_status": str((req.get("product_brief") or {}).get("status") or "needs_input"),
            "analysis_script_id": str(res.get("analysis_script_id") or ""),
            "creation_script_id": str(res.get("creation_script_id") or ""),
            "target_duration_sec": int(req.get("target_duration_sec") or 0),
        },
        "source": req.get("source") or req.get("source_url") or "",
        "source_url": req.get("source_url") or "",
        "source_file": req.get("file") or "",
        "aspect_ratio": req.get("aspect_ratio") or "",
        "duration_sec": req.get("duration_sec"),
        "rights_ack": bool(req.get("rights_ack")),
        "target_spec_id": req.get("target_spec_id") or "",
        # V4.167/E01：产品简报状态随任务事实下发，前端不自行推断
        "product_brief_status": (req.get("product_brief") or {}).get("status") or "needs_input",
        "product_brief_missing": (req.get("product_brief") or {}).get("missing") or [],
        "creative_direction": req.get("creative_direction") or "",
        "reference_analysis_scope": (req.get("reference_analysis") or {}).get("scope") or "",
        "analysis_script_id": res.get("analysis_script_id") or "",
        "analysis_cached": bool(res.get("analysis_cached")),
        # V4.148：创作脚本/确认闸门事实，前端只展示不自行推断
        "creation_script_id": res.get("creation_script_id") or "",
        "creation_status": res.get("creation_status") or "",
        "creation_cached": bool(res.get("creation_cached")),
        # V4.168/P0-A：创作脚本失败是服务端事实，前端据此如实显示「创作受阻」，不显示「等待中」。
        "creation_failed": (j.stage or "") == "creation_unavailable",
        # V4.168/P1：失败时的原始返回片段（已脱敏），供界面展开取证。
        "creation_raw_excerpt": str(res.get("creation_raw_excerpt") or "")[:600],
        "creation_idempotency_key": res.get("creation_idempotency_key") or "",
        "creation_cost_estimate": res.get("creation_cost_estimate") or {},
        # V4.157 / 需求2：五阶段工作流 + 成片信息
        "workflow_step": step,
        "workflow_label": step_label,
        "render_status": res.get("render_status") or "",
        "final_video_url": final_url,
        # V4.184：四维质量报告随任务下发，只报告、不自动重渲染。
        "quality_report": res.get("quality_report") or {},
        "final_video_spec": {
            "duration_sec": res.get("duration_sec") or 0,
            "duration_source": res.get("duration_source") or "",
            "aspect": str((res.get("spec_ref") or {}).get("target_aspect")
                          or (req.get("target_aspect_ratio") or "")),
            "delivery_status": res.get("delivery_status") or "",
        },
        "asset_ids": [str(a.get("asset_id") or "") for a in assets if a.get("asset_id")],
        "error_message": j.error_message or "",
        "error_code": j.error_code or "",
        "error_action": j.error_action or "",
        "created_at": j.created_at.isoformat() if j.created_at else "",
    }


def list_tasks(db: Session, user: User) -> list[dict]:
    """列出当前账号的模仿创作视频任务（只读，按创建时间倒序，owner 隔离）。

    V4.157 / 需求2：一次性带上分析脚本 A1–A10 与创作脚本 C1–C8 的 script_json，
    供任务卡片内折叠展示，避免前端逐卡 N+1 请求。
    """
    q = (db.query(GenerationJob)
         .filter(GenerationJob.kind == KIND)
         .order_by(GenerationJob.created_at.desc()))
    if getattr(user, "id", None) is not None:
        q = q.filter(GenerationJob.owner_id == user.id)
    jobs = q.limit(200).all()
    views = [_task_view(j) for j in jobs]
    # 按脚本 id 批量取脚本（owner 隔离），挂到对应任务视图
    wanted = {}
    for j, view in zip(jobs, views):
        res = j.result_json or {}
        for key, sid in (("analysis_script_json", res.get("analysis_script_id")),
                         ("creation_script_json", res.get("creation_script_id"))):
            if sid:
                wanted.setdefault(str(sid), []).append((view, key))
    if wanted:
        try:
            q = (db.query(ImitateAnalysisScript)
                 .filter(ImitateAnalysisScript.script_id.in_(list(wanted))))
            if getattr(user, "id", None) is not None:
                q = q.filter(ImitateAnalysisScript.owner_id == user.id)
            by_sid = {r.script_id: r for r in q.all()}
            # V4.174/R09：创作脚本按 job_id 从任务专属行取（owner 隔离），彻底与共享分析行隔离。
            cq = db.query(ImitateCreationScript)
            if getattr(user, "id", None) is not None:
                cq = cq.filter(ImitateCreationScript.owner_id == user.id)
            creation_by_job = {r.job_id: r for r in cq.all() if r.job_id}
            for sid, targets in wanted.items():
                # V4.165/F06：逐个 view/key 独立取源。
                for view, key in targets:
                    if key == "analysis_script_json":
                        # V4.173/R08：row.script_json 本体即 A1–A10（无第二层 script_json）。
                        row = by_sid.get(sid)
                        view[key] = row.script_json if row and isinstance(row.script_json, dict) else None
                    else:
                        # V4.174/R09：优先任务专属行；旧任务降级读共享分析行 creation_json。
                        crow = creation_by_job.get(view.get("job_id") or "")
                        payload = (crow.creation_json if crow and crow.creation_json else None) or (
                            (by_sid.get(sid).creation_json if by_sid.get(sid) else None) or {})
                        view[key] = payload.get("script_json") if isinstance(payload, dict) else None
        except Exception:
            pass  # 脚本读取失败不影响任务列表主体
    return views


def get_task(db: Session, user: User, job_id: str) -> GenerationJob | None:
    """owner 隔离取单个 imitate_video 任务（找不到返回 None，调用层翻 404）。"""
    q = db.query(GenerationJob).filter(GenerationJob.job_id == job_id,
                                       GenerationJob.kind == KIND)
    if getattr(user, "id", None) is not None:
        q = q.filter(GenerationJob.owner_id == user.id)
    return q.first()


def worker_kinds() -> tuple[str, ...]:
    """暴露给测试 / 运维：worker 当前接管的视频类 kind 集合。"""
    return VIDEO_KINDS
