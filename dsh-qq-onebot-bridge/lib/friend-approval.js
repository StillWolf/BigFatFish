/** One-time, owner-authorized approval for a real incoming friend request. */
import { randomBytes } from 'node:crypto'
import { closeSync, existsSync, fsyncSync, openSync, readFileSync, renameSync, unlinkSync, writeFileSync } from 'node:fs'
import { dirname, join } from 'node:path'

function readState(file) {
  try {
    const value = JSON.parse(readFileSync(file, 'utf8'))
    return value?.version === 1 && value.requests && typeof value.requests === 'object' ? value : null
  } catch { return null }
}

function writeState(file, state) {
  const temp = join(dirname(file), `.friend-approval-${randomBytes(12).toString('hex')}.tmp`)
  let fd
  try {
    fd = openSync(temp, 'wx', 0o600)
    writeFileSync(fd, JSON.stringify(state) + '\n', 'utf8')
    fsyncSync(fd); closeSync(fd); fd = undefined
    renameSync(temp, file)
  } catch (error) {
    if (fd !== undefined) closeSync(fd)
    try { unlinkSync(temp) } catch { /* already renamed or absent */ }
    throw error
  }
}

export function authorizeFriend(file, value, now = () => Date.now()) {
  const text = String(value ?? '').trim()
  if (!/^[1-9][0-9]{4,14}$/.test(text) || !Number.isSafeInteger(Number(text))) throw new Error('请提供有效的 QQ 号')
  const existing = readState(file)
  if (!existing && existsSync(file)) throw new Error('好友授权记录无法读取，请先检查')
  const state = existing ?? {version: 1, requests: {}}
  const prior = state.requests[text]
  if (prior && ['attempted', 'uncertain'].includes(prior.status)) throw new Error('上次处理结果未知，请先人工核查')
  state.requests[text] = {status: 'pending', authorizedAt: now()}
  writeState(file, state)
  return {status: 'pending', userId: text}
}

export function friendOwnerAuthorized(file, route) {
  if (route?.messageType !== 'private') return false
  try {
    const value = JSON.parse(readFileSync(file, 'utf8'))
    return Array.isArray(value.owners) && value.owners.some(id => String(id) === String(route.targetId))
  } catch { return false }
}

export function isApprovedFriend(file, userId) {
  return readState(file)?.requests?.[String(userId)]?.status === 'approved'
}

/** A live friend-list response can resolve an earlier uncertain outcome. */
export function confirmExistingFriend(file, value, now = () => Date.now()) {
  const text = String(value ?? '').trim()
  if (!/^[1-9][0-9]{4,14}$/.test(text) || !Number.isSafeInteger(Number(text))) throw new Error('请提供有效的 QQ 号')
  const existing = readState(file)
  if (!existing && existsSync(file)) throw new Error('好友授权记录无法读取，请先检查')
  const state = existing ?? {version: 1, requests: {}}
  state.requests[text] = {status: 'approved', completedAt: now()}
  writeState(file, state)
  return {status: 'already_friend', userId: text}
}

/** Only a real incoming event for a previously authorized QQ may be approved. */
export async function approveAuthorizedFriend({ file, request, server, gate, now = () => Date.now() }) {
  if (request?.__injected || request?.__replayed || request?.requestType !== 'friend') return { handled: false }
  const id = Number(request.userId)
  const flag = String(request.flag ?? '')
  if (!Number.isSafeInteger(id) || id <= 0 || !flag) return { handled: false }
  const state = readState(file)
  const entry = state?.requests?.[String(id)]
  if (!entry) return { handled: false }
  if (entry.status !== 'pending') return { handled: true, status: entry.status }
  const socket = server.currentSocket()
  if (!socket) return { handled: true, status: 'pending' }
  const verdict = gate.check('set_friend_add_request', 'verify')
  if (!verdict.ok) return { handled: true, status: 'pending' }
  // Record intent before calling OneBot. A crash or timeout is uncertain and
  // cannot silently cause a duplicate approval attempt.
  entry.status = 'attempted'; entry.attemptedAt = now(); entry.claim = randomBytes(12).toString('hex')
  writeState(file, state)
  const finish = (status) => {
    const latest = readState(file)
    const current = latest?.requests?.[String(id)]
    if (!current || current.status !== 'attempted' || current.claim !== entry.claim) return false
    current.status = status; current.completedAt = now(); delete current.claim
    writeState(file, latest)
    return true
  }
  try {
    const result = await gate.run('set_friend_add_request', 'verify', 'preauthorized friend',
      () => server.setFriendAddRequest(socket, flag, true, ''))
    if (!result.ok || result.dryRun || result.value?.dryRun) {
      finish('pending')
      return { handled: true, status: 'pending' }
    } else {
      finish('approved')
      return { handled: true, status: 'approved' }
    }
  } catch (error) {
    // The call may have reached QQ even if no response came back.
    try { finish('uncertain') } catch { /* attempted remains on disk */ }
    return { handled: true, status: 'uncertain' }
  }
}
