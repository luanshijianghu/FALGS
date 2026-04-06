import { useEffect, useMemo, useRef } from 'react'
import {
  PlusCircle,
  LogOut,
  MessageSquare,
  BotMessageSquare,
  Loader2,
} from 'lucide-react'
import { useAuthStore, useChatStore } from '../store'
import MessageBubble from './MessageBubble'
import InputBar from './InputBar'
import HitlPanel from './HitlPanel'

// ── 侧边栏 ────────────────────────────────────────────────────────────
function Sidebar() {
  const { user, logout } = useAuthStore()
  const { conversations, currentThreadId, newConversation, selectConversation } = useChatStore()

  return (
    <aside className="w-64 bg-gray-900 flex flex-col border-r border-gray-800 flex-shrink-0">
      {/* 品牌 Logo */}
      <div className="flex items-center gap-2.5 px-4 py-4 border-b border-gray-800">
        <div className="w-7 h-7 bg-blue-600 rounded-lg flex items-center justify-center">
          <BotMessageSquare className="w-4 h-4 text-white" />
        </div>
        <span className="text-white font-semibold text-sm">AI 智能助手</span>
      </div>

      {/* 新对话按钮 */}
      <div className="px-3 pt-3">
        <button
          onClick={newConversation}
          className="w-full flex items-center gap-2 text-sm text-gray-300 hover:text-white
                     hover:bg-gray-800 rounded-lg px-3 py-2 transition"
        >
          <PlusCircle className="w-4 h-4" />
          新对话
        </button>
      </div>

      {/* 历史对话列表 */}
      <div className="flex-1 overflow-y-auto px-3 py-2 space-y-1">
        {conversations.length === 0 ? (
          <p className="text-xs text-gray-600 px-3 py-4 text-center">暂无对话记录</p>
        ) : (
          conversations.map((c) => (
            <button
              key={c.threadId}
              onClick={() => selectConversation(c.threadId)}
              className={`w-full flex items-center gap-2 text-sm rounded-lg px-3 py-2 text-left transition truncate
                ${currentThreadId === c.threadId
                  ? 'bg-gray-700 text-white'
                  : 'text-gray-400 hover:text-white hover:bg-gray-800'}`}
            >
              <MessageSquare className="w-3.5 h-3.5 flex-shrink-0" />
              <span className="truncate">{c.preview || '新对话'}</span>
            </button>
          ))
        )}
      </div>

      {/* 用户信息 + 退出 */}
      <div className="px-3 py-3 border-t border-gray-800">
        <div className="flex items-center gap-2 px-3 py-2">
          <div className="w-7 h-7 bg-gray-700 rounded-full flex items-center justify-center text-xs text-gray-300 flex-shrink-0">
            {user?.username?.[0]?.toUpperCase() ?? 'U'}
          </div>
          <div className="flex-1 min-w-0">
            <p className="text-sm text-gray-200 truncate">{user?.username ?? '用户'}</p>
            <p className="text-xs text-gray-500 truncate capitalize">{user?.role ?? 'user'}</p>
          </div>
          <button
            onClick={() => logout()}
            className="text-gray-500 hover:text-red-400 transition flex-shrink-0"
            title="退出登录"
          >
            <LogOut className="w-4 h-4" />
          </button>
        </div>
      </div>
    </aside>
  )
}

// ── 欢迎空态 ─────────────────────────────────────────────────────────
function EmptyState() {
  return (
    <div className="flex flex-col items-center justify-center h-full text-center px-4 gap-4">
      <div className="w-16 h-16 bg-blue-600/20 rounded-2xl flex items-center justify-center">
        <BotMessageSquare className="w-8 h-8 text-blue-400" />
      </div>
      <div>
        <h2 className="text-xl font-semibold text-white mb-2">有什么可以帮你的？</h2>
        <p className="text-gray-400 text-sm max-w-sm leading-relaxed">
          支持告警管理、资产查询、规则配置等多领域智能问答，输入消息开始对话
        </p>
      </div>
      <div className="grid grid-cols-2 gap-2 mt-2">
        {[
          '查询当前活跃告警',
          '修改 CPU 告警阈值',
          '查看设备资产列表',
          '分析告警根因',
        ].map((hint) => (
          <div
            key={hint}
            className="bg-gray-800 border border-gray-700 rounded-xl px-4 py-3 text-sm text-gray-300
                       hover:border-gray-600 hover:text-white cursor-default transition text-left"
          >
            {hint}
          </div>
        ))}
      </div>
    </div>
  )
}

// ── 主页面 ────────────────────────────────────────────────────────────
export default function ChatPage() {
  const { messages, streaming, hitlRequired } = useChatStore()
  const bottomRef = useRef<HTMLDivElement>(null)

  // 计算哪些 agent 消息属于多 Agent（有 synthesis）批次
  // 批次定义：两条 user 消息之间的所有 assistant 消息
  // 若批次内有 isSynthesis=true 的消息，则该批次所有 agent 消息都需折叠
  const agentMsgHasSynthesis = useMemo(() => {
    const result = new Set<string>()
    let batchIds: string[] = []
    let synthFound = false
    for (const msg of messages) {
      if (msg.role === 'user') {
        if (synthFound) batchIds.forEach((id) => result.add(id))
        batchIds = []
        synthFound = false
      } else {
        batchIds.push(msg.id)
        if (msg.isSynthesis) synthFound = true
      }
    }
    if (synthFound) batchIds.forEach((id) => result.add(id))
    return result
  }, [messages])

  // 新消息时自动滚动到底部
  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth' })
  }, [messages])

  return (
    <div className="flex h-screen bg-gray-950 text-white overflow-hidden">
      <Sidebar />

      {/* 主区域 */}
      <main className="flex flex-col flex-1 min-w-0">
        {/* 顶部标题栏 */}
        <header className="h-14 border-b border-gray-800 flex items-center px-6 flex-shrink-0">
          <h1 className="text-sm font-medium text-gray-300">对话</h1>
          {streaming && (
            <div className="ml-3 flex items-center gap-1.5 text-xs text-blue-400">
              <Loader2 className="w-3 h-3 animate-spin" />
              Agent 推理中
            </div>
          )}
        </header>

        {/* 消息列表 */}
        <div className="flex-1 overflow-y-auto">
          {messages.length === 0 ? (
            <EmptyState />
          ) : (
            <div className="max-w-3xl mx-auto py-4">
              {messages.map((msg) => (
                <MessageBubble
                  key={msg.id}
                  message={msg}
                  hasSynthesis={agentMsgHasSynthesis.has(msg.id)}
                />
              ))}
              <div ref={bottomRef} />
            </div>
          )}
        </div>

        {/* HITL 人工介入面板 */}
        {hitlRequired && !streaming && (
          <div className="max-w-3xl mx-auto w-full">
            <HitlPanel />
          </div>
        )}

        {/* 输入栏 */}
        <div className="max-w-3xl mx-auto w-full flex-shrink-0">
          <InputBar />
        </div>
      </main>
    </div>
  )
}
