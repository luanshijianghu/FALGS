import { useState, useRef, KeyboardEvent, FormEvent } from 'react'
import { Send, Square, Paperclip } from 'lucide-react'
import { useChatStore } from '../store'

export default function InputBar() {
  const { sendMessage, stopStreaming, streaming } = useChatStore()
  const [text, setText] = useState('')
  const textareaRef = useRef<HTMLTextAreaElement>(null)

  const handleSubmit = async (e?: FormEvent) => {
    e?.preventDefault()
    const trimmed = text.trim()
    if (!trimmed || streaming) return
    setText('')
    if (textareaRef.current) {
      textareaRef.current.style.height = 'auto'
    }
    await sendMessage(trimmed)
  }

  const handleKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault()
      handleSubmit()
    }
  }

  const handleInput = () => {
    const el = textareaRef.current
    if (!el) return
    el.style.height = 'auto'
    el.style.height = Math.min(el.scrollHeight, 200) + 'px'
  }

  return (
    <div className="px-4 pb-4">
      <form
        onSubmit={handleSubmit}
        className="flex items-end gap-2 bg-gray-800 border border-gray-700 rounded-2xl px-4 py-3
                   focus-within:ring-2 focus-within:ring-blue-500/50 focus-within:border-blue-600/50 transition"
      >
        {/* 附件按钮（预留，暂不实现） */}
        <button
          type="button"
          disabled
          className="text-gray-600 hover:text-gray-400 transition mb-0.5 flex-shrink-0"
          title="附件（暂不支持）"
        >
          <Paperclip className="w-4 h-4" />
        </button>

        {/* 多行输入框 */}
        <textarea
          ref={textareaRef}
          value={text}
          onChange={(e) => setText(e.target.value)}
          onKeyDown={handleKeyDown}
          onInput={handleInput}
          placeholder={streaming ? 'AI 正在思考中…' : '输入消息（Shift+Enter 换行，Enter 发送）'}
          disabled={streaming}
          rows={1}
          className="flex-1 bg-transparent text-white text-sm placeholder-gray-500 resize-none
                     focus:outline-none leading-relaxed min-h-[24px] max-h-[200px] overflow-y-auto"
        />

        {/* 发送 / 停止 按钮 */}
        {streaming ? (
          <button
            type="button"
            onClick={stopStreaming}
            className="bg-red-600 hover:bg-red-500 text-white rounded-lg p-1.5 transition flex-shrink-0"
            title="停止生成"
          >
            <Square className="w-4 h-4" />
          </button>
        ) : (
          <button
            type="submit"
            disabled={!text.trim()}
            className="bg-blue-600 hover:bg-blue-500 disabled:bg-gray-700 disabled:cursor-not-allowed
                       text-white rounded-lg p-1.5 transition flex-shrink-0"
            title="发送（Enter）"
          >
            <Send className="w-4 h-4" />
          </button>
        )}
      </form>
      <p className="text-center text-xs text-gray-600 mt-2">
        AI 可能会出错，请核实重要信息
      </p>
    </div>
  )
}
