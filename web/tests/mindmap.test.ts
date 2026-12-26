import { expect, it } from 'vitest'
import { buildMapOutline } from '../src/lib/mindmapOutline'
import { prepareNoteMarkdown } from '../src/lib/noteMarkdown'

it('keeps the source link in the note and renders its label, formula and code in the map', () => {
  const markdown = '# Study notes\n\n## A formula\n\n$E=mc^2$\n\n- [Source](https://example.com)\n- `code`'
  expect(prepareNoteMarkdown(markdown)).toContain('[Source](https://example.com)')
  const { root, limited } = buildMapOutline(markdown)
  expect(limited).toBe(false)
  expect(root.content).toBe('Study notes')
  expect(root.children[0].content).toBe('A formula')
  expect(root.children[0].children.map(node => node.content)).toEqual(['$E=mc^2$', 'Source', 'code'])
})
