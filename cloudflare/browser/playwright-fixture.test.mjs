import {test} from "node:test";
import assert from "node:assert/strict";
import {qualifyPlaywright} from "./playwright-fixture.mjs";

function fixture({broken=false}={}) {
  const events=[];
  let route;
  const page={
    async setContent(html,options) {
      assert.match(html,/fixture-video/);
      assert.equal(html.includes("src="),false);
      assert.equal(options.timeout,5000);
      events.push("content");
      if (broken) throw Error("synthetic");
    },
    locator(id) {
      assert.equal(id,"#fixture-video");
      return {count:async()=>1};
    },
    title:async()=>"Subot fixture",
  };
  const context={
    async route(pattern,callback) {assert.equal(pattern,"**/*");route=callback;events.push("route");},
    async newPage() {
      assert.equal(events.at(-1),"route");
      await route({abort:async()=>events.push("blocked")});
      return page;
    },
    async close() {events.push("context-close");},
  };
  const binding={};
  const launch=async(value,options)=>{
    assert.equal(value,binding);
    assert.deepEqual(options.guardrails,{allowedDomains:["example.com"]});
    return {
      async newContext(options) {
        assert.deepEqual(options,{serviceWorkers:"block"});
        return context;
      },
      async close(){events.push("browser-close");},
    };
  };
  return {binding,launch,events};
}

test("qualification blocks all network and observes only generated DOM",async()=>{
  const {binding,launch,events}=fixture();
  assert.equal(await qualifyPlaywright(launch,binding),true);
  assert.deepEqual(events,["route","blocked","content","context-close","browser-close"]);
});

test("qualification fails closed and closes context and browser",async()=>{
  const {binding,launch,events}=fixture({broken:true});
  assert.equal(await qualifyPlaywright(launch,binding),false);
  assert.deepEqual(events.slice(-2),["context-close","browser-close"]);
});
