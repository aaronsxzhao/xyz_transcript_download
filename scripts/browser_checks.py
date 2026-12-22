"""Shared Playwright policy for regression scripts. Never retry without a sandbox."""
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit


def chromium_options(executable=None):
    options = dict(headless=True, chromium_sandbox=True, ignore_default_args=[
        '--disable-client-side-phishing-detection', '--disable-ipc-flooding-protection',
        '--unsafely-disable-devtools-self-xss-warnings', '--enable-unsafe-swiftshader',
    ])
    executable = executable or os.environ.get('XYZ_CHROMIUM_PATH')
    if executable:
        options['executable_path'] = executable
    elif sys.platform == 'darwin' and Path('/Applications/Google Chrome.app').is_dir():
        options['channel'] = 'chrome'
    return options


def loopback(url):
    parsed = urlsplit(url)
    return (parsed.scheme in {'http', 'https', 'ws', 'wss'} and parsed.username is None
            and parsed.hostname in {'127.0.0.1', 'localhost', '::1'})


def inspection_origin(value, allow_remote):
    url = urlsplit(value)
    if (url.scheme not in {'http', 'https'} or not url.hostname or url.username is not None
            or url.path not in {'', '/'} or url.query or url.fragment or '\\' in value
            or any(c.isspace() for c in value) or url.port == 0
            or not (loopback(value) or (allow_remote and url.scheme == 'https'))):
        raise ValueError('Supply a loopback origin or an explicitly authorized HTTPS origin')
    return value.rstrip('/')


# Register first so synthetic fixtures can fulfill requests before this guard.
# Browser-local blob and data URLs do not use the network.
def external_request(url):
    return urlsplit(url).scheme in {'http', 'https', 'ws', 'wss'} and not loopback(url)


def continue_local(route):
    """Bypass lower-priority fixture routes only for a local resource."""
    return route.continue_() if loopback(route.request.url) else route.abort()


async def local_context(browser, **options):
    options.setdefault('service_workers', 'block')
    context = await browser.new_context(**options)
    await context.route(external_request, lambda route: route.abort())
    await context.route_web_socket(external_request, lambda socket: socket.close())
    return context


def local_context_sync(browser, **options):
    options.setdefault('service_workers', 'block')
    context = browser.new_context(**options)
    context.route(external_request, lambda route: route.abort())
    context.route_web_socket(external_request, lambda socket: socket.close())
    return context
