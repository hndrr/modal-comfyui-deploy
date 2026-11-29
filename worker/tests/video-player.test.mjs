import assert from "node:assert/strict";
import {test} from "node:test";
import {runInNewContext} from "node:vm";
import {playerHtml} from "../src/video-player.ts";
import {getMedia,VIDEO_PART_BYTES} from "../src/media.ts";

for(const route of ['legacy','copy','original'])
test(`MCP playback uses the ${route} route and repeated results preserve the video`,async()=>{
  const external=route==='copy';
  const handlers={},calls=[],messages=[],elements=Object.fromEntries(["video","span","button","a"].map(k=>[k,{hidden:true,
    pause(){},load(){},removeAttribute(k){delete this[k];}}]));
  const bytes=Buffer.alloc(4*1024*1024+9);bytes.write("ftyp",4);
  const info={prompt_id:"00000000-0000-4000-8000-000000000001",index:0,filename:"clip.mp4",mimeType:external ? "video/webm" : "video/mp4",
    size:bytes.length,url:external ? "https://media.example.test/media/11111111-1111-4111-8111-111111111111" : "https://split.example.com/view?filename=clip.mp4",delivery:"player",
    ...(external ? {delivery_ref:{media_id:"11111111-1111-4111-8111-111111111111",etag:'"copy-v2"'}} : route==='original' ? {delivery_route:'original'} : {})};
  let file,revoked=false;
  class BrowserURL extends URL{
    static createObjectURL(blob){file=blob;return "blob:video";}
    static revokeObjectURL(){revoked=true;}
  }
  const parent={postMessage:m=>messages.push(m)},win={openai:{async callTool(name,args){
    calls.push({name,args});const chunk=bytes.subarray(args.byte_offset,args.byte_offset+VIDEO_PART_BYTES);
    const next=args.byte_offset+chunk.length;
    return {content:[],structuredContent:{...info,...(!external?{delivery_route:'original'}:{}),delivery:next<bytes.length?"chunk":"inline",byte_offset:args.byte_offset,
      byte_length:chunk.length,next_offset:next<bytes.length?next:null},_meta:{"split/videoPart":chunk.toString("base64")}};
  }}};
  runInNewContext(playerHtml("https://split.example.com","https://media.example.test/media/").split("<script>")[1].split("</script>")[0],
    {window:win,parent,document:{querySelector:k=>elements[k],body:{scrollHeight:400}},URL:BrowserURL,Blob,Uint8Array,atob,
      setTimeout,clearTimeout,ResizeObserver:class{observe(){}},addEventListener:(n,f)=>handlers[n]=f});
  handlers["openai:set_globals"]({detail:{globals:{toolOutput:info}}});
  await new Promise(r=>setImmediate(r));
  assert.equal(elements.video.hidden,false);assert.equal(elements.video.src,"blob:video");
  assert.deepEqual(Buffer.from(await file.arrayBuffer()),bytes);
  assert.equal(file.type,info.mimeType);
  assert.equal(elements.a.href,info.url);
  if(external)assert.ok(calls.every(c=>c.args.delivery_ref===info.delivery_ref));
  else assert.ok(calls.slice(route==='legacy'?1:0).every(c=>c.args.delivery_route==='original'));
  assert.equal(calls.length,9);assert.ok(calls.every(c=>c.name==="read_video_part"));
  handlers["openai:set_globals"]({detail:{globals:{toolOutput:info}}});
  assert.equal(calls.length,9);assert.equal(revoked,false);assert.equal(elements.video.src,"blob:video");
  elements.video.onerror();assert.equal(elements.button.hidden,false);
  elements.button.onclick();await new Promise(r=>setImmediate(r));assert.equal(calls.length,18);
  assert.equal(elements.video.src,"blob:video");
  handlers.message({source:parent,origin:"https://host.example",data:{jsonrpc:"2.0",id:3,method:"ui/resource-teardown"}});
  assert.equal(revoked,true);assert.equal(elements.video.hidden,true);
});

test("HTTPS playback skips private chunks, including videos above the fallback memory limit",async()=>{
  const handlers={},calls=[],elements=Object.fromEntries(["video","span","button","a"].map(k=>[k,{hidden:true,
    pause(){},load(){},removeAttribute(k){delete this[k];}}]));
  const info={prompt_id:"00000000-0000-4000-8000-000000000001",index:0,filename:"clip.mp4",size:128*1024*1024+1,
    delivery:"player",url:"https://split.example.com/view?filename=clip.mp4"};
  runInNewContext(playerHtml("https://split.example.com").split("<script>")[1].split("</script>")[0],
    {window:{openai:{callTool:async name=>{calls.push(name);throw Error("unexpected chunk");}}},parent:{postMessage(){}},
      document:{querySelector:k=>elements[k],body:{scrollHeight:100}},URL,Blob,Uint8Array,atob,setTimeout,clearTimeout,
      ResizeObserver:class{observe(){}},addEventListener:(n,f)=>handlers[n]=f});
  handlers["openai:set_globals"]({detail:{globals:{toolOutput:info}}});
  elements.video.onloadeddata();assert.equal(elements.span.textContent,"clip.mp4");
  assert.equal(elements.video.src,"https://split.example.com/api/view?filename=clip.mp4");
  assert.equal(elements.video.hidden,false);assert.deepEqual(calls,[]);
  elements.video.onerror();await new Promise(r=>setImmediate(r));
  assert.match(elements.span.textContent,/128 MiB/);assert.deepEqual(calls,[]);
});

test("a mismatched private video response is rejected before it can play",async()=>{
  const handlers={},elements=Object.fromEntries(["video","span","button","a"].map(k=>[k,{hidden:true,
    pause(){},load(){},removeAttribute(k){delete this[k];}}]));
  const info={prompt_id:"00000000-0000-4000-8000-000000000001",index:0,filename:"clip.mp4",size:20,delivery:"player"};
  runInNewContext(playerHtml("https://split.example.com").split("<script>")[1].split("</script>")[0],
    {window:{openai:{callTool:async()=>({structuredContent:{...info,index:1}})}},parent:{postMessage(){}},
      document:{querySelector:k=>elements[k],body:{scrollHeight:100}},URL,Blob,Uint8Array,atob,setTimeout,clearTimeout,
      ResizeObserver:class{observe(){}},addEventListener:(n,f)=>handlers[n]=f});
  handlers["openai:set_globals"]({detail:{globals:{toolOutput:info}}});
  await new Promise(r=>setImmediate(r));
  assert.equal(elements.video.src,undefined);assert.equal(elements.button.hidden,false);
  assert.match(elements.span.textContent,/指定した動画/);
});

for (const size of [VIDEO_PART_BYTES+1,4*1024*1024,9000000])
test(`a range-ignoring upstream keeps a ${size}-byte video playable without private chunk retries`,async()=>{
  const id="00000000-0000-4000-8000-000000000001",origin="https://split.example.com";
  const bytes=size<=4*1024*1024 ? Buffer.alloc(size) : null;
  bytes?.write("ftyp",4);
  const result=await getMedia("video",async path=>path.startsWith("/history/") ?
    Response.json({[id]:{status:{status_str:"success",completed:true},outputs:{"1":{video:[{filename:"clip.mp4",type:"output"}]}}}}) :
    new Response(bytes,{status:200,headers:{"Content-Length":String(size)}}),origin,{prompt_id:id});
  assert.equal(result.structuredContent.delivery,"link");assert.equal(result.structuredContent.size,bytes?.length);
  const handlers={},calls=[],elements=Object.fromEntries(["video","span","button","a"].map(k=>[k,{hidden:true,
    pause(){},load(){},removeAttribute(k){delete this[k];}}]));
  runInNewContext(playerHtml(origin).split("<script>")[1].split("</script>")[0],
    {window:{openai:{callTool:async(name)=>{calls.push(name);return {isError:true};}}},parent:{postMessage(){}},
      document:{querySelector:k=>elements[k],body:{scrollHeight:100}},URL,Blob,Uint8Array,atob,setTimeout,clearTimeout,
      ResizeObserver:class{observe(){}},addEventListener:(n,f)=>handlers[n]=f});
  handlers["openai:set_globals"]({detail:{globals:{toolOutput:result.structuredContent}}});
  await new Promise(r=>setImmediate(r));
  assert.deepEqual(calls,[]);assert.equal(elements.video.hidden,false);
  assert.equal(elements.video.src,"https://split.example.com/api/view?type=output&filename=clip.mp4&subfolder=");
  elements.video.onloadeddata();assert.equal(elements.span.textContent,"clip.mp4");
  elements.video.onerror();assert.equal(elements.button.hidden,true);
  assert.match(elements.span.textContent,/保存ページ/);assert.doesNotMatch(elements.span.textContent,/128 MiB/);
  assert.equal(elements.a.hidden,false);assert.deepEqual(calls,[]);
});

function directReview(callTool) {
  const elements=new Map(), handlers={};
  function element(id) {
    if (!elements.has(id)) elements.set(id,{
      hidden:true, addEventListener(){}, append(){}, before(){}, replaceChildren(){}, setAttribute(){},
      classList:{toggle(){}}, getContext:()=>({setTransform(){},clearRect(){}}),
      pause(){}, load(){}, removeAttribute(name){delete this[name];},
    });
    return elements.get(id);
  }
  const document={querySelector:element,getElementById:element,createElement:element,body:{scrollHeight:100}};
  runInNewContext(playerHtml("https://split.example.com",undefined,true).split("<script>")[1].split("</script>")[0],{
    window:{openai:{callTool}}, parent:{postMessage(){}}, document, URL, devicePixelRatio:1,
    ResizeObserver:class{observe(){}}, addEventListener:(name,handler)=>handlers[name]=handler,
  });
  return {video:element("video"),editor:element("rl"),label:element("span"),
    render:info=>handlers["openai:set_globals"]({detail:{globals:{toolOutput:info}}})};
}
const originalReview={prompt_id:"00000000-0000-4000-8000-000000000001",index:0,filename:"clip.mp4",
  url:"https://split.example.com/view?filename=clip.mp4",etag:'"v1"',delivery:"link"};

for(const delivery of ["link","player"])
test(`a replaced ${delivery} video closes the old annotation editor until a fresh result arrives`,async()=>{
  const info={...originalReview,delivery,...(delivery==="player"?{size:128*1024*1024+1,output_index:4}:{})};
  const updated={...info,etag:'"v2"'}, calls=[];
  const widget=directReview(async(name,args)=>{calls.push([name,{...args}]);return {structuredContent:updated};});
  widget.render(info);
  assert.equal(new URL(widget.video.src).searchParams.get("split_review_version"),info.etag);
  assert.equal(widget.editor.hidden,false);
  await widget.video.onerror();
  assert.deepEqual(calls,[["open_split_video_review",{prompt_id:info.prompt_id,
    ...(info.output_index===undefined?{index:0}:{output_index:4})}]]);
  assert.match(widget.label.textContent,/版が変わりました。赤入れを開き直してください/);
  assert.equal(widget.editor.hidden,true);
  widget.render(info);
  assert.equal(widget.editor.hidden,true);
  widget.render(updated);
  assert.equal(widget.editor.hidden,false);
  assert.equal(new URL(widget.video.src).searchParams.get("split_review_version"),updated.etag);
});

for (const order of ["before", "after"])
test(`a same-version host notification ${order} the recheck reply does not restart playback`,async()=>{
  const reply=Promise.withResolvers();
  let loads=0,checks=0;
  const widget=directReview(()=>{checks++;return reply.promise;});
  widget.video.load=()=>{loads++;};
  const initial={...originalReview,review_open_id:"first-open"};
  const verified={...initial,review_open_id:"internal-recheck"};
  widget.render(initial);
  const checking=widget.video.onerror();
  if (order==="before") widget.render(verified);
  reply.resolve({structuredContent:verified});
  await checking;
  if (order==="after") widget.render(verified);
  await widget.video.onerror?.();
  assert.equal(loads,1);
  assert.equal(checks,1);
  assert.equal(widget.editor.hidden,false);
  assert.equal(widget.editor.inert,false);
  assert.match(widget.label.textContent,/保存ページ/);
});

for (const savedId of [undefined, "first-open"])
test(`a failed version check suppresses replay of a ${savedId ? "current" : "legacy"} result until a verified open`,async()=>{
  const widget=directReview(async()=>{throw Error("Split is unavailable");});
  const saved={...originalReview,review_open_id:savedId};
  widget.render(saved);
  await widget.video.onerror();
  widget.render({...saved});
  assert.equal(widget.editor.hidden,true);
  assert.equal(widget.video.src,undefined);
  assert.match(widget.label.textContent,/版を確認できません。赤入れを開き直してください/);

  const reopened={...originalReview,review_open_id:"fresh-open"};
  widget.render(reopened);
  assert.equal(widget.editor.hidden,false);
  assert.equal(new URL(widget.video.src).searchParams.get("split_review_version"),saved.etag);
  const handler=widget.video.onerror;
  widget.render({...saved});
  widget.render({...reopened});
  assert.equal(widget.video.onerror,handler);
  assert.equal(widget.editor.hidden,false);
});

test("an old playback check finishing after a video switch cannot close the new editor",async()=>{
  let finish;
  const widget=directReview(()=>new Promise(resolve=>{finish=resolve;}));
  widget.render(originalReview);
  const pending=widget.video.onerror();
  const updated={...originalReview,etag:'"v2"'};
  widget.render(updated);
  finish({structuredContent:updated});
  await pending;
  assert.equal(widget.editor.hidden,false);
  assert.equal(new URL(widget.video.src).searchParams.get("split_review_version"),updated.etag);
});
