export function clearLegacyNotionTokens() {
  // Previous builds used both unscoped and account-scoped keys. Never read
  // these values back or migrate them into another persistent store.
  try {
    localStorage.removeItem('notion_api_key')
    for (let i = localStorage.length - 1; i >= 0; --i) {
      const name = localStorage.key(i)
      if (name?.startsWith('xyz_pref:') && name.endsWith(':notion_api_key')) localStorage.removeItem(name)
    }
  } catch { /* Storage may be disabled. */ }
}
