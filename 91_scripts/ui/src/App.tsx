import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  Archive, BookOpen, Boxes, CheckCircle2, ChevronRight, CircleGauge,
  ClipboardCheck, Clock3, Database, FileSearch, History, Layers3, Loader2,
  ListTree, Menu, Play, RefreshCw, RotateCcw, Search, Send, Settings2, ShieldCheck,
  Ban, Copy, FileUp, Sparkles, UserPlus, X, XCircle,
} from 'lucide-react'
import { api, post } from './api'
import type { Chapter, Contributor, Dashboard, EvidenceScope, Job, Plan, Preview, Source, Submission } from './types'

type Page = 'overview' | 'generate' | 'evidence' | 'review' | 'submissions' | 'history' | 'system'
type PendingPreview = Preview & { title: string; executePath: string; payload: Record<string, unknown> }

const NAV: Array<{ id: Page; label: string; icon: typeof CircleGauge }> = [
  { id: 'overview', label: '流程总览', icon: CircleGauge },
  { id: 'generate', label: '本地生成', icon: Sparkles },
  { id: 'evidence', label: '证据索引', icon: FileSearch },
  { id: 'review', label: '审核计划', icon: ClipboardCheck },
  { id: 'submissions', label: '语料提交', icon: FileUp },
  { id: 'history', label: '历史与回滚', icon: History },
  { id: 'system', label: '系统维护', icon: Settings2 },
]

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
}

function stateLabel(value: string) { return STATE_LABELS[value] || value || '未知' }
function formatTime(value?: string) { return value ? value.replace('T', ' ').slice(0, 19) : '-' }

function App() {
  const [page, setPage] = useState<Page>('overview')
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

  const refreshJobs = useCallback(async () => {
    try { setJobs(await api<Job[]>('/jobs')) } catch { /* surfaced by health requests */ }
  }, [])

  const refreshDashboard = useCallback(async () => {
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
  }, [source, chapter])

  useEffect(() => {
    api<Source[]>('/scopes/sources').then(rows => {
      setSources(rows)
      if (rows.length) setSource(current => current || rows[0].title)
    }).catch(error => setNotice({ kind: 'error', text: error.message }))
    refreshJobs()
  }, [refreshJobs])

  useEffect(() => {
    if (!source) return
    api<Chapter[]>(`/scopes/chapters?source=${encodeURIComponent(source)}`).then(rows => {
      setChapters(rows)
      setChapter(current => rows.some(row => row.title === current) ? current : (rows[0]?.title || ''))
    }).catch(error => setNotice({ kind: 'error', text: error.message }))
  }, [source])

  useEffect(() => { if (source) refreshDashboard().catch(error => setNotice({ kind: 'error', text: error.message })) }, [source, chapter, refreshDashboard])
  useEffect(() => {
    const timer = window.setInterval(() => {
      refreshJobs()
      if (selectedJob && ['queued', 'running'].includes(selectedJob.state)) {
        api<Job>(`/jobs/${selectedJob.job_id}`).then(setSelectedJob).catch(() => undefined)
      }
    }, 1800)
    return () => window.clearInterval(timer)
  }, [refreshJobs, selectedJob])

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
  const pageProps = { scope, dashboard, requestPreview, setNotice, refreshDashboard }

  return <div className="app-shell">
    <aside className={mobileNav ? 'sidebar open' : 'sidebar'}>
      <div className="brand"><div className="brand-mark">G</div><div><strong>Gigahistoria</strong><span>史料工作流控制台</span></div></div>
      <nav>{NAV.map(item => <button key={item.id} className={page === item.id ? 'nav-item active' : 'nav-item'} onClick={() => { setPage(item.id); setMobileNav(false) }}>
        <item.icon size={18}/><span>{item.label}</span>
      </button>)}</nav>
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

      <section className="workspace">
        {page === 'overview' && <Overview {...pageProps} jobs={jobs} setSelectedJob={setSelectedJob}/>} 
        {page === 'generate' && <Generation {...pageProps}/>} 
        {page === 'evidence' && <Evidence {...pageProps}/>} 
        {page === 'review' && <Reviews {...pageProps}/>} 
        {page === 'submissions' && <SubmissionsPage {...pageProps}/>} 
        {page === 'history' && <HistoryPage {...pageProps}/>} 
        {page === 'system' && <SystemPage {...pageProps}/>} 
      </section>
    </main>

    {pending && <ConfirmDialog preview={pending} busy={busy} onCancel={() => setPending(null)} onConfirm={executePending}/>} 
    {selectedJob && <JobDrawer job={selectedJob} onClose={() => setSelectedJob(null)} onRefresh={() => api<Job>(`/jobs/${selectedJob.job_id}`).then(setSelectedJob)}/>} 
    {busy && !pending && <div className="busy-indicator"><Loader2 className="spin" size={18}/>正在预演</div>}
    {dashboardBusy && !busy && <div className="busy-indicator"><Loader2 className="spin" size={18}/>正在加载范围</div>}
  </div>
}

type CommonProps = {
  scope: { source: string; chapter: string }
  dashboard: Dashboard | null
  requestPreview: (title: string, previewPath: string, executePath: string, payload: Record<string, unknown>) => Promise<void>
  setNotice: (notice: { kind: 'ok' | 'error'; text: string } | null) => void
  refreshDashboard: () => Promise<void>
}

function PageTitle({ eyebrow, title, actions }: { eyebrow: string; title: string; actions?: React.ReactNode }) {
  return <div className="page-title"><div><span>{eyebrow}</span><h1>{title}</h1></div>{actions}</div>
}

function Overview({ dashboard, jobs, setSelectedJob }: CommonProps & { jobs: Job[]; setSelectedJob: (job: Job) => void }) {
  const total = Object.values(dashboard?.counts || {}).reduce((sum, count) => sum + count, 0)
  return <>
    <PageTitle eyebrow="当前工作范围" title="流程总览"/>
    <div className="metrics">
      <Metric label="本地对象" value={total}/><Metric label="审核计划" value={dashboard?.plans.length || 0}/>
      <Metric label="证据范围" value={dashboard?.evidence_scopes.length || 0}/><Metric label="近期作业" value={jobs.length}/>
    </div>
    <section className="section-block"><div className="section-heading"><div><h2>B1-B11 阶段</h2><p>本地生成、人工审核和回写状态</p></div></div>
      <div className="stage-grid">{dashboard?.stages.map(stage => <div className="stage-cell" key={stage.stage}>
        <div><b>{stage.stage.split('_')[0]}</b><span className={`status ${stage.state}`}>{stateLabel(stage.state)}</span></div>
        <strong>{STAGE_LABELS[stage.stage] || stage.object_type}</strong><small>{stage.object_count.toLocaleString()} 个对象</small>
        {stage.batch_count > 0 && <div className="progress"><i style={{ width: `${stage.batch_count ? (stage.completed_batches / stage.batch_count) * 100 : 0}%` }}/></div>}
      </div>)}</div>
    </section>
    <div className="two-columns">
      <section className="section-block"><div className="section-heading"><h2>对象分布</h2></div><div className="count-list">{Object.entries(dashboard?.counts || {}).sort((a,b) => b[1]-a[1]).map(([key,value]) => <div key={key}><span>{key}</span><strong>{value.toLocaleString()}</strong></div>)}</div></section>
      <section className="section-block"><div className="section-heading"><h2>最近作业</h2></div><div className="plain-list">{jobs.slice(0,7).map(job => <button key={job.job_id} onClick={() => setSelectedJob(job)}><span className={`job-dot ${job.state}`}/><span><strong>{job.operation}</strong><small>{formatTime(job.created_at)}</small></span><em>{stateLabel(job.state)}</em></button>)}{!jobs.length && <Empty text="暂无作业"/>}</div></section>
    </div>
  </>
}

function Metric({ label, value }: { label: string; value: number }) { return <div className="metric"><span>{label}</span><strong>{value.toLocaleString()}</strong></div> }

function Generation({ scope, dashboard, requestPreview }: CommonProps) {
  const [limit, setLimit] = useState('')
  const payload = { ...scope, limit: limit ? Number(limit) : null }
  return <>
    <PageTitle eyebrow="生成与拆分" title="本地生成"/>
    <div className="form-band"><label><span>处理上限</span><input type="number" min="1" placeholder="不限" value={limit} onChange={e => setLimit(e.target.value)}/></label><div className="scope-readout"><BookOpen size={17}/><span>{scope.source || '未选择'} / {scope.chapter || '全部篇章'}</span></div></div>
    <div className="operation-list">
      <Operation icon={Database} title="登记原始来源" meta="IngestionBatch、Source" count={sumTypes(dashboard, ['ingestion_batch','source'])} action="预演登记" onClick={() => requestPreview('登记原始来源', '/generation/bootstrap/preview', '/generation/bootstrap/execute', payload)}/>
      <Operation icon={Layers3} title="基础可追溯层" meta="SourceFile、Chapter、Segment、CorpusSegment" count={sumTypes(dashboard, ['source_file','chapter','segment','corpus_segment'])} action="预演生成" onClick={() => requestPreview('生成基础可追溯层', '/generation/traceability/preview', '/generation/traceability/execute', payload)}/>
      <Operation icon={Boxes} title="语义对象层" meta="Element、Entity、Relation、Term、ExternalCharacter" count={sumTypes(dashboard, ['element','entity','relation','term','external_character'])} action="预演生成" onClick={() => requestPreview('生成语义对象层', '/generation/semantic/preview', '/generation/semantic/execute', payload)}/>
    </div>
  </>
}

function sumTypes(dashboard: Dashboard | null, types: string[]) { return types.reduce((sum, key) => sum + (dashboard?.counts[key] || 0), 0) }

function Operation({ icon: Icon, title, meta, count, action, onClick, disabled = false }: { icon: typeof Layers3; title: string; meta: string; count: number; action: string; onClick: () => void; disabled?: boolean }) {
  return <div className="operation-row"><div className="operation-icon"><Icon size={22}/></div><div><h3>{title}</h3><p>{meta}</p></div><strong>{count.toLocaleString()}</strong><button className="primary" disabled={disabled} onClick={onClick}><Search size={16}/>{action}</button></div>
}

function Evidence({ scope, dashboard, requestPreview, setNotice }: CommonProps) {
  const [selected, setSelected] = useState<EvidenceScope | null>(null)
  const [definitionText, setDefinitionText] = useState(() => JSON.stringify({
    name: '新证据范围', target: scope,
    sources: [{ source: '史记集解', chapters: [scope.chapter || '*'], required: true }],
  }, null, 2))
  const [threshold, setThreshold] = useState(0.18)
  const scopes = dashboard?.evidence_scopes || []
  const previewDefinition = () => {
    try { return requestPreview('创建 EvidenceScope', '/evidence-scopes/preview', '/evidence-scopes/execute', { definition: JSON.parse(definitionText) }) }
    catch { setNotice({ kind: 'error', text: 'EvidenceScope JSON 格式无效' }); return Promise.resolve() }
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
        <div className="action-stack">
          <button onClick={() => evidenceAction('corpus-prepare', '准备 Evidence 句级语料', selected)}><ListTree size={17}/><span><strong>准备句级语料</strong><small>重拆范围内 Segment，并检查旧快照与已审记录</small></span><ChevronRight size={17}/></button>
          <button onClick={() => evidenceAction('index', '构建不可变证据快照', selected)}><Database size={17}/><span><strong>构建索引快照</strong><small>核对来源篇章覆盖后写入快照</small></span><ChevronRight size={17}/></button>
          <button disabled={!selected.latest_complete} onClick={() => evidenceAction('candidates', '生成 Evidence 候选', selected)}><Search size={17}/><span><strong>生成候选</strong><small>仅使用当前完整快照</small></span><ChevronRight size={17}/></button>
          <button disabled={!selected.latest_complete} onClick={() => evidenceAction('assessment', '生成 ConfidenceAssessment', selected)}><ShieldCheck size={17}/><span><strong>置信评估</strong><small>读取同快照已批准 Evidence</small></span><ChevronRight size={17}/></button>
          <button disabled={!selected.latest_complete} onClick={() => evidenceAction('package', '生成 PackageManifest', selected)}><Archive size={17}/><span><strong>生成交付包</strong><small>汇总已审定对象和证据</small></span><ChevronRight size={17}/></button>
          <button disabled={!selected.latest_snapshot_id} onClick={() => evidenceAction('hash-migrate', '迁移旧 Evidence 快照哈希', selected)}><RefreshCw size={17}/><span><strong>迁移旧快照哈希</strong><small>仅用于旧快照兼容，先复算旧哈希再迁移</small></span><ChevronRight size={17}/></button>
        </div>
      </> : <>
        <div className="panel-head"><div><span>范围定义</span><h2>新建 EvidenceScope</h2></div></div>
        <label className="code-field"><span>JSON 定义</span><textarea value={definitionText} onChange={e => setDefinitionText(e.target.value)} spellCheck={false}/></label>
        <button className="primary full" onClick={previewDefinition}><Search size={16}/>预演并核对覆盖</button>
      </>}</section>
    </div>
  </>
}

function Reviews({ scope, dashboard, requestPreview, setNotice, refreshDashboard }: CommonProps) {
  const [stage, setStage] = useState('B1_chapter')
  const [batchSize, setBatchSize] = useState(500)
  const [selected, setSelected] = useState<Plan | null>(null)
  const [planDetail, setPlanDetail] = useState<Record<string, any> | null>(null)
  const [batches, setBatches] = useState('')
  const [reviewer, setReviewer] = useState('')
  const plans = dashboard?.plans || []

  useEffect(() => {
    if (!selected) { setPlanDetail(null); return }
    api<Record<string, any>>(`/review-plans/${selected.plan_id}`).then(setPlanDetail).catch(error => setNotice({ kind: 'error', text: error.message }))
  }, [selected, setNotice])

  const createPlan = () => requestPreview('创建本地 ReviewPlan', '/review-plans/preview', '/review-plans/execute', { stage, ...scope, batch_size: batchSize, statuses: [], limit: null, dependencies: [] })
  const action = (name: string, title: string) => selected && requestPreview(title, `/review-plans/${selected.plan_id}/${name}-preview`, `/review-plans/${selected.plan_id}/${name}`, { batches, reviewer_id: reviewer })
  const canDispatch = !!selected && ['planned', 'partial', 'blocked'].includes(selected.state)
  const canRefresh = !!selected && ['dispatched', 'reviewing', 'review_completed', 'partial'].includes(selected.state)
  const canApply = selected?.state === 'review_completed'
  const canCancel = !!selected && !['applied', 'cancelled', 'archived'].includes(selected.state)
  const canArchive = !!selected && ['applied', 'cancelled', 'review_completed'].includes(selected.state)
  return <>
    <PageTitle eyebrow="选择性送审" title="审核计划" actions={<button className="icon-button" title="刷新计划" onClick={refreshDashboard}><RefreshCw size={18}/></button>}/>
    <div className="plan-builder"><label><span>阶段</span><select value={stage} onChange={e => setStage(e.target.value)}>{Object.entries(STAGE_LABELS).filter(([key]) => key !== 'B11_cross_chapter_merge').map(([key,label]) => <option key={key} value={key}>{key.split('_')[0]} · {label}</option>)}</select></label><label><span>每批条数</span><input type="number" min="1" max="500" value={batchSize} onChange={e => setBatchSize(Number(e.target.value))}/></label><button className="primary" onClick={createPlan}><Search size={16}/>预演计划</button></div>
    <div className="review-layout">
      <div className="table-wrap"><table><thead><tr><th>计划</th><th>阶段</th><th>对象</th><th>批次进度</th><th>状态</th></tr></thead><tbody>{plans.map(plan => <tr key={plan.plan_id} className={selected?.plan_id === plan.plan_id ? 'selected' : ''} onClick={() => setSelected(plan)}><td><strong>{plan.plan_id}</strong><small>{formatTime(plan.created_at)}</small></td><td>{plan.stage.split('_')[0]} · {STAGE_LABELS[plan.stage] || plan.object_type}</td><td>{plan.object_count.toLocaleString()}</td><td>{plan.completed_batches}/{plan.batch_count}</td><td><span className={`status ${plan.state}`}>{stateLabel(plan.state)}</span></td></tr>)}</tbody></table>{!plans.length && <Empty text="当前范围尚无审核计划"/>}</div>
      <section className="editor-panel">{selected ? <>
        <div className="panel-head"><div><span>计划操作</span><h2>{selected.plan_id}</h2></div><span className={`status ${selected.state}`}>{stateLabel(selected.state)}</span></div>
        <div className="form-grid"><label><span>批次选择</span><input value={batches} onChange={e => setBatches(e.target.value)} placeholder="留空为全部，例 1,3,5-7"/></label><label><span>审核人</span><input value={reviewer} onChange={e => setReviewer(e.target.value)} placeholder="飞书 open_id，例 ou_xxx"/></label></div>
        <div className="batch-strip">{planDetail?.batches?.map((batch: any) => <button key={batch.index} title={`${batch.batch_id} · ${batch.objects?.length || 0} 条`} className={batches === String(batch.index) ? 'active' : ''} onClick={() => setBatches(String(batch.index))}>{batch.index}</button>)}</div>
        <div className="action-grid">
          <button className="primary" disabled={!canDispatch} onClick={() => action('dispatch','推送审核批次')}><Send size={16}/>推送</button>
          <button className="secondary" disabled={!canRefresh} onClick={() => action('refresh','拉取审核决定')}><RefreshCw size={16}/>拉取</button>
          <button className="secondary" disabled={!canApply} onClick={() => action('apply','回写审定内容')}><CheckCircle2 size={16}/>回写</button>
          <button className="secondary" disabled={!canRefresh} onClick={() => action('finalize','完成并收口批次')}><Archive size={16}/>收口</button>
        </div>
        <div className="danger-actions"><button disabled={!canCancel} onClick={() => action('cancel','取消审核计划')}><XCircle size={16}/>取消计划</button><button disabled={!canArchive} onClick={() => action('archive','归档本地计划')}><Archive size={16}/>归档计划</button></div>
      </> : <Empty text="选择一个计划查看批次和操作"/>}</section>
    </div>
  </>
}

function SubmissionsPage({ requestPreview, setNotice }: CommonProps) {
  const [contributors, setContributors] = useState<Contributor[]>([])
  const [rows, setRows] = useState<Submission[]>([])
  const [selected, setSelected] = useState<Submission | null>(null)
  const [displayName, setDisplayName] = useState('')
  const [inviteUrl, setInviteUrl] = useState('')
  const [reviewer, setReviewer] = useState('admin')
  const [decisionNote, setDecisionNote] = useState('')

  const refresh = async () => {
    const [people, submissions] = await Promise.all([
      api<Contributor[]>('/contributors'), api<Submission[]>('/submissions'),
    ])
    setContributors(people)
    setRows(submissions)
    setSelected(current => current ? submissions.find(row => row.submission_id === current.submission_id) || null : null)
  }
  useEffect(() => { refresh().catch(error => setNotice({ kind: 'error', text: error.message })) }, [])

  const createContributor = async () => {
    try {
      const result = await post<Contributor>('/contributors', { display_name: displayName })
      setInviteUrl(`${window.location.origin}${result.access_path}`)
      setDisplayName('')
      await refresh()
    } catch (error) { setNotice({ kind: 'error', text: error instanceof Error ? error.message : String(error) }) }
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

  return <>
    <PageTitle eyebrow="远程贡献入口" title="语料提交" actions={<button className="icon-button" title="刷新" onClick={refresh}><RefreshCw size={18}/></button>}/>
    <section className="contributor-band">
      <label><span>贡献者名称</span><input value={displayName} maxLength={80} onChange={e => setDisplayName(e.target.value)}/></label>
      <button className="primary" disabled={!displayName.trim()} onClick={createContributor}><UserPlus size={16}/>创建入口</button>
      {inviteUrl && <div className="invite-output"><input readOnly value={inviteUrl}/><button className="icon-button" title="复制链接" onClick={copyInvite}><Copy size={16}/></button></div>}
    </section>
    <div className="submission-admin-layout">
      <div>
        <section className="section-block contributor-list"><div className="section-heading"><h2>贡献者</h2></div>{contributors.map(person => <div key={person.contributor_id}><span><strong>{person.display_name}</strong><small>{person.contributor_id} · {person.last_used_at || '尚未使用'}</small></span><span className={`status ${person.status}`}>{person.status}</span><button className="icon-button compact" disabled={person.status !== 'active'} title="停用" onClick={() => disableContributor(person.contributor_id)}><Ban size={15}/></button></div>)}{!contributors.length && <Empty text="尚未创建贡献者入口"/>}</section>
        <div className="table-wrap"><table><thead><tr><th>提交</th><th>史料</th><th>文件</th><th>状态</th><th>时间</th></tr></thead><tbody>{rows.map(row => <tr key={row.submission_id} className={selected?.submission_id === row.submission_id ? 'selected' : ''} onClick={() => setSelected(row)}><td><strong>{row.submission_id}</strong><small>{row.contributor_id}</small></td><td>{String(row.metadata.title || '-')}</td><td>{row.original_name}<small>{(row.file_size / 1024).toFixed(1)} KB</small></td><td><span className={`status ${row.status}`}>{row.status}</span></td><td>{formatTime(row.submitted_at)}</td></tr>)}</tbody></table>{!rows.length && <Empty text="暂无远程提交"/>}</div>
      </div>
      <section className="editor-panel">{selected ? <>
        <div className="panel-head"><div><span>提交检查</span><h2>{String(selected.metadata.title)}</h2></div><span className={`status ${selected.status}`}>{selected.status}</span></div>
        <div className="submission-facts"><div><span>原文件</span><strong>{selected.original_name}</strong></div><div><span>SHA-256</span><strong>{selected.file_hash}</strong></div><div><span>病毒扫描</span><strong>{String(selected.checks.defender?.status || '-')}</strong></div><div><span>文本提取</span><strong>{String(selected.checks.extraction?.status || '-')} · {Number(selected.checks.extraction?.characters || 0).toLocaleString()} 字</strong></div><div><span>含拉丁字母</span><strong>{selected.checks.extraction?.contains_latin ? '是' : '否'}</strong></div></div>
        <label><span>处理人</span><input value={reviewer} onChange={e => setReviewer(e.target.value)}/></label>
        <label><span>处理意见</span><textarea value={decisionNote} maxLength={2000} onChange={e => setDecisionNote(e.target.value)}/></label>
        <div className="action-grid"><button className="primary" disabled={selected.status !== 'pending_acceptance'} onClick={() => decision('accept')}><CheckCircle2 size={16}/>预演接收</button><button className="secondary" disabled={!['pending_acceptance','machine_check_failed'].includes(selected.status)} onClick={() => decision('reject')}><XCircle size={16}/>预演驳回</button></div>
      </> : <Empty text="选择一条提交查看检查结果"/>}</section>
    </div>
  </>
}

function HistoryPage({ requestPreview }: CommonProps) {
  const [rows, setRows] = useState<Array<Record<string, any>>>([])
  useEffect(() => { api<Array<Record<string, any>>>('/history?limit=200').then(setRows) }, [])
  return <>
    <PageTitle eyebrow="本地永久记录" title="历史与回滚" actions={<button className="icon-button" title="刷新历史" onClick={() => api<Array<Record<string, any>>>('/history?limit=200').then(setRows)}><RefreshCw size={18}/></button>}/>
    <div className="table-wrap"><table><thead><tr><th>事件</th><th>对象</th><th>决定</th><th>审核人</th><th>时间</th><th></th></tr></thead><tbody>{rows.map((row, index) => <tr key={row.event_id || index}><td><strong>{row.event_id || '-'}</strong><small>{row.event_type || row.action || 'review'}</small></td><td>{row.object_type || '-'}<small>{row.object_id || row.queue_id || '-'}</small></td><td><span className={`status ${row.human_decision || row.decision || ''}`}>{row.human_decision || row.decision || '-'}</span></td><td>{row.reviewer_id || '-'}</td><td>{formatTime(row.applied_at || row.reviewed_at)}</td><td><button className="icon-button compact" title="预演回滚" disabled={!row.event_id} onClick={() => requestPreview('回滚审核事件', '/maintenance/rollback/preview', '/maintenance/rollback/execute', { source: '', chapter: '', event_id: row.event_id, keep_completed_batches: 1, completed_retention_days: 30, model_run_retention_days: 90 })}><RotateCcw size={16}/></button></td></tr>)}</tbody></table>{!rows.length && <Empty text="暂无本地审核历史"/>}</div>
  </>
}

function SystemPage({ scope, requestPreview, setNotice }: CommonProps) {
  const [validation, setValidation] = useState<{ valid: boolean; output: string } | null>(null)
  const [validating, setValidating] = useState(false)
  const validate = async () => {
    if (validating) return
    setValidating(true)
    try { setValidation(await post('/validation/local')); setNotice({ kind: 'ok', text: '本地完整性检查已完成' }) }
    catch (error) { setNotice({ kind: 'error', text: error instanceof Error ? error.message : String(error) }) }
    finally { setValidating(false) }
  }
  const maintenancePayload = { ...scope, event_id: '', keep_completed_batches: 1, completed_retention_days: 30, model_run_retention_days: 90 }
  return <>
    <PageTitle eyebrow="校验与容量管理" title="系统维护"/>
    <div className="operation-list">
      <Operation icon={ShieldCheck} title="本地完整性检查" meta="字段、链接、状态和目录规则" count={validation?.valid ? 1 : 0} action={validating ? '检查中' : '立即检查'} disabled={validating} onClick={validate}/>
      <Operation icon={CheckCircle2} title="发布当前范围" meta="仅发布已满足完整阶段门禁的对象" count={0} action="预演发布" onClick={() => requestPreview('发布当前范围', '/maintenance/publish/preview', '/maintenance/publish/execute', maintenancePayload)}/>
      <Operation icon={Archive} title="压缩飞书工作台" meta="保留待审核和最近完成批次，本地历史不删除" count={0} action="预演清理" onClick={() => requestPreview('压缩飞书审核工作台', '/maintenance/compact/preview', '/maintenance/compact/execute', maintenancePayload)}/>
    </div>
    {validation && <section className="validation-output"><div><strong>{validation.valid ? '检查通过' : '发现问题'}</strong><span className={`status ${validation.valid ? 'completed' : 'failed'}`}>{validation.valid ? 'VALID' : 'INVALID'}</span></div><pre>{validation.output || '无额外输出'}</pre></section>}
  </>
}

function ConfirmDialog({ preview, busy, onCancel, onConfirm }: { preview: PendingPreview; busy: boolean; onCancel: () => void; onConfirm: () => void }) {
  const rows = useMemo(() => flattenPreview(preview.result), [preview.result])
  const blocked = preview.result.can_execute === false
  return <div className="modal-backdrop"><div className="modal" role="dialog" aria-modal="true"><div className="modal-head"><div><span>预演确认</span><h2>{preview.title}</h2></div><button className="icon-button" title="关闭" onClick={onCancel}><X size={18}/></button></div>
    <div className="impact"><strong>{preview.impact_count.toLocaleString()}</strong><span>预计影响数量</span></div>
    <div className="preview-table">{rows.map(([key,value]) => <div key={key}><span>{key}</span><strong>{value}</strong></div>)}</div>
    <div className="preview-meta"><span>令牌有效至 {preview.expires_at}</span><code>{preview.preview_token}</code></div>
    <div className="modal-actions"><button className="secondary" onClick={onCancel}>取消</button><button className="primary" disabled={busy || blocked} onClick={onConfirm}>{busy ? <Loader2 className="spin" size={16}/> : <Play size={16}/>} {blocked ? '存在安全阻断' : '确认执行'}</button></div>
  </div></div>
}

function flattenPreview(result: Record<string, unknown>): Array<[string, string]> {
  return Object.entries(result).slice(0, 12).map(([key, value]) => [key, typeof value === 'object' ? JSON.stringify(value) : String(value)])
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
