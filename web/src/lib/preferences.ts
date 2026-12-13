import { getStoredUser } from './auth'

export function getAccountId(): string {
  return getStoredUser()?.id || 'local'
}

export function getPreference(key: string): string | null {
  try {
    const scoped = localStorage.getItem(`xyz_pref:${getAccountId()}:${key}`)
    // Existing single-user installations retain their local preferences.
    return scoped ?? (getAccountId() === 'local' ? localStorage.getItem(key) : null)
  } catch {
    return null
  }
}

type Preference = 'reader_width' | 'reader_contents' | 'reader_font_size' | 'dismissed_tasks'
  | 'library_layout' | 'llm_model' | 'whisper_model' | 'vd_formats' | 'vd_quality'
  | 'vd_style' | 'vd_video_quality' | 'xyz_seen_items' | 'content_updates_dismissed_before'

export function setPreference(key: Preference, value: string): void {
  try {
    localStorage.setItem(`xyz_pref:${getAccountId()}:${key}`, value)
  } catch {
    // Reading controls remain usable when the browser blocks persistence.
  }
}
