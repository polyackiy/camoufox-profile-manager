import { API_BASE_URL, type Profile } from './api'
import { compatibleGroup, matchesReview, readyToStart, type ActionStatus, type ReviewedGroup } from '../components/reviewed-action-panel'

type Member = Pick<Profile, 'name' | 'id'>
type Status = ActionStatus & { origin: string; reason: string | null }
export type Snapshot = { status: Status; group?: ReviewedGroup }
type Command = 'start' | 'stop' | 'pause'

export function localManager(location: Location) {
  return ['localhost', '127.0.0.1', '[::1]'].includes(location.hostname) &&
    new URL(API_BASE_URL, location.href).origin === location.origin
}

async function post<T>(action: Command | 'prepare' | 'status', body: object): Promise<T> {
  const response = await fetch(`${API_BASE_URL}/api/v1/action-sync/${action}`, {
    method: 'POST', credentials: 'same-origin', mode: 'same-origin', redirect: 'error',
    cache: 'no-store', keepalive: action === 'stop' || action === 'pause',
    signal: AbortSignal.timeout(action === 'prepare' ? 15000 : 6000),
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  })
  if (!response.ok) throw new Error('Action request failed')
  return response.json()
}

export const finished = ({ phase }: Status) => phase === 'stopped' || phase === 'failed'

/** One dialog owns one attempt. Only status reads repeat. */
export function liveSession(leader: Member, followers: Member[], publish: (snapshot: Snapshot | null) => void) {
  const selection = { leader_id: leader.id, follower_ids: followers.map(f => f.id) }
  let id = ''
  let current: Status | undefined
  let group: ReviewedGroup | undefined
  let timer: ReturnType<typeof setTimeout>
  let disposed = false
  let starting = false
  let stopping = false

  function dispose() {
    clearTimeout(timer)
    disposed = true
    if (id && !stopping && !(current && finished(current))) {
      stopping = true
      void post('stop', { id }).catch(() => undefined)
    }
  }

  function lost() {
    if (disposed || (current && finished(current))) return
    dispose()
    publish(null)
  }

  async function poll() {
    try {
      const status = await post<Status>('status', { id })
      if (!disposed) accept(status)
    } catch { lost() }
  }

  function accept(status: Status) {
    const { binding, origin, phase } = status
    if (!id || status.id !== id || status.leader_id !== leader.id ||
      status.follower_ids.length !== followers.length ||
      followers.some((f, i) => status.follower_ids[i] !== f.id) ||
      (current && origin !== current.origin) || (group && !matchesReview(group, status))) return lost()

    // Freeze the first binding. A later change must never refresh consent in place.
    if (!group && binding) {
      group = {
        sessionId: id, leader: { ...binding, profileId: leader.id, name: leader.name },
        followers: followers.map(f => ({ ...binding, tab: 1, profileId: f.id, name: f.name })),
      }
      if (binding.origin !== origin || !compatibleGroup(group)) return lost()
    }
    if (!group && ['paused', 'starting', 'running'].includes(phase)) return lost()
    if (!starting && (phase === 'running' || phase === 'starting')) return lost()
    current = status
    if (!finished(status)) timer = setTimeout(poll, 1000)
    publish({ status: stopping && !finished(status) ? { ...status, phase: 'draining' } : status, group })
  }

  async function prepare() {
    try {
      const status = await post<Status>('prepare', selection)
      id = status.id
      // Close may have happened while the server was assigning an ID.
      if (disposed) dispose()
      else accept(status)
    } catch { lost() }
  }

  async function command(action: Command, reviewed?: ReviewedGroup) {
    if (disposed || stopping || !current || finished(current)) return
    const { binding, phase } = current
    if (action === 'start') {
      if (starting || phase !== 'paused' || !group || group !== reviewed || !readyToStart(group, current)) return
      starting = true
    } else {
      if (action === 'pause' && phase !== 'running') return
      stopping = true
      publish({ status: { ...current, phase: 'draining' }, group })
    }
    try {
      const result = await post<{ ok: boolean }>(action, action === 'start' ? { id, binding, ...selection } : { id })
      if (!result.ok) lost()
    } catch { lost() }
  }

  void prepare()
  return { command, dispose }
}
