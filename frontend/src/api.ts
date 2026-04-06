import axios from 'axios'
import type { TokenPair, SseEvent } from './types'

// ── Axios 实例（统一前缀 /api，Vite dev server 代理到 :8000）──────────
const http = axios.create({ baseURL: '/api/v1' })

// 请求拦截：自动注入 Bearer Token
http.interceptors.request.use((config) => {
  const token = localStorage.getItem('access_token')
  if (token) config.headers.Authorization = `Bearer ${token}`
  return config
})

// 响应拦截：401 → 尝试刷新 Token，失败则跳转登录
http.interceptors.response.use(
  (res) => res,
  async (err) => {
    const original = err.config
    if (err.response?.status === 401 && !original._retry) {
      original._retry = true
      const refreshToken = localStorage.getItem('refresh_token')
      if (refreshToken) {
        try {
          const { data } = await axios.post<TokenPair>('/api/v1/auth/refresh', {
            refresh_token: refreshToken,
          })
          localStorage.setItem('access_token', data.access_token)
          localStorage.setItem('refresh_token', data.refresh_token)
          original.headers.Authorization = `Bearer ${data.access_token}`
          return http(original)
        } catch {
          // refresh 失败，清除登录状态
          localStorage.removeItem('access_token')
          localStorage.removeItem('refresh_token')
          window.location.href = '/login'
        }
      }
    }
    return Promise.reject(err)
  }
)

// ── 认证 API ─────────────────────────────────────────────────────────
export async function apiLogin(username: string, password: string): Promise<TokenPair> {
  const { data } = await http.post<TokenPair>('/auth/login', { username, password })
  return data
}

export async function apiLogout(): Promise<void> {
  await http.post('/auth/logout').catch(() => {})
  localStorage.removeItem('access_token')
  localStorage.removeItem('refresh_token')
}

// ── 会话 API ─────────────────────────────────────────────────────────
export async function apiCancelSession(threadId: string): Promise<void> {
  await http.post(`/sessions/${threadId}/cancel`)
}

export async function apiResumeSession(threadId: string, hitlResponse: string) {
  const { data } = await http.post(`/sessions/${threadId}/resume`, {
    hitl_response: hitlResponse,
  })
  return data
}

export async function apiCloseSession(threadId: string): Promise<void> {
  await http.post('/sessions/close', { thread_id: threadId })
}

// ── SSE 流式对话（fetch + ReadableStream，POST 请求）────────────────
/**
 * 发起流式对话请求，通过回调逐步接收事件。
 * 返回 AbortController，调用 abort() 可中止流（触发 Stop 按钮）。
 */
export function apiChatStream(
  message: string,
  threadId: string | null,
  callbacks: {
    /** LLM 逐 token 推送（agent 为 Agent 名或 "__synthesis__"） */
    onToken: (agent: string, content: string) => void
    /** 单个 Agent 节点完成（含完整内容和重试次数） */
    onPartial: (agent: string, content: string, retry: number) => void
    /** reviewer 打回（含原因和改进建议） */
    onReviewerRejected: (agent: string, qScore: number, reason: string, hints: string[], retryCount: number) => void
    /** 合成节点开始（含参与的 Agent 列表） */
    onSynthesisStart: (agents: string[]) => void
    /** 合成节点完成（含合成内容） */
    onSynthesisResult: (content: string) => void
    /** 整个图执行完毕 */
    onFinal: (response: string, traceId: string, costUsd: number, hitlRequired: boolean, threadId: string) => void
    onCancelled: (msg: string) => void
    onError: (msg: string) => void
    onDone: () => void
  }
): AbortController {
  const controller = new AbortController()
  const token = localStorage.getItem('access_token') ?? ''

  ;(async () => {
    try {
      const res = await fetch('/api/v1/sessions/chat/stream', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Authorization: `Bearer ${token}`,
        },
        body: JSON.stringify({
          message,
          thread_id: threadId ?? undefined,
        }),
        signal: controller.signal,
      })

      if (!res.ok) {
        callbacks.onError(`请求失败 (${res.status})`)
        callbacks.onDone()
        return
      }

      const reader = res.body!.getReader()
      const decoder = new TextDecoder()
      let buffer = ''
      const MAX_BUFFER_BYTES = 10 * 1024 * 1024 // 10MB 防 OOM

      while (true) {
        const { done, value } = await reader.read()
        if (done) break

        buffer += decoder.decode(value, { stream: true })
        if (buffer.length > MAX_BUFFER_BYTES) {
          callbacks.onError('响应数据过大，已中止（超过 10MB）')
          reader.cancel()
          callbacks.onDone()
          return
        }
        const lines = buffer.split('\n')
        buffer = lines.pop() ?? ''

        for (const line of lines) {
          if (!line.startsWith('data: ')) continue
          const raw = line.slice(6).trim()
          if (!raw) continue
          try {
            const event = JSON.parse(raw) as SseEvent
            switch (event.type) {
              case 'token':
                callbacks.onToken(event.agent, event.content)
                break
              case 'partial_result':
                callbacks.onPartial(event.agent, event.content, event.retry)
                break
              case 'reviewer_rejected':
                callbacks.onReviewerRejected(
                  event.agent, event.q_score, event.reason, event.hints, event.retry_count
                )
                break
              case 'synthesis_start':
                callbacks.onSynthesisStart(event.agents)
                break
              case 'synthesis_result':
                callbacks.onSynthesisResult(event.content ?? '')
                break
              case 'final_result':
                callbacks.onFinal(
                  event.response,
                  event.trace_id,
                  event.cost_usd,
                  event.hitl_required,
                  event.thread_id
                )
                break
              case 'cancelled':
                callbacks.onCancelled(event.message)
                callbacks.onDone()
                return
              case 'error':
                callbacks.onError(event.message)
                callbacks.onDone()
                return
              case 'done':
                callbacks.onDone()
                return
            }
          } catch {
            // 忽略非 JSON 行
          }
        }
      }
    } catch (err) {
      if ((err as Error).name !== 'AbortError') {
        callbacks.onError((err as Error).message)
      }
      callbacks.onDone()
    }
  })()

  return controller
}
