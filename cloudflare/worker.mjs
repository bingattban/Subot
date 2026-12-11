// Authenticated, fixed-operation metadata relay. No user-controlled destinations.
const UPSTREAM = "https://www.podnapisi.net/subtitles/search/advanced";
const MAX_REQUEST = 4096;
const MAX_RESPONSE = 2 * 1024 * 1024;
const DEADLINE_MS = 8000;
const TOKEN = /^[A-Za-z0-9_-]{32,256}$/;
const encoder = new TextEncoder();

function reply(status, code) {
  return new Response(JSON.stringify({error: code}), {
    status, headers: {"Content-Type": "application/json", "Cache-Control": "no-store",
      "X-Content-Type-Options": "nosniff"}
  });
}

async function authenticated(request, secret) {
  if (typeof secret !== "string" || !TOKEN.test(secret)) return false;
  const supplied = request.headers.get("Authorization") || "";
  if (supplied.length > 300) return false;
  const [a, b] = await Promise.all([
    crypto.subtle.digest("SHA-256", encoder.encode(supplied)),
    crypto.subtle.digest("SHA-256", encoder.encode("Bearer " + secret))
  ]);
  return crypto.subtle.timingSafeEqual(a, b);
}

class LimitError extends Error {}

async function readBounded(message, limit, signal) {
  const declared = message.headers.get("Content-Length");
  if (declared !== null && (!/^\d+$/.test(declared) || Number(declared) > limit)) {
    if (message.body) void message.body.cancel().catch(() => {});
    throw new LimitError();
  }
  if (!message.body) return new Uint8Array();
  const reader = message.body.getReader();
  const cancel = () => { void reader.cancel().catch(() => {}); };
  signal.addEventListener('abort', cancel, {once: true});
  if (signal.aborted) cancel();
  const chunks = [];
  let count = 0;
  try {
    for (;;) {
      const {done, value} = await reader.read();
      if (signal.aborted) throw new Error('timeout');
      if (done) break;
      count += value.byteLength;
      if (count > limit) throw new LimitError();
      chunks.push(value);
    }
  } catch (error) {
    void reader.cancel().catch(() => {});
    throw error;
  } finally {
    signal.removeEventListener('abort', cancel);
    reader.releaseLock();
  }
  const bytes = new Uint8Array(count);
  let offset = 0;
  for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
  return bytes;
}

function target(payload) {
  if (!payload || typeof payload !== "object" || Array.isArray(payload) ||
      Object.keys(payload).length !== 2 || payload.operation !== "podnapisi_search") return null;
  const p = payload.params;
  if (!p || typeof p !== "object" || Array.isArray(p)) return null;
  const required = ["keywords", "year", "movie_type", "page"];
  if (!required.every(k => Object.hasOwn(p, k)) ||
      !Object.keys(p).every(k => [...required, "language"].includes(k))) return null;
  if (typeof p.keywords !== "string" || !p.keywords.trim() ||
      [...p.keywords].length > 300 || /[\u0000-\u001f\u007f]/.test(p.keywords) ||
      !Number.isInteger(p.year) || p.year < 1870 || p.year > 2200 ||
      p.movie_type !== "movie" || !Number.isInteger(p.page) || p.page < 1 || p.page > 3 ||
      (Object.hasOwn(p, "language") && p.language !== "ar")) return null;
  const url = new URL(UPSTREAM);
  for (const k of [...required, "language"]) {
    if (Object.hasOwn(p, k)) url.searchParams.set(k, String(p[k]));
  }
  return url;
}

async function relay(request, env, signal) {
  const url = new URL(request.url);
  if (url.pathname !== "/v1/relay" || url.search) return reply(404, "route");
  if (request.method !== "POST") return reply(405, "method");
  if (!await authenticated(request, env.SUBOT_CLOUDFLARE_TOKEN)) return reply(401, "auth");
  if ((request.headers.get("Content-Type") || "").split(";")[0].trim().toLowerCase() !== "application/json")
    return reply(415, "content_type");
  let payload;
  try {
    payload = JSON.parse(new TextDecoder("utf-8", {fatal: true}).decode(await readBounded(request, MAX_REQUEST, signal)));
  } catch (error) {
    return reply(error instanceof LimitError ? 413 : 400, "request");
  }
  const destination = target(payload);
  if (!destination) return reply(400, "operation");
  if (signal.aborted) return reply(504, "timeout");
  const upstream = await fetch(destination.toString(), {
    method: "GET", redirect: "manual", cache: "no-store", signal,
    headers: {"Accept": "application/json", "User-Agent": "Subot v1.0"}
  });
  if (upstream.status !== 200) {
    if (upstream.body) void upstream.body.cancel().catch(() => {});
    const status = upstream.status;
    // Never forward Location, cookies, response body or authorization headers.
    if ([400, 401, 402, 403, 404, 429].includes(status)) return reply(status, "upstream");
    // Preserve the existing outward 502, but distinguish bounded categories.
    // Redirects remain blocked; do not forward the Location or raw body.
    const code = status >= 300 && status < 400 ? "upstream_redirect"
      : status >= 500 && status < 600 ? "upstream_server" : "upstream_other";
    return reply(502, code);
  }
  let bytes;
  try {
    bytes = await readBounded(upstream, MAX_RESPONSE, signal);
    const parsed = JSON.parse(new TextDecoder("utf-8", {fatal: true}).decode(bytes));
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return reply(502, "schema");
  } catch (error) {
    return reply(502, error instanceof LimitError ? "size" : "response");
  }
  return new Response(bytes, {status: 200, headers: {
    "Content-Type": "application/json", "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff"
  }});
}

export default {
  async fetch(request, env) {
    const controller = new AbortController();
    let timer;
    try {
      return await Promise.race([
        relay(request, env, controller.signal),
        new Promise(resolve => {
          timer = setTimeout(() => {
            controller.abort();
            if (request.body && !request.body.locked) void request.body.cancel().catch(() => {});
            resolve(reply(504, "timeout"));
          }, DEADLINE_MS);
        })
      ]);
    } catch {
      return reply(502, "transport");
    } finally {
      clearTimeout(timer);
      controller.abort();
    }
  }
};
