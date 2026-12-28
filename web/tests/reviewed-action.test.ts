import assert from 'node:assert/strict'
import test from 'node:test'
import { compatibleGroup, matchesReview, type ActionStatus } from '../src/components/reviewed-action-panel'

const leader = { name: 'A', profileId: 'leader', tab: 0, origin: 'http://localhost:8000', width: 900, height: 700 }
const follower = { ...leader, profileId: 'follower' }
const group = { leader, followers: [follower], sessionId: 'review' }

test('only two to four distinct reviewed profiles may start', () => {
  assert.ok(compatibleGroup(group))
  const followers = [1, 2, 3].map(n => ({ ...follower, profileId: String(n) }))
  assert.ok(compatibleGroup({ ...group, followers }))
  for (const invalid of [[], [leader], [follower, follower], [...followers, follower]]) {
    assert.equal(compatibleGroup({ ...group, followers: invalid }), false)
  }
  assert.equal(compatibleGroup({ ...group, sessionId: '' }), false)
})

test('require exact approved origins, valid tabs and matching positive viewports', () => {
  for (const change of [{ width: 899 }, { height: 690 }, { tab: -1 }, { tab: 0.1 }, { origin: 'http://localhost:8001' }]) {
    assert.equal(compatibleGroup({ ...group, followers: [{ ...follower, ...change }] }), false)
  }
  for (const change of [{ width: 0 }, { height: 2 ** 31 }, { origin: 'http://example.org' },
    { origin: 'https://example.org:9443' }, { origin: 'https://127.0.0.2' },
    { origin: 'https://example.local' }, { origin: 'https://a.example.test' },
    { origin: 'http://localhost/path' }, { origin: 'http://user@localhost' }, { origin: 'invalid' }]) {
    assert.equal(compatibleGroup({ ...group, leader: { ...leader, ...change }, followers: [{ ...follower, ...change }] }), false)
  }
})

test('only the exact session, membership and leader binding match a review', () => {
  const snapshot: ActionStatus = {
    id: 'review', leader_id: leader.profileId, follower_ids: [follower.profileId], binding: leader,
    phase: 'paused', partial: false, uncertain: false,
    followers: [{ profile_id: follower.profileId, last_acknowledged: 0, in_flight: null, uncertain: false }],
  }
  assert.ok(matchesReview(group, snapshot))
  for (const change of [{ id: 'old' }, { leader_id: 'other' }, { follower_ids: ['other'] },
    { follower_ids: [] }, { binding: null }, { binding: { ...leader, tab: 1 } },
    { binding: { ...leader, width: 901 } }, { binding: { ...leader, origin: 'http://localhost:9000' } }]) {
    assert.equal(matchesReview(group, { ...snapshot, ...change }), false)
  }
})

test('approve only the same canonical HTTPS site for all real tabs', () => {
  const origin = 'https://docs.python.org'
  assert.ok(compatibleGroup({ ...group, leader: { ...leader, origin }, followers: [{ ...follower, origin }] }))
  assert.equal(compatibleGroup({ ...group, leader: { ...leader, origin }, followers: [{ ...follower, origin: 'https://python.org' }] }), false)
})
