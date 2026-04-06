import { useState, useEffect } from 'react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { Bot, User, DollarSign, AlertTriangle, GitMerge, ChevronDown, ChevronUp } from 'lucide-react'
import type { Message } from '../types'

interface Props {
  message: Message
  hasSynthesis?: boolean  // 是否属于多 Agent 批次（有 synthesis）；false = 单 Agent 不折叠
}

const AGENT_COLORS: Record<string, { tag: string; border: string; bg: string }> = {
  alarm_admin: {
    tag: 'bg-red-900/40 text-red-300 border-red-700/50',
    border: 'border-red-800/40',
    bg: 'bg-red-950/20',
  },
  asset_admin: {
    tag: 'bg-green-900/40 text-green-300 border-green-700/50',
    border: 'border-green-800/40',
    bg: 'bg-green-950/20',
  },
  rule_admin: {
    tag: 'bg-purple-900/40 text-purple-300 border-purple-700/50',
    border: 'border-purple-800/40',
    bg: 'bg-purple-950/20',
  },
}

function getAgentStyle(agent: string) {
  return (
    AGENT_COLORS[agent] ?? {
      tag: 'bg-blue-900/40 text-blue-300 border-blue-700/50',
      border: 'border-blue-800/40',
      bg: 'bg-blue-950/20',
    }
  )
}

/** 流式打字光标 */
function Cursor() {
  return (
    <span className="inline-block w-2 h-4 bg-gray-300 ml-0.5 animate-pulse align-text-bottom" />
  )
}

/** Markdown 渲染区 */
function MarkdownContent({ content, streaming }: { content: string; streaming: boolean }) {
  return (
    <div className="text-sm text-gray-100 leading-relaxed min-w-0">
      {content ? (
        <>
          <ReactMarkdown
            remarkPlugins={[remarkGfm]}
            className="prose prose-invert prose-sm max-w-none
                       prose-p:my-1.5 prose-ul:my-1.5 prose-ol:my-1.5
                       prose-li:my-0.5 prose-headings:my-2
                       prose-pre:text-xs prose-code:text-xs
                       [&_pre]:whitespace-pre-wrap [&_pre]:break-words
                       [&_pre]:overflow-wrap-anywhere"
          >
            {content}
          </ReactMarkdown>
          {streaming && <Cursor />}
        </>
      ) : streaming ? (
        <Cursor />
      ) : null}
    </div>
  )
}

/** 从 Markdown 内容提取纯文本摘要（取第一行非空文本）*/
function extractSummary(text: string): string {
  const plain = text
    .replace(/```[\s\S]*?```/g, '[代码块]')
    .replace(/#{1,6}\s+/g, '')
    .replace(/[*_`]/g, '')
    .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1')
    .trim()
  const firstLine = plain.split('\n').find((l) => l.trim().length > 0) ?? ''
  return firstLine.length > 60 ? firstLine.slice(0, 60) + '…' : firstLine
}

export default function MessageBubble({ message, hasSynthesis = false }: Props) {
  const { role, agentName, isSynthesis, rejections, content, streaming, traceId, costUsd } = message

  // 折叠状态：仅 Agent 消息框使用；synthesis 和普通消息不折叠
  const [isCollapsed, setIsCollapsed] = useState(false)

  // 流式结束后自动折叠 Agent 消息框
  // 仅在多 Agent 场景（hasSynthesis=true）才折叠；单 Agent 直接展开展示
  useEffect(() => {
    if (!streaming && agentName && !isSynthesis && hasSynthesis) {
      setIsCollapsed(true)
    }
  }, [streaming, agentName, isSynthesis, hasSynthesis])

  // ── 用户消息 ───────────────────────────────────────────────────────
  if (role === 'user') {
    return (
      <div className="flex justify-end gap-3 px-4 py-3">
        <div className="max-w-[75%] bg-blue-600 text-white rounded-2xl rounded-tr-sm px-4 py-3 text-sm leading-relaxed">
          {content}
        </div>
        <div className="w-8 h-8 bg-gray-700 rounded-full flex items-center justify-center flex-shrink-0 mt-0.5">
          <User className="w-4 h-4 text-gray-300" />
        </div>
      </div>
    )
  }

  // ── Agent 独立对话框（支持折叠/展开）─────────────────────────────
  if (agentName) {
    const style = getAgentStyle(agentName)
    const summary = extractSummary(content)

    return (
      <div className="flex gap-3 px-4 py-2">
        {/* 左侧 Agent 色块 */}
        <div className={`w-1 rounded-full flex-shrink-0 ${style.border} border-l-2`} />

        <div className="flex-1 min-w-0 max-w-[80%] space-y-1.5">

          {/* 标题栏：Agent 标签 + 折叠摘要 + 图标（可点击） */}
          <button
            onClick={() => !streaming && setIsCollapsed((v) => !v)}
            className={`w-full flex items-center gap-2 text-left group
              ${streaming ? 'cursor-default' : 'cursor-pointer'}`}
          >
            {/* Agent 标签 */}
            <span
              className={`inline-block text-xs px-2 py-0.5 rounded border font-mono flex-shrink-0 ${style.tag}`}
            >
              {agentName}
            </span>

            {/* 折叠时显示内容摘要 */}
            {isCollapsed && summary && (
              <span className="text-xs text-gray-500 truncate flex-1 group-hover:text-gray-400 transition-colors">
                {summary}
              </span>
            )}

            {/* 流式中显示"处理中" */}
            {streaming && (
              <span className="text-xs text-gray-500 flex-1">处理中…</span>
            )}

            {/* 折叠/展开图标（流式结束后才显示） */}
            {!streaming && (
              <span className="ml-auto flex-shrink-0 text-gray-600 group-hover:text-gray-400 transition-colors">
                {isCollapsed
                  ? <ChevronDown className="w-3.5 h-3.5" />
                  : <ChevronUp className="w-3.5 h-3.5" />}
              </span>
            )}
          </button>

          {/* 展开时显示完整内容 */}
          {!isCollapsed && (
            <>
              {/* reviewer 打回记录 */}
              {rejections && rejections.length > 0 && (
                <div className="space-y-1">
                  {rejections.map((r, i) => (
                    <div
                      key={i}
                      className="flex gap-2 items-start bg-amber-950/30 border border-amber-800/40
                                 rounded-lg px-3 py-2 text-xs text-amber-300"
                    >
                      <AlertTriangle className="w-3.5 h-3.5 flex-shrink-0 mt-0.5 text-amber-400" />
                      <div>
                        <span className="font-medium">评审未通过（第 {r.retry_count} 次重试）：</span>
                        <span className="ml-1">{r.reason}</span>
                        {r.hints.length > 0 && (
                          <ul className="mt-1 space-y-0.5 list-disc list-inside text-amber-400/80">
                            {r.hints.map((h, j) => (
                              <li key={j}>{h}</li>
                            ))}
                          </ul>
                        )}
                      </div>
                    </div>
                  ))}
                </div>
              )}

              {/* Agent 回答内容 */}
              <div className={`rounded-xl rounded-tl-sm px-4 py-3 border ${style.border} ${style.bg}`}>
                <MarkdownContent content={content} streaming={streaming} />
              </div>
            </>
          )}
        </div>
      </div>
    )
  }

  // ── 合成对话框（始终展开）─────────────────────────────────────────
  if (isSynthesis) {
    return (
      <div className="flex gap-3 px-4 py-3">
        <div className="w-8 h-8 bg-indigo-700 rounded-full flex items-center justify-center flex-shrink-0 mt-0.5">
          <GitMerge className="w-4 h-4 text-white" />
        </div>

        <div className="max-w-[80%] min-w-0 space-y-1.5">
          <span className="text-xs text-indigo-400 font-medium tracking-wide">综合回答</span>
          <div className="bg-gray-800 border border-indigo-900/40 rounded-2xl rounded-tl-sm px-4 py-3">
            <MarkdownContent content={content} streaming={streaming} />
          </div>

          {!streaming && (traceId || costUsd !== undefined) && (
            <div className="flex items-center gap-3 text-xs text-gray-500 px-1">
              {costUsd !== undefined && (
                <span className="flex items-center gap-1">
                  <DollarSign className="w-3 h-3" />
                  {costUsd.toFixed(4)}
                </span>
              )}
              {traceId && (
                <span className="font-mono truncate max-w-[200px]" title={traceId}>
                  {traceId.slice(0, 8)}…
                </span>
              )}
            </div>
          )}
        </div>
      </div>
    )
  }

  // ── 普通 assistant 消息（直接答案路径 / HITL 恢复等）──────────────
  return (
    <div className="flex gap-3 px-4 py-3">
      <div className="w-8 h-8 bg-blue-700 rounded-full flex items-center justify-center flex-shrink-0 mt-0.5">
        <Bot className="w-4 h-4 text-white" />
      </div>

      <div className="max-w-[80%] min-w-0 space-y-2">
        <div className="bg-gray-800 rounded-2xl rounded-tl-sm px-4 py-3">
          <MarkdownContent content={content} streaming={streaming} />
        </div>

        {!streaming && (traceId || costUsd !== undefined) && (
          <div className="flex items-center gap-3 text-xs text-gray-500 px-1">
            {costUsd !== undefined && (
              <span className="flex items-center gap-1">
                <DollarSign className="w-3 h-3" />
                {costUsd.toFixed(4)}
              </span>
            )}
            {traceId && (
              <span className="font-mono truncate max-w-[200px]" title={traceId}>
                {traceId.slice(0, 8)}…
              </span>
            )}
          </div>
        )}
      </div>
    </div>
  )
}
