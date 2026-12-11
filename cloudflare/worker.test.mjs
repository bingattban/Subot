import {test} from "node:test";
import assert from "node:assert/strict";
import {webcrypto, timingSafeEqual} from "node:crypto";
import worker from "./worker.mjs";

// Workerd's native comparison is modeled using Node's constant-time primitive.
Object.defineProperty(globalThis, "crypto", {configurable: true, value: {subtle: {
  digest: webcrypto.subtle.digest.bind(webcrypto.subtle),
  timingSafeEqual: (a, b) => timingSafeEqual(Buffer.from(a), Buffer.from(b))
}}});
const env = {SUBOT_CLOUDFLARE_TOKEN: "x".repeat(32)};
const params = {keywords: "Example & film", year: 2010, movie_type: "movie", page: 1};
const payload = {operation: "podnapisi_search", params};
function request(body = payload, options = {}) {
  return new Request("https://subot.example.workers.dev/v1/relay" + (options.suffix || ""), {
    method: options.method || "POST",
    headers: {"Authorization": options.auth ?? "Bearer " + env.SUBOT_CLOUDFLARE_TOKEN,
      "Content-Type": options.type || "application/json", "Cookie": "private",
      "X-API-Key": "private"},
    body: options.method === "GET" ? undefined :
      typeof body === "string" ? body : JSON.stringify(body)
  });
}

test("authenticated request has exactly one fixed upstream and no credentials", async () => {
  let calls = 0;
  globalThis.fetch = async (url, options) => {
    calls++;
    const target = new URL(url);
    assert.equal(target.origin, "https://www.podnapisi.net");
    assert.equal(target.pathname, "/subtitles/search/advanced");
    assert.equal(target.searchParams.get("keywords"), params.keywords);
    assert.equal(options.method, "GET");
    assert.equal(options.redirect, "manual");
    assert.equal(options.cache, "no-store");
    assert.deepEqual(Object.keys(options.headers).sort(), ["Accept", "User-Agent"]);
    return new Response('{"data":[]}', {headers: {"Set-Cookie": "private"}});
  };
  const result = await worker.fetch(request(), env);
  assert.equal(result.status, 200);
  assert.deepEqual(await result.json(), {data: []});
  assert.equal(result.headers.get("Cache-Control"), "no-store");
  assert.equal(result.headers.get("Set-Cookie"), null);
  assert.equal(calls, 1);
});

test("unauthorized, unconfigured, invalid routes and methods never fetch", async () => {
  let calls = 0;
  globalThis.fetch = async () => { calls++; throw Error("unexpected fetch"); };
  for (const [req, settings, status] of [
    [request(payload, {auth: "Bearer wrong"}), env, 401],
    [request(), {}, 401],
    [request(payload, {suffix: "?url=private"}), env, 404],
    [request(payload, {method: "GET"}), env, 405],
    [request(payload, {type: "text/plain"}), env, 415],
    [request("{bad"), env, 400],
    [request("x".repeat(5000)), env, 413]
  ]) {
    assert.equal((await worker.fetch(req, settings)).status, status);
  }
  assert.equal(calls, 0);
});

test("unknown fields and alternate operations never fetch", async () => {
  let calls = 0;
  globalThis.fetch = async () => { calls++; throw Error("unexpected fetch"); };
  for (const body of [
    {...payload, url: "https://localhost"},
    {...payload, operation: "download"},
    {...payload, params: {...params, host: "localhost"}},
    {...payload, params: {...params, page: 4}},
    {...payload, params: {...params, year: true}},
    {...payload, params: {...params, language: "en"}},
    {...payload, params: {...params, movie_type: "series"}}
  ]) assert.equal((await worker.fetch(request(body), env)).status, 400);
  assert.equal(calls, 0);
});

test("no redirects or upstream error payloads or headers", async () => {
  let calls = 0;
  for (const status of [302, 304, 400, 401, 403, 429, 500, 503, 418, 204]) {
    globalThis.fetch = async () => {
      calls++;
      return new Response([204, 304].includes(status) ? null : "secret-body", {status, headers: {Location: "https://localhost", "Set-Cookie": "private"}});
    };
    const result = await worker.fetch(request(), env);
    assert.equal(result.status, [400, 401, 403, 429].includes(status) ? status : 502);
    assert.equal(result.headers.get("Location"), null);
    assert.equal(result.headers.get("Set-Cookie"), null);
    const code = [400,401,403,429].includes(status) ? "upstream"
      : status >= 300 && status < 400 ? "upstream_redirect"
      : status >= 500 ? "upstream_server" : "upstream_other";
    assert.deepEqual(await result.json(), {error: code});
  }
  assert.equal(calls, 10);
});

test("invalid and oversized responses fail closed", async () => {
  for (const body of ["[]", "invalid", "x".repeat(2 * 1024 * 1024 + 1)]) {
    globalThis.fetch = async () => new Response(body);
    const result = await worker.fetch(request(), env);
    assert.equal(result.status, 502);
  }
});
