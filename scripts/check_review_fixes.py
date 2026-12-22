"""Approved design fixes against a production build; synthetic data only."""
import argparse,asyncio,json,sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from scripts.browser_checks import chromium_options
from playwright.async_api import async_playwright
from scripts.check_appearance import context_for, design_toggle
from scripts.check_editorial_components import CONTROL
from scripts.check_library_browser import serve,fixtures

async def check_quote(page, origin, design, width, theme, output):
    await page.goto(origin + '/viewer/bench')
    quote = page.locator('.reader-quote')
    disclosure = quote.locator('summary')
    await disclosure.wait_for()
    assert '查看转写原话 · 00:01:11' in await disclosure.inner_text()
    assert not await quote.locator('blockquote').is_visible()

    # Replay the observed cascade by loading the actual reader defaults last.
    await page.evaluate('''async () => {
        const original = document.querySelector('link[rel=stylesheet][href*="/reader-typography-"]');
        const late = original.cloneNode();
        const loaded = new Promise((resolve,reject) => { late.onload=resolve; late.onerror=reject; });
        document.head.append(late);
        await loaded;
    }''')
    colors = await quote.evaluate('''e => {
        const resolved = property => {
            const probe = document.createElement('span');
            probe.style.color = `var(${property})`;
            e.append(probe);
            const color = getComputedStyle(probe).color;
            probe.remove();
            return color;
        };
        return {
            background: getComputedStyle(e).backgroundColor,
            label: getComputedStyle(e.querySelector('summary')).color,
            text: getComputedStyle(e.querySelector('blockquote')).color,
            border: getComputedStyle(e.querySelector('blockquote')).borderLeftColor,
            surface: resolved('--ui-surface'), secondary: resolved('--ui-secondary'), accent: resolved('--ui-accent')
        };
    }''')
    if design == 'editorial':
        assert colors['background'] == colors['surface'], colors
        assert colors['label'] == colors['text'] == colors['secondary'], colors
        assert colors['border'] == colors['accent'], colors
    else:
        assert colors['background'] == ('rgb(237, 241, 247)' if theme == 'light' else 'rgb(27, 37, 52)'), colors
    assert (await disclosure.evaluate(CONTROL))['ratio'] >= 4.5, colors
    await disclosure.press('Enter')
    await quote.locator('blockquote').wait_for()
    assert await quote.locator('blockquote').inner_text() == '这是原始转写，展开后仍保留原话。'
    assert (await quote.locator('blockquote').evaluate(CONTROL))['ratio'] >= 4.5, colors
    if width in [390,1440]:
        await page.screenshot(path=str(output/f'{design}-{theme}-{width}-quote-open.png'))
    await disclosure.press('Enter')
    await quote.locator('blockquote').wait_for(state='hidden')
    if width in [390,1440]:
        await page.screenshot(path=str(output/f'{design}-{theme}-{width}-quote-closed.png'))
    return colors

async def main():
 p=argparse.ArgumentParser();p.add_argument('--browser-path');p.add_argument('--webkit',action='store_true');p.add_argument('--widths',type=int,nargs='+',default=[320,390,430,744,820,1024,1440]);p.add_argument('--output',type=Path,default=Path('appearance-checks/review-fixes'));a=p.parse_args();a.output.mkdir(parents=True,exist_ok=True)
 server=serve(Path(__file__).resolve().parents[1]/'web/dist');results=[]
 try:
  async with async_playwright() as pw:
   browser=await pw.webkit.launch() if a.webkit else await pw.chromium.launch(**chromium_options(a.browser_path))
   try:
    for width in a.widths:
     for design in ['classic','editorial']:
      for theme in ['light','dark']:
       c=await context_for(browser,width);await c.add_init_script(f"localStorage.setItem('xyz:design','{design}');localStorage.setItem('xyz:color-theme','{theme}')")
       task,summary=fixtures();task.update(title='Me at the zoo',published_at='2005-04-24',created_at='2026-11-09T05:51:46Z',duration=19,thumbnail='/data/thumbnails/cover.png',versions=[],markdown='# Me at the zoo\n\n## Contents\n\n- [AI Summary](#ai-summary)\n\n## AI Summary\n\nOriginal saved paragraph.\n\n| Design | Intent | Typography |\n| --- | --- | --- |\n| Classic | Familiar tool interface with readable notes | System sans-serif |')
       summary.update(title='本地回归：转写原话', overview='用于检查播客阅读页主题。', topics=['主题检查'], key_points=[{'topic':'主题检查','summary':'这是本地测试摘要，用于对比原话折叠条的配色。','original_quote':'这是原始转写，展开后仍保留原话。','timestamp':'00:01:11'}])
       await c.route('**/api/summaries/bench*',lambda r:r.fulfill(json=summary))
       await c.route('**/api/video-notes/tasks/bench*',lambda r:r.fulfill(json=task))
       cover=(Path(__file__).resolve().parents[1]/'design-review/appearance/fixtures/post.jpg').read_bytes()
       await c.route('**/api/image-proxy**',lambda r:r.fulfill(content_type='image/jpeg',body=cover))
       await c.route('**/data/thumbnails/cover.png*',lambda r:r.fulfill(content_type='image/jpeg',body=cover))
       page=await c.new_page();await page.goto(f'http://127.0.0.1:{server.server_port}/');await page.get_by_role('group',name='Recent content type',exact=True).wait_for();await page.reload();await page.get_by_role('group',name='Recent content type',exact=True).wait_for()
       assert await page.locator('html').get_attribute('data-design')==design
       assert await design_toggle(page).inner_text()==design.title()
       metrics=await page.evaluate('''() => {const box=e=>{const r=e.getBoundingClientRect();return {x:r.x,y:r.y,w:r.width,h:r.height,right:r.right,bottom:r.bottom}};return {brand:box(document.querySelector('.publication-brand>span')),font:getComputedStyle(document.querySelector('.publication-brand>span')).fontSize,targets:[...document.querySelectorAll('.appearance-controls button,.navigation-toggle')].map(box),filters:[...document.querySelectorAll('.dashboard-recent-filters button')].map(box),form:box(document.querySelector('#dashboard-add-content')),recent:box(document.querySelector('.dashboard-recent')),overflow:document.documentElement.scrollWidth>innerWidth+1}}''')
       assert not metrics['overflow'],(width,design,theme,metrics)
       if width<768:
        assert metrics['brand']['w']>0,(width,design,'hidden brand')
        # Two lines, not a clipped one-line wordmark or three squeezed lines.
        font=float(metrics['font'].replace('px',''));assert 2*font<=metrics['brand']['h']<3*font,(width,design,metrics['brand'])
        assert all(t['w']>=44 and t['h']>=44 for t in metrics['targets']),metrics
        assert all(t['right']<=width and t['x']>=0 for t in metrics['targets']),metrics
        assert max(f['y'] for f in metrics['filters'])-min(f['y'] for f in metrics['filters'])<1,(width,design,'wrapped filters',metrics)
       if design=='editorial' and width<=900:assert metrics['form']['y']>metrics['recent']['y'],'Intentional Editorial import order changed'
       if design=='classic' and width==1440:assert metrics['form']['h']<200,metrics
       if width in [390,1440]:await page.screenshot(path=str(a.output/f'{design}-{theme}-{width}-dashboard.png'))
       await page.goto(f'http://127.0.0.1:{server.server_port}/videos/bench');await page.locator('[data-rendering="formatted"]').wait_for();await page.get_by_text('Original saved paragraph.',exact=True).wait_for()
       assert await page.locator('.reader-body').get_by_role('heading',name='Contents',exact=True).count()==0
       assert await page.locator('.unified-outline').get_by_role('button',name='Contents',exact=True).count()==0
       assert await page.locator('.unified-outline').get_by_role('button',name='Me at the zoo',exact=True).count()==0
       assert await page.locator('.reader-metadata time').inner_text()=='Published 2005-04-24'
       assert await page.locator('.reader-metadata time').get_attribute('datetime')=='2005-04-24'
       assert await page.locator('.publication-reader-cover').count()==(1 if design=='editorial' else 0),'Approved cover removed'
       if design=='editorial':
        await page.locator('.publication-reader-cover img').wait_for()
        assert abs(await page.locator('.publication-reader-cover>.cached-image').evaluate('e=>e.getBoundingClientRect().height/e.getBoundingClientRect().width')-(10/16 if width<768 else 8/16))<.01,'Editorial cover proportions changed'
       table=await page.locator('.markdown-table').evaluate('''e=>{const th=e.querySelector('th'),range=document.createRange();range.selectNodeContents(th);const r=range.getBoundingClientRect();return {headerHeight:r.height,font:parseFloat(getComputedStyle(th).fontSize),scroll:e.scrollWidth,client:e.clientWidth,pageOverflow:document.documentElement.scrollWidth>innerWidth+1}}''')
       assert table['headerHeight']<table['font']*2,(width,design,'split table label',table)
       assert not table['pageOverflow'],(width,design,table)
       if width==390:assert table['scroll']>table['client'],table
       if width in [390,1440]:await page.screenshot(path=str(a.output/f'{design}-{theme}-{width}-reader.png'))
       if design=='editorial':
        await page.goto(f'http://127.0.0.1:{server.server_port}/settings');await page.get_by_role('combobox',name='Transcription provider',exact=True).wait_for()
        assert 'sans-serif' in await page.get_by_role('combobox',name='Transcription provider',exact=True).evaluate('e=>getComputedStyle(e).fontFamily')
        assert 'Serif' in await page.locator('h1').evaluate('e=>getComputedStyle(e).fontFamily')
        if width==390 and theme=='light':await page.screenshot(path=str(a.output/'editorial-light-390-settings.png'))
       quote_colors=await check_quote(page,f'http://127.0.0.1:{server.server_port}',design,width,theme,a.output)
       results.append({'width':width,'design':design,'theme':theme,'checks':'passed','dashboard':metrics,'table':table,'quote':quote_colors});print(json.dumps({'width':width,'design':design,'theme':theme,'checks':'passed'}),flush=True)
       await c.close()
   finally:await browser.close()
 finally:server.shutdown()
 (a.output/'results.json').write_text(json.dumps({'engine':'webkit' if a.webkit else 'chromium','data':'synthetic','results':results},indent=2))
if __name__=='__main__':asyncio.run(main())
