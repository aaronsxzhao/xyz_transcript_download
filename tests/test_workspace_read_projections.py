from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from postgrest.exceptions import APIError

from api.auth import User
from api.main import get_stats
from api.routers import podcasts
from api.supabase_db import SupabaseDatabase
from api.workspace_reads import read_projection


def projection_client(data):
    rpc = Mock(return_value=SimpleNamespace(execute=lambda: SimpleNamespace(data=data)))
    return SimpleNamespace(rpc=rpc)


def test_dashboard_uses_one_account_scoped_projection(monkeypatch):
    totals = {"total_episodes": 1123, "total_videos": 4500, "total_video_channels": 86}
    client = projection_client(totals)
    database = SimpleNamespace(use_supabase=True, db=SimpleNamespace(client=client))
    monkeypatch.setattr("api.db.get_db", lambda owner: database)
    assert get_stats(User("owner", "")) == totals
    client.rpc.assert_called_once_with("workspace_dashboard_stats", {"owner_id": "owner"})


@pytest.mark.asyncio
async def test_podcast_listing_keeps_counts_above_the_rest_row_limit(monkeypatch):
    client = projection_client([
        {"pid": "series", "title": "Series", "episode_count": 1123, "summarized_count": 1044},
    ])
    database = SimpleNamespace(use_supabase=True, db=SimpleNamespace(client=client))
    monkeypatch.setattr(podcasts, "get_db", lambda owner: database)
    rows = await podcasts.list_podcasts(include_content=0, user=User("owner", ""))
    assert [(row.episode_count, row.summarized_count) for row in rows] == [(1123, 1044)]
    client.rpc.assert_called_once_with("workspace_podcast_catalog", {"owner_id": "owner"})


def test_channel_listing_does_not_page_over_task_metadata():
    rows = [{"channel": "Channel", "platform": "youtube", "total": 2500, "done": 2400}]
    database = object.__new__(SupabaseDatabase)
    database.client = projection_client(rows)
    assert database.list_video_channels_with_stats("owner") == rows
    database.client.rpc.assert_called_once_with("workspace_video_channels", {"owner_id": "owner"})


@pytest.mark.parametrize("code", ["42501", "57014"])
def test_projection_fails_on_permission_or_query_errors(code):
    error = APIError({"code": code, "message": "Fixture database error"})
    client = SimpleNamespace(rpc=Mock(side_effect=error))
    with pytest.raises(APIError) as raised:
        read_projection(client, "workspace_dashboard_stats", {"owner_id": "owner"})
    assert raised.value is error
