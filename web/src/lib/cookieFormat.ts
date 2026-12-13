/** Classify Netscape cookie records by their domain column, never the value. */
export function isYouTubeCookieFile(text: string): boolean {
  return text.split(/\r?\n/).some(line => {
    const fields = line.split('\t')
    if (fields.length !== 7) return false
    const domain = fields[0].replace(/^#HttpOnly_/, '').replace(/^\./, '').toLowerCase()
    return domain === 'youtube.com' || domain.endsWith('.youtube.com')
  })
}
