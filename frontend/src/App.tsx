import { useEffect, useState, Fragment } from 'react'
import type { ReactNode } from 'react'
import { api, clearToken, getToken, User } from './api'
import MaterialHistory from './pages/MaterialHistory'
import Login from './pages/Login'
import LLMSettings from './pages/LLMSettings'
import Accounts from './pages/Accounts'
import Logs from './pages/Logs'
import ReleaseNotes from './pages/ReleaseNotes'
import CreativeWorkbench from './pages/CreativeWorkbench'
import CreativeAnalysis from './pages/CreativeAnalysis'
import SpecLibrary from './pages/SpecLibrary'
import MaterialPromptManage from './pages/MaterialPromptManage'
import MaterialWorkshop from './pages/MaterialWorkshop'
import CwTaskDock from './CwTaskDock'
import AdvertiserApi from './pages/AdvertiserApi'
import AdvertiserReports from './pages/AdvertiserReports'
import ConversionSummary from './pages/ConversionSummary'
import ImitateVideo from './pages/ImitateVideo'

/* V4.75：移除「素材创作平台」（素材创作 / 素材提示词）两个子模块及其独占代码，
   「素材历史」迁移为「创意工作台」的最后一个二级菜单；系统设置保留。 */
type Tab = 'workshop' | 'workbench' | 'creativeanalysis' | 'speclibrary' | 'materialprompts' | 'history'
  | 'llm' | 'accounts' | 'logs' | 'releasenotes' | 'advertiserapi' | 'advertiserreports' | 'conversionsummary' | 'imitatevideo'

const ROLE_LABEL: Record<string, string> = {
  admin: '管理员', manager: '投放经理', editor: '投放执行', viewer: '只读',
}

const TABS: Tab[] = ['workshop', 'workbench', 'creativeanalysis', 'speclibrary', 'materialprompts', 'history',
  'llm', 'accounts', 'logs', 'releasenotes', 'advertiserapi', 'advertiserreports', 'conversionsummary', 'imitatevideo']
const SB_KEY = 'admb_sidebar'

/* ---------------- 菜单结构：一级 → 二级 ---------------- */

type NavItem = { key: Tab; label: string; desc: string; icon: string; pageTitle?: string }
type NavGroup = { name: string; icon: string; items: NavItem[] }

/* 创意工作台：自动化创意素材创作中枢。
   V4.117：「全球创意分析」改造为「素材创意模板库」并迁入「素材工作坊」分组，本组不再包含该项。
   含「创意工作台」（对话式自动创作）、「素材标准库」「提示词管理」与「素材历史」（固定最后一位）。 */
const GROUP_WORKBENCH: NavGroup = {
  name: '创意工作台',
  icon: 'compass',
  items: [
    // V4.116：说明收敛为一句，避免与组件内部标题 / 说明重复占用顶部空间。
    { key: 'workbench', label: '创意工作台', icon: 'compass',
      desc: '输入落地页 / 应用链接或产品信息并选择推广媒体，AI 自动完成产品分析、创意规划与素材生成。' },
    { key: 'speclibrary', label: '素材标准库', icon: 'tags',
      desc: '图片与视频素材规格的唯一标准来源，逐平台逐广告产品列出尺寸、比例、格式、大小、时长与伴随素材，并标注官方核验状态与来源；生成链路直接引用，展示与生成始终一致。' },
    { key: 'materialprompts', label: '提示词管理', icon: 'filetext',
      desc: '统一管理文案 / 图片 / 视频三类通用提示词：每条有一句话意图、可勾选的六层心理链条、带变量的中文模板；变量来自系统实际生成逻辑，可按产品分析自动匹配覆盖层级。' },
    { key: 'history', label: '素材历史', icon: 'history',
      desc: '归档已分析整理的网站、广告文案与推广图片；可放大查阅、单张或打包再下载，并支持批量删除历史信息' },
  ],
}

/* 素材工作坊：把链接或产品描述变成可预览、可下载的文案与图片（默认方案）；
   V4.117：原「全球创意分析」改造为「素材创意模板库」并入本分组，成为第二个子项，
   分组由 1 条升为 2 条 → 自动渲染为可折叠二级菜单。专业参数仍留在创意工作台。 */
const GROUP_WORKSHOP: NavGroup = {
  name: '素材工作坊',
  icon: 'wand',
  items: [
    // V4.108：本模块按产品要求隐藏说明行，desc 留空，页头只保留标题。
    { key: 'workshop', label: '素材工作坊', icon: 'wand', desc: '' },
    { key: 'creativeanalysis', label: '素材创意模板库', icon: 'atom',
      desc: '导入并解构推广图片 / 视频，沉淀可复用的创意模板；供「按模板创作」引用。' },
  ],
}

/* V4.124 广告主数据：全新一级模块，与现有分组完全隔离，仅共享登录态与全局样式变量。
   V4.199：「广告主报表」更名为「转化日志」（本就是全部推广的转化佣金明细日志）；
   新增「转化汇总表」二级菜单，按时间桶 + 维度聚合销售 / 佣金金额。 */
const GROUP_ADVERTISER_DATA: NavGroup = {
  name: '广告主数据',
  icon: 'database',
  items: [
    { key: 'advertiserapi', label: '广告主API', icon: 'cloud',
      pageTitle: 'API对接', desc: '' },
    { key: 'advertiserreports', label: '转化日志', icon: 'chart',
      pageTitle: '转化日志',
      desc: '记录全部推广的转化佣金日志，展示完整明细、收入概览，并可下钻到原始记录。' },
    { key: 'conversionsummary', label: '转化汇总表', icon: 'chart',
      pageTitle: '转化汇总表',
      desc: '按天 / 月 / 年时间粒度聚合广告主、模板、事件、品牌等维度的销售金额与佣金金额，支持多选筛选。' },
  ],
}

/* V4.145：模仿创作视频——独立一级菜单，单入口。以专业投放视频为学习对象，
   解构其创作方案后重新演绎出符合投放规格的新片；本版仅骨架（不产生费用）。 */
const GROUP_IMITATE_VIDEO: NavGroup = {
  name: '模仿创作视频',
  icon: 'sparkles',
  items: [
    { key: 'imitatevideo', label: '模仿创作视频', icon: 'sparkles',
      desc: '以专业投放视频为学习对象，系统解构其创作方案输出分析脚本，再重新演绎出符合投放规格的新视频。' },
  ],
}

const GROUP_SYSTEM: NavGroup = {
  name: '系统设置',
  icon: 'gear',
  items: [
    { key: 'llm', label: '大模型配置', icon: 'cpu',
      desc: '按用途（分析 / 文案 / 图片 / 视频）配置大模型接口，保存即热切换，可测试连通性' },
    { key: 'accounts', label: '账号', icon: 'user',
      desc: '创建与管理账号、分配角色权限；创建或编辑在弹窗中完成' },
    { key: 'logs', label: '日志', icon: 'filetext',
      desc: '审计日志与登录日志：配置变更、账号操作、提示词修改，以及全部账号的登录（账号 / IP / 时间）可追溯' },
    { key: 'releasenotes', label: '新版通知', icon: 'bell',
      desc: '每次系统更新后自动同步：显示版本号与总结式更新要点，按版本从新到旧查阅；存在未读新版本时菜单项显示红点提示' },
  ],
}

/* ---------------- 图标 ---------------- */

const PATHS: Record<string, ReactNode> = {
  gear: <>
    <circle cx="12" cy="12" r="3.1" />
    <path d="M19.5 14.2a1.7 1.7 0 0 0 .34 1.87l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.7 1.7 0 0 0-1.87-.34 1.7 1.7 0 0 0-1 1.55V20a2 2 0 1 1-4 0v-.09a1.7 1.7 0 0 0-1.1-1.55 1.7 1.7 0 0 0-1.87.34l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.7 1.7 0 0 0 .34-1.87 1.7 1.7 0 0 0-1.55-1H4a2 2 0 1 1 0-4h.09a1.7 1.7 0 0 0 1.55-1.1 1.7 1.7 0 0 0-.34-1.87l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.7 1.7 0 0 0 1.87.34H10a1.7 1.7 0 0 0 1-1.55V4a2 2 0 1 1 4 0v.09a1.7 1.7 0 0 0 1 1.55 1.7 1.7 0 0 0 1.87-.34l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.7 1.7 0 0 0-.34 1.87V10a1.7 1.7 0 0 0 1.55 1H20a2 2 0 1 1 0 4h-.09a1.7 1.7 0 0 0-1.55 1z" />
  </>,
  chevL: <path d="M15 6 9 12l6 6" />,
  caret: <path d="M6 9l6 6 6-6" />,
  logout: <><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4" /><path d="M16 17l5-5-5-5" /><path d="M21 12H9" /></>,
  cpu: <>
    <rect x="5" y="5" width="14" height="14" rx="2" />
    <rect x="9.5" y="9.5" width="5" height="5" rx="1" />
    <path d="M9 2v3M15 2v3M9 19v3M15 19v3M2 9h3M2 15h3M19 9h3M19 15h3" />
  </>,
  user: <><circle cx="12" cy="8" r="4" /><path d="M4 21c0-3.9 3.6-6.5 8-6.5s8 2.6 8 6.5" /></>,
  filetext: <><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" /><path d="M14 2v6h6M9 13h6M9 17h6" /></>,
  sparkles: <><path d="M12 3l1.8 4.8L18.6 9.6 13.8 11.4 12 16.2 10.2 11.4 5.4 9.6 10.2 7.8z" /><path d="M19 14l.9 2.3 2.3.9-2.3.9L19 21l-.9-2.3-2.3-.9 2.3-.9z" /></>,
  wand: <><path d="M5.5 18.5 14 10" /><path d="M15 4l1 2 2 1-2 1-1 2-1-2-2-1 2-1z" /></>,
  tags: <><path d="M20.6 13.4 13.4 20.6a2 2 0 0 1-2.8 0l-7.2-7.2A2 2 0 0 1 3 11.8V5a2 2 0 0 1 2-2h6.8a2 2 0 0 1 1.4.6l7.4 7.4a2 2 0 0 1 0 2.8z" /><circle cx="7.5" cy="7.5" r="1.5" /></>,
  bell: <><path d="M18 8a6 6 0 1 0-12 0c0 7-3 9-3 9h18s-3-2-3-9" /><path d="M13.7 21a2 2 0 0 1-3.4 0" /></>,
  history: <><path d="M3.2 8A9 9 0 1 1 3 12" /><path d="M3 3v5h5" /><path d="M12 7v5l3.2 2" /></>,
  compass: <><circle cx="12" cy="12" r="9" /><path d="M15.5 8.5 11 11l-2.5 4.5L13 13z" /></>,
  database: <><ellipse cx="12" cy="5" rx="8" ry="3" /><path d="M4 5v7c0 1.7 3.6 3 8 3s8-1.3 8-3V5" /><path d="M4 12v7c0 1.7 3.6 3 8 3s8-1.3 8-3v-7" /></>,
  cloud: <><path d="M6.5 19a4.5 4.5 0 0 1-.5-9 6 6 0 0 1 11.6 1.5A3.8 3.8 0 0 1 17.5 19z" /></>,
  chart: <><path d="M4 20V10M10 20V4M16 20v-7M22 20H2" /></>,
  atom: <><circle cx="12" cy="12" r="1.6" /><ellipse cx="12" cy="12" rx="10" ry="4.2" /><ellipse cx="12" cy="12" rx="10" ry="4.2" transform="rotate(60 12 12)" /><ellipse cx="12" cy="12" rx="10" ry="4.2" transform="rotate(120 12 12)" /></>,
}

function Icon({ name, size = 18 }: { name: string; size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor"
      strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      {PATHS[name]}
    </svg>
  )
}

/* ---------------- 路由（hash 同步，刷新/后退不丢位置） ---------------- */

function tabFromHash(): Tab | null {
  let h = location.hash.replace(/^#\/?/, '').split('?')[0]
  // V4.124：规划路由 #/advertiser-data/api|reports 映射到独立页面 key，兼容短写。
  if (h === 'advertiser-data/api') h = 'advertiserapi'
  if (h === 'advertiser-data/reports') h = 'advertiserreports'
  return (TABS as string[]).includes(h) ? (h as Tab) : null
}

function allowedTabs(user: User): Tab[] {
  const canEdit = ['admin', 'manager', 'editor'].includes(user.role)
  // V4.100：materialprompts 必须列入白名单，否则点击后被下方校验重定向回工作台。
  return [
    ...(canEdit ? (['workshop', 'workbench', 'creativeanalysis', 'speclibrary', 'materialprompts', 'history', 'advertiserapi', 'advertiserreports', 'conversionsummary', 'imitatevideo'] as Tab[]) : []),
    ...(user.role === 'admin' ? (['llm', 'accounts', 'logs'] as Tab[]) : []),
    // 「新版通知」对所有角色开放，方便用户随时查阅每次优化与变更的版本内容
    'releasenotes',
  ]
}

function readCollapsed(): boolean {
  const v = localStorage.getItem(SB_KEY)
  if (v === '1') return true
  if (v === '0') return false
  return window.innerWidth < 1180
}

export default function App() {
  const [user, setUser] = useState<User | null>(null)
  const [booting, setBooting] = useState(true)
  const [tab, setTab] = useState<Tab>(() => tabFromHash() || 'workbench')
  const [collapsed, setCollapsed] = useState<boolean>(readCollapsed)
  const [groupOpen, setGroupOpen] = useState<Record<string, boolean>>({ workshop: true, workbench: true, system: true })
  // 版本发布「新版通知」红点：记录最新版本号 + 已读事件触发重算
  const [releaseLatest, setReleaseLatest] = useState<string | null>(null)
  const [seenTick, setSeenTick] = useState(0)

  useEffect(() => {
    const onUnauthorized = () => setUser(null)
    window.addEventListener('admb:unauthorized', onUnauthorized)
    return () => window.removeEventListener('admb:unauthorized', onUnauthorized)
  }, [])

  useEffect(() => {
    if (!getToken()) { setBooting(false); return }
    api.me().then(setUser).catch(() => setUser(null)).finally(() => setBooting(false))
  }, [])

  // 拉取最新版本号，用于「新版通知」红点提示。
  // V4.43：系统更新后即使不刷新页面，窗口聚焦 / 可见 / 定时轮询也会同步最新版本。
  useEffect(() => {
    if (!user) return
    let alive = true
    const load = () => api.releaseNotes()
      .then((d) => { if (alive) setReleaseLatest(d.latest) }).catch(() => {})
    load()
    const onVisible = () => { if (document.visibilityState === 'visible') load() }
    window.addEventListener('focus', load)
    document.addEventListener('visibilitychange', onVisible)
    const timer = window.setInterval(load, 60_000)
    return () => {
      alive = false
      window.removeEventListener('focus', load)
      document.removeEventListener('visibilitychange', onVisible)
      window.clearInterval(timer)
    }
  }, [user])

  // ReleaseNotes 页打开即视为已读，触发红点重算
  useEffect(() => {
    const onSeen = () => setSeenTick((t) => t + 1)
    window.addEventListener('admb:releaseSeen', onSeen)
    return () => window.removeEventListener('admb:releaseSeen', onSeen)
  }, [])

  useEffect(() => {
    const onHash = () => { const t = tabFromHash(); if (t) setTab(t) }
    window.addEventListener('hashchange', onHash)
    return () => window.removeEventListener('hashchange', onHash)
  }, [])

  // 窗口变窄自动收起；变宽时只有用户没手动设置过才自动展开，尊重手动选择
  useEffect(() => {
    const onResize = () => {
      if (window.innerWidth < 1180) setCollapsed(true)
      else if (localStorage.getItem(SB_KEY) === null) setCollapsed(false)
    }
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [])

  const toggleSidebar = (v: boolean) => {
    setCollapsed(v)
    localStorage.setItem(SB_KEY, v ? '1' : '0')
  }

  const go = (t: Tab) => {
    setTab(t)
    const hash = t === 'advertiserapi' ? '#/advertiser-data/api'
      : t === 'advertiserreports' ? '#/advertiser-data/reports' : '#/' + t
    if (location.hash !== hash) location.hash = hash
  }

  const logout = () => {
    // V4.86：先发起服务端登出记录（此刻 token 仍在，后端可解析出当前用户与 IP/时间）。
    // 不等待结果、失败也照常本地退出——审计记录写入失败不应卡住或阻断用户退出。
    try { void api.logout().catch(() => {}) } catch { /* ignore */ }
    clearToken()
    setUser(null)
    setTab('workbench')
    location.hash = ''
  }

  useEffect(() => {
    if (!user) return
    const allowed = allowedTabs(user)
    if (!allowed.includes(tab)) { go(allowed[0]); return }
    // 直接访问 / 刷新时 URL 可能没有 hash，补上让地址栏与当前页保持一致
    if (!tabFromHash()) location.hash = '#/' + tab
  }, [user, tab])

  const isEditor = !!user && ['admin', 'manager', 'editor'].includes(user.role)
  const isAdmin = user?.role === 'admin'

  const visibleGroups: NavGroup[] = [GROUP_WORKSHOP, GROUP_WORKBENCH, GROUP_ADVERTISER_DATA, GROUP_IMITATE_VIDEO, GROUP_SYSTEM]
    .map(g => ({
      ...g,
      items: g.items.filter(it =>
        it.key === 'releasenotes' ? true
          : (g === GROUP_SYSTEM ? isAdmin : isEditor)),
    }))
    .filter(g => g.items.length > 0)
  const allItems: NavItem[] = visibleGroups.flatMap(g => g.items)
  const cur: NavItem = allItems.find(i => i.key === tab) || allItems[0] || GROUP_WORKBENCH.items[0]
  const curGroup = visibleGroups.find(g => g.items.some(i => i.key === tab))

  useEffect(() => {
    if (user) document.title = `${cur.label} · 广告管理系统`
  }, [user, cur.label])

  if (booting) return <div className="app"><div className="card">加载中…</div></div>
  if (!user) return <Login onLogin={setUser} />

  const shownName = user.display_name || user.username
  const roleText = ROLE_LABEL[user.role] !== shownName ? (ROLE_LABEL[user.role] || '') : ''

  const lastSeen = localStorage.getItem('admb_lastRelease')
  const hasNewRelease = !!releaseLatest && releaseLatest !== lastSeen

  const renderItem = (it: NavItem) => (
    <button
      key={it.key}
      className={`sb-item ${tab === it.key ? 'active' : ''}`}
      onClick={() => go(it.key)}
      title={collapsed ? it.label : undefined}
    >
      <Icon name={it.icon} size={18} />
      {!collapsed && <span className="sb-label">{it.label}</span>}
      {it.key === 'releasenotes' && hasNewRelease && (
        <span className="sb-dot" title="有未读的新版本" />
      )}
    </button>
  )

  return (
    <div className={`shell ${collapsed ? 'sb-collapsed' : ''}`}>
      <aside className={`sidebar ${collapsed ? 'collapsed' : ''}`}>
        <div className="sb-brand">
          <button
            className={`sb-logo ${collapsed ? 'clickable' : ''}`}
            onClick={collapsed ? () => toggleSidebar(false) : undefined}
            title={collapsed ? '展开菜单' : '广告管理系统'}
          >
            广
          </button>
          {!collapsed && (
            <div className="sb-brand-txt">
              <b>广告管理系统</b>
              <span>创意工作台 · 版本通知</span>
            </div>
          )}
          {!collapsed && (
            <button className="sb-mini" title="收起菜单" onClick={() => toggleSidebar(true)}>
              <Icon name="chevL" size={16} />
            </button>
          )}
        </div>

        <nav className="sb-nav">
          {visibleGroups.map((g, i) => {
            // 注意：visibleGroups 经过 map 生成新对象，不能用 g === GROUP_WORKBENCH 判断
            // （那样两个分组都会落到 'system'，触发重复 key 且折叠状态互相串联）。
            // V4.108：只有一个条目的分组直接渲染成一级入口（如「素材工作坊」），
            // 不再套一层「分组标题 + 唯一子项」的重复层级。
            if (g.items.length === 1) {
              const it = g.items[0]
              return (
                <Fragment key={it.key}>
                  {i > 0 && <div className="sb-sep" />}
                  <button
                    className={`sb-item ${tab === it.key ? 'active' : ''}`}
                    onClick={() => go(it.key)}
                    title={collapsed ? g.name : undefined}
                  >
                    <Icon name={g.icon} size={18} />
                    {!collapsed && <span className="sb-label">{g.name}</span>}
                  </button>
                </Fragment>
              )
            }
            // V4.117：素材工作坊升为二级菜单，需第三个独立折叠 key，避免与 workbench/system 串台。
            const openKey = g.name === GROUP_WORKSHOP.name ? 'workshop'
              : g.name === GROUP_WORKBENCH.name ? 'workbench'
                : g.name === GROUP_ADVERTISER_DATA.name ? 'advertiserdata' : 'system'
            return (
              <Fragment key={openKey}>
                {i > 0 && <div className="sb-sep" />}
                <div className={`sb-group ${!collapsed && !groupOpen[openKey] ? 'closed' : ''}`}>
                  <button
                    className="sb-group-head"
                    title={collapsed ? g.name : `折叠 / 展开「${g.name}」`}
                    onClick={() => (collapsed ? toggleSidebar(false) : setGroupOpen(v => ({ ...v, [openKey]: !v[openKey] })))}
                  >
                    <Icon name={g.icon} size={16} />
                    {!collapsed && <span className="sb-gname">{g.name}</span>}
                    {!collapsed && <span className="sb-caret"><Icon name="caret" size={14} /></span>}
                  </button>
                  <div className="sb-items" hidden={!collapsed && !groupOpen[openKey]}>
                    {g.items.map(renderItem)}
                  </div>
                </div>
              </Fragment>
            )
          })}
        </nav>

        <div className="sb-foot">
          <div className="sb-avatar" title={shownName}>{shownName.slice(0, 1)}</div>
          {!collapsed && (
            <div className="sb-user-txt">
              <b>{shownName}</b>
              {roleText && <span>{roleText}</span>}
            </div>
          )}
          <button className="sb-logout" onClick={logout} title="退出登录">
            <Icon name="logout" size={16} />
            {!collapsed && <span>退出</span>}
          </button>
        </div>
      </aside>

      <main className="main">
        <div className="main-inner">
          <header className="page-head">
            <div className="ph-left">
              <div className="page-kicker">{curGroup?.name || '广告管理系统'}</div>
              <h1 className="page-title">{cur.pageTitle || cur.label}</h1>
              {cur.desc && <p className="page-desc">{cur.desc}</p>}
            </div>
            <div className="ph-right">
              {!isEditor && <span className="pill off">只读账号</span>}
            </div>
          </header>

          {!isEditor && tab !== 'releasenotes' && (
            <div className="card">
              <div className="muted">只读账号：可查阅「新版通知」与版本更新内容；创意工作台与系统设置需相应权限。</div>
            </div>
          )}

          {/* V4.77：创意工作台常驻挂载——切到其他菜单只是隐藏、不卸载组件，
              正在进行的素材生成任务（图片任务轮询 / 视频任务轮询）与已生成结果原样保留，
              回到本页即可继续查看，不会因为切页面而中断或丢失。 */}
          {isEditor && (
            <div style={{ display: tab === 'workbench' ? undefined : 'none' }}>
              <CreativeWorkbench />
            </div>
          )}
          {tab === 'workshop' && isEditor && (
            <MaterialWorkshop canManageModels={isAdmin} onOpenModels={() => go('llm')} />
          )}
          {tab === 'creativeanalysis' && isEditor && <CreativeAnalysis />}
          {tab === 'speclibrary' && isEditor && <SpecLibrary />}
          {tab === 'materialprompts' && isEditor && <MaterialPromptManage canEdit={isAdmin} />}
          {tab === 'history' && isEditor && <MaterialHistory />}
          {tab === 'llm' && isAdmin && <LLMSettings />}
          {tab === 'accounts' && isAdmin && <Accounts />}
          {tab === 'logs' && isAdmin && <Logs />}
          {tab === 'advertiserapi' && isEditor && <AdvertiserApi />}
          {tab === 'advertiserreports' && isEditor && <AdvertiserReports />}
          {tab === 'conversionsummary' && isEditor && <ConversionSummary />}
          {tab === 'imitatevideo' && isEditor && <ImitateVideo />}
          {tab === 'releasenotes' && <ReleaseNotes />}
        </div>
      </main>

      {/* V4.77：素材创作任务常驻浮窗——在当前页就能查阅任务进度，并可一键回到工作台 */}
      {isEditor && <CwTaskDock hidden={tab === 'workbench'} onOpen={() => go('workbench')} />}
    </div>
  )
}
