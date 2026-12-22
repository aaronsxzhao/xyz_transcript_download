"""Read-only live browser checks. Emit numbers, never page data or credentials."""
import asyncio
import json
import re
import time
from urllib.parse import urlparse
from scripts.browser_checks import chromium_options

ORIGIN = 'https://aipodcastsummary.online'


async def profile_browser(owner: str, token: str, local_video: str | None = None, restricted_episode: str | None = None) -> list[dict]:
    from playwright.async_api import async_playwright
    reports = []
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(**chromium_options())
        context = await browser.new_context(viewport={'width': 390, 'height': 844}, service_workers='block')
        # This five-minute diagnostic token exists only in the disposable browser
        # context. Do not save its storage state, screenshots, traces, or HARs.
        await context.add_init_script('''
          localStorage.setItem('xyz_remember_me','true');
          localStorage.setItem('xyz_access_token',TOKEN);
          localStorage.setItem('xyz_user',JSON.stringify({id:OWNER,email:'',authenticated:true}));
        '''.replace('TOKEN', json.dumps(token)).replace('OWNER', json.dumps(owner)))

        async def read_only(route):
            request = route.request
            if not request.url.startswith(ORIGIN + '/'):
                return await route.abort()
            if urlparse(request.url).path == '/api/performance':
                # Keep synthetic visits out of the real user's timing samples.
                return await route.fulfill(status=204)
            if request.method not in {'GET', 'HEAD'}:
                return await route.abort()
            await route.continue_()

        await context.route('**/*', read_only)
        routes = [
            ('dashboard', '/', '/api/stats'),
            ('podcast_index', '/podcasts?platform=xiaoyuzhou', '/api/podcasts'),
            ('episodes', '/podcasts/62382c1103bea1ebfffa1c00/episodes', '/api/podcasts/content'),
            ('channel', '/videos?platform=youtube&channel=Brooks+Trading+Course', '/api/video-notes/tasks/by-channel'),
            ('summary', '/viewer/69b1512984bce022f9ea354c', '/api/summaries/69b1512984bce022f9ea354c'),
            ('video_note', '/videos/bc2c988b-2b4', '/api/video-notes/tasks/bc2c988b-2b4'),
            ('library', '/library', '/api/library'),
            ('settings', '/settings', '/api/settings'),
        ]
        routes.append(('latest_summary', '/viewer/699acfb5de29766da924dee1', '/api/summaries/699acfb5de29766da924dee1'))
        if restricted_episode:
            routes.append(('restricted_summary','/viewer/'+restricted_episode,'/api/summaries/'+restricted_episode))
        if local_video:
            routes.append(('local_video_note', '/videos/' + local_video, '/api/video-notes/tasks/' + local_video))
        for label, path, critical in routes:
            page = await context.new_page()
            errors, failed, image_server_errors = [], [], []
            page.on('response', lambda response: image_server_errors.append(1)
                    if response.status >= 500 and urlparse(response.url).path.startswith('/data/') else None)
            page.on('pageerror', lambda error: errors.append(1))
            page.on('requestfailed', lambda request: failed.append(1)
                    if request.url.startswith(ORIGIN + '/assets/') else None)
            started = time.perf_counter()
            report = {'library_profile': 'check_' + label, 'status': 0}
            try:
                async with page.expect_response(lambda response: urlparse(response.url).path == critical, timeout=25000) as pending:
                    await page.goto(ORIGIN + path, wait_until='domcontentloaded', timeout=25000)
                response = await pending.value
                report['status'] = response.status
                data = await response.json()
                if response.status != 200:
                    raise RuntimeError('Page API check failed')
                if label in {'summary', 'latest_summary'}:
                    await page.get_by_role('heading', name='Overview', exact=True).wait_for(timeout=10000)
                    report['topic_columns'] = await page.locator('[data-topic-column]').count()
                elif label in {'episodes', 'episode_navigation', 'channel'}:
                    rows = data if isinstance(data, list) else data['tasks']
                    if rows:
                        await page.get_by_text(rows[0]['title'], exact=True).first.wait_for(timeout=10000)
                elif label == 'podcast_index':
                    times=[]
                    report.update(channels_opened=0, navigation_stage=0)
                    for podcast in data:
                        if podcast.get('platform')!='xiaoyuzhou' or not podcast.get('episode_preview'):continue
                        target=page.locator(f'a[href="/podcasts/{podcast["pid"]}/episodes"]')
                        report['navigation_stage']=1  # Source card visible
                        await target.wait_for(timeout=10000)
                        opened=time.perf_counter()
                        report['navigation_stage']=2  # Card navigation
                        await target.click()
                        report['navigation_stage']=3  # Cached episode content
                        await page.get_by_text(podcast['episode_preview'][0]['title'],exact=True).first.wait_for(timeout=10000)
                        times.append(round((time.perf_counter()-opened)*1000))
                        report['channels_opened']=len(times)
                        report['navigation_stage']=4  # Return to source list
                        await page.go_back(wait_until='domcontentloaded')
                    report['channels_opened']=len(times)
                    report['max_navigation_ms']=max(times,default=0)
                    if not times:raise RuntimeError('Podcast content previews missing')
                elif label == 'restricted_summary':
                    if not data.get('quality_warning') or data.get('source_status')!='purchase_required':
                        raise RuntimeError('Reported source restriction is missing')
                    await page.get_by_role('heading',name='Purchase required',exact=True).wait_for(timeout=10000)
                    report['source_access_visible']=1
                    previous=page.locator('details').filter(has=page.locator('summary',has_text='Previous incomplete result'))
                    if await previous.get_attribute('open') is not None: raise RuntimeError('Invalid summary presented as normal content')
                    report['invalid_summary_collapsed']=1
                elif label == 'dashboard':
                    await page.locator('.dashboard-stats svg').first.wait_for(timeout=10000)
                    colors = await page.locator('.dashboard-stats svg').evaluate_all('(nodes)=>nodes.map(n=>getComputedStyle(n).color)')
                    report['stat_colors'] = len(set(colors))
                    positions=await page.evaluate("()=>[document.querySelector('.dashboard-stats'),document.querySelector('#dashboard-add-content'),Array.from(document.querySelectorAll('h2')).find(n=>n.textContent==='Continue reading'||n.textContent==='Continue reading · Podcasts')].map(n=>n.getBoundingClientRect().top)")
                    updates=await page.evaluate('''async()=>{const r=await fetch('/api/content-updates',{headers:{Authorization:'Bearer '+localStorage.getItem('xyz_access_token')}});if(!r.ok)throw Error('Updates unavailable');const d=await r.json();return {count:d.items.length,snapshot:!!d.dismiss_before}}''')
                    report['new_content_items']=updates['count']
                    if updates['count']:
                        banner=page.locator('[aria-label="New content"]')
                        await banner.wait_for(timeout=10000)
                        if updates['snapshot']:
                            report['new_content_first']=int((await banner.bounding_box())['y']<(await page.locator('.dashboard-stats').bounding_box())['y'])
                            if not report['new_content_first']:raise RuntimeError('New content must appear above statistics')
                    report['dashboard_order']=int(positions[0]<positions[1]<positions[2])
                    if not report['dashboard_order']:raise RuntimeError('Dashboard section order incorrect')
                    if report['stat_colors'] < 5: raise RuntimeError('Dashboard icon colors missing')
                elif label == 'library':
                    if any(row['status'] != 'completed' for row in data['items']): raise RuntimeError('Library includes unfinished tasks')
                    report['artwork_items'] = sum(bool(row.get('thumbnail')) for row in data['items'])
                    await page.get_by_role('heading', name='Library', exact=True).wait_for(timeout=10000)
                    await page.locator('main a[href^="/viewer/"], main a[href^="/videos/"]').first.wait_for(timeout=10000)
                elif label in {'video_note', 'local_video_note'}:
                    await page.locator('article').wait_for(timeout=10000)
                    report['note_ready_ms'] = round((time.perf_counter() - started) * 1000)
                    try:
                        await page.locator('article[data-rendering="formatted"]').wait_for(timeout=5000)
                    except Exception:
                        await page.wait_for_timeout(300)
                    images = await page.locator('article img').element_handles()
                    loaded = 0
                    for img in images:
                        try:
                            await img.scroll_into_view_if_needed(timeout=3000)
                            await page.wait_for_function('(image) => image.complete', arg=img, timeout=10000)
                            loaded += int(await img.evaluate('(image) => image.naturalWidth > 0'))
                        except Exception:
                            pass
                    expected = len(set(re.findall(r'/data/screenshots/[A-Za-z0-9_.-]+', data.get('markdown', ''))))
                    report.update(loaded_images=loaded, missing_images=max(expected, len(images)) - loaded)
                    bounds = await page.locator('article img').evaluate_all('(nodes)=>nodes.map(n=>{const r=n.getBoundingClientRect();return [r.width,r.height]})')
                    report['largest_preview_width'] = round(max((r[0] for r in bounds), default=0))
                    report['largest_preview_height'] = round(max((r[1] for r in bounds), default=0))
                    if report['largest_preview_width'] > 761 or report['largest_preview_height'] > 421:
                        raise RuntimeError('Screenshot preview exceeds reader bounds')
                    mark_started = time.perf_counter()
                    await page.get_by_role('tab', name='Mind map', exact=True).or_(page.get_by_role('button', name='Mind Map', exact=True)).click()
                    await page.locator('svg.markmap foreignObject').first.wait_for(timeout=15000)
                    report['mindmap_ms'] = round((time.perf_counter() - mark_started) * 1000)
                    await page.get_by_role('button', name=re.compile('zoom in', re.I)).click()
                    await page.get_by_role('button', name=re.compile('fit to view', re.I)).click()
                    note_started = time.perf_counter()
                    await page.get_by_role('tab', name='Summary', exact=True).or_(page.get_by_role('button', name='Note', exact=True)).click()
                    await page.locator('article').wait_for(state='visible', timeout=5000)
                    report['return_to_note_ms'] = round((time.perf_counter() - note_started) * 1000)
                else:
                    await page.locator('select[aria-label="Summary provider"]').wait_for(timeout=10000)
                    await page.wait_for_function("!document.querySelector('select[aria-label=\"Summary provider\"]')?.disabled")
                document = await page.evaluate("(() => {const n=performance.getEntriesByType('navigation')[0];return [n?.encodedBodySize||0,n?.decodedBodySize||0]})()")
                report['document_wire_bytes'], report['document_decoded_bytes'] = document
                report['first_paint_ms'] = await page.evaluate("Math.round(performance.getEntriesByName('first-contentful-paint')[0]?.startTime || 0)")
                sizes = await page.evaluate("(() => {const r=performance.getEntriesByType('resource').filter(e=>new URL(e.name).pathname.startsWith('/assets/'));return [r.reduce((s,e)=>s+e.encodedBodySize,0),r.reduce((s,e)=>s+e.decodedBodySize,0)]})()")
                report['asset_wire_bytes'], report['asset_decoded_bytes'] = sizes
                report['milliseconds'] = round((time.perf_counter() - started) * 1000)
            except Exception as error:
                report['status'] = 500
                report['error_kind'] = 1 if type(error).__name__ == 'TimeoutError' else 2
            report.update(js_errors=len(errors), failed_requests=len(failed), image_server_errors=len(image_server_errors))
            if errors or failed or image_server_errors:
                report['status'] = 500
            reports.append(report)
            await page.close()
        await context.close()
        # Check the actual deployed worker separately from the cold measurements.
        warm = await browser.new_context(viewport={'width':390,'height':844}, service_workers='allow')
        await warm.add_init_script('''localStorage.setItem('xyz_remember_me','true');
          localStorage.setItem('xyz_access_token',TOKEN);
          localStorage.setItem('xyz_user',JSON.stringify({id:OWNER,email:'',authenticated:true}));'''.replace('TOKEN',json.dumps(token)).replace('OWNER',json.dumps(owner)))
        await warm.route('**/*',read_only)
        page = await warm.new_page()
        report = {'library_profile':'check_cached_settings','status':500}
        try:
            await page.goto(ORIGIN+'/settings',wait_until='domcontentloaded',timeout=25000)
            await page.wait_for_function('!!navigator.serviceWorker.controller',timeout=30000)
            started = time.perf_counter()
            await page.reload(wait_until='domcontentloaded',timeout=5000)
            await page.locator('select[aria-label="Summary provider"]').wait_for(timeout=10000)
            await page.wait_for_function("!document.querySelector('select[aria-label=\"Summary provider\"]').disabled")
            report['milliseconds'] = round((time.perf_counter()-started)*1000)
            counts = await page.evaluate("(async()=>{let good=0,bad=0;for(const name of await caches.keys())if(name.startsWith('xyz-public-'))for(const request of await(await caches.open(name)).keys()){const path=new URL(request.url).pathname;if(path==='/__xyz_public_shell__'||path.startsWith('/assets/'))good++;else bad++}return [good,bad]})()")
            report['public_cache_files'], report['private_cache_files'] = counts
            if counts[0]>0 and counts[1]==0: report['status']=200
        except Exception:
            pass
        reports.append(report)
        await warm.close()
        await browser.close()
    return reports
