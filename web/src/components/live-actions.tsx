'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import type { Profile } from '@/lib/api'
import { finished, liveSession, localManager, type Snapshot } from '@/lib/live-actions'
import { useI18n } from './i18n-provider'
import { Modal } from './modal'
import { ReviewedActionPanel } from './reviewed-action-panel'

type Props = { profiles: Profile[]; running: ReadonlySet<string> }

export function LiveActions(props: Props) {
  const { t } = useI18n()
  const [open, setOpen] = useState(false)
  const close = useCallback(() => setOpen(false), [])
  if (typeof window === 'undefined' || !localManager(window.location)) return null
  return <>
    <button className="btn btn-default" aria-haspopup="dialog" onClick={() => setOpen(true)}>
      {t('Synchronize actions')}
    </button>
    {open && <ActionDialog {...props} onClose={close} />}
  </>
}

function ActionDialog({ profiles, running, onClose }: Props & { onClose: () => void }) {
  const { t } = useI18n()
  const [leaderId, setLeaderId] = useState('')
  const [ids, setIds] = useState<string[]>([])
  const [view, setView] = useState<Snapshot | 'waiting' | 'lost'>()
  const session = useRef<ReturnType<typeof liveSession> | null>(null)
  useEffect(() => {
    const close = () => {
      session.current?.dispose()
      onClose()
    }
    window.addEventListener('pagehide', close)
    return () => {
      window.removeEventListener('pagehide', close)
      session.current?.dispose()
    }
  }, [onClose])

  const stopped = profiles.filter(p => !running.has(p.id))
  const active = profiles.filter(p => running.has(p.id))
  const leader = stopped.find(p => p.id === leaderId)
  const followers = active.filter(p => ids.includes(p.id))
  const valid = leader && followers.length > 0 && followers.length <= 3
  const snapshot = typeof view === 'object' ? view : undefined
  const status = snapshot?.status
  const ended = status && finished(status)
  const check = t('Check the profiles, tabs and window sizes. Close the leader manually before a new review.')

  return <Modal open title={t('Synchronize actions')} width={700} onClose={onClose}>
    <div className="space-y-4">
      <p className="text-ink-dim">{t('Use only local test pages you control. Keep this dialog open. Sessions last up to 120 seconds.')}</p>
      {!view && <>
        <p>{t('Select a stopped leader and 1–3 running followers. Keep exactly one tab open in each follower on the same local test page. Match all window sizes.')}</p>
        <label className="block space-y-1">
          <span>{t('Leader')}</span>
          <select className="field" data-modal-autofocus aria-label={t('Leader')} value={leader?.id ?? ''}
            onChange={event => setLeaderId(event.target.value)}>
            <option value="">{t('Choose a profile')}</option>
            {stopped.map(p => <option key={p.id} value={p.id}>{p.name} · {p.id}</option>)}
          </select>
        </label>
        <fieldset>
          <legend className="mb-1">{t('Followers')}</legend>
          <div className="max-h-48 divide-y divide-line overflow-y-auto rounded border border-line">
            {!active.length && <p className="p-3 text-ink-dim">{t('Start a follower from Profiles first.')}</p>}
            {active.map(p => <label key={p.id} className="flex items-center gap-2 p-3 [overflow-wrap:anywhere]">
              <input type="checkbox" className="size-4 shrink-0 accent-signal" value={p.id}
                checked={ids.includes(p.id)} disabled={followers.length >= 3 && !ids.includes(p.id)}
                onChange={event => setIds([...followers.filter(f => f.id !== p.id).map(f => f.id), ...(event.target.checked ? [p.id] : [])])} />
              <bdi>{p.name}</bdi><bdi className="font-mono text-xs text-ink-dim">{p.id}</bdi>
            </label>)}
          </div>
        </fieldset>
        <p>{t('Prepare opens the leader. Manually navigate its existing tab to the same test page.')}</p>
        <button className="btn btn-primary" disabled={!valid} onClick={() => {
          if (!valid || session.current) return
          setView('waiting')
          session.current = liveSession(leader, followers, next => setView(next ?? 'lost'))
        }}>{t('Prepare')}</button>
      </>}
      {view === 'waiting' && <p role="status">{t('Preparing')}</p>}
      {view === 'lost' && <p role="alert" className="text-warn">
        {t('Cannot confirm session status. Stop interacting with the tabs and check each one.')} {check}
      </p>}
      {status && (snapshot?.group
        ? <ReviewedActionPanel status={status} group={snapshot.group}
            onCommand={(action, reviewed) => void session.current?.command(action, reviewed)} />
        : <>
          <p role="status">{ended ? (status.phase === 'failed' ? t('Failed') : t('Stopped'))
            : status.phase === 'draining' ? t('Waiting for pending actions') : t('Preparing')}</p>
          {status.phase === 'preparing' && <>
            <p>{t('Manually open the same test page in the existing leader tab. Match the window sizes.')}</p>
            <p className="font-mono"><bdi>{status.origin}</bdi></p>
            <button type="button" className="btn btn-danger" onClick={() => void session.current?.command('stop')}>{t('Stop')}</button>
          </>}
        </>)}
      {ended && <p role="status">
        {status.reason === 'viewport_mismatch'
          ? t('Page sizes differ. Close the leader, match the window sizes and zoom, then prepare again.')
          : status.phase === 'failed' || (status.reason && !['requested', 'paused'].includes(status.reason))
          ? check : t('Close the leader manually before a new review.')}
      </p>}
    </div>
  </Modal>
}
