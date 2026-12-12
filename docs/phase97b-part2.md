# Phase 97B — failure classification and diagnostics, part 2

Date: 2026-12-12. This is a bounded second increment, not full 97B acceptance.

## Prerequisites and evidence
- Main base `36eff9081b5ae647c5cb714e2394b6b0e2f3a406` contains PR #121, exact tested head `fc948c9f96a63c4a493e72fe32dbcef5cc8342eb`. CI 49015713023: all four jobs passed; Core 701 Python cases, 12 Node/Chromium cases, no failures or skips reported. Fingerprint recorded by Core: `8f0bbbd954f46360b6de9a9e68287597f2cdf813391e2a25868266611ead63d3`.
- Main prior to #121 passed CI 49015382833 and verify-only publishing 49015382832. Post-merge CI 49016327723 and verify-only publishing 49016327661 are pending at this review. Require success before merging this increment.

## Changed contracts
- `runtime_safety.py`: extend existing event vocabulary by job_failure_stage and fixed candidate-attempt outcome codes. No schema, owner restriction, timing limits, capacity or retention change.
- `job_status.py`: capture the last observed nonterminal stage when the job moves to failed; report once when the job closes with that state. The existing job_stage_timing rows are unchanged and continue to describe the overall job outcome, not the success of individual stages. The new row describes the last observed stage only; it is not proof of the cause, an exception, or an unsuccessful remote request (some existing choice/admission paths also mark the job failed). Success and nonterminal early closure do not invent a failed stage. No new owner IDs, trace IDs, URLs or content in the event. No change to status text or scheduling.
- `subtitle_download.py`: record a fixed aggregate outcome at the existing terminal failure, distinguishing numeric cap reached, attempts skipped (quarantine or fallback reserve), and candidates exhausted below cap. Count represents failed attempts. Hitting the cap does not prove there are further eligible candidates. Existing ProviderError and message, source priority, fallback reserve, validation, request budgets, exception behavior and cache are preserved. No extra requests or download attempts.
- Existing /report receives the events through RuntimeEvents. No new runtime files or flags. No changes to Telegram delivery, translation engines or databases. Additional rows share the existing ring and can displace old rows earlier; capacity unchanged.

## Tests and commands
Six synthetic tests in `tests/test_phase97b_terminal_stage.py`: last stage once, successful/early closed job not misclassified, independent job state, cap, exhaustion below cap, and auth quarantine/skips with fixed-code privacy. Existing tests unchanged. Commands: `python -m unittest discover -s tests -p test_phase97b_terminal_stage.py -v`, full `python -m unittest discover -s tests -v` and unchanged CI lanes. Local run NOT RUN; candidate CI counts, exit status and new fingerprint PENDING. No live operation or benchmark performed.

## Remaining acceptance and rollback
Revert this PR to remove the new diagnostic fields; no data migration. Rollback NOT RUN. 97B still needs explicit video discovery/admission, audio/translation/output and delivery evidence, plus safe diagnostics integration and end-to-end failure/ownership/cancellation coverage. This increment cannot prove media availability, latency, output quality or the cause of ZeroGPU failure. No production deployment; no change to the immutable master plan. Do not start 98A until 97B is fully accepted.
