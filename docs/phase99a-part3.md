# Phase 99A — terminal discovery and active-request qualification, part 3

Date: 2026-12-15. Final proposed 99A groundwork review; no additive activation.

## Verified baseline
PR #153 exact head 5e88bcf034ef6e949b1fc741b8bc5ca9879c1716 passed [CI 49416611618](https://github.com/bingattban/Subot/actions/runs/49416611618), all four mandatory lanes; checkout merge cca76e1. Three Python regression lanes ran 994 tests each with OK, including the six explicit-refresh tests; Core additionally passed 11 Worker and one real Chromium case, no failures/skips. Fingerprint ccc3e9fd8a444b66325110a8e3215d39fc0160724e891042a0ce56f3d294422c. AI-assisted review inspected the actual refresh code and tests; no review submissions or open threads reported. Prior main CI 49416416703 was initially incomplete (Python 3.10 dependency installation) and blocked merge. On 2026-12-15 both it and trusted verification 49416416757 were confirmed successful; exact-head squash merge 704fb813aefdbf8e4c0d088194db83be50c85e87 accepted. [main CI 49611608238](https://github.com/bingattban/Subot/actions/runs/49611608238) and [trusted verification 49611608496](https://github.com/bingattban/Subot/actions/runs/49611608496) pending at initial inspection; both required before next merge.

## CI performance
Core 84 s, Compatibility-310 193 s, Qualification-312 201 s, Dependencies 162 s. First-to-last observed log span 515 s vs 350 s (+47.1%), longest active lane 201 vs 218 s (-7.8%). Start dispersion about 353 s; regression 10.313–13.284 s. The span increase is dominated by staggered runner starts, not an established suite slowdown. Queue before earliest job was not measured; no causal speedup claimed. Mandatory coverage remains intact.

## Implementation
- Actual SubtitleService._extract_video_metadata now recognizes only None as explicit absence. Non-dict and empty-dict results are malformed/ambiguous and raise a fixed RuntimeError; they cannot enter the Browser Run fallback or the inactive resolver's recoverable-empty branch. This is a deliberate narrow correction to legacy behavior for invalid extractor results, not a change to successful metadata, explicit absence, configured browser choices, duration/identity checks or yt-dlp priority. No new live source.
- require_additive_dispatch now demands matching DiscoveryRequest and current job identifier, explicit unselected empty status, and an active cancellation callback before invoking the existing qualification gate. Cross-job, cross-URL, selected, terminal and cancelled requests are denied before qualification. The gate still denies every adapter; no actual additive dispatch. Caller-provided current context is trusted; equality is not cryptographic proof of freshness or authority, and cancellation is cooperative. No unqualified direct imports or new production caller.
- Four new resolver tests assert gate invocation only for matching explicit empty, denial of cross-context, cancellation and terminal outcomes. Two new service AST-harness tests execute the actual extractor method with a mocked yt-dlp context to prove malformed results cannot trigger fallback, explicit absence retains existing behavior and successful metadata is reused. Expected 1000 Python tests per regression lane (994+6), plus 12 Worker/Chromium. Local execution NOT RUN; fresh CI PENDING. No dependency, workflow, manifest or configuration changes. Rollback by revert, NOT RUN.

## Proposed 99A acceptance
| Master requirement | Evidence / remaining limitation |
|---|---|
| Primary facade, typed request/results, existing APIs | Parts 1–3; existing primary loader preserved; no handler activation |
| Preserve primary results and restrict additive recovery | Explicit absence only; terminal/ambiguous/selected/cancelled results denied; actual unqualified adapters remain disabled |
| Job reuse and identity revalidation | Existing job cache and explicit refresh in part 2; no new concurrent refresh coordinator |
| Discovery is not acquisition/delivery eligibility | Existing finite-duration and selection checks retained; no new download/ASR/delivery permission |
| Regression and acceptance | Prior 994-case baseline passed; new 1000-case target and fresh CI pending; no field qualification |

After exact-head CI, previous main and trusted verification and final review pass, accept the inactive 99A facade groundwork and proceed to 99B permitted declared-media parsers. Actual additive dispatch, bounded source authorization and OS/network isolation still require separate qualification before enabling; do not count inactive components as live functionality. Owner defers intermediate field trial until all improvements complete; no Hugging Face deployment, preserve 108A/108B gates.
