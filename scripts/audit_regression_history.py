"""Locate prior fixes and their tests without calling external services.

Run at repository root with --unlinked to print commit IDs for manual follow-up.
A keyword or test-file change is not proof of a bug or a regression assertion.
"""
import argparse
import json
from pathlib import Path
import re
import subprocess


def inventory(revision, unlinked=False):
    properties = set()
    for path in ('tests/test_release_properties.py', 'web/tests/launch-properties.test.ts'):
        properties.update(re.findall(r'#(\d+)\b', Path(path).read_text()))
    command = ['git', 'log', '--first-parent', '--diff-merges=first-parent', '--name-only',
               '--format=%x1e%H%x1f%B%x1f', revision]
    records = subprocess.check_output(command, text=True).split('\x1e')[1:]
    found, related, changed = [], [], []
    for record in records:
        sha, message, paths = record.split('\x1f', 2)
        pr = re.search(r'(?:\(#|Merge pull request #)(\d+)\b', message.splitlines()[0])
        linked = pr is not None and pr[1] in properties
        if linked:
            related.append(pr[1])
        if re.search(r'fix|bug|regression|restore|incorrect', message, re.I):
            found.append((sha, linked))
            if re.search(r'^(tests/|web/tests/|scripts/check_|scripts/validate_)', paths, re.M):
                changed.append(sha)
    unmatched = [sha for sha, linked in found if not linked]
    result = dict(first_parent=len(records), keyword_matches=len(found),
                  keyword_matches_touching_tests_or_probes=len(changed),
                  related_pull_requests=sorted(map(int, related)),
                  keyword_matches_without_explicit_link=len(unmatched))
    if unlinked:
        result['unlinked'] = unmatched
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('revision', nargs='?', default='HEAD')
    parser.add_argument('--unlinked', action='store_true')
    args = parser.parse_args()
    print(json.dumps(inventory(args.revision, args.unlinked)))
