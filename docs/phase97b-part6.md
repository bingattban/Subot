# Phase 97B — diagnostic summaries, part 6

Date: 2026-12-12. Bounded increment, not full phase acceptance.

## Prerequisites and CI performance
Base `a4f32fc924f44e89130af10b73e26e74dbb3874a` is merged #126, exact head `81af9c25ffb3cefaa52c4778bc4b81ab1f8ec715`. [CI 49023881120](https://github.com/bingattban/Subot/actions/runs/49023881120) all four lanes passed; 742 Python cases in each regression lane and 12 Node/Chromium cases in Core, no failures or skips reported. Fingerprint `7229770b62f05f2693c65ba837244ac2fda8256313e1b5cc58d06dd86be5cbae`. Main after #125 passed CI 49022117507 and publishing verification 49022117532. Post-merge main CI 49025243314 and verify-only publishing 49025243274 pending at branch creation; require success before merge.

Per [CI policy](CI-PERFORMANCE-POLICY.md), #126 final run took 383 s (created 20:42:40 UTC, completed 20:49:03). Jobs core 95 s, dependencies 168 s, 3.10 205 s, 3.12 199 s; respective start delays 75, 108, 87, 183 s (delays listed here in core/dependencies/3.10/3.12 order). #125 comparable jobs 66, 173, 215, 229 s; whole run 234 s. Longest active job decreased 24 s, but later runner allocation increased elapsed time; not a demonstrated end-to-end gain. Heavy installs 130–145 s; Python regression steps 11–14 s. No further CI changes in this increment. Measure candidate jobs and queue separately after results. Do not rerun successful checks merely for faster displayed time.

## Changes
- runtime_safety.py: count fixed outcome values from a bounded snapshot of existing sanitized event rows. Reuse retention lock/purge; report counts and rows from the same snapshot. Return detached counts, no persistent counters beyond existing ring, no new event or identity. Preserve original event rows and header information. Counts represent retained diagnostic events, not unique jobs, requests, candidates or definitive upstream availability. Multiple records may relate to one operation, and retention/capacity can remove earlier records. No private payload enters aggregate.
- runtime_diagnostics.py: compact Arabic summary separates success, partial, empty, error, blocked, fallback and cancellation. Group error states explicitly. No network, models, probes or filesystem access added by summary.
- handlers.py: enforce configured private owner in diagnostics_command itself, matching existing registration guard and /report /testproviders behavior. Authorized command retains existing probes and response. No public route or feature flag changed. /logs and /testproviders keep existing dedicated evidence and restrictions; do not duplicate raw report into those commands.
- No new dependencies, cache/database changes, processing or delivery policy changes. Report still retains at most 200 events and six hours.

## Tests
Six new offline cases in tests/test_phase97b_diagnostic_summary.py: separate states and privacy, bounded retention/expiry, concurrent snapshots, invalid inputs, non-owner/group/unconfigured refusal before probes, authorized local command. Targeted command: `python -m unittest discover -s tests -p test_phase97b_diagnostic_summary.py -v`. Unchanged full four-lane CI; candidate expected 748 Python tests per regression lane, actual result/exit codes/fingerprint PENDING. Local execution NOT RUN. No live requests or production changes. Rollback by revert, no migration; NOT RUN.

## Remaining acceptance
97B remains open pending exact-head CI, full evidence review of extraction classification, remaining source/format/identity and translation outcomes, and reporting/legacy-path coverage. Do not advance to 98A until accepted. No claim of improved model performance, availability, or deployment.
