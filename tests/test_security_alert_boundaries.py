"""Offline regressions for account, file, network and diagnostic boundaries."""
from unittest.mock import Mock, patch

import httpx
import pytest
from fastapi import HTTPException

from api.storage_paths import owned_video_path, storage_path


@pytest.mark.parametrize("name", ["", ".", "..", "../outside", "a/b", r"a\b", "A:test", "file.", "malformed\0"])
def test_storage_names_never_alias_another_file(tmp_path, name):
    with pytest.raises(HTTPException) as error:
        storage_path(tmp_path, name)
    assert error.value.status_code == 404


def test_images_and_uploads_reject_links_at_each_level(tmp_path, monkeypatch):
    from api import media, upload_chunks
    from api.routers import podcasts, video_notes
    monkeypatch.setattr(media, "DATA_DIR", tmp_path)
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "sample.jpg").write_bytes(b"fixture")
    (tmp_path / "screenshots").symlink_to(target, target_is_directory=True)
    with pytest.raises(HTTPException):
        media.media_file("screenshots", "sample.jpg")
    session = "0123456789abcdef"
    (tmp_path / session).symlink_to(target, target_is_directory=True)
    monkeypatch.setattr(podcasts, "LOCAL_AUDIO_CHUNK_DIR", tmp_path)
    monkeypatch.setattr(video_notes, "CHUNK_UPLOAD_DIR", tmp_path)
    for resolve in (podcasts._audio_upload_session_dir, video_notes._upload_session_dir):
        with pytest.raises(HTTPException):
            resolve(session)
    (tmp_path / "000000.part").symlink_to(target / "sample.jpg")
    with pytest.raises(HTTPException):
        upload_chunks.validated_upload_parts(tmp_path, 1, 7)


def test_video_owner_can_only_open_own_files_or_confirmed_flat_legacy_files(tmp_path, monkeypatch):
    from api import local_media
    monkeypatch.setattr(local_media, "DATA_DIR", tmp_path)
    owned = local_media.get_local_video_dir("owner")
    other = local_media.get_local_video_dir("other")
    video, private, legacy = owned / "测试 video.mp4", other / "video.mp4", owned.parent / "legacy.mp4"
    for file in (video, private, legacy):
        file.write_bytes(b"fixture")
    (owned / "alias.mp4").symlink_to(private)
    assert owned_video_path(str(video), "owner") == video
    assert owned_video_path(str(legacy), "owner", legacy_root=owned.parent) == legacy
    with pytest.raises(HTTPException):
        owned_video_path(str(legacy), "owner")
    for path in (private, owned / "alias.mp4", owned / ".." / "other" / private.name):
        with pytest.raises(HTTPException):
            owned_video_path(str(path), "owner", legacy_root=owned.parent)


def test_local_notes_must_remain_under_their_own_directory(tmp_path, monkeypatch):
    from api import db, save_outbox
    monkeypatch.setattr(db, "DATA_DIR", tmp_path)
    monkeypatch.setattr(save_outbox, "ROOT", tmp_path / "pending")
    local = db.DatabaseInterface()
    marker = tmp_path / "marker.json"
    marker.write_text("fixture")
    for operation in (local.delete_summary, local.delete_transcript, local.has_summary):
        with pytest.raises(HTTPException):
            operation("../marker")
    with pytest.raises(HTTPException):
        save_outbox.pending("owner", "../marker")
    assert marker.read_text() == "fixture"


@pytest.mark.asyncio
async def test_artwork_rechecks_every_redirect_and_blocks_mixed_addresses(monkeypatch, respx_mock):
    from api import covers
    import public_content_fetch
    answers = Mock(side_effect=[
        [(None, None, None, None, ("93.184.216.34", 443))],
        [(None, None, None, None, ("93.184.216.34", 443)), (None, None, None, None, ("127.0.0.1", 443))],
    ])
    monkeypatch.setattr(public_content_fetch.socket, "getaddrinfo", answers)
    respx_mock.get("https://93.184.216.34/image").mock(
        return_value=httpx.Response(302, headers={"Location": "https://i.ytimg.com/next"}))
    with pytest.raises(public_content_fetch.SocialSourceError):
        await covers._origin("https://image.xyzcdn.net/image")
    assert [call.args[0] for call in answers.call_args_list] == ["image.xyzcdn.net", "i.ytimg.com"]
    assert len(respx_mock.calls) == 1


def test_share_links_use_the_hostname_and_path():
    from xyz_client import XyzClient
    client = XyzClient.__new__(XyzClient)
    for kind in ("episode", "podcast"):
        extract = getattr(client, f"extract_{kind}_id")
        path = f"/{kind}/abcdefghijkl"
        assert extract("https://www.xiaoyuzhoufm.com" + path) == "abcdefghijkl"
        assert extract("xiaoyuzhoufm.com" + path) == "abcdefghijkl"
        assert extract("https://xiaoyuzhoufm.com.invalid" + path) is None
        assert extract("https://xiaoyuzhoufm.com/?q=" + path) is None


@pytest.mark.parametrize("body", ["", "invalid", "0" * 35 + ":0\n"])
def test_password_check_fails_closed_on_inconclusive_ranges(body):
    from api.passwords import validate_new_password
    with patch("api.passwords.httpx.get", return_value=Mock(text=body)):
        with pytest.raises(HTTPException) as error:
            validate_new_password("synthetic-range-fixture")
    assert error.value.status_code == 503


def test_password_check_treats_hex_input_as_plain_text():
    from api.passwords import validate_new_password
    with patch("api.passwords.httpx.get", return_value=Mock(text="0" * 35 + ":4\n")) as get:
        validate_new_password("a" * 40)
    assert not get.call_args.args[0].endswith("/AAAAA")


def test_diagnostic_does_not_expose_local_errors():
    from api.routers.video_notes import sys_health
    with patch("video_downloader.run_media_process", side_effect=OSError("private diagnostic")):
        status = sys_health()
    assert status["ffmpeg"]["available"] is False
    assert "private diagnostic" not in str(status)
