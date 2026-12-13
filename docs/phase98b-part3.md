# Phase 98B — cumulative job resource ledger, part 3

Date: 2026-12-13. Isolated qualification implementation, no production activation.

## Verified baseline and CI performance

PR #137 exact head c1ca697061a157a8d795ab14df09ec02877c41f6 passed [CI 49131865080](https://github.com/bingattban/Subot/actions/runs/49131865080) in all four mandatory lanes; checkout merge ref fac758ad7f19da1795a2ef78eab0218a8a0ecaf1 on base 3beb5c1c43792ddf3b52fd053414e616b8f1dc18. Python: 857 cases per regression lane; Core 857 passed, 11 Worker and one real Chromium test passed, zero failures or skips in Core. Core fingerprint fb31c87de32abaf55cce8b7789a3c06b34271a9e09401083cbb43ae0a56dbc81. Previous main CI 49128930712 and trusted verification 49128930483 passed. Squash merge b9ac251344e2c9a0d08013e8a05bc2dea8ada158; [main CI 49132493478](https://github.com/bingattban/Subot/actions/runs/49132493478) and [trusted verification 49132493414](https://github.com/bingattban/Subot/actions/runs/49132493414) in progress at inspection. Both required before part 3 merge.

The prior run 49129238324 failed before Core regression when an unrelated Microsoft APT repository returned HTTP 403, exit 100. The exact-head fix uses signed Ubuntu sources only, bounded acquisition retries, conditional FFmpeg install and explicit FFmpeg/FFprobe checks, preserving real Chromium installation and all four lanes. Measured log spans (first to last job timestamp, rounded): Core 50 s, Dependencies 154 s, 3.12 210 s, 3.10 210 s. Observed active job span from earliest start to latest end approximately 211 s; not API end-to-end or queue time. Longest active lane 210 s vs #136 227 s (-7.5%); heavy pip installs approximately 129–150 s, Python regression 8.187–12.289 s. No causal speed improvement established; runner/download variation remains. Full queue and recent median comparison not established from these logs. Preserve all mandatory gates; remeasure next exact head.

## Implementation

- media_budget.py defines an isolated per-job thread-safe ledger with explicit caller-supplied limits for network requests, input bytes, decompressed bytes, parser work units, attempts, cumulative temporary bytes and active concurrency. A shared monotonic deadline applies across attempts; cooperative cancellation is terminal.
- Atomic multi-resource reservations reject the whole charge before mutation when a cap would be exceeded. Failed work does not refund cumulative charges. Context-managed slots are released on normal exit or exceptions and cancellation, without an unbounded queue. Detached fixed-field counters and fixed reason codes avoid job identifiers and raw inputs.
- No production defaults, global admission changes, new access, increased worker concurrency, storage quota, media duration, or new live callers. The 86400-second numeric validity ceiling is a contract maximum only, NOT an approved runtime limit. Test values are synthetic. Existing production limits remain unchanged.
- This is accounting, not enforcement of uninstrumented I/O. Every future qualified adapter must share the same ledger across redirects, nested resources, parser work and retries; reserve before actual work; enforce bounded reads/decompression/subprocesses and timeouts, and report budget-limited incomplete outcomes. Cumulative temporary-byte charges are conservative write allowances, not actual disk usage, occupancy, path ownership or deletion evidence. A rejected reservation may leave capacity for other permitted work; orchestration must classify the search as incomplete rather than claiming exhaustion. No global scheduler, process isolation or hard cancellation of blocking operations is provided.
- Source fingerprint and reviewed publishing manifest include the new module. No dependency/workflow/activation changes in this part.

## Tests and gate

13 new offline unittest methods cover explicit and immutable limits, invalid data, each cumulative cap, zero cap, atomicity, failed work, slot release, threaded reservations, deadline, terminal cancellation, job isolation and fixed diagnostics. Targeted command: python -m unittest discover -s tests -p test_phase98b_job_budget.py -v. Local execution NOT RUN; mandatory four-lane CI PENDING. Expected 870 Python cases in each regression lane (857 + 13), plus existing Node/Chromium checks; actual counts and fingerprint pending. Rollback by revert, no migration; NOT RUN.

## Remaining 98B

Budget integration and boundary enforcement, actual bounded resolver/TLS and controlled egress qualification, owned-path and archive safety, bounded subprocess/local FFmpeg protocols, cleanup, refusal propagation and acceptance review. No new adapters activated or production deployment. Do not advance to 99A until 98B gate passes.
