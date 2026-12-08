// Build-only entrypoint. Never deploy this qualification bundle.
import {launch} from "@cloudflare/playwright";
import {qualifyPlaywright} from "./playwright-fixture.mjs";

// A future separately authorized controlled session can call this function.
// The HTTP handler cannot open a session, regardless of configuration/input.
export const runQualification = binding => qualifyPlaywright(launch, binding);

export default {
  async fetch() {
    return new Response("qualification only", {
      status: 503,
      headers: {"Cache-Control": "no-store"},
    });
  },
};
