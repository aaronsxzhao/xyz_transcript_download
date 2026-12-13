import { Activity, ExternalLink, Link, Loader2, Save } from 'lucide-react'
import { ApiError } from '../lib/api'
import { getAuthGeneration } from '../lib/auth'
import { fetchNotionPages, updateNotionToken } from '../lib/notionExport'

type Action = 'save' | 'test' | 'remove'
export interface NotionState {
  draft: string
  pending?: Action
  saved?: boolean
  message?: string
  error?: boolean
}

interface Props {
  state: NotionState
  onChange: (next: NotionState) => void
  saved: boolean
  disabled: boolean
}

export default function NotionSettings({state, onChange, saved, disabled}: Props) {
  const configured = state.saved ?? saved
  const draft = state.draft.trim()
  const busy = disabled || !!state.pending
  const button = 'inline-flex items-center justify-center gap-2 px-3 py-2 bg-dark-hover hover:bg-dark-border text-white rounded-lg text-sm disabled:opacity-50'

  async function perform(action: Action) {
    if (busy) return
    if (draft && !/^[\x21-\x7e]{1,4096}$/.test(draft)) {
      onChange({...state, error: true, message: 'Enter a valid Notion integration token.'})
      return
    }
    if (action === 'remove' && !window.confirm('Remove the saved Notion token from this account?')) return
    const generation = getAuthGeneration()
    onChange({...state, pending: action, message: undefined})
    try {
      if (action === 'test') {
        const data = await fetchNotionPages(undefined, draft || undefined)
        if (generation !== getAuthGeneration()) return
        if (data.configured === false) {
          onChange({draft: '', saved: false, error: true, message: 'No token is saved. Add a token to connect.'})
          return
        }
        const count = data.pages.length
        onChange({...state, error: false, message:
          'Connected. Found ' + count + ' accessible page' + (count === 1 ? '.' : 's.') +
          (draft ? ' Save to use this token for exports.' : '')})
      } else {
        const saved = await updateNotionToken(action === 'remove' ? null : draft)
        if (generation === getAuthGeneration()) {
          onChange({draft: '', saved, message: saved ? 'Token saved.' : 'Token removed.'})
        }
      }
    } catch (err) {
      if (generation !== getAuthGeneration()) return
      // Never render a reflected token or an untrusted gateway response.
      const message = action !== 'test' ? 'Change not confirmed. Refresh to check before retrying.'
        : err instanceof ApiError && !draft && err.status === 422
          ? 'The saved token cannot be used. Replace it and test again.'
          : 'Could not connect. Check your token and try again.'
      onChange({...state, error: true, message})
    }
  }

  return (
    <section className="p-5 bg-dark-surface border border-dark-border rounded-xl">
      <h2 className="text-base font-semibold text-white mb-3 flex items-center gap-2">
        <Link className="text-orange-500" size={18} /> Notion Export
      </h2>
      <div className="space-y-3">
        <div className="flex flex-wrap items-center gap-2 text-sm">
          <label htmlFor="notion-integration-token" className="text-gray-400">Integration Token</label>
          {configured && <span className="text-green-400 text-xs">Saved for this account</span>}
        </div>
        <div className="flex flex-wrap gap-2">
          <input
            type="password" id="notion-integration-token" autoComplete="off" spellCheck={false}
            value={state.draft} disabled={!!state.pending}
            onChange={e => onChange({draft: e.target.value, saved: state.saved})}
            placeholder={configured ? 'New token' : 'ntn_...'}
            className="min-w-0 flex-1 bg-dark-hover border border-dark-border text-white text-sm rounded-lg px-3 py-2 focus:ring-2 focus:ring-orange-500 focus:border-transparent"
          />
          <button aria-label="Save Notion integration token" className={button}
            onClick={() => void perform('save')} disabled={busy || !draft}>
            {state.pending === 'save' ? <Loader2 size={14} className="animate-spin" /> : <Save size={14} />}
            Save
          </button>
        </div>
        <div className="flex flex-wrap gap-2">
          <button className={button} onClick={() => void perform('test')} disabled={busy || (!draft && !configured)}>
            {state.pending === 'test' ? <Loader2 size={14} className="animate-spin" /> : <Activity size={14} />}
            Test Connection
          </button>
          {configured && <button className={button} onClick={() => void perform('remove')}
            disabled={busy || !!draft}>Remove token</button>}
        </div>
        {state.message && <p role={state.error ? 'alert' : 'status'} className={state.error ? 'text-red-400 text-sm' : 'text-gray-300 text-sm'}>
          {state.message}
        </p>}
        <div className="p-3 bg-dark-hover/50 rounded-lg space-y-1.5">
          <p className="text-xs text-gray-300 font-medium">Setup instructions</p>
          <ol className="text-xs text-gray-400 space-y-1 list-decimal list-inside">
            <li>Create an integration in{' '}
              <a href="https://www.notion.so/profile/integrations" target="_blank" rel="noopener noreferrer" className="text-orange-400 hover:text-orange-300">
                Notion Integrations <ExternalLink size={10} className="inline" />
              </a>.
            </li>
            <li>Save the token above. It stays encrypted for this account across sign-ins.</li>
            <li>In Notion, open the target page and select <strong>…</strong> &gt; <strong>Connect to</strong> &gt; your integration.</li>
          </ol>
        </div>
      </div>
    </section>
  )
}
