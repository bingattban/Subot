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
