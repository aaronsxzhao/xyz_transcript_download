import { serializeOuter } from 'parse5'

// Vite asset names are data. Keep them out of the inline JavaScript source.
export function renderThemeScript(node, code, manifest) {
  const attributes = [
    ['data-editorial', 'editorial'],
    ['data-classic-light', 'classic-light'],
    ['data-fonts', 'editorial-fonts'],
  ].map(([name, asset]) => {
    const entry = manifest['src/' + asset + '.css']
    const file = entry?.css?.[0] ?? entry?.file
    const prefix = 'assets/' + asset + '-'
    if (typeof file !== 'string' || !file.startsWith(prefix) || !/^[A-Za-z0-9_-]+\.css$/.test(file.slice(prefix.length))) {
      throw new Error('Invalid build asset for ' + asset)
    }
    return {name, value: '/' + file}
  })
  if (!code || /<\/script/i.test(code)) throw new Error('Invalid theme bootstrap')
  node.attrs = attributes
  node.childNodes = [{nodeName: '#text', value: code, parentNode: node}]
  return serializeOuter(node)
}
