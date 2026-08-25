const params = new URLSearchParams(window.location.search)
const incomingToken = params.get('token')
const contributorMode = window.location.pathname.startsWith('/submit')
if (incomingToken) {
  sessionStorage.setItem(contributorMode ? 'gigahistoria-contributor-token' : 'gigahistoria-token', incomingToken)
  history.replaceState({}, '', window.location.pathname)
}

const token = sessionStorage.getItem('gigahistoria-token') || ''
const contributorToken = sessionStorage.getItem('gigahistoria-contributor-token') || ''

export class ApiError extends Error {
  status: number

  constructor(message: string, status: number) {
    super(message)
    this.name = 'ApiError'
    this.status = status
  }
}

async function request<T>(path: string, options: RequestInit, headers: Record<string, string>): Promise<T> {
  let response: Response
  try {
    response = await fetch(path, { ...options, headers: { ...headers, ...(options.headers || {}) } })
  } catch (error) {
    throw new ApiError(
      '无法连接本地后台服务。请确认操作台仍在运行，重启后使用新的登录链接再重试；尚未成功的文件不会写入数据库。',
      0,
    )
  }
  const data = await response.json().catch(() => ({}))
  if (!response.ok) {
    if (!contributorMode && (response.status === 401 || response.status === 429)) {
      sessionStorage.removeItem('gigahistoria-token')
      window.dispatchEvent(new CustomEvent('gigahistoria:auth-expired', {
        detail: { status: response.status, message: data.detail || '' },
      }))
    }
    throw new ApiError(data.detail || `请求失败 (${response.status})`, response.status)
  }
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

export const uploadSource = <T>(form: FormData) =>
  request<T>('/api/source-uploads', { method: 'POST', body: form }, {
    'X-Session-Token': token,
  })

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
