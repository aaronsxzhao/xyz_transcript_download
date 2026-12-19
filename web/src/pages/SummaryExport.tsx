import { useEffect, useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { authFetch, assertSessionGeneration } from '../lib/api'
import { getAuthGeneration } from '../lib/auth'
import { requestWithDeadline } from '../lib/requestDeadline'
import AppearanceControls from '../components/AppearanceControls'
import { useAppearance, type Design, type ColorTheme } from '../lib/theme'

// A sandboxed srcdoc cannot inherit the reader's CSS. Copy only known color
// tokens into the document root, leaving the CSP and the content untouched.
function readerHtml(html: string, design: Design, theme: ColorTheme) {
  const root = getComputedStyle(document.documentElement)
  const colors = ['bg', 'surface', 'border', 'text', 'secondary', 'accent'].map(name => {
    const key = '--ui-' + name
    const value = root.getPropertyValue(key).trim()
    return /^#[\da-f]{6}$/i.test(value) ? key + ':' + value : ''
  }).filter(Boolean).join(';')
  // A bare #fragment in srcdoc resolves against the outer page URL.
  return html.replace(/^(<!DOCTYPE html>\s*<html lang="zh")>/,
    '$1 data-design="' + design + '" data-theme="' + theme + '" style="' + colors + '">')
    .replace(/<a href="#/g, '<a href="about:srcdoc#')
}

export default function SummaryExport() {
  const { eid } = useParams()
  const { design, theme } = useAppearance()
  const [attempt, setAttempt] = useState(0)
  const [html, setHtml] = useState('')
  const [error, setError] = useState('')
  useEffect(() => {
    const controller = new AbortController()
    const generation = getAuthGeneration()
    setHtml(''); setError('')
    void requestWithDeadline(async signal => {
      const response = await authFetch(`/api/summaries/${encodeURIComponent(eid || '')}/html`, { signal, cache: 'no-store' })
      if (!response.ok) throw new Error(`Could not open the HTML export (HTTP ${response.status}). Return to the reader to check its status, or retry.`)
      const body = await response.text()
      if (!body.trim() || !response.headers.get('content-type')?.includes('text/html')) throw new Error('The HTML export was incomplete. Please retry.')
      assertSessionGeneration(generation)
      return body
    }, { signal: controller.signal }).then(body => {
      if (!controller.signal.aborted) setHtml(body)
    }).catch(reason => {
      if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : 'Could not open the HTML export. Please retry.')
    })
    return () => controller.abort()
  }, [eid, attempt])
  const back = <Link className="inline-flex items-center min-h-11 text-sm text-gray-400 hover:underline" to={'/viewer/' + encodeURIComponent(eid || '')}>← Return to reader</Link>
  if (html) return <main className="ui-scope fixed inset-0 flex flex-col bg-dark-bg">
    <header className="flex items-center justify-between gap-2 px-4 py-2 bg-dark-surface border-b border-dark-border">
      {back}
      <AppearanceControls />
    </header>
    <iframe title="Summary HTML export" sandbox="" referrerPolicy="no-referrer" srcDoc={readerHtml(html, design, theme)} className="w-full flex-1 min-h-0 border-0" />
  </main>
  return <main className="ui-scope min-h-screen bg-dark-bg text-gray-100 p-6">
    {error ? <div role="alert"><p>{error}</p><button className="underline my-4" onClick={() => setAttempt(value => value + 1)}>Retry export</button></div> : <p role="status">Preparing HTML export…</p>}
    {back}
  </main>
}
