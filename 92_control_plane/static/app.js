const state = { user: null, csrf: '', catalog: [], jobs: [], users: [] }
const $ = id => document.getElementById(id)

function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>'"]/g, char => ({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[char]))
}

async function api(path, options = {}) {
  const headers = {'Content-Type': 'application/json', ...(options.headers || {})}
  if (state.csrf && (options.method || 'GET') !== 'GET') headers['X-CSRF-Token'] = state.csrf
  const response = await fetch(`/api${path}`, {...options, headers, credentials: 'same-origin'})
  const data = response.headers.get('content-type')?.includes('application/json') ? await response.json() : await response.text()
  if (!response.ok) throw new Error(data.detail || data || `HTTP ${response.status}`)
  return data
}

function notice(text, error = false) {
  const node = $('notice'); node.textContent = text; node.className = `notice${error ? ' error' : ''}`; node.hidden = false
  window.setTimeout(() => { node.hidden = true }, 5000)
}

function showApp(user) {
  state.user = user; state.csrf = user.csrf_token
  $('login-view').hidden = true; $('app-view').hidden = false
  $('identity').textContent = `${user.display_name} · ${user.role}`
  $('users-tab').hidden = user.role !== 'admin'
}

async function loadAll() {
  const [catalog, jobs] = await Promise.all([api('/catalog'), api('/jobs')])
  state.catalog = catalog; state.jobs = jobs
  if (state.user.role === 'admin') state.users = await api('/users')
  renderCatalog(); renderJobs(); renderUsers()
}

function renderCatalog() {
  $('operation').innerHTML = state.catalog.map(row => `<option value="${escapeHtml(row.operation)}">${escapeHtml(row.label)}</option>`).join('')
  renderOperationMeta()
}

function renderOperationMeta() {
  const item = state.catalog.find(row => row.operation === $('operation').value)
  $('operation-meta').innerHTML = item ? `<span class="pill ${item.risk}">${escapeHtml(item.risk)}</span><span class="pill">${item.writes_local ? '写入本机' : '只读'}</span><span class="pill">${item.requires_local_approval ? '需本机批准' : '自动领取'}</span>` : ''
}

function renderJobs() {
  $('job-count').textContent = `${state.jobs.length} 条`
  $('jobs-body').innerHTML = state.jobs.map(job => {
    const approve = state.user.role === 'admin' && job.state === 'awaiting_cloud_approval' ? `<button class="approve" data-action="approve" data-id="${job.job_id}">批准</button>` : ''
    const cancel = ['awaiting_cloud_approval','approved'].includes(job.state) && (state.user.role === 'admin' || job.created_by === state.user.user_id) ? `<button class="cancel" data-action="cancel" data-id="${job.job_id}">取消</button>` : ''
    return `<tr><td><strong>${escapeHtml(job.job_id)}</strong><small>${new Date(job.created_at).toLocaleString()}</small></td><td>${escapeHtml(job.operation)}</td><td><span class="pill ${escapeHtml(job.risk)}">${escapeHtml(job.risk)}</span></td><td><span class="state ${escapeHtml(job.state)}">${escapeHtml(job.state)}</span>${job.error ? `<small>${escapeHtml(job.error)}</small>` : ''}</td><td><div class="actions">${approve}${cancel}</div></td></tr>`
  }).join('') || '<tr><td colspan="5">暂无任务</td></tr>'
}

function renderUsers() {
  if (state.user?.role !== 'admin') return
  $('users-body').innerHTML = state.users.map(user => `<tr><td><strong>${escapeHtml(user.display_name)}</strong><small>${escapeHtml(user.user_id)}</small></td><td>${escapeHtml(user.email)}</td><td>${escapeHtml(user.role)}</td><td><span class="state">${user.active ? 'active' : 'disabled'}</span></td><td><div class="actions">${user.active && user.user_id !== state.user.user_id ? `<button class="cancel" data-user-disable="${user.user_id}">停用</button>` : ''}</div></td></tr>`).join('')
}

$('login-form').addEventListener('submit', async event => {
  event.preventDefault(); $('login-error').textContent = ''
  try {
    const data = await api('/auth/login', {method:'POST', body:JSON.stringify({email:$('login-email').value, password:$('login-password').value})})
    showApp(data.user); await loadAll()
  } catch (error) { $('login-error').textContent = error.message }
})

$('logout').addEventListener('click', async () => { try { await api('/auth/logout', {method:'POST', body:'{}'}) } finally { location.reload() } })
$('refresh').addEventListener('click', () => loadAll().catch(error => notice(error.message, true)))
$('operation').addEventListener('change', renderOperationMeta)
$('create-job').addEventListener('click', async () => {
  try {
    const payload = JSON.parse($('payload').value)
    await api('/jobs', {method:'POST', body:JSON.stringify({operation:$('operation').value, payload})})
    notice('任务已创建'); await loadAll()
  } catch (error) { notice(error.message, true) }
})

$('jobs-body').addEventListener('click', async event => {
  const button = event.target.closest('button[data-action]'); if (!button) return
  try { await api(`/jobs/${button.dataset.id}/${button.dataset.action}`, {method:'POST', body:'{}'}); notice('任务状态已更新'); await loadAll() }
  catch (error) { notice(error.message, true) }
})

document.querySelectorAll('.tabs button').forEach(button => button.addEventListener('click', () => {
  document.querySelectorAll('.tabs button').forEach(item => item.classList.toggle('active', item === button))
  $('jobs-view').hidden = button.dataset.view !== 'jobs'; $('users-view').hidden = button.dataset.view !== 'users'
}))

$('user-form').addEventListener('submit', async event => {
  event.preventDefault()
  try {
    await api('/users', {method:'POST', body:JSON.stringify({email:$('user-email').value, display_name:$('user-name').value, role:$('user-role').value, password:$('user-password').value})})
    event.target.reset(); notice('用户已创建'); await loadAll()
  } catch (error) { notice(error.message, true) }
})

$('users-body').addEventListener('click', async event => {
  const button = event.target.closest('button[data-user-disable]'); if (!button) return
  if (!window.confirm('确认停用这个用户？其现有登录会话将立即失效。')) return
  try { await api(`/users/${button.dataset.userDisable}/disable`, {method:'POST', body:'{}'}); notice('用户已停用'); await loadAll() }
  catch (error) { notice(error.message, true) }
})

api('/auth/status').then(status => {
  if (!status.authenticated) return
  showApp(status.user); return loadAll()
}).catch(() => { $('login-view').hidden = false })
