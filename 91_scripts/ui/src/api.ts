const params = new URLSearchParams(window.location.search)
const incomingToken = params.get('token')
const contributorMode = window.location.pathname.startsWith('/submit')
if (incomingToken) {
  sessionStorage.setItem(contributorMode ? 'gigahistoria-contributor-token' : 'gigahistoria-token', incomingToken)
  history.replaceState({}, '', window.location.pathname)
}

const token = sessionStorage.getItem('gigahistoria-token') || ''
const contributorToken = sessionStorage.getItem('gigahistoria-contributor-token') || ''

async function request<T>(path: string, options: RequestInit, headers: Record<string, string>): Promise<T> {
  const response = await fetch(path, { ...options, headers: { ...headers, ...(options.headers || {}) } })
  const data = await response.json().catch(() => ({}))
  if (!response.ok) throw new Error(data.detail || `请求失败 (${response.status})`)
  return data as T
}

export function api<T>(path: string, options: RequestInit = {}): Promise<T> {
  return request<T>(`/api${path}`, options, {
    'Content-Type': 'application/json',
    'X-Session-Token': token,
  })
}

export const post = <T>(path: string, body: unknown = {}) =>
  api<T>(path, { method: 'POST', body: JSON.stringify(body) })

export const contributorApi = <T>(path: string, options: RequestInit = {}) =>
  request<T>(`/api/contributor${path}`, options, { 'X-Contributor-Token': contributorToken })

export const contributorPost = <T>(path: string, body: unknown = {}) =>
  contributorApi<T>(path, {
    method: 'POST',
    body: JSON.stringify(body),
    headers: { 'Content-Type': 'application/json' },
  })

export const uploadSubmission = <T>(form: FormData) =>
  contributorApi<T>('/submissions', { method: 'POST', body: form })
