from unittest.mock import Mock
from api.supabase_db import SupabaseDatabase


def test_joined_points_keep_saved_order_after_row_updates():
    db = SupabaseDatabase.__new__(SupabaseDatabase)
    db.client = Mock()
    query = db.client.table.return_value.select.return_value
    query.eq.return_value = query
    points = [dict(id=i, topic='Topic', summary=f'Point {i}', original_quote=f'Quote {i}', timestamp='') for i in (30, 10, 20)]
    query.execute.return_value.data = [dict(id=1, user_id='owner', episode_id='episode', title='Title', overview='Overview', topics=['Topic'], takeaways=[], summary_key_points=points)]
    result = db.get_summary('owner', 'episode')
    assert [p['summary'] for p in result.key_points] == ['Point 10', 'Point 20', 'Point 30']
    assert [p['original_quote'] for p in result.key_points] == ['Quote 10', 'Quote 20', 'Quote 30']
    assert all('id' not in p for p in result.key_points)
    assert [p['id'] for p in points] == [30, 10, 20]
    assert ('user_id', 'owner') in [call.args for call in query.eq.call_args_list]


def test_transcript_reads_preserve_the_same_second_and_source_revision():
    from source_coverage import video_source_text
    from transcript_reading import source_lines

    # A six-significant-digit JSON representation of this REAL is 2225.0.
    # Stored and fresh transcripts must both render [37:04], even on retry.
    start = 2224.995849609375
    text = 'A statement near the second boundary.'
    original = video_source_text(text, [dict(start=start, end=2227, text=text)])
    assert original.startswith('[37:04]')
    db = SupabaseDatabase.__new__(SupabaseDatabase)
    db.client = Mock()
    transcripts, segments = Mock(), Mock()
    db.client.table.side_effect = {'transcripts':transcripts, 'transcript_segments':segments}.__getitem__
    query = transcripts.select.return_value
    query.eq.return_value = query.order.return_value = query.limit.return_value = query
    query.execute.return_value.data = [dict(id=1,user_id='owner',episode_id='episode',
                                             language='en',duration=2227,text=text)]

    def select(columns):
        query = Mock()
        query.eq.return_value = query.order.return_value = query.range.return_value = query
        rendered = start if 'start_time::float8' in columns else float(format(start, '.6g'))
        query.execute.return_value.data = [dict(start_time=rendered, end_time=2227, text=text)]
        return query

    segments.select.side_effect = select
    for saved in (db.get_transcript('owner','episode'),db.find_shared_transcript('episode')):
        restored = video_source_text(saved.text, saved.segments)
        assert source_lines(restored)[0] == source_lines(original)[0]
