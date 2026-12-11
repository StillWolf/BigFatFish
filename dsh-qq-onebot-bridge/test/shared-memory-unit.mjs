import assert from 'node:assert/strict'
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { memoryWho, parseMemoryFile, recallMemories } from '../lib/shared-memory.js'

const dir = mkdtempSync(join(tmpdir(), 'fish-shared-memory-'))
const write = (name, history, updatedAt) => writeFileSync(join(dir, name), JSON.stringify({ updatedAt, history }))
const t = (m) => Date.UTC(2026, 11, 10, 2, m)

try {
  write('u_100000002.json', [
    { role: 'user', text: '明天我要去体检，别告诉别人', ts: t(1), who: { id: 100000002, name: '哥哥' } },
    { role: 'assistant', text: '好，体检顺利', ts: t(2) },
  ], t(2))
  write('u_100000077.json', [
    { role: 'user', text: '我新养了一只橘猫', ts: t(3), who: { id: 100000077, name: '路人甲' } },
    { role: 'assistant', text: '橘猫好可爱', ts: t(4) },
  ], t(4))
  write('g_200000001.json', [
    { role: 'user', text: '周末去爬山吗', ts: t(5), who: { id: 100000077, name: '路人甲' } },
    { role: 'user', text: '【作息】到了水群时间', ts: t(6), who: { system: true } },
    { role: 'assistant', text: '我也想去爬山', ts: t(7) },
    { role: 'user', text: '旧记录没有说话人', ts: t(8) },
  ], t(8))
  writeFileSync(join(dir, 'broken.json'), '{')
  writeFileSync(join(dir, 'u_bad.json'), '{"history":[]}')

  // Private chats can recall everything, including other people's private chats.
  const priv = recallMemories(dir, { route: { messageType: 'private', targetId: 100000002 }, speakerId: 100000002, currentKey: 'u:100000002' })
  assert.match(priv, /私聊 100000077（路人甲）/)
  assert.match(priv, /私聊 100000002（哥哥）（就是当前对话）/)
  assert.match(priv, /群 200000001/)
  assert.match(priv, /路人甲\(100000077\): 周末去爬山吗/)
  assert.match(priv, /（系统提示）: 【作息】到了水群时间/)
  assert.match(priv, /群友: 旧记录没有说话人/)
  assert.match(priv, /\[12\/10 10:0\d\]/) // Asia/Shanghai clock
  assert.doesNotMatch(priv, new RegExp(dir.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')))

  // In a group, someone else's private chat must never come out, whatever is asked.
  const group = (speakerId, args = {}) => recallMemories(dir, { route: { messageType: 'group', targetId: 200000001 }, speakerId, currentKey: 'g:200000001', ...args })
  for (const args of [{}, { query: '体检' }, { chat: '100000002' }, { chat: '哥哥' }]) {
    const out = group(100000077, args)
    assert.doesNotMatch(out, /体检/, JSON.stringify(args))
    assert.match(out, /别人的私聊内容不在群里提/)
  }
  // ...but the speaker's own private chat is theirs to bring up.
  assert.match(group(100000077, { query: '橘猫' }), /我新养了一只橘猫/)
  assert.match(group(100000002, { query: '体检' }), /明天我要去体检/)

  // Keyword and person filters.
  const climb = recallMemories(dir, { route: { messageType: 'private', targetId: 100000002 }, query: '爬山' })
  assert.match(climb, /周末去爬山吗/); assert.match(climb, /我也想去爬山/); assert.doesNotMatch(climb, /橘猫/)
  const byPerson = recallMemories(dir, { route: { messageType: 'private', targetId: 100000002 }, chat: '路人甲' })
  assert.match(byPerson, /橘猫/); assert.match(byPerson, /周末去爬山吗/); assert.doesNotMatch(byPerson, /体检/)
  assert.match(recallMemories(dir, { route: { messageType: 'private', targetId: 1 }, query: '不存在的词' }), /没有找到相关记录/)

  // who: system turns and real senders.
  assert.deepEqual(memoryWho({ __proactive: true, userId: 1 }), { system: true })
  assert.deepEqual(memoryWho({ userId: 100000077, senderName: ' 路人甲 ' }), { id: 100000077, name: '路人甲' })
  assert.equal(memoryWho({ userId: 0 }), null)
  assert.deepEqual(parseMemoryFile('g_1_u_2.json'), { key: 'g:1:u:2', kind: 'group', id: '1' })
  assert.equal(parseMemoryFile('notes.json'), null)
  assert.match(recallMemories(join(dir, 'missing'), { route: { messageType: 'private' } }), /还没有任何对话记录/)
  console.log('shared-memory-unit ok')
} finally {
  rmSync(dir, { recursive: true, force: true })
}
