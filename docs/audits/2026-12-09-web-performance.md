# Web performance review · 2026-12-09

Baseline main commit: `5c2579fcf72345cf7666ee6794347d1a10bef950`. There were no open PRs at the start of the review. The comparison used production builds, loopback browser fixtures and synthetic PostgreSQL data. The benchmark measures browser journeys and backend read work. This change covers workspace read endpoints and display. Video and podcast summary generation and acceptance are outside the change.

## Measured changes

| Journey or operation | Baseline | Candidate | Conditions |
| --- | ---: | ---: | --- |
| Cold video reader to painted summary | 2,974 ms | 373 ms | Median of 3 alternating runs, Chromium, 390×844, Editorial light, 4× CPU slowdown, optional typography held 2.4 s |
| Cold podcast reader to painted overview | 2,970 ms | 354 ms | Same fixture conditions and sample size |
| Complete Library source menu | 162 reads | 5 reads | Local PostgreSQL with 8,806 video tasks and 164 eligible source names |
| Video channel list database payload | 3,731,864 bytes over 9 reads | 69,349 bytes in 1 read | Uncompressed JSON from the same PostgreSQL fixture |
| Dashboard totals database traffic | 15 reads | 1 read | Four podcast-domain counts, two video counts and nine channel pages in the baseline fixture |
| Podcast catalog counts | Up to 1,000 episode rows were counted | All 1,123 episodes and 66 summaries counted | PostgreSQL fixture with a second account using the same podcast ID |
| Video task snapshot merge | 0.375 ms at 210 rows, 4.034 ms at 1,000 rows | 0.212 ms and 1.006 ms | Median of 7 alternating batches of 75 merges in Node, excluding browser paint |

The reader has semantic base styles while typography downloads. The optional stylesheet is activated after downloading, once per document. The source menu now applies its page limit after deduplication. Podcast and channel metadata are aggregated inside PostgreSQL. The API uses the original reads if the new functions are missing from the PostgREST schema cache. Database permission and query errors still surface. Dashboard task rows use IDs to match updates and retain the existing progress ordering.

## Verification

- Built both revisions with the locked dependencies. Initial candidate gzip was 202,460 bytes versus 202,407 bytes and met the existing 197.75 KiB budget.
- Ran 567 frontend tests. Ran 2,005 Python tests under the default workspace permissions. The remaining seven used local HTTP listeners, so their endpoints and inputs were verified before running those same seven as an approved loopback-only group. All seven passed.
- Ran the production page matrix in Chromium and WebKit. Each engine completed 108 page checks across Classic and Editorial, light and dark, at 390, 820 and 1,440 px. The matrix asserts horizontal bounds and JavaScript errors.
- Ran the delayed reader typography regression in both engines. Both reader routes painted before the held stylesheet response and loaded the stylesheet once the fixture released it. Late startup program recovery, task progress ordering and global feedback checks passed.
- Inspected the 390 px Editorial-light video and podcast screenshots after styling settled. Baseline and candidate screenshots were byte-identical for each route.
- Applied the additive migration to a local PostgreSQL instance. Verified account separation, saved-note visibility, distinct cursor pages, complete podcast counts, virtual unassigned channel grouping and execute permissions for anon, authenticated and service roles.
- Additional slow-network checks passed for cached revisits, transcript loading on demand, prefetch, expired sessions and revoked sessions. Observed warm Chromium revisits were 24–39 ms with reads delayed by 8 s.
- Field speed, physical devices, production database migration and deployment remain outside this verification.

## Reproduce

```sh
npm --prefix web ci
npm --prefix web test
npm --prefix web run build
python -m pytest -q tests
python scripts/check_document_startup.py --baseline-dist /path/to/baseline/web/dist --webkit
python scripts/check_ui_page_matrix.py
python scripts/check_ui_page_matrix.py --webkit
python scripts/check_processing_progress.py
python scripts/check_global_feedback.py
```

Use the secure launch procedure in [cloud browser inspection](../cloud-browser-inspection.md) when the execution environment restricts browser launch. The regression fixtures are local. To verify the new database path, apply the migration before measuring the candidate or check which path the API used. The API remains compatible with the pre-migration schema.
