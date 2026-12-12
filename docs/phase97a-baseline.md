# Phase 97A — Baseline freeze and regression inventory

## Objective, prerequisites and evidence
Freeze the existing two-path application before the owner-approved 97A–108B roadmap. No product logic or configuration changes. Evidence date: 2026-12-12 UTC.
- Baseline commit: `cbe64bd39ec080edb13c03a7832362194286e1de` (main, merged PR 118); Git history available through GitHub.
- Public source fingerprint v1 recorded in core: `86ec224a07a1c8b4c8767c0e5385f028b915df5ecdb0e3b6c6afbafe5be05f32`. Owner-reported running fingerprint matches. A matching managed-source fingerprint does not establish deployment configuration or full-tree identity.
- The roadmap identifies the same snapshot revision. The referenced ZIP itself is unavailable for independent byte comparison. GitHub's non-truncated tree contains 157 tracked blobs, including 81 Python test files. All 81 test modules appear in the baseline CI log. The audit inspected the application entrypoints, principal modules, configuration and workflow definitions, and representative test implementations; it is not a claim of exhaustive line-by-line review of every test.
- No local clone or independent local test execution; use the existing GitHub Actions environment for exact-source reproduction. No archive, private logs, credentials, private user queries, model files or databases are committed.

## Actual baseline execution and environment
[Main CI run 48898064959](https://github.com/bingattban/Subot/actions/runs/48898064959) and [trusted publishing verify-only run 48898065061](https://github.com/bingattban/Subot/actions/runs/48898065061) both completed successfully on the exact baseline commit. Latest job logs:

| Lane | Interpreter | Job ID | Evidence | Exit status |
|---|---|---|---|---|
| core | 3.11.18 | 150633657929 | 694 passed, 0 failures, 0 skipped reported; 10.668 s; subtitle-library qualification; 11 Node tests + 1 actual Chromium fixture, all pass | 0 (successful job) |
| dependencies | 3.11.18 | 150633710593 | pip check, SQLite WAL, FFmpeg/FFprobe roundtrip, Telegram/downloader/ASR/Argos/neural/Flask/Gradio/ZeroGPU imports pass | 0 (successful job) |
| compatibility-310 | 3.10.22 | 150633688944 | 694 passed, 0 failures, 0 skipped reported; 9.050 s; dependency probes and subtitle-library qualification pass | 0 (successful job) |
| qualification-312 | 3.12.12 | 150633655677 | 694 passed, 0 failures, 0 skipped reported; 16.586 s; dependency probes and subtitle-library qualification pass | 0 (successful job) |
| trusted publishing | repeated four lanes + publish | 150383438698 (publish) | VERIFY_OK, six managed-file differences at time of check, no apply | 0 (successful job) |

Initial qualification-312 job 150381676078 failed with exit 100 during apt-get update (unrelated Microsoft repository HTTP 403 before tests). Rerun passed without source changes. Preserve this infrastructure failure in the baseline history. Successful job conclusion establishes successful mandatory steps, not independent numeric exit-code instrumentation. No live model inference or provider coverage is established by import tests.

### Reproduction command manifest
Authoritative commands are the unchanged `.github/workflows/ci.yml` and `publish.yml` at the recorded SHA. Core/qualification use Ubuntu 24.04; dependencies and 3.10 use ubuntu-latest. The workflow installs FFmpeg if needed (dependencies installs it explicitly). Core installs pycountry==24.6.1, python-telegram-bot==22.8, pysubs2==1.8.1, guessit==4.5.2, babelfish==0.6.1. Dependency/compatibility/qualification lanes install `python -m pip install -r requirements.txt 'gradio==6.26.0'` and run `python -m pip check`, the inline local/import probes and exact runtime/downloader assertions. Core and both compatibility lanes run:
```sh
python -m compileall -q .
python -m unittest discover -s tests -v
python -m venv "$RUNNER_TEMP/subtitle-qualification"
"$RUNNER_TEMP/subtitle-qualification/bin/python" -m pip install -r tools/requirements-subtitle-qualification.txt
"$RUNNER_TEMP/subtitle-qualification/bin/python" -m pip check
"$RUNNER_TEMP/subtitle-qualification/bin/python" tools/qualify_subtitle_libraries.py
```
The existing workflow determines ordering. Core records the fingerprint via runtime_safety.source_fingerprint and runs Node 24:
```sh
node --test cloudflare/worker.test.mjs cloudflare/browser/resolver.test.mjs cloudflare/browser/playwright-fixture.test.mjs
cd cloudflare/browser
npm install --ignore-scripts --no-audit --no-fund --no-package-lock
npm run check:bundle && npm run check:playwright
npm exec -- playwright install --with-deps --only-shell chromium
npm run test:real-browser
```
No deployment is required. Re-run the full unchanged workflow on this documentation-only PR. Record the actual PR head SHA and job outcomes before merge; do not treat this baseline run as a substitute.

## Protected-function inventory and behavior matrix
| Contract / integration point | Current behavior to preserve (except explicit roadmap changes) | Representative existing regression evidence |
|---|---|---|
| app.py, space_app.py, handlers.handle_message | Telegram polling; Flask health/readiness or Gradio entrypoint; URL dispatch separate from movie query; /start, /help, /library, /resume, /status; owner-configured /diagnostics, /testrelay, /report, /logs, /testproviders and alias /testprovides; distinct callback patterns | test_baseline, test_movie_telegram, test_video_selection, test_phase35_runtime_stability |
| handlers._handle_job, SubtitleService.get_video_info | Single-video identity and finite duration admission, owner-bound choice, ordinary max 18000 seconds, one active video job; ready Arabic then foreign captions then ASR; SRT/VTT/TXT delivery | test_phase89_caption_qualification, test_phase70_video_metadata, test_phase45_duration_reasons, test_phase36_final_integration |
| SubtitleService._rank_foreign_subtitles | Legacy manual English, other manual, automatic English, other automatic. Exact track keys, formats srt/vtt/ass/ssa/ttml. Current foreign conversion failure can proceed to ASR. Legacy ranking differs from approved future policy. | test_phase89_caption_qualification, test_direct_subtitle_sources, test_phase75_ass_ssa |
| MovieTelegram._deliver / MovieSearchService.find_subtitle | Independent search, private owner-bound selection, at most 4 active movie requests, original language SRT filename, no ASR. Existing original retrieval and legacy delivery must remain available. | test_movie_telegram, test_phase36_final_integration, test_movie_search_cache |
| providers.Language.priority / ProviderRegistry.search / download_best | ar,en,fr,de,es,ru,ja then other; provider search pool <=3; same-tier fairness and identity; max failed attempts default 12; validated payload; complete positive TTL 10800s, complete empty 60s, partial not cached as complete | test_search_foundation, test_parallel_provider_search, test_subtitle_download, test_subtitle_providers, test_phase68_release_matching |
| metadata and sources | TMDB, OMDb; Subdl, SubSource, Wyzie, OpenSubtitles API, Podnapisi, optional Subtis; safe provider errors and incomplete outcomes | test_movie_metadata, test_omdb_metadata, test_provider_live_probe, test_phase95e_pagination_evidence |
| SubtitleService._lookup_translation / _ensure_translation_route_unlocked | Personal glossary, optional general glossary, corpus, RAM/SQLite memory, then engines; legacy direct Argos preferred, existing explicit English pivot available where qualified; preserve legacy ASR route. OPUS English-to-Arabic and NLLB fixed Arabic target; actual English-target artifacts not established. | test_arabic_translation_quality, test_explicit_argos_pivot, test_expanded_corpus |
| zero_gpu.py, long_audio.py, asr_metrics.py | CPU fallback; 120s request failure / 30s repeated invalid-result cooldown; bounded PCM/checkpoints, existing timing validation and batch memory recovery | test_phase95c_gpu_recovery_diagnostics, test_asr_boundary_recovery, test_gpu_recovery_batch_memory, test_long_audio_batching |
| long_video* / resume_store / _send_saved_outputs | Optional confirmed 24-hour maximum, ordinary five-hour limit unchanged; owner/source-bound records, window integrity, atomic outbox and sent bits; only unsent formats retried; acknowledgment gap remains documented | test_long_video, test_long_video_acquisition, test_long_video_delivery, test_durable_resume, test_phase58_five_hour_resume |
| corpus_setup / opensubtitles_memory / tools/build_opensubtitles | Staged atomic index publication and resource guard; do not purge existing data or assume target count reached | test_phase95b_index_stages, test_corpus_expansion_policy, test_corpus_diagnostics |
| runtime_safety, runtime_diagnostics, job_status | Existing owner checks, redaction, bounded six-hour report (200 events), rolling log, queue timing and runtime fingerprint | test_phase41_runtime_report, test_phase43_rolling_logs, test_phase42_source_fingerprint, test_phase95d_queue_status |
| browser_client, cloudflare_core, worker/resolver | Existing scope, explicit opt-in, direct/relay policy, bounded results and actual isolated Chromium qualification; no new network access | test_browser_client, test_cloudflare_core, test_cloudflare_worker_routing and Node tests |
| storage_paths, persistent_memory, translation_memory, publish | Private storage selection, preserved cache and memory, fingerprinted managed files and verify-only gate | test_phase76_cache_recovery, test_phase78_release_acceptance, test_publisher |

Fixture baseline: existing synthetic tests verify Arabic pass-through without model calls; legacy foreign movie file naming; direct and explicit pivot route behavior; exact cue timing and SRT/VTT/TXT output; 300 one-minute chunks in the five-hour resume fixture; owner isolation, partial results, invalid inputs and send acknowledgment. These are existing fixture assertions, not live semantic quality or throughput evidence. Later phases must retain legacy assertions or explicitly preserve them under disabled flags. No new fixture or test removed in 97A.

## Configuration, dependency and risk inventory
Source defaults (not live settings): target Python 3.11, Gradio 6.26.0, Docker Python 3.11-slim; yt-dlp 2026.10.21 below 3.11 and 2026.11.23 at/above 3.11. Declared faster-whisper 1.2.1, ctranslate2 4.8.2, Argos 1.11.0, transformers 5.8.0, torch 2.10.0, pycountry/pysubs2/guessit/babelfish as above; optional requirements-opus.txt has a separate transformers range. No change to dependency groups. Some dependencies use ranges or are unpinned (spaces); complete transitive freeze is not claimed.
- Default model small, CPU threads 2, beam 5, batch 0; context translation enabled, general glossary off, corpus/OPUS setup enabled, NLLB off, long-audio/resume/persistent memory enabled. ZeroGPU, movie search, Browser Run, Smart Audio, long video, Subtis remain controlled by existing opt-ins; no proposed new flags introduced. Existing flags are not all parsed identically; inspect each before introducing strict 0/1 flags.
- OPUS preparation records Apache-2.0 and pinned revision; experimental NLLB preparation records CC-BY-NC-4.0 and pinned revision. No new model or target route authorized or qualified here.
- Highest change risks: network/duration admission, selection and cue integrity, translation cache target/provenance, cross-request ownership and model scheduling, database/outbox lifecycle, managed source/publishing manifests. Review these at their dependent phases, maintain baseline tests, no raising budgets or changing data schemas without evidence and approval.
- Field evidence supplied separately by the owner: actual Python 3.10.13, SQLite/FFmpeg pass; CPU fallback successful while ZeroGPU requests fail, corpus index not yet active, provider direct/relay failure persists, partial metadata/duration cases. These are unresolved operational issues, not demonstrated CI regressions. No raw logs or private content are included. Comparative performance, actual model quality/route availability, persistent storage across rebuild and real deployment acceptance remain unqualified. Do not treat a successful fallback as GPU success.
- Owner configuration and secret values not inspected. No production deployment, no storage or quota change, no audience changes.

## Changes, tests, rollback and gate
Changed file: this documentation only. Production functions, public contracts, flags, network rules, cache/resume, data lifecycle, resource limits and tests: NONE changed. New tests: NONE (read-only baseline phase). No local commands executed; recorded commands and observed job evidence above. Artifact/route qualification for new policy: NOT RUN. No inference or private data committed. Rollback: discard the branch or revert the documentation commit; no migration or runtime rollback required; not exercised.
Gate: baseline CI PASS; 97A branch acceptance **PENDING** fresh exact-head CI and review. Operational/production acceptance remains BLOCKED pending live evidence and owner-authorized deployment gates in the existing release-acceptance document. The known field issues must not be waived; investigate with evidence during the roadmap, stop at any critical regression or failed mandatory prerequisite. Next permitted implementation after 97A acceptance: 97B diagnostics, not new production routing. Reconcile missing archive evidence against the actual Git revision; use GitHub CI as the owner-approved execution environment, not an invented local test run.
