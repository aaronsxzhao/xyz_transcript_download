import { Lexer } from 'marked'

// Older partial notes could store raw source as a dedicated fallback chapter.
export function isTranscriptChapter(title: string): boolean {
  return /^(?:\d+[.、．]\s*)?(?:(?:Part \d+(?:\/\d+)?|第\s*\d+(?:\/\d+)?\s*部分)[:：]\s*)?(?:Original transcript|原始转写|Source passages flagged by review|核对标出的原文)$/i.test(title.trim())
}

export function notesOnly(markdown: string): string {
  if (!/original transcript|原始转写|source passages flagged by review|核对标出的原文|^> \[\d+:\d\d/im.test(markdown)) return markdown
  // Only remove the generator's source blocks. Ordinary quotations, notices,
  // playback links and Markdown examples in fenced code belong to the note.
  const lines = markdown.split(/(?<=\n)/)
  let line = 0, skippedDepth = 0
  for (const token of Lexer.lex(markdown)) {
    const start = line
    line += token.raw.split('\n').length - 1
    if (token.type === 'heading' && (!skippedDepth || token.depth <= skippedDepth)) {
      skippedDepth = token.depth > 1 && isTranscriptChapter(token.text) ? token.depth : 0
    }
    if (skippedDepth || (token.type === 'blockquote' && /^> \[\d+:\d\d(?::\d\d)?\] /.test(token.raw))) {
      lines.fill('', start, line + (token.raw.endsWith('\n') ? 0 : 1))
    }
  }
  return lines.join('')
}

// Original articles have no transcript option. For media, the empty string
// requests just the generated note, even when the reader has cached a transcript.
export function videoExportMarkdown(content: string, transcript?: string): string {
  if (transcript === undefined) return content
  const markdown = notesOnly(content)
  if (!transcript) return markdown
  // Treat speech as text, including apparent image links or embedded HTML.
  const quoted = transcript.replace(/([\\`*_\[\]<>#~|])/g, '\\$1').split(/\r\n?|\n/).map(line => '> ' + line)
  return [markdown.trimEnd(), '', '## Transcript', '', ...quoted, ''].join('\n')
}
