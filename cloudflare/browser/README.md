# Phase 63b — Browser Run foundation

Independent optional worker, not deployed. Disabled with no allowed pages. No change to existing metadata Worker or bot routing.

- Only the owner may configure a list of up to ten exact canonical HTTPS public pages on authorized hosts; no wildcard, query, fragment, credentials or IP addresses. Review DNS, host ownership, permission, robots and provider access rules before adding a page.
- The service uses Cloudflare Puppeteer 2.0.0 with Browser Run session guardrails. In addition it intercepts page requests, permitting same-origin GET for the main page and necessary script/style/XHR/fetch; blocks redirects and media requests. No login, playback, challenge solving or circumvention. A non-200 main document or mitigation header is rejected. Guardrails are not a claim of complete egress isolation or DRM verification.
- The service returns up to eight same-origin candidate hints from actual video elements, with format/title and duration when available. Loading media is disabled; duration may remain unknown. The output explicitly has verified=false. No signed query strings, no headers/cookies or arbitrary URLs in the result. Known protected elements are excluded; absence of known DRM indicators is not proof that a source is unprotected.
- Bearer secret SUBOT_BROWSER_TOKEN is separate from the metadata relay; configure as a secret only. No application logging or storage; review platform retention. Do not enable until account limits, authorization and live tests are reviewed. Use official Wrangler deployment with the separate browser binding. No automatic paid activation.
- CI runs Node mock contracts via the existing Python suite; real Browser Run session behavior and package deployment require a live authorized fixture. Next phase 63c: bounded bot client, direct independent media identity/duration and eligibility verification, multi-candidate choice, no fallback on access denial. Phase 64: long-video processing.
- Rollback: leave SUBOT_BROWSER_ENABLED=0 or remove the optional service binding; the bot does not call it yet.

Official references:
- https://developers.cloudflare.com/browser-run/puppeteer/
- https://developers.cloudflare.com/browser-run/features/guardrails/
