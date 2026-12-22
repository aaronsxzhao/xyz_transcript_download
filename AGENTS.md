# Working agreements

Deliver the requested user outcome with the smallest complete change. Choose the method from the evidence. Distinguish investigation, implementation and release. Respect read-only requests. A clean audit needs no patch.

## Boundaries

- Preserve other people's work. Before edits, check current `main`, local state and relevant PRs or review evidence. Isolate changes when work overlaps or a release needs a branch. Read-only reviews need no checkout change.
- Do not access the live AIPAI site or APIs directly without explicit permission. Use synthetic or explicitly controlled data. A release permits its established deployment and health checks only. Obtain specific authorization for real writes, historical repairs, reprocessing, model charges, subscriptions, payments, deletion and external disclosure.
- Protect account isolation, source fidelity, checkpoints, credentials and private content. Keep browser sandboxing, TLS, proxy, CA trust and export isolation intact. Never publish raw customer data or secrets in evidence.
- For minor presentation work, preserve navigation, entry points, defaults and action semantics unless the user authorizes a flow change. Report other findings separately.

## Validate the result

- Test the affected journey and realistic failure or recovery paths. Reproduce defects where possible. Preserve quality gates, assertions and performance budgets. Explain unresolved failures and limitations.
- For UI work consult the [design](docs/ui-design-contract.md) and [regression](docs/ui-regression-contract.md) contracts. Verify production builds, saved appearances, cold start and reload where relevant. Separate captured screenshots from inspected images, fixtures from live sessions and browser engines from physical devices. See [secure browser setup](docs/cloud-browser-inspection.md).
- For generation and recovery consult [reading delivery](docs/reading-generation.md) and [processing](PROCESSING_RUNTIME.md). For authorized releases follow [release and rollback](docs/release.md). Verify the deployed revision and health, then clean up only this task's merged branch and worktree.
- Report what changed for the user, what evidence supports it and what remains unverified. Include the tested revision and relevant coverage.
