"""Check the same browser policy for script entry points and imported fixtures."""
import ast
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts.browser_checks import (
    chromium_options, continue_local, external_request, inspection_origin, local_context_sync,
)


def test_browser_launch_policy(monkeypatch):
    monkeypatch.setenv('XYZ_CHROMIUM_PATH', '/controlled/chrome')
    assert chromium_options()['executable_path'] == '/controlled/chrome'
    assert chromium_options('/explicit/chrome')['executable_path'] == '/explicit/chrome'
    assert chromium_options()['chromium_sandbox'] is True
    root = Path(__file__).resolve().parents[1] / 'scripts'
    for path in [*root.glob('check_*.py'), root / 'profile_live_browser.py']:
        source = path.read_text()
        assert '--no-sandbox' not in source and '--ignore-certificate-errors' not in source, path
        assert '--browser-args' not in source and '/tmp/chromium' not in source, path
        for call in (n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Call)):
            method = ast.unparse(call.func)
            if method.endswith('.chromium.launch'):
                assert 'chromium_options(' in ast.unparse(call) or (
                    path.name == 'check_cloud_browser.py' and 'options = chromium_options(' in source
                ), path
            if method.endswith('.new_context') and path.name.startswith('check_'):
                assert path.name == 'check_cloud_browser.py', path


@pytest.mark.parametrize('target', [
    'http://127.0.0.1:9000', 'https://localhost:3000', 'http://[::1]:8100',
])
def test_local_smoke_origin(target):
    assert inspection_origin(target + '/', False) == target
    assert not external_request(target + '/assets/script.js')


@pytest.mark.parametrize('target', [
    'https://127.0.0.1.example.org', 'https://localhost.example.org', 'https://example.org',
])
def test_external_traffic_needs_separate_explicit_inspection(target):
    with pytest.raises(ValueError):
        inspection_origin(target, False)
    assert inspection_origin(target, True) == target
    assert external_request(target) and external_request(target.replace('https:', 'wss:'))
    route = Mock()
    route.request.url = target
    continue_local(route)
    route.abort.assert_called_once()
    route.continue_.assert_not_called()


@pytest.mark.parametrize('target', [
    'http://external.example', 'https://user:password@host', 'https://@host', 'file:///path',
    'https://example.org/page', 'https://example.org?key=private', 'https://example.org#secret',
    'https://host:99999', 'ws://localhost', 'https://example.org\\@localhost',
])
def test_invalid_inspection_origin_even_with_opt_in(target):
    with pytest.raises(ValueError):
        inspection_origin(target, True)


def test_synthetic_context_blocks_remote_requests_and_sockets():
    browser = Mock()
    context = local_context_sync(browser)
    browser.new_context.assert_called_once_with(service_workers='block')
    for hook in (context.route, context.route_web_socket):
        predicate, _ = hook.call_args.args
        assert predicate('https://external.example/')
        assert not predicate('http://127.0.0.1:5000/')
