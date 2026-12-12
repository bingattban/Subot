# Phase 97B — failure classification and diagnostics, part 5

Date: 2026-12-12. Bounded fifth increment; not full phase acceptance.

## Prerequisites
PR #124 exact head `d8b635aac97030556e178268ca07d419b0233dec` passed CI 49019151983 in all four lanes; Core recorded 728 Python tests and 12 Node/Chromium tests, with no failures or skips reported. Squash merge `23e2b3dd25bf8684b4c81fd6aeff4f96c45420be` is the exact base. Post-merge CI 49020096338 and verify-only publishing 49020096430 both completed successfully; all required jobs passed. No production deployment.

## Changed contracts
- runtime_safety.py: add fixed reason codes for audio processing and confirmed-long delivery. Existing event capacity, retention, numeric bounds and permissions unchanged.
- subtitle_service.py / generate_subtitles_with_whisper: classify exceptions within the existing processing try block by current operation (cache lookup, acquisition, duration verification, decode, translation, output generation, cache write). Replace the misleading unconditional transcribe failure event with the stage-specific event. The stage records the operation underway, not the root cause. Initial URL/metadata admission remains outside this block. Exceptions, existing timing of successful decode, GPU fallback, cache keys, transcript validation, progress callbacks and cleanup are preserved. No retry, model, resource or duration policy changes.
- handlers.py / _run_confirmed_long: add evidence for output preparation/preflight, outbox, send, acknowledgement, finalization and cancellation during delivery. Preserve opt-in and owner/consent checks, validation before sending, sent markers, existing exception handling and cleanup. Counts describe new send calls that returned successfully, not durable acknowledgement or user receipt. No event for disabled path. Existing pre-delivery generation failures remain covered by their existing diagnostics; this increment does not claim all long-video generation failures classified.
- tests/test_whisper_cache_reuse.py: correct the existing privacy test's expectation for acquisition failure; additionally assert it is not a transcribe failure. No test removed.
- Existing /report carries the fixed codes. Additional rows share the unchanged bounded ring, so older rows may be displaced sooner. No added private content, identifiers or raw exception text in the structured events.

## Tests and gate
14 new offline cases in tests/test_phase97b_audio_long_delivery.py: seven audio-stage failure cases and seven confirmed-long delivery cases (resume, invalid preflight, acknowledgement, transport, cancellation, finalization, disabled path). Reuse existing production-method harnesses; no live sources or models. Targeted command: `python -m unittest discover -s tests -p test_phase97b_audio_long_delivery.py -v`. Full unchanged CI and regression suite required. Candidate tests NOT RUN locally; expected suite 742 Python tests, actual candidate counts, fingerprint and exit status PENDING. Do not merge before all four lanes succeed on the exact final head.

## Remaining work and rollback
Revert this PR to remove the diagnostic changes; no data migration. Rollback NOT RUN. Complete the remaining 97B diagnostic summaries, extraction classification and failure/privacy/retention coverage before acceptance and 98A. Do not claim improved availability, output quality or speed from these diagnostic changes. Production acceptance remains pending.
