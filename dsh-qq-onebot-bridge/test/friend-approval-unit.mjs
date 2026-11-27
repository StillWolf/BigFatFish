import assert from 'node:assert/strict'
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { approveAuthorizedFriend, authorizeFriend, confirmExistingFriend, friendOwnerAuthorized, isApprovedFriend } from '../lib/friend-approval.js'

const dir = mkdtempSync(join(tmpdir(), 'fish-friend-test-'))
const file = join(dir, 'authorizations.json')
const create = () => writeFileSync(file, JSON.stringify({version: 1, requests: {'123456789': {status: 'pending'}}}))
let sends = 0
const server = {currentSocket: () => ({}), setFriendAddRequest: async (_socket, flag, approve) => {
  assert.equal(flag, 'sample-flag'); assert.equal(approve, true); sends++
}}
const gate = {check: () => ({ok: true}), run: async (_a, _b, _c, fn) => ({ok: true, value: await fn()})}
const event = {requestType: 'friend', userId: 123456789, flag: 'sample-flag'}
try {
  create()
  for (const altered of [{...event, userId: 123456780}, {...event, requestType: 'group'},
                         {...event, __injected: true}, {...event, __replayed: true}]) {
    assert.equal((await approveAuthorizedFriend({file, request: altered, server, gate})).handled, false)
  }
  assert.equal(sends, 0)
  const [a, b] = await Promise.all([approveAuthorizedFriend({file, request: event, server, gate}),
                                     approveAuthorizedFriend({file, request: event, server, gate})])
  assert.equal(sends, 1); assert.equal(a.status, 'approved'); assert.equal(b.status, 'attempted')
  assert.equal(JSON.parse(readFileSync(file)).requests['123456789'].status, 'approved')
  create(); server.setFriendAddRequest = async () => { sends++; throw new Error('synthetic timeout') }
  assert.equal((await approveAuthorizedFriend({file, request: event, server, gate})).status, 'uncertain')
  assert.equal((await approveAuthorizedFriend({file, request: event, server, gate})).status, 'uncertain')
  assert.equal(sends, 2)
  assert.throws(() => authorizeFriend(file, '123456789'), /结果未知/)
  assert.throws(() => authorizeFriend(file, 'nope'), /QQ/)
  const owners = join(dir, 'owners.json')
  writeFileSync(owners, JSON.stringify({owners: ['777777777']}))
  assert.equal(friendOwnerAuthorized(owners, {messageType:'private', targetId:777777777}), true)
  assert.equal(friendOwnerAuthorized(owners, {messageType:'group', targetId:777777777}), false)
  assert.equal(friendOwnerAuthorized(owners, {messageType:'private', targetId:888888888}), false)
  confirmExistingFriend(file, '123456789')
  assert.equal(isApprovedFriend(file, 123456789), true)
  assert.equal(authorizeFriend(file, '123456789').status, 'pending')
  server.setFriendAddRequest = async () => { authorizeFriend(file, '234567890'); return {dryRun:true} }
  const dry = await approveAuthorizedFriend({file, request:event, server, gate})
  assert.equal(dry.status, 'pending')
  assert.equal(JSON.parse(readFileSync(file)).requests['234567890'].status, 'pending')
  console.log('one-time friend approval checks passed')
} finally { rmSync(dir, {recursive: true, force: true}) }
