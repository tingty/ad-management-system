/**
 * V4.145–V4.149 · 模仿创作视频 —— 独立一级功能模块。
 *
 * V4.145：页面壳 + 后端任务列表只读展示。
 * V4.146：新建任务双入口（直链代下载 / 本地上传复用）+ 原片 <video> 预览 +
 *         元数据展示 + 权利声明确认 + 建任务。
 * V4.147：分析脚本 A1–A10 查看 / 编辑 / 导出（真实视觉模型，后台任务）。
 * V4.148：创作脚本 C1–C8（统一文本模型）+ 确认闸门 + 成本预估 + 幂等键；
 *         逐镜快捷编辑与全量 JSON 编辑；本版确认后只停在 creation_confirmed。
 * V4.149：按系统级 UI 规范重构——输入 / 下拉 / 文本域 / 按钮统一复用创意工作台样式；
 *         页面全部改为自上而下布局，任务列表由宽表改为纵向卡片，统一高度与间距。
 * V4.157：参考来源单选 + 链接自动截取；五阶段工作流（服务端 stage/status 唯一推导）；
 *         确认后经独立 render 端点打通真实付费出片。
 * V4.158：修复任务列表出现多条相同流程的问题——只展示最新一条任务的唯一流程子模块，
 *         不再对每条任务各渲染一份五阶段进度条与折叠面板。
 * V4.164（F01–F03）：链接来源串行获取建任务；render 补空 JSON body；确认后出片失败
 *         保留 creation_confirmed 状态并可「继续出片」，错误按真实闸门原因分类展示。
 * V4.167（E01–E03）：原输入卡内折叠「推广产品与创作要求」；产品事实与原片创作机制分离；
 *         模仿档位转成可验证规则；场景加密抽帧的结论带时码 / 可信度 / 创意假设标识。
 * V4.169：产品简报改为完全可选。上传参考视频即可「提交并自动分析」；填写简报仅用于
 *         提高新产品事实准确度，未填时按纯结构模仿出片并如实标注，不再拦截建任务。
 * V4.170：产品链接改为输入后自动解析（防抖 + 同 URL 去重 + 竞态保护 + 失败局部提示），
 *         不再要求手动点按钮；手动按钮保留为重试兜底。
 * V4.171：「源视频预览与元数据」从新建卡片内移到右侧滑出抽屉（复用 ctd 抽屉样式）；
 *         权利声明改为默认确认、隐藏勾选框，仅以只读标记展示「已默认确认」，仍传 true 留痕。
 * V4.172（提交一 · 产品输入可选）：
 *   - N01/N02：后端 A7 增产品观察、统一创作上下文；前端产品资料全部可选；
 *   - R01：链接失败显示结构化具体原因（error_type/reason），不再笼统报"未通过真实模型"；
 *   - R02：URL 变更立即失效旧序号并 AbortController 取消在飞请求；写入前核对 URL 与编辑版本，
 *         手工编辑字段不被自动结果覆盖；分析状态机 idle/running/succeeded/failed/skipped；
 *         提交即冻结当前选择，随后返回的分析不写入已确认任务。
 *   - R03：产品结果由长 JSON 截断改为结构化摘要 + 证据引用；原始快照仅存服务端。
 *   - 界面简化第一批：新建卡片拆为「原视频 / 产品信息（可选）」两栏，任务名与参数移入
 *         折叠设置摘要，主按钮统一「开始创作」（启动分析与策划，非立即付费渲染）。
 *
 * 业务逻辑保持不变；本版只改 UI 结构与样式。
 */
import { useCallback, useEffect, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import {
  api, imitateVideoApi, ImitateTask, ImitateSource,
  ImitateAnalysisScript, ImitateCreationScript, ImitateVideoSpec, ImitateModelReadiness,
  extractVideoUrl, downloadFile, fetchAuthBlob,
} from '../api'
import {
  UiActionRow, UiButton, UiCard, UiCheckRow, UiFormRow, UiInput,
  UiPanel, UiRadioRow, UiSelect, UiStack, UiTextarea,
} from '../ui'

type Msg = { kind: 'ok' | 'err'; text: string }
type Tab = 'url' | 'upload'

const A_LABELS: Record<string, string> = {
  A1: '全局规格', A2: '叙事骨架', A3: '内容布局', A4: '逐镜镜头表', A5: '运动轨迹',
  A6: '色彩光影', A7: '商业信息', A8: '音频', A9: '合规标记', A10: '可模仿结论',
}

const C_LABELS: Record<string, string> = {
  C1: '目标规格', C2: '结构方案', C3: '逐镜生成指令', C4: '风格方案',
  C5: '商业信息方案', C6: '字幕/话术方案', C7: '合规标注', C8: '生成参数',
}

const STAGE_LABEL: Record<string, string> = {
  source_acquiring: '获取源视频', analysis_pending: '分析脚本生成中',
  analysis_ready: '分析脚本就绪', analysis_unavailable: '分析不可用',
  creation_pending: '创作脚本生成中', creation_unavailable: '创作脚本不可用',
  awaiting_confirm: '待确认', creation_confirmed: '已确认待生成',
  planning: '创作策划', submitting: '提交中', provider_pending: '模型生成中',
  downloading: '下载校验中', validating: '复核中', completed: '已完成',
  canceled: '已停止', cancelled: '已停止',
}

const STATUS_LABEL: Record<string, string> = {
  queued: '排队中', running: '进行中', succeeded: '已完成',
  needs_attention: '需关注', failed: '失败', canceled: '已停止', cancelled: '已停止',
}

const GRADE_LABEL: Record<string, string> = {
  ok: '可投放成品', draft: '草稿 · 待人工核对', noncompliant: '不合格 · 仅供核对',
}

// V4.175/R13：确认区如实列出本版真实能力，不把「已保存参考」暗示为已生效视觉约束。
const CAPABILITY_NOTICE = '本次真实能力：整片 prompt 提交；未实现逐镜拼接、首帧图生视频与配音。产品图仅保存为参考，未参与视觉约束。'

/* V4.157 / 需求2：五阶段工作流定义。step 由服务端 task.workflow_step 下发，
 * 前端只用它决定展示样式，不自行推断阶段（服务端是唯一事实）。 */
const WORKFLOW_STEPS = ['原视频分析', '结果输出', '新视频脚本', '新视频创作', '创作完成']

/** 阶段状态：done 已完成 / active 进行中 / pending 未开始 / error 异常。
 *  step 为服务端下发的 1-5；status 决定异常态。 */
function stepState(step: number, idx: number, status: string): 'done' | 'active' | 'pending' | 'error' {
  const n = idx + 1
  const bad = status === 'failed' || status === 'needs_attention' || status === 'cancelled'
  if (n < step) return 'done'
  if (n > step) return 'pending'
  if (bad) return 'error'
  return 'active'
}

const COMMERCIAL_LABELS: Record<string, string> = {
  brand: '品牌', copy: '文案', sales: '销售信息', promotion: '促销信息',
}

function sourceLabel(s?: string): string {
  if (!s) return '—'
  if (s === 'url') return '链接'
  if (s === 'upload') return '上传'
  return s
}

function specLabel(spec?: ImitateVideoSpec): string {
  if (!spec) return '未选择'
  const ratio = (spec.aspect_ratios || [])[0] || '比例未登记'
  return `${spec.platform} · ${spec.ad_product || '默认版位'} · ${ratio}`
}

function MetaRow({ label, value }: { label: string; value: ReactNode }) {
  return (
    <div className="ui-kv-row">
      <span>{label}</span>
      <b>{value || '未知'}</b>
    </div>
  )
}

function ScriptDetails({ code, label, value }: { code: string; label: string; value: any }) {
  return (
    <details className="ui-script-details">
      <summary>{code} · {label}</summary>
      <pre>{JSON.stringify(value ?? {}, null, 2)}</pre>
    </details>
  )
}

/** V4.157 / 需求2：五阶段工作流进度条。 */
function WorkflowSteps({ step, status }: { step: number; status: string }) {
  return (
    <div className="ui-workflow">
      {WORKFLOW_STEPS.map((label, idx) => (
        <div className={`ui-workflow-step ${stepState(step, idx, status)}`} key={label}>
          <span className="ui-workflow-dot">{stepState(step, idx, status) === 'done' ? '✓' : idx + 1}</span>
          <span className="ui-workflow-label">{label}</span>
        </div>
      ))}
    </div>
  )
}

export default function ImitateVideo() {
  const [items, setItems] = useState<ImitateTask[]>([])
  // V4.166/F09：按 job_id 记住任务选择，轮询刷新不跳到最新任务。
  const [selectedJobId, setSelectedJobId] = useState<string | null>(
    () => (typeof localStorage !== 'undefined' ? localStorage.getItem('imv_selected_job') : null))
  // V4.176/方案A：loading 只表示「首屏尚无任务」，refreshing 表示已有任务时的后台静默刷新。
  // 二者分离，避免轮询 / 建任务后的 load() 把整块任务卡片和五阶段流程替换成「加载中…」。
  const [loading, setLoading] = useState(false)
  const [refreshing, setRefreshing] = useState(false)
  const [msg, setMsg] = useState<Msg | null>(null)
  // V4.176：模型就绪预检快照（只读）。页面加载与每次「开始创作」前刷新。
  const [readiness, setReadiness] = useState<ImitateModelReadiness | null>(null)

  // 新建区状态
  const [tab, setTab] = useState<Tab>('url')
  const [url, setUrl] = useState('')
  const [taskName, setTaskName] = useState('')
  const [source, setSource] = useState<ImitateSource | null>(null)
  const [acquiring, setAcquiring] = useState(false)
  // V4.171：权利声明改为默认确认（不展示勾选框）；仍以 true 传入后端留痕。
  const [rightsAck, setRightsAck] = useState(true)
  // V4.171：源视频预览与元数据改为右侧滑出抽屉
  const [sourceDrawerOpen, setSourceDrawerOpen] = useState(false)
  const [specs, setSpecs] = useState<ImitateVideoSpec[]>([])
  const [targetSpecId, setTargetSpecId] = useState('')
  const [structureFidelity, setStructureFidelity] = useState('high')
  const [language, setLanguage] = useState('')   // 空值 = 跟随原片
  // V4.173/R04：目标制作时长显式可见（默认 15 秒），与后端冻结值、出片 C1 同一字段。
  const [targetDurationSec, setTargetDurationSec] = useState(15)
  // V4.167/E01：产品事实与创作方向独立于原片分析，缺省为空，缺事实时不建任务。
  const [productUrl, setProductUrl] = useState('')
  const [productAnalysis, setProductAnalysis] = useState('')
  const [productSelling, setProductSelling] = useState('')
  const [productAudience, setProductAudience] = useState('')
  const [productGoal, setProductGoal] = useState('')
  const [creativeDirection, setCreativeDirection] = useState('')
  const [productImages, setProductImages] = useState<string[]>([])
  const [analyzingProduct, setAnalyzingProduct] = useState(false)
  const [creating, setCreating] = useState(false)
  // V4.172/R02：产品链接解析状态机（idle/running/succeeded/failed/skipped）+ 结构化摘要。
  type AnalysisState = 'idle' | 'running' | 'succeeded' | 'failed' | 'skipped'
  const [analysisState, setAnalysisState] = useState<AnalysisState>('idle')
  const [analysisReason, setAnalysisReason] = useState('')       // R01：结构化具体原因
  const [productSummary, setProductSummary] = useState<{
    name: string; category: string; selling: string[]; source: string;
  } | null>(null)
  const [autoAnalyzeHint, setAutoAnalyzeHint] = useState('')
  // V4.172/R02：竞态控制——URL 变更立即 ++seq 并 abort 在飞请求；写入前核对 url + 编辑版本。
  const analyzeSeqRef = useRef(0)
  const analyzeAbortRef = useRef<AbortController | null>(null)
  const analyzeTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const analyzeUrlRef = useRef('')            // 本轮解析对应的 URL
  const analyzedUrlRef = useRef('')           // 已成功解析过的 URL（去重）
  const manualEditRef = useRef({              // 手工编辑过的字段不被自动结果覆盖
    analysis: false, selling: false, audience: false,
  })
  const submitFrozenRef = useRef(false)       // 提交后冻结：随后返回的分析不写入已确认任务
  const fileRef = useRef<HTMLInputElement>(null)
  // V4.172/界面简化：折叠设置、产品详情、手工一句话输入
  const [settingsOpen, setSettingsOpen] = useState(false)
  const [productDetailOpen, setProductDetailOpen] = useState(false)
  const [manualNote, setManualNote] = useState('')

  // 分析脚本区状态（V4.147）
  const [scriptTask, setScriptTask] = useState<ImitateTask | null>(null)
  const [script, setScript] = useState<ImitateAnalysisScript | null>(null)
  const [scriptDraft, setScriptDraft] = useState('')
  const [scriptLoading, setScriptLoading] = useState(false)
  const [scriptEditing, setScriptEditing] = useState(false)
  const [analyzingId, setAnalyzingId] = useState('')

  // 创作脚本区状态（V4.148）
  const [creationTask, setCreationTask] = useState<ImitateTask | null>(null)
  const [creation, setCreation] = useState<ImitateCreationScript | null>(null)
  const [creationDraft, setCreationDraft] = useState('')
  const [creationLoading, setCreationLoading] = useState(false)
  const [creationEditing, setCreationEditing] = useState(false)
  // V4.174/R10：保存中锁定确认/出片，所有编辑请求带 revision；409 冲突后自动重载最新版本。
  const [savingCreation, setSavingCreation] = useState(false)
  const [creatingScriptId, setCreatingScriptId] = useState('')
  const [confirmingId, setConfirmingId] = useState('')
  const [feeAck, setFeeAck] = useState(false)
  // V4.175/R14–R15：原片预览走带鉴权 Blob；下载状态与失败原因在页面内闭环。
  const [sourcePreviewUrl, setSourcePreviewUrl] = useState('')
  const [sourcePreviewError, setSourcePreviewError] = useState('')
  const [downloadingId, setDownloadingId] = useState('')
  const [downloadFailedId, setDownloadFailedId] = useState('')
  const [commercialOptions, setCommercialOptions] = useState<Record<string, boolean>>({
    brand: false, copy: false, sales: false, promotion: false,
  })

  // V4.164/F03：刷新列表默认清提示；出片失败后调用 load(true) 保留刚写入的真实错误。
  // V4.176/方案A：已有任务一律走静默刷新——保留旧列表与五阶段流程，失败也不清空。
  // 只有首屏（items 为空且尚未加载过）才显示整块「加载中…」占位。
  const itemsRef = useRef<ImitateTask[]>([])
  const load = useCallback(async (preserveMsg = false, silent = false) => {
    const hasTasks = itemsRef.current.length > 0
    const background = silent || hasTasks
    if (background) setRefreshing(true)
    else setLoading(true)
    try {
      const next = await imitateVideoApi.tasks()
      itemsRef.current = next
      setItems(next)
      if (!preserveMsg) setMsg(null)
    } catch (e: any) {
      // 保留已渲染的任务列表与流程，只在顶部提示，界面不退回空白加载态。
      setMsg({ kind: 'err', text: e?.message || '任务列表加载失败（已保留上次结果）' })
    } finally {
      setRefreshing(false)
      setLoading(false)
    }
  }, [])

  useEffect(() => { void load() }, [load])

  // V4.176：模型就绪预检（只读，不调用模型）。失败只留空快照，不阻断任何操作。
  const refreshReadiness = useCallback(async () => {
    try { setReadiness(await imitateVideoApi.modelReadiness()) }
    catch { setReadiness(null) }
  }, [])
  useEffect(() => { void refreshReadiness() }, [refreshReadiness])

  // V4.154：媒体平台默认选中 Meta · Stories/Reels；规格由后端 media_spec_library 下发，
  // 前端不写死像素，只按平台/版位名称匹配默认项。
  useEffect(() => {
    void imitateVideoApi.videoSpecs()
      .then(r => {
        const list = r?.items || []
        setSpecs(list)
        setTargetSpecId(prev => prev || (list.find((s: ImitateVideoSpec) =>
          /meta/i.test(s.platform || '') && /stories|reels/i.test(`${s.ad_product || ''} ${(s.aspect_ratios || []).join(' ')}`)
        ) || list.find((s: ImitateVideoSpec) => /meta/i.test(s.platform || '')))?.spec_id || '')
      })
      .catch(() => setSpecs([]))
  }, [])

  // V4.157：轮询覆盖所有进行中阶段（含出片的 submitting~validating），
  // 让五阶段工作流与成片进度自动刷新，切页不中断、回到页面即可续看。
  const ACTIVE_STAGES = ['source_acquiring', 'analysis_pending', 'creation_pending',
    'submitting', 'provider_pending', 'downloading', 'validating']
  useEffect(() => {
    // V4.175/R16：服务端下发 can_poll，只有真正可推进的任务才轮询；
    // 停态保留当前界面内容，不再每 4 秒清空消息和编辑草稿。
    const hasActive = items.some(t => (typeof t.can_poll === 'boolean'
      ? t.can_poll : ACTIVE_STAGES.includes(t.stage || '')))
    if (!hasActive) return
    // V4.176/方案A：轮询走静默刷新，已有任务时不再隐藏五阶段流程。
    const id = window.setInterval(() => { void load(true, true) }, 4000)
    return () => window.clearInterval(id)
  }, [items, load])

  // ---------------- 分析脚本 ----------------
  const triggerAnalyze = async (t: ImitateTask) => {
    setAnalyzingId(t.job_id)
    setMsg(null)
    try {
      const r: any = await imitateVideoApi.analyze(t.job_id)
      setMsg({ kind: 'ok', text: r.cached ? '命中缓存，分析脚本已就绪' : '分析任务已提交，正在用真实视觉模型生成 A1–A10 脚本' })
      await load()
      if (r.cached || r.script_id) await openScript(t)
    } catch (e: any) {
      setMsg({ kind: 'err', text: e?.message || '触发分析失败' })
    } finally {
      setAnalyzingId('')
    }
  }

  const openScript = async (t: ImitateTask) => {
    setScriptTask(t)
    setScript(null)
    setScriptEditing(false)
    setScriptLoading(true)
    try {
      const s = await imitateVideoApi.analysisScript(t.job_id)
      setScript(s)
      setScriptDraft(JSON.stringify(s.script_json || {}, null, 2))
    } catch (e: any) {
      setMsg({ kind: 'err', text: e?.message || '分析脚本尚未生成' })
    } finally {
      setScriptLoading(false)
    }
  }

  const saveScriptLocal = () => {
    try {
      const parsed = JSON.parse(scriptDraft)
      setScript(s => s ? { ...s, script_json: parsed } : s)
      setScriptEditing(false)
      setMsg({ kind: 'ok', text: '分析草稿仅在本页供核对，不作为出片依据；请在创作脚本区编辑并保存真实版本。' })
    } catch {
      setMsg({ kind: 'err', text: 'JSON 格式不正确，请检查后重试' })
    }
  }

  const downloadScript = () => {
    if (!script) return
    const blob = new Blob([JSON.stringify(script.script_json || {}, null, 2)],
      { type: 'application/json;charset=utf-8' })
    const a = document.createElement('a')
    a.href = URL.createObjectURL(blob)
    a.download = `imitate-analysis-${script.script_id}.json`
    a.click()
    URL.revokeObjectURL(a.href)
  }

  // ---------------- 创作脚本 ----------------
  const openCreation = async (t: ImitateTask) => {
    setCreationTask(t)
    setCreation(null)
    setCreationEditing(false)
    setFeeAck(false)
    setCreationLoading(true)
    try {
      const s = await imitateVideoApi.creationScript(t.job_id)
      setCreation(s)
      setCreationDraft(JSON.stringify(s.script_json || {}, null, 2))
    } catch (e: any) {
      setMsg({ kind: 'err', text: e?.message || '创作脚本尚未生成' })
    } finally {
      setCreationLoading(false)
    }
  }

  const triggerCreation = async (t: ImitateTask) => {
    setCreatingScriptId(t.job_id)
    setMsg(null)
    try {
      const specId = t.target_spec_id || targetSpecId || ''
      if (!specId) {
        setMsg({ kind: 'err', text: '请先为该任务选择目标投放规格' })
        setCreationTask(t)
        return
      }
      const r: any = await imitateVideoApi.createCreationScript(t.job_id, {
        target_spec_id: specId,
        creation_options: commercialOptions,
      })
      setMsg({ kind: 'ok', text: r.cached ? '命中创作脚本缓存' : '创作脚本任务已提交，后台用统一文本模型生成 C1–C8' })
      await load()
      setCreationTask(t)
    } catch (e: any) {
      setMsg({ kind: 'err', text: e?.message || '触发创作脚本失败' })
    } finally {
      setCreatingScriptId('')
    }
  }

  const patchCreation = async (nextScript: Record<string, any>, note: string, okText: string) => {
    if (!creationTask || savingCreation) return
    setSavingCreation(true)
    try {
      const out = await imitateVideoApi.updateCreationScript(
        creationTask.job_id, nextScript, note, creation?.revision ?? null)
      setCreation(out)
      setCreationDraft(JSON.stringify(out.script_json || {}, null, 2))
      setCreationEditing(false)
      setFeeAck(false)
      setMsg({ kind: 'ok', text: okText })
      await load()
    } catch (e: any) {
      const detail = e?.detail
      const conflict = e?.status === 409 &&
        (detail?.blocked === 'revision_conflict' || /已被更新|请刷新后重试/.test(String(e?.message || '')))
      if (conflict) {
        setMsg({ kind: 'err', text: '创作脚本已被更新，请刷新后重试；已为你载入最新版本。' })
        setFeeAck(false)
        await openCreation(creationTask)
      } else {
        setMsg({ kind: 'err', text: e?.message || '创作脚本编辑失败' })
      }
    } finally {
      setSavingCreation(false)
    }
  }

  const saveCreation = () => {
    if (!creation) return
    try {
      void patchCreation(JSON.parse(creationDraft), '全量 JSON 编辑', '创作脚本已保存并重新计价，请重新确认')
    } catch {
      setMsg({ kind: 'err', text: 'JSON 格式不正确，请检查后重试' })
    }
  }

  const updateSection = (key: string, value: any, note: string) => {
    if (!creation) return
    void patchCreation({ ...(creation.script_json || {}), [key]: value }, note, '已保存并重新计价，请重新确认')
  }

  const updateFidelity = (fidelity: string) => {
    if (!creation) return
    const c2 = { ...(creation.script_json?.C2 || {}), fidelity }
    updateSection('C2', c2, `结构保持度调整为 ${fidelity}`)
  }

  const updateCommercialToggle = (key: string, retain: boolean) => {
    if (!creation) return
    const c5 = creation.script_json?.C5 || {}
    const toggles = { ...(c5.toggles || {}), [key]: retain }
    const items = (c5.items || []).map((it: any) => it?.type === key
      ? { ...it, retain, burn_in: retain, rewritten: retain ? it.rewritten : '' }
      : it)
    updateSection('C5', { ...c5, toggles, items }, `商业信息 ${COMMERCIAL_LABELS[key] || key} 保留项调整`)
  }

  const updateVoiceover = (text: string) => {
    if (!creation) return
    const c6 = { ...(creation.script_json?.C6 || {}), voiceover_text: text }
    updateSection('C6', c6, '口播改写稿更新')
  }

  const shots: any[] = (creation?.script_json?.C3?.shots || []) as any[]
  const moveShot = (index: number, delta: number) => {
    if (!creation) return
    const next = [...shots]
    const target = index + delta
    if (target < 0 || target >= next.length) return
    const tmp = next[index]
    next[index] = next[target]
    next[target] = tmp
    next.forEach((s, i) => { s.index = i + 1 })
    updateSection('C3', { ...(creation.script_json?.C3 || {}), shots: next }, '逐镜顺序调整')
  }
  const deleteShot = (index: number) => {
    if (!creation) return
    const next = shots.filter((_, i) => i !== index)
    next.forEach((s, i) => { s.index = i + 1 })
    updateSection('C3', { ...(creation.script_json?.C3 || {}), shots: next }, '删除镜头')
  }

  const confirmCreation = async (t: ImitateTask) => {
    setConfirmingId(t.job_id)
    setMsg(null)
    try {
      const r: any = await imitateVideoApi.confirmCreation(t.job_id, feeAck)
      setMsg({ kind: 'ok', text: `创作脚本已确认；幂等键 ${r.idempotency_key || '—'}，随后自动授权出片…` })
      await load()
      if (!creationTask || creationTask.job_id !== t.job_id) await openCreation(t)
      else setCreation(c => c ? { ...c, status: 'confirmed', meta_json: { ...(c.meta_json || {}), idempotency_key: r.idempotency_key } } : c)
    } catch (e: any) {
      setMsg({ kind: 'err', text: e?.message || '确认失败' })
    } finally {
      setConfirmingId('')
    }
  }

  /** V4.164/F03 + V4.182：按后端真实闸门原因与结构化 retry_action 分类，
   *  不把自动修复失败/合规阻断统一说成「请修改脚本」（前端无时码编辑入口，做不到）。 */
  const renderErrorText = (e: any, confirmed = false): string => {
    const raw = String(e?.message || '出片未启动').replace(/^请求失败 \d+: /, '')
    const detail = e?.detail && typeof e.detail === 'object' ? e.detail : {}
    const prefix = confirmed ? '脚本已确认，但' : ''
    if (/model_not_ready|模型未就绪/.test(raw) || detail?.blocked === 'model_not_ready') {
      return `${prefix}视频模型未就绪：请在「系统设置 → 大模型配置」测试 video 用途后继续出片。`
    }
    // V4.182：已尝试自动修复仍未解决的内容类问题，明确给用户可执行动作。
    if (detail?.retry_action === 'regenerate' || /自动修复未能解决/.test(raw)) {
      return `${prefix}自动修复未能解决脚本内容问题：${detail?.reason || raw}。请点阶段④「重试生成脚本」，系统会自动带上修正指令重新生成。`
    }
    if (detail?.retry_action === 'config') {
      return `${prefix}配置未就绪：${raw}。请到「系统设置 → 大模型配置」检查后重试。`
    }
    if (/render_blocked|合规闸门|未通过证据校验|未通过文字预检|没有可出片镜头|尚未通过确认闸门/.test(raw)) {
      return `${prefix}出片闸门未通过：${raw}。已自动尝试修复；若重试仍失败，请点「重试生成脚本」。`
    }
    if (/不可出片|请先完成确认闸门/.test(raw)) {
      return `${prefix}脚本状态已变化：${raw}。请刷新后重新确认。`
    }
    return `${prefix}出片未启动：${raw}。可点「继续出片」重试（将自动修复已知问题）。`
  }

  /** V4.164/F03：确认已成功但 render 失败时只重试 render，不重复确认、不重复计费。 */
  const renderOnly = async (t: ImitateTask) => {
    setConfirmingId(t.job_id)
    setMsg(null)
    try {
      const rr: any = await imitateVideoApi.render(t.job_id)
      setMsg({ kind: 'ok', text: rr.idempotent
        ? `命中幂等，沿用原出片任务 ${rr.job_id}。`
        : '已授权出片，后台开始生成（沿用已确认版本，不重复计费）。' })
    } catch (e: any) {
      setMsg({ kind: 'err', text: renderErrorText(e, true) })
    } finally {
      setConfirmingId('')
      await load(true)   // 保留刚写入的真实错误，load 默认会清消息
    }
  }

  /** V4.157：一次点击 = 确认闸门 + 授权出片（两段后端调用，闸门仍独立留痕）。 */
  const confirmAndRender = async (t: ImitateTask) => {
    setConfirmingId(t.job_id)
    setMsg(null)
    try {
      const r: any = await imitateVideoApi.confirmCreation(t.job_id, feeAck)
      try {
        const rr: any = await imitateVideoApi.render(t.job_id)
        setMsg({ kind: 'ok', text: rr.idempotent
          ? `命中幂等，沿用原出片任务 ${rr.job_id}。`
          : `已确认并授权出片（幂等键 ${r.idempotency_key || '—'}），后台开始整片生成，无需人工操作。` })
      } catch (e: any) {
        setMsg({ kind: 'err', text: renderErrorText(e, true) })
      }
      await load(true)
    } catch (e: any) {
      setMsg({ kind: 'err', text: e?.message || '确认失败' })
    } finally {
      setConfirmingId('')
    }
  }

  const downloadCreation = () => {
    if (!creation) return
    const blob = new Blob([JSON.stringify(creation.script_json || {}, null, 2)],
      { type: 'application/json;charset=utf-8' })
    const a = document.createElement('a')
    a.href = URL.createObjectURL(blob)
    a.download = `imitate-creation-${creation.script_id}.json`
    a.click()
    URL.revokeObjectURL(a.href)
  }

  // ---------------- 源视频 / 建任务 ----------------
  // V4.164/F01：返回源视频对象供建任务串行复用；不再让 createJob 依赖 setSource 后的旧 state。
  const acquireUrl = async (): Promise<ImitateSource | null> => {
    if (!url.trim()) { setMsg({ kind: 'err', text: '请填写视频直链' }); return null }
    setAcquiring(true)
    setMsg(null)
    try {
      const s = await imitateVideoApi.fetchSource(url.trim(), taskName.trim())
      setSource(s)
      setMsg({ kind: 'ok', text: `源视频获取成功：${s.width || '?'}×${s.height || '?'} · ${s.duration_sec?.toFixed(1) || '?'}s · ${s.aspect_ratio || '画幅未知'} · ${s.has_audio ? '有音轨' : '无音轨'}` })
      return s
    } catch (e: any) {
      setMsg({ kind: 'err', text: e?.message || '源视频获取失败' })
      return null
    } finally {
      setAcquiring(false)
    }
  }

  const uploadFile = async (file: File) => {
    setAcquiring(true)
    setMsg(null)
    try {
      const r = await api.uploadVideoAsset(file)
      const s: ImitateSource = {
        status: r.status, name: r.name, source: 'upload',
        file: r.path || r.url || '', file_path: r.path,
        duration_sec: r.duration_sec ?? null,
      }
      setSource(s)
      if (!taskName.trim()) setTaskName(file.name.replace(/\.[^.]+$/, ''))
      setMsg({ kind: 'ok', text: `已上传：${file.name}（${r.duration_sec?.toFixed(1) || '?'}s）。元数据将在建任务时补全。` })
    } catch (e: any) {
      setMsg({ kind: 'err', text: e?.message || '上传失败' })
    } finally {
      setAcquiring(false)
    }
  }

  // V4.172/R03：产品简报完全可选。手工一句话与链接结果合并，标注来源；提交时冻结快照。
  const buildBrief = () => {
    const sellingPoints = productSelling.split(/[\n；;]+/).map(s => s.trim()).filter(Boolean)
    // 手工一句话：作为原文留存；结构化字段优先用已填的自动/手工结果，未填时把一句话放进 product_analysis。
    const note = manualNote.trim()
    const brief = {
      product_url: productUrl.trim(),
      product_analysis: productAnalysis.trim() || note,
      selling_points: sellingPoints,
      audience: productAudience.trim(),
      conversion_goal: productGoal.trim(),
      images: productImages,
      manual_note: note,
      analysis_source: analysisState === 'succeeded' ? 'landing_analysis'
        : note ? 'manual_note' : productAnalysis.trim() ? 'manual' : '',
      analysis_state: analysisState,
    }
    return { brief }
  }

  // V4.172/R01：把后端归因 / 异常映射为短原因文案（error_type 决定措辞，绝不暴露密钥/上游原文）。
  const reasonOf = (failure: any, fallback: string): string => {
    const et = String(failure?.error_type || '')
    const map: Record<string, string> = {
      evidence_insufficient: '落地页证据不足（正文过少或含过期优惠）',
      fetch_failed: '落地页抓取失败（网址不可达或被拦截）',
      thin_content: '落地页正文过少，无法提取事实',
      model_not_configured: '未配置可用的真实大模型',
      auth: '模型鉴权失败（API Key / 地址有误）',
      rate_limit: '模型额度限流',
      timeout: '模型调用超时',
      network: '无法连接模型服务',
      upstream: '模型服务返回错误',
      invalid_response: '模型返回内容不是有效 JSON',
      parse_error: '模型返回内容不是有效 JSON',
    }
    return (failure?.reason && map[et]) ? `${map[et]}：${failure.reason}`
      : (failure?.reason || map[et] || fallback)
  }

  // V4.172/R03：从分析结果抽结构化摘要（产品名/品类/≤2 卖点/来源），不展示长 JSON 与原文证据。
  const summarizeProduct = (a: any) => ({
    name: String(a?.brand || a?.type || '').slice(0, 80) || '（未识别名称）',
    category: String(a?.industry || a?.type || '').slice(0, 80),
    selling: (Array.isArray(a?.advantages) ? a.advantages : [])
      .filter((x: any) => typeof x === 'string').slice(0, 2).map((x: string) => x.slice(0, 120)),
    source: a?.source === 'llm' ? '真实模型分析' : '本地结果',
  })

  // V4.172/R02：通用解析核心。URL 变更立即 ++seq + abort 在飞请求；结果写入前核对 url/seq/编辑版本；
  // 提交冻结后（submitFrozenRef）任何在飞结果都不回填。自动失败只作局部提示，原片主流程继续。
  const runProductAnalysis = async (rawUrl: string, auto: boolean) => {
    const targetUrl = rawUrl.trim()
    if (!targetUrl) {
      if (!auto) setMsg({ kind: 'err', text: '请先填写产品链接' })
      return
    }
    // 新一轮：先取消旧请求、递增序号、记录本轮 URL。
    if (analyzeAbortRef.current) { try { analyzeAbortRef.current.abort() } catch { /* noop */ } }
    const controller = new AbortController()
    analyzeAbortRef.current = controller
    const seq = ++analyzeSeqRef.current
    analyzeUrlRef.current = targetUrl
    setAnalyzingProduct(true)
    setAnalysisState('running')
    setAnalysisReason('')
    setAutoAnalyzeHint(auto ? '正在自动解析产品链接…' : '正在重新解析…')

    try {
      const a: any = await api.landingAnalysis({ url: targetUrl }, { signal: controller.signal })
      // 竞态门：序号 / URL / 提交冻结 任一不满足即丢弃结果。
      if (seq !== analyzeSeqRef.current || targetUrl !== productUrl.trim() || submitFrozenRef.current) return
      if (a?.source !== 'llm' || a?.model_info?.fallback) {
        const reason = reasonOf(a?.failure, '产品分析未通过真实模型')
        setAnalysisState('failed')
        setAnalysisReason(reason)
        setAutoAnalyzeHint(`未解析成功（${reason}）。将使用原视频产品继续，可重试或补充一句说明。`)
        if (!auto) setMsg({ kind: 'err', text: reason })
        return
      }
      // 成功：结构化摘要 + 证据引用；手工编辑过的字段不被覆盖。
      setProductSummary(summarizeProduct(a))
      if (!manualEditRef.current.analysis) setProductAnalysis(JSON.stringify(a, null, 2).slice(0, 6000))
      if (!manualEditRef.current.audience && a?.audience) setProductAudience(String(a.audience).slice(0, 300))
      const advantages = Array.isArray(a?.advantages) ? a.advantages : []
      if (!manualEditRef.current.selling && advantages.length) {
        setProductSelling(advantages.filter((x: any) => typeof x === 'string').join('；'))
      }
      analyzedUrlRef.current = targetUrl
      setAnalysisState('succeeded')
      setAutoAnalyzeHint('已解析：显示产品摘要，完整字段可在「查看/调整」中修改。')
      if (!auto) setMsg({ kind: 'ok', text: '产品分析完成，已填入结构化摘要' })
    } catch (e: any) {
      if (seq !== analyzeSeqRef.current || submitFrozenRef.current) return
      if (e?.name === 'AbortError') return   // 主动取消不是失败
      const failure = e?.detail || {}
      const reason = reasonOf(failure, e?.message || '产品链接分析失败')
      setAnalysisState('failed')
      setAnalysisReason(reason)
      setAutoAnalyzeHint(`未解析成功（${reason}）。将使用原视频产品继续，可重试或补充一句说明。`)
      if (!auto) setMsg({ kind: 'err', text: reason })
    } finally {
      if (seq === analyzeSeqRef.current) setAnalyzingProduct(false)
    }
  }

  // 手动按钮：显式重试，忽略去重（用户主动要求重新解析）。
  const analyzeProduct = () => {
    analyzedUrlRef.current = ''
    if (analyzeTimerRef.current) { clearTimeout(analyzeTimerRef.current); analyzeTimerRef.current = null }
    void runProductAnalysis(productUrl, false)
  }

  // V4.172/R02：URL 变更立即失效旧序号 + abort + 清理旧字段；稳定后 700ms 自动解析。
  useEffect(() => {
    const url = productUrl.trim()
    const looksLikeUrl = /^https?:\/\/[^\s]+$/i.test(url) && url.length >= 12
    if (!looksLikeUrl) {
      // 立即失效在飞请求（不等 700ms），清空则不解析。
      if (analyzeTimerRef.current) { clearTimeout(analyzeTimerRef.current); analyzeTimerRef.current = null }
      if (analyzeAbortRef.current) { try { analyzeAbortRef.current.abort() } catch { /* noop */ } }
      analyzeSeqRef.current += 1
      analyzedUrlRef.current = ''
      setProductSummary(null)
      setAnalysisState('idle')
      setAnalysisReason('')
      setAutoAnalyzeHint('')
      return
    }
    if (analyzedUrlRef.current === url) return   // 同链接已成功解析，避免重复调用
    if (analyzeTimerRef.current) clearTimeout(analyzeTimerRef.current)
    analyzeTimerRef.current = setTimeout(() => {
      analyzeTimerRef.current = null
      void runProductAnalysis(url, true)
    }, 700)
    return () => {
      if (analyzeTimerRef.current) { clearTimeout(analyzeTimerRef.current); analyzeTimerRef.current = null }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [productUrl])

  const uploadProductImage = async (file: File) => {
    setMsg(null)
    try {
      const r = await api.uploadAsset(file)
      setProductImages(prev => [...prev, r.path || r.url].filter(Boolean).slice(0, 6))
      setMsg({ kind: 'ok', text: `已上传产品参考图：${file.name}` })
    } catch (e: any) {
      setMsg({ kind: 'err', text: e?.message || '产品参考图上传失败' })
    }
  }

  const createJob = async () => {
    if (!rightsAck) { setMsg({ kind: 'err', text: '请勾选权利声明' }); return }
    if (!targetSpecId) { setMsg({ kind: 'err', text: '请选择目标投放规格' }); return }
    // V4.176：开始创作前刷新模型预检，让本次任务调用的模型状态可见。
    // 预检不阻断建任务：产品链接解析可选、失败回退原片；必选链路的硬门在各服务端入口。
    void refreshReadiness()
    // V4.172/R02：提交即冻结——取消在飞解析、递增序号，随后返回的结果不写入本次任务。
    submitFrozenRef.current = true
    if (analyzeTimerRef.current) { clearTimeout(analyzeTimerRef.current); analyzeTimerRef.current = null }
    if (analyzeAbortRef.current) { try { analyzeAbortRef.current.abort() } catch { /* noop */ } }
    analyzeSeqRef.current += 1
    const { brief } = buildBrief()
    setCreating(true)
    setMsg(null)
    try {
      // V4.164/F01：链接来源在提交时串行执行「获取 → 校验 → 建任务 → 分析」，
      // 直接使用返回值，避免 setSource 后仍读旧 state 导致 source 为空。
      let jobSource = source
      if (!jobSource && tab === 'url') {
        jobSource = await acquireUrl()
        if (!jobSource) { submitFrozenRef.current = false; return }   // acquireUrl 已写入真实错误，不覆盖
      }
      if (!jobSource) { submitFrozenRef.current = false; setMsg({ kind: 'err', text: '请先获取或上传源视频' }); return }
      const spec = specs.find(s => s.spec_id === targetSpecId)
      const r = await imitateVideoApi.createJob({
        file: jobSource.file_path || jobSource.file || '',
        source: jobSource.source || 'upload',
        source_url: jobSource.source_url || '',
        name: taskName.trim() || jobSource.name || '',
        rights_ack: rightsAck,
        options: {
          // V4.154：一次提交后自动串联「解析 → 分析脚本 → 创作脚本」，
          // 用户只需在脚本就绪后点「确认生成」。仅为任务标记，不触发付费分支。
          auto_pipeline: true,
          target_spec_id: targetSpecId,
          target_duration_sec: targetDurationSec,   // V4.173/R04：显式目标时长，禁用 duration_max 冒充
          target_platform: spec?.platform || '',
          target_ad_product: spec?.ad_product || '',
          target_aspect_ratio: (spec?.aspect_ratios || [])[0] || '',
          structure_fidelity: structureFidelity,
          language: language.trim() || '跟随原片',
          product_brief: brief,
          creative_direction: creativeDirection.trim(),
          reference_analysis: { source: 'reference_video', scope: 'creative_mechanism_only' },
        },
      })
      setMsg({ kind: 'ok', text: `任务已提交：${r.job_id}，尚未提交视频渲染费用；原片分析与文本策划可能产生模型 token 费用` })
      setSource(null)
      setSourceDrawerOpen(false)
      setTaskName(''); setUrl(''); setRightsAck(true)   // V4.171：默认授权，提交后恢复默认态
      // V4.172/U08：成功即清空新建区并复位分析状态，冻结保留（本次任务快照已提交）。
      setProductUrl(''); setProductAnalysis(''); setProductSelling(''); setProductAudience('')
      setProductGoal(''); setProductImages([]); setCreativeDirection(''); setManualNote('')
      setProductSummary(null); setAnalysisState('idle'); setAnalysisReason(''); setAutoAnalyzeHint('')
      setProductDetailOpen(false)
      manualEditRef.current = { analysis: false, selling: false, audience: false }
      if (fileRef.current) fileRef.current.value = ''
      // V4.176/方案A：建单成功即选中新任务并写入 localStorage，
      // 保证流程区对准刚提交的任务，不受旧选中项影响；刷新走静默，不隐藏已有流程。
      selectTask(r.job_id)
      await load(false, true)
      // 提交即自动进入分析阶段：模型未就绪时后端返回 422，任务停在源视频阶段并保留原因。
      try {
        const a: any = await imitateVideoApi.analyze(r.job_id)
        setMsg({ kind: 'ok', text: a?.cached
          ? '任务已提交，命中缓存：分析与创作脚本将自动生成，稍后点击「确认生成」。'
          : '任务已提交，系统正在自动解析原视频并生成分析/创作脚本，完成后会显示「确认生成」。' })
        await load(false, true)
      } catch (e: any) {
        setMsg({ kind: 'err', text: `任务已创建（${r.job_id}），但自动解析未启动：${e?.message || '模型未就绪'}。请在系统设置中测试对应模型后重试。` })
        await load(true, true)
      }
    } catch (e: any) {
      submitFrozenRef.current = false   // 建单失败：解冻，用户输入与解析能力都保留
      setMsg({ kind: 'err', text: e?.message || '创建任务失败' })
    } finally {
      setCreating(false)
    }
  }

  const switchTab = (t: Tab) => {
    setTab(t)
    setSource(null)
    setSourceDrawerOpen(false)
    setMsg(null)
  }

  // V4.157 / 需求1：粘贴即自动截取链接——去掉前后多余文字、引号、中文标点，
  // 只保留第一个合法 http(s) 直链（含 query）。空串表示未识别到链接，保留原文供用户检查。
  const onUrlChange = (raw: string) => {
    const cleaned = extractVideoUrl(raw)
    setUrl(cleaned || raw)
  }

  // V4.166/F09：始终只渲染一条流程；选中任务失效（被清理）时回落到最新任务。
  const visibleTask = items.find(t => t.job_id === selectedJobId) || items[0] || null
  const selectTask = (jobId: string) => {
    setSelectedJobId(jobId || null)
    if (typeof localStorage === 'undefined') return
    if (jobId) localStorage.setItem('imv_selected_job', jobId)
    else localStorage.removeItem('imv_selected_job')
    setCreationTask(null); setCreation(null)
    setScriptTask(null); setScript(null)
  }

  // V4.175/R14：<video> 不会自动带 Bearer；改为带鉴权 fetch → Blob → object URL，
  // 切换任务/卸载时 revoke；无权限、过期、文件缺失分别给可执行提示。
  useEffect(() => {
    if (!visibleTask?.source_file) {
      setSourcePreviewUrl('')
      setSourcePreviewError('')
      return
    }
    let alive = true
    let objectUrl = ''
    setSourcePreviewUrl('')
    setSourcePreviewError('')
    fetchAuthBlob(`/api/imitate-video/jobs/${encodeURIComponent(visibleTask.job_id)}/source`)
      .then(blob => {
        if (!alive) return
        objectUrl = URL.createObjectURL(blob)
        setSourcePreviewUrl(objectUrl)
      })
      .catch((e: any) => {
        if (!alive) return
        const text = e?.status === 403 || e?.status === 401 ? '无权限预览原片，请确认当前账号是否为任务 owner'
          : e?.status === 410 ? '原片授权已过期，请重新上传或重新生成链接'
            : e?.status === 404 ? '原片文件缺失，请重新上传参考视频'
              : e?.message || '原片预览失败'
        setSourcePreviewError(text)
      })
    return () => {
      alive = false
      if (objectUrl) URL.revokeObjectURL(objectUrl)
    }
  }, [visibleTask?.job_id, visibleTask?.source_file])

  // V4.175/R15：下载失败必须回到页面消息与按钮状态，保留一次点击重试入口。
  const downloadVideo = async (t: ImitateTask) => {
    if (downloadingId) return
    setDownloadingId(t.job_id)
    setDownloadFailedId('')
    setMsg(null)
    try {
      await downloadFile(`/api/imitate-video/jobs/${encodeURIComponent(t.job_id)}/download`)
      setMsg({ kind: 'ok', text: '成片已下载，请核对时长、编码与比例后再投放。' })
    } catch (e: any) {
      setDownloadFailedId(t.job_id)
      setMsg({ kind: 'err', text: e?.status === 403 ? '无权限下载该成片'
        : e?.status === 404 ? '成片文件缺失，请保留任务记录并联系管理员'
          : e?.message || '下载失败，请重试' })
    } finally {
      setDownloadingId('')
    }
  }

  return (
    <div className="ui-page">
      {msg && <div className={`ui-message ${msg.kind === 'err' ? 'err' : 'ok'}`}>{msg.text}</div>}

      {/* ---- V4.176：模型就绪预检（只读）---- */}
      {readiness && (
        <div className={`ui-message ${readiness.required_missing.length ? 'err' : 'ok'}`}>
          <div>{readiness.hint}</div>
          {readiness.required_missing.length > 0 && (
            <details className="ui-script-details">
              <summary>查看本次任务将调用的模型状态</summary>
              <div className="ui-kv">
                {readiness.items.map(i => (
                  <MetaRow key={i.usage}
                    label={`${i.label}${i.required ? '（必选）' : '（可选）'}`}
                    value={`${i.ready ? '就绪' : '未就绪'} · ${i.model || i.provider || '—'}${i.reason ? ` · ${i.reason}` : ''}`} />
                ))}
              </div>
            </details>
          )}
        </div>
      )}

      {/* ---- V4.172/界面简化：新建任务拆为「原视频 / 产品信息（可选）」两栏 ---- */}
      <UiCard title="新建任务" subtitle="提供原视频即可开始创作；产品信息可选，用于指定新产品。">
        <div className="ui-imv-create">
          <div className="ui-imv-create-grid">
            {/* 左栏：原视频（唯一必需输入） */}
            <section className="ui-imv-pane" aria-label="原视频">
              <h3 className="ui-imv-pane-title">原视频 <span className="ui-imv-required">必需</span></h3>
              <div className="ui-form">
                <UiFormRow label="参考来源">
                  <UiRadioRow name="iv-source" value={tab}
                    options={[{ value: 'url', label: '视频链接' }, { value: 'upload', label: '本地上传' }]}
                    onChange={v => switchTab(v as Tab)} />
                </UiFormRow>
                {tab === 'url' ? (
                  <UiFormRow label="视频直链" hint="粘贴分享文本会自动截取 http/https 链接；仅支持直链，≤200MB。">
                    <UiInput placeholder="粘贴视频直链或分享文本" value={url} onChange={e => onUrlChange(e.target.value)} />
                  </UiFormRow>
                ) : (
                  <UiFormRow label="本地视频" hint="支持 MP4 / MOV / WEBM / M4V，≤200MB；支持点击选择与拖入。">
                    <UiInput ref={fileRef} type="file" className="ui-file"
                      accept="video/mp4,video/quicktime,video/webm,.mp4,.mov,.webm,.m4v"
                      onChange={e => { const f = e.target.files?.[0]; if (f) void uploadFile(f) }} />
                  </UiFormRow>
                )}
                {acquiring && <div className="ui-field-hint">正在获取/上传源视频…</div>}
                {source && (
                  <UiActionRow>
                    <UiButton block onClick={() => setSourceDrawerOpen(true)}>
                      查看源视频预览与元数据（{source.name || sourceLabel(source.source)}{source.duration_sec ? ` · ${source.duration_sec.toFixed(1)}s` : ''}）
                    </UiButton>
                  </UiActionRow>
                )}
              </div>
            </section>

            {/* 右栏：产品信息（始终可选） */}
            <section className="ui-imv-pane" aria-label="产品信息">
              <h3 className="ui-imv-pane-title">产品信息 <span className="ui-imv-optional">可选</span></h3>
              <div className="ui-form">
                <div className="ui-field-hint">
                  不填则根据原视频中的产品创作；填写后可指定新产品。自动生成可能产生模型 token 费用。
                </div>
                <UiFormRow label="产品链接" htmlFor="iv-product-url">
                  <UiInput id="iv-product-url" value={productUrl}
                    onChange={e => { manualEditRef.current.analysis = false; setProductUrl(e.target.value) }}
                    placeholder="https://…（粘贴后自动解析）" />
                </UiFormRow>
                {/* R01/R02：局部状态提示——分析中 / 成功摘要 / 失败具体原因，均不阻断主流程 */}
                {analysisState === 'running' && <div className="ui-field-hint">{autoAnalyzeHint}</div>}
                {analysisState === 'failed' && (
                  <div className="ui-field-hint ui-imv-hint-warn">{autoAnalyzeHint}</div>
                )}
                {analysisState === 'succeeded' && productSummary && (
                  <div className="ui-imv-summary">
                    <div><b>{productSummary.name}</b>{productSummary.category ? ` · ${productSummary.category}` : ''}</div>
                    {productSummary.selling.length > 0 && <div>主推：{productSummary.selling.join('；')}</div>}
                    <div className="ui-field-hint">来源：{productSummary.source}</div>
                    <UiActionRow inline>
                      <UiButton onClick={() => setProductDetailOpen(v => !v)}>
                        {productDetailOpen ? '收起详情' : '查看/调整'}
                      </UiButton>
                      <UiButton disabled={!productUrl.trim() || analyzingProduct} onClick={() => analyzeProduct()}>
                        {analyzingProduct ? '解析中…' : '重新解析'}
                      </UiButton>
                    </UiActionRow>
                  </div>
                )}
                {/* U06：没有链接？一句话补充。U07：完整字段按需展开。 */}
                <details className="ui-script-details" id="iv-product-brief" open={productDetailOpen}>
                  <summary>手工补充一句话 / 查看调整完整字段</summary>
                  <div className="ui-form">
                    <UiFormRow label="一句话说明" htmlFor="iv-manual-note"
                      hint="例如：推广便携咖啡机，强调出差时方便收纳，面向经常旅行的人群。">
                      <UiTextarea id="iv-manual-note" rows={2} value={manualNote}
                        onChange={e => setManualNote(e.target.value)}
                        placeholder="用一句话描述产品、卖点与人群，系统自动整理为内部结构" />
                    </UiFormRow>
                    {autoAnalyzeHint && analysisState === 'failed' && (
                      <div className="ui-field-hint ui-imv-hint-warn">{autoAnalyzeHint}</div>
                    )}
                    <UiFormRow label="已有产品分析 / 事实摘要" htmlFor="iv-product-analysis"
                      hint="可粘贴已有产品分析 JSON 或文字；来源与链接结果分开标注。">
                      <UiTextarea id="iv-product-analysis" rows={4} value={productAnalysis}
                        onChange={e => { manualEditRef.current.analysis = true; setProductAnalysis(e.target.value) }}
                        placeholder="自动结果或手工粘贴" />
                    </UiFormRow>
                    <UiFormRow label="主推卖点" htmlFor="iv-product-selling">
                      <UiTextarea id="iv-product-selling" rows={3} value={productSelling}
                        onChange={e => { manualEditRef.current.selling = true; setProductSelling(e.target.value) }}
                        placeholder="一行一个，可用分号分隔" />
                    </UiFormRow>
                    <div className="ui-form-grid">
                      <UiFormRow label="目标人群" htmlFor="iv-product-audience">
                        <UiInput id="iv-product-audience" value={productAudience}
                          onChange={e => { manualEditRef.current.audience = true; setProductAudience(e.target.value) }} placeholder="选填" />
                      </UiFormRow>
                      <UiFormRow label="转化目标" htmlFor="iv-product-goal">
                        <UiInput id="iv-product-goal" value={productGoal}
                          onChange={e => setProductGoal(e.target.value)} placeholder="选填，例：安装 / 注册" />
                      </UiFormRow>
                    </div>
                    <UiFormRow label="自由创作要求" htmlFor="iv-direction">
                      <UiTextarea id="iv-direction" rows={2} value={creativeDirection}
                        onChange={e => setCreativeDirection(e.target.value)}
                        placeholder="例如：减少夸张运镜，强调真实使用场景" />
                    </UiFormRow>
                    <UiFormRow label="产品图（可选，已保存参考但未参与视觉约束）">
                      <UiInput type="file" className="ui-file" accept="image/*"
                        onChange={e => { const f = e.target.files?.[0]; if (f) void uploadProductImage(f) }} />
                      {productImages.length > 0 && (
                        <div className="ui-field-hint">已上传 {productImages.length} 张参考图，仅留痕、不锁定外观。</div>
                      )}
                    </UiFormRow>
                  </div>
                </details>
              </div>
            </section>
          </div>

          {/* U03：设置摘要（实际生效值）+ 按需展开；任务名自动生成移入此处。 */}
          <div className="ui-imv-settings">
            <UiActionRow>
              <UiButton block onClick={() => setSettingsOpen(v => !v)}>
                {settingsOpen ? '收起设置' : '调整设置'} · 平台：{specLabel(specs.find(s => s.spec_id === targetSpecId))} ｜
                时长：{targetDurationSec}s ｜
                创意沿用程度：{structureFidelity === 'high' ? '逐镜保留' : structureFidelity === 'medium' ? '保留钩子/CTA' : '叙事骨架'} ｜
                语言：{language.trim() || '跟随原片'}
              </UiButton>
            </UiActionRow>
            {settingsOpen && (
              <div className="ui-form">
                <div className="ui-form-grid">
                  <UiFormRow label="任务名称" htmlFor="iv-task-name">
                    <UiInput id="iv-task-name" value={taskName} onChange={e => setTaskName(e.target.value)}
                      placeholder="自动生成（源视频名 + 日期）" />
                  </UiFormRow>
                  <UiFormRow label="媒体平台" htmlFor="iv-target-spec">
                    <UiSelect id="iv-target-spec" value={targetSpecId} onChange={e => setTargetSpecId(e.target.value)}>
                      <option value="">请选择平台 + 版位</option>
                      {specs.map(s => (
                        <option key={s.spec_id} value={s.spec_id}>{specLabel(s)}</option>
                      ))}
                    </UiSelect>
                  </UiFormRow>
                  <UiFormRow label="创意沿用程度" htmlFor="iv-fidelity">
                    <UiSelect id="iv-fidelity" value={structureFidelity} onChange={e => setStructureFidelity(e.target.value)}>
                      <option value="high">逐镜保留（推荐）</option>
                      <option value="medium">保留钩子/CTA</option>
                      <option value="low">仅叙事骨架</option>
                    </UiSelect>
                  </UiFormRow>
                  <UiFormRow label="语言" htmlFor="iv-language">
                    <UiSelect id="iv-language" value={language} onChange={e => setLanguage(e.target.value)}>
                      <option value="">跟随原片</option>
                      <option value="en">英文</option>
                      <option value="zh">中文</option>
                    </UiSelect>
                  </UiFormRow>
                  <UiFormRow label="目标制作时长（秒）" htmlFor="iv-duration"
                    hint="以这里填写的数值为准：15/30 只是快捷预设，系统不会自动改成默认值或平台上限；须落在所选规格的时长区间内。">
                    <UiActionRow inline>
                      <UiButton active={targetDurationSec === 15} onClick={() => setTargetDurationSec(15)}>15 秒</UiButton>
                      <UiButton active={targetDurationSec === 30} onClick={() => setTargetDurationSec(30)}>30 秒</UiButton>
                      <UiInput id="iv-duration" type="number" min={1} max={300}
                        value={targetDurationSec}
                        onChange={e => setTargetDurationSec(Math.max(1, Math.min(300, parseInt(e.target.value, 10) || 15)))} />
                    </UiActionRow>
                  </UiFormRow>
                </div>
              </div>
            )}
          </div>

          <UiActionRow>
            {/* U05/主按钮：开始创作 = 启动原片分析与策划，非立即付费渲染 */}
            <UiButton variant="primary" block
              disabled={(!source && !(tab === 'url' && !!url.trim())) || creating || acquiring}
              onClick={() => void createJob()}>
              {creating ? '创建中…' : '开始创作'}
            </UiButton>
            <div className="ui-field-hint">启动视频分析与创作策划，非立即付费渲染；脚本就绪后仍需确认与费用授权。</div>
          </UiActionRow>
        </div>
      </UiCard>

      {/* ---- V4.171：右侧滑出抽屉 · 源视频预览与元数据（复用 ctd 抽屉样式） ---- */}
      {sourceDrawerOpen && source && (
        <>
          <div className="ctd-mask" onClick={() => setSourceDrawerOpen(false)} />
          <aside className="ctd" role="dialog" aria-label="源视频预览与元数据">
            <header className="ctd-head">
              <div className="ctd-title">源视频预览与元数据</div>
              <UiButton className="ivsd-close" title="关闭抽屉" onClick={() => setSourceDrawerOpen(false)}>×</UiButton>
            </header>
            <div className="ctd-body">
              <div className="ui-field-hint">{source.name || '—'} · {sourceLabel(source.source)}</div>
              <UiStack className="ivsd-body-stack">
                <video className="ui-video" src={api.fileUrl(source.file || '')} controls playsInline />
                <div className="ui-kv">
                  <MetaRow label="分辨率" value={source.width && source.height ? `${source.width}×${source.height}` : (source.source === 'upload' ? '建任务时补全' : '未知')} />
                  <MetaRow label="画幅比" value={source.aspect_ratio} />
                  <MetaRow label="时长" value={source.duration_sec ? `${source.duration_sec.toFixed(1)} 秒` : '未知'} />
                  <MetaRow label="帧率" value={source.fps} />
                  <MetaRow label="音轨" value={source.has_audio ? '有' : '无'} />
                  <MetaRow label="大小" value={source.bytes ? `${(source.bytes / 1024 / 1024).toFixed(1)} MB` : '—'} />
                </div>
                {/* V4.171：权利声明默认确认，隐藏勾选框，仅显示只读标记；rights_ack 仍以 true 留痕。 */}
                <div className="ui-badge-row">
                  <span className="ui-badge on">权利声明：已默认确认（仅学习创作结构并重新创作，将留痕）</span>
                </div>
              </UiStack>
            </div>
          </aside>
        </>
      )}

      {/* ---- 任务列表：宽表改为纵向卡片 ---- */}
      <UiCard title="任务列表" actions={<UiButton block onClick={() => void load()} disabled={loading || refreshing}>{(loading || refreshing) ? '刷新中…' : '刷新'}</UiButton>}>
        {/* V4.176/方案A：已有任务时始终渲染任务卡片与五阶段流程；刷新只更新按钮文案，不隐藏内容。 */}
        {loading && items.length === 0 && <div className="ui-empty">加载中…</div>}
        {!loading && !refreshing && items.length === 0 && <div className="ui-empty">暂无任务，请先在上方提交参考视频。</div>}
        {items.length > 0 && (
          <div className="ui-task-list">
            {/* V4.166/F09：单流程区 + 轻量任务选择器；仍只渲染一条五阶段流程。 */}
            {visibleTask ? [visibleTask].map(t => (
              <div className="ui-task-card" key={t.job_id}>
                <div className="ui-task-title">{t.name || t.job_id}</div>
                <div className="ui-task-id">任务号：{t.job_id}</div>
                {/* V4.166/F09：轻量任务选择器，仍只有一个流程区 */}
                <UiFormRow label="查看任务" htmlFor="iv-task-select">
                  <UiSelect id="iv-task-select" value={visibleTask?.job_id || ''}
                    onChange={e => selectTask(e.target.value)}>
                    <option value="">最新任务</option>
                    {items.map(x => (
                      <option key={x.job_id} value={x.job_id}>{x.name || x.job_id}</option>
                    ))}
                  </UiSelect>
                </UiFormRow>
                <div className="ui-badge-row">
                  <span className="ui-badge on">{STATUS_LABEL[t.status] || t.status}</span>
                  <span className="ui-badge">来源：{sourceLabel(t.source)}</span>
                  <span className="ui-badge">当前：{t.workflow_label || (t.stage ? (STAGE_LABEL[t.stage] || t.stage) : '—')}</span>
                  {/* V4.167/E01：产品事实来源与模仿档位随任务事实下发，不靠前端推断 */}
                  {t.product_brief_status && (
                    <span className="ui-badge">产品简报：{t.product_brief_status === 'ready' ? '已提供' : '待补充'}</span>
                  )}
                </div>

                {/* V4.157 / 需求2：五阶段工作流进度（服务端 stage/status 唯一推导） */}
                <WorkflowSteps step={t.workflow_step || 1} status={t.status} />

                {/* V4.175/R16：终态原因、下一步动作与冻结资料都来自任务本身 */}
                {(t.reason || t.retry_action) && (
                  <div className="ui-message err">
                    {t.reason || '当前任务需要人工处理'}{t.retry_action ? ` · ${t.retry_action}` : ''}
                  </div>
                )}
                <details className="ui-script-details">
                  <summary>冻结资料与版本（本任务，不含顶部未提交表单）</summary>
                  <div className="ui-kv">
                    <MetaRow label="阶段" value={t.phase || t.stage || '—'} />
                    <MetaRow label="产品简报状态" value={t.frozen_material?.product_brief_status || 'needs_input'} />
                    <MetaRow label="分析脚本" value={t.frozen_material?.analysis_script_id || '—'} />
                    <MetaRow label="创作脚本" value={t.frozen_material?.creation_script_id || '—'} />
                    <MetaRow label="目标时长" value={t.frozen_material?.target_duration_sec ? `${t.frozen_material.target_duration_sec}s` : '—'} />
                  </div>
                </details>

                <UiStack gap="tight">
                  {/* ① 原视频分析：直接预览原片 */}
                  <details className="ui-script-details" open>
                    <summary>① 原视频分析 · {t.aspect_ratio || '画幅未知'}{t.duration_sec ? ` · ${t.duration_sec.toFixed(1)}s` : ''}</summary>
                    <div className="ui-workflow-panel">
                      {t.source_file ? (
                        sourcePreviewError ? (
                          <div className="ui-message err">原片预览不可用：{sourcePreviewError}</div>
                        ) : sourcePreviewUrl ? (
                          <video className="ui-video" src={sourcePreviewUrl} controls playsInline />
                        ) : (
                          <div className="ui-field-hint">原片鉴权读取中…</div>
                        )
                      ) : (
                        <div className="ui-empty">原片文件缺失</div>
                      )}
                    </div>
                  </details>

                  {/* ② 结果输出：分析拆解 A1–A10，默认折叠 */}
                  <details className="ui-script-details">
                    <summary>② 结果输出 · 分析拆解 A1–A10（点击展开）</summary>
                    <div className="ui-workflow-panel">
                      {t.analysis_script_json && Object.keys(A_LABELS).length ? (
                        <div className="ui-script-list">
                          {Object.keys(A_LABELS).map(k => (
                            <ScriptDetails key={k} code={k} label={A_LABELS[k]} value={t.analysis_script_json?.[k] ?? {}} />
                          ))}
                        </div>
                      ) : (
                        <div className="ui-empty">分析拆解尚未生成</div>
                      )}
                      {/* V4.167/E03：结论是创意假设，音频未真实分析时明确标未知 */}
                      {t.analysis_script_json?.A10 && (
                        <div className="ui-field-hint">
                          {String(t.analysis_script_json.A10.hypothesis_notice || '为什么有效为创意假设，不是转化效果结论')}
                          {' · '}音频：{String(t.analysis_script_json.A8?.analysis_status || 'unavailable')}
                        </div>
                      )}
                    </div>
                  </details>

                  {/* ③ 新视频脚本：创作脚本 C1–C8，默认折叠 */}
                  <details className="ui-script-details">
                    <summary>③ 新视频脚本 · 全部策划内容 C1–C8（点击展开）</summary>
                    <div className="ui-workflow-panel">
                      {t.creation_script_json ? (
                        <div className="ui-script-list">
                          {Object.keys(C_LABELS).map(k => (
                            <ScriptDetails key={k} code={k} label={C_LABELS[k]} value={t.creation_script_json?.[k] ?? {}} />
                          ))}
                        </div>
                      ) : (
                        <div className="ui-empty">创作脚本尚未生成</div>
                      )}
                      {/* V4.166/F08：阶段③直达既有持久化编辑器，保存后确认与出片同用新版 */}
                      {t.creation_script_json && (
                        <UiButton block onClick={() => void openCreation(t)}>编辑并保存脚本</UiButton>
                      )}
                    </div>
                  </details>

                  {/* V4.168/P0-A+C：④ 新视频创作——按服务端事实显示真实状态；授权按钮与失败重试均在折叠区内可见 */}
                  <details className="ui-script-details" open={!!t.creation_failed || t.stage === 'awaiting_confirm' || t.stage === 'creation_confirmed'}>
                    <summary>④ 新视频创作 · {
                      t.creation_failed ? '创作受阻'
                        : t.stage === 'awaiting_confirm' ? '待授权出片'
                          : t.stage === 'creation_confirmed' ? '已确认 · 待出片'
                            : (t.workflow_step || 1) >= 4 ? (t.stage === 'completed' ? '已完成' : '生成中')
                              : t.stage === 'creation_pending' ? '脚本生成中'
                                : '等待中'
                    }</summary>
                    <div className="ui-workflow-panel">
                      {t.creation_failed ? (
                        <UiStack gap="tight">
                          <div className="ui-message err">{t.error_message || '创作脚本不可用'}{t.error_action ? ` · ${t.error_action}` : ''}</div>
                          {t.creation_raw_excerpt ? (
                            <details className="ui-script-details">
                              <summary>查看模型原始返回片段（脱敏）</summary>
                              <div className="ui-kv"><div className="ui-field-hint">{t.creation_raw_excerpt}</div></div>
                            </details>
                          ) : null}
                          <UiButton block disabled={!!creatingScriptId}
                            onClick={() => void triggerCreation(t)}>
                            {creatingScriptId === t.job_id ? '重新生成中…' : '重试生成脚本'}
                          </UiButton>
                        </UiStack>
                      ) : t.stage === 'awaiting_confirm' ? (
                        <UiStack gap="tight">
                          <div className="ui-field-hint">脚本已就绪，确认授权后将开始整片生成（将产生费用）。{CAPABILITY_NOTICE}</div>
                          <UiCheckRow checked={feeAck} onChange={setFeeAck}>
                            我已知晓成本预估与合规标注，确认并按此脚本开始出片（将产生费用）
                          </UiCheckRow>
                          <UiButton variant="primary" block
                            disabled={!feeAck || !!confirmingId || creationEditing || savingCreation}
                            onClick={() => void confirmAndRender(t)}>
                            {confirmingId === t.job_id ? '确认中…' : '确认生成'}
                          </UiButton>
                        </UiStack>
                      ) : t.stage === 'creation_confirmed' ? (
                        <UiStack gap="tight">
                          <div className="ui-message">脚本已确认，但出片尚未启动；继续出片会沿用已确认版本，不会重复计费。</div>
                          <UiButton variant="primary" block disabled={!!confirmingId}
                            onClick={() => void renderOnly(t)}>
                            {confirmingId === t.job_id ? '出片请求中…' : '继续出片'}
                          </UiButton>
                        </UiStack>
                      ) : (t.workflow_step || 1) >= 4 || t.stage === 'completed' ? (
                        <div className="ui-badge on">{t.stage ? (STAGE_LABEL[t.stage] || t.stage) : '生成中'} · 系统自动整片生成，无需人工操作</div>
                      ) : (
                        <div className="ui-empty">待分析脚本就绪后，系统将自动生成创作脚本并在此等待授权。</div>
                      )}
                    </div>
                  </details>

                  {/* ⑤ 新视频创作完成：成片预览 + 规格参数 */}
                  <details className="ui-script-details">
                    <summary>⑤ 新视频创作完成 · 成片预览</summary>
                    <div className="ui-workflow-panel">
                      {t.final_video_url ? (
                        <UiStack gap="tight">
                          <video className="ui-video" src={api.fileUrl(t.final_video_url)} controls playsInline />
                          {/* V4.175/R15：下载中禁用、失败保留原因并可直接重试 */}
                          <UiButton block disabled={!!downloadingId}
                            onClick={() => void downloadVideo(t)}>
                            {downloadingId === t.job_id ? '下载中…'
                              : downloadFailedId === t.job_id ? '重试下载' : '下载成片'}
                          </UiButton>
                          {t.can_download === false && (
                            <div className="ui-field-hint">当前成片不可下载，请先按提示处理任务状态。</div>
                          )}
                          <div className="ui-kv">
                            <MetaRow label="比例" value={t.final_video_spec?.aspect || '—'} />
                            <MetaRow label="时长" value={t.final_video_spec?.duration_sec ? `${Number(t.final_video_spec.duration_sec).toFixed(1)} 秒` : '—'} />
                            <MetaRow label="时长来源" value={t.final_video_spec?.duration_source || '—'} />
                            <MetaRow label="交付状态" value={t.final_video_spec?.delivery_status || '—'} />
                            <MetaRow label="交付等级" value={t.deliverable_grade ? (GRADE_LABEL[t.deliverable_grade] || t.deliverable_grade) : '—'} />
                            <MetaRow label="渲染等待" value={t.render_wait_sec != null ? `${t.render_wait_sec} 秒` : '历史任务无受理时刻'} />
                            <MetaRow label="总耗时" value={t.total_elapsed_sec != null ? `${t.total_elapsed_sec} 秒` : '—'} />
                          </div>
                          {Object.keys(t.quality_report || {}).length > 0 && (
                            <UiPanel title="成片质量报告" subtitle="V4.184 · 四维质检只报告，不自动重渲染（避免二次扣费）">
                              <div className="ui-kv">
                                <MetaRow label="报告状态" value={String((t.quality_report as any)?.status || '—')} />
                                <MetaRow label="抽帧数" value={String((t.quality_report as any)?.frames_checked || '—')} />
                                {Object.entries((t.quality_report as any)?.checks || {}).map(([dim, v]: [string, any]) => (
                                  <MetaRow key={dim} label={dim} value={String(v?.status || '—')} />
                                ))}
                              </div>
                              {(t.quality_report as any)?.note && (
                                <div className="ui-field-hint">{String((t.quality_report as any).note)}</div>
                              )}
                            </UiPanel>
                          )}
                        </UiStack>
                      ) : (
                        <div className="ui-empty">成片尚未生成</div>
                      )}
                    </div>
                  </details>

                  {/* V4.168/P0-C：确认/继续出片按钮已移入阶段④折叠区，避免折叠区外按钮与「等待中」文案脱节。 */}

                  {/* 异常态：如实展示原因与唯一动作，不冒充成功。创作受阻已在阶段④内展示+重试，不重复。 */}
                  {(t.status === 'failed' || t.status === 'needs_attention') && t.error_message && !t.creation_failed && (
                    <div className="ui-message err">{t.error_message}{t.error_action ? ` · ${t.error_action}` : ''}</div>
                  )}
                  {/* V4.168/P0-A：创作脚本失败改由阶段④内「重试生成脚本」专用按钮处理；底部只兜底分析失败。 */}
                  {t.stage === 'analysis_unavailable' && (
                    <UiButton block disabled={!!analyzingId}
                      onClick={() => void triggerAnalyze(t)}>
                      重试自动解析
                    </UiButton>
                  )}
                </UiStack>
              </div>
            )) : null}
          </div>
        )}
      </UiCard>

      {/* ---- 分析脚本查看 / 编辑（A1–A10）---- */}
      {scriptTask && (
        <UiCard
          title={`分析脚本 A1–A10 · ${scriptTask.name || scriptTask.job_id}`}
          subtitle={script?.meta_json?.model
            ? `模型：${String(script.meta_json.provider || '')} / ${String(script.meta_json.model)}${script?.meta_json?.frames ? ` · 抽帧 ${String(script.meta_json.frames)} 张` : ''}`
            : '真实视觉模型分析'}
          actions={(
            <>
              {script && !scriptEditing && (
                <>
                  <UiButton block onClick={() => setScriptEditing(true)}>编辑</UiButton>
                  <UiButton block onClick={downloadScript}>导出 JSON</UiButton>
                </>
              )}
              <UiButton block onClick={() => { setScriptTask(null); setScript(null) }}>关闭</UiButton>
            </>
          )}
        >
          {scriptLoading && <div className="ui-empty">加载分析脚本…</div>}
          {!scriptLoading && !script && (
            <div className="ui-empty">尚无分析脚本。可在任务卡片点击「生成分析脚本」（使用系统已配置的真实视觉模型）。</div>
          )}
          {!scriptLoading && scriptEditing && (
            <UiStack>
              <UiTextarea value={scriptDraft} onChange={e => setScriptDraft(e.target.value)} className="ui-json-textarea" />
              <UiActionRow>
                <UiButton variant="primary" block onClick={saveScriptLocal}>保存草稿</UiButton>
                <UiButton block onClick={() => { setScriptEditing(false); setScriptDraft(JSON.stringify(script?.script_json || {}, null, 2)) }}>取消</UiButton>
              </UiActionRow>
            </UiStack>
          )}
          {!scriptLoading && !scriptEditing && script?.script_json && (
            <div className="ui-script-list">
              {Object.keys(A_LABELS).map(k => (
                <ScriptDetails key={k} code={k} label={A_LABELS[k]} value={script.script_json?.[k] ?? {}} />
              ))}
            </div>
          )}
        </UiCard>
      )}

      {/* ---- 创作脚本查看 / 编辑 / 确认（C1–C8）---- */}
      {creationTask && (
        <UiCard
          title={`创作脚本 C1–C8 · ${creationTask.name || creationTask.job_id}`}
          subtitle={`${creation?.meta_json?.model ? `模型：${String(creation.meta_json.provider || '')} / ${String(creation.meta_json.model)}` : '统一文本模型'}${creation?.script_json?.C1?.spec_id ? ` · 规格：${String(creation.script_json.C1.spec_id)}` : ''}${creation?.meta_json?.idempotency_key ? ` · 幂等键：${String(creation.meta_json.idempotency_key)}` : ''}`}
          actions={(
            <>
              {creation && !creationEditing && (
                <>
                  <UiButton block onClick={() => setCreationEditing(true)}>JSON 编辑</UiButton>
                  <UiButton block onClick={downloadCreation}>导出 JSON</UiButton>
                </>
              )}
              <UiButton block onClick={() => { setCreationTask(null); setCreation(null) }}>关闭</UiButton>
            </>
          )}
        >
          {creationLoading && <div className="ui-empty">加载创作脚本…</div>}
          {!creationLoading && !creation && (
            <div className="ui-empty">
              {creationTask.stage === 'creation_pending'
                ? '创作脚本正在后台生成，可切页等待，回到本页点击刷新即可。'
                : '尚无创作脚本。请先在任务卡片点击「生成创作脚本」。'}
            </div>
          )}

          {creation && (
            <UiStack>
              <UiFormRow label="结构保持度" htmlFor="iv-creation-fidelity">
                <UiSelect id="iv-creation-fidelity" value={String(creation.script_json?.C2?.fidelity || 'medium')}
                  onChange={e => updateFidelity(e.target.value)}>
                  <option value="high">高（逐镜保留）</option>
                  <option value="medium">中（保留钩子/CTA）</option>
                  <option value="low">低（仅叙事骨架）</option>
                </UiSelect>
              </UiFormRow>

              <UiPanel title="成本预估" subtitle={`${creation.script_json?.C8?.estimated_cost?.amount ?? '—'} ${String(creation.script_json?.C8?.estimated_cost?.currency || 'USD')} · ${String(creation.script_json?.C8?.estimated_cost?.note || '工程预估，非供应商报价')}`} />

              <UiPanel title="商业信息保留" subtitle="勾选后必须改写，不逐字复制原文。">
                <UiStack gap="tight">
                  {Object.keys(COMMERCIAL_LABELS).map(k => (
                    <UiCheckRow key={k} checked={!!creation.script_json?.C5?.toggles?.[k]}
                      onChange={v => updateCommercialToggle(k, v)}>
                      {COMMERCIAL_LABELS[k]}
                    </UiCheckRow>
                  ))}
                </UiStack>
              </UiPanel>

              <UiFormRow label="口播改写稿" hint="仅交付文案，人工配音。">
                <UiTextarea value={String(creation.script_json?.C6?.voiceover_text || '')}
                  onChange={e => setCreation(s => s ? {
                    ...s,
                    script_json: { ...(s.script_json || {}), C6: { ...(s.script_json?.C6 || {}), voiceover_text: e.target.value } },
                  } : s)}
                  onBlur={() => updateVoiceover(String(creation.script_json?.C6?.voiceover_text || ''))} />
              </UiFormRow>

              <UiPanel title="逐镜指令" subtitle="可调整顺序或删除镜头；每次修改都会自动重新计价并作废旧幂等键。">
                {shots.length === 0 ? <div className="ui-empty">暂无镜头指令。</div> : (
                  <div className="ui-shot-list">
                    {shots.map((s, i) => (
                      <div className="ui-shot-card" key={`${s.index || i}-${i}`}>
                        <div className="ui-shot-head">
                          <span className="ui-badge on">#{s.index || i + 1}</span>
                          <span className="ui-badge">{[s.tc_start, s.tc_end].filter(Boolean).join('→') || '时码未定'}</span>
                          <span className="ui-badge">时长 {s.duration || '—'}</span>
                          {s.narrative_role && <span className="ui-badge">{({ hook: '钩子', scene: '场景', proof: '证明', lifestyle: '生活', cta: 'CTA' } as Record<string, string>)[s.narrative_role] || s.narrative_role}</span>}
                        </div>
                        <div className="ui-shot-line"><span>画面指令：</span>{s.visual_prompt || '—'}</div>
                        <div className="ui-shot-line"><span>运镜：</span>{s.camera || s.movement_path || '—'}</div>
                        <UiActionRow inline>
                          <UiButton disabled={i === 0} onClick={() => moveShot(i, -1)}>上移</UiButton>
                          <UiButton disabled={i === shots.length - 1} onClick={() => moveShot(i, 1)}>下移</UiButton>
                          <UiButton onClick={() => deleteShot(i)}>删除</UiButton>
                        </UiActionRow>
                      </div>
                    ))}
                  </div>
                )}
              </UiPanel>

              {creationEditing && (
                <UiStack>
                  <UiTextarea value={creationDraft} onChange={e => setCreationDraft(e.target.value)} className="ui-json-textarea" />
                  <UiActionRow>
                    <UiButton variant="primary" block disabled={savingCreation} onClick={saveCreation}>
                      {savingCreation ? '保存中…' : '保存创作脚本'}
                    </UiButton>
                    <UiButton block onClick={() => { setCreationEditing(false); setCreationDraft(JSON.stringify(creation.script_json || {}, null, 2)) }}>取消</UiButton>
                  </UiActionRow>
                </UiStack>
              )}

              <div className="ui-script-list">
                {Object.keys(C_LABELS).map(k => (
                  <ScriptDetails key={k} code={k} label={C_LABELS[k]} value={creation.script_json?.[k] ?? {}} />
                ))}
              </div>

              {creationTask.stage === 'awaiting_confirm' && (
                <UiPanel title="确认闸门" subtitle="确认后冻结脚本与幂等键，并以该脚本授权出片（将产生视频费用）。">
                  <UiStack>
                    <div className="ui-field-hint">{CAPABILITY_NOTICE}</div>
                    <UiCheckRow checked={feeAck} onChange={setFeeAck}>
                      我已知晓上述预计消耗与合规标注，确认按此脚本开始出片（将产生费用）
                    </UiCheckRow>
                    <UiButton variant="primary" block
                      disabled={!feeAck || !!confirmingId || creationEditing || savingCreation}
                      onClick={() => void confirmAndRender(creationTask)}>
                      {confirmingId ? '确认中…' : '确认生成'}
                    </UiButton>
                  </UiStack>
                </UiPanel>
              )}

              {/* V4.164/F03：编辑面板同样保留确认后的继续出片入口 */}
              {creationTask.stage === 'creation_confirmed' && (
                <UiPanel title="继续出片" subtitle="脚本已确认，自动修复已知问题后沿用同一幂等键重试，不会重复计费。">
                  <UiStack>
                    <div className="ui-message">点击后将自动修复时长/数字/文字等已知问题再出片；若供应商已受理，将命中幂等返回原任务。内容类问题会自动提示重新生成脚本。</div>
                    <UiButton variant="primary" block disabled={!!confirmingId || savingCreation}
                      onClick={() => void renderOnly(creationTask)}>
                      {confirmingId ? '出片请求中…' : '继续出片'}
                    </UiButton>
                  </UiStack>
                </UiPanel>
              )}
            </UiStack>
          )}
        </UiCard>
      )}
    </div>
  )
}
