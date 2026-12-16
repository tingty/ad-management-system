/**
 * V4.149 · 系统级 UI 组件规范（全模块通用）
 *
 * 目标：输入框、下拉、文本域、按钮与「创意工作台」保持一模一样的外观，
 * 同时把系统默认布局收敛为从上到下的单列结构，统一间距与高度。
 *
 * 约定：
 * 1. 所有新增/重构功能必须使用本文件的 Ui* 组件，不再手写 input/select/textarea/button 样式；
 * 2. 控件同时挂 cwb-* 与 ui-* 类名，外观直接复用创意工作台既有 CSS，避免两套样式漂移；
 * 3. 布局类 ui-page / ui-card / ui-form / ui-form-row 均为纵向单列，间距由 CSS 变量统一提供。
 */
import { forwardRef, useState } from 'react'
import type {
  AnchorHTMLAttributes,
  ButtonHTMLAttributes,
  InputHTMLAttributes,
  ReactNode,
  SelectHTMLAttributes,
  TextareaHTMLAttributes,
} from 'react'

function join(...parts: Array<string | false | null | undefined>): string {
  return parts.filter(Boolean).join(' ').trim()
}

type UiButtonProps = ButtonHTMLAttributes<HTMLButtonElement> & {
  variant?: 'secondary' | 'primary'
  active?: boolean
  block?: boolean
}

/** 按钮：secondary 与创意工作台 cwb-link-btn 同款，primary 与 cwb-start 同款。 */
export function UiButton({
  variant = 'secondary', active = false, block = false, className = '', type = 'button', ...rest
}: UiButtonProps) {
  return (
    <button
      {...rest}
      type={type}
      className={join(
        'ui-btn',
        variant === 'primary' ? 'ui-btn-primary cwb-start' : 'cwb-link-btn',
        active && 'active',
        block && 'block',
        className,
      )}
    />
  )
}

/** 链接形态的次级按钮：与 UiButton secondary 同款。 */
export function UiLinkButton({
  className = '', block = false, ...rest
}: AnchorHTMLAttributes<HTMLAnchorElement> & { block?: boolean }) {
  return <a {...rest} className={join('ui-btn cwb-link-btn', block && 'block', className)} />
}

/** 单行输入框：与创意工作台 cwb-input 同款，固定 40px 高。 */
export const UiInput = forwardRef<HTMLInputElement, InputHTMLAttributes<HTMLInputElement>>(
  function UiInput({ className = '', ...rest }, ref) {
    return <input {...rest} ref={ref} className={join('ui-input cwb-input', className)} />
  },
)

/** 下拉框：与创意工作台 cwb-select 同款，固定 40px 高。 */
export function UiSelect({ className = '', children, ...rest }: SelectHTMLAttributes<HTMLSelectElement>) {
  return (
    <select {...rest} className={join('ui-select cwb-select', className)}>
      {children}
    </select>
  )
}

/** V4.199：下拉多选——复选框列表收纳于弹出面板，选后显示“已选 N 项”。
 *  复用于转化汇总表的维度多选筛选；控件同时挂 ui-* 与 ad-* 类，沿用系统既有外观。 */
export function UiMultiSelect({
  options, value, onChange, placeholder = '全部', label,
}: {
  options: string[]
  value: string[]
  onChange: (values: string[]) => void
  placeholder?: string
  label?: string
}) {
  const [open, setOpen] = useState(false)
  const toggle = (opt: string) => {
    onChange(value.includes(opt) ? value.filter(v => v !== opt) : [...value, opt])
  }
  const summary = value.length === 0 ? placeholder : (value.length <= 2 ? value.join('、') : `已选 ${value.length} 项`)
  return (
    <div className="ui-multiselect ad-multiselect">
      {label && <span className="ui-multiselect-label ad-multiselect-label">{label}</span>}
      <button type="button" className="ui-multiselect-trigger ad-multiselect-trigger"
        onClick={() => setOpen(o => !o)} aria-expanded={open}>
        <span className={value.length ? '' : 'ui-multiselect-ph'} title={summary}>{summary}</span>
        <span className="ui-multiselect-caret">{open ? '▴' : '▾'}</span>
      </button>
      {open && (
        <div className="ui-multiselect-panel ad-multiselect-panel">
          <div className="ui-multiselect-tools">
            <button type="button" onClick={() => onChange([])}>清空</button>
            <span>可选 {options.length} 项</span>
          </div>
          <div className="ui-multiselect-list">
            {options.length === 0 && <div className="ui-multiselect-empty">暂无可选项</div>}
            {options.map(opt => (
              <label className="ui-multiselect-item" key={opt}>
                <input type="checkbox" checked={value.includes(opt)} onChange={() => toggle(opt)} />
                <span>{opt}</span>
              </label>
            ))}
          </div>
          <div className="ui-multiselect-foot">
            <button type="button" onClick={() => setOpen(false)}>完成</button>
          </div>
        </div>
      )}
    </div>
  )
}

/** 文本域：与创意工作台 cwb-supplement-input 同款。 */
export function UiTextarea({ className = '', ...rest }: TextareaHTMLAttributes<HTMLTextAreaElement>) {
  return <textarea {...rest} className={join('ui-textarea cwb-supplement-input', className)} />
}

/** 表单行：标签在上、控件在下，纵向排列；与创意工作台控件外观一致但布局更紧凑。 */
export function UiFormRow({
  label, hint, children, htmlFor,
}: { label: ReactNode; hint?: ReactNode; children: ReactNode; htmlFor?: string }) {
  return (
    <div className="ui-form-row">
      <label className="ui-field-label" htmlFor={htmlFor}>{label}</label>
      {children}
      {hint && <div className="ui-field-hint">{hint}</div>}
    </div>
  )
}

/** 模块卡片：标题、说明、动作区均为纵向排列，避免左右平铺。 */
export function UiCard({
  title, subtitle, actions, children, className = '',
}: { title?: ReactNode; subtitle?: ReactNode; actions?: ReactNode; children: ReactNode; className?: string }) {
  return (
    <section className={join('ui-card cwb-input-card', className)}>
      {(title || subtitle || actions) && (
        <div className="ui-card-head">
          {title && <h3 className="ui-card-title">{title}</h3>}
          {subtitle && <div className="ui-card-subtitle">{subtitle}</div>}
          {actions && <div className="ui-action-row">{actions}</div>}
        </div>
      )}
      {children}
    </section>
  )
}

/** 次级面板：用于脚本分段、脚本 detail、确认闸门等。 */
export function UiPanel({
  title, subtitle, actions, children, className = '',
}: { title?: ReactNode; subtitle?: ReactNode; actions?: ReactNode; children?: ReactNode; className?: string }) {
  return (
    <div className={join('ui-panel', className)}>
      {(title || subtitle || actions) && (
        <div className="ui-panel-head">
          {title && <div className="ui-panel-title">{title}</div>}
          {subtitle && <div className="ui-panel-subtitle">{subtitle}</div>}
          {actions && <div className="ui-action-row">{actions}</div>}
        </div>
      )}
      {children}
    </div>
  )
}

/** 纵向操作区：按钮一列排布；inline 时改为自动换行横排，仅用于少量纯操作。 */
export function UiActionRow({
  children, inline = false, className = '',
}: { children: ReactNode; inline?: boolean; className?: string }) {
  return <div className={join('ui-action-row', inline && 'inline', className)}>{children}</div>
}

/** 纵向堆栈：系统默认间距。 */
export function UiStack({
  children, gap = 'normal', className = '',
}: { children: ReactNode; gap?: 'tight' | 'normal' | 'loose'; className?: string }) {
  return <div className={join('ui-stack', `gap-${gap}`, className)}>{children}</div>
}

/** 勾选项：复选框与文案同一行，整块作为独立表单行出现。 */
export function UiCheckRow({
  checked, onChange, children, disabled = false,
}: { checked: boolean; onChange: (checked: boolean) => void; children: ReactNode; disabled?: boolean }) {
  return (
    <label className="ui-check-row">
      <input type="checkbox" checked={checked} disabled={disabled} onChange={e => onChange(e.target.checked)} />
      <span>{children}</span>
    </label>
  )
}

/** V4.157 / 需求1：单选组。原生 radio 只在共享层出现，页面不写原生表单标签。 */
export function UiRadioRow({
  name, options, value, onChange,
}: {
  name: string
  options: { value: string; label: string }[]
  value: string
  onChange: (value: string) => void
}) {
  return (
    <div className="ui-radio-row" role="radiogroup">
      {options.map(opt => (
        <label className="ui-radio-item" key={opt.value}>
          <input type="radio" name={name} value={opt.value}
            checked={value === opt.value} onChange={() => onChange(opt.value)} />
          <span>{opt.label}</span>
        </label>
      ))}
    </div>
  )
}

/* ===== V4.163 · JSON 可读视图（API 测试响应、原始 payload 等通用） ===== */

type UiJsonKind = 'object' | 'array' | 'string' | 'number' | 'boolean' | 'null'

function uiJsonKindOf(v: unknown): UiJsonKind {
  if (v === null || v === undefined) return 'null'
  if (Array.isArray(v)) return 'array'
  if (typeof v === 'object') return 'object'
  if (typeof v === 'string') return 'string'
  if (typeof v === 'number') return 'number'
  return 'boolean'
}

function uiJsonScalar(v: unknown): string {
  if (v === null || v === undefined) return 'null'
  if (typeof v === 'string') return JSON.stringify(v.length > 120 ? `${v.slice(0, 120)}…` : v)
  return String(v)
}

function UiJsonNode({ label, value, depth, openDepth }: {
  label: string | null
  value: unknown
  depth: number
  openDepth: number
}) {
  const [open, setOpen] = useState(depth < openDepth)
  const kind = uiJsonKindOf(value)
  const indent = { paddingLeft: `calc(var(--ui-json-indent) * ${depth})` }
  const name = label === null ? null : (
    <>
      <span className="ui-json-key">{JSON.stringify(label)}</span>
      <span className="ui-json-punc">: </span>
    </>
  )
  if (kind !== 'object' && kind !== 'array') {
    return (
      <div className="ui-json-line" style={indent}>
        {name}
        <span className={`ui-json-val ui-json-${kind}`} title={typeof value === 'string' ? value : undefined}>
          {uiJsonScalar(value)}
        </span>
      </div>
    )
  }
  const entries: Array<[string, unknown]> = Array.isArray(value)
    ? value.map((item, i) => [`[${i}]`, item])
    : Object.entries(value as Record<string, unknown>)
  return (
    <div className="ui-json-node">
      <div className="ui-json-line" style={indent}>
        <button type="button" className="ui-json-toggle" aria-expanded={open} onClick={() => setOpen(o => !o)}>
          {open ? '▾' : '▸'}
        </button>
        {name}
        <span className="ui-json-kind">{kind === 'array' ? `Array(${entries.length})` : `Object(${entries.length})`}</span>
      </div>
      {open && entries.map(([key, val]) => (
        <UiJsonNode key={key} label={key} value={val} depth={depth + 1} openDepth={openDepth} />
      ))}
    </div>
  )
}

/**
 * JSON 可读视图：结构化 value 优先，字符串/文本自动尝试 JSON.parse；
 * 树形默认展开前两层，支持逐级折叠、树形/原文切换与一键复制。
 * 非 JSON 内容降级为等宽原文，不篡改上游内容。
 */
export function UiJsonView({ value, text, className = '', openDepth = 2 }: {
  value?: unknown
  text?: string
  className?: string
  openDepth?: number
}) {
  const [mode, setMode] = useState<'tree' | 'raw'>('tree')
  const [copied, setCopied] = useState(false)
  let parsed: unknown = value
  let isJson = false
  if (typeof value === 'string' && value.trim()) {
    try { parsed = JSON.parse(value); isJson = true } catch { parsed = value }
  } else if (value !== null && value !== undefined && value !== '') {
    isJson = true
  } else if (typeof text === 'string' && text.trim()) {
    try { parsed = JSON.parse(text); isJson = true } catch { parsed = text }
  }
  const raw = typeof text === 'string' && text.trim() ? text
    : isJson ? JSON.stringify(parsed, null, 2)
      : (text || '—')
  const count = Array.isArray(parsed) ? parsed.length
    : parsed && typeof parsed === 'object' ? Object.keys(parsed as Record<string, unknown>).length
      : 1
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(raw)
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1600)
    } catch { setCopied(false) }
  }
  return (
    <div className={join('ui-json-view', className)}>
      <div className="ui-json-toolbar">
        <span className={join('ui-json-badge', !isJson && 'raw')}>{isJson ? `JSON · ${count} 项` : '文本'}</span>
        <span className="ui-json-meta">{isJson ? '树形视图 · 点击箭头展开' : '非 JSON 原文'}</span>
        {isJson && (
          <button type="button" className="ui-json-tool" onClick={() => setMode(m => m === 'tree' ? 'raw' : 'tree')}>
            {mode === 'tree' ? '原文' : '树形'}
          </button>
        )}
        <button type="button" className="ui-json-tool" onClick={() => void copy()}>{copied ? '已复制' : '复制'}</button>
      </div>
      {!isJson || mode === 'raw' ? (
        <pre className="ui-json-raw">{raw}</pre>
      ) : (
        <div className="ui-json-tree">
          <UiJsonNode label={null} value={parsed} depth={0} openDepth={openDepth} />
        </div>
      )}
    </div>
  )
}
