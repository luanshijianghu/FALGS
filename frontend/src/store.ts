import { create } from 'zustand'
import { persist } from 'zustand/middleware'
import type { AuthUser, Message, Conversation } from './types'
import {
  apiLogin,
  apiLogout,
  apiChatStream,
  apiCancelSession,
  apiResumeSession,
} from './api'

// ── 辅助：生成随机 ID（不依赖外部包）────────────────────────────────
function genId(): string {
  return Math.random().toString(36).slice(2) + Date.now().toString(36)
}

// ── 认证 Store ───────────────────────────────────────────────────────
interface AuthState {
  user: AuthUser | null
  isLoggedIn: boolean
  loginError: string | null
  logging: boolean
  login: (username: string, password: string) => Promise<void>
  logout: () => Promise<void>
}

export const useAuthStore = create<AuthState>()(
  persist(
    (set) => ({
      user: null,
      isLoggedIn: false,
      loginError: null,
      logging: false,

      login: async (username, password) => {
        set({ logging: true, loginError: null })
        try {
          const tokens = await apiLogin(username, password)
          localStorage.setItem('access_token', tokens.access_token)
          localStorage.setItem('refresh_token', tokens.refresh_token)
          // 简单从 JWT payload 读取用户信息（不验签，仅展示用）
          const payload = JSON.parse(atob(tokens.access_token.split('.')[1]))
          set({
            isLoggedIn: true,
            user: {
              id: payload.sub ?? '',
              username: payload.username ?? username,
              role: payload.role ?? 'user',
            },
            logging: false,
          })
        } catch (err: unknown) {
          const msg =
            (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ??
            '登录失败，请检查账号密码'
          set({ loginError: msg, logging: false })
        }
      },

      logout: async () => {
        await apiLogout()
        set({ user: null, isLoggedIn: false })
      },
    }),
    { name: 'auth', partialize: (s) => ({ user: s.user, isLoggedIn: s.isLoggedIn }) }
  )
)

// ── 聊天 Store ───────────────────────────────────────────────────────
interface ChatState {
  conversations: Conversation[]
  currentThreadId: string | null
  messages: Message[]
  streaming: boolean
  hitlRequired: boolean
  /** AbortController for the current SSE stream */
  _abortCtrl: AbortController | null

  newConversation: () => void
  selectConversation: (threadId: string) => void
  sendMessage: (text: string) => Promise<void>
  stopStreaming: () => void
  submitHitl: (response: string) => Promise<void>
}

export const useChatStore = create<ChatState>()((set, get) => ({
  conversations: [],
  currentThreadId: null,
  messages: [],
  streaming: false,
  hitlRequired: false,
  _abortCtrl: null,

  newConversation: () => {
    set({ currentThreadId: null, messages: [], hitlRequired: false })
  },

  selectConversation: (threadId) => {
    set({ currentThreadId: threadId, messages: [], hitlRequired: false })
  },

  sendMessage: async (text: string) => {
    if (get().streaming) return

    // 1. 添加用户消息
    const userMsg: Message = {
      id: genId(),
      role: 'user',
      content: text,
      streaming: false,
      createdAt: new Date(),
    }
    set((s) => ({ messages: [...s.messages, userMsg], streaming: true, hitlRequired: false }))

    // 运行时局部状态：agent 名 → 消息 id（不放 store，避免 re-render 干扰）
    const agentMsgIds: Record<string, string> = {}
    let synthMsgId: string | null = null

    /** 确保对应 Agent 的消息存在，首次调用时创建并追加到 messages */
    const ensureAgentMsg = (agentName: string): string => {
      if (!agentMsgIds[agentName]) {
        const id = genId()
        agentMsgIds[agentName] = id
        const msg: Message = {
          id,
          role: 'assistant',
          agentName,
          content: '',
          streaming: true,
          rejections: [],
          createdAt: new Date(),
        }
        set((s) => ({ messages: [...s.messages, msg] }))
      }
      return agentMsgIds[agentName]
    }

    /** 确保合成消息存在，首次调用时创建 */
    const ensureSynthMsg = (): string => {
      if (!synthMsgId) {
        synthMsgId = genId()
        const msg: Message = {
          id: synthMsgId,
          role: 'assistant',
          isSynthesis: true,
          content: '',
          streaming: true,
          createdAt: new Date(),
        }
        set((s) => ({ messages: [...s.messages, msg] }))
      }
      return synthMsgId
    }

    const controller = apiChatStream(text, get().currentThreadId, {
      // ── LLM 逐 token：实时追加到对应对话框 ─────────────────────────
      onToken: (agent, content) => {
        const id = agent === '__synthesis__' ? ensureSynthMsg() : ensureAgentMsg(agent)
        set((s) => ({
          messages: s.messages.map((m) =>
            m.id === id ? { ...m, content: m.content + content } : m
          ),
        }))
      },

      // ── Agent 节点完成：用完整内容替换（防 token 遗漏） ─────────────
      onPartial: (agent, content) => {
        const id = ensureAgentMsg(agent)
        set((s) => ({
          messages: s.messages.map((m) => (m.id === id ? { ...m, content } : m)),
        }))
      },

      // ── Reviewer 打回：在 Agent 对话框下方追加拒绝原因，清空内容等待重试 ──
      onReviewerRejected: (agent, qScore, reason, hints, retryCount) => {
        const id = agentMsgIds[agent]
        if (!id) return
        set((s) => ({
          messages: s.messages.map((m) =>
            m.id === id
              ? {
                  ...m,
                  content: '',   // 清空，等待重试 token 重新填充
                  rejections: [
                    ...(m.rejections ?? []),
                    { reason, hints, retry_count: retryCount },
                  ],
                }
              : m
          ),
        }))
      },

      // ── 合成节点开始：创建合成对话框 ────────────────────────────────
      onSynthesisStart: (_agents) => {
        ensureSynthMsg()
      },

      // ── 合成节点完成 ─────────────────────────────────────────────────
      // content 有值（旧后端）：直接替换（兜底，防止 token 遗漏）
      // content 为空（新后端）：token 事件已流式积累了内容，不做覆盖，仅确保消息存在
      onSynthesisResult: (content) => {
        const id = ensureSynthMsg()
        if (content) {
          set((s) => ({
            messages: s.messages.map((m) => (m.id === id ? { ...m, content } : m)),
          }))
        }
      },

      // ── 整个图完成：停止所有 streaming，更新元数据 ───────────────────
      onFinal: (response, traceId, costUsd, hitlRequired, threadId) => {
        set((s) => {
          // 所有 streaming 消息标记完成
          let updated = s.messages.map((m) =>
            m.streaming ? { ...m, streaming: false } : m
          )

          // 元数据写到最后一条 assistant 消息（合成消息 > 最后一个 Agent 消息）
          const metaId = synthMsgId ?? Object.values(agentMsgIds).slice(-1)[0]
          if (metaId) {
            updated = updated.map((m) =>
              m.id === metaId ? { ...m, traceId, costUsd, hitlRequired } : m
            )
          }

          // 兜底：没有任何 Agent/合成消息（直接答案路径）则创建一条
          const hasAnyAgentMsg = Object.keys(agentMsgIds).length > 0 || !!synthMsgId
          if (!hasAnyAgentMsg && response) {
            updated = [
              ...updated,
              {
                id: genId(),
                role: 'assistant' as const,
                content: response,
                streaming: false,
                traceId,
                costUsd,
                hitlRequired,
                createdAt: new Date(),
              },
            ]
          }

          // 更新/新建 conversation 记录
          const existing = s.conversations.find((c) => c.threadId === threadId)
          const convs = existing
            ? s.conversations.map((c) =>
                c.threadId === threadId ? { ...c, preview: text.slice(0, 40) } : c
              )
            : [
                { threadId, preview: text.slice(0, 40), createdAt: new Date() },
                ...s.conversations,
              ]
          return { messages: updated, currentThreadId: threadId, conversations: convs, hitlRequired }
        })
      },

      onCancelled: (msg) => {
        set((s) => ({
          messages: s.messages.map((m) =>
            m.streaming ? { ...m, content: msg || m.content, streaming: false } : m
          ),
          streaming: false,
        }))
      },

      onError: (msg) => {
        set((s) => {
          const hasStreaming = s.messages.some((m) => m.streaming)
          if (hasStreaming) {
            return {
              messages: s.messages.map((m) =>
                m.streaming ? { ...m, content: `错误：${msg}`, streaming: false } : m
              ),
              streaming: false,
            }
          }
          return {
            messages: [
              ...s.messages,
              {
                id: genId(),
                role: 'assistant' as const,
                content: `错误：${msg}`,
                streaming: false,
                createdAt: new Date(),
              },
            ],
            streaming: false,
          }
        })
      },

      onDone: () => {
        set({ streaming: false, _abortCtrl: null })
      },
    })

    set({ _abortCtrl: controller })
  },

  stopStreaming: () => {
    const { _abortCtrl, currentThreadId } = get()
    _abortCtrl?.abort()
    if (currentThreadId) {
      apiCancelSession(currentThreadId).catch(() => {})
    }
    set({ streaming: false, _abortCtrl: null })
  },

  submitHitl: async (response: string) => {
    const { currentThreadId } = get()
    if (!currentThreadId) return

    const assistantId = genId()
    const placeholder: Message = {
      id: assistantId,
      role: 'assistant',
      content: '',
      streaming: true,
      createdAt: new Date(),
    }
    set((s) => ({
      messages: [...s.messages, placeholder],
      streaming: true,
      hitlRequired: false,
    }))

    try {
      const result = await apiResumeSession(currentThreadId, response)
      set((s) => ({
        messages: s.messages.map((m) =>
          m.id === assistantId
            ? {
                ...m,
                content: result.response ?? '',
                traceId: result.trace_id,
                costUsd: result.cost_usd,
                hitlRequired: result.hitl_required,
                streaming: false,
              }
            : m
        ),
        hitlRequired: result.hitl_required ?? false,
        streaming: false,
      }))
    } catch (err: unknown) {
      const msg =
        (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail ?? '请求失败'
      set((s) => ({
        messages: s.messages.map((m) =>
          m.id === assistantId ? { ...m, content: `错误：${msg}`, streaming: false } : m
        ),
        streaming: false,
      }))
    }
  },
}))

