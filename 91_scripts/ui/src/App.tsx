import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  Archive, BookOpen, BrainCircuit, CheckCircle2, ChevronRight, CircleGauge,
  ClipboardCheck, Clock3, Database, FileSearch, History, Layers3, Loader2,
  Link2, ListTree, Menu, Network, Play, RefreshCw, RotateCcw, Search, Send, Settings2, ShieldCheck,
  Ban, ChevronLeft, Copy, FileUp, KeyRound, Plus, PlugZap, Sparkles, Trash2, UserPlus, Users, X, XCircle,
} from 'lucide-react'
import { ApiError, api, post, uploadSource } from './api'
import type { Chapter, Contributor, Dashboard, EvidenceScope, GuidanceAction, Job, OperatorAccount, OperatorIdentity, Plan, Preview, Reviewer, RuntimeCapabilities, Source, Submission, SystemConfiguration, WorkflowGuidance } from './types'

type Page = 'overview' | 'generate' | 'models' | 'entity' | 'relation' | 'evidence' | 'review' | 'submissions' | 'history' | 'system' | 'safety'
type PendingPreview = Preview & { title: string; executePath: string; payload: Record<string, unknown> }
type NavItem = { id: Page; label: string; icon: typeof CircleGauge }
type NavGroup = { label: string; items: NavItem[] }

const OVERVIEW_NAV: NavItem = { id: 'overview', label: '流程总览', icon: CircleGauge }
const NAV_GROUPS: NavGroup[] = [
  { label: '史料处理', items: [
    { id: 'submissions', label: '史料录入', icon: FileUp },
    { id: 'generate', label: '史籍拆解', icon: Sparkles },
  ] },
  { label: '知识建模', items: [
    { id: 'entity', label: '实体治理', icon: Users },
    { id: 'relation', label: '关系关联', icon: Network },
    { id: 'evidence', label: '证据索引', icon: FileSearch },
  ] },
  { label: '审核治理', items: [
    { id: 'review', label: '审核计划', icon: ClipboardCheck },
    { id: 'history', label: '历史与回滚', icon: History },
  ] },
  { label: '系统设置', items: [
    { id: 'system', label: '生产配置', icon: Settings2 },
    { id: 'models', label: '模型配置', icon: KeyRound },
    { id: 'safety', label: '安全与恢复', icon: ShieldCheck },
  ] },
]
const NAV = [OVERVIEW_NAV, ...NAV_GROUPS.flatMap(group => group.items)]

const PAGE_IDS = new Set<Page>(NAV.map(item => item.id))
function pageFromLocation(): Page {
  const rawCandidate = window.location.hash.replace(/^#/, '').split('?')[0]
  const candidate = (rawCandidate === 'element' ? 'generate' : rawCandidate) as Page
  return PAGE_IDS.has(candidate) ? candidate : 'overview'
}

function routeParams() {
  return new URLSearchParams(window.location.hash.split('?')[1] || '')
}

const STAGE_LABELS: Record<string, string> = {
  B1_chapter: '篇章', B2_segment: '段落', B3_element_draft: '要素草稿', B4_corpus_segment: '句段',
  B5_element_bind: '要素绑定', B6_entity: '实体', B7_relation: '关系', B8_evidence: '证据',
  B9_confidence: '置信评估', B10_term: '术语', B11_cross_chapter_merge: '跨篇实体归并',
  P1_package_delivery: '交付包',
}

const STATE_LABELS: Record<string, string> = {
  ready: '可处理', not_started: '未生成', planned: '已规划', dispatched: '已送审',
  reviewing: '审核中', review_completed: '审核完成', applied: '已回写', archived: '已归档',
  completed: '已完成', failed: '失败', running: '执行中', queued: '排队中', draft: '草稿',
  draft_ai: 'AI 草稿', machine_checking: '机器预检', pending_review: '待人工审核',
  approved: '已批准', rejected: '已驳回', needs_revision: '需修订', revised: '已修订',
  published: '已发布', unreviewed: '未审核', partial: '部分完成', blocked: '受阻',
  cancelled: '已取消', accepted: '已接收', pending_acceptance: '待接收', machine_check_failed: '机器检查失败',
  removed: '已移除候选', purged: '文件已彻底删除', not_applicable: '不适用',
  superseded: '已被新版本替代', imported: '已正式导入',
}

const OBJECT_LABELS: Record<string, string> = {
  source: '史料来源', source_file: '源文件', chapter: '篇章', segment: '段落', corpus_segment: '句段',
  element: '要素', entity: '实体', relation: '关系', evidence: '证据', confidence_assessment: '置信评估',
  term: '术语', external_character: '外部人物', package_manifest: '交付包', ingestion_batch: '导入批次',
}

function stateLabel(value: string) { return STATE_LABELS[value] || value || '未知' }
function formatTime(value?: string) { return value ? value.replace('T', ' ').slice(0, 19) : '-' }
const TERMINAL_STAGE_STATES = new Set(['completed', 'not_applicable', 'applied', 'archived', 'published'])
function stageFinished(state?: string) { return TERMINAL_STAGE_STATES.has(state || '') }
function normalizedTitle(value: string) { return value.replace(/\s/g, '').replace(/項/g, '项').replace(/紀/g, '纪') }

function App() {
  const [page, setPage] = useState<Page>(pageFromLocation)
  const [mobileNav, setMobileNav] = useState(false)
  const [sources, setSources] = useState<Source[]>([])
  const [chapters, setChapters] = useState<Chapter[]>([])
  const [source, setSource] = useState('')
  const [chapter, setChapter] = useState('')
  const [dashboard, setDashboard] = useState<Dashboard | null>(null)
  const [dashboardBusy, setDashboardBusy] = useState(false)
  const dashboardRequest = useRef(0)
  const [jobs, setJobs] = useState<Job[]>([])
  const [selectedJob, setSelectedJob] = useState<Job | null>(null)
  const [pending, setPending] = useState<PendingPreview | null>(null)
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState<{ kind: 'ok' | 'error'; text: string } | null>(null)
  const [authExpired, setAuthExpired] = useState(false)
  const [completionJob, setCompletionJob] = useState<Job | null>(null)
  const [capabilities, setCapabilities] = useState<RuntimeCapabilities | null>(null)
  const jobStates = useRef<Record<string, string>>({})

  useEffect(() => {
    const expire = () => {
      dashboardRequest.current += 1
      setAuthExpired(true)
      setDashboard(null)
      setJobs([])
      setSelectedJob(null)
      setPending(null)
    }
    window.addEventListener('gigahistoria:auth-expired', expire)
    return () => window.removeEventListener('gigahistoria:auth-expired', expire)
  }, [])

  useEffect(() => {
    const syncPage = () => setPage(pageFromLocation())
    window.addEventListener('hashchange', syncPage)
    return () => window.removeEventListener('hashchange', syncPage)
  }, [])

  useEffect(() => {
    const hash = `#${page}`
    const rawPage = window.location.hash.replace(/^#/, '').split('?')[0]
    if (rawPage === 'element' || pageFromLocation() !== page) {
      window.history.replaceState(null, '', `${window.location.pathname}${window.location.search}${hash}`)
    }
  }, [page])

  const refreshJobs = useCallback(async () => {
    if (authExpired) return
    try { setJobs(await api<Job[]>('/jobs')) } catch { /* surfaced by health requests */ }
  }, [authExpired])

  const refreshSources = useCallback(async () => {
    if (authExpired) return
    const rows = await api<Source[]>('/scopes/sources')
    setSources(rows)
    setSource(current => rows.some(row => row.title === current) ? current : (rows[0]?.title || ''))
  }, [authExpired])

  const refreshChapters = useCallback(async () => {
    if (!source || authExpired) {
      setChapters([])
      setChapter('')
      return
    }
    const rows = await api<Chapter[]>(`/scopes/chapters?source=${encodeURIComponent(source)}`)
    setChapters(rows)
    setChapter(current => rows.some(row => row.title === current) ? current : (rows[0]?.title || ''))
  }, [source, authExpired])

  const refreshDashboard = useCallback(async () => {
    if (authExpired) return
    const requestId = ++dashboardRequest.current
    const query = new URLSearchParams({ source, chapter }).toString()
    setDashboard(null)
    setDashboardBusy(true)
    try {
      const next = await api<Dashboard>(`/dashboard?${query}`)
      if (requestId === dashboardRequest.current) setDashboard(next)
    } finally {
      if (requestId === dashboardRequest.current) setDashboardBusy(false)
    }
  }, [source, chapter, authExpired])

  useEffect(() => {
    if (authExpired) return
    refreshSources().catch(error => setNotice({ kind: 'error', text: error.message }))
    api<RuntimeCapabilities>('/capabilities').then(setCapabilities).catch(error => setNotice({ kind: 'error', text: error.message }))
    refreshJobs()
  }, [refreshJobs, refreshSources, authExpired])

  useEffect(() => {
    refreshChapters().catch(error => setNotice({ kind: 'error', text: error.message }))
  }, [refreshChapters])

  useEffect(() => { if (source && !authExpired) refreshDashboard().catch(error => setNotice({ kind: 'error', text: error.message })) }, [source, chapter, authExpired, refreshDashboard])
  useEffect(() => {
    const completed = jobs.find(job => ['queued', 'running'].includes(jobStates.current[job.job_id]) && job.state === 'completed')
    const failed = jobs.find(job => ['queued', 'running'].includes(jobStates.current[job.job_id]) && job.state === 'failed')
    const transitioned = !!completed || !!failed
    jobStates.current = Object.fromEntries(jobs.map(job => [job.job_id, job.state]))
    if (transitioned) {
      refreshSources().catch(() => undefined)
      refreshChapters().catch(() => undefined)
      refreshDashboard().catch(() => undefined)
      if (completed) {
        setCompletionJob(completed)
        setNotice({ kind: 'ok', text: `${completed.operation} 已确认执行成功，范围和统计已自动刷新` })
      }
      if (failed) setNotice({ kind: 'error', text: `${failed.operation} 执行失败：${failed.error || '请打开作业日志查看原因'}` })
      window.dispatchEvent(new CustomEvent('gigahistoria:data-changed', {
        detail: { operation: (completed || failed)?.operation || '', state: completed ? 'completed' : 'failed' },
      }))
    }
  }, [jobs, refreshSources, refreshChapters, refreshDashboard])
  useEffect(() => {
    if (authExpired) return
    const timer = window.setInterval(() => {
      refreshJobs()
      if (selectedJob && ['queued', 'running'].includes(selectedJob.state)) {
        api<Job>(`/jobs/${selectedJob.job_id}`).then(next => {
          setSelectedJob(next)
          if (!['queued', 'running'].includes(next.state)) refreshJobs()
        }).catch(() => undefined)
      }
    }, 1800)
    return () => window.clearInterval(timer)
  }, [refreshJobs, selectedJob, authExpired])

  const requestPreview = async (title: string, previewPath: string, executePath: string, payload: Record<string, unknown>) => {
    setBusy(true)
    setNotice(null)
    try {
      const result = await post<Preview>(previewPath, payload)
      setPending({ ...result, title, executePath, payload })
    } catch (error) {
      setNotice({ kind: 'error', text: error instanceof Error ? error.message : String(error) })
    } finally { setBusy(false) }
  }

  const executePending = async () => {
    if (!pending) return
    setBusy(true)
    try {
      const result = await post<{ job_id: string }>(pending.executePath, {
        ...pending.payload,
        preview_token: pending.preview_token,
        accepted: true,
        impact_count: pending.impact_count,
      })
      setPending(null)
      setNotice({ kind: 'ok', text: `任务 ${result.job_id} 已进入本地队列` })
      await refreshJobs()
      const job = await api<Job>(`/jobs/${result.job_id}`)
      setSelectedJob(job)
    } catch (error) {
      setNotice({ kind: 'error', text: error instanceof Error ? error.message : String(error) })
    } finally { setBusy(false) }
  }

  const scope = { source, chapter }
  const followGuidance = (action?: Partial<GuidanceAction>) => {
    if (!action?.page || !PAGE_IDS.has(action.page as Page)) return
    if (action.action === 'view_job' && action.params?.job_id) {
      const job = jobs.find(row => row.job_id === action.params?.job_id)
      if (job) { setSelectedJob(job); return }
    }
    const target = action.page as Page
    const params = new URLSearchParams()
    Object.entries(action.params || {}).forEach(([key, value]) => value && params.set(key, String(value)))
    const hash = `#${target}${params.size ? `?${params.toString()}` : ''}`
    window.history.replaceState(null, '', `${window.location.pathname}${window.location.search}${hash}`)
    setPage(target)
    setMobileNav(false)
    window.dispatchEvent(new Event('gigahistoria:route'))
    if (action.params?.anchor) window.setTimeout(() => document.getElementById(action.params?.anchor || '')?.scrollIntoView({ behavior: 'smooth', block: 'center' }), 80)
  }
  const navigatePage = (target: Page) => {
    window.history.replaceState(null, '', `${window.location.pathname}${window.location.search}#${target}`)
    setPage(target)
    setMobileNav(false)
  }
  const pageProps = { scope, dashboard, capabilities, requestPreview, setNotice, refreshDashboard, followGuidance }

  if (authExpired) return <SessionExpired/>

  return <div className="app-shell">
    <aside className={mobileNav ? 'sidebar open' : 'sidebar'}>
      <div className="brand"><div className="brand-mark">G</div><div><strong>Gigahistoria</strong><span>史料工作流控制台</span></div></div>
      <nav>
        <button className={page === OVERVIEW_NAV.id ? 'nav-item active' : 'nav-item'} onClick={() => navigatePage(OVERVIEW_NAV.id)}>
          <OVERVIEW_NAV.icon size={18}/><span>{OVERVIEW_NAV.label}</span>
        </button>
        {NAV_GROUPS.map(group => <div className="nav-group" key={group.label}>
          <div className="nav-group-label">{group.label}</div>
          {group.items.map(item => <button key={item.id} className={page === item.id ? 'nav-item nav-child active' : 'nav-item nav-child'} onClick={() => navigatePage(item.id)}>
            <item.icon size={17}/><span>{item.label}</span>
          </button>)}
        </div>)}
      </nav>
      <div className="sidebar-foot"><ShieldCheck size={16}/><span>本地权威源</span><i></i></div>
    </aside>

    <main>
      <header className="topbar">
        <button className="icon-button mobile-menu" title="打开导航" onClick={() => setMobileNav(!mobileNav)}><Menu size={20}/></button>
        <div className="scope-controls">
          <label><span>史籍</span><select value={source} onChange={e => setSource(e.target.value)}>{sources.map(row => <option key={row.source_id} value={row.title}>{row.title}</option>)}</select></label>
          <ChevronRight size={16}/>
          <label><span>篇章</span><select value={chapter} onChange={e => setChapter(e.target.value)}><option value="">全部篇章</option>{chapters.map(row => <option key={row.chapter_id} value={row.title}>{row.title}</option>)}</select></label>
        </div>
        <button className="icon-button" title="刷新当前范围" onClick={() => refreshDashboard()}><RefreshCw size={18}/></button>
        <button className="jobs-button" disabled={!jobs.length} onClick={() => jobs[0] && setSelectedJob(jobs[0])}><Clock3 size={17}/><span>作业</span>{jobs.some(job => ['queued', 'running'].includes(job.state)) && <b/>}</button>
      </header>

      {notice && <div className={`notice ${notice.kind}`}><span>{notice.text}</span><button title="关闭" onClick={() => setNotice(null)}><X size={16}/></button></div>}
      {dashboard?.guidance && <WorkflowGuide guidance={dashboard.guidance} onFollow={followGuidance}/>}
      {completionJob && <CompletionReceipt
        job={completionJob}
        guidance={dashboard?.guidance}
        onClose={() => setCompletionJob(null)}
        onFollow={action => { setCompletionJob(null); followGuidance(action) }}
      />}

      <section className="workspace">
        {page === 'overview' && <Overview {...pageProps} jobs={jobs} setSelectedJob={setSelectedJob}/>} 
        {page === 'generate' && <Generation {...pageProps} mode="decompose"/>}
        {page === 'models' && <ModelLibraryPage setNotice={setNotice}/>}
        {page === 'entity' && <EntityGovernanceWorkspace {...pageProps}/>}
        {page === 'relation' && <RelationWorkspace {...pageProps}/>}
        {page === 'evidence' && <Evidence {...pageProps}/>} 
        {page === 'review' && <Reviews {...pageProps}/>} 
        {page === 'submissions' && <><Generation {...pageProps} mode="entry"/><SubmissionsPage {...pageProps} embedded/></>}
        {page === 'history' && <HistoryPage {...pageProps}/>} 
        {page === 'system' && <SystemPage {...pageProps}/>} 
        {page === 'safety' && <SafetyRecoveryPage requestPreview={requestPreview} setNotice={setNotice}/>}
      </section>
    </main>

    {pending && <ConfirmDialog preview={pending} busy={busy} onCancel={() => setPending(null)} onConfirm={executePending}/>} 
    {selectedJob && <JobDrawer job={selectedJob} onClose={() => setSelectedJob(null)} onRefresh={() => api<Job>(`/jobs/${selectedJob.job_id}`).then(setSelectedJob)}/>} 
    {busy && !pending && <div className="busy-indicator"><Loader2 className="spin" size={18}/>正在预演</div>}
    {dashboardBusy && !busy && <div className="busy-indicator"><Loader2 className="spin" size={18}/>正在加载范围</div>}
  </div>
}

function SessionExpired() {
  return <main className="session-expired"><div>
    <ShieldCheck size={32}/><span>访问已停止</span><h1>控制台会话已失效</h1>
    <p>页面已停止轮询，本地数据库没有被清空。请关闭旧标签页，重新启动控制台并打开启动命令输出的新网址。</p>
    <code>python 91_scripts/gigahistoria_ui.py --remote</code>
  </div></main>
}

type CommonProps = {
  scope: { source: string; chapter: string }
  dashboard: Dashboard | null
  capabilities: RuntimeCapabilities | null
  requestPreview: (title: string, previewPath: string, executePath: string, payload: Record<string, unknown>) => Promise<void>
  setNotice: (notice: { kind: 'ok' | 'error'; text: string } | null) => void
  refreshDashboard: () => Promise<void>
  followGuidance: (action?: Partial<GuidanceAction>) => void
}

function PageTitle({ eyebrow, title, actions }: { eyebrow: string; title: string; actions?: React.ReactNode }) {
  return <div className="page-title"><div><span>{eyebrow}</span><h1>{title}</h1></div>{actions}</div>
}

function WorkflowGuide({ guidance, onFollow }: { guidance: WorkflowGuidance; onFollow: (action?: Partial<GuidanceAction>) => void }) {
  const action = guidance.primary_action
  return <section className={`workflow-guide ${guidance.state}`} aria-live="polite">
    <div className="guide-progress"><span>{guidance.progress.completed}/{guidance.progress.total}</span><i><b style={{ width: `${guidance.progress.total ? guidance.progress.completed / guidance.progress.total * 100 : 0}%` }}/></i></div>
    <div className="guide-copy"><span>当前指引</span><strong>{guidance.title}</strong><small>{guidance.summary}</small>{guidance.blockers.length > 0 && <em>{guidance.blockers.join('；')}</em>}</div>
    {action.label && <button className="primary" onClick={() => onFollow(action)}>{action.label}<ChevronRight size={16}/></button>}
  </section>
}

function CompletionReceipt({ job, guidance, onClose, onFollow }: { job: Job; guidance?: WorkflowGuidance; onClose: () => void; onFollow: (action?: Partial<GuidanceAction>) => void }) {
  const values = Object.entries(job.result || {}).filter(([, value]) => ['string','number','boolean'].includes(typeof value)).slice(0, 5)
  return <section className="completion-receipt">
    <CheckCircle2 size={20}/><div><span>执行完成</span><strong>{job.operation}</strong><small>{values.length ? values.map(([key,value]) => `${key} ${String(value)}`).join(' · ') : '本地状态和统计已刷新'}</small></div>
    {guidance?.primary_action?.label && <button className="primary" onClick={() => onFollow(guidance.primary_action)}>{guidance.primary_action.label}<ChevronRight size={15}/></button>}
    <button className="icon-button" title="关闭结果回执" onClick={onClose}><X size={17}/></button>
  </section>
}

function Overview({ dashboard, jobs, setSelectedJob, followGuidance }: CommonProps & { jobs: Job[]; setSelectedJob: (job: Job) => void }) {
  const total = dashboard ? Object.values(dashboard.counts).reduce((sum, count) => sum + count, 0) : null
  return <>
    <PageTitle eyebrow="当前工作范围" title="流程总览"/>
    <div className="metrics">
      <Metric label="本地对象" value={total}/><Metric label="审核计划" value={dashboard ? dashboard.plans.length : null}/>
      <Metric label="证据范围" value={dashboard ? dashboard.evidence_scopes.length : null}/><Metric label="近期作业" value={jobs.length}/>
    </div>
    {dashboard?.guidance && <section className="journey-panel"><div className="section-heading"><div><h2>完整流程</h2><p>当前范围由实际数据、审核计划和阶段门共同判定</p></div><button className="secondary compact-text" disabled={!dashboard.guidance.primary_action.label} onClick={() => followGuidance(dashboard.guidance?.primary_action)}>执行推荐步骤</button></div><div className="journey-rail">{dashboard.guidance.journey.map((step, index) => <div className={`journey-step ${step.state}`} key={step.key}><i>{stageFinished(step.state) ? <CheckCircle2 size={15}/> : index + 1}</i><span><strong>{step.label}</strong><small>{stateLabel(step.state)} · {step.count.toLocaleString()} 个对象</small>{step.blocker && <em>{step.blocker}</em>}</span></div>)}</div></section>}
    <section className="section-block"><div className="section-heading"><div><h2>B1-B11 阶段执行状态</h2><p>表示生成、送审和回写进度，不代表对象已批准或发布</p></div></div>
      <div className="stage-grid">{dashboard?.stages.map(stage => <div className="stage-cell" key={stage.stage}>
        <div><b>{stage.stage.split('_')[0]}</b><span className={`status ${stage.state}`}>{stateLabel(stage.state)}</span></div>
        <strong>{STAGE_LABELS[stage.stage] || stage.object_type}</strong><small>{stage.object_count.toLocaleString()} 个对象</small>
        {stage.batch_count > 0 && <div className="progress"><i style={{ width: `${stage.batch_count ? (stage.completed_batches / stage.batch_count) * 100 : 0}%` }}/></div>}
      </div>)}</div>
    </section>
    <div className="two-columns overview-details">
      <section className="section-block"><div className="section-heading"><h2>对象分布</h2></div><div className="count-list">{Object.entries(dashboard?.counts || {}).sort((a,b) => b[1]-a[1]).map(([key,value]) => <div key={key}><span>{OBJECT_LABELS[key] || key}</span><strong>{value.toLocaleString()}</strong></div>)}</div></section>
      <section className="section-block"><div className="section-heading"><div><h2>对象审核状态</h2><p>来自对象自身的 review_status</p></div></div><div className="count-list status-counts">{Object.entries(dashboard?.review_statuses || {}).sort((a,b) => b[1]-a[1]).map(([key,value]) => <div key={key}><span className={`status ${key}`}>{stateLabel(key)}</span><strong>{value.toLocaleString()}</strong></div>)}{dashboard && !Object.keys(dashboard.review_statuses).length && <Empty text="暂无状态数据"/>}</div></section>
    </div>
    <div className="two-columns recent-jobs">
      <section className="section-block"><div className="section-heading"><h2>最近作业</h2></div><div className="plain-list">{jobs.slice(0,7).map(job => <button key={job.job_id} onClick={() => setSelectedJob(job)}><span className={`job-dot ${job.state}`}/><span><strong>{job.operation}</strong><small>{formatTime(job.created_at)}</small></span><em>{stateLabel(job.state)}</em></button>)}{!jobs.length && <Empty text="暂无作业"/>}</div></section>
    </div>
  </>
}

function Metric({ label, value }: { label: string; value: number | null }) { return <div className="metric"><span>{label}</span><strong>{value === null ? '—' : value.toLocaleString()}</strong></div> }

type ModelProfile = {
  profile_id: string
  name: string
  provider: string
  base_url: string
  model: string
  api_key_env: string
  api_key?: string
  timeout_seconds: number
  key_configured: boolean
  key_source: string
}
type ModelLibraryState = {
  profiles: ModelProfile[]
  bindings: Record<string, { model1: string; model2: string }>
}
type ModelSlot = 'model1' | 'model2'

function useWorkflowModels(workflow: 'element' | 'corpus' | 'relation', setNotice: CommonProps['setNotice']) {
  const [profiles, setProfiles] = useState<ModelProfile[]>([])
  const [binding, setBinding] = useState<Record<ModelSlot, string>>({ model1: '', model2: '' })
  const [savedBinding, setSavedBinding] = useState<Record<ModelSlot, string>>({ model1: '', model2: '' })
  const [saving, setSaving] = useState(false)
  const load = useCallback(async () => {
    const state = await api<ModelLibraryState>('/models/library')
    const selected = state.bindings[workflow] || { model1: '', model2: '' }
    setProfiles(state.profiles)
    setBinding(selected)
    setSavedBinding(selected)
  }, [workflow])
  useEffect(() => { load().catch(error => setNotice({ kind: 'error', text: String(error) })) }, [load, setNotice])
  const dirty = binding.model1 !== savedBinding.model1 || binding.model2 !== savedBinding.model2
  const ready = !dirty && (['model1', 'model2'] as ModelSlot[]).every(slot => {
    const profile = profiles.find(row => row.profile_id === binding[slot])
    return !!profile?.model && !!profile?.base_url && !!profile?.key_configured
  })
  const select = (slot: ModelSlot, profileId: string) => setBinding(current => ({ ...current, [slot]: profileId }))
  const save = async () => {
    setSaving(true)
    try {
      await api(`/models/workflows/${workflow}`, { method: 'PUT', body: JSON.stringify(binding) })
      setSavedBinding(binding)
      setNotice({ kind: 'ok', text: '工作流模型绑定已保存' })
    } catch (error) { setNotice({ kind: 'error', text: error instanceof Error ? error.message : String(error) }) }
    finally { setSaving(false) }
  }
  return { profiles, binding, dirty, ready, saving, select, save }
}

function ModelBindingPanel({ manager, roles }: { manager: ReturnType<typeof useWorkflowModels>; roles: [string, string] }) {
  const complete = !!manager.binding.model1 && !!manager.binding.model2
  return <section className="section-block">
    <div className="section-heading"><div><h2>工作流模型</h2><p>连接参数在模型库统一维护；这里仅指定本阶段两个模型的职责</p></div><button className="primary" disabled={manager.saving || !manager.dirty || !complete} onClick={manager.save}><KeyRound size={16}/>{manager.saving ? '保存中' : manager.dirty ? '保存绑定' : complete ? '绑定已保存' : '尚未绑定'}</button></div>
    <div className="model-grid">{(['model1', 'model2'] as ModelSlot[]).map((slot, index) => {
      const selected = manager.profiles.find(row => row.profile_id === manager.binding[slot])
      return <div className="model-panel" key={slot}>
        <div className="model-panel-head"><div><span>{roles[index]}</span><h3>{slot === 'model1' ? '模型1' : '模型2'}</h3></div><span className={`status ${selected?.key_configured ? 'completed' : 'blocked'}`}>{selected?.key_configured ? '连接可用' : '未就绪'}</span></div>
        <label><span>模型库条目</span><select value={manager.binding[slot]} onChange={event => manager.select(slot, event.target.value)}><option value="">请选择</option>{manager.profiles.map(profile => <option key={profile.profile_id} value={profile.profile_id}>{profile.name} · {profile.model}</option>)}</select></label>
        <div className="target-readout"><span>{selected?.provider || '未选择'}</span><strong>{selected?.base_url || '请先在模型库添加连接'}</strong></div>
      </div>
    })}</div>
  </section>
}

const NEW_PROFILE: ModelProfile = { profile_id: '', name: '', provider: 'openai', base_url: 'https://api.openai.com/v1', model: '', api_key_env: 'OPENAI_API_KEY', api_key: '', timeout_seconds: 90, key_configured: false, key_source: '' }
const PROVIDER_DEFAULTS: Record<string, { base_url: string; api_key_env: string }> = {
  openai: { base_url: 'https://api.openai.com/v1', api_key_env: 'OPENAI_API_KEY' },
  deepseek: { base_url: 'https://api.deepseek.com', api_key_env: 'DEEPSEEK_API_KEY' },
  zhipu: { base_url: 'https://open.bigmodel.cn/api/paas/v4', api_key_env: 'ZHIPU_API_KEY' },
  moonshot: { base_url: 'https://api.moonshot.cn/v1', api_key_env: 'MOONSHOT_API_KEY' },
}
const KEY_SOURCE_LABELS: Record<string, string> = {
  environment: '环境变量', windows_user: 'Windows 加密存储', session: '当前会话',
}

function ModelLibraryPage({ setNotice }: { setNotice: CommonProps['setNotice'] }) {
  const [profiles, setProfiles] = useState<ModelProfile[]>([])
  const [savedProfiles, setSavedProfiles] = useState<ModelProfile[]>([])
  const [draft, setDraft] = useState<ModelProfile>({ ...NEW_PROFILE })
  const [creating, setCreating] = useState(false)
  const [saving, setSaving] = useState(false)
  const [testing, setTesting] = useState('')
  const load = useCallback(async () => {
    const state = await api<ModelLibraryState>('/models/library')
    const loaded = state.profiles.map(row => ({ ...row, api_key: '' }))
    setProfiles(loaded)
    setSavedProfiles(loaded)
    if (!state.profiles.length) setCreating(true)
  }, [])
  useEffect(() => { load().catch(error => setNotice({ kind: 'error', text: String(error) })) }, [load, setNotice])
  const update = (profileId: string, field: keyof ModelProfile, value: string | number) => setProfiles(current => current.map(row => row.profile_id === profileId ? { ...row, [field]: value } : row))
  const updateProvider = (profile: ModelProfile, provider: string, isNew: boolean) => {
    const defaults = PROVIDER_DEFAULTS[provider]
    const knownUrls = new Set(Object.values(PROVIDER_DEFAULTS).map(row => row.base_url))
    const knownEnvs = new Set(Object.values(PROVIDER_DEFAULTS).map(row => row.api_key_env))
    const changes = {
      provider,
      base_url: defaults && (!profile.base_url || knownUrls.has(profile.base_url)) ? defaults.base_url : profile.base_url,
      api_key_env: defaults && (!profile.api_key_env || knownEnvs.has(profile.api_key_env)) ? defaults.api_key_env : profile.api_key_env,
    }
    if (isNew) setDraft(current => ({ ...current, ...changes }))
    else setProfiles(current => current.map(row => row.profile_id === profile.profile_id ? { ...row, ...changes } : row))
  }
  const isDirty = (profile: ModelProfile) => {
    const saved = savedProfiles.find(row => row.profile_id === profile.profile_id)
    if (!saved) return true
    return !!profile.api_key || (['name', 'provider', 'base_url', 'model', 'api_key_env', 'timeout_seconds'] as const).some(field => profile[field] !== saved[field])
  }
  const saveProfile = async (profile: ModelProfile) => {
    setSaving(true)
    try {
      const path = profile.profile_id ? `/models/library/${profile.profile_id}` : '/models/library'
      const method = profile.profile_id ? 'PUT' : 'POST'
      await api(path, { method, body: JSON.stringify(profile) })
      setDraft({ ...NEW_PROFILE })
      if (!profile.profile_id) setCreating(false)
      await load()
      setNotice({ kind: 'ok', text: profile.profile_id ? '模型连接已更新' : '模型连接已加入模型库' })
    } catch (error) { setNotice({ kind: 'error', text: error instanceof Error ? error.message : String(error) }) }
    finally { setSaving(false) }
  }
  const remove = async (profileId: string) => {
    try {
      await api(`/models/library/${profileId}`, { method: 'DELETE' })
      await load()
      setNotice({ kind: 'ok', text: '模型连接已删除' })
    } catch (error) { setNotice({ kind: 'error', text: error instanceof Error ? error.message : String(error) }) }
  }
  const test = async (profileId: string) => {
    setTesting(profileId)
    try { await post(`/models/library/${profileId}/test`); setNotice({ kind: 'ok', text: '模型 API 连接成功' }) }
    catch (error) { setNotice({ kind: 'error', text: error instanceof Error ? error.message : String(error) }) }
    finally { setTesting('') }
  }
  const editor = (profile: ModelProfile, isNew = false) => <div className="model-panel" key={profile.profile_id || 'new'}>
    <div className="model-panel-head"><div><span>{isNew ? '新增连接' : profile.profile_id}</span><h3>{profile.name || '未命名模型'}</h3></div>{!isNew && <span className={`status ${isDirty(profile) ? 'reviewing' : profile.key_configured ? 'completed' : 'blocked'}`}>{isDirty(profile) ? '有未保存修改' : profile.key_configured ? `密钥：${KEY_SOURCE_LABELS[profile.key_source] || '已配置'}` : '缺少密钥'}</span>}</div>
    <div className="registration-fields compact-fields">
      <label><span>显示名称</span><input value={profile.name} onChange={event => isNew ? setDraft(current => ({ ...current, name: event.target.value })) : update(profile.profile_id, 'name', event.target.value)} placeholder="例如：DeepSeek 验证模型"/></label>
      <label><span>提供方</span><select value={profile.provider} onChange={event => updateProvider(profile, event.target.value, isNew)}><option value="openai">OpenAI</option><option value="deepseek">DeepSeek</option><option value="zhipu">智谱</option><option value="moonshot">Moonshot</option><option value="other">兼容接口</option></select></label>
      <label><span>API 模型 ID</span><input value={profile.model} onChange={event => isNew ? setDraft(current => ({ ...current, model: event.target.value })) : update(profile.profile_id, 'model', event.target.value)}/></label>
      <label className="wide"><span>API 地址</span><input value={profile.base_url} onChange={event => isNew ? setDraft(current => ({ ...current, base_url: event.target.value })) : update(profile.profile_id, 'base_url', event.target.value)}/></label>
      <label><span>环境变量</span><input value={profile.api_key_env} onChange={event => isNew ? setDraft(current => ({ ...current, api_key_env: event.target.value })) : update(profile.profile_id, 'api_key_env', event.target.value)}/></label>
      <label><span>API 密钥</span><input type="password" autoComplete="new-password" value={profile.api_key || ''} onChange={event => isNew ? setDraft(current => ({ ...current, api_key: event.target.value })) : update(profile.profile_id, 'api_key', event.target.value)} placeholder={profile.key_configured ? '已加密保存；留空保持' : '由当前 Windows 用户加密保存'}/></label>
      <label><span>超时（秒）</span><input type="number" min="10" max="600" value={profile.timeout_seconds} onChange={event => isNew ? setDraft(current => ({ ...current, timeout_seconds: Number(event.target.value) })) : update(profile.profile_id, 'timeout_seconds', Number(event.target.value))}/></label>
    </div>
    <div className="button-row"><button className="primary" disabled={saving || (!isNew && !isDirty(profile)) || !profile.name || !profile.model || !profile.base_url} onClick={() => saveProfile(profile)}><KeyRound size={16}/>{saving ? '保存中' : isNew ? '保存' : isDirty(profile) ? '保存修改' : '已保存'}</button>{isNew && profiles.length > 0 && <button className="secondary" onClick={() => { setDraft({ ...NEW_PROFILE }); setCreating(false) }}><X size={16}/>取消</button>}{!isNew && <><button className="secondary" disabled={isDirty(profile) || !profile.key_configured || testing === profile.profile_id} title={isDirty(profile) ? '请先保存当前修改' : '测试已保存的连接'} onClick={() => test(profile.profile_id)}><PlugZap size={16}/>{testing === profile.profile_id ? '测试中' : isDirty(profile) ? '请先保存' : '测试'}</button><button className="danger" onClick={() => remove(profile.profile_id)}><Trash2 size={16}/>删除</button></>}</div>
  </div>
  return <><PageTitle eyebrow="系统设置" title="模型配置" actions={<button className="primary" disabled={creating} onClick={() => { setDraft({ ...NEW_PROFILE }); setCreating(true) }}><Plus size={16}/>新增模型</button>}/><section className="section-block"><div className="section-heading"><div><h2>模型库</h2><p>{profiles.length} 个连接；每个连接独立保存，可被多个工作流重复选用</p></div></div><div className="model-grid">{creating && editor(draft, true)}{profiles.map(profile => editor(profile))}</div>{!creating && !profiles.length && <Empty text="尚未添加模型连接"/>}</section></>
}

type ImportCandidate = {
  candidate_id: string
  title: string
  raw_path: string
  raw_hash: string
  size_bytes: number
  modified_at: string
  status: 'new' | 'changed' | 'imported' | 'profile_missing' | 'superseded'
  asset_id: string
  source_work_id: string
  source_version_id: string
  quality: Record<string, any>
  eligible: boolean
  profile_known: boolean
  profile: Record<string, any>
  missing_profile_fields: string[]
  imported_batch_id: string
  source_exists: boolean
  include_in_base: boolean
}
type ImportBatch = {
  batch_id: string
  batch_name: string
  source_scope: string
  description: string
  status: string
  imported_at: string
  source_count: number
  sources: Array<{ title: string; source_id: string; raw_path: string; raw_hash: string; include_in_base: boolean }>
}
const IMPORT_STATUS: Record<ImportCandidate['status'], string> = {
  new: '待导入', changed: '新版本待导入', imported: '已导入', profile_missing: '缺少史籍配置', superseded: '已被新版本替代',
}
type UploadAttempt = {
  name: string
  status: 'queued' | 'uploading' | 'completed' | 'failed' | 'skipped'
  message: string
}
function formatBytes(value: number) {
  if (value >= 1024 * 1024) return `${(value / 1024 / 1024).toFixed(1)} MB`
  if (value >= 1024) return `${(value / 1024).toFixed(1)} KB`
  return `${value} B`
}

function Generation({ scope, dashboard, requestPreview, setNotice, mode = 'decompose' }: CommonProps & { mode?: 'entry' | 'decompose' }) {
  const [limit, setLimit] = useState('')
  const [candidates, setCandidates] = useState<ImportCandidate[]>([])
  const [batches, setBatches] = useState<ImportBatch[]>([])
  const [uploads, setUploads] = useState<Submission[]>([])
  const [uploadFiles, setUploadFiles] = useState<File[]>([])
  const [uploadBusy, setUploadBusy] = useState(false)
  const [uploadAttempts, setUploadAttempts] = useState<UploadAttempt[]>([])
  const [uploadFilter, setUploadFilter] = useState('all')
  const [uploadSearch, setUploadSearch] = useState('')
  const [operatorName, setOperatorName] = useState('local_admin')
  const [submissionStats, setSubmissionStats] = useState({ records: 0, bytes: 0 })
  const uploadInput = useRef<HTMLInputElement | null>(null)
  const [advanceAfterAcceptance, setAdvanceAfterAcceptance] = useState('')
  const [selectedUpload, setSelectedUpload] = useState<Submission | null>(null)
  const [uploadDraft, setUploadDraft] = useState<Record<string, string | boolean>>({})
  const [batchName, setBatchName] = useState('')
  const [description, setDescription] = useState('')
  const [importSources, setImportSources] = useState<Set<string>>(new Set())
  const [includedSources, setIncludedSources] = useState<Set<string>>(new Set())
  const [selectedBatchId, setSelectedBatchId] = useState('')
  const [traceabilitySources, setTraceabilitySources] = useState<Set<string>>(new Set())
  const [targetChapter, setTargetChapter] = useState('')
  const [editingProfile, setEditingProfile] = useState('')
  const [profileDraft, setProfileDraft] = useState<Record<string, string>>({})
  const corpusModels = useWorkflowModels('corpus', setNotice)
  const [elementRuns, setElementRuns] = useState<ElementRun[]>([])
  const loadImportState = useCallback(async () => {
    const [candidateRows, batchRows, submissionRows, operator] = await Promise.all([
      api<ImportCandidate[]>('/scopes/raw-sources'),
      api<ImportBatch[]>('/ingestion-batches'),
      api<Submission[]>('/submissions'),
      api<{ name: string }>('/operator'),
    ])
    setOperatorName(operator.name)
    setSubmissionStats({ records: submissionRows.length, bytes: submissionRows.reduce((sum, row) => sum + row.file_size, 0) })
    setCandidates(candidateRows)
    setBatches(batchRows)
    const localUploads = submissionRows.filter(row =>
      row.contributor_id === 'LOCAL_ADMIN'
      && ['pending_acceptance', 'machine_check_failed', 'accepted'].includes(row.status),
    )
    setUploads(localUploads)
    setSelectedUpload(current => current ? localUploads.find(row => row.submission_id === current.submission_id) || null : null)
    setImportSources(current => new Set([...current].filter(candidateId => candidateRows.some(row => row.candidate_id === candidateId && row.eligible))))
    setIncludedSources(current => new Set([...current].filter(title => candidateRows.some(row => row.title === title && row.eligible))))
    setSelectedBatchId(current => batchRows.some(row => row.batch_id === current) ? current : '')
  }, [])
  useEffect(() => {
    loadImportState().catch(error => setNotice({ kind: 'error', text: String(error) }))
  }, [loadImportState, setNotice, dashboard?.generation_status?.batch_count])
  useEffect(() => {
    if (mode !== 'decompose') return
    api<ElementRun[]>('/element/runs')
      .then(setElementRuns)
      .catch(error => setNotice({ kind: 'error', text: String(error) }))
  }, [mode, setNotice, dashboard?.counts.element])
  useEffect(() => {
    const refresh = () => loadImportState().catch(() => undefined)
    window.addEventListener('gigahistoria:data-changed', refresh)
    return () => window.removeEventListener('gigahistoria:data-changed', refresh)
  }, [loadImportState])
  useEffect(() => {
    if (!uploads.some(row => row.status === 'pending_acceptance')) return
    const timer = window.setInterval(() => loadImportState().catch(() => undefined), 1800)
    return () => window.clearInterval(timer)
  }, [uploads, loadImportState])
  useEffect(() => { setTraceabilitySources(new Set()) }, [selectedBatchId])
  const selectedImportCandidates = candidates.filter(row => row.eligible && importSources.has(row.candidate_id))
  const selectedImportSources = [...new Set(selectedImportCandidates.map(row => row.title))]
  const selectedBatch = batches.find(row => row.batch_id === selectedBatchId)
  const batchSourceTitles = selectedBatch?.sources.map(row => row.title) || []
  const sourceScope = selectedImportSources.join('、')
  const bootstrapBlocker = !selectedImportSources.length
    ? '请先勾选至少一部可导入史籍'
    : !batchName.trim()
      ? '请填写批次名称'
      : !description.trim()
        ? '请填写批次说明'
        : ''
  const payload = { ...scope, limit: limit ? Number(limit) : null }
  const bootstrapPayload = {
    ...payload,
    batch_name: batchName.trim(),
    source_scope: sourceScope,
    description: description.trim(),
    selected_sources: selectedImportSources,
    selected_candidate_ids: selectedImportCandidates.map(row => row.candidate_id),
    include_in_base_sources: selectedImportSources.filter(source => includedSources.has(source)),
  }
  const previewBootstrap = () => {
    if (!batchName.trim() || !selectedImportSources.length || !description.trim()) {
      setNotice({ kind: 'error', text: '批次名称、至少一部导入史料和批次说明均不能为空' })
      return
    }
    requestPreview('登记原始来源', '/generation/bootstrap/preview', '/generation/bootstrap/execute', bootstrapPayload)
  }
  const editUpload = useCallback((row: Submission) => {
    setSelectedUpload(row)
    setUploadDraft({
      title: String(row.metadata.title || ''),
      author: String(row.metadata.author || '待定'),
      dynasty_or_period: String(row.metadata.dynasty_or_period || '待定'),
      edition: String(row.metadata.edition || '待定'),
      chapter_scope: String(row.metadata.chapter_scope || '全书'),
      source_note: String(row.metadata.source_note || ''),
      source_classification: String(row.metadata.source_classification || 'U_待分类'),
      license_type: String(row.metadata.license_type || 'unknown'),
    })
  }, [])
  useEffect(() => {
    if (!advanceAfterAcceptance) return
    const completed = uploads.find(row => row.submission_id === advanceAfterAcceptance)
    if (!completed || completed.status === 'pending_acceptance') return
    if (completed.status === 'accepted') {
      const currentIndex = uploads.findIndex(row => row.submission_id === completed.submission_id)
      const ordered = [
        ...uploads.slice(currentIndex + 1),
        ...uploads.slice(0, Math.max(currentIndex, 0)),
      ]
      const next = ordered.find(row => row.status === 'pending_acceptance')
      if (next) {
        editUpload(next)
        setNotice({ kind: 'ok', text: `${completed.metadata.title} 已加入导入候选，已自动打开下一条：${next.metadata.title}` })
      } else {
        editUpload(completed)
        setNotice({ kind: 'ok', text: `${completed.metadata.title} 已加入导入候选；本轮待确认材料已全部处理完成` })
      }
      setAdvanceAfterAcceptance('')
    }
  }, [advanceAfterAcceptance, editUpload, setNotice, uploads])
  const uploadMaterials = async () => {
    if (!uploadFiles.length) return
    const selectedFiles = [...uploadFiles]
    const uploadSessionId = `US_${new Date().toISOString().replace(/\D/g, '').slice(0, 14)}_${Math.random().toString(16).slice(2, 8).toUpperCase()}`
    const results: UploadAttempt[] = selectedFiles.map(file => ({
      name: file.name,
      status: 'queued',
      message: '等待上传',
    }))
    const publishResults = () => setUploadAttempts(results.map(row => ({ ...row })))
    publishResults()
    setUploadBusy(true)
    setNotice(null)
    let completed = 0
    let failed = 0
    let skipped = 0
    let connectionLost = false
    let firstUploaded: Submission | null = null
    try {
      for (let index = 0; index < selectedFiles.length; index += 1) {
        const file = selectedFiles[index]
        results[index] = { name: file.name, status: 'uploading', message: '正在隔离、检查并解析正文' }
        publishResults()
        const form = new FormData()
        form.append('file', file)
        form.append('upload_session_id', uploadSessionId)
        try {
          const uploaded = await uploadSource<Submission>(form)
          if (!firstUploaded) firstUploaded = uploaded
          completed += 1
          results[index] = { name: file.name, status: 'completed', message: '解析完成，等待核对元数据' }
        } catch (error) {
          const message = error instanceof Error ? error.message : String(error)
          if (error instanceof ApiError && error.status === 0) {
            failed += 1
            connectionLost = true
            results[index] = { name: file.name, status: 'failed', message }
            for (let rest = index + 1; rest < selectedFiles.length; rest += 1) {
              skipped += 1
              results[rest] = {
                name: selectedFiles[rest].name,
                status: 'skipped',
                message: '后台连接已中断，本文件尚未上传',
              }
            }
            publishResults()
            break
          }
          if (message.includes('文件内容已提交')) {
            skipped += 1
            results[index] = { name: file.name, status: 'skipped', message }
          } else {
            failed += 1
            results[index] = { name: file.name, status: 'failed', message }
          }
        }
        publishResults()
      }
    } finally {
      setUploadFiles([])
      if (uploadInput.current) uploadInput.current.value = ''
      await loadImportState().catch(() => undefined)
      if (firstUploaded) editUpload(firstUploaded)
      setUploadBusy(false)
    }
    const summary = `成功 ${completed} 个，失败 ${failed} 个，跳过 ${skipped} 个`
    setNotice({
      kind: failed || connectionLost ? 'error' : 'ok',
      text: connectionLost ? `${summary}。后台服务已断开，请重启后重试“尚未上传”的文件。` : `${summary}。请逐条核对解析结果。`,
    })
  }
  const confirmUpload = async () => {
    if (!selectedUpload) return
    try {
      const updated = await api<Submission>(`/source-uploads/${selectedUpload.submission_id}/metadata`, {
        method: 'PUT', body: JSON.stringify(uploadDraft),
      })
      setSelectedUpload(updated)
      setAdvanceAfterAcceptance(selectedUpload.submission_id)
      await requestPreview(
        '确认解析并登记原始语料',
        `/submissions/${selectedUpload.submission_id}/accept-preview`,
        `/submissions/${selectedUpload.submission_id}/accept`,
        { reviewer: operatorName, decision_note: '可视化平台上传并人工确认解析结果' },
      )
    } catch (error) {
      setNotice({ kind: 'error', text: error instanceof Error ? error.message : String(error) })
    }
  }
  const removeUpload = (row: Submission) => requestPreview(
    '移除未正式导入的史料候选',
    `/submissions/${row.submission_id}/remove-preview`,
    `/submissions/${row.submission_id}/remove`,
    { reviewer: operatorName, decision_note: '由史籍拆解页面移除候选' },
  )
  const editProfile = (row: ImportCandidate) => {
    const profile = row.profile || {}
    setEditingProfile(row.title)
    setProfileDraft({
      author: String(profile.author || ''), period: String(profile.period || ''),
      classification: String(profile.classification || 'U_待分类'), genre: String(profile.genre || 'other'),
      responsibility: String(profile.responsibility || 'zhuan'), edition: String(profile.edition || '待定'),
      bibliographic_note: String(profile.bibliographic_note || ''),
    })
  }
  const saveProfile = async () => {
    try {
      await api(`/source-profiles/${encodeURIComponent(editingProfile)}`, {
        method: 'PUT', body: JSON.stringify(profileDraft),
      })
      setNotice({ kind: 'ok', text: `${editingProfile} 的书目配置已保存，现在可以选择导入` })
      setEditingProfile('')
      await loadImportState()
    } catch (error) { setNotice({ kind: 'error', text: error instanceof Error ? error.message : String(error) }) }
  }
  const toggleImport = (candidateId: string, source: string) => {
    setImportSources(current => {
      const next = new Set(current)
      if (next.has(candidateId)) {
        next.delete(candidateId)
        if (!candidates.some(row => row.candidate_id !== candidateId && next.has(row.candidate_id) && row.title === source)) {
          setIncludedSources(values => { const updated = new Set(values); updated.delete(source); return updated })
        }
      } else {
        next.add(candidateId)
      }
      return next
    })
  }
  const toggleIncluded = (source: string) => setIncludedSources(current => {
    const next = new Set(current)
    next.has(source) ? next.delete(source) : next.add(source)
    return next
  })
  const toggleTraceability = (source: string) => setTraceabilitySources(current => {
    const next = new Set(current)
    next.has(source) ? next.delete(source) : next.add(source)
    return next
  })
  const previewTraceability = () => {
    if (!selectedBatchId || !targetChapter.trim() || !traceabilitySources.size) {
      setNotice({ kind: 'error', text: '请选择已完成导入批次、目标篇章和批次内至少一部史籍' })
      return
    }
    requestPreview('生成基础可追溯层', '/generation/traceability/preview', '/generation/traceability/execute', {
      ...payload,
      ingestion_batch_id: selectedBatchId,
      target_chapter: targetChapter.trim(),
      traceability_sources: batchSourceTitles.filter(source => traceabilitySources.has(source)),
    })
  }
  const registration = dashboard?.generation_status
  const pendingUploadCount = uploads.filter(row => row.status === 'pending_acceptance').length
  const visibleUploads = uploads.filter(row => {
    const statusMatches = uploadFilter === 'all' || row.status === uploadFilter
    const key = uploadSearch.trim().toLowerCase()
    const textMatches = !key || [row.original_name, row.submission_id, row.upload_session_id, String(row.metadata.title || '')]
      .some(value => value.toLowerCase().includes(key))
    return statusMatches && textMatches
  })
  const selectedUploadIndex = selectedUpload
    ? visibleUploads.findIndex(row => row.submission_id === selectedUpload.submission_id)
    : -1
  const uploadSessionCount = new Set(uploads.map(row => row.upload_session_id).filter(Boolean)).size
  const activeUploadBytes = uploads.reduce((sum, row) => sum + row.file_size, 0)
  const exportUploadAttempts = () => {
    const content = JSON.stringify({ exported_at: new Date().toISOString(), operator: operatorName, results: uploadAttempts }, null, 2)
    const url = URL.createObjectURL(new Blob([content], { type: 'application/json;charset=utf-8' }))
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = `upload-results-${new Date().toISOString().slice(0, 10)}.json`
    anchor.click()
    URL.revokeObjectURL(url)
  }
  const selectedCandidate = selectedUpload
    ? candidates.find(row => row.candidate_id === selectedUpload.submission_id)
    : undefined
  const moveUpload = (offset: number) => {
    if (!visibleUploads.length || selectedUploadIndex < 0) return
    const nextIndex = (selectedUploadIndex + offset + visibleUploads.length) % visibleUploads.length
    editUpload(visibleUploads[nextIndex])
  }
  const latestBatch = registration?.latest_batch || {}
  const readiness = dashboard?.readiness?.stages || []
  const stageDone = (stage: string) => stageFinished(readiness.find(row => row.stage === stage)?.state)
  const traceabilityComplete = traceabilitySources.has(scope.source)
    && normalizedTitle(targetChapter) === normalizedTitle(scope.chapter)
    && stageDone('B1_chapter')
    && stageDone('B2_segment')
  const traceabilityBlocker = !selectedBatchId
    ? '请先选择一个已完成的导入批次'
    : selectedBatch?.status !== 'completed'
      ? '当前导入批次尚未完成或已经作废'
      : !targetChapter.trim()
        ? '请填写需要拆解的目标篇章'
        : !traceabilitySources.size
          ? '请勾选至少一部参与拆解的史籍'
          : ''
  const corpusCount = dashboard?.counts.corpus_segment || 0
  const elementCount = dashboard?.counts.element || 0
  const elementReviewed = stageDone('B3_element_draft')
  const elementGenerated = elementCount > 0
  const unboundElementCount = dashboard?.counts.element_unbound || 0
  const corpusGenerated = !!registration?.corpus_split?.current
  const corpusReviewed = stageDone('B4_corpus_segment')
  const legacyCorpus = corpusCount > 0 && !corpusGenerated && !corpusReviewed
  const bindingComplete = elementCount > 0 && unboundElementCount === 0
  return <>
    <PageTitle eyebrow={mode === 'entry' ? '统一入口与候选管理' : '批次导入与拆解'} title={mode === 'entry' ? '史料录入' : '史籍拆解'}/>
    {mode === 'decompose' && <div className="form-band"><label><span>处理上限</span><input type="number" min="1" placeholder="不限" value={limit} onChange={e => setLimit(e.target.value)}/></label><div className="scope-readout"><BookOpen size={17}/><span>{scope.source || '未选择'} / {scope.chapter || '全部篇章'}</span></div></div>}
    {mode === 'entry' && <section className="registration-panel source-upload-panel">
      <div className="section-heading"><div><h2>管理员直接录入</h2><p>管理员上传并核对解析结果；上传前不预设史籍名称，人工确认后才进入导入候选</p></div><button className="icon-button" title="刷新上传状态" onClick={() => loadImportState()}><RefreshCw size={17}/></button></div>
      <div className="source-upload-band">
        <label className="file-picker"><FileUp size={19}/><span>{uploadFiles.length ? `已选择 ${uploadFiles.length} 个文件` : '选择 TXT、Markdown、PDF 或 DOCX'}</span><input ref={uploadInput} type="file" multiple accept=".txt,.md,.pdf,.docx" onChange={event => { const files = Array.from(event.target.files || []); setUploadFiles(files); setUploadAttempts(files.map(file => ({ name: file.name, status: 'queued', message: '等待上传' }))) }}/></label>
        <button className="primary" disabled={!uploadFiles.length || uploadBusy} onClick={uploadMaterials}>{uploadBusy ? <Loader2 className="spin" size={16}/> : <FileUp size={16}/>} {uploadBusy ? '正在解析' : '上传并解析'}</button>
      </div>
      {!!uploadAttempts.length && <><div className="upload-attempts" aria-live="polite">{uploadAttempts.map((row, index) => <div key={`${row.name}-${index}`} className={row.status}><span>{row.status === 'uploading' ? <Loader2 className="spin" size={15}/> : row.status === 'completed' ? <CheckCircle2 size={15}/> : row.status === 'failed' ? <XCircle size={15}/> : row.status === 'skipped' ? <Ban size={15}/> : <Clock3 size={15}/>}<strong>{row.name}</strong></span><small>{row.message}</small></div>)}</div><div className="button-row"><button className="secondary" disabled={uploadBusy} onClick={exportUploadAttempts}><FileSearch size={15}/>导出本轮结果</button></div></>}
      <div className="submission-filter-band"><input value={uploadSearch} onChange={event => setUploadSearch(event.target.value)} placeholder="搜索书名、文件名、提交或会话 ID"/><select value={uploadFilter} onChange={event => setUploadFilter(event.target.value)}><option value="all">全部处理中记录</option><option value="pending_acceptance">待确认</option><option value="accepted">已进入候选</option><option value="machine_check_failed">解析失败</option></select><span>{uploadSessionCount} 个会话 · 当前 {formatBytes(activeUploadBytes)} · 隔离区记录 {submissionStats.records} 条/{formatBytes(submissionStats.bytes)}</span></div>
      <div className="parsed-upload-layout">
        <div className="plain-list parsed-upload-list">{visibleUploads.map(row => <button key={row.submission_id} className={selectedUpload?.submission_id === row.submission_id ? 'selected' : ''} onClick={() => editUpload(row)}><span><strong>{String(row.metadata.title || '待识别')}</strong><small>{row.original_name} · {Number(row.checks.extraction?.characters || 0).toLocaleString()} 字 · {row.upload_session_id || '旧记录'}</small></span><em>{row.status === 'accepted' ? '已进入候选' : row.status === 'machine_check_failed' ? '解析失败' : '待确认'}</em></button>)}{!visibleUploads.length && <Empty text={uploads.length ? '当前筛选条件下没有记录' : '尚未上传材料；下方导入候选保持为空'}/>}</div>
        {selectedUpload && <div className="editor-panel upload-review"><div className="panel-head"><div><span>解析结果</span><h2>{selectedUpload.original_name}</h2></div><span className={`status ${selectedUpload.status}`}>{selectedUpload.status === 'accepted' ? '已确认' : selectedUpload.status === 'machine_check_failed' ? '解析失败' : '待确认'}</span></div>
          <div className="upload-review-nav"><button className="icon-button" title="上一条" disabled={visibleUploads.length < 2 || selectedUploadIndex < 0} onClick={() => moveUpload(-1)}><ChevronLeft size={16}/></button><span><strong>{selectedUploadIndex < 0 ? 0 : selectedUploadIndex + 1} / {visibleUploads.length}</strong><small>剩余待确认 {pendingUploadCount} 条；确认成功后自动打开下一条</small></span><button className="icon-button" title="下一条" disabled={visibleUploads.length < 2 || selectedUploadIndex < 0} onClick={() => moveUpload(1)}><ChevronRight size={16}/></button></div>
          <div className="parse-evidence"><span>识别依据：{String(selectedUpload.metadata.title_detection_method || '待检查')}</span><span>置信度：{Math.round(Number(selectedUpload.metadata.title_confidence || 0) * 100)}%</span></div>
          <div className="registration-fields compact-fields">
            <label><span>解析史籍名称</span><input disabled={selectedUpload.status !== 'pending_acceptance'} value={String(uploadDraft.title || '')} onChange={event => setUploadDraft(current => ({ ...current, title: event.target.value }))}/></label>
            <label><span>作者</span><input disabled={selectedUpload.status !== 'pending_acceptance'} value={String(uploadDraft.author || '')} onChange={event => setUploadDraft(current => ({ ...current, author: event.target.value }))}/></label>
            <label><span>时代</span><input disabled={selectedUpload.status !== 'pending_acceptance'} value={String(uploadDraft.dynasty_or_period || '')} onChange={event => setUploadDraft(current => ({ ...current, dynasty_or_period: event.target.value }))}/></label>
            <label><span>版本</span><input disabled={selectedUpload.status !== 'pending_acceptance'} value={String(uploadDraft.edition || '')} onChange={event => setUploadDraft(current => ({ ...current, edition: event.target.value }))}/></label>
            <label><span>篇章范围</span><input disabled={selectedUpload.status !== 'pending_acceptance'} value={String(uploadDraft.chapter_scope || '')} onChange={event => setUploadDraft(current => ({ ...current, chapter_scope: event.target.value }))}/></label>
            <label><span>史料分类</span><select disabled={selectedUpload.status !== 'pending_acceptance'} value={String(uploadDraft.source_classification || '')} onChange={event => setUploadDraft(current => ({ ...current, source_classification: event.target.value }))}><option value="U_待分类">待分类（不可正式导入）</option><option value="A_正史">A 正史</option><option value="B_权威注疏考据">B 权威注疏考据</option><option value="C_通鉴史论">C 通鉴史论</option><option value="D_文学演绎">D 文学演绎</option></select></label>
            <label><span>许可类型</span><select disabled={selectedUpload.status !== 'pending_acceptance'} value={String(uploadDraft.license_type || 'unknown')} onChange={event => setUploadDraft(current => ({ ...current, license_type: event.target.value }))}><option value="unknown">待核定</option><option value="public_domain">公版</option><option value="CC0">CC0</option><option value="CC-BY">CC BY</option><option value="restricted">受限使用</option></select></label>
            <label className="wide"><span>书目说明</span><input disabled={selectedUpload.status !== 'pending_acceptance'} value={String(uploadDraft.source_note || '')} onChange={event => setUploadDraft(current => ({ ...current, source_note: event.target.value }))}/></label>
          </div>
          {!!selectedUpload.checks.extraction?.quality?.warnings?.length && <div className="gate-warning"><ShieldCheck size={17}/><span><strong>解析质量需要人工核对</strong><small>{selectedUpload.checks.extraction.quality.warnings.join('；')}</small></span></div>}
          <button className="primary full" disabled={selectedUpload.status !== 'pending_acceptance' || !String(uploadDraft.title || '').trim()} onClick={confirmUpload}><CheckCircle2 size={16}/>预演确认并加入导入候选</button>
          {selectedUpload.status === 'accepted' && selectedCandidate?.status !== 'imported' && <button className="danger full" onClick={() => removeUpload(selectedUpload)}><Trash2 size={16}/>预演移除候选</button>}
          {selectedUpload.status === 'accepted' && selectedCandidate?.status === 'imported' && <div className="gate-warning"><ShieldCheck size={17}/><span><strong>该版本已进入正式导入批次</strong><small>为避免 Source 和下游对象失去来源，操作台禁止在这里硬删除。</small></span></div>}
        </div>}
      </div>
    </section>}
    {mode === 'decompose' && <>
    <section className="registration-panel" id="ingestion">
      <div className="section-heading"><div><h2>批次导入</h2><p>只显示已经上传、解析并人工确认的材料；系统不会自动选择</p></div></div>
      <div className="registration-fields">
        <label><span>批次名称</span><input value={batchName} onChange={e => setBatchName(e.target.value)} placeholder="例如：目标史料第一批"/></label>
        <label><span>导入范围摘要</span><input value={sourceScope} readOnly placeholder="请在下方选择史料"/></label>
        <label className="wide"><span>批次说明</span><textarea rows={2} value={description} onChange={e => setDescription(e.target.value)} placeholder="说明本批材料来源、用途或版本情况"/></label>
      </div>
      <div className="import-candidate-list">{candidates.map(row => <div key={row.candidate_id} className={`candidate-block ${!row.eligible ? 'unavailable' : ''}`}>
        <div className="candidate-row">
          <label className="candidate-select"><input type="checkbox" disabled={!row.eligible} checked={importSources.has(row.candidate_id)} onChange={() => toggleImport(row.candidate_id, row.title)}/><span><strong>{row.title}</strong><small>{row.candidate_id} · 版本 {row.source_version_id || '旧记录'} · {formatBytes(row.size_bytes)} · SHA {row.raw_hash.slice(0, 12)}</small></span></label>
          <span className={`status ${row.status === 'imported' ? 'completed' : row.status === 'profile_missing' ? 'blocked' : 'ready'}`}>{IMPORT_STATUS[row.status]}</span>
          {row.status === 'profile_missing' ? <button className="secondary compact" onClick={() => editProfile(row)}><Settings2 size={14}/>配置书目</button> : <label className="base-choice"><input type="checkbox" disabled={!importSources.has(row.candidate_id) || row.source_exists} checked={row.source_exists ? row.include_in_base : includedSources.has(row.title)} onChange={() => toggleIncluded(row.title)}/><span>{row.source_exists ? row.include_in_base ? '已标记为核心基础史籍' : '未标记，现有 Source 状态已固定' : '标记为核心基础史籍'}</span></label>}
        </div>
        {editingProfile === row.title && <div className="profile-editor">
          <label><span>作者</span><input value={profileDraft.author || ''} onChange={e => setProfileDraft(current => ({ ...current, author: e.target.value }))}/></label>
          <label><span>时代</span><input value={profileDraft.period || ''} onChange={e => setProfileDraft(current => ({ ...current, period: e.target.value }))}/></label>
          <label><span>史料分类</span><select value={profileDraft.classification || ''} onChange={e => setProfileDraft(current => ({ ...current, classification: e.target.value }))}><option value="U_待分类">请选择正式分类</option><option value="A_正史">A 正史</option><option value="B_权威注疏考据">B 权威注疏考据</option><option value="C_通鉴史论">C 通鉴史论</option><option value="D_文学演绎">D 文学演绎</option></select></label>
          <label><span>体例</span><select value={profileDraft.genre || ''} onChange={e => setProfileDraft(current => ({ ...current, genre: e.target.value }))}><option value="jizhuanti">纪传体</option><option value="biannian">编年体</option><option value="other">其他</option></select></label>
          <label><span>责任类型</span><select value={profileDraft.responsibility || ''} onChange={e => setProfileDraft(current => ({ ...current, responsibility: e.target.value }))}><option value="zhuan">撰</option><option value="zhu">注</option><option value="shu">疏</option><option value="bian">编</option><option value="ji">辑</option></select></label>
          <label><span>版本</span><input value={profileDraft.edition || ''} onChange={e => setProfileDraft(current => ({ ...current, edition: e.target.value }))}/></label>
          <label className="wide"><span>书目说明</span><input value={profileDraft.bibliographic_note || ''} onChange={e => setProfileDraft(current => ({ ...current, bibliographic_note: e.target.value }))}/></label>
          <div className="button-row"><button className="primary" disabled={!profileDraft.author?.trim() || !profileDraft.period?.trim() || profileDraft.classification === 'U_待分类'} onClick={saveProfile}><CheckCircle2 size={15}/>保存配置</button><button className="secondary" onClick={() => setEditingProfile('')}><X size={15}/>取消</button></div>
        </div>}
      </div>)}{!candidates.length && <Empty text="尚无已确认的上传材料"/>}</div>
      <div className="operation-list">
        <Operation id="confirm-ingestion" icon={Database} title="确认导入批次" meta={bootstrapBlocker || '创建不可变 IngestionBatch；新建或复用 Source'} count={selectedImportSources.length ? `${selectedImportSources.length} 部待导入` : '尚未选择'} action="预演导入" disabled={!!bootstrapBlocker} onClick={previewBootstrap}/>
      </div>
      {registration && <div className={`registration-status ${registration.batch_count ? 'completed' : ''}`}><CheckCircle2 size={19}/><span><strong>{registration.batch_count ? `已确认 ${registration.batch_count} 个导入批次` : '尚未确认导入批次'}</strong><small>{registration.batch_count ? `${latestBatch.batch_name} · ${latestBatch.batch_id} · ${registration.source_count} 部来源 · ${formatTime(latestBatch.imported_at)}` : '完成预演并确认执行后，此处显示批次 ID、来源数量和完成时间'}</small></span></div>}
    </section>
    <section className="registration-panel" id="traceability">
      <div className="section-heading"><div><h2>批次拆解</h2><p>先锁定一个已完成导入批次，再选择其中的史籍与目标篇章</p></div></div>
      <div className="registration-fields">
        <label><span>当前拆解批次</span><select value={selectedBatchId} onChange={e => setSelectedBatchId(e.target.value)}><option value="">请选择批次</option>{batches.map(row => <option key={row.batch_id} value={row.batch_id}>{row.batch_name} · {row.source_count} 部</option>)}</select></label>
        <label><span>目标篇章</span><input value={targetChapter} onChange={e => setTargetChapter(e.target.value)} placeholder="例如：项羽本纪（需与原文篇名一致）"/><small>用于限定本次只生成该篇章的 Chapter 和 Segment，不会拆解整部史籍。</small></label>
      </div>
      {selectedBatch && <div className="batch-readout"><strong>{selectedBatch.batch_id}</strong><span>{selectedBatch.source_scope}</span><small>{formatTime(selectedBatch.imported_at)} · {selectedBatch.description || '无批次说明'} · {stateLabel(selectedBatch.status)}</small>{selectedBatch.status === 'completed' && <button className="danger" onClick={() => requestPreview('作废未产生下游对象的导入批次', '/generation/batch-cancel/preview', '/generation/batch-cancel/execute', { ...payload, ingestion_batch_id: selectedBatch.batch_id })}><Ban size={15}/>预演作废</button>}</div>}
      <div className="include-sources"><span>参与拆分</span><div>{selectedBatch?.status === 'completed' && batchSourceTitles.map(source => <label key={source}><input type="checkbox" checked={traceabilitySources.has(source)} onChange={() => toggleTraceability(source)}/><span>{source}</span></label>)}{!selectedBatch && <small>选择批次后显示可拆解史籍</small>}{selectedBatch?.status === 'cancelled' && <small>该批次已经作废，不能继续拆解</small>}</div></div>
      <div className="operation-list">
        <Operation id="generate-traceability" icon={Layers3} title="生成基础可追溯层" meta={traceabilityBlocker || '仅处理当前批次所选史籍，生成 SourceFile、Chapter、Segment'} count={sumTypes(dashboard, ['source_file','chapter','segment'])} action={traceabilityComplete ? '已完成' : '预演拆解'} disabled={!!traceabilityBlocker || traceabilityComplete} onClick={previewTraceability}/>
      </div>
    </section>
    <ModelBindingPanel manager={corpusModels} roles={['Element 抽取与句段切分', '独立复核']}/>
    <div className="operation-list">
      <Operation id="element-extraction" icon={BrainCircuit} title="双模型抽取 Element" meta="读取 B2 已审定 Segment；模型1理解句意并抽取，模型2独立复核，生成 B3 草案" count={elementCount ? `${elementCount} 条 Element` : limit ? `最多 ${limit} 个 Segment` : '等待基础可追溯层与 B2 审核'} action={elementReviewed ? 'B3 已审定' : elementGenerated ? '已抽取，待 B3 审核' : '预演抽取'} disabled={!dashboard || !scope.source || !scope.chapter || !stageDone('B2_segment') || !corpusModels.ready || elementGenerated || elementReviewed} onClick={() => requestPreview('双模型抽取 Element', '/element/extract/preview', '/element/extract/execute', payload)}/>
      <Operation id="corpus-split" icon={ListTree} title="双模型语义切分 CorpusSegment" meta="读取 B3 已审定 Element 作为不可切断边界；模型1切分、模型2复核，脚本校验全文覆盖" count={corpusCount ? `${corpusCount} 条 CorpusSegment` : '等待 B3 Element 审核完成'} action={corpusReviewed ? 'B4 已审定' : corpusGenerated ? '已切分' : legacyCorpus ? '旧切分待处理' : '预演切分'} disabled={!dashboard || !scope.source || !scope.chapter || !elementReviewed || !corpusModels.ready || corpusGenerated || corpusReviewed || legacyCorpus} onClick={() => requestPreview('双模型语义切分 CorpusSegment', '/generation/corpus-split/preview', '/generation/corpus-split/execute', { ...scope, limit: null })}/>
      <Operation id="element-bind" icon={Link2} title="重新绑定 Element" meta="B4 通过后，将 Element 唯一绑定到审定 CorpusSegment" count={bindingComplete ? `已绑定 ${elementCount}` : `待绑定 ${unboundElementCount}`} action={bindingComplete ? '已完成' : '预演绑定'} disabled={!dashboard || !scope.source || !scope.chapter || !stageDone('B4_corpus_segment') || !elementCount || !unboundElementCount || stageDone('B5_element_bind')} onClick={() => requestPreview('重新绑定 Element', '/generation/element-bind/preview', '/generation/element-bind/execute', payload)}/>
    </div>
    <section className="section-block"><div className="section-heading"><div><h2>最近 Element 抽取运行</h2><p>与 CorpusSegment 切分共用当前史籍拆解模型，记录候选统计与执行时间</p></div></div><div className="table-wrap"><table><thead><tr><th>运行</th><th>范围</th><th>Segment</th><th>通过</th><th>拒绝</th><th>时间</th></tr></thead><tbody>{elementRuns.map(row => <tr key={row.run_id}><td><strong>{row.run_id}</strong></td><td>{row.source}<small>{row.chapter}</small></td><td>{row.segments}</td><td>{(row.totals.accepted || 0) + (row.totals.revised || 0) + (row.totals.missing_added || 0)}</td><td>{row.totals.rejected || 0}</td><td>{formatTime(row.completed_at)}</td></tr>)}</tbody></table>{!elementRuns.length && <Empty text="暂无双模型 Element 抽取运行"/>}</div></section>
    </>}
  </>
}

function sumTypes(dashboard: Dashboard | null, types: string[]) { return types.reduce((sum, key) => sum + (dashboard?.counts[key] || 0), 0) }

function Operation({ id, icon: Icon, title, meta, count, action, onClick, disabled = false }: { id?: string; icon: typeof Layers3; title: string; meta: string; count: number | string; action: string; onClick: () => void; disabled?: boolean }) {
  return <div className="operation-row" id={id}><div className="operation-icon"><Icon size={22}/></div><div><h3>{title}</h3><p>{meta}</p></div><strong>{typeof count === 'number' ? count.toLocaleString() : count}</strong><button className="primary" disabled={disabled} onClick={onClick}><Search size={16}/>{action}</button></div>
}

type ElementRun = {
  run_id: string
  source: string
  chapter: string
  started_at: string
  completed_at: string
  segments: number
  totals: Record<string, number>
  usage: Record<string, { input_tokens: number; output_tokens: number }>
}

type EntityGovernanceRow = {
  entity_id: string
  canonical_name: string
  entity_type: string
  aliases: string[]
  description: string
  disambiguation_note: string
  review_status: string
  governance_status: string
  element_count: number
  relation_count: number
  evidence_count: number
  chapters: string[]
  path: string
}
type EntityMergeCandidate = {
  candidate_id: string
  canonical_name: string
  entity_type: string
  member_entity_ids: string[]
  proposed_survivor_id: string
  chapters: string[]
  affected_elements: number
  affected_relations: number
  affected_evidence: number
}
type EntityGovernanceData = {
  counts: Record<string, number>
  entity_types: string[]
  entities: EntityGovernanceRow[]
  merge_candidates: EntityMergeCandidate[]
  conflict_groups: Array<{ canonical_name: string; entity_types: string[]; member_entity_ids: string[]; chapters: string[] }>
  alias_conflict_groups: Array<{ alias: string; canonical_names: string[]; member_entity_ids: string[]; chapters: string[] }>
  b6: Record<string, any>
  b11: Record<string, any>
  plans: Plan[]
  merge_events: Array<Record<string, any>>
}

const ENTITY_GOVERNANCE_LABELS: Record<string, string> = {
  stable: '稳定', needs_review: '待审核', possible_duplicate: '疑似重复',
  name_conflict: '同名异类', alias_conflict: '别名冲突',
}

function EntityGovernanceWorkspace({ scope, dashboard, requestPreview, setNotice, followGuidance }: CommonProps) {
  const [view, setView] = useState<'batch' | 'disambiguation' | 'library' | 'merge'>('batch')
  const [data, setData] = useState<EntityGovernanceData | null>(null)
  const [query, setQuery] = useState('')
  const [entityType, setEntityType] = useState('')
  const [batchSize, setBatchSize] = useState(500)
  const [selectedCandidates, setSelectedCandidates] = useState<Set<string>>(new Set())
  const [loading, setLoading] = useState(false)
  const load = useCallback(async () => {
    setLoading(true)
    try {
      const libraryView = view === 'library'
      const params = new URLSearchParams({ source: libraryView ? '' : scope.source, chapter: libraryView ? '' : scope.chapter, query, entity_type: entityType, limit: '1000' })
      const next = await api<EntityGovernanceData>(`/entities/governance?${params.toString()}`)
      setData(next)
      setSelectedCandidates(current => {
        const available = new Set(next.merge_candidates.map(row => row.candidate_id))
        return new Set([...current].filter(id => available.has(id)))
      })
    } catch (error) {
      setNotice({ kind: 'error', text: error instanceof Error ? error.message : String(error) })
    } finally { setLoading(false) }
  }, [scope.source, scope.chapter, query, entityType, view, setNotice])
  useEffect(() => { load() }, [load])
  useEffect(() => {
    const refresh = () => load()
    window.addEventListener('gigahistoria:data-changed', refresh)
    return () => window.removeEventListener('gigahistoria:data-changed', refresh)
  }, [load])
  const b5 = dashboard?.readiness?.stages.find(row => row.stage === 'B5_element_bind')
  const b5Complete = stageFinished(b5?.state)
  const b6Complete = stageFinished(data?.b6?.state)
  const b11Complete = stageFinished(data?.b11?.state)
  const b6Plan = data?.plans.find(row => row.stage === 'B6_entity' && row.state !== 'archived')
  const b11Plan = data?.plans.find(row => row.stage === 'B11_cross_chapter_merge' && row.state !== 'archived')
  const createB6Plan = () => requestPreview('创建 B6 实体审核计划', '/review-plans/preview', '/review-plans/execute', { stage: 'B6_entity', ...scope, batch_size: batchSize, statuses: [], limit: null, dependencies: [] })
  const createB11Plan = () => requestPreview('创建 B11 实体归并审核计划', '/entities/merge-plan/preview', '/entities/merge-plan/execute', { ...scope, batch_size: batchSize, candidate_ids: [...selectedCandidates] })
  const toggleCandidate = (candidateId: string) => setSelectedCandidates(current => {
    const next = new Set(current)
    if (next.has(candidateId)) next.delete(candidateId); else next.add(candidateId)
    return next
  })
  const openPlan = (plan?: Plan) => followGuidance({ page: 'review', action: 'open_plan', params: { stage: plan?.stage || 'B6_entity', plan_id: plan?.plan_id || '' } })
  return <>
    <PageTitle eyebrow="B6 / B11" title="实体治理" actions={<div className="scope-readout"><BookOpen size={17}/><span>{scope.source || '未选择'} / {scope.chapter || '未选择篇章'}</span><button className="icon-button compact" title="刷新实体治理状态" disabled={loading} onClick={load}><RefreshCw className={loading ? 'spin' : ''} size={15}/></button></div>}/>
    <div className="metrics entity-metrics">
      <Metric label={view === 'library' ? '全局实体' : '范围实体'} value={data?.counts.total ?? null}/>
      <Metric label="待审核" value={data?.counts.needs_review ?? null}/>
      <Metric label="疑似重复" value={data?.counts.possible_duplicate ?? null}/>
      <Metric label="命名冲突" value={(data?.counts.name_conflict || 0) + (data?.counts.alias_conflict || 0)}/>
    </div>
    {!scope.source || !scope.chapter ? <div className="gate-warning"><ShieldCheck size={17}/><span><strong>实体治理范围尚未锁定</strong><small>先从顶部选择史籍与篇章；跨篇归并视图仍会以当前范围为候选入口。</small></span></div> : !b5Complete && <div className="gate-warning"><ShieldCheck size={17}/><span><strong>等待 B5 Element 绑定完成</strong><small>{b5?.blocker || 'Entity 必须建立在审定 CorpusSegment 和唯一 Element 绑定之上。'}</small></span></div>}
    <div className="segmented-control entity-tabs" aria-label="实体治理视图">
      <button className={view === 'batch' ? 'active' : ''} onClick={() => setView('batch')}>本批实体</button>
      <button className={view === 'disambiguation' ? 'active' : ''} onClick={() => setView('disambiguation')}>待消歧</button>
      <button className={view === 'library' ? 'active' : ''} onClick={() => setView('library')}>实体库</button>
      <button className={view === 'merge' ? 'active' : ''} onClick={() => setView('merge')}>跨篇归并</button>
    </div>
    {view === 'batch' && <>
      <section className="section-block"><div className="section-heading"><div><h2>本批识别结果</h2><p>B5 已将实体型 Element 保守聚合为 Entity；这里只治理、送审，不重新解释原文</p></div><div className="entity-plan-actions"><label><span>每批条数</span><input type="number" min="1" max="500" value={batchSize} onChange={event => setBatchSize(Number(event.target.value))}/></label>{b6Plan ? <button className="primary" onClick={() => openPlan(b6Plan)}><ClipboardCheck size={16}/>查看 B6 计划</button> : <button className="primary" disabled={!b5Complete || b6Complete || !data?.entities.length || !data?.b6?.ready} onClick={createB6Plan}><ClipboardCheck size={16}/>{b6Complete ? 'B6 已完成' : '预演 B6 计划'}</button>}</div></div>
        <div className="table-wrap entity-table"><table><thead><tr><th>规范实体</th><th>类型</th><th>治理状态</th><th>Element</th><th>篇章</th><th>审核状态</th></tr></thead><tbody>{data?.entities.map(row => <tr key={row.entity_id}><td><strong>{row.canonical_name || '未命名'}</strong><small>{row.entity_id}</small></td><td>{row.entity_type || '-'}</td><td><span className={`status ${row.governance_status}`}>{ENTITY_GOVERNANCE_LABELS[row.governance_status] || row.governance_status}</span></td><td>{row.element_count}</td><td>{row.chapters.join('、') || '-'}</td><td><span className={`status ${row.review_status}`}>{stateLabel(row.review_status)}</span></td></tr>)}</tbody></table>{!data?.entities.length && <Empty text={b5Complete ? '当前范围没有 Entity' : '完成 B5 后显示实体'}/>}</div>
      </section>
    </>}
    {view === 'disambiguation' && <div className="two-columns entity-governance-columns">
      <section className="section-block"><div className="section-heading"><div><h2>疑似重复</h2><p>仅列出跨篇同名同类型实体，不会自动归并</p></div></div><div className="entity-group-list">{data?.merge_candidates.map(row => <div key={row.candidate_id}><span><strong>{row.canonical_name} · {row.entity_type}</strong><small>{row.member_entity_ids.join('、')}</small></span><em>{row.chapters.length} 个篇章</em></div>)}{!data?.merge_candidates.length && <Empty text="未发现跨篇同名同类型候选"/>}</div></section>
      <section className="section-block"><div className="section-heading"><div><h2>命名与别名冲突</h2><p>同名异类或同一别名指向多个实体时，必须结合上下文消歧</p></div></div><div className="entity-group-list">{data?.conflict_groups.map((row, index) => <div key={`name-${row.canonical_name}-${index}`}><span><strong>{row.canonical_name}</strong><small>{row.member_entity_ids.join('、')}</small></span><em>同名异类 · {row.entity_types.join(' / ')}</em></div>)}{data?.alias_conflict_groups.map((row, index) => <div key={`alias-${row.alias}-${index}`}><span><strong>别名：{row.alias}</strong><small>{row.member_entity_ids.join('、')}</small></span><em>{row.canonical_names.join(' / ')}</em></div>)}{!data?.conflict_groups.length && !data?.alias_conflict_groups.length && <Empty text="未发现命名或别名冲突"/>}</div></section>
    </div>}
    {view === 'library' && <section className="section-block"><div className="section-heading"><div><h2>全局实体库</h2><p>严格展示现有 Entity 字段及其引用统计；治理信息不写入 Entity</p></div></div><div className="submission-filter-band"><input value={query} onChange={event => setQuery(event.target.value)} placeholder="搜索规范名、别名或实体 ID"/><select value={entityType} onChange={event => setEntityType(event.target.value)}><option value="">全部类型</option>{data?.entity_types.map(value => <option value={value} key={value}>{value}</option>)}</select><span>当前显示 {data?.entities.length || 0} 条</span></div><div className="table-wrap entity-table"><table><thead><tr><th>规范名</th><th>别名</th><th>类型</th><th>说明与消歧</th><th>引用</th><th>状态</th></tr></thead><tbody>{data?.entities.map(row => <tr key={row.entity_id}><td><strong>{row.canonical_name}</strong><small>{row.entity_id}</small></td><td>{row.aliases.join('、') || '-'}</td><td>{row.entity_type}</td><td>{row.description || '-'}<small>{row.disambiguation_note || '无消歧说明'}</small></td><td>E {row.element_count} · R {row.relation_count} · V {row.evidence_count}</td><td><span className={`status ${row.review_status}`}>{stateLabel(row.review_status)}</span></td></tr>)}</tbody></table>{!data?.entities.length && <Empty text="没有符合条件的实体"/>}</div></section>}
    {view === 'merge' && <>
      <section className="section-block"><div className="section-heading"><div><h2>B11 跨篇实体归并</h2><p>先选择候选并创建审核计划；只有飞书批准并回写后才会改指引用</p></div><div className="entity-plan-actions">{b11Plan ? <button className="primary" onClick={() => openPlan(b11Plan)}><ClipboardCheck size={16}/>查看 B11 计划</button> : <button className="primary" disabled={b11Complete || !data?.b11?.ready || !selectedCandidates.size} onClick={createB11Plan}><Network size={16}/>{b11Complete ? 'B11 已完成' : `预演归并计划（${selectedCandidates.size}）`}</button>}</div></div>
        {data?.b11?.blocker && <div className="gate-warning"><ShieldCheck size={17}/><span><strong>B11 尚未就绪</strong><small>{data.b11.blocker}</small></span></div>}
        <div className="table-wrap entity-table"><table><thead><tr><th>选择</th><th>候选</th><th>成员</th><th>建议保留</th><th>影响范围</th></tr></thead><tbody>{data?.merge_candidates.map(row => <tr key={row.candidate_id}><td><input type="checkbox" checked={selectedCandidates.has(row.candidate_id)} onChange={() => toggleCandidate(row.candidate_id)}/></td><td><strong>{row.canonical_name}</strong><small>{row.entity_type} · {row.candidate_id}</small></td><td>{row.member_entity_ids.length}<small>{row.chapters.join('、')}</small></td><td><code>{row.proposed_survivor_id}</code></td><td>Element {row.affected_elements} · Relation {row.affected_relations} · Evidence {row.affected_evidence}</td></tr>)}</tbody></table>{!data?.merge_candidates.length && <Empty text="当前没有跨篇归并候选；B10 完成后可在审核计划登记 B11 不适用"/>}</div>
      </section>
      <section className="section-block"><div className="section-heading"><div><h2>归并历史与回滚</h2><p>归并前快照保存在本地；回滚仍需预演确认</p></div></div><div className="table-wrap"><table><thead><tr><th>事件</th><th>对象</th><th>决定</th><th>时间</th><th></th></tr></thead><tbody>{data?.merge_events.map((row, index) => <tr key={row.event_id || index}><td><strong>{row.event_id || '-'}</strong></td><td>{row.object_id || row.queue_id || '-'}</td><td>{row.human_decision || row.decision || '-'}</td><td>{formatTime(row.applied_at || row.reviewed_at)}</td><td><button className="icon-button compact" title={row.rolled_back ? '已回滚' : '预演回滚'} disabled={!row.event_id || !!row.rolled_back} onClick={() => requestPreview('回滚实体归并事件', '/maintenance/rollback/preview', '/maintenance/rollback/execute', { source: '', chapter: '', event_id: row.event_id, keep_completed_batches: 1, completed_retention_days: 30, model_run_retention_days: 90 })}><RotateCcw size={15}/></button></td></tr>)}</tbody></table>{!data?.merge_events.length && <Empty text="暂无 B11 归并历史"/>}</div></section>
    </>}
  </>
}

type RelationRun = {
  run_id: string
  source: string
  chapter: string
  relation: number
  completed_at: string
  totals: Record<string, number>
}

function RelationWorkspace({ scope, dashboard, requestPreview, setNotice }: CommonProps) {
  const models = useWorkflowModels('relation', setNotice)
  const [runs, setRuns] = useState<RelationRun[]>([])
  const load = useCallback(async () => {
    setRuns(await api<RelationRun[]>(`/relation/runs?source=${encodeURIComponent(scope.source)}&chapter=${encodeURIComponent(scope.chapter)}`))
  }, [scope.source, scope.chapter])
  useEffect(() => { load().catch(error => setNotice({ kind: 'error', text: String(error) })) }, [load, setNotice])
  const readiness = dashboard?.readiness?.stages || []
  const stageDone = (stage: string) => stageFinished(readiness.find(row => row.stage === stage)?.state)
  const status = dashboard?.generation_status?.relation
  const generated = !!status?.current
  const legacy = !!status?.legacy || (!!status?.existing && !generated)
  const b6Ready = stageDone('B6_entity')
  const relationCount = dashboard?.counts.relation || status?.existing || 0
  return <>
    <PageTitle eyebrow="B7" title="关系关联" actions={<div className="scope-readout"><BookOpen size={17}/><span>{scope.source || '未选择'} / {scope.chapter || '未选择篇章'}</span></div>}/>
    <section className="section-block">
      <div className="section-heading"><div><h2>推理前提</h2><p>B4 句段、B5 要素绑定和 B6 实体均须审定</p></div></div>
      <div className="form-band">
        <div className="inline-status"><span className={`status ${b6Ready ? 'completed' : 'blocked'}`}>{b6Ready ? 'B6 已完成' : '等待 B6'}</span><strong>{dashboard?.counts.entity || 0} 个范围实体</strong></div>
        <div className="inline-status"><span className={`status ${models.ready ? 'completed' : 'blocked'}`}>{models.ready ? '双模型就绪' : '模型未就绪'}</span><strong>{dashboard?.counts.element_bound || 0} 个已绑定 Element</strong></div>
      </div>
      {legacy && <div className="gate-warning"><ShieldCheck size={17}/><span><strong>检测到旧 Relation</strong><small>当前范围已有 {status?.existing || 0} 条旧结果。独立工作流不会覆盖或混写，需先另行完成迁移决策。</small></span></div>}
    </section>
    <ModelBindingPanel manager={models} roles={['提出关系命题', '独立验证']}/>
    <section className="section-block">
      <div className="section-heading"><div><h2>Relation 草案</h2><p>模型1提出 → 模型2复核 → 脚本硬校验 → B7 人工审核</p></div></div>
      <div className="operation-list"><Operation icon={Network} title="双模型关系推理" meta="端点仅限 B6 已审实体，谓词必须锚定 B5 已审 Element" count={generated ? `${status?.relation || relationCount} 条 Relation` : `${relationCount} 条现有 Relation`} action={stageDone('B7_relation') ? 'B7 已完成' : generated ? '已生成' : legacy ? '旧结果待处理' : '预演推理'} disabled={!dashboard || !scope.source || !scope.chapter || !b6Ready || !models.ready || generated || legacy || stageDone('B7_relation')} onClick={() => requestPreview('双模型推理 Relation', '/generation/relation/preview', '/generation/relation/execute', { ...scope, limit: null })}/></div>
      <div className="operation-list"><Operation icon={Archive} title="重置未审 Relation" meta="仅删除当前范围 draft_ai；已送审、已批准或已发布数据不可删除" count={`${status?.resettable || 0} 条可重置`} action={status?.can_reset ? '预演重置' : (status?.protected ? '存在受保护数据' : '无需重置')} disabled={!status?.can_reset} onClick={() => requestPreview('重置未审 Relation', '/generation/relation-reset/preview', '/generation/relation-reset/execute', { ...scope, limit: null })}/></div>
    </section>
    <section className="section-block"><div className="section-heading"><div><h2>最近推理运行</h2><p>独立保存模型输出、硬校验统计和令牌用量</p></div></div><div className="table-wrap"><table><thead><tr><th>运行</th><th>范围</th><th>写入</th><th>脚本拒绝</th><th>去重</th><th>时间</th></tr></thead><tbody>{runs.map(row => <tr key={row.run_id}><td><strong>{row.run_id}</strong></td><td>{row.source}<small>{row.chapter}</small></td><td>{row.relation || row.totals?.accepted || 0}</td><td>{row.totals?.rejected || 0}</td><td>{row.totals?.duplicates || 0}</td><td>{formatTime(row.completed_at)}</td></tr>)}</tbody></table>{!runs.length && <Empty text="暂无 Relation 双模型运行"/>}</div></section>
  </>
}

type EvidenceSourceDraft = { source: string; chapters: string; required: boolean }

function Evidence({ scope, dashboard, requestPreview, setNotice }: CommonProps) {
  const [selected, setSelected] = useState<EvidenceScope | null>(null)
  const [scopeName, setScopeName] = useState('新证据范围')
  const [sourceDrafts, setSourceDrafts] = useState<EvidenceSourceDraft[]>([])
  const [availableSources, setAvailableSources] = useState<Source[]>([])
  const [advanced, setAdvanced] = useState(false)
  const [definitionText, setDefinitionText] = useState('')
  const [threshold, setThreshold] = useState(0.18)
  const scopes = dashboard?.evidence_scopes || []
  const stageComplete = (stage: string) => dashboard?.readiness?.stages.some(row => row.stage === stage && stageFinished(row.state)) || false
  useEffect(() => {
    api<Source[]>('/scopes/sources').then(setAvailableSources).catch(error => setNotice({ kind: 'error', text: error.message }))
  }, [setNotice])
  useEffect(() => {
    if (!selected) return
    const current = scopes.find(row => row.scope_id === selected.scope_id)
    if (current && current !== selected) setSelected(current)
  }, [scopes, selected])
  useEffect(() => {
    const scopeId = dashboard?.guidance?.primary_action?.params?.scope_id
    if (!scopeId) return
    const target = scopes.find(row => row.scope_id === scopeId)
    if (target && target.scope_id !== selected?.scope_id) setSelected(target)
  }, [dashboard?.guidance, scopes, selected?.scope_id])
  const structuredDefinition = () => ({
    name: scopeName.trim(),
    target: scope,
    sources: sourceDrafts.filter(row => row.source.trim()).map(row => ({
      source: row.source.trim(),
      chapters: row.chapters.split(/[,，\n]/).map(value => value.trim()).filter(Boolean),
      required: row.required,
    })),
  })
  const switchDefinitionMode = (nextAdvanced: boolean) => {
    if (nextAdvanced && !advanced) setDefinitionText(JSON.stringify(structuredDefinition(), null, 2))
    setAdvanced(nextAdvanced)
  }
  const previewDefinition = () => {
    try {
      const definition = advanced ? JSON.parse(definitionText) : structuredDefinition()
      if (!definition.name || !definition.target?.source || !definition.sources?.length) throw new Error()
      if (definition.sources.some((row: { chapters?: string[] }) => !row.chapters?.length)) throw new Error()
      return requestPreview('创建 EvidenceScope', '/evidence-scopes/preview', '/evidence-scopes/execute', { definition })
    } catch {
      setNotice({ kind: 'error', text: 'EvidenceScope 定义无效，请检查名称、目标和索引来源' })
      return Promise.resolve()
    }
  }
  const evidenceAction = (action: string, title: string, target: EvidenceScope) => {
    const payload = { scope_id: target.scope_id, snapshot_id: target.latest_snapshot_id || '', incremental: false, allow_partial: false, threshold, top_k: 5 }
    return requestPreview(title, `/evidence/${action}/preview`, `/evidence/${action}/execute`, payload)
  }
  return <>
    <PageTitle eyebrow="跨史籍依据" title="证据索引" actions={<button className="secondary" onClick={() => setSelected(null)}><Database size={16}/>新建范围</button>}/>
    <div className="evidence-layout">
      <div className="table-wrap"><table><thead><tr><th>EvidenceScope</th><th>目标</th><th>快照</th><th>状态</th></tr></thead><tbody>{scopes.map(row => <tr key={row.scope_id} className={selected?.scope_id === row.scope_id ? 'selected' : ''} onClick={() => setSelected(row)}><td><strong>{row.name || row.scope_id}</strong><small>{row.scope_id}</small></td><td>{row.target?.source} / {row.target?.chapter}</td><td>{row.snapshot_count}</td><td><span className={`status ${row.latest_complete ? 'completed' : 'not_started'}`}>{row.latest_complete ? '完整' : row.latest_snapshot_id ? '需重建' : '待索引'}</span></td></tr>)}</tbody></table>{!scopes.length && <Empty text="尚未定义 EvidenceScope"/>}</div>
      <section className="editor-panel">{selected ? <>
        <div className="panel-head"><div><span>当前范围</span><h2>{selected.name || selected.scope_id}</h2></div><span className="mono">{selected.latest_snapshot_id || '无快照'}</span></div>
        <label><span>候选阈值</span><input type="number" min="0" max="1" step="0.01" value={threshold} onChange={e => setThreshold(Number(e.target.value))}/></label>
        {!!selected.latest_coverage?.length && <div className="coverage-matrix"><div><b>来源</b><b>角色</b><b>句段</b><b>状态</b></div>{selected.latest_coverage.map((row, index) => <div key={`${row.source}-${index}`}><span>{row.source}</span><span>{row.role === 'target' ? '目标' : '参考'}</span><span>{row.record_count}</span><span className={`status ${row.status === 'complete' ? 'completed' : 'blocked'}`}>{row.status === 'complete' ? '完整' : '缺失'}</span></div>)}</div>}
        <div className="action-stack">
          <button disabled={!!selected.latest_complete} onClick={() => evidenceAction('corpus-prepare', '准备 Evidence 句级语料', selected)}><ListTree size={17}/><span><strong>{selected.latest_complete ? '句级语料已准备' : '准备句级语料'}</strong><small>重拆范围内 Segment，并检查旧快照与已审记录</small></span><ChevronRight size={17}/></button>
          <button disabled={!!selected.latest_complete} onClick={() => evidenceAction('index', '构建不可变证据快照', selected)}><Database size={17}/><span><strong>{selected.latest_complete ? '索引快照已完成' : '构建索引快照'}</strong><small>核对来源篇章覆盖后写入快照</small></span><ChevronRight size={17}/></button>
          <button disabled={!selected.latest_complete || !stageComplete('B7_relation') || !!selected.candidate_count} onClick={() => evidenceAction('candidates', '生成 Evidence 候选', selected)}><Search size={17}/><span><strong>{selected.candidate_count ? `候选已生成（${selected.candidate_count}）` : '生成候选'}</strong><small>需完整快照并完成 B7</small></span><ChevronRight size={17}/></button>
          <button disabled={!selected.latest_complete || !stageComplete('B8_evidence') || !!selected.assessment_count} onClick={() => evidenceAction('assessment', '生成 ConfidenceAssessment', selected)}><ShieldCheck size={17}/><span><strong>{selected.assessment_count ? `置信评估已生成（${selected.assessment_count}）` : '置信评估'}</strong><small>需完成 B8，读取同快照已批准 Evidence</small></span><ChevronRight size={17}/></button>
          <button disabled={!selected.latest_complete || !stageComplete('B11_cross_chapter_merge') || !!selected.package_count} onClick={() => evidenceAction('package', '生成 PackageManifest', selected)}><Archive size={17}/><span><strong>{selected.package_count ? `交付包已生成（${selected.package_count}）` : '生成交付包'}</strong><small>需完成 B11，汇总已审定对象和证据</small></span><ChevronRight size={17}/></button>
          <button disabled={!selected.latest_snapshot_id || !!selected.latest_hash_policy_current} onClick={() => evidenceAction('hash-migrate', '迁移旧 Evidence 快照哈希', selected)}><RefreshCw size={17}/><span><strong>{selected.latest_hash_policy_current ? '快照哈希已是当前版本' : '迁移旧快照哈希'}</strong><small>仅用于旧快照兼容，先复算旧哈希再迁移</small></span><ChevronRight size={17}/></button>
        </div>
      </> : <>
        <div className="panel-head"><div><span>范围定义</span><h2>新建 EvidenceScope</h2></div></div>
        <div className="segmented-control" aria-label="EvidenceScope 编辑方式"><button className={!advanced ? 'active' : ''} onClick={() => switchDefinitionMode(false)}>表单</button><button className={advanced ? 'active' : ''} onClick={() => switchDefinitionMode(true)}>高级 JSON</button></div>
        {advanced ? <label className="code-field"><span>JSON 定义</span><textarea value={definitionText} onChange={e => setDefinitionText(e.target.value)} spellCheck={false}/></label> : <div className="scope-form">
          <label><span>范围名称</span><input value={scopeName} onChange={e => setScopeName(e.target.value)} placeholder="例如：目标篇章证据范围"/></label>
          <div className="target-readout"><span>目标文本</span><strong>{scope.source || '未选择'} / {scope.chapter || '全部篇章'}</strong></div>
          <div className="source-editor-head"><span>索引来源</span><button className="secondary compact-text" onClick={() => setSourceDrafts(rows => [...rows, { source: '', chapters: scope.chapter || '*', required: false }])}><Plus size={14}/>添加来源</button></div>
          {sourceDrafts.map((row, index) => <div className="source-editor-row" key={index}>
            <label><span>史籍</span><select value={row.source} onChange={e => setSourceDrafts(rows => rows.map((item, i) => i === index ? { ...item, source: e.target.value } : item))}><option value="">请选择已导入史籍</option>{availableSources.filter(item => item.title !== scope.source).map(item => <option key={item.source_id} value={item.title}>{item.title}</option>)}</select></label>
            <label><span>篇章（逗号分隔）</span><input value={row.chapters} onChange={e => setSourceDrafts(rows => rows.map((item, i) => i === index ? { ...item, chapters: e.target.value } : item))}/></label>
            <label className="check-field"><input type="checkbox" checked={row.required} onChange={e => setSourceDrafts(rows => rows.map((item, i) => i === index ? { ...item, required: e.target.checked } : item))}/><span>必需</span></label>
            <button className="icon-button compact" title="删除来源" onClick={() => setSourceDrafts(rows => rows.filter((_, i) => i !== index))}><Trash2 size={15}/></button>
          </div>)}
        </div>}
        {(!scope.source || !scope.chapter) && <div className="gate-warning"><ShieldCheck size={17}/><span><strong>目标范围尚未锁定</strong><small>先完成目标史籍的基础拆分，并在顶部选择具体史籍和篇章。</small></span></div>}
        <button className="primary full" disabled={!scope.source || !scope.chapter} onClick={previewDefinition}><Search size={16}/>预演并核对覆盖</button>
      </>}</section>
    </div>
  </>
}

function parseBatchSelection(value: string): Set<number> {
  const selected = new Set<number>()
  for (const part of value.split(',').map(item => item.trim()).filter(Boolean)) {
    const range = part.match(/^(\d+)-(\d+)$/)
    if (range) {
      const start = Number(range[1]); const end = Number(range[2])
      for (let index = Math.min(start, end); index <= Math.max(start, end); index += 1) selected.add(index)
    } else if (/^\d+$/.test(part)) selected.add(Number(part))
  }
  return selected
}

function Reviews({ scope, dashboard, capabilities, requestPreview, setNotice, refreshDashboard }: CommonProps) {
  const [stage, setStage] = useState('B1_chapter')
  const automaticStage = useRef('')
  const [batchSize, setBatchSize] = useState(500)
  const [selected, setSelected] = useState<Plan | null>(null)
  const [planDetail, setPlanDetail] = useState<Record<string, any> | null>(null)
  const [batches, setBatches] = useState('')
  const [reviewer, setReviewer] = useState('')
  const [reviewers, setReviewers] = useState<Reviewer[]>([])
  const [revisions, setRevisions] = useState<Array<Record<string, any>>>([])
  const [selectedRevision, setSelectedRevision] = useState<Record<string, any> | null>(null)
  const [revisionNote, setRevisionNote] = useState('')
  const [revisionFields, setRevisionFields] = useState('{}')
  const [revisionBody, setRevisionBody] = useState('')
  const [b11Reason, setB11Reason] = useState('本次业务范围仅含一个目标篇章，经候选检查无跨篇章实体归并对象')
  const [actionBusy, setActionBusy] = useState('')
  const [routeVersion, setRouteVersion] = useState(0)
  const plans = dashboard?.plans || []
  const scopeKey = `${scope.source}\u0000${scope.chapter}`
  const selectedBatchIndexes = useMemo(() => parseBatchSelection(batches), [batches])
  const unfinishedBatchIndexes = (planDetail?.batches || [])
    .filter((batch: any) => !['applied', 'archived', 'cancelled'].includes(batch.state))
    .map((batch: any) => batch.index)
  const applicableBatchIndexes = (planDetail?.batches || [])
    .filter((batch: any) => batch.state === 'review_completed')
    .filter((batch: any) => !selectedBatchIndexes.size || selectedBatchIndexes.has(batch.index))
    .map((batch: any) => batch.index)

  useEffect(() => {
    if (!selected) { setPlanDetail(null); return }
    api<Record<string, any>>(`/review-plans/${selected.plan_id}`).then(setPlanDetail).catch(error => setNotice({ kind: 'error', text: error.message }))
  }, [selected, dashboard?.plans, setNotice])
  useEffect(() => {
    if (!selected) return
    const current = plans.find(plan => plan.plan_id === selected.plan_id)
    if (current && current.state !== selected.state) setSelected(current)
  }, [plans, selected])

  const loadRevisions = useCallback(() => api<Array<Record<string, any>>>('/review-revisions').then(setRevisions).catch(error => setNotice({ kind: 'error', text: error.message })), [setNotice])
  useEffect(() => { loadRevisions() }, [loadRevisions, dashboard?.plans])
  useEffect(() => {
    api<Reviewer[]>('/reviewers').then(setReviewers).catch(error => setNotice({ kind: 'error', text: error.message }))
  }, [setNotice])
  useEffect(() => {
    automaticStage.current = ''
  }, [scopeKey])
  useEffect(() => {
    const refreshRoute = () => setRouteVersion(value => value + 1)
    window.addEventListener('gigahistoria:route', refreshRoute)
    return () => window.removeEventListener('gigahistoria:route', refreshRoute)
  }, [])
  useEffect(() => {
    const params = routeParams()
    const nextStage = String(params.get('stage') || dashboard?.guidance?.primary_action?.params?.stage || dashboard?.readiness?.next_action?.stage || '')
    if (nextStage && nextStage !== automaticStage.current) {
      setStage(nextStage)
      automaticStage.current = nextStage
    }
    const planId = String(params.get('plan_id') || dashboard?.guidance?.primary_action?.params?.plan_id || '')
    if (planId) {
      const plan = plans.find(row => row.plan_id === planId)
      if (plan) setSelected(plan)
    }
    const anchor = params.get('anchor')
    if (anchor) window.setTimeout(() => document.getElementById(anchor)?.scrollIntoView({ behavior: 'smooth', block: 'center' }), 50)
  }, [dashboard?.guidance, dashboard?.readiness?.next_action?.stage, plans, routeVersion, scopeKey])

  const stageReadiness = dashboard?.readiness?.stages.find(row => row.stage === stage)
  const b10Completed = dashboard?.readiness?.stages.some(row => row.stage === 'B10_term' && stageFinished(row.state))
  const b11Readiness = dashboard?.readiness?.stages.find(row => row.stage === 'B11_cross_chapter_merge')
  const b11Finished = stageFinished(b11Readiness?.state)
  const canCreatePlan = !!scope.source && !!scope.chapter && !!stageReadiness?.ready && !stageFinished(stageReadiness.state)
  const createPlan = () => requestPreview('创建本地 ReviewPlan', '/review-plans/preview', '/review-plans/execute', { stage, ...scope, batch_size: batchSize, statuses: [], limit: null, dependencies: [] })
  const selectRevision = (row: Record<string, any>) => {
    setSelectedRevision(row)
    setRevisionNote(row.revision_note || row.review_comments || '')
    setRevisionFields(JSON.stringify(row.editable_fields || {}, null, 2))
    setRevisionBody(String(row.body || ''))
  }
  const reviseSelected = async () => {
    if (!selectedRevision) return
    try {
      const fieldUpdates = JSON.parse(revisionFields)
      if (!fieldUpdates || Array.isArray(fieldUpdates) || typeof fieldUpdates !== 'object') throw new Error('业务字段必须是 JSON 对象')
      await requestPreview('修订业务内容', `/review-revisions/${selectedRevision.queue_id}/revise-preview`, `/review-revisions/${selectedRevision.queue_id}/revise`, { note: revisionNote, field_updates: fieldUpdates, body: revisionBody })
    } catch (error: any) {
      setNotice({ kind: 'error', text: error.message || '业务字段 JSON 格式错误' })
    }
  }
  const action = async (name: string, title: string) => {
    if (!selected) return
    setActionBusy(name)
    try {
      await requestPreview(title, `/review-plans/${selected.plan_id}/${name}-preview`, `/review-plans/${selected.plan_id}/${name}`, { batches, reviewer_id: reviewer })
    } finally { setActionBusy('') }
  }
  const toggleBatch = (index: number) => {
    const next = new Set(selectedBatchIndexes)
    if (next.has(index)) next.delete(index); else next.add(index)
    if (!next.size && selectedBatchIndexes.size === 1) return
    setBatches([...next].sort((a, b) => a - b).join(','))
  }
  const selectUnfinished = () => setBatches(unfinishedBatchIndexes.join(','))
  const canDispatch = !!selected && ['planned', 'partial', 'blocked', 'blocked_dependency', 'blocked_data_sync', 'blocked_stage_gate', 'blocked_snapshot'].includes(selected.state)
  const canRefresh = !!selected && ['dispatched', 'reviewing', 'review_completed', 'partial'].includes(selected.state)
  const canApply = applicableBatchIndexes.length > 0
  const canCancel = !!selected && ['planned', 'partial', 'blocked', 'blocked_dependency', 'blocked_data_sync', 'blocked_stage_gate', 'blocked_snapshot', 'dispatched', 'reviewing'].includes(selected.state)
  const canArchive = !!selected && ['applied', 'cancelled'].includes(selected.state)
  const lastPullAt = String(planDetail?.last_pull_at || selected?.last_pull_at || '')
  const lastPull = (planDetail?.last_pull_result || selected?.last_pull_result || {}) as Record<string, number>
  const pulledDecisions = Number(lastPull.approved || 0) + Number(lastPull.rejected || 0) + Number(lastPull.needs_revision || 0)
  const archiveState = selected?.state === 'archived' ? 'archived' : canArchive ? 'pending' : 'not_ready'
  const recommendedAction = dashboard?.guidance?.primary_action?.action || ''
  return <>
    <PageTitle eyebrow="选择性送审" title="审核计划" actions={<button className="icon-button" title="刷新计划" onClick={refreshDashboard}><RefreshCw size={18}/></button>}/>
    <div className="plan-builder" id="plan-builder"><label><span>阶段</span><select value={stage} onChange={e => setStage(e.target.value)}>{Object.entries(STAGE_LABELS).filter(([key]) => key !== 'B11_cross_chapter_merge').map(([key,label]) => <option key={key} value={key}>{key.split('_')[0]} · {label}</option>)}</select></label><label><span>每批条数</span><input type="number" min="1" max="500" value={batchSize} onChange={e => setBatchSize(Number(e.target.value))}/></label><button className={`primary ${recommendedAction === 'create_plan' ? 'recommended-control' : ''}`} disabled={!canCreatePlan} onClick={createPlan}><Search size={16}/>{stageReadiness && stageFinished(stageReadiness.state) ? '已完成' : '预演计划'}</button></div>
    {(!scope.source || !scope.chapter) && <div className="gate-warning"><ShieldCheck size={17}/><span><strong>审核范围尚未锁定</strong><small>先在“史籍拆解”完成来源登记和篇章拆分，再从顶部明确选择史籍与篇章。</small></span></div>}
    {stageReadiness?.blocker && <div className="gate-warning"><ShieldCheck size={17}/><span><strong>阶段门尚未满足</strong><small>{stageReadiness.blocker}</small></span></div>}
    {!reviewers.length && <div className="gate-warning"><ShieldCheck size={17}/><span><strong>当前数据库的审核人白名单为空</strong><small>请由管理员前往“生产配置”，从当前飞书租户添加已有成员；白名单为空时不能推送。</small></span></div>}
    {capabilities && !capabilities.feishu_available && <div className="gate-warning"><PlugZap size={17}/><span><strong>飞书远程操作当前不可用</strong><small>{capabilities.feishu_reasons.join('；')}。本地回写、归档和取消仍可使用。</small></span></div>}
    {stageReadiness && stageFinished(stageReadiness.state) && <div className="pull-status completed"><CheckCircle2 size={17}/><span><strong>该阶段已经完成</strong><small>无需重复创建审核计划；如需更正，请从历史与回滚处理原审核事件。</small></span></div>}
    <div className="review-layout">
      <div className="table-wrap review-plan-list"><table><thead><tr><th>计划</th><th>阶段</th><th>对象</th><th>批次进度</th><th>业务状态</th><th>归档</th></tr></thead><tbody>{plans.map(plan => <tr key={plan.plan_id} className={selected?.plan_id === plan.plan_id ? 'selected' : ''} onClick={() => setSelected(plan)}><td><strong>{plan.plan_id}</strong><small>{formatTime(plan.created_at)}</small></td><td>{plan.stage.split('_')[0]} · {STAGE_LABELS[plan.stage] || plan.object_type}</td><td>{plan.object_count.toLocaleString()}</td><td>{plan.completed_batches}/{plan.batch_count}</td><td><span className={`status ${plan.business_state || plan.state}`}>{stateLabel(plan.business_state || plan.state)}</span></td><td><span className={`archive-badge ${plan.state === 'archived' ? 'archived' : ['applied', 'cancelled'].includes(plan.state) ? 'pending' : 'not-ready'}`}>{plan.state === 'archived' ? '已归档' : ['applied', 'cancelled'].includes(plan.state) ? '待归档' : '未到归档'}</span></td></tr>)}</tbody></table>{!plans.length && <Empty text="当前范围尚无审核计划"/>}</div>
      <section className="editor-panel">{selected ? <>
        <div className="panel-head"><div><span>计划操作</span><h2>{selected.plan_id}</h2></div><span className={`status ${selected.state}`}>{stateLabel(selected.state)}</span></div>
        <div className="form-grid"><label><span>批次选择</span><input value={batches} onChange={e => setBatches(e.target.value)} placeholder="留空为全部，例 1,3,5-7"/></label><label><span>审核人</span><select value={reviewer} onChange={e => setReviewer(e.target.value)}><option value="">请选择审核人</option>{reviewers.map(item => <option value={item.open_id} key={item.open_id}>{item.name}</option>)}</select></label></div>
        <div className="batch-tools"><button className="secondary compact-text" disabled={!unfinishedBatchIndexes.length} onClick={selectUnfinished}>选择未完成</button><button className="secondary compact-text" onClick={() => setBatches('')}>清空（默认全部）</button><span>{selectedBatchIndexes.size ? `已选 ${selectedBatchIndexes.size} 批` : '当前操作全部批次'}</span></div>
        <div className="batch-strip">{planDetail?.batches?.map((batch: any) => <button key={batch.index} title={`${batch.batch_id} · ${stateLabel(batch.state)}`} aria-pressed={selectedBatchIndexes.has(batch.index)} className={selectedBatchIndexes.has(batch.index) ? 'active' : ''} onClick={() => toggleBatch(batch.index)}>第 {batch.index} 批 · {batch.objects?.length || 0} 条</button>)}</div>
        <div className={`pull-status ${lastPullAt ? 'completed' : ''}`}>
          <RefreshCw size={17}/><span><strong>{lastPullAt ? `最近拉取：${formatTime(lastPullAt)}` : '尚未拉取飞书审核结果'}</strong><small>{lastPullAt ? `本次读取 ${pulledDecisions} 条完整决定；${Number(lastPull.incomplete || 0)} 条尚未填写完整；${Number(lastPull.conflicts || 0)} 条冲突` : '点击“拉取”后，这里会保留执行时间和结果；即使没有新决定也会显示。'}</small></span>
        </div>
        <div className={`archive-status ${archiveState} ${recommendedAction === 'archive' ? 'recommended-control' : ''}`}>
          <Archive size={17}/><span><strong>{archiveState === 'archived' ? '该审核计划已归档' : archiveState === 'pending' ? '该审核计划尚未归档' : '当前流程尚未到归档阶段'}</strong><small>{archiveState === 'archived' ? '计划已完成生命周期收口，审核历史仍保存在本地。' : archiveState === 'pending' ? `当前业务状态为“${stateLabel(selected.state)}”；归档后计划将标记为只读历史记录。` : selected.state === 'review_completed' ? '审核决定已拉取但尚未回写；必须先回写审定内容，不能直接归档。' : '完成审核回写或取消计划后，才可执行归档。'}</small></span>{archiveState === 'pending' && <button className="secondary compact-text" disabled={!!actionBusy} onClick={() => action('archive','归档本地计划')}>归档计划</button>}
        </div>
        {actionBusy && <div className="review-action-progress"><Loader2 className="spin" size={17}/><span>{actionBusy === 'dispatch' ? '正在连接飞书并执行送审前检查，请勿重复点击' : '正在读取计划并生成预演结果'}</span></div>}
        <div className="action-grid">
          <button className={`primary ${recommendedAction === 'dispatch' ? 'recommended-control' : ''}`} disabled={!capabilities?.feishu_available || !canDispatch || !reviewer || !!actionBusy} title={!capabilities?.feishu_available ? '飞书远程能力当前不可用' : !reviewer ? '请先选择审核人' : '推送审核批次'} onClick={() => action('dispatch','推送审核批次')}>{actionBusy === 'dispatch' ? <Loader2 className="spin" size={16}/> : <Send size={16}/>} {actionBusy === 'dispatch' ? '正在预检飞书' : '推送'}</button>
          <button className={`secondary ${recommendedAction === 'refresh' ? 'recommended-control' : ''}`} disabled={!capabilities?.feishu_available || !canRefresh || !!actionBusy} onClick={() => action('refresh','拉取审核决定')}><RefreshCw className={actionBusy === 'refresh' ? 'spin' : ''} size={16}/>{actionBusy === 'refresh' ? '正在拉取' : '拉取'}</button>
          <button className={`secondary ${recommendedAction === 'apply' ? 'recommended-control' : ''}`} disabled={!canApply || !!actionBusy} onClick={() => action('apply','回写审定内容')}><CheckCircle2 size={16}/>{actionBusy === 'apply' ? '正在预演' : '回写'}</button>
          <button className="secondary" disabled={!capabilities?.feishu_available || !canRefresh || !!actionBusy} onClick={() => action('finalize','拉取并回写审核批次')}><CheckCircle2 size={16}/>{actionBusy === 'finalize' ? '正在预演' : '拉取并回写'}</button>
        </div>
        <div className="danger-actions"><button disabled={!canCancel} onClick={() => action('cancel','取消审核计划')}><XCircle size={16}/>取消计划</button></div>
      </> : <Empty text="选择一个计划查看批次和操作"/>}</section>
    </div>
    <section className="section-block b11-panel" id="b11"><div className="section-heading"><div><h2>B11 跨篇章实体归并</h2><p>单篇章且候选为零时，登记不适用证据</p></div></div>
      {!b10Completed && <div className="gate-warning"><ShieldCheck size={17}/><span><strong>尚不能登记</strong><small>先完成 B10 术语审核与回写，再检查 B11 候选是否确实为零。</small></span></div>}
      <div className="form-grid"><label><span>不适用理由</span><input value={b11Reason} disabled={b11Finished} onChange={e => setB11Reason(e.target.value)}/></label><button className="secondary" disabled={!b10Completed || b11Finished || !dashboard?.readiness?.scope.chapter_id || !b11Reason.trim()} onClick={() => requestPreview('登记 B11 不适用', '/maintenance/stage-waive/preview', '/maintenance/stage-waive/execute', { ...scope, stage: 'B11_cross_chapter_merge', chapter_id: dashboard?.readiness?.scope.chapter_id || '', reason: b11Reason, keep_completed_batches: 1, completed_retention_days: 30, model_run_retention_days: 90, event_id: '' })}><ShieldCheck size={16}/>{b11Finished ? '已登记' : '预演登记'}</button></div>
    </section>
    <section className="section-block revision-panel" id="revisions"><div className="section-heading"><div><h2>需修订对象</h2><p>从飞书拉取 needs_revision 后在此修订并重新送审</p></div><button className="icon-button" title="刷新修订队列" onClick={loadRevisions}><RefreshCw size={16}/></button></div>
      <div className="review-layout"><div className="plain-list">{revisions.map(row => <button key={row.queue_id} onClick={() => selectRevision(row)}><span><strong>{row.object_type} · {row.object_id}</strong><small>{row.pipeline_stage} · {row.review_comments}</small></span><em>{row.review_sync_status || '待修订'}</em></button>)}{!revisions.length && <Empty text="暂无需修订对象"/>}</div>{selectedRevision && <div className="editor-panel"><label><span>修订说明</span><textarea rows={3} value={revisionNote} onChange={e => setRevisionNote(e.target.value)}/></label><label><span>业务字段（JSON）</span><textarea rows={10} value={revisionFields} onChange={e => setRevisionFields(e.target.value)} spellCheck={false}/></label><label><span>正文</span><textarea rows={8} value={revisionBody} onChange={e => setRevisionBody(e.target.value)}/></label><div className="action-grid"><button className="primary" disabled={!revisionNote.trim() || selectedRevision.review_sync_status === 'revised'} onClick={reviseSelected}>完成修订</button><button className="secondary" disabled={selectedRevision.review_sync_status !== 'revised'} onClick={() => requestPreview('创建重新送审计划', `/review-revisions/${selectedRevision.queue_id}/resubmit-preview`, `/review-revisions/${selectedRevision.queue_id}/resubmit`, { note: revisionNote, field_updates: {}, body: null })}>重新送审</button></div></div>}</div>
    </section>
  </>
}

function SubmissionsPage({ requestPreview, setNotice, embedded = false }: CommonProps & { embedded?: boolean }) {
  const [contributors, setContributors] = useState<Contributor[]>([])
  const [rows, setRows] = useState<Submission[]>([])
  const [selected, setSelected] = useState<Submission | null>(null)
  const [displayName, setDisplayName] = useState('')
  const [inviteUrl, setInviteUrl] = useState('')
  const [reviewer, setReviewer] = useState('admin')
  const [decisionNote, setDecisionNote] = useState('')
  const [submissionEvents, setSubmissionEvents] = useState<Array<Record<string, any>>>([])

  const refresh = useCallback(async () => {
    const [people, submissions, operator] = await Promise.all([
      api<Contributor[]>('/contributors'), api<Submission[]>('/submissions'), api<{ name: string }>('/operator'),
    ])
    setReviewer(current => current === 'admin' ? operator.name : current)
    setContributors(people)
    setRows(submissions)
    setSelected(current => current ? submissions.find(row => row.submission_id === current.submission_id) || null : null)
  }, [])
  useEffect(() => {
    const update = () => refresh().catch(error => setNotice({ kind: 'error', text: error.message }))
    update()
    window.addEventListener('gigahistoria:data-changed', update)
    return () => window.removeEventListener('gigahistoria:data-changed', update)
  }, [refresh, setNotice])

  const createContributor = async () => {
    try {
      const result = await post<Contributor>('/contributors', { display_name: displayName })
      setInviteUrl(`${window.location.origin}${result.access_path}`)
      setDisplayName('')
      await refresh()
    } catch (error) { setNotice({ kind: 'error', text: error instanceof Error ? error.message : String(error) }) }
  }
  const selectSubmission = async (row: Submission) => {
    setSelected(row)
    try {
      setSubmissionEvents(await api<Array<Record<string, any>>>(`/submissions/${row.submission_id}/events`))
    } catch { setSubmissionEvents([]) }
  }
  const disableContributor = async (id: string) => {
    if (!window.confirm('确认停用这个贡献者入口？')) return
    try { await post(`/contributors/${id}/disable`); await refresh() }
    catch (error) { setNotice({ kind: 'error', text: error instanceof Error ? error.message : String(error) }) }
  }
  const copyInvite = async () => {
    try {
      if (navigator.clipboard) await navigator.clipboard.writeText(inviteUrl)
      else {
        const field = document.createElement('textarea')
        field.value = inviteUrl
        field.style.position = 'fixed'
        field.style.opacity = '0'
        document.body.appendChild(field)
        field.select()
        if (!document.execCommand('copy')) throw new Error('copy unavailable')
        field.remove()
      }
      setNotice({ kind: 'ok', text: '贡献者链接已复制' })
    } catch { setNotice({ kind: 'error', text: '复制失败，请选中链接后手动复制' }) }
  }
  const decision = (action: 'accept' | 'reject') => {
    if (!selected) return
    requestPreview(
      action === 'accept' ? '接收远程原始语料' : '驳回远程原始语料',
      `/submissions/${selected.submission_id}/${action}-preview`,
      `/submissions/${selected.submission_id}/${action}`,
      { reviewer, decision_note: decisionNote },
    )
  }
  const purge = () => {
    if (!selected) return
    requestPreview(
      '彻底删除上传文件（不可恢复）',
      `/submissions/${selected.submission_id}/purge-preview`,
      `/submissions/${selected.submission_id}/purge`,
      { reviewer, decision_note: decisionNote || '彻底删除上传文件' },
    )
  }
  const canPurge = !!selected && ['removed', 'rejected', 'withdrawn', 'machine_check_failed'].includes(selected.status)

  return <>
    {!embedded && <PageTitle
      eyebrow="统一入口与候选管理"
      title="史料录入"
      actions={<button className="icon-button" title="刷新" onClick={refresh}><RefreshCw size={18}/></button>}
    />}
    {embedded && <div className="section-heading ingestion-channel-heading"><div><h2>外部协作入口与录入总账</h2><p>为外部贡献者创建独立入口；下方总账汇总管理员和外部提交，统一检查、接收或驳回</p></div><button className="icon-button" title="刷新" onClick={refresh}><RefreshCw size={18}/></button></div>}
    <section className="contributor-band">
      <label><span>贡献者名称</span><input value={displayName} maxLength={80} onChange={e => setDisplayName(e.target.value)}/></label>
      <button className="primary" disabled={!displayName.trim()} onClick={createContributor}><UserPlus size={16}/>创建入口</button>
      {inviteUrl && <div className="invite-output"><input readOnly value={inviteUrl}/><button className="icon-button" title="复制链接" onClick={copyInvite}><Copy size={16}/></button></div>}
    </section>
    <div className="submission-admin-layout">
      <div>
        <section className="section-block contributor-list"><div className="section-heading"><h2>贡献者</h2></div>{contributors.map(person => <div key={person.contributor_id}><span><strong>{person.display_name}</strong><small>{person.contributor_id} · {person.last_used_at || '尚未使用'}</small></span><span className={`status ${person.status}`}>{person.status}</span><button className="icon-button compact" disabled={person.status !== 'active'} title="停用" onClick={() => disableContributor(person.contributor_id)}><Ban size={15}/></button></div>)}{!contributors.length && <Empty text="尚未创建贡献者入口"/>}</section>
        <div className="table-wrap"><table><thead><tr><th>提交</th><th>史料</th><th>文件</th><th>状态</th><th>时间</th></tr></thead><tbody>{rows.map(row => <tr key={row.submission_id} className={selected?.submission_id === row.submission_id ? 'selected' : ''} onClick={() => selectSubmission(row)}><td><strong>{row.submission_id}</strong><small>{row.contributor_id === 'LOCAL_ADMIN' ? '管理员录入' : row.contributor_id}</small></td><td>{String(row.metadata.title || '-')}</td><td>{row.original_name}<small>{row.status === 'purged' ? '内容已清除' : `${(row.file_size / 1024).toFixed(1)} KB`}</small></td><td><span className={`status ${row.status}`}>{stateLabel(row.status)}</span></td><td>{formatTime(row.submitted_at)}</td></tr>)}</tbody></table>{!rows.length && <Empty text="暂无录入记录"/>}</div>
      </div>
      <section className="editor-panel">{selected ? <>
        <div className="panel-head"><div><span>提交检查</span><h2>{String(selected.metadata.title || selected.original_name || selected.submission_id)}</h2></div><span className={`status ${selected.status}`}>{stateLabel(selected.status)}</span></div>
        {selected.status === 'purged' ? <div className="registration-status completed"><Trash2 size={18}/><span><strong>上传内容已彻底删除</strong><small>原件、解析信息、哈希和该提交的内容快照均已清除；这里只保留提交编号、处理状态和时间用于审计。</small></span></div> : <div className="submission-facts"><div><span>原文件</span><strong>{selected.original_name}</strong></div><div><span>SHA-256</span><strong>{selected.file_hash}</strong></div><div><span>病毒扫描</span><strong>{String(selected.checks.defender?.status || '-')}</strong></div><div><span>文本提取</span><strong>{String(selected.checks.extraction?.status || '-')} · {Number(selected.checks.extraction?.characters || 0).toLocaleString()} 字</strong></div><div><span>含拉丁字母</span><strong>{selected.checks.extraction?.contains_latin ? '是' : '否'}</strong></div></div>}
        {selected.status === 'accepted' && <div className="registration-status completed"><CheckCircle2 size={18}/><span><strong>已进入史籍拆解候选区</strong><small>尚未创建 Source 或导入批次；请到“史籍拆解”决定正式批次和是否标记为核心基础史籍。</small></span></div>}
        {selected.status === 'pending_acceptance' && <div className="gate-warning"><ShieldCheck size={17}/><span><strong>接收不等于正式导入</strong><small>确认接收只保存候选正文、登记记录和人工确认元数据；正式书目与业务对象在“史籍拆解”确认批次时创建。</small></span></div>}
        {selected.status === 'accepted' && <div className="gate-warning"><ShieldCheck size={17}/><span><strong>当前不能彻底删除</strong><small>请先到“史籍拆解”对该材料执行“预演移除候选”，解除候选登记后再返回此页。</small></span></div>}
        <label><span>处理人</span><input value={reviewer} onChange={e => setReviewer(e.target.value)}/></label>
        <label><span>处理意见</span><textarea value={decisionNote} maxLength={2000} onChange={e => setDecisionNote(e.target.value)}/></label>
        <div className="action-grid"><button className="primary" disabled={selected.status !== 'pending_acceptance'} onClick={() => decision('accept')}><CheckCircle2 size={16}/>预演接收</button><button className="secondary" disabled={!['pending_acceptance','machine_check_failed'].includes(selected.status)} onClick={() => decision('reject')}><XCircle size={16}/>预演驳回</button></div>
        {canPurge && <div className="purge-actions"><strong>不可恢复操作</strong><small>确认后删除上传原件和该提交的内容快照，仅保留无正文审计记录。</small><button className="danger full" onClick={purge}><Trash2 size={16}/>预演彻底删除上传文件</button></div>}
        {!!submissionEvents.length && <div className="submission-timeline"><strong>录入事件</strong>{submissionEvents.map(event => <div key={event.event_seq}><span>{stateLabel(String(event.to_status || event.event_type))}</span><small>{formatTime(String(event.created_at || ''))} · {String(event.actor || '系统')}</small></div>)}</div>}
      </> : <Empty text="选择一条提交查看检查结果"/>}</section>
    </div>
  </>
}

function HistoryPage({ requestPreview, setNotice }: CommonProps) {
  const [rows, setRows] = useState<Array<Record<string, any>>>([])
  const [snapshots, setSnapshots] = useState<Array<Record<string, any>>>([])
  const loadHistory = useCallback(async () => {
    try {
      const [history, audits] = await Promise.all([
        api<Array<Record<string, any>>>('/history?limit=200'),
        api<Array<Record<string, any>>>('/audit-snapshots?limit=200'),
      ])
      setRows(history)
      setSnapshots(audits)
    } catch (error) { setNotice({ kind: 'error', text: error instanceof Error ? error.message : String(error) }) }
  }, [setNotice])
  useEffect(() => { loadHistory() }, [loadHistory])
  return <>
    <PageTitle eyebrow="本地永久记录" title="历史与回滚" actions={<button className="icon-button" title="刷新历史" onClick={loadHistory}><RefreshCw size={18}/></button>}/>
    <section className="section-block"><div className="section-heading"><div><h2>审核事件</h2><p>飞书决定回写后的本地永久记录</p></div></div><div className="table-wrap"><table><thead><tr><th>事件</th><th>对象</th><th>决定</th><th>审核人</th><th>时间</th><th></th></tr></thead><tbody>{rows.map((row, index) => <tr key={row.event_id || index}><td><strong>{row.event_id || '-'}</strong><small>{row.rolled_back ? `已回滚 · ${formatTime(row.rolled_back_at)}` : row.event_type || row.action || 'review'}</small></td><td>{row.object_type || '-'}<small>{row.object_id || row.queue_id || '-'}</small></td><td><span className={`status ${row.human_decision || row.decision || ''}`}>{row.human_decision || row.decision || '-'}</span></td><td>{row.reviewer_id || '-'}</td><td>{formatTime(row.applied_at || row.reviewed_at)}</td><td><button className="icon-button compact" title={row.rolled_back ? '该事件已回滚' : '预演回滚'} disabled={!row.event_id || !!row.rolled_back} onClick={() => requestPreview('回滚审核事件', '/maintenance/rollback/preview', '/maintenance/rollback/execute', { source: '', chapter: '', event_id: row.event_id, keep_completed_batches: 1, completed_retention_days: 30, model_run_retention_days: 90 })}><RotateCcw size={16}/></button></td></tr>)}</tbody></table>{!rows.length && <Empty text="暂无本地审核历史"/>}</div></section>
    <section className="section-block"><div className="section-heading"><div><h2>运行快照</h2><p>每次可视化作业执行前后自动留存，可用于核对数据变化</p></div></div><div className="table-wrap"><table><thead><tr><th>运行</th><th>步骤</th><th>本地对象</th><th>变化</th><th>时间</th></tr></thead><tbody>{snapshots.map((row, index) => <tr key={`${row.path}-${index}`}><td><strong>{row.run_id}</strong><small>{row.operation || '-'}</small></td><td>{row.step}</td><td>{Number(row.objects || 0).toLocaleString()}</td><td><small>新增 {row.created || 0} · 修改 {row.changed || 0} · 删除 {row.deleted || 0}</small></td><td>{formatTime(row.captured_at)}</td></tr>)}</tbody></table>{!snapshots.length && <Empty text="执行首个可视化作业后将自动生成快照"/>}</div></section>
  </>
}

function SafetyRecoveryPage({ requestPreview, setNotice }: Pick<CommonProps, 'requestPreview' | 'setNotice'>) {
  const [identity, setIdentity] = useState<OperatorIdentity | null>(null)
  const [systemConfig, setSystemConfig] = useState<SystemConfiguration | null>(null)
  const [backupRoot, setBackupRoot] = useState('')
  const [restoreBackupPath, setRestoreBackupPath] = useState('')
  const [restoreDestination, setRestoreDestination] = useState('')
  const [supportRoot, setSupportRoot] = useState('')
  const [loading, setLoading] = useState(true)

  useEffect(() => {
    let active = true
    Promise.all([
      api<OperatorIdentity>('/operator'),
      api<SystemConfiguration>('/system/configuration'),
    ]).then(([currentIdentity, currentConfig]) => {
      if (!active) return
      setIdentity(currentIdentity)
      setSystemConfig(currentConfig)
      setBackupRoot(currentConfig.recommended_backup_root)
      setSupportRoot(currentConfig.recommended_backup_root)
    }).catch(error => {
      if (active) setNotice({ kind: 'error', text: error instanceof Error ? error.message : String(error) })
    }).finally(() => { if (active) setLoading(false) })
    return () => { active = false }
  }, [setNotice])

  const isAdmin = identity?.actor_role === 'admin'
  return <>
    <PageTitle eyebrow="系统设置" title="安全与恢复"/>
    <section className="registration-panel system-instance-panel">
      <div className="section-heading"><div><h2>保护范围</h2><p>完整备份用于数据恢复；脱敏诊断包仅用于排查故障，不能恢复业务数据</p></div></div>
      {systemConfig ? <div className="system-facts">
        <div><span>当前数据库</span><strong>{systemConfig.current.database_home}</strong><em className={`status ${systemConfig.current.database_check.valid ? 'completed' : 'failed'}`}>{systemConfig.current.database_check.valid ? '可备份' : '异常'}</em></div>
        <div><span>默认外部目录</span><strong>{systemConfig.recommended_backup_root}</strong><em>不得位于当前数据库内部</em></div>
      </div> : <Empty text={loading ? '正在读取安全配置' : '无法读取安全配置'}/>}
    </section>
    {!loading && !isAdmin && <div className="gate-warning"><ShieldCheck size={17}/><span><strong>安全与恢复操作仅限管理员</strong><small>当前账号可以查看保护范围，但不能生成诊断包、创建备份或恢复副本。</small></span></div>}
    {isAdmin && <section className="registration-panel">
      <div className="section-heading"><div><h2>完整备份与副本恢复</h2><p>备份保存完整业务数据；恢复只创建经过校验的新目录，不覆盖当前实例</p></div></div>
      <div className="registration-fields system-config-fields">
        <label className="wide"><span>备份存放目录</span><input value={backupRoot} onChange={event => setBackupRoot(event.target.value)} placeholder="D:\Gigahistoria Backups"/></label>
        <button className="primary" disabled={!backupRoot.trim()} onClick={() => requestPreview('创建完整数据库备份', '/system/backup/preview', '/system/backup/execute', { destination_root: backupRoot.trim() })}><Database size={16}/>预演备份</button>
      </div>
      <div className="registration-fields system-config-fields">
        <label className="wide"><span>已有备份目录</span><input value={restoreBackupPath} onChange={event => setRestoreBackupPath(event.target.value)} placeholder="...\Gigahistoria-backup-YYYYMMDD..."/></label>
        <label className="wide"><span>新副本目录</span><input value={restoreDestination} onChange={event => setRestoreDestination(event.target.value)} placeholder="D:\Gigahistoria-Restored"/></label>
        <button className="secondary" disabled={!restoreBackupPath.trim() || !restoreDestination.trim()} onClick={() => requestPreview('恢复为新的数据库副本', '/system/restore/preview', '/system/restore/execute', { backup_path: restoreBackupPath.trim(), destination: restoreDestination.trim() })}><RotateCcw size={16}/>预演恢复</button>
      </div>
      <div className="configuration-gate"><ShieldCheck size={18}/><span><strong>恢复完成后不会自动切换</strong><small>Doctor 校验通过后新副本才会出现；随后前往“生产配置”，把新目录设为下次启动数据库并重启服务。</small></span></div>
    </section>}
    {isAdmin && <section className="registration-panel">
      <div className="section-heading"><div><h2>脱敏诊断包</h2><p>仅在报告故障时生成；不包含史料正文、访问令牌或模型密钥</p></div></div>
      <div className="registration-fields system-config-fields"><label className="wide"><span>输出目录</span><input value={supportRoot} onChange={event => setSupportRoot(event.target.value)} placeholder="D:\Gigahistoria Backups"/></label><button className="secondary" disabled={!supportRoot.trim()} onClick={() => requestPreview('生成脱敏诊断包', '/system/support-bundle/preview', '/system/support-bundle/execute', { destination_root: supportRoot.trim() })}><FileSearch size={16}/>预演生成</button></div>
    </section>}
  </>
}

function SystemPage({ scope, dashboard, capabilities, requestPreview, setNotice }: CommonProps) {
  const [validation, setValidation] = useState<{ valid: boolean; output: string } | null>(null)
  const [validating, setValidating] = useState(false)
  const [feishuValidation, setFeishuValidation] = useState<Record<string, any> | null>(null)
  const [checkingFeishu, setCheckingFeishu] = useState(false)
  const [systemConfig, setSystemConfig] = useState<SystemConfiguration | null>(null)
  const [databaseHome, setDatabaseHome] = useState('')
  const [feishuMode, setFeishuMode] = useState<'disabled' | 'lark_cli'>('lark_cli')
  const [feishuConfigPath, setFeishuConfigPath] = useState('')
  const [loadingSystem, setLoadingSystem] = useState(false)
  const [keepBatches, setKeepBatches] = useState(1)
  const [batchDays, setBatchDays] = useState(30)
  const [modelDays, setModelDays] = useState(90)
  const [identity, setIdentity] = useState<OperatorIdentity | null>(null)
  const [operators, setOperators] = useState<OperatorAccount[]>([])
  const [operatorName, setOperatorName] = useState('')
  const [operatorRole, setOperatorRole] = useState('operator')
  const [operatorInvite, setOperatorInvite] = useState('')
  const [configuredReviewers, setConfiguredReviewers] = useState<Reviewer[]>([])
  const [reviewerQuery, setReviewerQuery] = useState('')
  const [reviewerResults, setReviewerResults] = useState<Reviewer[]>([])
  const [reviewBaseUrl, setReviewBaseUrl] = useState('')
  const loadSystemConfiguration = useCallback(async () => {
    setLoadingSystem(true)
    try {
      const value = await api<SystemConfiguration>('/system/configuration')
      setSystemConfig(value)
      setDatabaseHome(value.next_start.database_home)
      setFeishuMode(value.next_start.feishu_mode)
      setFeishuConfigPath(value.next_start.feishu_config_path)
    } catch (error) {
      setNotice({ kind: 'error', text: error instanceof Error ? error.message : String(error) })
    } finally { setLoadingSystem(false) }
  }, [setNotice])
  useEffect(() => { loadSystemConfiguration() }, [loadSystemConfiguration])
  const loadOperators = useCallback(async () => {
    try {
      const current = await api<OperatorIdentity>('/operator')
      setIdentity(current)
      if (current.actor_role === 'admin') {
        const [accounts, reviewerRows] = await Promise.all([
          api<OperatorAccount[]>('/operators'), api<Reviewer[]>('/reviewers'),
        ])
        setOperators(accounts)
        setConfiguredReviewers(reviewerRows)
      } else {
        setOperators([])
        setConfiguredReviewers([])
      }
    } catch (error) {
      setNotice({ kind: 'error', text: error instanceof Error ? error.message : String(error) })
    }
  }, [setNotice])
  useEffect(() => { loadOperators() }, [loadOperators])
  const createOperator = async () => {
    try {
      const created = await post<OperatorAccount>('/operators', { display_name: operatorName.trim(), role: operatorRole })
      setOperatorInvite(`${window.location.origin}${created.access_path}`)
      setOperatorName('')
      await loadOperators()
      setNotice({ kind: 'ok', text: '具名访问链接已创建；令牌只显示在当前结果中' })
    } catch (error) { setNotice({ kind: 'error', text: error instanceof Error ? error.message : String(error) }) }
  }
  const disableOperator = async (operatorId: string) => {
    try { await post(`/operators/${operatorId}/disable`); await loadOperators(); setNotice({ kind: 'ok', text: '账号已停用' }) }
    catch (error) { setNotice({ kind: 'error', text: error instanceof Error ? error.message : String(error) }) }
  }
  const searchReviewers = async () => {
    try { setReviewerResults(await api<Reviewer[]>(`/reviewers/search?query=${encodeURIComponent(reviewerQuery.trim())}`)) }
    catch (error) { setNotice({ kind: 'error', text: error instanceof Error ? error.message : String(error) }) }
  }
  const addReviewer = async (reviewer: Reviewer) => {
    try { await post('/reviewers', reviewer); await loadOperators(); setReviewerResults([]); setReviewerQuery(''); setNotice({ kind: 'ok', text: '已有飞书成员已加入当前数据库的审核人白名单' }) }
    catch (error) { setNotice({ kind: 'error', text: error instanceof Error ? error.message : String(error) }) }
  }
  const removeReviewer = async (openId: string) => {
    try { await post(`/reviewers/${openId}/disable`); await loadOperators(); setNotice({ kind: 'ok', text: '该成员已从当前审核人白名单停用' }) }
    catch (error) { setNotice({ kind: 'error', text: error instanceof Error ? error.message : String(error) }) }
  }
  const validate = async () => {
    if (validating) return
    setValidating(true)
    try { setValidation(await post('/validation/local')); setNotice({ kind: 'ok', text: '本地完整性检查已完成' }) }
    catch (error) { setNotice({ kind: 'error', text: error instanceof Error ? error.message : String(error) }) }
    finally { setValidating(false) }
  }
  const validateFeishu = async () => {
    if (checkingFeishu) return
    setCheckingFeishu(true)
    try { setFeishuValidation(await post('/validation/feishu')); setNotice({ kind: 'ok', text: '飞书审核工作台检查已完成' }) }
    catch (error) { setNotice({ kind: 'error', text: error instanceof Error ? error.message : String(error) }) }
    finally { setCheckingFeishu(false) }
  }
  const maintenancePayload = { ...scope, event_id: '', keep_completed_batches: keepBatches, completed_retention_days: batchDays, model_run_retention_days: modelDays }
  const packageReady = dashboard?.readiness?.stages.some(row => row.stage === 'P1_package_delivery' && stageFinished(row.state)) || false
  const statusTotal = Object.values(dashboard?.review_statuses || {}).reduce((sum, count) => sum + count, 0)
  const publishedComplete = statusTotal > 0 && Number(dashboard?.review_statuses.published || 0) === statusTotal
  const saveDatabaseLocation = () => requestPreview(
    '保存数据库位置',
    '/system/database-configuration/preview',
    '/system/database-configuration/execute',
    { database_home: databaseHome.trim() },
  )
  const saveFeishuConfiguration = () => requestPreview(
    '保存飞书审核连接',
    '/system/configuration/preview',
    '/system/configuration/execute',
    {
      database_home: systemConfig?.next_start.database_home || systemConfig?.current.database_home || '',
      feishu_mode: feishuMode,
      feishu_config_path: feishuMode === 'lark_cli' ? feishuConfigPath.trim() : '',
    },
  )
  return <>
    <PageTitle eyebrow="系统设置" title="生产配置"/>
    <section className="registration-panel">
      <div className="section-heading"><div><h2>本地访问账号</h2><p>当前身份：{identity ? `${identity.actor_name} · ${identity.actor_role}` : '读取中'}</p></div></div>
      {identity?.actor_role === 'admin' ? <>
        <div className="registration-fields"><label><span>显示名称</span><input value={operatorName} onChange={event => setOperatorName(event.target.value)} placeholder="同事姓名"/></label><label><span>角色</span><select value={operatorRole} onChange={event => setOperatorRole(event.target.value)}><option value="operator">操作员</option><option value="review_manager">审核管理员</option><option value="viewer">只读查看</option></select></label><button className="primary" disabled={!operatorName.trim()} onClick={createOperator}><Plus size={16}/>创建访问链接</button></div>
        {operatorInvite && <div className="configuration-gate"><ShieldCheck size={18}/><span><strong>访问链接仅显示本次</strong><small>{operatorInvite}</small></span></div>}
        <div className="plain-list">{operators.map(row => <div key={row.operator_id}><span><strong>{row.display_name}</strong><small>{row.role} · {row.last_used_at ? `最近使用 ${formatTime(row.last_used_at)}` : '尚未使用'}</small></span><em className={`status ${row.status}`}>{row.status}</em><button className="icon-button compact" title="停用账号" disabled={row.status !== 'active'} onClick={() => disableOperator(row.operator_id)}><Ban size={15}/></button></div>)}</div>
      </> : <div className="gate-warning"><ShieldCheck size={17}/><span><strong>账号管理仅限管理员</strong><small>当前角色仍可使用其授权范围内的页面和操作。</small></span></div>}
    </section>
    {identity?.actor_role === 'admin' && <section className="registration-panel">
      <div className="section-heading"><div><h2>审核人白名单</h2><p>从当前已授权飞书租户添加已经存在且已激活的成员；这里不会创建飞书账号</p></div></div>
      <div className="registration-fields"><label className="wide"><span>飞书成员姓名或关键词</span><input value={reviewerQuery} onChange={event => setReviewerQuery(event.target.value)} placeholder="搜索已有飞书成员"/></label><button className="secondary" disabled={!reviewerQuery.trim()} onClick={searchReviewers}><Search size={16}/>查找成员</button></div>
      {!!reviewerResults.length && <div className="plain-list">{reviewerResults.map(row => <div key={row.open_id}><span><strong>{row.name}</strong><small>{row.open_id}</small></span><button className="secondary compact-text" disabled={configuredReviewers.some(item => item.open_id === row.open_id)} onClick={() => addReviewer(row)}>{configuredReviewers.some(item => item.open_id === row.open_id) ? '已添加' : '添加'}</button></div>)}</div>}
      <div className="reviewer-whitelist">
        {!!configuredReviewers.length && <div className="reviewer-whitelist-head"><span>审核人</span><span>审核人 ID</span><span>操作</span></div>}
        {configuredReviewers.map(row => <div className="reviewer-whitelist-row" key={row.open_id}><strong>{row.name}</strong><code title={row.open_id}>{row.open_id}</code><button className="danger compact-text" onClick={() => removeReviewer(row.open_id)}>从白名单停用</button></div>)}
        {!configuredReviewers.length && <Empty text="当前数据库的审核人白名单为空"/>}
      </div>
    </section>}
    <section className="registration-panel system-instance-panel">
      <div className="section-heading"><div><h2>数据库位置</h2><p>当前服务继续使用现有数据库；保存新位置后，重启服务才会切换</p></div><button className="icon-button" title="重新读取数据库位置" disabled={loadingSystem} onClick={loadSystemConfiguration}><RefreshCw className={loadingSystem ? 'spin' : ''} size={17}/></button></div>
      {systemConfig ? <div className="system-facts">
        <div><span>当前数据库位置</span><strong>{systemConfig.current.database_home}</strong><em className={`status ${systemConfig.current.database_check.valid ? 'completed' : 'failed'}`}>{systemConfig.current.database_check.valid ? '正在使用' : '异常'}</em></div>
        <div><span>控制库</span><strong>{systemConfig.current.control_db}</strong><em>{formatBytes(systemConfig.current.control_db_bytes)}</em></div>
        <div><span>磁盘剩余</span><strong>{formatBytes(systemConfig.current.database_check.free_bytes)}</strong><em className={`status ${systemConfig.current.database_writable ? 'completed' : 'failed'}`}>{systemConfig.current.database_writable ? '可写' : '只读'}</em></div>
      </div> : <Empty text="正在读取实例状态"/>}
      <div className="registration-fields system-config-fields"><label className="wide"><span>修改位置</span><input value={databaseHome} onChange={event => setDatabaseHome(event.target.value)} placeholder="D:\\你的数据库目录"/></label><button className="primary" disabled={!databaseHome.trim()} onClick={saveDatabaseLocation}><CheckCircle2 size={16}/>保存</button></div>
      <div className="configuration-gate"><ShieldCheck size={18}/><span><strong>重启服务后生效</strong><small>保存只修改本机启动路径，不移动、复制或删除当前数据库；当前会话不会切换。</small></span></div>
      {!!systemConfig?.next_start.recent_databases.length && <div className="plain-list">{systemConfig.next_start.recent_databases.map(path => <div key={path}><span><strong>{path}</strong><small>本机最近连接的数据库</small></span><button className="secondary compact-text" onClick={() => setDatabaseHome(path)}>设为下次启动</button></div>)}</div>}
    </section>
    {identity?.actor_role === 'admin' && <section className="registration-panel">
      <div className="section-heading"><div><h2>飞书审核工作台向导</h2><p>粘贴 Base 或 Wiki 链接，自动发现并核对三张审核表</p></div></div>
      <div className="registration-fields system-config-fields"><label className="wide"><span>审核工作台链接</span><input value={reviewBaseUrl} onChange={event => setReviewBaseUrl(event.target.value)} placeholder="https://...feishu.cn/base/... 或 /wiki/..."/></label><button className="primary" disabled={!reviewBaseUrl.trim()} onClick={() => requestPreview('配置飞书审核工作台', '/system/feishu-wizard/preview', '/system/feishu-wizard/execute', { base_url: reviewBaseUrl.trim() })}><PlugZap size={16}/>发现并校验</button></div>
      <div className="configuration-gate"><ShieldCheck size={18}/><span><strong>向导只读取飞书结构</strong><small>不会创建、删除或修改飞书表；确认后只在本地保存映射，并在重启操作台后启用。</small></span></div>
    </section>}
    <section className="registration-panel">
      <div className="section-heading"><div><h2>飞书审核连接</h2><p>业务数据保存在本地；飞书只承载 ReviewQueue、ReviewBatch 和 ModelRun</p></div></div>
      {systemConfig ? <div className="system-facts">
        <div><span>当前模式</span><strong>{systemConfig.current.feishu_mode === 'disabled' ? '离线试用' : 'lark-cli'}</strong><em className={`status ${systemConfig.current.feishu_check.valid ? 'completed' : 'blocked'}`}>{systemConfig.current.feishu_check.valid ? '映射完整' : '待配置'}</em></div>
        <div><span>映射文件</span><strong>{systemConfig.current.feishu_config_path}</strong><em>{systemConfig.current.feishu_check.valid ? '可读取' : systemConfig.current.feishu_check.errors.join('；')}</em></div>
        <div><span>lark-cli</span><strong>{systemConfig.lark_cli.installed ? '已安装' : '未安装'}</strong><em className={`status ${systemConfig.lark_cli.authenticated ? 'completed' : 'blocked'}`}>{systemConfig.lark_cli.authenticated ? `${systemConfig.lark_cli.user_name || systemConfig.lark_cli.identity} 已授权` : '未授权'}</em></div>
        <div><span>审核表映射</span><strong>{systemConfig.current.feishu_check.configured_tables.join('、') || '无'}</strong><em>{systemConfig.current.feishu_check.configured_tables.length}/3</em></div>
        <div><span>权限范围</span><strong>{systemConfig.lark_cli.missing_scopes.length ? `缺少 ${systemConfig.lark_cli.missing_scopes.join('、')}` : '所需权限已具备'}</strong><em>{systemConfig.lark_cli.status}</em></div>
      </div> : <Empty text="正在读取飞书连接状态"/>}
      {identity?.actor_role === 'admin' && <><div className="registration-fields system-config-fields"><label><span>审核模式</span><select value={feishuMode} onChange={event => setFeishuMode(event.target.value as 'disabled' | 'lark_cli')}><option value="disabled">离线试用</option><option value="lark_cli">飞书审核工作台</option></select></label><label className="wide"><span>飞书表映射 JSON</span><input disabled={feishuMode === 'disabled'} value={feishuConfigPath} onChange={event => setFeishuConfigPath(event.target.value)} placeholder="D:\\配置\\feishu_tables.json"/></label><button className="secondary" disabled={feishuMode === 'lark_cli' && !feishuConfigPath.trim()} onClick={saveFeishuConfiguration}><CheckCircle2 size={16}/>保存连接</button></div><div className="configuration-gate"><ShieldCheck size={18}/><span><strong>连接设置同样在重启后生效</strong><small>飞书连接与数据库位置分别保存；修改连接不会采用“修改位置”输入框中的未保存内容。</small></span></div></>}
    </section>
    <div className="operation-list">
      <Operation icon={ShieldCheck} title="本地完整性检查" meta="字段、链接、状态和目录规则" count={validation ? (validation.valid ? '通过' : '有问题') : '未检查'} action={validating ? '检查中' : '立即检查'} disabled={validating} onClick={validate}/>
      <Operation icon={Database} title="飞书工作台预检" meta="ReviewQueue、ReviewBatch、ModelRun 字段合同" count={feishuValidation ? (feishuValidation.valid ? '通过' : '有问题') : '未检查'} action={checkingFeishu ? '检查中' : capabilities?.feishu_available ? '立即检查' : '当前不可用'} disabled={checkingFeishu || !capabilities?.feishu_available} onClick={validateFeishu}/>
      <Operation icon={CheckCircle2} title="发布当前范围" meta="仅发布已满足完整阶段门禁的对象" count={publishedComplete ? '已全部发布' : packageReady ? '可以发布' : '等待 P1'} action={publishedComplete ? '已发布' : packageReady ? '预演发布' : '等待 P1'} disabled={!scope.source || !scope.chapter || !packageReady || publishedComplete} onClick={() => requestPreview('发布当前范围', '/maintenance/publish/preview', '/maintenance/publish/execute', maintenancePayload)}/>
      <Operation icon={Archive} title="压缩飞书工作台" meta="保留待审核和最近完成批次，本地历史不删除" count="待预演" action={capabilities?.feishu_available ? '预演清理' : '当前不可用'} disabled={!capabilities?.feishu_available} onClick={() => requestPreview('压缩飞书审核工作台', '/maintenance/compact/preview', '/maintenance/compact/execute', maintenancePayload)}/>
    </div>
    <section className="registration-panel"><div className="section-heading"><div><h2>工作台保留策略</h2><p>清理前仍会进行预演和本地历史完整性检查</p></div></div><div className="registration-fields"><label><span>保留最近完成批次</span><input type="number" min="0" value={keepBatches} onChange={e => setKeepBatches(Number(e.target.value))}/></label><label><span>ReviewBatch 保留天数</span><input type="number" min="0" value={batchDays} onChange={e => setBatchDays(Number(e.target.value))}/></label><label><span>ModelRun 保留天数</span><input type="number" min="0" value={modelDays} onChange={e => setModelDays(Number(e.target.value))}/></label></div></section>
    {validation && <section className="validation-output"><div><strong>{validation.valid ? '检查通过' : '发现问题'}</strong><span className={`status ${validation.valid ? 'completed' : 'failed'}`}>{validation.valid ? 'VALID' : 'INVALID'}</span></div><pre>{validation.output || '无额外输出'}</pre></section>}
    {feishuValidation && <section className="validation-output"><div><strong>{feishuValidation.valid ? '飞书合同通过' : '飞书合同存在问题'}</strong><span className={`status ${feishuValidation.valid ? 'completed' : 'failed'}`}>{feishuValidation.valid ? 'VALID' : 'INVALID'}</span></div><pre>{JSON.stringify(feishuValidation.tables, null, 2)}</pre></section>}
  </>
}

function ConfirmDialog({ preview, busy, onCancel, onConfirm }: { preview: PendingPreview; busy: boolean; onCancel: () => void; onConfirm: () => void }) {
  const rows = useMemo(() => flattenPreview(preview.result), [preview.result])
  const blocked = preview.result.can_execute === false
  return <div className="modal-backdrop"><div className="modal" role="dialog" aria-modal="true"><div className="modal-head"><div><span>预演确认</span><h2>{preview.title}</h2></div><button className="icon-button" title="关闭" onClick={onCancel}><X size={18}/></button></div>
    <div className="impact"><strong>{preview.impact_count.toLocaleString()}</strong><span>{String(preview.result.impact_unit || '预计影响数量')}</span></div>
    <div className="preview-table">{rows.map(([key,value]) => <div key={key}><span>{key}</span><strong>{value}</strong></div>)}</div>
    <div className="preview-meta"><span>预演授权有效至 {preview.expires_at}</span><span>授权标识 ···{preview.preview_token.slice(-6)}</span></div>
    <div className="modal-actions"><button className="secondary" onClick={onCancel}>取消</button><button className="primary" disabled={busy || blocked} onClick={onConfirm}>{busy ? <Loader2 className="spin" size={16}/> : <Play size={16}/>} {blocked ? '存在安全阻断' : '确认执行'}</button></div>
  </div></div>
}

function flattenPreview(result: Record<string, unknown>): Array<[string, string]> {
  const priority = ['can_execute', 'blocked', 'blocking_reasons', 'impact_count', 'counts', 'warnings', 'errors', 'scope', 'batches']
  return Object.entries(result)
    .sort(([left], [right]) => {
      const leftIndex = priority.indexOf(left); const rightIndex = priority.indexOf(right)
      return (leftIndex < 0 ? priority.length : leftIndex) - (rightIndex < 0 ? priority.length : rightIndex)
    })
    .slice(0, 24)
    .map(([key, value]) => [key, typeof value === 'object' ? JSON.stringify(value) : String(value)])
}

function JobDrawer({ job, onClose, onRefresh }: { job: Job; onClose: () => void; onRefresh: () => void }) {
  return <div className="drawer"><div className="drawer-head"><div><span>后台作业</span><h2>{job.operation}</h2></div><button className="icon-button" title="关闭" onClick={onClose}><X size={18}/></button></div>
    <div className="job-summary"><span className={`status ${job.state}`}>{stateLabel(job.state)}</span><code>{job.job_id}</code><button className="icon-button compact" title="刷新" onClick={onRefresh}><RefreshCw size={15}/></button></div>
    <div className="event-log">{job.events?.map(event => <div key={event.event_seq} className={event.level}><time>{event.created_at.slice(11)}</time><span>{event.message}</span></div>)}{!job.events?.length && <Empty text="等待作业日志"/>}</div>
    {job.error && <div className="job-error">{job.error}</div>}
    {Object.keys(job.result || {}).length > 0 && <pre>{JSON.stringify(job.result, null, 2)}</pre>}
  </div>
}

function Empty({ text }: { text: string }) { return <div className="empty"><Database size={21}/><span>{text}</span></div> }

export default App
