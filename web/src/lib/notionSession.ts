import { getAuthGeneration } from './auth'
import { getAccountId } from './preferences'

let current: {owner: string; generation: number; value: string} | undefined

export function setNotionToken(value: string) {
  current = value ? {owner: getAccountId(), generation: getAuthGeneration(), value} : undefined
}

export function getNotionToken(): string {
  return current?.generation === getAuthGeneration() && current.owner === getAccountId() ? current.value : ''
}

export function clearLegacyNotionTokens() {
  // Previous builds used both unscoped and account-scoped keys. Never read
  // these values back or migrate them into another persistent store.
  try {
    localStorage.removeItem('notion_api_key')
    for (let i = localStorage.length - 1; i >= 0; --i) {
      const name = localStorage.key(i)
      if (name?.startsWith('xyz_pref:') && name.endsWith(':notion_api_key')) localStorage.removeItem(name)
    }
  } catch { /* Storage may be disabled. Tokens remain memory-only. */ }
}

if (typeof window !== 'undefined') {
  window.addEventListener('xyz:session-changed', () => { current = undefined })
}
