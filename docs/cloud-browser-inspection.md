# Cloud browser inspection

Use local fixtures by default. The shell Playwright path is available even
without a browser plugin. Keep Chromium sandboxing, certificate verification,
the inherited proxy and CA trust. A host permission failure is an environment
blocker. Never weaken these controls to get a passing run.

## Preflight and permissions

Use Playwright 1.48 or later. Use a Playwright-managed browser or specify
a trusted binary via `--browser-path` or `XYZ_CHROMIUM_PATH`. On macOS the
checks can use installed Chrome. Inspect local policy and missing dependencies
if a launch fails. Obtain host permission through the supported channel
when needed.

The smoke script requires an explicit `--origin`. Remote inspection also requires
specific user authorization for that target and `--allow-remote` with a bare
HTTPS origin. Never supply credentials in URLs. A deployment request does not
authorize direct AIPAI website or API inspection. For local smoke checks point
`LOCAL_ORIGIN` to a controlled loopback test server.

## Anonymous inspection

From the repository root, use a new evidence directory per run:

```sh
python scripts/check_cloud_browser.py --origin "$LOCAL_ORIGIN" \
  --output appearance-checks/cloud-browser/RUN-ID/anonymous
```

This exercises actual DOM, a reversible checkbox click, navigation to a protected
route, reload, horizontal bounds and screenshots at 1440x900, 768x1024 and 390x844.
It is an anonymous login-page smoke test, not full product or theme acceptance.
Use the existing UI regression contract lanes for broader local synthetic tests.
No scheduler or automatic production job is installed by this change.

## Explicit authenticated inspection

Only use an authorized test account. Supply `BROWSER_TEST_EMAIL` and
`BROWSER_TEST_PASSWORD` through a secure execution environment or a private
interactive prompt; never put values in commands, source, reports or commits.
Environment variables are optional. With an interactive terminal, the script
prompts without echo for missing values. Previously authorized credentials can
be entered this way; missing environment bindings alone are not a blocker.
Unattended runs require an available confidential credential channel; never copy
credentials into the scheduled instruction text or saved evidence.
The browser process must have access to actual runtime values: an HTTP proxy
placeholder is not necessarily usable as a UI password.

```sh
python scripts/check_cloud_browser.py --origin "$LOCAL_ORIGIN" --authenticated \
  --output appearance-checks/cloud-browser/RUN-ID/authenticated
```

This performs the ordinary sign-in UI, checks the server-issued session and a
successful protected `/api/stats` response, then checks Library link navigation
and reload at the three sizes. No token is fabricated, exported or injected.
The only allowed POST is the explicit same-origin sign-in request; other write
requests are blocked and counted. Performance telemetry is locally suppressed.
Session refresh writes are also blocked: expiry is a coverage blocker, not an
excuse to bypass authentication. No storage state, HAR, raw DOM or trace is saved.
Authenticated screenshots may show test-account content: keep artifacts private,
inspect them before sharing, and never commit them without checking their contents.
The authenticated path must be exercised before claiming its coverage; adding it
to the script alone does not validate it.

## Evidence and actual visual review

Each run writes `results.json` with mode, session verification, browser version,
viewport assertions, screenshot names and failure category. Use a fresh RUN-ID
so prior images cannot be mistaken for current evidence. Files created by this
script use a private umask; the generated evidence directory is gitignored.
Record the git SHA and exact command alongside the report.

After capture, open every accepted PNG using `view_image` or another available
image-capable tool and inspect the actual contents. Record which images were inspected, the observations and any defects. The script always leaves `visual_inspection: NOT_REVIEWED`; do not
change it based solely on screenshot existence or automated assertions.

For a defect record the mode, SHA, viewport/theme, navigation and interaction
steps, assertion, screenshot and reproducibility. Reproduce in a fresh run before
changing application code. Raw Playwright exceptions are deliberately omitted
because they can contain credentials; the report supplies stage/category/type.
For launch errors use a separate credential-free preflight to obtain the exact
stderr. Classify socket/sandbox permissions, proxy denials and certificate trust
as environment issues. Do not label them application bugs.

Preserve the existing boundaries: production content read-only; synthetic or
controlled data for write tests; confirmed presentation fixes only within the
current authorization. No deployment follows automatically from a passing smoke
test. Physical-device, authenticated, local-fixture and remote-desktop coverage
remain separate claims.

## Reader refresh readiness

A successful document load can still time out waiting for `networkidle` while
background or media requests continue. Do not classify that timeout alone as
lost authentication or a broken reader. Record the failing operation separately
from the page's actual state.

For an authenticated reader refresh, use `domcontentloaded` and independently
require the expected protected note response to return HTTP 200, the Summary tab
to remain selected, a visible formatted article with nonempty content, and the
same note title. Inspect a post-refresh screenshot. This replaces a generic
network-idle signal with explicit acceptance assertions; it does not waive a
failed content/API assertion. Missing images still remain separate defects.

On 2026-11-07 this closed the reported reader-refresh timeout for the tested
ordinary note. Both saved test-account notes had empty channel metadata; the
channel aggregation excluded them while Library retained them. Treat that
cross-surface behavior as a data/grouping decision, not a CSS defect. Neither
observation authorizes changing saved metadata or restoring media automatically.

## Stable prose comparison

Wait for optional math rendering before comparing formatted articles that contain
math delimiters. On Nov08, comparing a KaTeX-rendered article with its pre-KaTeX
reload produced a 134-character mismatch; after both had math nodes, the same
normalized prose matched (3055 characters in that sample). Exclude screenshot
wrappers/captions and failure-status controls consistently on both sides, while
retaining actual prose and math. Do not count an early mismatch as data loss or
remove all math to force equality. Keep the failed comparison as evidence.

Dollar-prefixed currency can also be interpreted as inline math: this is a
separate observed rendering issue. Changing single-dollar math semantics or
rewriting existing notes needs a scoped content-syntax decision, not a visual
audit's blanket replacement.
