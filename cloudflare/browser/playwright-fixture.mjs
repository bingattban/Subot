// Qualification only: no external pages, media downloads or user input.
const FIXTURE = '<!doctype html><title>Subot fixture</title><div id="root"></div><script>const v=document.createElement("video"); v.id="fixture-video"; v.preload="none"; document.getElementById("root").appendChild(v);</script>';

export async function qualifyPlaywright(launch, binding) {
  let browser, context;
  try {
    browser = await launch(binding, {guardrails: {allowedDomains: ["example.com"]}});
    context = await browser.newContext({serviceWorkers: "block"});
    await context.route("**/*", route => route.abort());
    const page = await context.newPage();
    await page.setContent(FIXTURE, {waitUntil: "domcontentloaded", timeout: 5000});
    const ready = await page.locator("#fixture-video").count();
    return ready === 1 && await page.title() === "Subot fixture";
  } catch {
    return false;
  } finally {
    if (context) await context.close().catch(() => {});
    if (browser) await browser.close().catch(() => {});
  }
}
