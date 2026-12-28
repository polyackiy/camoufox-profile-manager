'use client'

import { useId, useRef, useState } from 'react'
import { CirclePause, Play, Square, TriangleAlert } from 'lucide-react'
import { useI18n } from './i18n-provider'

export type ReviewedTab = {
  profileId: string
  name: string
  tab: number
  origin: string
  width: number
  height: number
}

export type ReviewedGroup = {
  sessionId: string
  leader: ReviewedTab
  followers: readonly ReviewedTab[]
}

type Outcome = {
  profile_id: string
  last_acknowledged: number
  in_flight: number | null
  uncertain: boolean
}

export type ActionStatus = {
  id: string
  leader_id: string
  follower_ids: readonly string[]
  binding: Pick<ReviewedTab, 'origin' | 'width' | 'height' | 'tab'> | null
  phase: 'preparing' | 'paused' | 'starting' | 'running' | 'draining' | 'stopped' | 'failed'
  partial: boolean
  uncertain: boolean
  followers: readonly Outcome[]
}

export function compatibleGroup({ sessionId, leader, followers }: ReviewedGroup) {
  const members = [leader, ...followers]
  if (!sessionId.trim() || followers.length < 1 || followers.length > 3 ||
    new Set(members.map(item => item.profileId)).size !== members.length) return false
  try {
    const url = new URL(leader.origin)
    if (url.origin !== leader.origin || leader.origin.length > 128 ||
      !['http:', 'https:'].includes(url.protocol) || url.port === '0') return false
    if (!['localhost', '127.0.0.1'].includes(url.hostname)) {
      const labels = url.hostname.split('.')
      const suffix = labels.at(-1) ?? ''
      if (url.protocol !== 'https:' || url.port || labels.length < 2 ||
        !labels.every(label => /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(label)) ||
        !/^[a-z]{2,63}$/.test(suffix) ||
        ['test', 'example', 'invalid', 'localhost', 'local', 'internal', 'onion'].includes(suffix)) return false
    }
  } catch { return false }
  return members.every(item => item.profileId.trim() && item.origin === leader.origin &&
    item.width === leader.width && item.height === leader.height &&
    item.width > 0 && item.height > 0 && item.tab >= 0 &&
    [item.tab, item.width, item.height].every(n => Number.isInteger(n) && n <= 2147483647))
}

export function matchesReview({ sessionId, leader, followers }: ReviewedGroup, status: ActionStatus) {
  const binding = status.binding
  return sessionId === status.id && leader.profileId === status.leader_id &&
    status.follower_ids.length === followers.length &&
    followers.every((item, index) => item.profileId === status.follower_ids[index]) &&
    binding !== null && leader.tab === binding.tab && leader.origin === binding.origin &&
    leader.width === binding.width && leader.height === binding.height
}

export function readyToStart(group: ReviewedGroup, status: ActionStatus) {
  const { followers } = group
  return matchesReview(group, status) && compatibleGroup(group) && status.followers.length === followers.length &&
    followers.every((item, index) => {
      const row = status.followers[index]
      return row.profile_id === item.profileId && row.last_acknowledged === 0 &&
        row.in_flight === null && !row.uncertain
    }) && !status.partial && !status.uncertain
}

type Props = {
  group: ReviewedGroup
  status: ActionStatus
  onCommand: (command: 'start' | 'pause' | 'stop', reviewed: ReviewedGroup) => void
}

function StartReview({ onStart }: { onStart: () => void }) {
  const { t } = useI18n()
  const [checked, setChecked] = useState(false)
  const [sent, setSent] = useState(false)
  return <>
    <label className="flex w-full items-center gap-2">
      <input type="checkbox" className="size-4 shrink-0 accent-signal" checked={checked} disabled={sent}
        onChange={event => setChecked(event.target.checked)} />
      {t('I checked the leader, followers, tabs and origins.')}
    </label>
    <button type="button" className="btn btn-primary" disabled={!checked || sent}
      onClick={() => { setSent(true); onStart() }}>
      <Play size={14} aria-hidden />{t('Start')}
    </button>
  </>
}

/** Internal controlled view. The owner must independently verify every command. */
export function ReviewedActionPanel({ group, status, onCommand }: Props) {
  const { t } = useI18n()
  const title = useId()
  const stop = useRef<HTMLButtonElement>(null)
  const summary = useRef<HTMLParagraphElement>(null)
  const { leader, followers } = group
  const { phase } = status
  const matches = matchesReview(group, status)
  const ready = readyToStart(group, status)
  const phaseLabel = {
    preparing: t('Preparing'), paused: t('Paused'), starting: t('Starting'),
    running: t('Running'), draining: t('Waiting for pending actions'),
    stopped: t('Stopped'), failed: t('Failed'),
  }[phase]
  const finished = phase === 'stopped' || phase === 'failed'
  const warning = status.uncertain || status.followers.some(row => row.uncertain)
  return <section aria-labelledby={title} className="space-y-4 rounded-lg border border-line-strong bg-surface p-4">
    <header className="flex flex-wrap items-center justify-between gap-2">
      <h2 id={title} className="text-base font-semibold">{t('Review synchronized actions')}</h2>
      <p role="status" tabIndex={-1} ref={summary} className={phase === 'running' ? 'text-signal' : 'text-ink-dim'}>{phaseLabel}</p>
    </header>
    <p className="text-ink-dim">{t('Only clicks and scrolling are shared. Check that the same controls appear in each window. Clicks can make permanent changes.')}</p>
    <ul className="divide-y divide-line border-y border-line">
      {[leader, ...followers].map((item, index) => {
        const row = matches && index > 0 ? status.followers.find(f => f.profile_id === item.profileId) : undefined
        return <li key={index} className="flex flex-wrap items-center justify-between gap-2 py-3 [overflow-wrap:anywhere]">
          <div>
            <p className="font-semibold"><span className="mr-2 text-ink-dim">{index ? t('Follower') : t('Leader')}</span><bdi>{item.name}</bdi></p>
            <p className="font-mono text-xs text-ink-dim"><bdi>{item.profileId}</bdi> · {t('Tab {number}', { number: item.tab })}</p>
          </div>
          <div className="font-mono text-xs"><bdi>{item.origin}</bdi><p className="text-ink-dim">{item.width} × {item.height}</p></div>
          {row && <div>
            <p>{t('Last acknowledged: {number}', { number: row.last_acknowledged || '—' })}</p>
            {row.in_flight !== null && <p className="text-ink-dim">{t('In progress: {number}', { number: row.in_flight })}</p>}
            {row.uncertain && <p className="text-warn">{t('Outcome unknown')}</p>}
          </div>}
        </li>
      })}
    </ul>
    {!matches && phase !== 'preparing' && <p role="alert" className="text-warn">
      {t('Session or tab details changed. Review the group again.')}
    </p>}
    {phase === 'paused' && matches && !ready && <p role="alert" className="text-warn">
      {t('Review blocked. Check 2–4 distinct profiles, exact tabs, matching site addresses and equal viewports.')}
    </p>}
    {matches && (status.partial || warning) && <div role="alert" className="flex gap-2 text-warn">
      <TriangleAlert size={16} className="shrink-0" aria-hidden />
      <div>
        {status.partial && <p>{t('Followers acknowledged different actions.')}</p>}
        {warning && <p>{t('Some outcomes are unknown. Check each tab before acting again.')}</p>}
      </div>
    </div>}
    <p className="text-ink-dim">{t('Pause and Stop end this session. A new review is required. Actions are never replayed.')}</p>
    <div className="flex flex-wrap items-center gap-3">
      {phase === 'paused' && ready && <StartReview key={JSON.stringify(group)} onStart={() => {
        stop.current?.focus()
        onCommand('start', group)
      }} />}
      {matches && phase === 'running' && <button type="button" className="btn btn-default" onClick={() => {
        summary.current?.focus()
        onCommand('pause', group)
      }}><CirclePause size={15} aria-hidden />{t('Pause')}</button>}
      {!finished && phase !== 'draining' && <button type="button" ref={stop} className="btn btn-danger" onClick={() => {
        summary.current?.focus()
        onCommand('stop', group)
      }}><Square size={13} aria-hidden />{t('Stop')}</button>}
    </div>
  </section>
}
