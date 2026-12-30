import assert from "node:assert/strict";
import {test} from "node:test";
import {asDedicatedJob,call,clearInputPages} from "../dashboard/host.ts";

test("input pages share in-flight reads, expire and refresh after writes or failures",async t=>{
  let now=0,reads=0,fail=false,complete=false;
  t.mock.method(Date,"now",()=>now);
  globalThis.window={openai:{async callTool(name){
    if(name==="upload_media")return {content:[{type:"text",text:JSON.stringify({complete})}]};
    if(name!=="list_inputs")return {content:[]};
    reads++;
    if(fail)return {isError:true,content:[{type:"text",text:"unavailable"}]};
    return {structuredContent:{items:[{filename:reads+".wav"}]}};
  }}};
  t.after(()=>{delete globalThis.window;clearInputPages()});
  const list=(opts={})=>call("list_inputs",{limit:32,...opts});
  await Promise.all([list(),list({offset:0,query:""})]);
  await list();
  assert.equal(reads,1);
  for(const args of [{offset:32},{kind:"video"},{query:"a"},{limit:100}])await list(args);
  assert.equal(reads,5);
  now+=30001;
  await list();
  assert.equal(reads,6);
  await call("reuse_output",{});
  await list();
  assert.equal(reads,7);
  const resume={upload_id:"a".repeat(64),filename:"clip.wav"};
  await call("upload_media",resume);
  await list();
  assert.equal(reads,7);
  // A retry can get a completed receipt from the status call, without a finish request.
  complete=true;
  await call("upload_media",resume);
  await list();
  assert.equal(reads,8);
  await call("upload_media",{total_bytes:10});
  fail=true;
  await assert.rejects(list(),/unavailable/);
  fail=false;
  await list();
  assert.equal(reads,10);
});

test("edit workflow recognizes dedicated jobs by tool and arguments even with a null workflow",()=>{
  for(const [backend,tool] of [["voice","synthesize_speech"],["stems","separate_stems"]]){
    const payload={tool,arguments:{filename:"ref.wav"},note:"Resubmit with "+tool};
    assert.deepEqual(asDedicatedJob({backend,workflow:null,...payload}),payload);
  }
  assert.equal(asDedicatedJob({backend:"music",arguments:{}}),null);
  assert.equal(asDedicatedJob({tool:"synthesize_speech",arguments:[]}),null);
  assert.equal(asDedicatedJob({workflow:{nodes:[]}}),null);
});
