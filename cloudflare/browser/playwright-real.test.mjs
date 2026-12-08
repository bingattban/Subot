// Real Chromium qualification, CI only. No external pages or media.
import {test} from "node:test";
import assert from "node:assert/strict";
import {createServer} from "node:http";
import {once} from "node:events";
import {chromium} from "playwright";
import {qualifyPlaywright} from "./playwright-fixture.mjs";

test("real Chromium executes the fixed JS fixture and blocks network", {timeout:60000}, async () => {
  let hits=0, browser, context, routeInstalled=false, blocked=false, contextClosed=false;
  let phase="launch", probeError;
  let markAborted;
  const aborted=new Promise(resolve=>{markAborted=resolve;});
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
    const launch=async(actual,options)=>{
      assert.equal(actual,binding);
      assert.deepEqual(options.guardrails,{allowedDomains:["example.com"]});
      // Local Chromium does not implement Cloudflare's guardrails.
      browser=await chromium.launch({headless:true,timeout:20000});
      phase="context";
      return {
        async newContext(options) {
          context=await browser.newContext(options);
          context.on("close",()=>{contextClosed=true;});
          phase="route";
          return {
            async route(pattern,handler) {
              await context.route(pattern,async route=>{
                const isProbe=route.request().url()===probe;
                await handler(route);
                if(isProbe) {blocked=true;markAborted();}
              });
              routeInstalled=true;
            },
            async newPage(){
              phase="network probe";
              let probePage;
              try {
                assert.equal(routeInstalled,true);
                probePage=await context.newPage();
                // A navigation error alone is not proof of interception.
                await assert.rejects(probePage.goto(probe,{timeout:5000}),
                  /net::ERR_FAILED|net::ERR_ABORTED|net::ERR_BLOCKED_BY_CLIENT/);
                let timer;
                try {
                  await Promise.race([aborted,new Promise((_,reject)=>{
                    timer=setTimeout(()=>reject(Error("Probe route was not aborted")),5000);
                  })]);
                } finally {clearTimeout(timer);}
                assert.equal(blocked,true);
                assert.equal(hits,0);
              } catch(error) {
                probeError=error;
                throw error;
              } finally {
                if(probePage) await probePage.close();
              }
              // An aborted navigation can leave Chromium on an error page.
              // Run the DOM fixture on a fresh page in the same routed context.
              phase="fresh DOM fixture";
              return context.newPage();
            },
            close:()=>context.close(),
          };
        },
        close:()=>browser.close(),
      };
    };
    const qualified=await qualifyPlaywright(launch,binding);
    if(probeError) throw probeError;
    assert.equal(qualified,true,"Qualification failed at: "+phase);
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
