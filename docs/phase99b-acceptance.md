# Phase 99B — cross-adapter acceptance, part 5

Date: 2026-12-15. Proposed acceptance of offline declaration foundation only.

## Verified baseline
PR #158 exact head 0a720c75cb3a88f3eb6615031a3c5dbe2001a4a2 passed [CI 49633150442](https://github.com/bingattban/Subot/actions/runs/49633150442), four mandatory lanes, checkout merge b2d435a. Three regression lanes ran 1043 Python tests each with OK; Core also passed 11 Worker and one real Chromium test, zero failures/skips. Fingerprint a72db578d2cee2a3dfec1d610683e95a43595377f52bb1204f3fc0740ee1b41b. No review submissions or unresolved threads; AI-assisted review inspected actual DASH parser and tests. Prior main CI 49632769463 and trusted verification 49632769471 passed. Squash merge 81bb81d1c06060aee567f41403bb03209798990c. [main CI 49635053481](https://github.com/bingattban/Subot/actions/runs/49635053481) and [trusted verification 49635053676](https://github.com/bingattban/Subot/actions/runs/49635053676) queued at initial inspection; both required before next merge.

## CI performance
Core 84 s, Dependencies 161 s, Compatibility-310 192 s, Qualification-312 204 s. Observed first-to-last log span 204 s vs 199 s (+2.5%), longest lane 204 vs 199 s (+2.5%). Starts within one second. Python regression 11.979–13.234 s. Queue before earliest runner not measured; no permanent performance claim. All mandatory coverage retained.

## Master plan 99B acceptance matrix
PASS means existing scoped offline fixture evidence only; BLOCKED means no production activation or live qualification.

| Requirement | Evidence | Remaining limitation |
|---|---|---|
| Independent HTML5 declarations | [Part 1](phase99b-part1.md), #155 corrected CI 49624377782 | strict single-video fragment, not arbitrary browser DOM; CPython EOF buffer checked |
| Structured published metadata | [Part 2](phase99b-part2.md), #156 CI 49627021385 | strict single VideoObject/MediaObject subset; no graph/context fetching |
| Explicit HLS | [Part 3](phase99b-part3.md), #157 CI 49630905095; bounded media references from 98B | single variant/group; no child fetch or actual encryption/finite-duration verification |
| Explicit DASH | [Part 4](phase99b-part4.md), #158 CI 49633150442 | one static Period and sidecar representation subset; no segment expansion |
| Preserve exact association and original language/script | individual fixture tests and new shared fixture tests | declarations are not verified media identity or language evidence |
| Reject restricted references, malformed/oversized and protected declarations | per-adapter tests and shared admission test; explicit unsupported syntax rejection | real provider rights, egress, child contents and DRM absence BLOCKED |
| No uncontrolled network expansion | offline parsers, shared cumulative budget, existing 98B static import guard; new socket mock fixture | real OS network/process isolation BLOCKED |
| Separate diagnostic status, no inferred duration or download permission | PARTIAL results and fixed per-adapter diagnostics | later identity/duration and artifact qualification required |
| Preserve primary extraction and refusal | existing 99A gate/regressions, new real gate tests for each adapter | no additive execution, all ten candidates still denied |

## New shared acceptance tests
Five offline regression methods exercise all four actual parsers with original synthetic declarations. Verify association, original language/script, distinct diagnostics, partial status, mock socket/DNS rejection, cumulative resource accounting across parsers, cancellation, unapproved reference rejection and actual inactive resolver gate. No live providers, real media or model calls. Mock socket guards demonstrate scoped fixture behavior, not a security sandbox. Expected 1048 Python tests per regression lane (1043+5) and 12 Worker/Chromium. New tests NOT RUN locally; exact-head CI PENDING. No runtime, dependency or workflow changes. Rollback by revert, NOT RUN.

## Gate
After exact-head CI, prior main/trusted verification and review succeed, accept the limited offline 99B foundation and proceed with 100A inventory/orchestration using verified context and existing qualified sources. No new declaration adapter is qualified for live use yet; provider authorization, actual controlled egress and content qualification remain outstanding and must not be bypassed. Preserve primary behavior, no false COMPLETE status. Owner defers intermediate server trials until all improvements complete; formal 108A/108B gates remain required.
