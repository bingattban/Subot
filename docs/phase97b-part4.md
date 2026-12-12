# Phase 97B — failure classification and diagnostics, part 4

Date: 2026-12-12. This increment extends the existing translation and identity diagnostics; it is not full 97B acceptance.

## Prerequisites
PR #123 exact head `4a9567947995324f5ae72bb1cee275a3b9125b65` passed all four lanes in CI 49018042853. Core recorded 718 Python and 12 Node/Chromium tests, no failures or skips reported; fingerprint `9334bec80dca13ed9a2309313f85a8ae499248c2be2508305b3ce9283dcd5653`. Squash merge `fa77227e4b2bbdbdf46c705e321a82fd6cd93267` is this branch base. Previous main CI 49017702900 and verify-only publishing 49017702808 passed. Post-merge main CI 49018877017 and verify-only publishing 49018877059 must pass before this increment is merged.

## Changes and protected behavior
- runtime_safety.py: extend existing fixed event details; no change to retention, permissions, capacity or numeric limits.
- subtitle_service.py: record unavailable route, unknown source language, first-leg exception/invalid result, second-leg exception/invalid result, rejected neural result followed by existing fallback, and invalid final Arabic result in the existing Argos route. The original exceptions propagate unchanged. In particular a neural exception does not acquire a new retry; a rejected result follows the existing fallback. The guards establish only existing structural/heuristic validation, not semantic accuracy. No per-success cue events; failure and fallback events share the existing bounded ring and may evict older rows earlier.
- Existing preparation failure log now uses fixed wording, rather than interpolating source language and raw exception. Identity mismatch has separate blocked metadata evidence while keeping the original VideoDurationError reason, user message and admission rules. Explicit empty metadata with no offered alternative is recorded as metadata_no_media, not a generic transport failure or definitive absence upstream. No change to Browser Run eligibility or selected identity rules.
- Existing /report carries these codes; no new command, data field, persistent storage, network access, model, language priority, feature flag, cache identity, request budget or dependency change. No private content, identifier or raw exception in added events. Existing overall translation timing remains unchanged.

## Tests and qualification
Ten synthetic cases in tests/test_phase97b_route_identity.py reuse existing isolated production-method harnesses: unavailable route, first-leg exception/invalid result, neural rejected result and unchanged fallback, neural exception and unchanged propagation, invalid second leg, invalid final output, unknown language, identity mismatch, explicit empty metadata. No live requests. Targeted command: `python -m unittest discover -s tests -p test_phase97b_route_identity.py -v`; full unchanged CI lanes and regression suite. Local execution NOT RUN; candidate CI result and fingerprint PENDING. No new model or route qualified by these tests.

## Remaining gate
97B remains incomplete: classify additional extraction/admission and audio/output outcomes, long delivery, remaining diagnostics integration and privacy/retention/legacy-flag coverage. Revert this PR to remove new evidence; no migration. Rollback NOT RUN. Do not start 98A until 97B acceptance is evidenced. No claim of correcting speed, availability, GPU or indexing; no production deployment.
