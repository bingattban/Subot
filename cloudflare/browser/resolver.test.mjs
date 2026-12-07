import {test} from "node:test";
import assert from "node:assert/strict";
import {webcrypto, timingSafeEqual} from "node:crypto";
import {authorizedPage, sanitizeMedia, makeWorker} from "./resolver.mjs";

Object.defineProperty(globalThis,"crypto",{configurable:true,value:{subtle:{
  digest:webcrypto.subtle.digest.bind(webcrypto.subtle),
  timingSafeEqual:(a,b)=>timingSafeEqual(Buffer.from(a),Buffer.from(b))
}}});
const target="https://example.com/video";
const env={SUBOT_BROWSER_TOKEN:"x".repeat(32),SUBOT_BROWSER_ENABLED:"1",
  SUBOT_BROWSER_PAGES:JSON.stringify([target]),BROWSER:{}};
function request(url=target, token=env.SUBOT_BROWSER_TOKEN) {
  return new Request("https://subot.example.workers.dev/v1/browser",{
    method:"POST",headers:{"Authorization":"Bearer "+token,"Content-Type":"application/json"},
    body:JSON.stringify({url})
  });
}
test("exact explicit HTTPS page only",()=>{
  assert.equal(authorizedPage(target,env.SUBOT_BROWSER_PAGES).href,target);
  for(const url of ["http://example.com/video",target+"?token=x",target+"#fragment",
    "https://localhost/video","https://127.0.0.1/video","https://example.com/other",
    "https://example.com.evil.com/video","https://user@example.com/video"])
    assert.equal(authorizedPage(url,env.SUBOT_BROWSER_PAGES),null);
  assert.equal(authorizedPage(target,"[]"),null);
});
test("bounded same-origin media hints, no credentials, duplicates or known DRM",()=>{
  const good={url:"https://example.com/movie.mp4",title:"Film",duration:40,drm:false};
  const rows=[good,good,{...good,url:"https://other.com/movie.mp4"},{...good,drm:true},
    {...good,url:good.url+"?sig=secret"},{...good,url:"https://example.com/movie2.webm",duration:Infinity}];
  assert.deepEqual(sanitizeMedia(rows,"https://example.com"),[
    {url:good.url,title:"Film",duration:40,format:"mp4"},
    {url:"https://example.com/movie2.webm",title:"Film",duration:null,format:"webm"}
  ]);
  assert.equal(sanitizeMedia(Array.from({length:20},(_,i)=>({...good,url:"https://example.com/"+i+".mp4"})),"https://example.com").length,8);
});
test("disabled unauthorized or unapproved never launches browser",async()=>{
  let count=0;
  const worker=makeWorker(async()=>{count++;throw Error("unexpected");});
  for(const [req,settings,status] of [
    [request(target,"wrong"),env,401],[request(),{...env,SUBOT_BROWSER_ENABLED:"0"},503],
    [request("https://example.com/other"),env,403]
  ]) assert.equal((await worker.fetch(req,settings)).status,status);
  assert.equal(count,0);
});
test("guardrails, successful metadata, close and rejection of blocked pages",async()=>{
  let closed=0, status=200, listener;
  const page={
    setBypassServiceWorker:async value=>assert.equal(value,true),
    setRequestInterception:async value=>assert.equal(value,true),
    on:(event,cb)=>{assert.equal(event,"request");listener=cb;},
    goto:async url=>{assert.equal(url,target);return {status:()=>status,headers:()=>({})};},
    url:()=>target,waitForSelector:async()=>{},
    evaluate:async()=>[{url:"https://example.com/movie.mp4",title:"Film",duration:30,drm:false}]
  };
  const worker=makeWorker(async(binding,options)=>{
    assert.equal(binding,env.BROWSER);
    assert.deepEqual(options.guardrails,{allowedDomains:["example.com"]});
    return {newPage:async()=>page,close:async()=>{closed++;}};
  });
  const result=await worker.fetch(request(),env);
  assert.equal(result.status,200);
  assert.equal((await result.json()).verified,false);
  assert.equal(result.headers.get("Cache-Control"),"no-store");
  let blocked=0,allowed=0;
  for(const [url,method,type,redirect] of [[target,"GET","document",false],
    ["https://other.com/x","GET","script",false],[target,"POST","document",false],
    [target,"GET","document",true],["https://example.com/movie.mp4","GET","media",false]]) {
    listener({url:()=>url,method:()=>method,resourceType:()=>type,redirectChain:()=>redirect?[{}]:[],
      isNavigationRequest:()=>type==="document",continue:async()=>{allowed++;},abort:async()=>{blocked++;}});
  }
  assert.equal(allowed,1);assert.equal(blocked,4);
  status=403;
  assert.equal((await worker.fetch(request(),env)).status,403);
  assert.equal(closed,2);
});
