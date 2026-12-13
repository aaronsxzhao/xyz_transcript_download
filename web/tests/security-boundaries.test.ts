import { expect, it } from 'vitest'
import { isYouTubeCookieFile } from '../src/lib/cookieFormat'
import { prepareNoteMarkdown } from '../src/lib/noteMarkdown'

it('identifies only Netscape records with a YouTube domain', () => {
  const record = (host: string) => [host, 'TRUE', '/', 'TRUE', '0', 'fixture', '.youtube.com'].join('\t')
  for (const host of ['.youtube.com', '#HttpOnly_.youtube.com', 'www.youtube.com']) {
    expect(isYouTubeCookieFile('# Netscape HTTP Cookie File\n' + record(host))).toBe(true)
  }
  for (const host of ['.notyoutube.com', '.youtube.com.invalid', '#HttpOnly_.example.org']) {
    expect(isYouTubeCookieFile(record(host))).toBe(false)
  }
  expect(isYouTubeCookieFile('fixture=.youtube.com')).toBe(false)
})

it('preserves mixed navigation and prose, even after long whitespace runs', () => {
  const section = '## Contents\n\n- [Intro](#intro)' + ' '.repeat(32000)
  expect(prepareNoteMarkdown(section + 'paragraph')).toBe(section + 'paragraph')
  expect(prepareNoteMarkdown(section + '[More](#more)')).toBe('')
})
