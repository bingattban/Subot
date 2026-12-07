// Browser Run metadata-only resolver for explicitly authorized public pages.
const TOKEN = /^[A-Za-z0-9_-]{32,256}$/;
const HOST = /^(?:[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?$/;
const MAX_BYTES = 4096;
const MAX_SOURCES = 8;
const enc = new TextEncoder();

function safeUrl(value) {
  if (typeof value !== "string" || value.length > 1024 ||
      /[\u0000-\u0020\u007f\\]/.test(value)) return null;
  try {
    const u = new URL(value);
    if (u.protocol !== "https:" || u.username || u.password || u.port ||
        u.search || u.hash || !HOST.test(u.hostname) ||
        /\.(local|internal|localhost|test|invalid|home\.arpa)$/.test(u.hostname) ||
        u.href !== value) return null;
    return u;
  } catch { return null; }
}

export function authorizedPage(value, setting) {
  const u = safeUrl(value);
  if (!u || typeof setting !== "string" || setting.length > 12000) return null;
  let allowed;
  try { allowed = JSON.parse(setting); } catch { return null; }
  if (!Array.isArray(allowed) || allowed.length > 10 ||
      !allowed.every(item => safeUrl(item))) return null;
  return allowed.includes(value) ? u : null;
}

export function sanitizeMedia(rows, origin) {
  const result = [];
  const seen = new Set();
  if (!Array.isArray(rows)) return result;
  for (const row of rows.slice(0, 32)) {
    if (!row || row.drm !== false) continue;
    const u = safeUrl(row.url);
    if (!u || u.origin !== origin ||
        !/\.(mp4|webm|m4a|mp3|m3u8)$/i.test(u.pathname) || seen.has(u.href)) continue;
    seen.add(u.href);
    const duration = typeof row.duration === "number" && Number.isFinite(row.duration) &&
      row.duration > 0 && row.duration <= 1e8 ? row.duration : null;
    const title = typeof row.title === "string" ? row.title.replace(/[\u0000-\u001f\u007f]/g, " ").slice(0, 180) : "";
    result.push({url: u.href, title, duration, format: u.pathname.split(".").pop().toLowerCase()});
    if (result.length === MAX_SOURCES) break;
  }
  return result;
}

function json(status, body) {
  return new Response(JSON.stringify(body), {status, headers: {
    "Content-Type": "application/json", "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff"
  }});
}

async function auth(request, secret) {
  if (typeof secret !== "string" || !TOKEN.test(secret)) return false;
  const supplied = request.headers.get("Authorization") || "";
  if (supplied.length > 300) return false;
  const [a,b] = await Promise.all([crypto.subtle.digest("SHA-256", enc.encode(supplied)),
    crypto.subtle.digest("SHA-256", enc.encode("Bearer " + secret))]);
  return crypto.subtle.timingSafeEqual(a,b);
}

async function bodyJson(request) {
  const reader = request.body?.getReader();
  if (!reader) throw Error("body");
  let size = 0;
  const decoder = new TextDecoder("utf-8", {fatal: true});
  let text = "";
  const deadline = Date.now() + 2000;
  try {
    for (;;) {
      let timer;
      const item = await Promise.race([reader.read(), new Promise((_, reject) => {
        timer = setTimeout(() => reject(Error("timeout")), Math.max(0, deadline - Date.now()));
      })]).finally(() => clearTimeout(timer));
      if (item.done) break;
      size += item.value.byteLength;
      if (size > MAX_BYTES) throw Error("size");
      text += decoder.decode(item.value, {stream: true});
    }
    return JSON.parse(text + decoder.decode());
  } finally {
    void reader.cancel().catch(() => {});
  }
}

export function makeWorker(launch) {
  return {async fetch(request, env) {
    const route = new URL(request.url);
    if (route.pathname !== "/v1/browser" || route.search) return json(404, {error:"route"});
    if (request.method !== "POST") return json(405, {error:"method"});
    if (!await auth(request, env.SUBOT_BROWSER_TOKEN)) return json(401, {error:"auth"});
    if (env.SUBOT_BROWSER_ENABLED !== "1" || !env.BROWSER) return json(503, {error:"disabled"});
    if ((request.headers.get("Content-Type") || "").split(";")[0].trim() !== "application/json")
      return json(415, {error:"type"});
    let payload;
    try { payload = await bodyJson(request); } catch { return json(400, {error:"body"}); }
    if (!payload || Object.keys(payload).length !== 1) return json(400, {error:"schema"});
    const target = authorizedPage(payload.url, env.SUBOT_BROWSER_PAGES);
    if (!target) return json(403, {error:"not_allowed"});
    let browser, timer, expired = false;
    const operation = async () => {
      browser = await launch(env.BROWSER, {guardrails: {allowedDomains: [target.hostname]}});
      if (expired) { await browser.close(); return json(504, {error:"timeout"}); }
      const page = await browser.newPage();
      await page.setBypassServiceWorker(true);
      await page.setRequestInterception(true);
      page.on("request", req => {
        try {
          const u = safeUrl(req.url());
          const permitted = u && u.origin === target.origin && req.method() === "GET" &&
            !req.redirectChain().length &&
            (!req.isNavigationRequest() || u.href === target.href) &&
            ["document", "script", "stylesheet", "xhr", "fetch"].includes(req.resourceType());
          void (permitted ? req.continue() : req.abort()).catch(() => {});
        } catch { void req.abort().catch(() => {}); }
      });
      const response = await page.goto(target.href, {waitUntil:"domcontentloaded", timeout:8000});
      if (!response || response.status() !== 200 || page.url() !== target.href ||
          response.headers()["cf-mitigated"]) return json(403, {error:"source_rejected"});
      // Read DOM metadata only; no clicking, playing, credentials or DRM.
      await page.waitForSelector("video", {timeout:2500}).catch(() => {});
      const rows = await page.evaluate(() => Array.from(document.querySelectorAll("video")).slice(0, 8).flatMap(video => {
        // The source is still unverified; never claim the absence of DRM
        // merely because mediaKeys has not yet been initialized.
        if (video.mediaKeys || video.hasAttribute("data-drm")) return [];
        const links = [video.currentSrc, video.src, ...Array.from(video.querySelectorAll("source")).slice(0,3).map(s=>s.src)];
        return links.filter(Boolean).map(url => ({url, duration:video.duration,
          title:video.getAttribute("title") || document.title, drm:false}));
      }).slice(0,32));
      if (page.url() !== target.href || expired) return json(403, {error:"source_changed"});
      return json(200, {candidates:sanitizeMedia(rows, target.origin), verified:false});
    };
    try {
      return await Promise.race([operation(), new Promise(resolve => {
        timer = setTimeout(() => { expired = true; resolve(json(504,{error:"timeout"})); }, 14000);
      })]);
    } catch { return json(502,{error:"browser"}); }
    finally {
      clearTimeout(timer);
      expired = true;
      if (browser) await browser.close().catch(() => {});
    }
  }};
}
