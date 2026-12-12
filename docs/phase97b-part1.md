# Phase 97B — failure classification and diagnostics, part 1

Date: 2026-12-12. Objective: separate discovery, download/validation and delivery evidence for the existing movie request path. This is a bounded first increment of 97B, not acceptance of the entire phase.

Prerequisites: 97A PR #119 merged as `1e235dafa425399a279ed5bd07f32a6ae38b2e2b`; exact PR CI 49013094606 and post-merge CI 49014749344 each passed all four lanes. Master plan PR #120 passed synchronized CI 49014858802 and merged as `f1981bed9dac429fdea69831795dd617724d4863`, the exact base for this change. Post-merge main CI 49015382833 and verify-only publish 49015382832 are pending at initial review. The prior runtime fingerprint is documented in phase97a-baseline.md; new fingerprint must come from CI.

## Existing and changed contracts

- `runtime_safety.py`: add fixed movie source, cancelled outcome and fixed reason codes to the existing bounded RuntimeEvents vocabulary. No change to retention, owner access, event capacity, existing fields or report format.
- `movie_search_service.py / find_subtitle`: inside the existing cache loader, record aggregate discovery completeness and candidate count, differentiate complete empty from partial, unconfigured or failed discovery. Record download/validation aggregate outcome separately, including incomplete/fallback result and failure count (count on successful download refers to failed attempts, not number of candidates). Discovery count is number of eligible ranked candidates. These events represent actual loader work, not cache hits or per-request trace correlation; existing provider events continue to carry fixed source failure details. Preserve exact exceptions and cache TTLs, no extra fetch or download.
- `movie_telegram.py / _deliver`: record delivery success, failure or asyncio cancellation independently, with bytes only on success; preserve propagation, original filename/bytes/caption, owner selection state, and retry behavior. No inference or new user-facing command.
- No new public APIs, flags, network routes, model changes, dependencies, data migrations, concurrency settings or production changes. No secret, URL, title or subtitle text added to the new structured events. Logs remain unchanged. Existing /report exposes the new fixed codes; /diagnostics and /testproviders integration and video-stage coverage remain subsequent 97B increments.

## Tests and evidence

Added `tests/test_phase97b_movie_stage_diagnostics.py` (seven synthetic unittest methods). Complete/partial empty and negative-cache behavior, unconfigured source, adapter failure, invalid downloaded payload, lower-language fallback, simultaneous loader outcomes, delivery success/failure/cancellation with privacy assertions. No real source calls; existing privacy, owner guard, bounded retention and legacy behavior tests remain unchanged.

Commands: `python -m unittest discover -s tests -p test_phase97b_movie_stage_diagnostics.py -v` for targeted reproduction; full existing CI command `python -m unittest discover -s tests -v` plus the unchanged four lanes, compile, dependency, Worker and Chromium gates. Local execution NOT RUN; no independent clone/environment available. Candidate CI exit codes and counts PENDING. Baseline: 694 Python cases in each supported lane; 12 Node/Chromium cases in Core. New tests are not claimed passing until actual CI evidence.

No model/route or output quality qualification in this diagnostic increment; no speed or availability improvement claimed. Aggregate events share the existing ring and may displace older rows earlier within the unchanged capacity. No request identities or new persistent state. Rollback by revert of this PR, no database migration; rollback not exercised.

Gate: PENDING exact-head CI and main baseline confirmation. Full 97B remains incomplete: classify remaining video discovery/admission, validation, translation and audio outcomes and distinguish budget exhaustion from other candidate failures; integrate relevant safe aggregate diagnostics with existing commands and expand injected failure/ownership/retention tests. Do not implement 98A until 97B acceptance is evidenced. Production acceptance remains pending and no deployment is authorized by this change.
