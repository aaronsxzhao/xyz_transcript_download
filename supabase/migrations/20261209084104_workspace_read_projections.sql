-- Account-owned read projections for the workspace. Keep raw task and episode
-- rows inside PostgreSQL and reuse Library's saved-note visibility rules.
CREATE FUNCTION public.library_source_page(
    owner_id uuid, source_kind text, after_source text, page_size integer
) RETURNS TABLE(source text)
LANGUAGE sql STABLE SECURITY INVOKER SET search_path = '' AS $$
    SELECT DISTINCT item.source
    FROM public.library_items item
    WHERE item.user_id = owner_id AND item.status = 'completed'
      AND item.source > after_source
      AND CASE source_kind
          WHEN '' THEN true
          WHEN 'article' THEN item.content_type = 'article'
          WHEN 'video' THEN item.kind = 'video' AND item.content_type <> 'article'
          WHEN 'podcast' THEN item.kind = 'podcast'
          ELSE false
      END
    ORDER BY item.source
    LIMIT least(61, greatest(1, page_size));
$$;

CREATE FUNCTION public.workspace_podcast_catalog(owner_id uuid)
RETURNS jsonb LANGUAGE sql STABLE SECURITY INVOKER SET search_path = '' AS $$
    WITH episode_counts AS (
        SELECT e.pid, count(*) AS episode_count, count(s.id) AS summarized_count
        FROM public.episodes e
        LEFT JOIN public.summaries s ON s.user_id = e.user_id AND s.episode_id = e.eid
        WHERE e.user_id = owner_id
        GROUP BY e.pid
    )
    SELECT coalesce(jsonb_agg(jsonb_build_object(
        'pid', p.pid, 'title', p.title, 'author', coalesce(p.author, ''),
        'description', coalesce(p.description, ''), 'cover_url', coalesce(p.cover_url, ''),
        'platform', coalesce(nullif(p.platform, ''), 'xiaoyuzhou'),
        'feed_url', coalesce(p.feed_url, ''),
        'episode_count', coalesce(c.episode_count, 0),
        'summarized_count', coalesce(c.summarized_count, 0)
    ) ORDER BY p.id), '[]'::jsonb)
    FROM public.podcasts p
    LEFT JOIN episode_counts c ON c.pid = p.pid
    WHERE p.user_id = owner_id;
$$;

CREATE FUNCTION public.workspace_video_channels(owner_id uuid)
RETURNS jsonb LANGUAGE sql STABLE SECURITY INVOKER SET search_path = '' AS $$
    WITH groups AS (
        SELECT coalesce(nullif(channel, ''), '__unknown__') AS channel,
               coalesce(platform, '') AS platform,
               count(*) AS total, count(*) FILTER (WHERE status = 'success') AS done,
               max(updated_at) AS last_updated, min(id) AS first_task,
               min(id) FILTER (WHERE coalesce(channel_url, '') <> '') AS url_task,
               min(id) FILTER (WHERE coalesce(channel_avatar, '') <> '') AS avatar_task,
               min(id) FILTER (WHERE coalesce(thumbnail, '') <> '') AS thumbnail_task
        FROM public.video_tasks
        WHERE user_id = owner_id
        GROUP BY coalesce(nullif(channel, ''), '__unknown__'), coalesce(platform, '')
    )
    SELECT coalesce(jsonb_agg(jsonb_build_object(
        'channel', g.channel, 'platform', g.platform,
        'total', g.total, 'done', g.done,
        'last_updated', coalesce(to_jsonb(g.last_updated), '""'::jsonb),
        'channel_url', CASE WHEN g.channel = '__unknown__' THEN '' ELSE coalesce(url.channel_url, '') END,
        'channel_avatar', CASE WHEN g.channel = '__unknown__' THEN '' ELSE coalesce(avatar.channel_avatar, '') END,
        'thumbnail', coalesce(thumb.thumbnail, '')
    ) ORDER BY g.last_updated DESC NULLS LAST, g.first_task), '[]'::jsonb)
    FROM groups g
    LEFT JOIN public.video_tasks url ON url.id = g.url_task AND url.user_id = owner_id
    LEFT JOIN public.video_tasks avatar ON avatar.id = g.avatar_task AND avatar.user_id = owner_id
    LEFT JOIN public.video_tasks thumb ON thumb.id = g.thumbnail_task AND thumb.user_id = owner_id;
$$;

CREATE FUNCTION public.workspace_dashboard_stats(owner_id uuid)
RETURNS jsonb LANGUAGE sql STABLE SECURITY INVOKER SET search_path = '' AS $$
    SELECT jsonb_build_object(
        'total_podcasts', (SELECT count(*) FROM public.podcasts WHERE user_id = owner_id),
        'total_episodes', (SELECT count(*) FROM public.episodes WHERE user_id = owner_id),
        'total_transcripts', (SELECT count(*) FROM public.transcripts WHERE user_id = owner_id),
        'total_summaries', (SELECT count(*) FROM public.summaries WHERE user_id = owner_id),
        'processing_queue', 0,
        'total_videos', count(*),
        'completed_videos', count(*) FILTER (WHERE status = 'success'),
        'total_video_channels', count(DISTINCT (platform, channel)) FILTER (WHERE channel <> '')
    )
    FROM public.video_tasks
    WHERE user_id = owner_id;
$$;

REVOKE ALL ON FUNCTION public.library_source_page(uuid,text,text,integer),
    public.workspace_podcast_catalog(uuid), public.workspace_video_channels(uuid),
    public.workspace_dashboard_stats(uuid) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.library_source_page(uuid,text,text,integer),
    public.workspace_podcast_catalog(uuid), public.workspace_video_channels(uuid),
    public.workspace_dashboard_stats(uuid) TO service_role;

NOTIFY pgrst, 'reload schema';
