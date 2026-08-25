import { useEffect, useState } from 'react'
import { FileText, Loader2, LogOut, RefreshCw, Send, ShieldCheck, Upload, XCircle } from 'lucide-react'
import { contributorApi, contributorPost, uploadSubmission } from './api'
import type { Contributor, Submission, SubmissionQuota } from './types'

const STATUS: Record<string, string> = {
  pending_acceptance: '待管理员接收',
  machine_check_failed: '机器检查未通过',
  accepted: '已接收',
  imported: '已正式导入',
  superseded: '已被新版本替代',
  rejected: '已驳回',
  withdrawn: '已撤回',
}

export default function SubmissionPortal() {
  const [me, setMe] = useState<Contributor | null>(null)
  const [rows, setRows] = useState<Submission[]>([])
  const [quota, setQuota] = useState<SubmissionQuota | null>(null)
  const [file, setFile] = useState<File | null>(null)
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState<{ kind: 'ok' | 'error'; text: string } | null>(null)
  const [form, setForm] = useState({
    title: '', author: '待定', dynasty_or_period: '待定', edition: '待定',
    chapter_scope: '全书', source_note: '', source_classification: 'U_待分类',
    license_type: 'unknown', copyright_confirmed: false,
  })

  const refresh = async () => {
    const [profile, submissions, quotaStatus] = await Promise.all([
      contributorApi<Contributor>('/me'), contributorApi<Submission[]>('/submissions'), contributorApi<SubmissionQuota>('/quota'),
    ])
    setMe(profile)
    setRows(submissions)
    setQuota(quotaStatus)
  }

  useEffect(() => { refresh().catch(error => setNotice({ kind: 'error', text: error.message })) }, [])

  const update = (name: string, value: string | boolean) => setForm(current => ({ ...current, [name]: value }))
  const submit = async () => {
    if (!file) { setNotice({ kind: 'error', text: '请选择原始语料文件' }); return }
    setBusy(true)
    setNotice(null)
    try {
      const body = new FormData()
      body.append('metadata_json', JSON.stringify(form))
      body.append('file', file)
      const result = await uploadSubmission<Submission>(body)
      setNotice({ kind: 'ok', text: `提交完成：${result.submission_id}` })
      setFile(null)
      setForm(current => ({ ...current, title: '', source_note: '', copyright_confirmed: false }))
      await refresh()
    } catch (error) {
      setNotice({ kind: 'error', text: error instanceof Error ? error.message : String(error) })
    } finally { setBusy(false) }
  }

  const withdraw = async (id: string) => {
    if (!window.confirm('确认撤回这条提交？')) return
    try { await contributorPost(`/submissions/${id}/withdraw`); await refresh() }
    catch (error) { setNotice({ kind: 'error', text: error instanceof Error ? error.message : String(error) }) }
  }

  return <div className="submit-shell">
    <header className="submit-header"><div><strong>Gigahistoria</strong><span>原始语料提交</span></div><div><ShieldCheck size={16}/>{me?.display_name || '身份验证中'}</div></header>
    <main className="submit-main">
      {notice && <div className={`notice ${notice.kind}`}><span>{notice.text}</span><button onClick={() => setNotice(null)}><XCircle size={16}/></button></div>}
      <div className="submit-title"><div><span>CONTRIBUTOR PORTAL</span><h1>原始语料提交</h1></div><button className="icon-button" title="刷新" onClick={() => refresh()}><RefreshCw size={17}/></button></div>
      {quota && <div className="pull-status completed"><ShieldCheck size={17}/><span><strong>今日已提交 {quota.daily_files}/{quota.daily_file_limit} 个文件</strong><small>今日容量 {(quota.daily_bytes / 1048576).toFixed(1)}/{(quota.daily_byte_limit / 1048576).toFixed(0)} MB · 隔离区总量 {(quota.total_bytes / 1048576).toFixed(1)}/{(quota.total_byte_limit / 1048576).toFixed(0)} MB</small></span></div>}
      <section className="upload-workspace">
        <div className="upload-form">
          <label><span>史料名称</span><input value={form.title} maxLength={120} onChange={e => update('title', e.target.value)}/></label>
          <div className="form-grid">
            <label><span>作者</span><input value={form.author} onChange={e => update('author', e.target.value)}/></label>
            <label><span>时代</span><input value={form.dynasty_or_period} onChange={e => update('dynasty_or_period', e.target.value)}/></label>
            <label><span>版本</span><input value={form.edition} onChange={e => update('edition', e.target.value)}/></label>
            <label><span>篇章范围</span><input value={form.chapter_scope} onChange={e => update('chapter_scope', e.target.value)}/></label>
            <label><span>史料分类</span><select value={form.source_classification} onChange={e => update('source_classification', e.target.value)}><option value="U_待分类">待管理员分类</option><option>A_正史</option><option>B_权威注疏考据</option><option>C_通鉴史论</option><option>D_文学演绎</option></select></label>
            <label><span>许可类型</span><select value={form.license_type} onChange={e => update('license_type', e.target.value)}><option value="unknown">待核定</option><option value="CC0">CC0</option><option value="CC-BY">CC BY</option><option value="public_domain">公版</option></select></label>
          </div>
          <label><span>来源与书目说明</span><textarea value={form.source_note} maxLength={2000} onChange={e => update('source_note', e.target.value)}/></label>
          <label className="file-picker"><Upload size={20}/><span>{file ? file.name : '选择 TXT、Markdown、PDF 或 DOCX'}</span><input type="file" accept=".txt,.md,.pdf,.docx" onChange={e => setFile(e.target.files?.[0] || null)}/></label>
          <label className="check-line"><input type="checkbox" checked={form.copyright_confirmed} onChange={e => update('copyright_confirmed', e.target.checked)}/><span>我确认有权提交该材料</span></label>
          <button className="primary submit-button" disabled={busy || !form.title || !file || !form.copyright_confirmed} onClick={submit}>{busy ? <Loader2 className="spin" size={17}/> : <Send size={17}/>}提交检查</button>
        </div>
        <aside className="upload-status"><h2>我的提交</h2>{rows.map(row => <div className="submission-item" key={row.submission_id}><FileText size={18}/><div><strong>{String(row.metadata.title || row.original_name)}</strong><small>{row.submission_id} · {row.submitted_at}</small><span className={`status ${row.status}`}>{STATUS[row.status] || row.status}</span></div>{['pending_acceptance','machine_check_failed'].includes(row.status) && <button className="icon-button compact" title="撤回" onClick={() => withdraw(row.submission_id)}><LogOut size={15}/></button>}</div>)}{!rows.length && <div className="submit-empty">暂无提交</div>}</aside>
      </section>
    </main>
  </div>
}
