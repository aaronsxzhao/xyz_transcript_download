import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest

import video_downloader as downloads


SOURCE = "https://www.youtube.com/watch?v=fixture0001"
CAPTION = """WEBVTT

NOTE An ignored note

cue-one
00:00.000 --> 00:02.000 align:start
<c.green>Original &amp; caption</c>

00:02.000 --> 00:05.250
Second cue
"""


@pytest.mark.parametrize("caption,expected", [
    (CAPTION, [(0, 2, "Original & caption"), (2, 5.25, "Second cue")]),
    ("WEBVTT\n\n00:05.000 --> 00:03.000\nbad\n", None),
    ("", None),
])
def test_webvtt_rejects_broken_timing_and_reads_settings_entities_and_ids(tmp_path, caption, expected):
    path = tmp_path / "sample.vtt"
    path.write_text(caption, encoding="utf-8")
    segments = downloads._parse_vtt(path)
    actual = [(part["start"], part["end"], part["text"]) for part in segments] if segments else None
    assert actual == expected


def test_original_track_selection_rejects_translations_and_ambiguity():
    track = {"ext": "vtt", "url": "https://captions.example.test/media?lang=en"}
    translated = {"ext": "vtt", "url": track["url"] + "&tlang=zh"}
    assert downloads._original_youtube_caption({
        "language": "zh",
        "automatic_captions": {"zh": [translated]},
    }) == (None, [])
    assert downloads._original_youtube_caption({
        "automatic_captions": {"en-orig": [track], "fr-orig": [track]},
    }) == (None, [])
    assert downloads._original_youtube_caption({
        "formats": [{"language": "en", "language_preference": 10}],
        "subtitles": {"en": [track]},
    }) == ("en", [track])


def test_metadata_caption_and_optional_media_share_one_real_ytdlp_extraction(monkeypatch, tmp_path):
    requests = []
    calls = []
    media = b"\0\0\0\x18ftypmp42" + b"fixture" * 192

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = urlsplit(self.path).path
            requests.append(path)
            body = {"/original": CAPTION.encode(), "/video": media}.get(path)
            self.send_response(200 if body else 404)
            self.send_header("Content-Type", "text/vtt" if path == "/original" else "video/mp4")
            self.send_header("Content-Length", str(len(body or b"")))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f"http://127.0.0.1:{server.server_port}"
    real_ytdlp = downloads.yt_dlp.YoutubeDL

    class FixtureExtractor(real_ytdlp):
        def extract_info(self, url, *, process=True, download=True):
            calls.append(url)
            assert process is False and download is False
            return {
                "id": "fixture0001", "title": "Fixture", "duration": 5.25, "webpage_url": url,
                "formats": [{"format_id": "18", "url": origin + "/video", "ext": "mp4",
                             "vcodec": "avc1", "acodec": "mp4a", "height": 360}],
                "automatic_captions": {
                    "en-orig": [{"url": origin + "/original?lang=en", "ext": "vtt"}],
                    "zh": [{"url": origin + "/translated?lang=en&tlang=zh", "ext": "vtt"}],
                },
            }

    monkeypatch.setattr(downloads.yt_dlp, "YoutubeDL", FixtureExtractor)
    monkeypatch.setattr(downloads, "VIDEO_DIR", tmp_path)
    monkeypatch.setattr(downloads.shutil, "which", lambda _: None)
    # A previous task-id-only artifact cannot satisfy the new media request.
    (tmp_path / "task.mp4").write_bytes(b"old fixture")
    importer = downloads.YoutubeDownloader()
    importer.use_saved_cookies = False
    try:
        assert importer.get_metadata(SOURCE).title == "Fixture"
        assert [cue["text"] for cue in importer.get_subtitles(SOURCE, "task")] == [
            "Original & caption", "Second cue",
        ]
        assert importer.fork_for_video().download_video(SOURCE, "task").read_bytes() == media
        assert calls == [SOURCE]
        assert requests == ["/original", "/video"]
        assert importer.download_video(SOURCE, "task").read_bytes() == media
        assert requests == ["/original", "/video"]

        # Different owner or quality cannot recover the previous variant.
        importer.media_owner = "other-test-owner"
        assert importer.download_video(SOURCE, "task").read_bytes() == media
        assert importer.download_video(SOURCE, "task", video_quality="360").read_bytes() == media
        assert requests.count("/video") == 3
        assert len(list(tmp_path.glob("task.*.mp4"))) == 3
        assert not list(tmp_path.glob(".task.media-*"))
    finally:
        server.shutdown()
        server.server_close()


def test_truncated_original_caption_defers_to_transcription():
    assert not downloads.YoutubeDownloader._caption_covers_source(
        [{"start": 0.0, "end": 90.0, "text": "Only the opening is available."}], 3600,
    )
