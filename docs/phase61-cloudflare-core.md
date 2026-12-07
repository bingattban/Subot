# Phase 61 — Cloudflare Integration Core

## Audit of phase 60 baseline (9b5d4fca7a31b03ae5051eefd950fc32a5dd9a6f)

| Existing integration point | Decision |
|---|---|
| subtitle_providers.py: request_json / _request_json; PodnapisiProvider.search | Fixed allowlist already exists. Phase 62 may map typed DNS/timeout/transport failures to one relay read; preserve TLS, status, schema, identity and pagination rules. |
| movie_metadata.py: _get_json / _omdb_json; OpenSubtitles request_opensubtitles | Remain direct; credentials, login, quotas and redirects need separate review. |
| subtitle_download.py: request_bytes | Remains direct. No blind retry of file or quota-consuming requests. |
| subtitle_service.py: _get_full_video_info / _probe_finite_direct_media / get_video_info | Current yt-dlp extraction and local bounded duration verification stay unchanged. Phase 63 must expose real candidates without weakening the guard. |
| subtitle_service.py: _download_video_audio_only / _download_using_job_metadata | Audio-only optimization and long-window orchestration belong to phase 64. |
| handlers.py: handle_message / _handle_job; app.py | Keep existing job registry, owner policy and movie search callbacks; phase 63 adds separately scoped video choices. |

## Local contract

- Integration disabled by default. Misconfiguration fails closed; /diagnostics reports only the configuration state, not network availability.
- The new client accepts one fixed operation (Podnapisi metadata search), a configured HTTPS workers.dev endpoint, and a secret bearer token. No arbitrary URLs, provider credential forwarding, automatic redirects, or response logging.
- One direct-first fallback is permitted only for explicitly typed DNS, timeout or transport failure. No fallback on HTTP responses, TLS failures, auth, quota, malformed JSON or oversized results. The existing direct path is not wired to this client until phase 62.
- Socket timeout and bounded read are enforced; the Worker must independently enforce total request deadline, request bounds, authentication, allowlist, redirects, no-store and upstream policy. No Worker is deployed in this phase.
- The new runtime file is included in the fixed public fingerprint set and explicitly reviewed managed publish list; private files and existing publish checks remain unchanged.

## Video-selection acceptance contract

| Candidate state | Required behavior |
|---|---|
| Valid matching video, 0 < duration <= 18000 seconds | Existing automatic selection and processing, no prompt. |
| Multiple true candidates with at least one matching the bound | Existing ordering among valid matching candidates only. |
| No matching candidate, but real candidates exist | Phase 63: show only real candidates, reason, duration/source and available format; owner/chat/request-bound expiring opaque callback IDs. |
| Known long video | Phase 63 explicit confirmation; phase 64 resource checks and complete windowed processing, each window <= 18000 seconds, global timestamps and checkpoints. No auto-start. |
| Unknown duration | Revalidate or safely probe; never transcribe without verified duration and completeness. |
| Live/incomplete media, playlist, invalid or unauthorized source | Existing protection remains; do not invent a candidate or bypass source restrictions. |
| Expired/foreign/duplicate callback | Reject safely or refresh; never start a duplicate job. |
| No real candidate | Explain failure; retry or new link. |
| Film name/year | Independent ready-subtitle search; Arabic, English, French, German, Spanish, Russian, Japanese, then other languages. |

Phase 61 pins existing duration behavior with offline regression tests. Manual Telegram choices and long processing are not implemented or enabled here.

## Acceptance

Run Core (3.11), Dependencies (3.11) and Compatibility-310 on the same PR head; no merge on failure. Verify the existing private Space via the established main workflow. Production deployment, live provider results, speed claims and Cloudflare activation are not established by these offline tests. No paid service is activated. Rollback is the existing direct-only route; no secrets are committed.
