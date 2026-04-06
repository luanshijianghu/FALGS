// ── 认证 ────────────────────────────────────────────────────────────
export interface TokenPair {
  access_token: string
  refresh_token: string
  token_type: string
}

export interface AuthUser {
  id: string
  username: string
  role: string
}

// ── 聊天消息 ─────────────────────────────────────────────────────────
export type MessageRole = 'user' | 'assistant'

/** reviewer 打回记录 */
export interface ReviewerRejection {
  reason: string
  hints: string[]
  retry_count: number
}

export interface Message {
  id: string
  role: MessageRole
  content: string
  /**
   * 非空时表示这是某个 Agent 的独立对话框（值为 agent 名，如 "alarm_admin"）
   * 为空时表示这是普通 assistant 消息或合成消息
   */
  agentName?: string
  /** 是否是多 Agent 合成结果对话框 */
  isSynthesis?: boolean
  /** reviewer 打回记录（每次打回追加一条） */
  rejections?: ReviewerRejection[]
  traceId?: string
  costUsd?: number
  /** 是否正在流式输出中 */
  streaming: boolean
  /** 是否需要人工介入 */
  hitlRequired?: boolean
  createdAt: Date
}

// ── 会话 ─────────────────────────────────────────────────────────────
export interface Conversation {
  threadId: string
  preview: string
  createdAt: Date
}

// ── SSE 事件类型 ─────────────────────────────────────────────────────
export type SseEvent =
  | { type: 'token'; agent: string; content: string }
  | { type: 'partial_result'; agent: string; content: string; retry: number }
  | { type: 'reviewer_rejected'; agent: string; q_score: number; reason: string; hints: string[]; retry_count: number }
  | { type: 'synthesis_start'; agents: string[] }
  | { type: 'synthesis_result'; content?: string }
  | { type: 'final_result'; thread_id: string; response: string; trace_id: string; cost_usd: number; hitl_required: boolean }
  | { type: 'cancelled'; message: string }
  | { type: 'error'; message: string }
  | { type: 'done' }
