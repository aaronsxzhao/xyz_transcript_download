"""Cold startup must work even when every external JS/CSS request is blocked."""
import argparse
import asyncio
import functools
import json
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlparse
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from scripts.check_page_boundaries import DataPreview
from scripts.check_network_resilience import PreviewServer
from scripts.check_page_loading import token
from api.frontend import frontend_html
from playwright.async_api import async_playwright, TimeoutError as BrowserTimeout

class StreamingPreview(DataPreview):
    def do_GET(self):
        if self.path == '/settings?skin=1':
            html=frontend_html(Path(self.directory),'settings',True,'https://example.supabase.co').encode()
            split=html.index(b'</head>')+len(b'</head>')
            self.send_response(200);self.send_header('Content-Type','text/html; charset=utf-8');self.send_header('Content-Length',str(len(html)));self.end_headers()
            self.wfile.write(html[:split]);self.wfile.flush();time.sleep(3);self.wfile.write(html[split:]);return
        if self.path == '/settings?tail=1':
            html=frontend_html(Path(self.directory),'settings',True,'https://example.supabase.co').encode()
            start=html.index(b'<script data-document-program')
            split=start+(len(html)-start)//2  # Leave the actual inline script unclosed.
            self.send_response(200);self.send_header('Content-Type','text/html; charset=utf-8');self.send_header('Content-Length',str(len(html)));self.end_headers()
            self.wfile.write(html[:split]);self.wfile.flush()
            self.state['tail_release'].wait(30)
            self.wfile.write(html[split:]);return
        if self.path == '/settings?stream=1':
            html=frontend_html(Path(self.directory),'settings',True,'https://example.supabase.co').encode()
            split=html.index(b'<script data-document-program')
            self.send_response(200);self.send_header('Content-Type','text/html; charset=utf-8');self.send_header('Content-Length',str(len(html)));self.end_headers()
            self.wfile.write(html[:split]);self.wfile.flush();time.sleep(3);self.wfile.write(html[split:]);return
        super().do_GET()


async def check(browser, dist, label, output=None):
    state={'reads':[],'asset_delay':0,'document_delay':0,'release':False,'tail_release':threading.Event()}
    handler=type('Handler',(StreamingPreview,),{'state':state})
    server=PreviewServer(('127.0.0.1',0),functools.partial(handler,directory=str(dist),bootstrap=True))
    threading.Thread(target=server.serve_forever,daemon=True).start()
    origin=f'http://127.0.0.1:{server.server_port}'
    context=await browser.new_context(viewport={'width':1440,'height':1000}, service_workers='block')
    await context.add_init_script("if(location.protocol==='http:'){localStorage.setItem('xyz_access_token',"+json.dumps(token(int(time.time())+3600))+");localStorage.setItem('xyz_user',JSON.stringify({id:'bench',email:'bench@example.com',authenticated:true}));window.WebSocket=class{static OPEN=1;readyState=0;send(){}close(){}}}")
    denied=[]
    async def assets(route):
        path=urlparse(route.request.url).path
        if path.endswith(('.js','.css')):
            denied.append(path);return await route.fulfill(status=503,body='Synthetic blocked file',content_type='application/javascript' if path.endswith('.js') else 'text/css')
        await route.continue_()
    await context.route('**/assets/**',assets)
    results={'label':label}
    if output:output.mkdir(parents=True,exist_ok=True)
    # WebKit screenshot waits for document.fonts.ready, which can wait for EOF.
    # Do not let optional artifact collection release the stalled-tail fixture.
    capture_stream=output and browser.browser_type.name!='webkit'
    try:
        for name,path,selector in [('settings','/settings','select[aria-label="Summary provider"]'),('podcasts','/podcasts','main h1'),('summary','/viewer/699acfb5de29766da924dee1','text=Readable podcast overview.'),('local','/videos/local-completed','article')]:
            page=await context.new_page();errors=[];console_errors=[]
            page.on('pageerror',lambda error:errors.append(str(error)[:300]))
            page.on('console',lambda message:console_errors.append(message.text[:300]) if message.type=='error' else None)
            started=time.monotonic()
            await page.goto(origin+path,wait_until='commit')
            opened=False
            try:
                await page.wait_for_function("!document.querySelector('#startup-shell')",timeout=2500)
                await page.locator(selector).first.wait_for(timeout=2500);opened=True
            except BrowserTimeout:pass
            results[name]={'opens':opened,'milliseconds':round((time.monotonic()-started)*1000)}
            if label.startswith('after'):
                assert opened,{'results':results,'errors':errors,'console_errors':console_errors,'importmaps':await page.locator('script[type=importmap]').count(),'entry':await page.locator('[data-entry]').count()}
                assert not errors,errors
                if name=='settings':
                    await page.wait_for_function("!document.querySelector('select[aria-label=\"Summary provider\"]').disabled")
                    await page.get_by_label('Integration Token', exact=True).wait_for(timeout=2000)
                    assert not denied,denied
                    await page.get_by_role('link',name='Library',exact=True).click()
                    await page.locator('input[aria-label="Search saved notes"]').wait_for(timeout=2000)
                    results['navigation_interactive']=True
                if name=='local':
                    await page.wait_for_function("Array.from(document.querySelectorAll('article img')).some(image=>image.naturalWidth>0)",timeout=3000)
                    results['screenshots_without_external_js']=True
            await page.close()
        if label.startswith('after'):
            for path, selector in (
                ('/viewer/699acfb5de29766da924dee1', 'text=Readable podcast overview.'),
                ('/videos/local-completed', 'article'),
            ):
                page = await context.new_page()
                requested, release = asyncio.Event(), asyncio.Event()

                async def hold_typography(route):
                    requested.set()
                    await release.wait()
                    await route.continue_()

                await page.route('**/assets/reader-typography-*.css', hold_typography)
                try:
                    await page.goto(origin + path, wait_until='commit')
                    await asyncio.wait_for(requested.wait(), timeout=3)
                    await page.locator(selector).first.wait_for(timeout=3000)
                    release.set()
                    await page.wait_for_function(
                        "Array.from(document.styleSheets).some(sheet => sheet.href?.includes('/reader-typography-'))",
                        timeout=3000,
                    )
                finally:
                    release.set()
                    await page.close()
            results['readers_open_before_typography'] = True
            page=await context.new_page();before=state['reads'].count('/api/settings');started=time.monotonic()
            await page.goto(origin+'/settings?stream=1',wait_until='commit')
            await page.locator('#startup-shell nav').wait_for(timeout=1500)
            results['streamed_navigation_ms']=round((time.monotonic()-started)*1000)
            await page.wait_for_timeout(350)
            assert state['reads'].count('/api/settings')==before+1
            assert await page.locator('[data-document-program]').count()==0
            results['early_settings_before_program']=True
            await page.locator('select[aria-label="Summary provider"]').wait_for(timeout=5000)
            results['streamed_program_ready_ms']=round((time.monotonic()-started)*1000)
            assert state['reads'].count('/api/settings')==before+1
            await page.close()
            # Reproduce a stalled HTML tail. Recovery must mount before the
            # document finishes, without credentials or a second module identity.
            page=await context.new_page();recovery=[]
            async def allow_recovery(route):
                recovery.append(route.request)
                await route.continue_()
            await page.route('**/assets/startup-program-*.js',allow_recovery)
            await context.add_cookies([{'name':'startup-private','value':'fixture','url':origin}])
            started=time.monotonic()
            await page.goto(origin+'/settings?tail=1',wait_until='commit')
            await page.wait_for_timeout(500)
            assert not recovery, 'Healthy startup must not duplicate the module graph'
            if capture_stream:await page.screenshot(path=str(output/(label+'-stalled.png')))
            select=page.locator('select[aria-label="Summary provider"]')
            await select.wait_for(timeout=15000)
            await page.wait_for_function("!document.querySelector('select[aria-label=\"Summary provider\"]').disabled")
            assert await page.evaluate('document.readyState')=='loading'
            assert await page.locator('[data-document-program]').count()==1
            assert not state['tail_release'].is_set()
            assert len(recovery)==1
            headers=await recovery[0].all_headers()
            assert 'authorization' not in headers and 'cookie' not in headers
            results['stalled_tail_recovered_ms']=round((time.monotonic()-started)*1000)
            if capture_stream:await page.screenshot(path=str(output/(label+'-recovered.png')))
            await select.evaluate("el=>el.dataset.sameMount='true'")
            state['tail_release'].set()
            await page.wait_for_load_state('load')
            assert await page.locator('script[type=importmap]').count()==1
            assert await select.get_attribute('data-same-mount')=='true'
            results['late_inline_does_not_remount']=True
            await page.close()
            # An unavailable recovery asset must leave the embedded path usable.
            state['tail_release'].clear();page=await context.new_page()
            async def unavailable(route):
                await route.fulfill(status=503,body='Unavailable')
            await page.route('**/assets/startup-program-*.js',unavailable)
            await page.goto(origin+'/settings?tail=1',wait_until='commit')
            async with page.expect_response(lambda r:'startup-program-' in r.url,timeout=15000) as pending:
                pass
            assert (await pending.value).status==503
            assert await page.locator('#startup-shell').count()==1
            state['tail_release'].set()
            await page.locator('select[aria-label="Summary provider"]').wait_for(timeout=2500)
            assert await page.locator('script[type=importmap]').count()==1
            results['recovery_failure_preserves_inline']=True
            await page.close()
            # If the inline tail wins after recovery starts, cancel that transfer.
            state['tail_release'].clear();state['asset_delay']=30
            page=await context.new_page()
            await page.route('**/assets/startup-program-*.js',lambda route:route.continue_())
            async with page.expect_request(lambda r:'startup-program-' in r.url,timeout=15000):
                await page.goto(origin+'/settings?tail=1',wait_until='commit')
            async with page.expect_event('requestfailed',predicate=lambda r:'startup-program-' in r.url,timeout=2500):
                state['tail_release'].set()
                await page.locator('select[aria-label="Summary provider"]').wait_for(timeout=2500)
            assert await page.locator('script[type=importmap]').count()==1
            results['inline_win_cancels_recovery']=True
            state['asset_delay']=0
            await page.close()
            # Exercise the watchdog without any framework ever executing.
            page=await context.new_page();await page.clock.install()
            raw=(Path(__file__).resolve().parents[1]/'web/index.html').read_text()
            raw=raw.replace('<!-- xyz-startup -->','<script>'+(Path(__file__).resolve().parents[1]/'web/src/startup.js').read_text()+'</script>')
            raw=raw.replace('<script type="module" src="/src/main.tsx"></script>','')
            await page.route('**/podcasts?probe=private-value',lambda route:route.fulfill(body=raw,content_type='text/html'))
            await page.route('**/api/performance',lambda route:route.fulfill(status=204))
            await page.goto(origin+'/podcasts?probe=private-value',wait_until='domcontentloaded')
            async with page.expect_request(lambda request:urlparse(request.url).path=='/api/performance',timeout=3000) as pending:
                await page.clock.fast_forward(13000)
            payload=(await pending.value).post_data_json
            assert payload['stage']=='bootstrap' and payload['outcome']=='slow' and payload['page']=='podcasts'
            assert payload['program_embedded'] is False
            assert 'private-value' not in json.dumps(payload) and 'url' not in payload
            results['pre_framework_failure_recorded']=True
            await page.close()
        results['external_requests_denied']=len(denied)
        print(json.dumps(results),flush=True)
    finally:
        await context.close();server.shutdown()

async def check_skin(browser, dist, label, output=None):
    # A nine-second skin transfer exceeds the unchanged eight-second timeout
    # when started after the three-second document. Early preload must overlap it.
    state={'reads':[],'asset_delay':9,'document_delay':0,'release':False}
    handler=type('SkinHandler',(StreamingPreview,),{'state':state})
    server=PreviewServer(('127.0.0.1',0),functools.partial(handler,directory=str(dist),bootstrap=True))
    threading.Thread(target=server.serve_forever,daemon=True).start()
    context=await browser.new_context(viewport={'width':390,'height':900},service_workers='block')
    await context.add_init_script("localStorage.setItem('xyz:design','editorial');localStorage.setItem('xyz:color-theme','light');localStorage.setItem('xyz_access_token',"+json.dumps(token(int(time.time())+3600))+");localStorage.setItem('xyz_user',JSON.stringify({id:'bench',email:'bench@example.com',authenticated:true}));window.WebSocket=class{static OPEN=1;readyState=0;send(){}close(){}}")
    try:
        page=await context.new_page();started=time.monotonic()
        await page.goto(f'http://127.0.0.1:{server.server_port}/settings?skin=1',wait_until='commit')
        await page.wait_for_timeout(350)
        early=any(path.startswith('/assets/editorial-') for path in state['reads'])
        assert await page.locator('[data-document-program]').count()==0
        await page.locator('select[aria-label="Summary provider"]').wait_for(timeout=14000)
        design=await page.locator('html').get_attribute('data-design')
        report={'label':label,'skin_preload_before_program':early,'design':design,'ready_ms':round((time.monotonic()-started)*1000)}
        if label.startswith('after'):
            assert early and design=='editorial',report
            assert await page.locator('html').get_attribute('data-theme')=='light'
            assert await page.evaluate("Array.from(document.querySelectorAll('link[rel=stylesheet]')).some(link=>link.href.includes('/editorial-')&&link.sheet)")
            preloads=await page.locator('link[data-appearance-preload]').evaluate_all('(links)=>links.map(link=>link.href)')
            assert len(preloads)==1 and '/editorial-' in preloads[0],preloads
            if output:await page.screenshot(path=str(output/(label+'-selected-skin.png')))
        print(json.dumps(report),flush=True)
    finally:
        await context.close();server.shutdown()


async def main():
    parser=argparse.ArgumentParser();parser.add_argument('--baseline-dist',type=Path);parser.add_argument('--browser-path');parser.add_argument('--browser-args',type=Path);parser.add_argument('--webkit',action='store_true');parser.add_argument('--output',type=Path);args=parser.parse_args()
    current=Path(__file__).resolve().parents[1]/'web/dist'
    async with async_playwright() as p:
        for label,dist in [('before',args.baseline_dist),('after',current)]:
            if not dist:continue
            browser=await p.chromium.launch(executable_path=args.browser_path,headless=True,args=json.loads(args.browser_args.read_text()) if args.browser_args else ['--no-sandbox'])
            await check(browser,dist,label,args.output);await check_skin(browser,dist,label,args.output);await browser.close()
        if args.webkit:
            browser=await p.webkit.launch(headless=True);await check(browser,current,'after-webkit',args.output);await check_skin(browser,current,'after-webkit',args.output);await browser.close()
if __name__=='__main__':asyncio.run(main())
