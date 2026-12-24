'use client'

import { useEffect, useMemo, useState } from 'react'
import { useAuth } from '@/components/login-gate'
import { Check, Info, LoaderCircle, RefreshCw, TriangleAlert, X } from 'lucide-react'

import { useI18n } from '@/components/i18n-provider'
import type { Translator } from '@/lib/i18n'
import { translateProxyDiagnostic } from '@/lib/diagnostics'
import { Modal } from '@/components/modal'
import { proxyAuthenticationError } from '@/lib/proxy-auth'
import { ProxyProtocolHelp } from '@/components/proxy-protocol-help'
import { useToast } from '@/components/toast'
import {
  hasGeography,
  isStaleWrite,
  OS_LABELS,
  presetsAPI,
  profilesAPI,
  type DevicePreset,
  type FingerprintSummary,
  type Group,
  type Profile,
  type ProxyCheck,
} from '@/lib/api'

interface FormState {
  name: string
  tags: string
  group: string
  status: string
  notes: string
  os: string
  executablePath: string
  proxyAuth: 'relay' | 'native'
  browserUi: 'desktop' | 'camoufox'
  timezone: string
  languages: string
  hardwareConcurrency: string
  windowWidth: string
  windowHeight: string
  webrtcMode: string
  stableCanvas: boolean
  stripeCheckoutDomain: string
  geoMode: 'auto' | 'manual'
  latitude: string
  longitude: string
  proxyType: string
  proxyServer: string
  proxyUsername: string
  proxyPassword: string
}

const EMPTY: FormState = {
  name: '',
  tags: '',
  group: '',
  status: 'active',
  notes: '',
  os: 'windows',
  executablePath: '',
  proxyAuth: 'relay',
  browserUi: 'desktop',
  timezone: '',
  languages: '',
  hardwareConcurrency: '',
  windowWidth: '1280',
  windowHeight: '720',
  webrtcMode: 'replace',
  stableCanvas: false,
  stripeCheckoutDomain: '',
  geoMode: 'auto',
  latitude: '',
  longitude: '',
  proxyType: 'http',
  proxyServer: '',
  proxyUsername: '',
  proxyPassword: '',
}

function fromProfile(profile: Profile): FormState {
  const bs = profile.browser_settings ?? {}
  const proxy = profile.proxy_config ?? {}
  const geo = bs.geolocation
  const lat = geo?.lat ?? geo?.latitude
  const lon = geo?.lon ?? geo?.longitude
  return {
    name: profile.name,
    tags: (profile.tags ?? []).join(', '),
    group: profile.group ?? '',
    status: profile.status,
    notes: profile.notes ?? '',
    os: bs.os ?? 'windows',
    executablePath: bs.executable_path ?? '',
    proxyAuth: bs.proxy_auth ?? 'relay',
    browserUi: bs.browser_ui ?? 'desktop',
    timezone: bs.timezone ?? '',
    languages: (bs.languages ?? []).join(', '),
    hardwareConcurrency: bs.hardware_concurrency ? String(bs.hardware_concurrency) : '',
    windowWidth: String(bs.window_width ?? 1280),
    windowHeight: String(bs.window_height ?? 720),
    webrtcMode: bs.webrtc_mode ?? 'replace',
    stableCanvas: bs.stable_canvas ?? false,
    stripeCheckoutDomain: bs.stripe_checkout_domain ?? '',
    geoMode: lat != null && lon != null ? 'manual' : 'auto',
    latitude: lat != null ? String(lat) : '',
    longitude: lon != null ? String(lon) : '',
    proxyType: proxy.type ?? 'http',
    proxyServer: proxy.server ?? '',
    proxyUsername: proxy.username ?? '',
    proxyPassword: proxy.password ?? '',
  }
}

/**
 * Which fields differ between the profile this form was opened on and the one
 * now stored — the answer to "changed how?", which is the only part of a
 * conflict a user can act on.
 */
function describeChanges(before: Profile | null, after: Profile, t: Translator): string {
  if (!before) return ''
  const fields: string[] = []
  if (before.name !== after.name) fields.push(t('name is now "{name}"', { name: after.name }))
  if ((before.group ?? null) !== (after.group ?? null))
    fields.push(after.group ? t('group is now "{group}"', { group: after.group }) : t('group was cleared'))
  if (before.status !== after.status) fields.push(t('status is now {status}', { status: t(after.status) }))
  if ((before.notes ?? '') !== (after.notes ?? '')) fields.push(t('notes changed'))
  if (JSON.stringify(before.proxy_config ?? null) !== JSON.stringify(after.proxy_config ?? null))
    fields.push(t('the proxy changed'))
  if (JSON.stringify(before.browser_settings) !== JSON.stringify(after.browser_settings))
    fields.push(t('browser settings changed'))
  if (!fields.length) return ''
  // Two is enough to recognise what happened; a full list would not fit a toast.
  const shown = fields.slice(0, 2).join(', ')
  return fields.length > 2 ? t('{changes}, and {count} more', { changes: shown, count: fields.length - 2 }) : shown
}

interface Props {
  open: boolean
  /** null = create a new profile. */
  profile: Profile | null
  currentProfile: Profile | null
  groups: Group[]
  onClose: () => void
  onSaved: () => void
}

export function ProfileForm({ open, profile, currentProfile, groups, onClose, onSaved }: Props) {
  const { t, locale } = useI18n()
  const isEdit = profile !== null
  const { canManageAccess } = useAuth()
  const [form, setForm] = useState<FormState>(EMPTY)
  const [saving, setSaving] = useState(false)
  const [regenerating, setRegenerating] = useState(false)
  const [refreshingBrowser, setRefreshingBrowser] = useState(false)
  const [checkingProxy, setCheckingProxy] = useState(false)
  const [proxyCheck, setProxyCheck] = useState<ProxyCheck | null>(null)
  // The `profile` prop is a snapshot from the list; regenerating or updating the
  // browser returns a new machine, and the panel has to show it without waiting
  // for the dialog to be reopened.
  const [machine, setMachine] = useState<FingerprintSummary | null | undefined>(undefined)
  const [reconciling, setReconciling] = useState(false)
  // Whether the *saved* profile states where it is. The form fields alone cannot
  // answer that once the user has started typing in them.
  const [storedGeography, setStoredGeography] = useState(false)
  const [clearingGeography, setClearingGeography] = useState(false)
  const [presets, setPresets] = useState<DevicePreset[]>([])
  const [presetId, setPresetId] = useState('')
  // The version this form was filled from. Sent with the save so that an edit
  // somebody else made in the meantime is refused instead of being overwritten,
  // and moved on after a refused save so a deliberate second Save can proceed.
  const [baseVersion, setBaseVersion] = useState(0)
  const unavailable = isEdit && (!currentProfile || !(currentProfile.permissions?.edit ?? canManageAccess))
  const conflict = currentProfile && currentProfile.row_version > baseVersion
  const toast = useToast()

  useEffect(() => {
    if (open) {
      // The dialog is kept mounted and refilled when it opens, so the form has
      // to be reset here. A key would avoid the effect, but it would also throw
      // away the loaded presets on every open and would not refill when the
      // same profile is reopened after a save changed it.
      // eslint-disable-next-line react-hooks/set-state-in-effect
      setForm(profile ? fromProfile(profile) : EMPTY)
      setBaseVersion(profile?.row_version ?? 0)
      setMachine(profile?.fingerprint)
      setStoredGeography(profile ? hasGeography(profile) : false)
      setPresetId('')
    }
  }, [open, profile])

  // Presets only matter while creating: an existing profile is already pinned.
  useEffect(() => {
    if (!open || isEdit || presets.length) return
    presetsAPI
      .list()
      .then(setPresets)
      .catch(() => setPresets([]))
  }, [open, isEdit, presets.length])

  const presetsForOs = useMemo(
    () => presets.filter((preset) => preset.os === form.os),
    [presets, form.os],
  )

  const set = <K extends keyof FormState>(key: K, value: FormState[K]) =>
    setForm((current) => ({ ...current, [key]: value }))

  /**
   * A key we send is authoritative and a null clears the value, so a blank
   * optional field has to mean different things in the two modes: on create it
   * means "let the backend generate this", so the key is omitted; on edit the
   * user is looking at the stored value and blanking it means "remove it", so
   * an explicit null goes out. Sending null on create produced profiles with a
   * missing timezone and geolocation — a fingerprint with holes in it.
   */
  function buildBrowserSettings() {
    const languages = form.languages
      .split(',')
      .map((item) => item.trim())
      .filter(Boolean)

    const settings: Record<string, unknown> = {
      os: form.os,
      browser_ui: form.browserUi,
      window_width: Number(form.windowWidth) || 1280,
      window_height: Number(form.windowHeight) || 720,
      webrtc_mode: form.webrtcMode,
      stable_canvas: form.stableCanvas,
      stripe_checkout_domain: form.stripeCheckoutDomain.trim() || null,
      // Always explicit: "from the proxy IP" must clear any stored coordinates,
      // otherwise geoip stays disabled and the old position keeps applying.
      geolocation:
        form.geoMode === 'manual' && form.latitude && form.longitude
          ? { lat: Number(form.latitude), lon: Number(form.longitude) }
          : null,
    }

    const optional: [string, unknown][] = [
      ['timezone', form.timezone.trim() || null],
      ['languages', languages.length ? languages : null],
      ['hardware_concurrency', form.hardwareConcurrency ? Number(form.hardwareConcurrency) : null],
    ]
    for (const [key, value] of optional) {
      if (value !== null || isEdit) settings[key] = value
    }
    if (canManageAccess) {
      const path = form.executablePath.trim()
      if (path !== (profile?.browser_settings.executable_path ?? '')) settings.executable_path = path || null
      if (form.proxyAuth !== (profile?.browser_settings.proxy_auth ?? 'relay')) settings.proxy_auth = form.proxyAuth
    }
    return settings
  }

  const authenticationError = canManageAccess && form.proxyServer.trim() ? proxyAuthenticationError(form.proxyType, form.proxyUsername, form.proxyPassword) : null

  function buildProxy() {
    if (!form.proxyServer.trim()) return null
    return {
      type: form.proxyType,
      server: form.proxyServer.trim(),
      username: form.proxyUsername || undefined,
      password: form.proxyPassword || undefined,
    }
  }

  /**
   * Checks what is on screen rather than what is stored, so the answer belongs to
   * the proxy the user is currently typing — the point is to find out before
   * saving whether it works and whether it agrees with the profile.
   */
  async function handleCheckProxy() {
    setCheckingProxy(true)
    setProxyCheck(null)
    try {
      setProxyCheck(
        await profilesAPI.checkUnsavedProxy({
          proxy_config: buildProxy(),
          browser_settings: buildBrowserSettings(),
        }),
      )
    } catch (error) {
      toast('error', t('Could not check the proxy'), (error as Error).message)
    } finally {
      setCheckingProxy(false)
    }
  }

  async function handleSubmit(event: React.FormEvent) {
    event.preventDefault()
    if (unavailable) return
    if (!form.name.trim()) {
      toast('error', t('Name is required'))
      return
    }
    if (form.geoMode === 'manual' && (!form.latitude || !form.longitude)) {
      toast('error', t('Manual geolocation needs both latitude and longitude'))
      return
    }

    if (authenticationError) { toast('error', t(authenticationError)); return }
    setSaving(true)
    try {
      const payload: Record<string, unknown> = {
        name: form.name.trim(),
        tags: form.tags.split(',').map(tag => tag.trim()).filter(Boolean),
        group: form.group || null,
        notes: form.notes.trim() || null,
        browser_settings: buildBrowserSettings(),
        proxy_config: buildProxy(),
      }

      if (!canManageAccess) {
        delete payload.proxy_config
        delete payload.group
      }
      if (isEdit) {
        payload.status = form.status
        payload.row_version = baseVersion
        await profilesAPI.updateProfile(profile.id, payload)
        toast('ok', t('Profile updated'), form.name.trim())
      } else {
        // The backend generates a consistent fingerprint, then applies these.
        payload.generate_fingerprint = true
        if (presetId) payload.fingerprint_preset = presetId
        await profilesAPI.createProfile(payload)
        toast(
          'ok',
          t('Profile created'),
          presetId ? t('{name} · pinned to a real device', { name: form.name.trim() }) : form.name.trim(),
        )
      }
      onSaved()
      onClose()
    } catch (err) {
      if (isStaleWrite(err) && profile) {
        await handleStaleWrite(profile.id)
        return
      }
      toast('error', isEdit ? t('Could not update profile') : t('Could not create profile'), String(err))
    } finally {
      setSaving(false)
    }
  }

  /**
   * Somebody else saved this profile while this form was open.
   *
   * Nothing on screen is replaced: the user's typing is theirs, and a form that
   * rewrites itself under them loses work just as surely as the overwrite this
   * refusal prevented. Instead the stored values are fetched to name what
   * actually changed, and the form is moved onto the current version so that a
   * second Save is a deliberate, informed overwrite rather than a blind one.
   */
  async function handleStaleWrite(profileId: string) {
    try {
      const current = await profilesAPI.getProfile(profileId)
      setBaseVersion(current.row_version)
      setStoredGeography(hasGeography(current))
      setMachine(current.fingerprint)
      const changed = describeChanges(profile, current, t)
      toast(
        'error',
        t('Someone else changed this profile'),
        changed
          ? t('{changes}. Nothing you typed was lost — press Save again to apply your version.', { changes: changed })
          : t('Your edit was not saved. Press Save again to apply your version.'),
      )
    } catch {
      // The reload is a courtesy; without it the user still needs to know the
      // save did not land, and that is the part that must never be swallowed.
      toast(
        'error',
        t('Someone else changed this profile'),
        t('Your edit was not saved. Reopen the profile to see the current values.'),
      )
    }
  }

  async function handleRefreshBrowser() {
    if (!profile || unavailable) return
    setRefreshingBrowser(true)
    try {
      const updated = await profilesAPI.refreshBrowserVersion(profile.id)
      setMachine(updated.fingerprint)
      toast(
        'ok',
        t('Browser updated to Firefox {version}', { version: updated.fingerprint?.browser_major }),
        t('The machine is unchanged.'),
      )
      onSaved()
    } catch (err) {
      toast('error', t('Could not update the browser version'), String(err))
    } finally {
      setRefreshingBrowser(false)
    }
  }

  /**
   * Keeping the machine only moves the dropdown; keeping the setting replaces the
   * hardware, so the two are reported very differently even though one call does
   * both. The form's own OS field follows, or it would still show the value the
   * user has just resolved away from.
   */
  async function handleReconcileOs(keepMachine: boolean) {
    if (!profile || unavailable) return
    setReconciling(true)
    try {
      const updated = await profilesAPI.reconcileOs(profile.id, keepMachine)
      setMachine(updated.fingerprint)
      set('os', updated.browser_settings.os)
      toast(
        'ok',
        keepMachine
          ? t('Set back to {os}', { os: OS_LABELS[updated.browser_settings.os] ?? updated.browser_settings.os })
          : t('New machine pinned'),
        keepMachine
          ? t('The machine is untouched.')
          : t('{screen} · {cores} cores. The old hardware is gone.', { screen: updated.fingerprint?.screen, cores: updated.fingerprint?.hardware_concurrency }),
      )
      onSaved()
    } catch (err) {
      toast('error', t('Could not reconcile the operating system'), String(err))
    } finally {
      setReconciling(false)
    }
  }

  async function handleClearGeography() {
    if (!profile || unavailable) return
    setClearingGeography(true)
    try {
      await profilesAPI.clearGeography([profile.id])
      setForm((current) => ({ ...current, timezone: '', geoMode: 'auto', latitude: '', longitude: '' }))
      setStoredGeography(false)
      toast('ok', t('Timezone and coordinates cleared'), t('Both now follow the proxy.'))
      onSaved()
    } catch (err) {
      toast('error', t('Could not clear the geography'), String(err))
    } finally {
      setClearingGeography(false)
    }
  }

  async function handleRegenerate() {
    if (!profile || unavailable) return
    setRegenerating(true)
    try {
      const updated = await profilesAPI.resetFingerprint(profile.id)
      setForm(fromProfile(updated))
      setMachine(updated.fingerprint)
      toast('ok', t('Fingerprint regenerated'))
      onSaved()
    } catch (err) {
      toast('error', t('Could not regenerate fingerprint'), String(err))
    } finally {
      setRegenerating(false)
    }
  }

  return (
    <Modal
      open={open}
      title={isEdit ? t('Edit profile') : t('New profile')}
      subtitle={
        isEdit
          ? t('{id} · created {date}', { id: profile.id, date: new Date(profile.created_at).toLocaleDateString(locale) })
          : t('Choose a name and an optional proxy. A consistent fingerprint is generated for you.')
      }
      onClose={onClose}
      width={640}
      footer={
        <>
          {isEdit && (
            <button
              type="button"
              className="btn btn-default mr-auto"
              onClick={handleRegenerate}
              disabled={regenerating || unavailable}
            >
              <RefreshCw size={13} className={regenerating ? 'animate-spin' : ''} />
              {t('Regenerate fingerprint')}
            </button>
          )}
          <button type="button" className="btn btn-default" onClick={onClose}>
            {t('Cancel')}
          </button>
          <button type="submit" form="profile-form" className="btn btn-primary" disabled={saving || unavailable || !!authenticationError}>
            {saving && <LoaderCircle size={13} className="animate-spin" />}
            {isEdit ? t('Save changes') : t('Create profile')}
          </button>
        </>
      }
    >
      <form id="profile-form" onSubmit={handleSubmit} className="flex flex-col gap-5">
        {(unavailable || conflict) && (
          <p role="alert" className="rounded border border-line p-3 text-warning">
            {unavailable
              ? t('This profile is no longer available for editing. Your draft is still open.')
              : t('Someone else changed this profile. Your draft is still open.')}
          </p>
        )}
        <Section title={t('Identity')}>
          <div className="col-span-2">
            <label className="field-label" htmlFor="pf-name">
              {t('Name')}
            </label>
            <input
              id="pf-name"
              className="field"
              value={form.name}
              onChange={(e) => set('name', e.target.value)}
              placeholder={t('account-1')}
              data-modal-autofocus
              required
            />
          </div>

          <div>
            <label className="field-label" htmlFor="pf-group">
              {t('Group')}
            </label>
            <select
              id="pf-group" disabled={!canManageAccess}
              className="field"
              value={form.group}
              onChange={(e) => set('group', e.target.value)}
            >
              <option value="">{t('No group')}</option>
              {groups.map((group) => (
                <option key={group.id} value={group.id}>
                  {group.name}
                </option>
              ))}
            </select>
          </div>

          <div>
            <label className="field-label" htmlFor="pf-os">
              {t('Operating system')}
            </label>
            <select
              id="pf-os"
              className="field"
              value={form.os}
              onChange={(e) => set('os', e.target.value)}
            >
              <option value="windows">Windows</option>
              <option value="macos">macOS</option>
              <option value="linux">Linux</option>
            </select>
            {/* Once a machine is pinned this setting is not what a page sees, so
                the honest warning is stronger than "the rest stays as it was". */}
            {isEdit && form.os !== (profile.browser_settings?.os ?? 'windows') && (
              <p className="mt-1.5 text-ink-faint">
                {machine?.pinned_os
                  ? t('Saving this changes nothing a page can see: the pinned machine reports {os} and keeps doing so. The Machine panel then offers both ways out.', { os: OS_LABELS[machine.pinned_os] ?? machine.pinned_os })
                  : t('Screen size, locale and fonts stay as they were. Use Regenerate fingerprint for a set that matches the new OS.')}
              </p>
            )}
          </div>

          {isEdit && (
            <div>
              <label className="field-label" htmlFor="pf-status">
                {t('Status')}
              </label>
              <select
                id="pf-status"
                className="field"
                value={form.status}
                onChange={(e) => set('status', e.target.value)}
              >
                <option value="active">{t('Active')}</option>
                <option value="inactive">{t('Inactive')}</option>
                <option value="blocked">{t('Blocked')}</option>
                <option value="maintenance">{t('Maintenance')}</option>
              </select>
            </div>
          )}

          <div className="col-span-2">
            <label className="field-label" htmlFor="pf-tags">{t('Tags')}</label>
            <input id="pf-tags" className="field" value={form.tags} onChange={event => set('tags', event.target.value)} placeholder={t('work, client-a')} maxLength={700} aria-describedby="pf-tags-help" />
            <p id="pf-tags-help" className="mt-1 text-ink-dim">{t('Comma-separated labels, up to 20. Tags are normalized to lowercase and do not change the browser fingerprint.')}</p>
          </div>

          <div className="col-span-2">
            <label className="field-label" htmlFor="pf-notes">
              {t('Notes')}
            </label>
            <textarea
              id="pf-notes"
              className="field resize-y"
              rows={2}
              value={form.notes}
              onChange={(e) => set('notes', e.target.value)}
            />
          </div>
        </Section>

        {canManageAccess && <Section
          title={t('Proxy')}
          hint={t('Leave the server empty for a direct connection.')}
        >
          <div>
            <label className="field-label" htmlFor="pf-proxy-type">
              {t('Type')}
            </label>
            <select
              id="pf-proxy-type"
              className="field"
              value={form.proxyType}
              onChange={(e) => set('proxyType', e.target.value)}
              aria-describedby="pf-proxy-type-help"
            >
              <option value="http">HTTP</option>
              <option value="https">HTTPS</option>
              <option value="socks4">SOCKS4</option>
              <option value="socks5">SOCKS5</option>
            </select>
          </div>

          <div>
            <label className="field-label" htmlFor="pf-proxy-server">
              {t('Server')}
            </label>
            <input
              id="pf-proxy-server"
              className="field font-mono"
              value={form.proxyServer}
              onChange={(e) => set('proxyServer', e.target.value)}
              placeholder={t('host:port')}
            />
          </div>

          <div>
            <label className="field-label" htmlFor="pf-proxy-user">
              {t('Username')}
            </label>
            <input
              id="pf-proxy-user"
              className="field"
              value={form.proxyUsername}
              onChange={(e) => set('proxyUsername', e.target.value)}
              autoComplete="off"
            />
          </div>

          <div>
            <label className="field-label" htmlFor="pf-proxy-pass">
              {t('Password')}
            </label>
            <input
              id="pf-proxy-pass"
              type="password"
              className="field"
              value={form.proxyPassword}
              onChange={(e) => set('proxyPassword', e.target.value)}
              autoComplete="new-password"
            />
          </div>

          <ProxyProtocolHelp type={form.proxyType} id="pf-proxy-type-help" className="col-span-2" />

          {authenticationError && <p role="alert" className="col-span-2 text-danger">{t(authenticationError)}</p>}

          {form.proxyType === 'socks5' && (
            <div className="col-span-2">
              <label className="field-label" htmlFor="pf-proxy-auth">{t('SOCKS5 authentication')}</label>
              <select id="pf-proxy-auth" className="field" value={form.proxyAuth} aria-describedby="pf-proxy-auth-help"
                onChange={(event) => set('proxyAuth', event.target.value as FormState['proxyAuth'])}>
                <option value="relay">{t('Local relay (default)')}</option>
                <option value="native">{t('Native browser authentication')}</option>
              </select>
              <p id="pf-proxy-auth-help" className="mt-1 text-ink-dim">{t('Native mode uses the local relay when the browser build lacks verified SOCKS5 authentication support.')}</p>
            </div>
          )}

          <div className="col-span-2">
            <button
              type="button"
              className="btn"
              onClick={handleCheckProxy}
              disabled={checkingProxy}
            >
              {checkingProxy ? (
                <LoaderCircle size={13} className="animate-spin" />
              ) : (
                <RefreshCw size={13} />
              )}
              {checkingProxy ? t('Checking…') : t('Check proxy')}
            </button>
            <ProxyCheckResult result={proxyCheck} />
          </div>
        </Section>}

        <details className="rounded-md border border-line p-3" open={isEdit || undefined}>
          <summary className="cursor-pointer font-medium">{t('Advanced browser and fingerprint settings')}</summary>
          <p className="mb-4 mt-1 text-ink-dim">{t('Defaults are ready to use. Change these only when a profile needs a specific setup.')}</p>
          <div className="flex flex-col gap-5">
          {canManageAccess && (
            <div>
              <label className="field-label" htmlFor="pf-executable">{t('Camoufox executable')}</label>
              <input id="pf-executable" className="field font-mono" value={form.executablePath}
                onChange={(event) => set('executablePath', event.target.value)} autoComplete="off" spellCheck={false}
                aria-describedby="pf-executable-help" />
              <p id="pf-executable-help" className="mt-1 text-ink-dim">{t('Enter an absolute path on the manager host, or leave blank for the managed browser.')}</p>
            </div>
          )}
          {profile?.browser_settings.executable_version && form.executablePath.trim() === (profile.browser_settings.executable_path ?? '') && (
            <p>{t('Custom build version: {version}', { version: profile.browser_settings.executable_version })}</p>
          )}
          <div>
            <label className="field-label" htmlFor="pf-browser-ui">{t('Browser interface')}</label>
            <select id="pf-browser-ui" className="field" value={form.browserUi} onChange={(event) => set('browserUi', event.target.value as FormState['browserUi'])}>
              <option value="desktop">{t('Desktop (standard tabs and controls)')}</option>
              <option value="camoufox">{t('Camoufox (minimal)')}</option>
            </select>
            <p className="mt-1.5 text-ink-dim">{t('Controls the browser window interface. It does not change the operating system websites see in your fingerprint.')}</p>
          </div>
        {isEdit ? (
          <PinnedMachine
            fingerprint={machine}
            onRefreshBrowser={handleRefreshBrowser}
            refreshing={refreshingBrowser}
            onReconcileOs={handleReconcileOs}
            reconciling={reconciling}
          />
        ) : (
          <fieldset>
            <legend className="mb-0.5 text-[11px] font-semibold uppercase tracking-[0.08em] text-ink-faint">
              {t('Machine')}
      </legend>
            <p className="mb-2.5 text-ink-faint">
              {t('A generated fingerprint is internally consistent; a preset is a combination that genuinely exists. Either way the profile keeps it for good.')}
            </p>
            <select
              className="field"
              value={presetId}
              onChange={(event) => setPresetId(event.target.value)}
              aria-label={t('Device preset')}
            >
              <option value="">{t('Generate one automatically')}</option>
              {presetsForOs.map((preset) => (
                <option key={preset.id} value={preset.id}>
                  {[preset.screen, t('{count} cores', { count: preset.hardware_concurrency }), shortGpu(preset.gpu)]
                    .filter(Boolean)
                    .join(' · ')}
                </option>
              ))}
            </select>
            {presetsForOs.length > 0 && (
              <p className="mt-1.5 text-ink-faint">
                {t('{count} real {os} devices available.', { count: presetsForOs.length, os: OS_LABELS[form.os] ?? form.os })}
              </p>
            )}
          </fieldset>
        )}

        <Section
          title={t('Fingerprint')}
          hint={t('Camoufox keeps the fingerprint internally consistent; only override what you need.')}
        >
          <div>
            <label className="field-label" htmlFor="pf-tz">
              {t('Timezone')}
            </label>
            <input
              id="pf-tz"
              className="field font-mono"
              value={form.timezone}
              onChange={(e) => set('timezone', e.target.value)}
              placeholder="Europe/Berlin"
            />
          </div>

          <div>
            <label className="field-label" htmlFor="pf-langs">
              {t('Languages')}
            </label>
            <input
              id="pf-langs"
              className="field font-mono"
              value={form.languages}
              onChange={(e) => set('languages', e.target.value)}
              placeholder="en-US, en"
            />
          </div>

          <div>
            <label className="field-label" htmlFor="pf-cores">
              {t('CPU cores')}
            </label>
            <input
              id="pf-cores"
              type="number"
              min={1}
              max={32}
              className="field"
              value={form.hardwareConcurrency}
              onChange={(e) => set('hardwareConcurrency', e.target.value)}
              placeholder={t('Auto')}
            />
          </div>

          <div>
            <label className="field-label" htmlFor="pf-webrtc">
              WebRTC
            </label>
            <select
              id="pf-webrtc"
              className="field"
              value={form.webrtcMode}
              onChange={(e) => set('webrtcMode', e.target.value)}
            >
              <option value="replace">{t('Replace with proxy IP')}</option>
              <option value="real">{t('Use the real IP')}</option>
              <option value="forward">{t('Forward')}</option>
              <option value="none">{t('Disable WebRTC')}</option>
            </select>
          </div>

          <div className="col-span-2">
            <label className="field-label" htmlFor="pf-canvas">
              Canvas
            </label>
            <select
              id="pf-canvas"
              className="field"
              value={form.stableCanvas ? 'stable' : 'randomised'}
              onChange={(e) => set('stableCanvas', e.target.value === 'stable')}
            >
              <option value="randomised">{t('Randomised each session (default)')}</option>
              <option value="stable">{t('Native canvas (no randomisation)')}</option>
            </select>
            <p className="mt-1.5 text-ink-faint">
              {form.stableCanvas
                ? t('Disables canvas noise across sessions and sites. Sites can link this profile; browser, font and system rendering changes may still change its canvas.')
                : t('A site sees a different canvas each session, and a different one per site. Safer against tracking, but a long-lived account looks like new hardware every visit.')}
            </p>
          </div>

          <div className="col-span-2">
            <label className="field-label" htmlFor="pf-stripe-checkout">
              {t('Stripe checkout domain')}
            </label>
            <input
              id="pf-stripe-checkout"
              className="field"
              value={form.stripeCheckoutDomain}
              onChange={(e) => set('stripeCheckoutDomain', e.target.value)}
              placeholder="checkout.example.com"
              spellCheck={false}
              autoCapitalize="none"
              aria-describedby="pf-stripe-checkout-help"
            />
            <p id="pf-stripe-checkout-help" className="mt-1.5 text-ink-faint">
              {t('Add an exception for Stripe requests and Firefox tracking protection on this checkout site. Leave blank for standard protection. Changes apply when the profile restarts.')}
            </p>
          </div>

          <div>
            <label className="field-label" htmlFor="pf-win-w">
              {t('Window width')}
            </label>
            <input
              id="pf-win-w"
              type="number"
              className="field"
              value={form.windowWidth}
              onChange={(e) => set('windowWidth', e.target.value)}
            />
          </div>

          <div>
            <label className="field-label" htmlFor="pf-win-h">
              {t('Window height')}
            </label>
            <input
              id="pf-win-h"
              type="number"
              className="field"
              value={form.windowHeight}
              onChange={(e) => set('windowHeight', e.target.value)}
            />
          </div>

          <div>
            <label className="field-label" htmlFor="pf-geo">
              {t('Geolocation')}
            </label>
            <select
              id="pf-geo"
              className="field"
              value={form.geoMode}
              onChange={(e) => set('geoMode', e.target.value as 'auto' | 'manual')}
            >
              <option value="auto">{t('From the proxy IP')}</option>
              <option value="manual">{t('Set coordinates')}</option>
            </select>
          </div>

          {form.geoMode === 'manual' && (
            <div className="grid grid-cols-2 gap-3">
              <div>
                <label className="field-label" htmlFor="pf-lat">
                  {t('Latitude')}
                </label>
                <input
                  id="pf-lat"
                  className="field font-mono"
                  value={form.latitude}
                  onChange={(e) => set('latitude', e.target.value)}
                  placeholder="52.52"
                />
              </div>
              <div>
                <label className="field-label" htmlFor="pf-lon">
                  {t('Longitude')}
                </label>
                <input
                  id="pf-lon"
                  className="field font-mono"
                  value={form.longitude}
                  onChange={(e) => set('longitude', e.target.value)}
                  placeholder="13.405"
                />
              </div>
            </div>
          )}

          {/* Until recently every new profile was given the timezone and
              coordinates of a randomly chosen region, so an old one can claim
              Shanghai on a German proxy. Nothing recorded which values were
              chosen and which were rolled, so this is offered whenever both are
              set rather than guessed at. */}
          {isEdit && storedGeography && (
            <div className="col-span-2 rounded-md border border-line bg-raised p-2.5">
              <p className="text-ink">
                {t('This profile states where it is instead of taking it from its proxy.')}
              </p>
              <p className="mt-0.5 text-ink-faint">
                {t('A profile created today leaves both unset, so Camoufox derives the timezone, the coordinates and the WebRTC address from the exit address. Profiles created earlier were given a randomly chosen region, and nothing records which values were a choice — so clear them if this one was not.')}
              </p>
              <div className="mt-2 flex justify-end">
                <button
                  type="button"
                  className="btn btn-default"
                  onClick={handleClearGeography}
                  disabled={clearingGeography}
                >
                  {clearingGeography && <LoaderCircle size={13} className="animate-spin" />}
                  {t('Clear both, follow the proxy')}
                </button>
              </div>
            </div>
          )}
        </Section>
          </div>
        </details>
      </form>
    </Modal>
  )
}

/**
 * Reduce a renderer string to the card name.
 *
 *   "ANGLE (NVIDIA, NVIDIA GeForce GTX 980 Direct3D11 vs_5_0 ps_5_0)" -> "NVIDIA GeForce GTX 980"
 *   "Apple M1, or similar"                                           -> "Apple M1"
 *
 * Unwrapping ANGLE first matters: vendor names contain their own brackets
 * ("Intel(R) HD Graphics"), so cutting at the first one truncates the name.
 */
function shortGpu(gpu?: string | null): string {
  if (!gpu) return ''
  // Drop Camoufox's ", or similar" suffix before unwrapping, or the closing
  // bracket of the ANGLE wrapper is no longer at the end of the string.
  const base = gpu.replace(/,\s*or similar\s*$/i, '')
  const angle = base.match(/^ANGLE \([^,]+,\s*(.*)\)$/)
  const name = angle ? angle[1] : base
  return name.split(/\s+Direct3D|\s+vs_/)[0].trim()
}

/**
 * The machine a profile is pinned to. Without this the profile would look like
 * different hardware every session, so it is worth showing that it does not.
 */
function PinnedMachine({
  fingerprint,
  onRefreshBrowser,
  refreshing,
  onReconcileOs,
  reconciling,
}: {
  fingerprint?: FingerprintSummary | null
  onRefreshBrowser: () => void
  refreshing: boolean
  onReconcileOs: (keepMachine: boolean) => void
  reconciling: boolean
}) {
  const { t } = useI18n()
  if (!fingerprint) {
    return (
      <fieldset>
        <legend className="mb-0.5 text-[11px] font-semibold uppercase tracking-[0.08em] text-ink-faint">
          {t('Machine')}
      </legend>
        <p className="text-ink-faint">
          {t('Assigned on the first launch, then reused every time so this profile stays the same computer.')}
        </p>
      </fieldset>
    )
  }

  const rows: [string, string | number | null | undefined][] = [
    [t('Browser'), fingerprint.browser_major ? `Firefox ${fingerprint.browser_major}` : null],
    [t('Screen'), fingerprint.screen],
    [t('CPU cores'), fingerprint.hardware_concurrency],
    ['GPU', fingerprint.gpu],
    [t('Fonts'), fingerprint.font_count],
    [t('User agent'), fingerprint.user_agent],
  ]

  return (
    <fieldset>
      <legend className="mb-0.5 text-[11px] font-semibold uppercase tracking-[0.08em] text-ink-faint">
        {t('Machine')}
      </legend>
      <p className="mb-2.5 text-ink-faint">
        {t('Pinned across launches — {count} properties. Regenerate the fingerprint to move this profile to different hardware.', { count: fingerprint.property_count })}
      </p>
      <div className="panel divide-y divide-line">
        {rows
          .filter(([, value]) => value !== null && value !== undefined && value !== '')
          .map(([label, value]) => (
            <div key={label} className="flex gap-3 px-3 py-1.5">
              <span className="w-[92px] shrink-0 text-ink-dim">{label}</span>
              <span className="min-w-0 flex-1 break-all font-mono text-ink">{value}</span>
            </div>
          ))}
      </div>

      {/* A pin never ages by itself. A profile kept for months keeps claiming the
          browser it was created with, and a version well behind is itself odd —
          so offer the update a real machine would have taken. */}
      {fingerprint.browser_outdated && (
        <div className="mt-2 flex items-start gap-2.5 rounded-md border border-line bg-raised p-2.5">
          <TriangleAlert size={14} className="mt-0.5 shrink-0 text-signal" />
          <div className="flex-1">
            <p className="text-ink">
              {t('This profile still reports Firefox {current}; the installed browser is {installed}.', { current: fingerprint.browser_major, installed: fingerprint.installed_major })}
            </p>
            <p className="mt-0.5 text-ink-faint">
              {t('Updating preserves this profile’s saved screen, GPU, core count and font settings. A newer browser may render canvas differently.')}
            </p>
          </div>
          <button
            type="button"
            className="btn btn-default shrink-0"
            onClick={onRefreshBrowser}
            disabled={refreshing}
          >
            {refreshing && <LoaderCircle size={13} className="animate-spin" />}
            {t('Update')}
          </button>
        </div>
      )}

      {/* The OS dropdown can be changed long after the machine was pinned, and
          nothing stops it — the pin is what a page sees, so the setting simply
          stops meaning anything. The two ways out cost very different amounts,
          so neither is preselected. */}
      {fingerprint.os_mismatch && (
        <div className="mt-2 rounded-md border border-line bg-raised p-2.5">
          <div className="flex items-start gap-2.5">
            <TriangleAlert size={14} className="mt-0.5 shrink-0 text-warn" />
            <div>
              <p className="text-ink">
                {t('This profile is set to {configured}, but its pinned machine is a {pinned} one — and the machine is what every page sees.', { configured: t(osLabel(fingerprint.settings_os)), pinned: t(osLabel(fingerprint.pinned_os)) })}
              </p>
              <p className="mt-0.5 text-ink-faint">
                {t('Keeping the machine puts the setting back to {pinned} and changes no fingerprint at all. Pinning a {configured} machine instead gives this profile different hardware — screen, GPU, cores, fonts and canvas — which any account already warmed up on the old one will notice.', { pinned: t(osLabel(fingerprint.pinned_os)), configured: t(osLabel(fingerprint.settings_os)) })}
              </p>
            </div>
          </div>
          <div className="mt-2 flex justify-end gap-2">
            <button
              type="button"
              className="btn btn-default"
              onClick={() => onReconcileOs(true)}
              disabled={reconciling}
            >
              {reconciling && <LoaderCircle size={13} className="animate-spin" />}
              {t('Keep this machine')}
            </button>
            <button
              type="button"
              className="btn btn-default"
              onClick={() => onReconcileOs(false)}
              disabled={reconciling}
            >
              {t('New {os} machine', { os: t(osLabel(fingerprint.settings_os)) })}
            </button>
          </div>
        </div>
      )}
    </fieldset>
  )
}

function osLabel(os?: string | null): string {
  return (os && OS_LABELS[os]) || os || 'unknown'
}

function Section({
  title,
  hint,
  children,
}: {
  title: string
  hint?: string
  children: React.ReactNode
}) {
  return (
    <fieldset>
      <legend className="mb-0.5 text-[11px] font-semibold uppercase tracking-[0.08em] text-ink-faint">
        {title}
      </legend>
      {hint && <p className="mb-2.5 text-ink-faint">{hint}</p>}
      <div className="grid grid-cols-2 gap-3">{children}</div>
    </fieldset>
  )
}


/**
 * What the check found: where the proxy actually comes out, and everything a page
 * could notice between that and the profile. A working proxy is not the whole
 * answer — a profile whose timezone contradicts its exit address is detectable
 * however healthy the connection is.
 *
 * Three levels, three treatments: red for something that stops the browser
 * launching, amber for something a page can detect, grey for a note.
 */
function ProxyCheckResult({ result }: { result: ProxyCheck | null }) {
  const { t } = useI18n()
  if (!result) return null

  if (!result.reachable) {
    return (
      <p className="mt-2 flex items-start gap-1.5 text-danger">
        <X size={13} className="mt-0.5 shrink-0" />
        <span>{t(result.error || 'Proxy did not answer')}</span>
      </p>
    )
  }

  const where = result.location
  const place = [where?.country, where?.timezone].filter(Boolean).join(' · ')

  return (
    <div className="mt-2 space-y-1.5">
      <p className="flex items-start gap-1.5 text-ink-muted">
        <Check size={13} className="mt-0.5 shrink-0 text-ok" />
        <span>
          <span className="font-mono">{t('Exits at {ip}', { ip: where?.ip })}</span>
          {place && <> — {place}</>}
          {result.latency_ms !== null && <> · {result.latency_ms} ms</>}
        </span>
      </p>
      {result.findings.map((finding, index) => (
        <p
          key={index}
          className={`flex items-start gap-1.5 ${
            finding.level === 'error'
              ? 'text-danger'
              : finding.level === 'warning'
                ? 'text-warn'
                : 'text-ink-faint'
          }`}
        >
          {finding.level === 'info' ? (
            <Info size={13} className="mt-0.5 shrink-0" />
          ) : (
            <TriangleAlert size={13} className="mt-0.5 shrink-0" />
          )}
          <span>{translateProxyDiagnostic(finding.message, t)}</span>
        </p>
      ))}
    </div>
  )
}
