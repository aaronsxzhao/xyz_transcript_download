"""Optional generated tests using Hypothesis in the test environment.

Run with python scripts/stress_processing_invariants.py. The regular test suite
also checks deterministic boundary values and every 208-item interruption.
"""

from hypothesis import given, strategies as st, settings
from itertools import chain
from pathlib import Path
import sys, gzip, random, tempfile
from collections import Counter
from datetime import datetime, timezone, timedelta

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from source_coverage import split_source, source_units
from transcript_reading import source_lines, source_work_batches
from coverage_ledger import coverage_acceptable
from api.worker import _may_recover_video
from api.frontend import public_document
from api.upload_chunks import (
    expected_chunk_size,
    publish_upload_part,
    validated_upload_parts,
    assemble_upload_parts,
)

runs = Counter()
base = settings(max_examples=600, database=None, derandomize=True, deadline=2000)


@base
@given(st.text(max_size=1600), st.integers(1, 1000), st.booleans())
def partition(s, limit, compact):
    s += '尾'
    chunks = split_source(s, limit)
    assert all(0 < len(c) <= limit for c in chunks) and ''.join(chunks) == s
    assert ''.join(source_units(s).values()) == s
    _, lines = source_lines(s, compact=compact)
    assert list(chain.from_iterable(source_work_batches(lines, limit))) == lines
    runs['unicode'] += 1


@base
@given(
    st.integers(0, 5000),
    st.integers(0, 500),
    st.sampled_from(['partial', 'missing', 'contradicted', 'unverified', 'context_only', 'unknown']),
)
def coverage(good, other, state):
    rows = [dict(id=str(i), status='covered' if i < good else state) for i in range(good + other)]
    if state == 'context_only':
        expected = good > 0
    elif state in ['partial', 'missing']:
        expected = good > 0 and good >= 9 * other
    else:
        expected = good > 0 and not other
    assert coverage_acceptable(dict(items=rows)) == expected
    runs['quality'] += 1


@base
@given(st.text(max_size=3000), st.booleans())
def public(s, compressed):
    body, etag = public_document(s, compressed)
    assert (gzip.decompress(body) if compressed else body).decode() == s
    assert public_document(s, not compressed)[1] != etag
    runs['public'] += 1


@base
@given(
    st.datetimes(min_value=datetime(2001, 1, 1), max_value=datetime(2050, 1, 1)),
    st.integers(-50, 50),
    st.integers(-12, 12),
    st.sampled_from(['pending', 'cancelling', 'processing']),
    st.sampled_from(['queued', 'running', 'completed', 'cancelled', 'failed']),
)
def retriable(now, delta, hour, task, state):
    timestamp = now.replace(tzinfo=timezone.utc)
    newer = (timestamp + timedelta(microseconds=delta)).astimezone(timezone(timedelta(hours=hour)))
    data = dict(status=task, updated_at=newer.isoformat())
    record = dict(state=state, updated_at=timestamp.isoformat())
    assert _may_recover_video(data, record) == (
        delta > 0 and task == 'pending' and state not in ('queued', 'running')
    )
    runs['retry'] += 1


@settings(max_examples=110, database=None, deadline=2500, derandomize=True)
@given(st.binary(min_size=1, max_size=380), st.integers(6, 50), st.integers(0, 10000))
def upload(content, chunk, seed):
    with tempfile.TemporaryDirectory() as d:
        path = Path(d)
        n = (len(content) + chunk - 1) // chunk
        meta = {'size': len(content), 'total_chunks': n, 'chunk_size': chunk}
        order = list(range(n)) * 2
        random.Random(seed).shuffle(order)
        for index in order:
            data = content[chunk * index : chunk * (index + 1)]
            tmp = path / 'new'
            tmp.write_bytes(data)
            assert expected_chunk_size(meta, index) == len(data)
            meta = publish_upload_part(tmp, path / f'{index:06d}.part', index, len(data), meta)
            assert meta['received_bytes'] <= len(content)
        parts = validated_upload_parts(path, n, len(content))
        assert assemble_upload_parts(parts, path / 'target', len(content), 7) == len(content)
        assert (path / 'target').read_bytes() == content
    runs['upload'] += 1


if __name__ == '__main__':
    for check in (partition, coverage, public, retriable, upload):
        check()
    print(dict(runs))
