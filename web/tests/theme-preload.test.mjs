import { expect, it } from 'vitest'
import { parseFragment } from 'parse5'
import { renderThemeScript } from '../scripts/theme-preload.mjs'

const script = () => parseFragment('<script></script>').childNodes[0]
const manifest = {
  'src/editorial.css': {file: 'assets/editorial-aB2_1.css'},
  'src/classic-light.css': {file: 'assets/classic-light-d_E-7.css'},
  'src/editorial-fonts.css': {css: ['assets/editorial-fonts-Xy3.css']},
}

it('keeps generated file names exclusively in data attributes', () => {
  const code = 'const assets = document.currentScript.dataset;'
  const output = parseFragment(renderThemeScript(script(), code, manifest))
  expect(output.childNodes).toHaveLength(1)
  const [element] = output.childNodes
  expect(element.childNodes[0].value).toBe(code)
  expect(Object.fromEntries(element.attrs.map(({name, value}) => [name, value]))).toEqual({
    'data-editorial': '/assets/editorial-aB2_1.css',
    'data-classic-light': '/assets/classic-light-d_E-7.css',
    'data-fonts': '/assets/editorial-fonts-Xy3.css',
  })
})

it('fails the build on missing or unexpected theme asset names', () => {
  for (const file of [undefined, 'https://example.org/other.css', 'assets/editorial-a/b.css',
    'assets/editorial-a".css', 'assets/editorial-abc.css?version=1', 'assets/editorial-a.js']) {
    const input = {...manifest, 'src/editorial.css': {file}}
    expect(() => renderThemeScript(script(), 'void 0', input)).toThrow('Invalid build asset')
  }
})
