// @vitest-environment jsdom
import { expect, it } from 'vitest'
import { escapeHtml, markdownToSafeHtml } from '../src/lib/safeHtml'
import {buildNotionExportMarkdown} from '../src/lib/notionExport'
import type {VideoTask} from '../src/lib/api'

it('removes executable content from copied and printed Markdown', async () => {
  const html = await markdownToSafeHtml('# Notes\n\n<script>window.compromised=1</script><img src="x" onerror="window.compromised=1"><a href="javascript:alert(1)">link</a>')
  expect(html).not.toContain('<script')
  expect(html).not.toContain('onerror')
  expect(html).not.toContain('javascript:')
  expect(html).toContain('<h1>Notes</h1>')
})

it('preserves ordinary formatting and signed image links', async () => {
  const html = await markdownToSafeHtml('**Useful**\n\n![Evidence](/data/screenshots/task_00-01.jpg?expires=123&signature=abc)')
  expect(html).toContain('<strong>Useful</strong>')
  expect(html).toContain('signature=abc')
})

it('escapes titles embedded in print documents', () => {
  expect(escapeHtml('</title><script>bad()</script>')).toBe('&lt;/title&gt;&lt;script&gt;bad()&lt;/script&gt;')
})

it.each(['\n','\r\n'])('exports one title while preserving the complete saved body with %j newlines',newline=>{
 const body=['## Original chapter','','All conditions remain.','','> Exact original quotation.','','![Evidence](/data/screenshots/note.jpg)'].join(newline)
 const task={title:'Source [title]',platform:'youtube',duration:65,style:'detailed',url:'https://example.com/source'} as VideoTask
 const result=buildNotionExportMarkdown(task,'# Source [title]'+newline+newline+body)
 expect(result.match(/^# Source \[title\]$/gm)).toHaveLength(1)
 expect(result).toContain(body)
 expect(result).toContain('- Duration: 1:05')
})
it('retains a source heading that differs from the task title',()=>{
 const task={title:'Imported title',duration:0} as VideoTask
 expect(buildNotionExportMarkdown(task,'# Original publication heading\n\nComplete source.')).toContain('# Original publication heading\n\nComplete source.')
})
it.each([true,false])('preserves an opening indented code block in Notion export (title=%s)',async title=>{
 const task={title:'Source',duration:0} as VideoTask
 const code='    first()\n    second()'
 const markdown=buildNotionExportMarkdown(task,(title?'# Source\n\n':'')+code+'\n\nFollowing explanation.')
 expect(markdown).toContain(code)
 const html=await markdownToSafeHtml(markdown)
 expect(html).toContain('<pre><code>first()\nsecond()')
})
it('does not remove a code comment that resembles the document title',async()=>{
 const task={title:'Source',duration:0} as VideoTask
 const markdown=buildNotionExportMarkdown(task,'    # Source\n    first()')
 expect(await markdownToSafeHtml(markdown)).toContain('<pre><code># Source\nfirst()')
})

it('exports podcast notes without transcript quotes, timestamps or legacy raw chapters', async () => {
  const {summaryToMarkdown} = await import('../src/lib/podcastMarkdown')
  const summary = {
    episode_id:'one', title:'Podcast', overview:'Generated overview', topics:[], takeaways:['Takeaway'],
    key_points:[
      {topic:'Topic',summary:'Generated paragraph',original_quote:'Verbatim\nsecond line',timestamp:'01:09'},
      {topic:'Part 2/3: Original transcript',summary:'Raw source',original_quote:'',timestamp:''},
    ],
  }
  const notes=summaryToMarkdown(summary,123,false)
  expect(notes).toContain('Generated overview')
  expect(notes).toContain('Generated paragraph')
  expect(notes).toContain('- Takeaway')
  expect(notes).not.toMatch(/Verbatim|second line|Source ·|01:09|Raw source|Original transcript/)
  const complete=summaryToMarkdown(summary,123,true)
  expect(complete).toContain('Source · 01:09\n\n> Verbatim\n> second line')
  expect(complete).toContain('Raw source')
  expect(summaryToMarkdown(summary,123)).toBe(complete)
})

it.each(['\n','\r\n'])('keeps generated and quoted prose, code, links and media with %j newlines', async newline => {
  const {videoExportMarkdown} = await import('../src/lib/transcriptExport')
  const generated=['# Note','','> A regular quotation.','','```md','## Original transcript','> [03:12] Example','```','','![Frame](frame.jpg)','','[01:05](https://example.com)'].join(newline)
  const legacy=[generated,'','## 2. 原始转写','','Raw chapter','','## 3. Next','','Generated detail.','','> [03:15] Raw sentence'].join(newline)
  const notes=videoExportMarkdown(legacy,'')
  expect(notes).toContain(generated)
  expect(notes).toContain('## 3. Next'+newline+newline+'Generated detail.')
  expect(notes).not.toMatch(/Raw chapter|Raw sentence|原始转写/)
  expect(videoExportMarkdown(legacy)).toBe(legacy) // Article
  const full=videoExportMarkdown(legacy,'Original line\n![untrusted](https://example.com/leak)')
  expect(full).toContain('## Transcript\n\n> Original line')
  expect(full).not.toContain('Raw chapter')
  expect(await markdownToSafeHtml(full)).not.toContain('src="https://example.com/leak"')
})
