/**
 * Shared memory across QQ chats.
 *
 * Every chat keeps its own rolling window in <cwd>/qq-memory/<key>.json (written by the bridge).
 * Conversations stay separate, but she can recall any of them with qq_memory_recall.
 *
 * Privacy boundary, enforced here rather than in the prompt: in a group chat only group chats and
 * the current speaker's own private chat are searchable, so nobody in a group can pull out what
 * someone else said to her in private. Private chats can recall everything.
 */
import { readdirSync, readFileSync, statSync } from 'node:fs'
import { join } from 'node:path'

const MAX_OUTPUT = 6000
const LINE_CHARS = 240
const OVERVIEW_CHATS = 8
const OVERVIEW_LINES = 6
const SEARCH_LINES = 40

const clock = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false,
})

/** Who said a user line: kept with the memory so group lines can be attributed later. */
export function memoryWho(message) {
  if (!message) return null
  if (message.__proactive === true || message.senderName === 'system') return { system: true }
  const id = Number(message.userId)
  if (!Number.isSafeInteger(id) || id <= 0) return null
  return { id, name: String(message.senderName ?? '').trim().slice(0, 40) }
}

/** Parse a memory file name (sanitized route key) into the chat it belongs to. */
export function parseMemoryFile(file) {
  const stem = String(file).replace(/\.json$/, '')
  let m = /^u_(\d+)$/.exec(stem)
  if (m) return { key: `u:${m[1]}`, kind: 'private', id: m[1] }
  m = /^g_(\d+)(?:_u_(\d+))?$/.exec(stem)
  if (m) return { key: m[2] ? `g:${m[1]}:u:${m[2]}` : `g:${m[1]}`, kind: 'group', id: m[1] }
  return null
}

function loadChats(dir) {
  let files = []
  try { files = readdirSync(dir).filter((f) => f.endsWith('.json')) } catch { return [] }
  const chats = []
  for (const file of files) {
    const chat = parseMemoryFile(file)
    if (!chat) continue
    try {
      const path = join(dir, file)
      if (statSync(path).size > 2_000_000) continue
      const data = JSON.parse(readFileSync(path, 'utf8'))
      const history = Array.isArray(data?.history) ? data.history.filter((h) => h && typeof h.text === 'string') : []
      if (!history.length) continue
      const named = [...history].reverse().find((h) => h.who?.name && (chat.kind === 'group' || String(h.who.id) === chat.id))
      chats.push({ ...chat, updatedAt: Number(data.updatedAt) || 0, history, partnerName: chat.kind === 'private' ? named?.who?.name || '' : '' })
    } catch {
      // A half-written or foreign file is skipped; the others stay recallable.
    }
  }
  return chats.sort((a, b) => b.updatedAt - a.updatedAt)
}

/** Chats the current conversation may look into. */
export function visibleTo(chat, { route, speakerId }) {
  if (route?.messageType !== 'group') return true
  if (chat.kind === 'group') return true
  return speakerId != null && chat.id === String(speakerId)
}

function chatLabel(chat, currentKey) {
  const base = chat.kind === 'group' ? `群 ${chat.id}` : `私聊 ${chat.id}${chat.partnerName ? `（${chat.partnerName}）` : ''}`
  return chat.key === currentKey ? `${base}（就是当前对话）` : base
}

function speaker(chat, h) {
  if (h.role !== 'user') return '我'
  if (h.who?.system) return '（系统提示）'
  if (h.who?.id) return h.who.name ? `${h.who.name}(${h.who.id})` : String(h.who.id)
  return chat.kind === 'private' ? (chat.partnerName || `对方(${chat.id})`) : '群友'
}

function renderLine(chat, h) {
  const when = Number(h.ts) > 0 ? `[${clock.format(new Date(Number(h.ts)))}] ` : ''
  const text = h.text.replace(/\s+/g, ' ').trim()
  return `${when}${speaker(chat, h)}: ${text.length > LINE_CHARS ? text.slice(0, LINE_CHARS) + '…' : text}`
}

function matchesChat(chat, h, needle) {
  if (!needle) return true
  if (chat.id === needle || chat.partnerName.includes(needle)) return true
  return Boolean(h.who && (String(h.who.id) === needle || (h.who.name && h.who.name.includes(needle))))
}

/**
 * Recall memory lines across chats.
 * @param {string} dir qq-memory directory
 * @param {{route: {messageType: string, targetId: number}, speakerId?: number, currentKey?: string, query?: string, chat?: string}} options
 * @returns {string} human-readable lines grouped by chat (no file paths)
 */
export function recallMemories(dir, { route, speakerId, currentKey = '', query = '', chat = '' } = {}) {
  const chats = loadChats(dir).filter((c) => visibleTo(c, { route, speakerId }))
  const scopeNote = route?.messageType === 'group'
    ? '\n（在群里只能查到各个群聊，以及正在说话的这个人和我的私聊；别人的私聊内容不在群里提。）'
    : ''
  if (!chats.length) return '还没有任何对话记录。' + scopeNote
  const terms = String(query ?? '').toLowerCase().split(/\s+/).filter(Boolean)
  const needle = String(chat ?? '').trim()
  const blocks = []
  if (!terms.length && !needle) {
    for (const c of chats.slice(0, OVERVIEW_CHATS)) {
      blocks.push(`【${chatLabel(c, currentKey)}】\n` + c.history.slice(-OVERVIEW_LINES).map((h) => renderLine(c, h)).join('\n'))
    }
  } else {
    const hits = []
    for (const c of chats) {
      for (const h of c.history) {
        if (!matchesChat(c, h, needle)) continue
        if (terms.length && !terms.some((t) => h.text.toLowerCase().includes(t))) continue
        hits.push({ c, h })
      }
    }
    if (!hits.length) return '没有找到相关记录。' + scopeNote
    const recent = hits.sort((a, b) => (Number(b.h.ts) || 0) - (Number(a.h.ts) || 0)).slice(0, SEARCH_LINES)
    const byChat = new Map()
    for (const hit of recent) {
      if (!byChat.has(hit.c.key)) byChat.set(hit.c.key, { c: hit.c, lines: [] })
      byChat.get(hit.c.key).lines.push(hit.h)
    }
    for (const { c, lines } of byChat.values()) {
      lines.sort((a, b) => (Number(a.ts) || 0) - (Number(b.ts) || 0))
      blocks.push(`【${chatLabel(c, currentKey)}】\n` + lines.map((h) => renderLine(c, h)).join('\n'))
    }
  }
  let out = blocks.join('\n\n')
  if (out.length > MAX_OUTPUT) out = out.slice(0, MAX_OUTPUT) + '\n…（更多记录已省略，可以换更具体的关键词再查）'
  return out + scopeNote
}
