# Smart Worker Relay — Phase 62

Status (2026-12-08): the reviewed metadata Worker has been created in the approved Cloudflare account. Last verified: workers.dev enabled, preview URLs disabled, token stored as secret_text (converted from a plaintext binding without returning its value). No live upstream test or bot activation yet. Do not activate until provider authorization and account limits have been reviewed.

- Direct Podnapisi metadata search is primary. Only DNS, timeout and transport failures trigger at most one fallback when explicitly configured. HTTP responses, TLS failures (including the existing safe DH retry), invalid JSON and invalid endpoints never trigger relay. Other providers and file downloads remain direct. No bypass of authentication, rate limits, geographical or source restrictions.
- The Worker supports only POST /v1/relay with a bearer secret and fixed operation podnapisi_search. It issues a GET to the fixed Podnapisi search endpoint. There are no user-controlled URLs, cookies or credential forwarding, redirects, cache, storage, or application logs. Request 4 KiB, response 2 MiB, deadline 8s. The caller's JSON response still goes through existing identity, language and pagination validation.
- Cloudflare platform retention and account settings are separate; review them before enabling. Title/year search parameters are sent to the relay only on fallback; do not use for sensitive queries without approval.
- Review current free/paid limits and Podnapisi terms before deployment. Deploy the reviewed module with Wrangler from this directory in the intended account, using a supported Wrangler version; set SUBOT_CLOUDFLARE_TOKEN through the secret mechanism (random base64url token of at least 32 characters, never commit or log it). Use the exact assigned workers.dev hostname in Hugging Face Secrets: SUBOT_CLOUDFLARE_URL=https://<worker>.<account>.workers.dev/v1/relay; same token as SUBOT_CLOUDFLARE_TOKEN. Keep SUBOT_CLOUDFLARE_ENABLED=0 until explicit approval. Worker endpoint is Internet-reachable but denies unauthenticated requests; it is not an open proxy.
- After acceptance, enable only with approval. Use /diagnostics for configuration and /testproviders with a permitted test query. Compare direct-only vs enabled, record safe timing and result codes; do not simulate a source block or send production secrets to CI. If direct succeeds, it must not use relay; test actual fallback only for legitimate recoverable failures. Live verification remains pending. Node mock tests do not prove Workerd behavior or connectivity.
- Rollback: SUBOT_CLOUDFLARE_ENABLED=0, restart the Space if needed; direct search remains available. No changes to private dictionaries, video duration, translation or ASR.
- References: https://developers.cloudflare.com/workers/runtime-apis/fetch/ ; https://developers.cloudflare.com/workers/examples/protect-against-timing-attacks/ .


## Stage 67B: staged authentication and acceptance

The operator must create a strong random base64url secret (at least 32 characters)
using a trusted local password generator, and enter the same value directly
in Cloudflare Worker Secrets and the private Hugging Face Space Secrets under
SUBOT_CLOUDFLARE_TOKEN. Do not put the value in chat, a URL, command arguments,
GitHub, or logs. Set SUBOT_CLOUDFLARE_URL to the exact assigned workers.dev
endpoint in the Space; keep SUBOT_CLOUDFLARE_ENABLED=0. Leave preview URLs disabled.
Enable the workers.dev route only after its authentication secret is in place.

Run python tools/relay_preflight.py from an authorized environment with the
endpoint and token already securely injected as environment variables. The
four default HTTPS requests must prove rejection of wrong route, wrong method,
missing authentication and an authenticated but invalid operation. They cannot
reach the fixed upstream on the reviewed Worker. The tool prints fixed PASS/FAIL
labels only. It never changes application configuration. It is a manual operator tool, not run against a real service by CI.
After approved Space publication the private owner can run /testrelay to execute the same no-upstream preflight using the actual Space environment.

After review of provider authorization, optionally run
python tools/relay_preflight.py --upstream --title "permitted test title" --year 2000
using the actual release year of the permitted test work. This performs at most
one legitimate metadata request after all four gates pass. This checks transport,
not movie identity or availability of Arabic subtitles; run /testproviders and
the field acceptance matrix separately. Do not attempt to evade access restrictions.

The existing trusted publishing workflow is verify-only on main pushes. An
explicitly approved workflow_dispatch with apply=true on main is required for
publication. Keep external features disabled until their separate live tests pass.

### Relay failure diagnosis
After the next approved bot publication, /testproviders and /report distinguish direct DNS failure, relay HTTP status, and the fixed Worker error category when the response contains a matching bounded JSON error envelope. For example, worker_transport HTTP 502 indicates the Worker reported a transport failure, worker_upstream HTTP 502 an upstream HTTP failure mapped to 502, and worker_response HTTP 502 a response-read or JSON validation failure. These are reported categories, not independently verified upstream causes. Unrecognized responses retain only the HTTP status; no response text, query, or credential is logged. Do not retry blocked or quota-limited requests. No Worker or feature setting changes are needed for this diagnostic update. Do not restart the Space during active corpus indexing.
