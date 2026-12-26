from io import BytesIO
from unittest.mock import Mock
import pytest
from PIL import Image
from api import media


def image_bytes():
    stream=BytesIO();Image.new('RGB',(2400,1600),'blue').save(stream,format='JPEG');return stream.getvalue()


@pytest.mark.asyncio
async def test_existing_cloud_preview_never_downloads_original(tmp_path,monkeypatch):
    monkeypatch.setattr(media,'DATA_DIR',tmp_path)
    storage=Mock();storage.download.return_value=b'prepared-preview'
    assert await media.load_preview('screenshots','task_1.jpg',storage)==b'prepared-preview'
    storage.download.assert_called_once_with('previews/task_1.jpg.webp')
    storage.upload.assert_not_called()
    assert await media.load_preview('screenshots','task_1.jpg',storage)==b'prepared-preview'
    assert storage.download.call_count==1


@pytest.mark.asyncio
async def test_missing_preview_is_generated_once_and_original_unchanged(tmp_path,monkeypatch):
    monkeypatch.setattr(media,'DATA_DIR',tmp_path)
    original=image_bytes();storage=Mock()
    class Missing(Exception):code='NoSuchKey'
    storage.download.side_effect=lambda name:original if name=='task.jpg' else (_ for _ in ()).throw(Missing())
    result=await media.load_preview('screenshots','task.jpg',storage)
    assert Image.open(BytesIO(result)).size==(1000,667)
    assert await media.load_preview('screenshots','task.jpg',storage)==result
    assert storage.upload.call_count==1
    assert storage.upload.call_args.args[:2]==('previews/task.jpg.webp',result)
    assert storage.download.call_count==2


@pytest.mark.asyncio
async def test_preview_outage_does_not_trigger_original_download(tmp_path,monkeypatch):
    monkeypatch.setattr(media,'DATA_DIR',tmp_path)
    storage=Mock();storage.download.side_effect=TimeoutError()
    with pytest.raises(TimeoutError):await media.load_preview('screenshots','task.jpg',storage)
    storage.download.assert_called_once()


@pytest.mark.asyncio
async def test_backfill_skips_existing_previews_and_creates_only_missing(tmp_path,monkeypatch):
    import asyncio
    monkeypatch.setattr(media,'DATA_DIR',tmp_path)
    monkeypatch.setattr(media,'USE_SUPABASE',True)
    storage=Mock();client=Mock();client.storage.from_.return_value=storage
    storage.list.side_effect=[[{'name':'existing.jpg'},{'name':'corrupt.jpg'},{'name':'old.jpg'}],[],[]]
    class Missing(Exception):code='NoSuchKey'
    storage.info.side_effect=[{},Missing(),Missing()]
    storage.download.side_effect=[b'not an image',image_bytes()]
    monkeypatch.setattr('api.supabase_client.get_supabase_admin_client',lambda:client)
    async def stop_after_sweep(seconds):
        if seconds >= 1:
            assert seconds == 86400
            raise asyncio.CancelledError()
    monkeypatch.setattr(media.asyncio,'sleep',stop_after_sweep)
    with pytest.raises(asyncio.CancelledError):await media.backfill_previews()
    assert storage.download.call_count==2
    storage.download.assert_called_with('old.jpg')
    assert storage.upload.call_count==1
    assert storage.upload.call_args.args[0]=='previews/old.jpg.webp'


@pytest.mark.asyncio
async def test_paged_preview_sweep_uses_bucket_local_inventory(monkeypatch):
    import asyncio
    monkeypatch.setattr(media, 'USE_SUPABASE', True)
    gallery = Mock()
    covers = Mock()
    client = Mock()
    client.storage.from_.side_effect = {'screenshots': gallery, 'thumbnails': covers}.get
    monkeypatch.setattr('api.supabase_client.get_supabase_admin_client', lambda: client)

    def listing(count, prefix, options):
        offset = options['offset']
        suffix = '.jpg.webp' if prefix == 'previews' else '.jpg'
        return [{'name': f'task_{i}{suffix}', 'id': str(i)}
                for i in range(offset, min(count, offset + options['limit']))]

    gallery.list.side_effect = lambda path, options: listing(1901, path, options)
    covers.list.side_effect = lambda path, options: listing(1 if path else 2, path, options)
    # The second preview appeared after the listing. Confirm before any download.
    covers.info.return_value = {'id': 'new'}

    async def stop_after_sweep(seconds):
        if seconds >= 1:
            assert seconds == 86400
            raise asyncio.CancelledError()

    monkeypatch.setattr(media.asyncio, 'sleep', stop_after_sweep)
    with pytest.raises(asyncio.CancelledError):
        await media.backfill_previews()
    assert gallery.list.call_count == 40 and covers.list.call_count == 2
    gallery.info.assert_not_called()
    covers.info.assert_called_once_with('previews/task_1.jpg.webp')
    for bucket in (gallery, covers):
        bucket.download.assert_not_called()
        bucket.upload.assert_not_called()


@pytest.mark.asyncio
async def test_preview_listing_outage_pauses_without_transfers(monkeypatch):
    import asyncio
    monkeypatch.setattr(media, 'USE_SUPABASE', True)
    bucket = Mock()
    client = Mock()
    client.storage.from_.return_value = bucket
    bucket.list.side_effect = [[{'name': 'task.jpg'}], TimeoutError()]
    monkeypatch.setattr('api.supabase_client.get_supabase_admin_client', lambda: client)

    async def stop_after_sweep(seconds):
        assert seconds == 3600
        raise asyncio.CancelledError()

    monkeypatch.setattr(media.asyncio, 'sleep', stop_after_sweep)
    with pytest.raises(asyncio.CancelledError):
        await media.backfill_previews()
    bucket.info.assert_not_called()
    bucket.download.assert_not_called()
    bucket.upload.assert_not_called()
