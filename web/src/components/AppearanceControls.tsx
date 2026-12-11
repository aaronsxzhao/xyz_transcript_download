import {useOutsideInteraction} from '../lib/outsideInteraction'
import {useLayoutEffect, useRef, useState} from 'react'
import {setAppearance, useAppearance, type Design} from '../lib/theme'

/** Device-local appearance; independent of account and page form state. */
export default function AppearanceControls({compact = false}: {compact?: boolean}) {
  const {design, theme} = useAppearance()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const popup = useRef<HTMLDetailsElement>(null)
  useOutsideInteraction(target => {
    if (popup.current?.open && !popup.current.contains(target)) popup.current.open = false
  })
  const restoreFocus = useRef<HTMLElement | null>(null)
  useLayoutEffect(() => {
    if (busy) return
    const target = restoreFocus.current
    restoreFocus.current = null
    // Disabling a focused control can blur it. Restore only if the user did not
    // deliberately focus another control while the skin was loading.
    if (target?.isConnected && document.activeElement === document.body) target.focus()
  }, [busy])
  async function change(nextDesign: Design, nextTheme: 'dark' | 'light') {
    restoreFocus.current = document.activeElement instanceof HTMLElement ? document.activeElement : null
    setBusy(true); setError('')
    try { await setAppearance(nextDesign, nextTheme) }
    catch { setError('Appearance unavailable. Reload to retry.') }
    finally { setBusy(false) }
  }
  const nextDesign = design === 'classic' ? 'editorial' : 'classic'
  const currentLabel = design === 'classic' ? 'Classic' : 'Editorial'
  const nextLabel = design === 'classic' ? 'Editorial' : 'Classic'
  const controls = <div className="appearance-controls" role="group" aria-label="Appearance" aria-busy={busy}>
    <button type="button" className="appearance-design-toggle" disabled={busy}
      aria-label={`${currentLabel}: switch to ${nextLabel}`} title={`Switch to ${nextLabel}`}
      onClick={() => void change(nextDesign, theme)}>{currentLabel}</button>
    <button type="button" disabled={busy} onClick={() => void change(design, theme === 'dark' ? 'light' : 'dark')}
      aria-label={theme === 'dark' ? 'Switch to light mode' : 'Switch to dark mode'} title={theme === 'dark' ? 'Switch to light mode' : 'Switch to dark mode'}>
      <span aria-hidden="true">{busy ? '…' : theme === 'dark' ? '☀' : '◐'}</span>
    </button>
    {busy && <span role="status" className="sr-only">Loading appearance…</span>}
    {error && <span className="appearance-error" role="alert">{error}</span>}
  </div>
  return compact ? <details ref={popup} className="auth-appearance" onKeyDown={e => {
    if (e.key === 'Escape') { e.currentTarget.open = false; e.currentTarget.querySelector('summary')?.focus() }
  }}><summary aria-label="Appearance settings" title="Appearance settings">◐</summary>{controls}</details> : controls
}
