from unittest.mock import Mock

import pytest

from platform_cookie_import import normalize_cookie_import


def test_browser_export_keeps_a_scoped_http_only_session():
    exported = (
        "\ufeff# Netscape HTTP Cookie File\r\n"
        "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t0\t__Secure-3PSID\tfixture\r\n"
        ".unrelated.example\tTRUE\t/\tTRUE\t0\tSID\tother\r\n"
        ".notyoutube.com\tTRUE\t/\tTRUE\t0\tSID\tother\r\n"
    )
    normalized, count = normalize_cookie_import("youtube", exported)
    assert count == 1
    assert "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t0\t__Secure-3PSID\tfixture\n" in normalized
    assert "other" not in normalized


@pytest.mark.asyncio
async def test_all_manual_imports_validate_before_overwriting_an_account(client, monkeypatch):
    manager = Mock()
    get_manager = Mock(return_value=manager)
    monkeypatch.setattr("cookie_manager.get_cookie_manager", get_manager)
    bad = ".youtube.com\tTRUE\t/\tTRUE\t1\tSID\tfixture-expired"
    responses = [
        await client.post("/api/cookies/save-simple", json={"platform": "youtube", "cookie_string": "PREF=fixture"}),
        await client.post("/api/cookies", json={"platform":"youtube", "cookie_data": bad}),
        await client.post("/api/cookies/upload-file", data={"platform": "youtube"},
                          files={"file": ("cookies.txt", bad.encode(), "text/plain")}),
    ]
    assert all(response.status_code == 400 for response in responses)
    assert "expired" in responses[1].json()["detail"]
    assert "fixture-expired" not in responses[1].text + responses[2].text
    manager.set_cookie.assert_not_called()

    valid = await client.post("/api/cookies/save-simple", json={
        "platform": "youtube", "cookie_string": "SID=fixture; PREF=value==",
    })
    assert valid.status_code == 200
    get_manager.assert_called_once_with("local")
    platform, text = manager.set_cookie.call_args.args
    assert platform == "youtube"
    assert text.startswith("# Netscape HTTP Cookie File\n")
    assert "\tPREF\tvalue==\n" in text
