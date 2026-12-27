import { createRoot } from 'react-dom/client'
import { useState } from 'react'
import { I18nProvider, useI18n } from '../src/components/i18n-provider'
import { LanguageSelector } from '../src/components/language-selector'
import { ReviewedActionPanel, type ActionStatus } from '../src/components/reviewed-action-panel'

function Demo() {
  const { t } = useI18n()
  const [generation, next] = useState(1)
  const [scenario, select] = useState('normal')
  const [started, setStarted] = useState(false)
  const [phase, change] = useState<ActionStatus['phase']>('paused')
  const leader = { profileId: 'demo-01', name: 'Atlas', tab: 4, origin: 'http://127.0.0.1:8000', width: 900, height: 700 }
  const followers = [
    { ...leader, profileId: 'demo-02', name: 'Birch', tab: 8 },
    { ...leader, profileId: 'demo-03', name: 'Cedar', tab: 2, width: scenario === 'mismatch' ? 800 : 900 },
  ]
  const partial = started && scenario === 'partial' && phase === 'stopped'
  const active = phase === 'running' || phase === 'draining'
  return <main className="mx-auto max-w-3xl space-y-5 px-4 py-8">
    <div className="flex flex-wrap items-end gap-3">
      <strong className="mr-auto self-center text-warn">{t('DEMO · No browser connection')}</strong>
      <LanguageSelector />
      <label className="flex flex-col gap-1 text-ink-dim">{t('Fixture')}
        <select className="field" disabled={active} value={scenario} onChange={event => {
          select(event.target.value)
          setStarted(false)
          next(generation + 1)
          change('paused')
        }}>
          <option value="normal">{t('Normal')}</option>
          <option value="mismatch">{t('Viewport mismatch')}</option>
          <option value="stale">{t('Different session')}</option>
          <option value="partial">{t('Partial + unknown')}</option>
        </select>
      </label>
      <button type="button" className="btn btn-default" disabled={active} onClick={() => {
        setStarted(false)
        next(generation + 1)
        change('paused')
      }}>{t('New review')}</button>
    </div>
    <ReviewedActionPanel group={{ sessionId: String(generation), leader, followers }}
      status={{
        id: scenario === 'stale' ? 'expired' : String(generation),
        leader_id: leader.profileId, follower_ids: followers.map(item => item.profileId),
        binding: leader, phase, partial, uncertain: partial,
        followers: followers.map(({ profileId }, i) => ({
          profile_id: profileId, last_acknowledged: !started ? 0 : i && (active || partial) ? 4 : 5,
          uncertain: partial && i === 1, in_flight: started && active && i === 1 ? 5 : null,
        })),
      }}
      onCommand={command => {
        if (command === 'start') { setStarted(true); change('running') }
        else {
          change('draining')
          setTimeout(() => change('stopped'), 500)
        }
      }} />
  </main>
}

createRoot(document.getElementById('root')!).render(<I18nProvider><Demo /></I18nProvider>)
