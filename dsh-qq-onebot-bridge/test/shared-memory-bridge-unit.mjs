/**
 * 跨对话记忆（qq_memory_recall）在真实桥管线里的行为：
 *   ① 群消息记忆里记下了说话人；
 *   ② 私聊会话能回忆所有对话；
 *   ③ 群会话只能回忆群聊和当前说话人自己的私聊，别人的私聊一律查不到；
 *   ④ 系统提示里说明了"一份记忆"；sharedMemoryEnabled=false 时不注册工具。
 */
import assert from 'node:assert/strict'
import { EventEmitter } from 'node:events'
import { mkdtempSync, readFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { Config } from '../lib/index.js'
import { QQBridge } from '../lib/bridge.js'

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

class StubServer extends EventEmitter {
  constructor() { super(); this.sent = []; this.socket = { readyState: 1, OPEN: 1, send() {}, close() {} } }
  setDryRun() { return { enabled: false, scope: null } }
  sendSegments(_bot, messageType, targetId, segments) {
    this.sent.push({ messageType, targetId, text: segments.map((s) => s.data?.text ?? '').join('') })
    return Promise.resolve({ message_id: `mid${this.sent.length}` })
  }
  takeDryRunCalls() { return [] }
  sendForwardMsg() { return Promise.resolve({ message_id: 'fwd' }) }
  currentSocket() { return this.socket }
  async stop() {}
}

function makeCtx() {
  const handlers = new Map()
  const sessions = []
  const build = async (sessionId, setup) => {
    const record = { sessionId: String(sessionId), followups: [], sections: [], tools: [] }
    const agentCtx = {
      systemPrompt: { section: (section) => { record.sections.push(section) } },
      tools: { register: (tool) => { record.tools.push(tool); return tool }, guard: () => {} },
    }
    if (setup) await setup(agentCtx)
    sessions.push(record)
    const agent = {
      id: record.sessionId, status: 'idle', cancel: () => {},
      followup: (message) => { record.followups.push((message.content ?? []).map((b) => b.text ?? '').join('')) },
    }
    return { agent, dispose: async () => {} }
  }
  const ctx = {
    on: (event, handler) => {
      if (!handlers.has(event)) handlers.set(event, new Set())
      handlers.get(event).add(handler)
      return () => handlers.get(event)?.delete(handler)
    },
    get: () => undefined,
    agents: {
      create: async ({ sessionId, setup }) => build(sessionId ?? `mock-${sessions.length + 1}`, setup),
      resume: async ({ resumeSessionId, setup }) => build(resumeSessionId ?? `mock-r${sessions.length + 1}`, setup),
    },
    agentDefaultModel: { currentSelection: () => ({}) },
  }
  const emit = (sessionId, event) => { for (const h of handlers.get('session/event') ?? []) h({ id: sessionId }, event) }
  return { ctx, sessions, emit }
}

async function run({ sharedMemoryEnabled }) {
  const dir = mkdtempSync(join(tmpdir(), 'qq-shared-memory-'))
  const config = Config({
    cwd: dir, allowUsers: [1001, 1002], allowGroups: [2002], botQq: 999, adminUsers: [1001], sessionMode: 'chat',
    sessionResumeEnabled: false, actionAuditEnabled: false, memoryEnabled: true, sharedMemoryEnabled,
    ttsEnabled: false, sttEnabled: false, notifyEnabled: false, traceEnabled: false, recordInbound: false, injectEnabled: false,
  })
  const server = new StubServer()
  const mock = makeCtx()
  const bridge = new QQBridge(mock.ctx, config, server, { info() {}, warn() {}, error() {} })
  bridge.start()
  const frame = (messageType, userId, text, senderName) => ({
    bot: server.socket, messageType, groupId: messageType === 'group' ? 2002 : 0, userId, text,
    atMe: messageType === 'group', ats: messageType === 'group' ? [999] : [], reply: null, records: [], images: [], files: [],
    messageId: `m-${Math.random().toString(36).slice(2, 8)}`, senderName, raw: { message: [] },
  })
  const say = async (messageType, userId, text, name, answer) => {
    server.emit('message', frame(messageType, userId, text, name))
    await sleep(40)
    const session = mock.sessions.find((s) => s.followups.some((f) => f.includes(text)))
    assert.ok(session, `no session took: ${text}`)
    mock.emit(session.sessionId, { type: 'turn/start', data: { turn: 1 } })
    mock.emit(session.sessionId, { type: 'assistant/message', data: { message: { content: [{ type: 'text', text: answer }] } } })
    mock.emit(session.sessionId, { type: 'turn/end', data: { turn: 1, reason: { kind: 'completed' } } })
    await sleep(40)
    return session
  }
  try {
    const gege = await say('private', 1001, '我下周要去北京出差', '哥哥', '一路顺风')
    await say('private', 1002, '其实我有点怕黑', '路人乙', '开个小夜灯吧')
    const group = await say('group', 1002, '大家周末好呀', '路人乙', '周末好')
    const recall = (session, args = {}) => session.tools.find((t) => t.name === 'qq_memory_recall')?.execute(args, {})
    if (!sharedMemoryEnabled) {
      assert.equal(recall(group), undefined)
      assert.ok(group.sections.every((s) => !String(s.text).includes('qq_memory_recall')))
      return
    }
    // ① speaker recorded with the group line
    const groupMemory = JSON.parse(readFileSync(join(dir, 'qq-memory', 'g_2002.json'), 'utf8')).history
    assert.deepEqual(groupMemory.find((h) => h.role === 'user').who, { id: 1002, name: '路人乙' })
    // ② private chat recalls everything
    const fromPrivate = (await recall(gege)).detail
    for (const text of ['北京出差', '怕黑', '大家周末好呀', '周末好']) assert.match(fromPrivate, new RegExp(text))
    assert.match(fromPrivate, /路人乙\(1002\): 大家周末好呀/)
    // ③ group recalls groups + the speaker's own private chat, never someone else's
    const fromGroup = (await recall(group)).detail
    assert.match(fromGroup, /大家周末好呀/)
    assert.match(fromGroup, /怕黑/)
    assert.doesNotMatch(fromGroup, /北京/)
    assert.doesNotMatch((await recall(group, { query: '北京' })).detail, /北京出差/)
    assert.doesNotMatch((await recall(group, { chat: '1001' })).detail, /北京/)
    // ④ prompt explains the shared memory
    const prompt = group.sections.map((s) => s.text).join('\n')
    assert.match(prompt, /one memory across all of them/)
    assert.doesNotMatch(prompt, /so never mix up context between chats/)
  } finally {
    await bridge.stop?.()
    rmSync(dir, { recursive: true, force: true })
  }
}

await run({ sharedMemoryEnabled: true })
await run({ sharedMemoryEnabled: false })
console.log('shared-memory-bridge-unit ok')
process.exit(0)
