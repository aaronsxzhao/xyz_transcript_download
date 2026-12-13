import {assertSessionGeneration as assertOwner, authFetch, parseApiResponseAsJson, type VideoTask, type NotionPage} from './api'
import {requestWithDeadline} from './requestDeadline'
import {getAuthGeneration} from './auth'

export function buildNotionExportMarkdown(task: VideoTask, content: string, selectedVersion = ''): string {
  const lines: string[] = []
  const title = task.title?.trim() || 'Untitled Video Note'

  lines.push(`# ${title}`)
  lines.push('')

  const metadata: string[] = []
  if (task.platform) metadata.push(`- Platform: ${task.platform}`)
  if (task.channel) metadata.push(`- Channel: ${task.channel}`)
  const style = selectedVersion ? task.versions?.find(version=>version.id===selectedVersion)?.style : task.style
  if (style) metadata.push(`- Style: ${style}`)
  if (task.duration > 0) {
    const m = Math.floor(task.duration / 60)
    const s = Math.floor(task.duration % 60)
    metadata.push(`- Duration: ${m}:${s.toString().padStart(2, '0')}`)
  }
  if (task.url) metadata.push(`- Source: ${task.url}`)

  if (metadata.length > 0) {
    lines.push('## Details')
    lines.push('')
    lines.push(...metadata)
    lines.push('')
  }

  if (content.trim()) {
    const body = content.replace(/^[\r\n]+|[\r\n]+$/g, '')
    const firstLine = body.split(/\r?\n/, 1)[0]
    // The saved note usually already carries the task title. Keep one page
    // title while retaining any different source heading and all body bytes.
    const text = /^ {0,3}# /.test(firstLine) && firstLine.trim() === `# ${title}` ? body.slice(firstLine.length).replace(/^(?:[ \t]*\r?\n)+/, '') : body
    if (text) lines.push(text)
    lines.push('')
  }

  return lines.join('\n')
}


export async function submitNotionExport(path: string, body: object): Promise<{ url: string; page_id: string; title: string }> {
  const generation=getAuthGeneration()
  return requestWithDeadline(async signal => {
    assertOwner(generation)
    const res = await authFetch(`/api/notion/${path}`, {
      method: 'POST',
      redirect: 'error',
      signal,
      headers: {
        'Content-Type': 'application/json',
      },
      body: JSON.stringify(body),
    })
    const result = await parseApiResponseAsJson<{url:string;page_id:string;title:string}>(res, 'Export to Notion failed')
    assertOwner(generation)
    if (!result || typeof result.page_id !== 'string' || !result.page_id || typeof result.url !== 'string' || typeof result.title !== 'string')
      throw new Error('Notion returned an incomplete export confirmation. Check Notion before exporting again.')
    return result
  }, {timeout:120000,message:'Notion did not confirm the export in time. It may still be running.'})
}


export async function fetchNotionPages(query?: string, draft?: string) {
  const generation = getAuthGeneration()
  const params = query ? '?query=' + encodeURIComponent(query) : ''
  const res = await authFetch('/api/notion/pages' + params, {
    headers: draft ? {'X-Notion-Key': draft} : {},
    redirect: 'error',
    cache: 'no-store',
  })
  const result = await parseApiResponseAsJson<{pages: NotionPage[]; configured?: boolean}>(res, 'Failed to fetch Notion pages')
  assertOwner(generation)
  if (!Array.isArray(result.pages)) throw new Error('Could not load Notion pages. Try again.')
  return result
}

export async function updateNotionToken(token: string | null) {
  const generation = getAuthGeneration()
  const res = await authFetch('/api/notion/token', {
    redirect: 'error',
    ...(token === null ? {method: 'DELETE'} : {
      method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({token}),
    }),
  })
  const result = await parseApiResponseAsJson<{saved: boolean}>(res, 'Could not update Notion settings')
  assertOwner(generation)
  if (result.saved !== (token !== null)) throw new Error('Notion settings update was not confirmed.')
  return result.saved
}
