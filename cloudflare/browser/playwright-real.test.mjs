// Real Chromium qualification, CI only. No external pages or media.
import {test} from "node:test";
import assert from "node:assert/strict";
import {createServer} from "node:http";
import {once} from "node:events";
import {chromium} from "playwright";
import {qualifyPlaywright} from "./playwright-fixture.mjs";

test("real Chromium executes the fixed JS fixture and blocks network", {timeout:60000}, async () => {
  let hits=0, browser, context, routeInstalled=false, blocked=false, contextClosed=false;
  const server=createServer((_req,res)=>{
    hits++;
    res.writeHead(200,{"Content-Type":"text/plain","Access-Control-Allow-Origin":"*"});
    res.end("unexpected network");
  });
  server.listen(0,"127.0.0.1");
  await once(server,"listening");
  const probe="http://127.0.0.1:"+server.address().port+"/fixture";
  const binding={};
  try {
    const launch=async (actual,options)=>{
      assert.equal(actual,binding);
      assert.deepEqual(options.guardrails,{allowedDomains:["example.com"]});
      // Local Chromium does not implement Cloudflare's guardrails. Exercise
      // the actual common Playwright context/page APIs, not a fake DOM.
      browser=await chromium.launch({headless:true,timeout:20000});
      return {
        async newContext(options) {
          context=await browser.newContext(options);
          context.on("close",()=>{contextClosed=true;});
          return {
            async route(pattern,handler) {
              await context.route(pattern,async route=>{
                if(route.request().url()===probe) blocked=true;
                await handler(route);
              });
              routeInstalled=true;
            },
            async newPage(){
              assert.equal(routeInstalled,true);
              const page=await context.newPage();
              return {
                async setContent(html,options){
                  await page.setContent(html,options);
                  // A real navigation toward a controlled loopback server
                  // must fail at interception before the server sees a request.
                  const failed=page.waitForEvent("requestfailed",{
                    predicate:req=>req.url()===probe,timeout:5000
                  });
                  const navigation=page.goto(probe,{timeout:5000}).then(()=>false,()=>true);
                  const [request,rejected]=await Promise.all([failed,navigation]);
                  assert.equal(request.url(),probe);
                  assert.equal(rejected,true);
                  assert.equal(blocked,true);
                  assert.equal(hits,0);
                  // Restore the generated page after the aborted navigation.
                  await page.setContent(html,options);
                },
                locator:selector=>page.locator(selector),
                title:()=>page.title(),
              };
            },
            close:()=>context.close(),
          };
        },
        close:()=>browser.close(),
      };
    };
    assert.equal(await qualifyPlaywright(launch,binding),true);
    assert.equal(blocked,true);
    assert.equal(hits,0);
    assert.equal(contextClosed,true);
    assert.equal(browser.isConnected(),false);
  } finally {
    if(context&&!contextClosed) await context.close().catch(()=>{});
    if(browser?.isConnected()) await browser.close().catch(()=>{});
    await new Promise(resolve=>server.close(resolve));
  }
});
