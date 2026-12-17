/**
 * V4.199 · 广告主数据 / 转化汇总表。
 * 对 api_unified_fact 按「时间桶（天/月/年）+ 勾选维度」聚合销售 / 佣金金额，
 * 与「转化日志」明细同源口径（原币未换算，冲正/取消按原值入账）。
 * V4.202：显示字段可选 + 勾选即聚合 + 筛选区「常用 / 更多」分层 + 联动。
 *   - 固定维度：广告主(connection_name)、模板(template_name)——锁定显示，不可取消；
 *   - 时间粒度三选一必选；广告主名称默认勾选，广告主ID/事件名称/品牌名称可选；
 *   - 取消勾选的维度：不进 GROUP BY、隐藏其筛选控件、清除已选筛选值（联动）；
 *   - 常用筛选常驻（时间/广告主名称/模板/币种多选），其余折叠进「更多筛选」。
 */
import { useEffect, useMemo, useState } from 'react'
import {
  advertiserApi, ApiConnection, ReportColumn, ReportSummary,
  ReportSummaryFilter, ReportSummaryOptions,
} from '../api'
import {
  reportRange, reportWindow, ReportRangeKey,
} from '../datetime'
import { UiMultiSelect } from '../ui'

const CURRENCY_SYMBOLS: Record<string, string> = {
  USD: '💲', CNY: '¥', JPY: '¥', EUR: '€', GBP: '£', CAD: 'C$', AUD: 'A$',
  NZD: 'NZ$', CHF: 'CHF', SEK: 'kr', BRL: 'R$', MXN: 'MX$', INR: '₹', KRW: '₩', SGD: 'S$',
}
function currencyCode(code: unknown): string { return String(code || '').trim().toUpperCase() }
function currencySymbol(code: unknown): string {
  const k = currencyCode(code)
  return CURRENCY_SYMBOLS[k] || k
}

const DEFAULT_RANGE: ReportRangeKey = 'thisMonth'
const FIXED_DIMS = ['connection_name', 'template_name']
const OPTIONAL_DIMS = ['advertiser_name', 'advertiser_id', 'event_name', 'campaign_name']
/** 常用筛选区优先展示的维度（用户口径） */
const PRIMARY_DIMS = ['advertiser_name', 'template_name']

/** 按后端 format 渲染单元格；数值字段带真实币种符号，维度为空显示 — */
function cell(v: unknown, col: ReportColumn, currency?: unknown): string {
  if (v === null || v === undefined || v === '') return '—'
  const fmt = col.format || 'text'
  const map = col.enum_map || {}
  if (fmt === 'enum' || fmt === 'bool') {
    const key = fmt === 'bool' ? (v === true || v === 1 || v === '1' ? '1' : '0') : String(v)
    if (map[key] !== undefined) return map[key]
  }
  if (fmt === 'currency') return currencyCode(v)
  if (fmt === 'decimal2') {
    const n = Number(v)
    const sym = currency ? currencySymbol(currency) : ''
    return (isNaN(n) ? String(v) : n.toFixed(2)) + (sym ? ' ' + sym : '')
  }
  if (fmt === 'int') return String(v)
  return String(v)
}

function money(v: number): string {
  return Number(v || 0).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}

/** 数值字段（末行合计只对这些列求和）：销售金额 / 佣金金额 */
const NUMERIC_KEYS = ['sale_amount_usd', 'commission_amount_usd']

const EMPTY_SUMMARY: ReportSummary = {
  rows: [], columns: [], total: 0, page: 1, page_size: 20, total_pages: 0,
  grain: 'day', group_dims: [], page_totals: { sale_amount_usd: 0, commission_amount_usd: 0 },
  source_table: 'api_unified_fact', note: '', unavailable_metrics: [],
}

export default function ConversionSummary() {
  const [connections, setConnections] = useState<ApiConnection[]>([])
  const [options, setOptions] = useState<ReportSummaryOptions | null>(null)

  // 草稿筛选条件：点「查询」才提交到 applied
  const [connectionId, setConnectionId] = useState<number | ''>('')
  const [rangeKey, setRangeKey] = useState<ReportRangeKey>(DEFAULT_RANGE)
  const initialWindow = useMemo(() => reportRange(DEFAULT_RANGE), [])
  const [dateFrom, setDateFrom] = useState(initialWindow.fromDate)
  const [dateTo, setDateTo] = useState(initialWindow.toDate)
  const [grainDraft, setGrainDraft] = useState('day')
  const [currencyDraft, setCurrencyDraft] = useState<string[]>([])   // V4.202：币种多选
  const [keywordDraft, setKeywordDraft] = useState('')
  const [multiDraft, setMultiDraft] = useState<Record<string, string[]>>({})

  // V4.202：显示字段勾选——固定维度恒勾选，可选维度默认只勾 advertiser_name
  const [showDims, setShowDims] = useState<Record<string, boolean>>(() => ({
    connection_name: true, template_name: true,
    advertiser_name: true, advertiser_id: false, event_name: false, campaign_name: false,
  }))
  const [showMore, setShowMore] = useState(false)  // 「更多筛选」折叠开关

  const [applied, setApplied] = useState<ReportSummaryFilter>(() => ({
    date_from: initialWindow.from || undefined,
    date_to: initialWindow.to || undefined,
    date_to_exclusive: initialWindow.toExclusive || undefined,
    grain: 'day',
    group_dims: JSON.stringify(['advertiser_name']),
  }))
  const [summary, setSummary] = useState<ReportSummary>(EMPTY_SUMMARY)
  const [page, setPage] = useState(1)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const timeWindow = useMemo(() => {
    if (rangeKey) return reportRange(rangeKey)
    return reportWindow(dateFrom, dateTo)
  }, [rangeKey, dateFrom, dateTo])

  const dims = options?.dimensions || []
  const grains = options?.time_grains || [
    { key: 'day', label: '天' }, { key: 'month', label: '月' }, { key: 'year', label: '年' },
  ]
  const dimLabel = (key: string) => dims.find(d => d.key === key)?.label || key
  const isShown = (key: string) => FIXED_DIMS.includes(key) || !!showDims[key]

  /** 勾选/取消显示维度：固定维度不可取消；可选维度取消时联动清除该维度的筛选值。 */
  function toggleDim(key: string) {
    if (FIXED_DIMS.includes(key)) return
    const next = !showDims[key]
    setShowDims(prev => ({ ...prev, [key]: next }))
    if (!next) setMultiDraft(prev => ({ ...prev, [key]: [] }))
  }

  function commitQuery() {
    // 勾选的可选维度 + 固定维度 → group_dims（后端恒定加固定维度，这里只传可选即可，
    // 但显式带上固定维度更清晰、也保证顺序稳定）。
    const chosen = [...FIXED_DIMS, ...OPTIONAL_DIMS.filter(k => showDims[k])]
    const f: ReportSummaryFilter = {
      connection_id: connectionId === '' ? undefined : Number(connectionId),
      date_from: timeWindow.from || undefined,
      date_to: timeWindow.to || undefined,
      date_to_exclusive: timeWindow.toExclusive || undefined,
      grain: grainDraft,
      group_dims: JSON.stringify(chosen),
      currency_codes: currencyDraft.length ? JSON.stringify(currencyDraft) : undefined,
      keyword: keywordDraft || undefined,
    }
    // 多选值序列化为 JSON 数组字符串；只传勾选显示的维度（联动：未勾选不筛选）
    for (const d of dims) {
      if (!isShown(d.key)) continue
      const vals = multiDraft[d.key] || []
      if (vals.length) (f as any)[d.key] = JSON.stringify(vals)
    }
    setApplied(f)
    setPage(1)
  }

  // 一次性加载配置：连接下拉 + 汇总维度/粒度/候选值
  useEffect(() => {
    let alive = true
    Promise.all([advertiserApi.connections(), advertiserApi.reportSummaryOptions()])
      .then(([conns, opts]) => {
        if (!alive) return
        setConnections(conns || [])
        setOptions(opts || null)
        setMultiDraft(Object.fromEntries((opts?.dimensions || []).map(d => [d.key, []])))
        // 后端若给了默认勾选，以后端为准（单一事实源）
        const defaults = opts?.default_group_dims
        if (defaults && defaults.length) {
          setShowDims(prev => {
            const n = { ...prev }
            OPTIONAL_DIMS.forEach(k => { n[k] = defaults.includes(k) })
            return n
          })
        }
      })
      .catch((e) => alive && setError(e?.message || '配置加载失败'))
    return () => { alive = false }
  }, [])

  // 已提交条件 / 翻页才刷新汇总
  useEffect(() => {
    let alive = true
    setLoading(true); setError(null)
    advertiserApi.reportSummary({ ...applied, page, page_size: 20 })
      .then((s) => { if (alive) setSummary(s) })
      .catch((e) => alive && setError(e?.message || '汇总加载失败'))
      .finally(() => alive && setLoading(false))
    return () => { alive = false }
  }, [applied, page])

  const currency = currencyDraft.length ? currencyDraft[0] : ''
  const dimGroupDims = summary.group_dims || []
  // 常用区优先维度：advertiser_name / template_name；其余维度进「更多筛选」
  const primaryDims = PRIMARY_DIMS.filter(k => isShown(k))
  const moreDims = dims.filter(d => d.key !== 'advertiser_name' && d.key !== 'template_name' && isShown(d.key))
    .map(d => d.key)

  function renderDimFilter(key: string) {
    return (
      <UiMultiSelect
        key={key}
        label={dimLabel(key)}
        options={options?.options?.[key] || []}
        value={multiDraft[key] || []}
        onChange={(vals) => setMultiDraft(prev => ({ ...prev, [key]: vals }))}
      />
    )
  }

  return (
    <div className="ad-data-page">
      <div className="ad-sec-head">
        <div>
          <h2 className="ad-sec-title">转化汇总</h2>
          <span className="muted">{summary.note || '按天 / 月 / 年聚合的销售与佣金汇总'}</span>
        </div>
      </div>

      {/* V4.202：显示字段勾选区——时间三选一必选 + 维度勾选（广告主/模板锁定） */}
      <div className="ad-summary-fields">
        <div className="ad-fields-row">
          <span className="ad-fields-title">汇总粒度</span>
          <div className="ad-grain-pick" role="radiogroup" aria-label="汇总粒度">
            {grains.map(g => (
              <label key={g.key} className={'ad-grain-opt' + (grainDraft === g.key ? ' on' : '')}>
                <input type="radio" name="summary-grain" checked={grainDraft === g.key}
                  onChange={() => setGrainDraft(g.key)} />{g.label}
              </label>
            ))}
          </div>
          <span className="ad-fields-hint">必选，决定按天 / 月 / 年聚合</span>
        </div>
        <div className="ad-fields-row">
          <span className="ad-fields-title">显示字段</span>
          <div className="ad-field-checks">
            {FIXED_DIMS.map(k => (
              <label key={k} className="ad-field-check locked" title="渠道来源关键信息，必须显示">
                <input type="checkbox" checked disabled />{dimLabel(k)}<span className="ad-field-tag">必选</span>
              </label>
            ))}
            {OPTIONAL_DIMS.map(k => (
              <label key={k} className={'ad-field-check' + (showDims[k] ? ' on' : '')}>
                <input type="checkbox" checked={!!showDims[k]} onChange={() => toggleDim(k)} />{dimLabel(k)}
              </label>
            ))}
          </div>
          <span className="ad-fields-hint">勾选后按该维度聚合，未勾选则合并</span>
        </div>
      </div>

      {/* V4.202：常用筛选常驻——时间 / 广告主名称 / 模板 / 币种 */}
      <div className="ad-filter-bar ad-summary-filter">
        <label>时间区间
          <select value={rangeKey} onChange={(e) => {
            const key = e.target.value as ReportRangeKey
            setRangeKey(key)
            if (key) { const w = reportRange(key); setDateFrom(w.fromDate); setDateTo(w.toDate) }
          }}>
            <option value="">自定义</option>
            <option value="today">今日</option>
            <option value="yesterday">昨日</option>
            <option value="last7">近七天</option>
            <option value="thisMonth">本月</option>
            <option value="lastMonth">上月（整月）</option>
          </select>
        </label>
        <label>起始日期<input type="date" value={dateFrom} onChange={(e) => {
          setRangeKey(''); setDateFrom(e.target.value)
        }} /></label>
        <label>结束日期<input type="date" value={dateTo} onChange={(e) => {
          setRangeKey(''); setDateTo(e.target.value)
        }} /></label>
        {primaryDims.map(renderDimFilter)}
        <div className="ad-cur-multi">
          <UiMultiSelect label="币种" options={options?.options?.['currency_code'] || []}
            value={currencyDraft} onChange={setCurrencyDraft} />
        </div>
        {rangeKey === 'today' && <span className="ad-inline-hint">今日截至当前整点</span>}
        <button className="btn primary" onClick={commitQuery} disabled={loading}>查询</button>
        {loading && <span className="ad-inline-hint">加载中…</span>}
      </div>

      {/* V4.202：更多筛选折叠——广告主 / 广告主ID / 事件名称 / 品牌名称 / 连接 / 关键词 */}
      <div className="ad-summary-more">
        <button type="button" className="ad-more-toggle" onClick={() => setShowMore(s => !s)}
          aria-expanded={showMore}>
          <span className="ad-more-caret">{showMore ? '▾' : '▸'}</span>
          更多筛选
          {moreDims.length + 2 > 0 && <span className="ad-more-count">{moreDims.length + 2}</span>}
        </button>
        {showMore && (
          <div className="ad-more-body">
            {moreDims.map(renderDimFilter)}
            <label>API 连接
              <select value={connectionId} onChange={(e) => setConnectionId(e.target.value ? Number(e.target.value) : '')}>
                <option value="">全部连接</option>
                {connections.map((c) => <option key={c.id} value={c.id}>{c.name}</option>)}
              </select>
            </label>
            <label>关键词<input value={keywordDraft} placeholder="订单号 / 佣金ID / 广告主"
              onChange={(e) => setKeywordDraft(e.target.value)} /></label>
          </div>
        )}
      </div>

      {error && <div className="ad-msg ad-msg-error">汇总加载失败：{error}</div>}

      <div className="card ad-panel">
        <div className="ad-panel-head">
          <h3>转化汇总表</h3>
          <span className="muted">共 {summary.total} 组 · 按{dimGroupDims.length ? '天/月/年 + ' + dimGroupDims.map(dimLabel).join('、') : '天/月/年'}聚合 · 原币未换算</span>
        </div>
        <div className="ad-table-wrap">
          <table className="ad-table ad-summary-table">
            <thead>
              <tr>
                <th className="ad-row-index">序号</th>
                {summary.columns.map((c) => <th key={c.column_key}>{c.label}{c.unit ? ` (${c.unit})` : ''}</th>)}
              </tr>
            </thead>
            <tbody>
              {summary.rows.length === 0 && (
                <tr><td colSpan={summary.columns.length + 1} className="ad-empty">
                  暂无汇总数据。请在「API对接」完成明细落库后，调整时间区间或取消维度筛选再查询。
                </td></tr>
              )}
              {summary.rows.map((row, i) => (
                <tr key={i}>
                  <td className="ad-row-index">{i + 1}</td>
                  {summary.columns.map((c) => (
                    <td key={c.column_key} className={NUMERIC_KEYS.includes(c.column_key) ? 'ad-num' : ''}>
                      {cell(row[c.column_key], c, currency)}
                    </td>
                  ))}
                </tr>
              ))}
              {/* V4.199：末行本页合计——只有数值字段显示汇总值，维度列留空 */}
              {summary.rows.length > 0 && (
                <tr className="ad-total-row">
                  <td className="ad-row-index">本页合计</td>
                  {summary.columns.map((c) => (
                    <td key={c.column_key} className={NUMERIC_KEYS.includes(c.column_key) ? 'ad-num' : ''}>
                      {NUMERIC_KEYS.includes(c.column_key)
                        ? money(summary.page_totals[c.column_key as keyof typeof summary.page_totals])
                            + (currency ? ' ' + currencySymbol(currency) : '')
                        : ''}
                    </td>
                  ))}
                </tr>
              )}
            </tbody>
          </table>
        </div>
        <div className="ad-list-foot">
          <span className="ad-list-count">当前加载 {summary.rows.length} 组 / 共 {summary.total} 组</span>
          {summary.total_pages > 1 && (
            <div className="ad-pager">
              <button className="ad-btn ad-btn-ghost" disabled={page <= 1} onClick={() => setPage((p) => p - 1)}>上一页</button>
              <span>第 {page} / {summary.total_pages} 页</span>
              <button className="ad-btn ad-btn-ghost" disabled={page >= summary.total_pages} onClick={() => setPage((p) => p + 1)}>下一页</button>
            </div>
          )}
        </div>
        {options?.truncated && dims.some(d => isShown(d.key) && options.truncated[d.key]) && (
          <p className="ad-drawer-hint">部分维度候选值超过 {options.option_limit} 项已截断，可通过关键词进一步缩小范围。</p>
        )}
      </div>
    </div>
  )
}
