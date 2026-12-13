import { Activity, ExternalLink, Link, Loader2, Save } from 'lucide-react'
import { notionTool } from '../lib/api'
import type { NotionAction, NotionState } from '../lib/notionExport'
import { getAuthGeneration } from '../lib/auth'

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

  async function perform(action: NotionAction) {
    if (busy) return
    if (action === 'remove' && !window.confirm('Remove the saved Notion token from this account?')) return
    const generation = getAuthGeneration()
    onChange({...state, pending: action, message: undefined})
    try {
      const tool = await notionTool()
      const result = await tool.runNotionAction(action, state)
      if (generation === getAuthGeneration()) onChange(result)
    } catch {
      if (generation === getAuthGeneration()) {
        onChange({...state, error: true, message: 'Could not load Notion tools. Try again.'})
      }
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
