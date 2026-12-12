# CI setup optimization — measured baseline and acceptance gate

Date: 2026-12-12. Owner-requested maintenance increment independent of the product roadmap. Base: `deb7405e61160715795ed7e21ba77d2705c4e74c` (merged #125). No production code, dependency versions, runner OS, test suite or publishing workflow changes.

## Measured baseline
GitHub Actions job/step start and completion timestamps, PR runs [49019151983](https://github.com/bingattban/Subot/actions/runs/49019151983) (#124) and [49021141454](https://github.com/bingattban/Subot/actions/runs/49021141454) (#125). Seconds, rounded by API timestamps. Total job time excludes queue; jobs overlap, so do not sum for elapsed wall time.

| Lane | #124 total | #125 total | #125 main dependency install | #125 FFmpeg setup | #125 Python regression step |
|---|---:|---:|---:|---:|---:|
| core | 56 | 66 | 4 | 16 | 10 |
| dependencies | 208 | 173 | 131 | 22 | n/a |
| compatibility-310 | 220 | 215 | 157 | 14 | 9 |
| qualification-312 | 200 | 229 | 143 | 35 | 11 |

Observed critical job duration: 220–229 s, not end-to-end queue time. Main dependency install consumes 62–76% of the heavy lanes on #125. Actual Python regression execution in #125 Core: 742 tests, 9.336 s, OK; 11 Node contracts and 1 actual Chromium case, all passed, no skips. Fingerprint `7229770b62f05f2693c65ba837244ac2fda8256313e1b5cc58d06dd86be5cbae`.

## Changes
- Enable existing actions/setup-python@v5 pip download caching for the three full-dependency lanes. Include requirements.txt, isolated subtitle qualification requirements and ci.yml in the dependency hash (covers inline Gradio pin). Cache is a performance hint, not a trusted installed environment or test result. Python version and runner platform are handled by setup-python. Every run still executes original pip install, resolver, pip check, probes and qualification; mutable transitive requirements remain subject to normal resolution. No cache of installed environments, model files, credentials, data or outputs. Core lightweight install unchanged.
- All four lanes check both ffmpeg and ffprobe before package installation; missing either triggers the existing apt update/install. Existing real media fixtures and dependency probes remain mandatory. No package sources changed, no apt failure suppressed.
- Preserve four parallel lanes, same runners, exact versions, all 26 non-apt run entries and multiline commands, isolated environment, full unittest discovery, compile/fingerprint, Worker contracts, dry-run bundles, actual Chromium installation and fixture. No job filters, test selection, continue-on-error, canceled required runs, or change to trusted publishing. Retain independent repeated checks for publishing rather than reusing an untrusted or stale result.
- Reference: GitHub setup-python package cache docs https://github.com/actions/setup-python/blob/v5/README.md and https://docs.github.com/en/actions/tutorials/build-and-test-code/python .

## Acceptance
All four candidate lanes must succeed on exact PR head; compare same-head full test counts (742 expected in each regression lane, 12 Node/Chromium in Core), no failure/skip regressions, dependency and runtime probes, browser checks and fingerprint. Current base main checks [49022117507](https://github.com/bingattban/Subot/actions/runs/49022117507) and verify-only publishing [49022117532](https://github.com/bingattban/Subot/actions/runs/49022117532) pending at creation; verify before merge.
Record actual per-job elapsed time, cache restore/save durations and hits, FFmpeg and dependency steps; compare cold and warm reruns on the identical head. Include queue and post-job time separately; cold cache can be slower, large wheels may offset savings, cache hits are not guaranteed. Retain only measured beneficial changes; if warm restore overhead outweighs downloads saved, remove caching while keeping the safe tool-presence check or investigate a separately qualified approach. Do not claim a time reduction until evidence exists. No test execution locally; candidate evidence PENDING. Rollback: revert CI change, no migration, no production deploy. Continue remaining 97B after this maintenance gate.


## Follow-up: actual cold/warm evidence and decision

PR #126 original head `add98b5a150bb0bde55e3c76c5134c79012f0eaf`, [run 49022350599](https://github.com/bingattban/Subot/actions/runs/49022350599), attempt 1: all four lanes passed, 742 Python tests in each regression lane and 12 Node/Chromium in Core, unchanged public fingerprint. End-to-end 234 s (same as #125), runner wait 3–4 s. #125 post-merge CI 49022117507 and trusted publishing 49022117532 both passed (235 and 255 s end-to-end respectively).

| Lane | #125 no cache | #126 cold total | #126 cold cache save |
|---|---:|---:|---:|
| core | 66 | 69 | n/a |
| dependencies | 173 | 199 | 38 |
| compatibility-310 | 215 | 229 | 30 |
| qualification-312 | 229 | 218 | 20 |

Targeted same-head warm run, attempt 2, job [150789818467](https://github.com/bingattban/Subot/actions/runs/49022350599/job/150789818467): Python 3.10 success, 742 tests, 9.395 s unittest, exact cache hit, approximately 4182 MB restored, setup-python 48 s, install 111 s, post-setup 1 s, job total 215 s. Cold job 229 s; uncached #125 job 215 s. Thus the warm run is 14 s faster than cold but no faster than the uncached comparator. The other two heavy lanes were not independently warm-benchmarked. No demonstrated end-to-end improvement, so conservatively remove all three experimental heavy pip caches rather than impose multi-GB transfers and cache quota pressure. No dependency versions or install commands changed. Reintroduction requires measured net benefit on each target lane.

Final candidate changes relative to main: keep both-tool presence check before apt installation in all four jobs; add scoped CI concurrency so only an obsolete in-progress PR run can be superseded by a newer run of that same PR. Non-PR events (including main, manual and publishing's reusable workflow) use unique run/attempt groups and no cancellation. Do not rerun obsolete PR heads (an older rerun can contend with a newer run of the same PR). All four latest-head lanes and all test commands remain mandatory, and the trusted publishing workflow is unchanged. This concurrency optimization avoids redundant obsolete work when corrections arrive; it does not shorten a single uncontended run. No arbitrary timeouts or test filtering.

See [continuous CI performance policy](CI-PERFORMANCE-POLICY.md), mandatory every phase. The recent 100-run audit did not identify the reported approximately 50-minute first-attempt run; do not attribute the user's wait to a specific cause without its run ID. New head qualification PENDING; previous successful head and benchmark are historical evidence, not approval for the updated workflow. Rollback by reverting the workflow change. No deployment.
