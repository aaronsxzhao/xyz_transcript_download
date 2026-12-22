"""Compare rendered navigation and API counts on two local production builds."""
import argparse
import asyncio
from collections import Counter
import json
from pathlib import Path
import sys
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.browser_checks import chromium_options
from scripts.check_appearance import async_playwright, context_for, serve


async def measure(browser, origin, delay):
    context = await context_for(browser, 1280)
    calls = Counter()
    timings = {}
    recent = '.dashboard-recent a[href="/videos/bench"]'
    card = '.library-card[href="/videos/bench"]'

    async def fixture(route):
        url = urlparse(route.request.url)
        query = parse_qs(url.query)
        name = url.path
        if name == '/api/library':
            name = 'history' if 'ids' in query else 'recent' if query.get('limit') == ['12'] else 'library'
        calls[name] += 1
        if name in ('recent', 'library', '/api/stats', '/api/library/sources', '/api/video-notes/tasks/bench'):
            await asyncio.sleep(delay / 1000)
        if name in ('recent', 'library'):
            rows = [dict(id='bench' if not i else str(i), kind='video', content_type='video',
                         title=f'Saved video {i}', source='Synthetic source', platform='youtube',
                         status='completed', date='2026-10-29', thumbnail='') for i in range(18)]
            return await route.fulfill(json={'items': rows[:12] if name == 'recent' else rows,
                                             'next_cursor': 'later' if name == 'recent' else None})
        await route.fallback()

    await context.route('**/api/**', fixture)
    page = await context.new_page()
    page.set_default_timeout(8000)
    await page.add_init_script("addEventListener('click',()=>window.clicked=performance.now(),true)")

    async def painted(step, selector):
        await page.wait_for_function("""s => {
          const el = document.querySelector(s)
          return el?.offsetHeight && (s !== '.reader-body' || el.innerText.includes('A readable paragraph'))
        }""", arg=selector)
        timings[step] = round(await page.evaluate("""() => new Promise(resolve =>
          requestAnimationFrame(() => requestAnimationFrame(() => resolve(performance.now()-(window.clicked||0)))))"""))

    try:
        await page.goto(origin)
        await painted('dashboard', recent)
        for target in ('library', 'note'):
            for visit in (1, 2):
                await page.locator('.dashboard-recent a[href="/library"]' if target == 'library' else recent).click()
                await painted(f'{target}_{visit}', card if target == 'library' else '.reader-body')
                if target == 'library':
                    await page.locator('.library-card[href="/videos/17"]').wait_for()
                # Let background validation finish before the next navigation.
                await page.wait_for_timeout(delay + 200)
                await page.evaluate('window.clicked=performance.now()')
                await page.go_back()
                await painted(f'back_{target}_{visit}', recent)
                await page.wait_for_timeout(delay + 200)
        await page.reload()
        await painted('reload', recent)
        await page.wait_for_timeout(delay + 200)
        return {'ms': timings, 'calls': dict(calls)}
    finally:
        await context.close()


async def main(args):
    servers = {'before': serve(args.baseline_dist.resolve()), 'after': serve(args.current_dist.resolve())}
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(**chromium_options(args.browser_path))
            for iteration in range(args.runs):
                for label, server in servers.items():
                    result = await measure(browser, f'http://127.0.0.1:{server.server_port}', args.delay)
                    print(json.dumps(dict(build=label, run=iteration + 1, **result)), flush=True)
                    if label == 'after':
                        # One request per document, including a full page reload.
                        assert result['calls']['recent'] == result['calls']['/api/stats'] == 2, result
                        assert result['calls']['library'] == result['calls']['/api/library/sources'] == 1, result
            await browser.close()
    finally:
        for server in servers.values():
            server.shutdown()
            server.server_close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--baseline-dist', type=Path, required=True)
    parser.add_argument('--current-dist', type=Path, default=Path('web/dist'))
    parser.add_argument('--browser-path')
    parser.add_argument('--runs', type=int, default=3)
    parser.add_argument('--delay', type=int, default=650, help='Controlled API delay in milliseconds')
    asyncio.run(main(parser.parse_args()))
