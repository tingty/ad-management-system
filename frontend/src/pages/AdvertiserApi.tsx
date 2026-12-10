/**
 * V4.128 / V4.129 / V4.131 / V4.132 / V4.133 / V4.134 / V4.137 / V4.153 / V4.163 · 广告主数据 / API对接。
 * V4.163：测试抽屉「响应结果」改用共享 UiJsonView：树形折叠 + 类型着色 + 原文切换 + 一键复制；
 * 非 JSON 上游原文降级展示，不篡改内容。
 * V4.153：模板声明 credential_compose 时，新建/编辑弹窗按 parts 渲染独立输入框，
 * 保存时拼成 oauthcc:client_id|client_secret|sid 存入既有 token 列；后端拉取链路零改动。
 * V4.137：所有时间列与测试时间统一按东八区北京时间展示（无时区后缀按 UTC 解析）。
 * V4.134：设置弹窗接入自动调度状态、历史回填按钮与运行记录；调度由后端 startup 协程驱动，
 * 前端只展示与手动补拉，不改变列表列结构。
 * V4.133：列表新增「更新时间」（新建/配置变更）与「API同步时间」（最近一次请求）两列，
 * 并新增「编辑」按钮——复用新建弹窗的 ad-modal/ad-form-grid 组件，PATCH 修改已有配置。
 * V4.132：设置弹窗新增「立即拉取明细」，按当前查询窗口拉取 PublisherCommission 并幂等落库；
 * V4.131：测试窗口默认近 7 天且可调整（CJ 明细延迟 1–3 天）；0 条明细不再回退显示聚合
 * count；抽屉显示真实查询窗口并给出空窗口原因，明细样例上限由 3 条提升到 10 条。
 * V4.129：测试请求改为真正拉取 publisherCommissions.records（Object: PublisherCommission），
 * 滑窗明确标注请求对象并展示逐条订单佣金明细样例，而不是只显示 count 统计。
 * 在 V4.125「一张列表 + 两个弹窗」基础上，列表最后新增「测试」列：
 *   - 点击测试立即发起一次真实请求，右侧滑出测试详情抽屉；
 *   - 抽屉顶部展示完整请求链接 / 方法 / GraphQL 请求体；
 *   - 请求下方完整展示 HTTP 状态摘要与上游响应原文（Token 脱敏，不回显）；
 *   - 支持关闭按钮、遮罩点击、Esc 关闭；列表状态浮层与双弹窗保持不变。
 * 只改动本页面与 API 封装，不影响任何现有模块布局与功能。
 */
import { useCallback, useEffect, useState } from 'react'
import { advertiserApi, ApiBackfillCoverage, ApiConnection, ApiFetchRun, ApiSchedule, ApiTemplate, ApiTestResult } from '../api'
import { beijingToday, fmtBeijing } from '../datetime'
import { UiJsonView } from '../ui'

type Msg = { kind: 'ok' | 'err'; text: string }
type TestDrawer = {
  id: number
  name: string
  result: ApiTestResult | null
  loading: boolean
  error?: string
}
const DEFAULT_SCHEDULE: ApiSchedule = {
  enabled: false, frequency: 'daily', hour: 2, lookback_days: 7, backfill_days: 90,
}
const CJ_TEMPLATE = 'CJ联盟'

// V4.137：查询窗口按北京时间取日期，避免浏览器处于 UTC 时默认窗口偏移一天。
function daysAgo(n: number): string {
  return beijingToday(-n)
}

// V4.137：列表时间列统一东八区展示，空值 / 非法值显示「—」。
function fmtTime(value: string | null | undefined): string {
  return fmtBeijing(value)
}

function windowPayload(since: string, before: string) {
  return {
    since_event_date: since ? `${since}T00:00:00Z` : '',
    before_event_date: before ? `${before}T23:59:59Z` : '',
  }
}

function statusLabel(c: ApiConnection): string {
  if (c.last_test_ok === null || c.last_test_ok === undefined) return '未测试'
  return c.last_test_ok ? '成功' : '失败'
}

function statusClass(c: ApiConnection): string {
  if (c.last_test_ok === null || c.last_test_ok === undefined) return 'idle'
  return c.last_test_ok ? 'ok' : 'fail'
}

function statusDetail(c: ApiConnection, recordObject = '明细'): string[] {
  if (c.last_test_ok === null || c.last_test_ok === undefined) {
    return ['尚未进行接口测试', '点击列表最后一列「测试」发起一次真实请求']
  }
  const when = fmtBeijing(c.last_test_at)
  if (c.last_test_ok) {
    return [
      `HTTP ${c.last_test_http_code || 200} · 请求成功`,
      `拉取 ${c.last_test_count ?? 0} 条 ${recordObject} 订单佣金明细`,
      `测试时间：${when}`,
    ]
  }
  return [
    `HTTP ${c.last_test_http_code ?? '—'} · 请求失败`,
    c.last_test_error || '接口返回内容异常',
    `测试时间：${when}`,
  ]
}

function pretty(value: unknown): string {
  if (value === null || value === undefined || value === '') return '—'
  if (typeof value === 'string') {
    try { return JSON.stringify(JSON.parse(value), null, 2) } catch { return value }
  }
  try { return JSON.stringify(value, null, 2) } catch { return String(value) }
}

// V4.195：CSV 响应按表格预览；Quoted comma 用简易状态机处理，长文本只取前 20 行。
function csvPreview(text: string): string[][] {
  const lines = String(text || '').replace(/^\ufeff/, '').split(/\r?\n/).filter(Boolean).slice(0, 21)
  const rows: string[][] = []
  for (const line of lines) {
    const cells: string[] = []
    let cur = ''; let quoted = false
    for (let i = 0; i < line.length; i += 1) {
      const ch = line[i]
      if (ch === '"') {
        if (quoted && line[i + 1] === '"') { cur += '"'; i += 1 } else quoted = !quoted
      } else if (ch === ',' && !quoted) { cells.push(cur); cur = '' } else cur += ch
    }
    cells.push(cur)
    rows.push(cells)
  }
  return rows
}

function looksLikeCsv(value: unknown, text: string): boolean {
  if (value && typeof value === 'object') return false
  const first = String(text || '').split(/\r?\n/).find(Boolean) || ''
  return first.includes(',') && !first.trimStart().startsWith('{') && !first.trimStart().startsWith('[')
}

// V4.153：采集层凭据拼接。只在模板声明 credential_compose 时启用，
// 其余渠道仍走原 token 输入框，行为与 V4.152 完全一致。
function composeKeys(tpl: ApiTemplate | undefined): string[] {
  return tpl?.credential_compose?.parts || []
}

function composeCredential(tpl: ApiTemplate | undefined, values: Record<string, string>): string {
  const rule = tpl?.credential_compose
  if (!rule) return (values.token || '').trim()
  const pieces = composeKeys(tpl).map(k => (values[k] || '').trim())
  if (!pieces.length || pieces.some(p => !p)) return ''
  return `${rule.prefix || ''}${pieces.join(rule.delimiter || '|')}`
}

export default function AdvertiserApi() {
  const [templates, setTemplates] = useState<ApiTemplate[]>([])
  const [connections, setConnections] = useState<ApiConnection[]>([])
  const [loading, setLoading] = useState(true)
  const [msg, setMsg] = useState<Msg | null>(null)

  const [showCreate, setShowCreate] = useState(false)
  const [form, setForm] = useState({ name: '', template_code: 'cj_publisher_commissions', token: '', cid: '', endpoint: '', client_id: '', client_secret: '', sid: '', auth_token: '' })
  const [saving, setSaving] = useState(false)
  // V4.133：编辑弹窗（复用新建弹窗组件样式），token 留空表示不修改
  const [editingId, setEditingId] = useState<number | null>(null)
  const [editForm, setEditForm] = useState({ name: '', cid: '', endpoint: '', token: '', client_id: '', client_secret: '', sid: '', auth_token: '' })
  const [savingEdit, setSavingEdit] = useState(false)

  const [settingsId, setSettingsId] = useState<number | null>(null)
  const [settings, setSettings] = useState<ApiSchedule>(DEFAULT_SCHEDULE)
  const [savingSettings, setSavingSettings] = useState(false)
  const [testingId, setTestingId] = useState<number | null>(null)
  const [fetchingId, setFetchingId] = useState<number | null>(null)
  // V4.134：历史回填与运行记录（只在设置弹窗内展示，不动列表布局）
  const [backfillingId, setBackfillingId] = useState<number | null>(null)
  // V4.161：历史覆盖标记只读展示 + 单连接幂等修复入口
  const [coverage, setCoverage] = useState<ApiBackfillCoverage | null>(null)
  const [repairingId, setRepairingId] = useState<number | null>(null)
  const [runs, setRuns] = useState<ApiFetchRun[]>([])
  const [showRuns, setShowRuns] = useState(false)
  const [hover, setHover] = useState<{ id: number; x: number; y: number } | null>(null)
  const [testDrawer, setTestDrawer] = useState<TestDrawer | null>(null)
  // V4.131：测试抽屉的查询窗口（日期），默认近 7 天
  const [windowSince, setWindowSince] = useState(daysAgo(7))
  const [windowBefore, setWindowBefore] = useState(daysAgo(0))

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const [ts, cs] = await Promise.all([advertiserApi.templates(), advertiserApi.connections()])
      setTemplates(ts); setConnections(cs)
    } catch (e: any) {
      setMsg({ kind: 'err', text: e?.message || '加载失败' })
    } finally { setLoading(false) }
  }, [])

  useEffect(() => { void load() }, [load])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return
      setShowCreate(false); setSettingsId(null); setEditingId(null); setHover(null); setTestDrawer(null)
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [])

  const templateName = (code: string) => {
    const t = templates.find(x => x.code === code)
    if (t && code === 'cj_publisher_commissions') return CJ_TEMPLATE
    return t?.name || (code === 'cj_publisher_commissions' ? CJ_TEMPLATE : code)
  }
  // V4.144：连接表单字段完全由模板 required_fields 决定，不再套用现有模板的三元结构。
  // PartnerStack 按官方 Partner API 文档只声明 Partner API Key（无 CID / Endpoint），
  // 界面就只显示一个 API Key 输入框，不把可选筛选伪装成必填项。
  const fieldOf = (code: string, key: string) =>
    templates.find(t => t.code === code)?.required_fields?.find(f => f.key === key)
  const hasField = (code: string, key: string) => !!fieldOf(code, key)
  const cidField = (code: string) => fieldOf(code, 'cid')
  const cidRequired = (code: string) => hasField(code, 'cid') && cidField(code)?.required !== false
  const tokenLabel = (code: string) => fieldOf(code, 'token')?.label || 'API Token'
  const endpointLabel = (code: string) => fieldOf(code, 'endpoint')?.label || 'Endpoint（留空用模板默认）'
  const tplOf = (code: string) => templates.find(t => t.code === code)
  const credentialKeys = (code: string) => composeKeys(tplOf(code))

  async function saveNew() {
    if (!form.name.trim()) { setMsg({ kind: 'err', text: '请填写广告主名称' }); return }
    const token = composeCredential(tplOf(form.template_code), form)
    if (!token) {
      setMsg({ kind: 'err', text: credentialKeys(form.template_code).length
        ? '请完整填写凭据字段（不可留空）' : '请填写 API Token' }); return
    }
    if (cidRequired(form.template_code) && !form.cid.trim()) {
      setMsg({ kind: 'err', text: '请填写发布者 CID（不是登录邮箱）' }); return
    }
    setSaving(true); setMsg(null)
    try {
      const r = await advertiserApi.createAndTestConnection({
        name: form.name.trim(), template_code: form.template_code, token,
        cid: form.cid.trim(), endpoint: form.endpoint.trim(),
      })
      setShowCreate(false)
      setForm({ name: '', template_code: 'cj_publisher_commissions', token: '', cid: '', endpoint: '', client_id: '', client_secret: '', sid: '', auth_token: '' })
      setMsg(r.last_test_ok
        ? { kind: 'ok', text: `「${r.name}」已保存，接口测试成功` }
        : { kind: 'err', text: `「${r.name}」已保存，但接口测试失败：${r.last_test_error || '请检查填写信息'}` })
      await load()
    } catch (e: any) { setMsg({ kind: 'err', text: e?.message || '保存失败' }) }
    finally { setSaving(false) }
  }

  // V4.133：编辑已有配置，弹窗预填当前值；Token 不回显，留空表示沿用原密钥
  function openEdit(c: ApiConnection) {
    setMsg(null); setHover(null)
    setEditingId(c.id)
    setEditForm({ name: c.name, cid: c.cid, endpoint: c.endpoint, token: '', client_id: '', client_secret: '', sid: '', auth_token: '' })
  }

  async function saveEdit() {
    if (editingId === null) return
    if (!editForm.name.trim()) { setMsg({ kind: 'err', text: '请填写广告主名称' }); return }
    const editingTemplate = connections.find(c => c.id === editingId)?.template_code || ''
    if (cidRequired(editingTemplate) && !editForm.cid.trim()) {
      setMsg({ kind: 'err', text: '请填写发布者 CID' }); return
    }
    // V4.153：组合凭据不回显，全部留空表示沿用原密钥；填了就必须填全。
    let nextToken = ''
    const keys = credentialKeys(editingTemplate)
    if (keys.length) {
      const filled = keys.filter(k => editForm[k as keyof typeof editForm].trim())
      if (filled.length > 0 && filled.length !== keys.length) {
        setMsg({ kind: 'err', text: '请完整填写全部凭据字段，或全部留空表示不修改' }); return
      }
      nextToken = composeCredential(tplOf(editingTemplate), editForm)
    } else {
      nextToken = editForm.token.trim()
    }
    setSavingEdit(true); setMsg(null)
    try {
      const payload: Record<string, string> = {
        name: editForm.name.trim(), endpoint: editForm.endpoint.trim(),
      }
      // V4.191：仅模板声明了 CID 才提交该字段；Impact/PartnerStack/Rakuten 无 CID，
      // 提交空串会被后端判为空值校验失败（无 CID 模板现按模板声明放行，前端也不再误传）。
      if (cidRequired(editingTemplate)) payload.cid = editForm.cid.trim()
      if (nextToken) payload.token = nextToken
      await advertiserApi.updateConnection(editingId, payload)
      setEditingId(null)
      setMsg({ kind: 'ok', text: '配置已更新，更新时间已刷新' })
      await load()
    } catch (e: any) { setMsg({ kind: 'err', text: e?.message || '保存修改失败' }) }
    finally { setSavingEdit(false) }
  }

  function openSettings(c: ApiConnection) {
    setMsg(null); setHover(null)
    setSettingsId(c.id)
    setSettings({ ...DEFAULT_SCHEDULE, ...(c.schedule || {}) })
    setBackfillingId(null); setShowRuns(false); setRuns([])
    setCoverage(null); setRepairingId(null)
    void loadRuns(c.id)
    void advertiserApi.backfillCoverage(c.id).then(setCoverage).catch(() => setCoverage(null))
  }

  async function loadRuns(id: number) {
    try { setRuns(await advertiserApi.fetchRuns(id)) }
    catch { setRuns([]) }
  }

  async function saveSettings() {
    if (settingsId === null) return
    setSavingSettings(true); setMsg(null)
    try {
      await advertiserApi.updateConnection(settingsId, { schedule: settings })
      setSettingsId(null)
      setMsg({ kind: 'ok', text: '定期任务设置已保存' })
      await load()
    } catch (e: any) { setMsg({ kind: 'err', text: e?.message || '保存设置失败' }) }
    finally { setSavingSettings(false) }
  }

  async function retest() {
    if (settingsId === null) return
    setTestingId(settingsId); setMsg(null)
    try {
      const r = await advertiserApi.testConnection({ connection_id: settingsId })
      setMsg(r.ok
        ? { kind: 'ok', text: `测试成功：HTTP ${r.http_code}，拉取 ${r.record_count ?? 0} 条 ${r.record_object || '订单佣金'} 明细` }
        : { kind: 'err', text: `测试失败：HTTP ${r.http_code || '—'} · ${r.error || '接口返回异常'}` })
      await load()
    } catch (e: any) { setMsg({ kind: 'err', text: e?.message || '测试失败' }) }
    finally { setTestingId(null) }
  }

  async function fetchNow() {
    if (settingsId === null) return
    const id = settingsId
    setFetchingId(id); setMsg(null)
    try {
      const r = await advertiserApi.fetchConnection(id, windowPayload(windowSince, windowBefore))
      // V4.160：后端统一 fetched_count（暂留 fetched 别名）；跳过数、首个告警与失败原因
      // 直接呈现在现有消息区，不再只显示"告警 N 条"或把全跳过当成功。
      const fetched = r.fetched_count ?? (r as any).fetched ?? 0
      const skipped = r.skipped ?? 0
      const reason = r.reason || r.error || ''
      const firstWarning = r.warnings?.[0] || ''
      const detail = `拉取 ${fetched} 条：新增 ${r.inserted ?? 0} / 更新 ${r.updated ?? 0} / 未变 ${r.unchanged ?? 0} / 跳过 ${skipped}`
      if (!r.ok) {
        setMsg({ kind: 'err', text: `拉取未完整（${r.status || 'failed'}）：${detail}${reason ? ` · ${reason}` : firstWarning ? ` · ${firstWarning}` : ''}` })
      } else {
        setMsg({ kind: 'ok', text: `${detail}${firstWarning ? ` · ${firstWarning}` : ''}` })
      }
      await load()
    } catch (e: any) {
      setMsg({ kind: 'err', text: e?.message || '拉取失败' })
    } finally { setFetchingId(null) }
  }

  async function backfillNow() {
    if (settingsId === null) return
    const id = settingsId
    setBackfillingId(id); setMsg(null)
    try {
      const r = await advertiserApi.backfillConnection(id, settings.backfill_days)
      const errs = r.errors?.length ? ` · 失败 ${r.errors.length} 片：${r.errors[0]}` : ''
      setMsg(r.ok
        ? { kind: 'ok', text: `历史回填完成：${r.slices} 片 / ${r.days} 天，拉取 ${r.fetched} 条，新增 ${r.inserted} / 更新 ${r.updated}，取消单重算 ${r.void_recalculated} 行${errs}` }
        : { kind: 'err', text: `历史回填未完成：${errs || '存在失败分片，详见运行记录'}` })
      await loadRuns(id)
      await load()
    } catch (e: any) {
      setMsg({ kind: 'err', text: e?.message || '历史回填失败' })
    } finally { setBackfillingId(null) }
  }

  async function repairBackfillNow() {
    if (settingsId === null) return
    const id = settingsId
    setRepairingId(id); setMsg(null)
    try {
      const r = await advertiserApi.repairBackfill(id)
      const errs = r.errors?.length ? ` · 失败 ${r.errors.length} 片：${r.errors[0]}` : ''
      setMsg(r.ok
        ? { kind: 'ok', text: `覆盖修复完成：${r.slices} 片 / ${r.days} 天，拉取 ${r.fetched} 条${errs}` }
        : { kind: 'err', text: `覆盖修复未完成：${errs || '存在失败分片，详见运行记录'}` })
      setCoverage(await advertiserApi.backfillCoverage(id))
      await loadRuns(id)
    } catch (e: any) {
      setMsg({ kind: 'err', text: e?.message || '覆盖修复失败' })
    } finally { setRepairingId(null) }
  }

  async function startTest(id: number, name: string, since = windowSince, before = windowBefore) {
    setHover(null); setMsg(null)
    setWindowSince(since); setWindowBefore(before)
    setTestDrawer({ id, name, result: null, loading: true })
    try {
      const r = await advertiserApi.testConnection({
        connection_id: id, ...windowPayload(since, before),
      })
      setTestDrawer(d => d && d.id === id ? { ...d, result: r, loading: false } : d)
      // 以服务端实际窗口为准（用户留空时服务端用默认值）
      if (r?.window_since) setWindowSince(r.window_since.slice(0, 10))
      if (r?.window_before) setWindowBefore(r.window_before.slice(0, 10))
      await load()
    } catch (e: any) {
      setTestDrawer(d => d && d.id === id
        ? { ...d, loading: false, error: e?.message || '测试请求失败' } : d)
    }
  }

  async function remove() {
    if (settingsId === null) return
    const c = connections.find(x => x.id === settingsId)
    if (!window.confirm(`确认删除广告主「${c?.name || ''}」的 API 对接？此操作不可恢复。`)) return
    setMsg(null)
    try {
      await advertiserApi.deleteConnection(settingsId)
      setSettingsId(null)
      setMsg({ kind: 'ok', text: '已删除' })
      await load()
    } catch (e: any) { setMsg({ kind: 'err', text: e?.message || '删除失败' }) }
  }

  const hovered = hover ? connections.find(c => c.id === hover.id) : null
  const drawerResult = testDrawer?.result || null
  const drawerStatus = testDrawer?.loading ? 'idle' : drawerResult?.ok ? 'ok' : 'fail'
  const sampleRecords = (drawerResult?.sample_records || []) as Record<string, any>[]
  const callChain = drawerResult?.request_calls || []
  // V4.159：抽屉文案按「当前连接 → 模板」动态推导，不再写死 CJ 的 PublisherCommission / GraphQL / Bearer。
  const drawerConn = testDrawer ? connections.find(c => c.id === testDrawer.id) : undefined
  const drawerTpl = templates.find(t => t.code === drawerConn?.template_code)
  const isRestTpl = (drawerTpl?.method || '').toUpperCase() === 'GET'
  const drawerRecord = drawerResult?.record_object || drawerTpl?.record_object || '订单佣金明细'
  const drawerRecordDesc = drawerTpl?.record_object_desc || ''
  const drawerAuthText = drawerTpl?.credential_compose?.parts?.includes('client_secret')
    ? 'Client ID / Client Secret 自动换取 access token，并注入 SID 请求头；凭据不回显。'
    : drawerTpl?.auth_type === 'query_param'
      ? '访问令牌经 URL 查询参数传递 · 已脱敏，不回显。'
      : 'Authorization: Bearer **** · Token 不回显。'
  const sampleColumns = Array.from(new Set(sampleRecords.flatMap(r => Object.keys(r)))).slice(0, 8)

  return (
    <div className="ad-data-page">
      <div className="ad-page-head">
        <button className="btn primary" onClick={() => { setShowCreate(true); setMsg(null) }}>新建 API</button>
      </div>

      {msg && <div className={`ad-msg ${msg.kind}`}>{msg.text}</div>}

      {loading ? <div className="card muted">加载中…</div> : connections.length === 0 ? (
        <div className="card muted ad-empty">还没有已对接的 API。点击「新建 API」添加。</div>
      ) : (
        <div className="card ad-table-wrap">
          <table className="ad-table">
            <thead><tr>
              <th>NO.</th><th>广告主</th><th>模板</th><th>状态</th>
              <th>更新时间</th><th>API同步时间</th>
              <th>编辑</th><th>设置</th><th>测试</th>
            </tr></thead>
            <tbody>
              {connections.map(c => (
                <tr key={c.id}>
                  <td className="ad-no">{c.id}</td>
                  <td><b>{c.name}</b><div className="muted ad-sub">CID {c.cid}</div></td>
                  <td><code>{templateName(c.template_code)}</code></td>
                  <td>
                    <span
                      className={`ad-status ${statusClass(c)}`}
                      tabIndex={0}
                      onMouseEnter={e => {
                        const r = e.currentTarget.getBoundingClientRect()
                        setHover({ id: c.id, x: r.left, y: r.bottom })
                      }}
                      onMouseLeave={() => setHover(null)}
                      onFocus={e => {
                        const r = e.currentTarget.getBoundingClientRect()
                        setHover({ id: c.id, x: r.left, y: r.bottom })
                      }}
                      onBlur={() => setHover(null)}
                    >{statusLabel(c)}</span>
                  </td>
                  <td className="ad-time-cell">{fmtTime(c.config_updated_at || c.created_at)}</td>
                  <td className="ad-time-cell">{fmtTime(c.last_sync_at || c.last_test_at)}</td>
                  <td><button className="btn sm" onClick={() => openEdit(c)}>编辑</button></td>
                  <td><button className="btn sm" onClick={() => openSettings(c)}>设置</button></td>
                  <td>
                    <button
                      className="btn sm"
                      disabled={!!testDrawer && testDrawer.id === c.id && testDrawer.loading}
                      onClick={() => void startTest(c.id, c.name)}
                    >{testDrawer?.id === c.id && testDrawer.loading ? '测试中…' : '测试'}</button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {hover && hovered && (
        <div className="ad-status-pop" style={{ left: hover.x, top: hover.y + 6 }}>
          {statusDetail(hovered, templates.find(t => t.code === hovered.template_code)?.record_object || '明细').map((line, i) => <span key={i}>{line}</span>)}
        </div>
      )}

      {testDrawer && (
        <div className="ad-drawer-mask" onMouseDown={() => setTestDrawer(null)}>
          <aside className="ad-drawer" role="dialog" aria-label="接口测试详情"
                 onMouseDown={e => e.stopPropagation()}>
            <header className="ad-drawer-head">
              <div className="ad-drawer-title">
                <span className="ad-drawer-kicker">接口测试详情</span>
                <h3>{testDrawer.name}</h3>
              </div>
              <button className="ad-drawer-x" aria-label="关闭测试详情"
                      onClick={() => setTestDrawer(null)}>×</button>
            </header>

            <div className="ad-drawer-body">
              <div className="ad-object-banner">
                <span className="ad-object-tag">请求对象</span>
                <div>
                  <b>{drawerRecord}</b>
                  <span>{drawerRecordDesc}</span>
                  <span>{isRestTpl
                    ? 'REST 接口逐条拉取订单佣金明细，不是聚合统计报表。'
                    : '查询字段 publisherCommissions → records[] 逐条订单佣金明细（含 items 与广告主自定义属性），不是 count 统计报表。'}</span>
                </div>
              </div>

              <div className="ad-drawer-summary">
                <div className="ad-drawer-metric">
                  <span>请求状态</span>
                  <b className={`ad-status ${drawerStatus}`}>
                    {testDrawer.loading ? '测试中…' : drawerResult?.ok ? '成功' : '失败'}
                  </b>
                </div>
                <div className="ad-drawer-metric">
                  <span>HTTP Code</span>
                  <b>{drawerResult?.http_code || '—'}</b>
                </div>
                <div className="ad-drawer-metric">
                  <span>明细记录</span>
                  <b>{drawerResult?.ok ? (drawerResult.record_count ?? 0) : '—'}</b>
                </div>
                <div className="ad-drawer-metric">
                  <span>测试时间</span>
                  <b className="ad-metric-time">
                    {fmtBeijing(drawerResult?.tested_at)}
                  </b>
                </div>
              </div>

              {testDrawer.error && <div className="ad-msg err">{testDrawer.error}</div>}
              {!testDrawer.loading && drawerResult?.error && (
                <div className="ad-msg err">{drawerResult.error}</div>
              )}

              <section className="ad-drawer-sec">
                <div className="ad-drawer-sec-head">
                  <span className="ad-step">00</span>
                  <h4>查询窗口</h4>
                  <span className="ad-drawer-sec-note">事件日期 · 可调整</span>
                </div>
                <div className="ad-window-grid">
                  <label>开始日期
                    <input type="date" value={windowSince}
                           onChange={e => setWindowSince(e.target.value)} />
                  </label>
                  <label>结束日期
                    <input type="date" value={windowBefore}
                           onChange={e => setWindowBefore(e.target.value)} />
                  </label>
                  <button className="btn primary" disabled={testDrawer.loading}
                          onClick={() => void startTest(testDrawer.id, testDrawer.name, windowSince, windowBefore)}>
                    应用并重新测试
                  </button>
                </div>
                <p className="ad-drawer-hint">
                  {drawerResult?.window_since && drawerResult?.window_before
                    ? `本次实际查询：${drawerResult.window_since.slice(0, 10)} ~ ${drawerResult.window_before.slice(0, 10)}（UTC 事件日期，单次跨度 ≤ 31 天）。`
                    : '默认近 7 天；窗口太短可能返回空明细，可在上方调整后重新测试。'}
                </p>
                {drawerResult?.hint && <div className="ad-msg info">{drawerResult.hint}</div>}
              </section>

              <section className="ad-drawer-sec">
                <div className="ad-drawer-sec-head">
                  <span className="ad-step">01</span>
                  <h4>请求链接</h4>
                  <span className="ad-drawer-sec-note">完整 Endpoint</span>
                </div>
                <div className="ad-url-bar">
                  <span className="ad-method">{drawerResult?.request_method || 'POST'}</span>
                  <code>{drawerResult?.request_url || '—'}</code>
                </div>
                <p className="ad-drawer-hint">{drawerAuthText}</p>
                <details className="ad-drawer-details" open>
                  <summary>请求内容 · {isRestTpl ? 'REST 参数' : 'GraphQL'}</summary>
                  <pre>{pretty(drawerResult?.request_body)}</pre>
                </details>
              </section>

              {callChain.length > 0 && (
                <section className="ad-drawer-sec">
                  <div className="ad-drawer-sec-head">
                    <span className="ad-step">02</span>
                    <h4>接口请求链路</h4>
                    <span className="ad-drawer-sec-note">{callChain.length} 次调用 · 凭据已脱敏</span>
                  </div>
                  <div className="ad-call-list">
                    {callChain.map((call, idx) => {
                      const csv = looksLikeCsv(call.response, String(call.response_text || ''))
                      const csvRows = csv ? csvPreview(String(call.response_text || '')) : []
                      const failed = call.status === 'failed' || call.http_code >= 400
                      const statusClass = call.status === 'info' ? 'idle' : failed ? 'fail' : 'ok'
                      const params = call.params || {}
                      const hasParams = Object.keys(params).length > 0
                      return (
                        <article className="ad-call-card" key={`${call.step}-${idx}`}>
                          <header className="ad-call-head">
                            <span className="ad-call-no">{String(call.step || idx + 1).padStart(2, '0')}</span>
                            <b>{call.label || '接口调用'}</b>
                            <span className={`ad-status ${statusClass}`}>
                              {call.status === 'info' ? '说明' : failed ? '失败' : '成功'}
                            </span>
                            <span className="ad-call-meta">HTTP {call.http_code || '—'}</span>
                            {call.duration_ms > 0 && <span className="ad-call-meta">{call.duration_ms}ms</span>}
                            {call.record_count > 0 && <span className="ad-call-meta">{call.record_count} 条</span>}
                          </header>
                          <div className="ad-url-bar">
                            <span className="ad-method">{call.method || 'GET'}</span>
                            <code>{call.url || '—'}</code>
                          </div>
                          {hasParams && (
                            <details className="ad-drawer-details">
                              <summary>请求参数</summary>
                              <pre>{pretty(params)}</pre>
                            </details>
                          )}
                          {call.request_body !== null && call.request_body !== undefined && (
                            <details className="ad-drawer-details">
                              <summary>请求内容</summary>
                              <pre>{pretty(call.request_body)}</pre>
                            </details>
                          )}
                          {call.error && <div className="ad-msg err">{call.error}</div>}
                          <div className="ad-call-response">
                            <div className="ad-call-resp-head">
                              响应数据 · {csv ? 'CSV 表格' : (call.response !== null ? 'JSON' : '原文')}
                            </div>
                            {csv && csvRows.length > 0 ? (
                              <div className="ad-sample-wrap">
                                <table className="ad-sample-table">
                                  <thead><tr>{csvRows[0].map((h, i) => <th key={i}>{h}</th>)}</tr></thead>
                                  <tbody>{csvRows.slice(1).map((r, ri) => (
                                    <tr key={ri}>{r.map((v, ci) => <td key={ci}><code>{v}</code></td>)}</tr>
                                  ))}</tbody>
                                </table>
                                {csvRows.length >= 21 && <p className="ad-drawer-hint">表格仅预览前 20 行，完整内容可切换原文查看。</p>}
                              </div>
                            ) : (
                              <UiJsonView value={call.response} text={pretty(call.response_text)} />
                            )}
                          </div>
                        </article>
                      )
                    })}
                  </div>
                </section>
              )}

              <section className="ad-drawer-sec">
                <div className="ad-drawer-sec-head">
                  <span className="ad-step">03</span>
                  <h4>订单佣金明细</h4>
                  <span className="ad-drawer-sec-note">{drawerRecord} · 最多 10 条</span>
                </div>
                {testDrawer.loading ? (
                  <div className="ad-drawer-loading">正在拉取 {drawerRecord} 明细…</div>
                ) : !drawerResult?.ok ? (
                  <p className="ad-drawer-hint">请求成功后，这里展示逐条 {drawerRecord} 订单佣金明细。</p>
                ) : sampleRecords.length === 0 ? (
                  <div>
                    <p className="ad-drawer-hint">
                      {drawerResult?.hint || `该事件日期窗口内没有 ${drawerRecord} 明细记录。`}
                    </p>
                    <p className="ad-drawer-hint">可在上方「查询窗口」把开始日期往前调后重新测试。</p>
                  </div>
                ) : (
                  <div className="ad-sample-wrap">
                    <table className="ad-sample-table">
                      <thead><tr>
                        {sampleColumns.map(k => <th key={k}>{k}</th>)}
                      </tr></thead>
                      <tbody>
                        {sampleRecords.map((r, i) => (
                          <tr key={i}>
                            {sampleColumns.map(k => {
                              const v = r[k]
                              const text = Array.isArray(v) ? `${v.length} 项`
                                : k === 'original' ? (v === true ? '原始单' : v === false ? '修正单' : '—')
                                  : String(v ?? '—')
                              return <td key={k}><code>{text}</code></td>
                            })}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
                <p className="ad-drawer-hint">每条明细对应一条 {drawerRecord} 记录；完整字段请查看下方响应原文。</p>
              </section>

              <section className="ad-drawer-sec">
                <div className="ad-drawer-sec-head">
                  <span className="ad-step">04</span>
                  <h4>响应结果</h4>
                  <span className="ad-drawer-sec-note">结构化 JSON · 可折叠 / 复制</span>
                </div>
                {testDrawer.loading ? (
                  <div className="ad-drawer-loading">正在请求 {drawerTpl?.name || '上游'} 接口，请稍候…</div>
                ) : (
                  <UiJsonView
                    value={drawerResult?.response}
                    text={pretty(drawerResult?.response_text)}
                  />
                )}
              </section>
            </div>

            <footer className="ad-drawer-foot">
              <button
                className="btn"
                disabled={testDrawer.loading}
                onClick={() => void startTest(testDrawer.id, testDrawer.name, windowSince, windowBefore)}
              >{testDrawer.loading ? '测试中…' : '重新测试'}</button>
              <button className="btn primary" onClick={() => setTestDrawer(null)}>关闭</button>
            </footer>
          </aside>
        </div>
      )}

      {showCreate && (
        <div className="ad-modal-mask" onMouseDown={() => setShowCreate(false)}>
          <div className="ad-modal" onMouseDown={e => e.stopPropagation()}>
            <div className="ad-modal-head">
              <h3>新建 API 对接</h3>
              <button className="ad-modal-x" aria-label="关闭" onClick={() => setShowCreate(false)}>×</button>
            </div>
            <div className="ad-form-grid">
              <label>广告主 *
                <input value={form.name} onChange={e => setForm(f => ({ ...f, name: e.target.value }))}
                       placeholder="例如：广告主主账号" />
              </label>
              <label>模板
                <select value={form.template_code} onChange={e => setForm(f => ({ ...f, template_code: e.target.value }))}>
                  {templates.map(t => (
                    <option key={t.code} value={t.code}>{t.code === 'cj_publisher_commissions' ? CJ_TEMPLATE : t.name}</option>
                  ))}
                </select>
              </label>
              {credentialKeys(form.template_code).length ? (
                credentialKeys(form.template_code).map(key => {
                  const field = fieldOf(form.template_code, key)
                  return (
                    <label className="span2" key={key}>{field?.label || key} *
                      <input
                        type={field?.type === 'password' ? 'password' : 'text'}
                        value={form[key as keyof typeof form]}
                        onChange={e => setForm(f => ({ ...f, [key]: e.target.value }))}
                        placeholder={key === 'client_secret' ? '不回显，仅本次保存使用'
                          : key === 'sid' ? '请输入应用有权访问的 SID' : '按应用信息填写'}
                        autoComplete="off"
                      />
                    </label>
                  )
                })
              ) : (
                <label>{tokenLabel(form.template_code)} *
                  <input type="password" value={form.token} onChange={e => setForm(f => ({ ...f, token: e.target.value }))}
                         placeholder="API Token / 访问令牌" autoComplete="off" />
                </label>
              )}
              {hasField(form.template_code, 'cid') && (
                <label>{cidField(form.template_code)?.label || '发布者 ID'}{cidRequired(form.template_code) ? ' *' : '（可选）'}
                  <input value={form.cid} onChange={e => setForm(f => ({ ...f, cid: e.target.value }))}
                         placeholder="模板要求的发布者 ID，不是登录邮箱" />
                </label>
              )}
              {hasField(form.template_code, 'endpoint') && (
                <label className="span2">{endpointLabel(form.template_code)}
                  <input value={form.endpoint} onChange={e => setForm(f => ({ ...f, endpoint: e.target.value }))}
                         placeholder={templates.find(t => t.code === form.template_code)?.default_endpoint || '留空使用模板默认地址'} />
                </label>
              )}
            </div>
            <div className="ad-modal-foot">
              <button className="btn primary" disabled={saving} onClick={() => void saveNew()}>
                {saving ? '保存并测试中…' : '保存'}
              </button>
            </div>
          </div>
        </div>
      )}

      {editingId !== null && (
        <div className="ad-modal-mask" onMouseDown={() => setEditingId(null)}>
          <div className="ad-modal" onMouseDown={e => e.stopPropagation()}>
            <div className="ad-modal-head">
              <h3>编辑 API 对接</h3>
              <button className="ad-modal-x" aria-label="关闭" onClick={() => setEditingId(null)}>×</button>
            </div>
            <div className="ad-form-grid">
              <label>广告主 *
                <input value={editForm.name} onChange={e => setEditForm(f => ({ ...f, name: e.target.value }))}
                       placeholder="例如：广告主主账号" />
              </label>
              {hasField(connections.find(c => c.id === editingId)?.template_code || '', 'cid') && (
                <label>{cidField(connections.find(c => c.id === editingId)?.template_code || '')?.label || '发布者 CID'}{cidRequired(connections.find(c => c.id === editingId)?.template_code || '') ? ' *' : '（可选）'}
                  <input value={editForm.cid} onChange={e => setEditForm(f => ({ ...f, cid: e.target.value }))}
                         placeholder="发布者公司 ID，不是登录邮箱" />
                </label>
              )}
              {hasField(connections.find(c => c.id === editingId)?.template_code || '', 'endpoint') && (
                <label className="span2">{endpointLabel(connections.find(c => c.id === editingId)?.template_code || '')}
                  <input value={editForm.endpoint} onChange={e => setEditForm(f => ({ ...f, endpoint: e.target.value }))}
                         placeholder="https://commissions.api.cj.com/query" />
                </label>
              )}
              {credentialKeys(connections.find(c => c.id === editingId)?.template_code || '').length ? (
                credentialKeys(connections.find(c => c.id === editingId)?.template_code || '').map(key => {
                  const field = fieldOf(connections.find(c => c.id === editingId)?.template_code || '', key)
                  return (
                    <label className="span2" key={key}>{field?.label || key}（留空不修改）
                      <input
                        type={field?.type === 'password' ? 'password' : 'text'}
                        value={editForm[key as keyof typeof editForm]}
                        onChange={e => setEditForm(f => ({ ...f, [key]: e.target.value }))}
                        placeholder={key === 'client_secret' ? '如需更换才填写' : '如需更换才填写'}
                        autoComplete="off"
                      />
                    </label>
                  )
                })
              ) : (
                <label className="span2">API Token（留空表示不修改）
                  <input type="password" value={editForm.token}
                         onChange={e => setEditForm(f => ({ ...f, token: e.target.value }))}
                         placeholder="如需更换 Token 才填写" autoComplete="off" />
                </label>
              )}
            </div>
            <p className="ad-modal-hint muted">模板与任务设置请在「设置」弹窗中调整；保存后列表「更新时间」将刷新，接口请求时间单独计入「API同步时间」。</p>
            <div className="ad-modal-foot">
              <button className="btn" onClick={() => setEditingId(null)}>取消</button>
              <button className="btn primary" disabled={savingEdit} onClick={() => void saveEdit()}>
                {savingEdit ? '保存中…' : '保存修改'}
              </button>
            </div>
          </div>
        </div>
      )}

      {settingsId !== null && (
        <div className="ad-modal-mask" onMouseDown={() => setSettingsId(null)}>
          <div className="ad-modal" onMouseDown={e => e.stopPropagation()}>
            <div className="ad-modal-head">
              <h3>设置 · 定期任务</h3>
              <button className="ad-modal-x" aria-label="关闭" onClick={() => setSettingsId(null)}>×</button>
            </div>
            <div className="ad-form-grid">
              <label className="span2 ad-check-line">
                <input type="checkbox" checked={settings.enabled}
                       onChange={e => setSettings(s => ({ ...s, enabled: e.target.checked }))} />
                启用定期拉取
              </label>
              <label>频率
                <select value={settings.frequency}
                        onChange={e => setSettings(s => ({ ...s, frequency: e.target.value as ApiSchedule['frequency'] }))}>
                  <option value="daily">每日一次</option>
                  <option value="6h">每 6 小时</option>
                </select>
              </label>
              <label>执行小时（每日）
                <input type="number" min={0} max={23} value={settings.hour}
                       onChange={e => setSettings(s => ({ ...s, hour: Number(e.target.value) }))} />
              </label>
              <label>回溯窗口（天）
                <input type="number" min={1} max={90} value={settings.lookback_days}
                       onChange={e => setSettings(s => ({ ...s, lookback_days: Number(e.target.value) }))} />
              </label>
              <label>首次回填（天）
                <input type="number" min={1} max={365} value={settings.backfill_days}
                       onChange={e => setSettings(s => ({ ...s, backfill_days: Number(e.target.value) }))} />
              </label>
            </div>
            <p className="ad-modal-hint muted">保存后由后端自动按上述频率执行（每日任务在设定小时之后触发）；首次启用且从未成功拉取时，先自动回填「首次回填」天数的历史。「立即拉取明细」按测试抽屉窗口手动补拉。</p>
            <div className="ad-run-head">
              <button className="btn sm" disabled={backfillingId !== null} onClick={() => void backfillNow()}>
                {backfillingId !== null ? '回填中…' : '历史回填'}
              </button>
              <button className="btn sm" onClick={() => {
                if (!showRuns && settingsId !== null) void loadRuns(settingsId)
                setShowRuns(v => !v)
              }}>{showRuns ? '收起运行记录' : `运行记录（${runs.length}）`}</button>
              <span className="muted">回填按 ≤31 天分片，重复执行幂等</span>
            </div>
            {/* V4.161：只读覆盖标记，旧 success 不再代表历史已覆盖 */}
            <p className="ad-modal-hint muted">
              {coverage === null ? '历史覆盖：读取中…' : coverage.complete
                ? `历史覆盖：${coverage.covered_since.slice(0, 10)} ~ ${coverage.covered_before.slice(0, 10)}（模板 ${coverage.template_id || '—'} · 映射 v${coverage.mapping_version || '—'}）${coverage.needs_repair ? ' · 最近一次回填异常，建议修复' : ''}`
                : '历史覆盖：未确认（旧的成功同步不代表历史区间已覆盖，建议执行完整回填）'}
            </p>
            <div className="ad-run-head">
              <button className="btn sm" disabled={repairingId !== null} onClick={() => void repairBackfillNow()}>
                {repairingId !== null ? '修复中…' : '修复覆盖并重跑'}
              </button>
              <span className="muted">单连接幂等修复，不影响其他广告主水位</span>
            </div>
            {showRuns && (
              <div className="ad-run-log">
                {runs.length === 0 ? <div className="muted" style={{ padding: 10 }}>暂无运行记录</div> : (
                  <table className="ad-table">
                    <thead><tr><th>来源</th><th>状态</th><th>窗口（UTC）</th><th>明细 / 新增 / 更新</th><th>说明</th></tr></thead>
                    <tbody>{runs.map(r => (
                      <tr key={r.id}>
                        <td>{r.run_mode === 'scheduled' ? '定时' : r.run_mode === 'backfill' ? '回填' : '手动'}</td>
                        <td className={r.status === 'success' ? 'ad-run-ok' : 'ad-run-fail'}>
                          {r.status === 'success' ? '成功' : r.status === 'failed' ? '失败' : '运行中'}
                        </td>
                        <td>{r.window_from?.slice(0, 10) || '—'} ~ {r.window_to?.slice(0, 10) || '—'}</td>
                        <td>{r.fetched_count ?? 0} / {r.inserted_count ?? 0} / {r.updated_count ?? 0}</td>
                        <td>{r.error || '—'}</td>
                      </tr>
                    ))}</tbody>
                  </table>
                )}
              </div>
            )}
            <div className="ad-modal-foot">
              <button className="btn" disabled={fetchingId !== null} onClick={() => void fetchNow()}>
                {fetchingId !== null ? '拉取中…' : '立即拉取明细'}
              </button>
              <button className="btn" disabled={testingId !== null} onClick={() => void retest()}>
                {testingId !== null ? '测试中…' : '重新测试'}
              </button>
              <button className="btn" disabled={savingSettings} onClick={() => void saveSettings()}>
                {savingSettings ? '保存中…' : '保存设置'}
              </button>
              <button className="btn danger" onClick={() => void remove()}>删除</button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
