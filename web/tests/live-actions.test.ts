import assert from 'node:assert/strict'
import test, { type TestContext } from 'node:test'
import { setImmediate } from 'node:timers/promises'
import { liveSession, type Snapshot } from '../src/lib/live-actions'

const leader = { id: 'leader01', name: 'Leader' }
const follower = { id: 'follow01', name: 'Follower' }
const selection = { leader_id: leader.id, follower_ids: [follower.id] }
const binding = { origin: 'http://localhost:8001', tab: 4, width: 900, height: 700 }
const paused = {
  ...selection, id: 'session', phase: 'paused', binding, origin: binding.origin,
  partial: false, uncertain: false, reason: null,
  followers: [{ profile_id: follower.id, last_acknowledged: 0, in_flight: null, uncertain: false }],
}

function attempt(t: TestContext, responses: unknown[]) {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const requests: { action: string; body: object; init: RequestInit }[] = []
  t.mock.method(globalThis, 'fetch', async (url: string, init: RequestInit) => {
    requests.push({ action: url.split('/').pop()!, body: JSON.parse(String(init.body)), init })
    const response = responses.shift()
    if (response instanceof Error) throw response
    return Response.json(response ?? { ok: true })
  })
  const updates: (Snapshot | null)[] = []
  const session = liveSession(leader, [follower], value => updates.push(value))
  t.after(session.dispose)
  return { requests, updates, session }
}

test('cookie-only preparation sends IDs, then Start requires the exact frozen review and runs once', async t => {
  const { requests, updates, session } = attempt(t, [{ ...paused, phase: 'preparing', binding: null }, paused])
  await setImmediate()
  assert.deepEqual(requests[0].body, selection)
  assert.equal(requests[0].init.credentials, 'same-origin')
  assert.deepEqual(requests[0].init.headers, { 'Content-Type': 'application/json' })
  assert.equal(updates[0]?.group, undefined)
  t.mock.timers.tick(1000)
  await setImmediate()
  const group = updates[1]?.group
  assert.ok(group)
  assert.equal(group.followers[0].tab, 1)
  await session.command('start', { ...group, sessionId: 'stale' })
  assert.equal(requests.length, 2)
  await session.command('start', group)
  await session.command('start', group)
  assert.deepEqual(requests.map(r => r.action), ['prepare', 'status', 'start'])
  assert.deepEqual(requests[2].body, { ...selection, binding, id: paused.id })
})

for (const next of [new Error('lost'), { ...paused, id: 'different' }, { ...paused, binding: { ...binding, width: 800 } }]) {
  test('lost or changed status invalidates consent and stops the original session: ' + JSON.stringify(next), async t => {
    const { requests, updates, session } = attempt(t, [paused, next])
    await setImmediate()
    t.mock.timers.tick(1000)
    await setImmediate()
    assert.equal(updates[1], null)
    await session.command('start', updates[0]?.group)
    session.dispose()
    t.mock.timers.tick(5000)
    assert.deepEqual(requests.map(r => r.action), ['prepare', 'status', 'stop'])
    assert.deepEqual(requests[2].body, { id: paused.id })
  })
}

test('closing during preparation stops the late session exactly once', async t => {
  const { requests, updates, session } = attempt(t, [paused])
  session.dispose()
  await setImmediate()
  assert.deepEqual(requests.map(r => r.action), ['prepare', 'stop'])
  assert.equal(requests[1].init.keepalive, true)
  assert.deepEqual(updates, [])
})

test('pause drains until the final acknowledgements and never restarts polling', async t => {
  const running = { ...paused, phase: 'running' }
  const stopped = { ...running, phase: 'stopped', reason: 'paused', uncertain: true }
  const { requests, updates, session } = attempt(t, [paused, { ok: true }, running, { ok: true }, stopped])
  await setImmediate()
  await session.command('start', updates[0]?.group)
  t.mock.timers.tick(1000)
  await setImmediate()
  await session.command('pause')
  await session.command('pause')
  assert.equal(updates.at(-1)?.status.phase, 'draining')
  t.mock.timers.tick(1000)
  await setImmediate()
  assert.deepEqual(updates.at(-1)?.status, stopped)
  t.mock.timers.tick(5000)
  session.dispose()
  assert.deepEqual(requests.map(r => r.action), ['prepare', 'start', 'status', 'pause', 'status'])
})

test('an unconfirmed Start requests Stop once and never replays Start', async t => {
  const { requests, updates, session } = attempt(t, [paused, new Error('timeout')])
  await setImmediate()
  await session.command('start', updates[0]?.group)
  await session.command('start', updates[0]?.group)
  assert.equal(updates.at(-1), null)
  t.mock.timers.tick(5000)
  assert.deepEqual(requests.map(r => r.action), ['prepare', 'start', 'stop'])
})
