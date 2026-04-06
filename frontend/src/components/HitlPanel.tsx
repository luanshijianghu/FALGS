import { useState, FormEvent } from 'react'
import { AlertTriangle, Send } from 'lucide-react'
import { useChatStore } from '../store'

export default function HitlPanel() {
  const submitHitl = useChatStore((s) => s.submitHitl)
  const streaming = useChatStore((s) => s.streaming)
  const [response, setResponse] = useState('')

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault()
    if (!response.trim() || streaming) return
    await submitHitl(response.trim())
    setResponse('')
  }

  return (
    <div className="border border-amber-700/50 bg-amber-900/20 rounded-xl p-4 mx-4 mb-3">
      <div className="flex items-center gap-2 mb-3">
        <AlertTriangle className="w-4 h-4 text-amber-400 flex-shrink-0" />
        <span className="text-sm font-medium text-amber-300">需要人工介入</span>
        <span className="text-xs text-amber-500 ml-auto">Agent 自动审核未通过，请人工确认</span>
      </div>
      <form onSubmit={handleSubmit} className="flex gap-2">
        <input
          type="text"
          value={response}
          onChange={(e) => setResponse(e.target.value)}
          placeholder="输入人工审核回复或补充指令…"
          className="flex-1 bg-gray-800 border border-gray-700 text-white rounded-lg px-3 py-2 text-sm
                     placeholder-gray-500 focus:outline-none focus:ring-2 focus:ring-amber-500 focus:border-transparent transition"
        />
        <button
          type="submit"
          disabled={!response.trim() || streaming}
          className="bg-amber-600 hover:bg-amber-500 disabled:bg-amber-900 disabled:cursor-not-allowed
                     text-white rounded-lg px-4 py-2 text-sm transition flex items-center gap-1.5"
        >
          <Send className="w-3.5 h-3.5" />
          提交
        </button>
      </form>
    </div>
  )
}
