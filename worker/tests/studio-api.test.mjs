import assert from "node:assert/strict";
import { test } from "node:test";
import { exportJWK, generateKeyPair, SignJWT } from "jose";
import worker from "../src/index.ts";
import {AiBudget, DAILY_NEURONS} from "../src/ai-budget.ts";

const team = "https://studio-test.cloudflareaccess.com", host = "split.example.com", origin = "https://split.modal.run";
const env = {TEAM_DOMAIN:team, POLICY_AUD:"browser", MODAL_KEY:"key", MODAL_SECRET:"secret",
  MODAL_ORIGINS:JSON.stringify({[host]:origin, "models.example.com":"https://models.modal.run"}),
  SPLIT_STUDIO_API:JSON.stringify({client_ids:["studio.access"]}),
  SPLIT_REMOTE_MCP:JSON.stringify({hostname:"mcp.example.com", split_hostname:host, origin, audience:"oauth", owner_email:"owner@example.com"})};

// The Worker caches the team's JWKS per isolate, so both tests share one key.
const {privateKey, publicKey} = await generateKeyPair("RS256");
const SD = "12345678-2222-4333-8444-555555555555", TELA = "11111111-2222-4333-8444-555555555555", COMFY = "99999999-2222-4333-8444-555555555555";
const jwk = {...await exportJWK(publicKey), kid:"studio"};
const EXPIRED = "11111111-2222-4333-8444-555555555558";
const SPEAKER = "11111111-2222-4333-8444-555555555559";
const ASR = "11111111-2222-4333-8444-555555555557";
const STEMS = "11111111-2222-4333-8444-555555555556";

async function setup(t, bindings={}) {
  const sign = claims => new SignJWT({type:"app", ...claims}).setProtectedHeader({alg:"RS256", kid:jwk.kid})
    .setIssuer(team).setAudience("browser").setExpirationTime("5m").sign(privateKey);
  const hits = [];
  const projects = new Map();
  t.mock.method(globalThis, "fetch", async r => {
    if (r === team + "/cdn-cgi/access/certs") return Response.json({keys:[jwk]});
    hits.push(r);
    const path = new URL(r.url).pathname;
    if (path === "/v1/split/media") {
      if (new URL(r.url).searchParams.get("offset")==="1")return new Response("unavailable",{status:503});
      return Response.json({items:[{media_id:COMFY,prompt_id:TELA,output_index:0,filename:"clip.mp4",kind:"video",created:123,thumbnail:1,private:"omit"}],next_offset:null});
    }
    if (path === "/v1/split/media/"+COMFY+"/content")
      return new Response("mp4",{status:206,headers:{"Content-Type":"video/mp4","Content-Range":"bytes 0-2/10","Set-Cookie":"leak=1"}});
    if (["/models/loras","/models/refmods","/models/model_patches","/models/latent_upscale_models","/models/controlnet","/models/dials"].includes(path)) return Response.json(["example.safetensors"]);
    if (path === "/split/startup") return Response.json({ready:true, failed:false});
    if (path === "/_remote_mcp/sdcpp") return Response.json({prompt_id:SD, number:1, gpu:"L40S", backend:"sdcpp"});
    if (path === "/_remote_mcp/music") return Response.json({prompt_id:TELA, number:1, gpu:"L4", backend:"music"});
    if (path === "/_remote_mcp/stems") return Response.json({prompt_id:STEMS, number:2, gpu:"L4", backend:"stems"});
    if (["/_remote_mcp/speech","/_remote_mcp/voice_conversion"].includes(path))
      return Response.json({prompt_id:TELA, number:1, gpu:"L4", backend:"voice"});
    if (path === "/_remote_mcp/speaker") return Response.json({prompt_id:SPEAKER, gpu:"CPU", backend:"voice"});
    if (path === "/_remote_mcp/transcription") return Response.json({prompt_id:ASR, gpu:"CPU", backend:"voice"});
    if (path === "/_remote_mcp/progress") {
      const {prompt_id}=await r.clone().json();
      if (prompt_id===SPEAKER) return Response.json({prompt_id,status:"completed",speaker_file:"saved.voice.gguf"});
      if (prompt_id===EXPIRED) return Response.json({prompt_id,status:"completed",transcript_expired:true});
      if (prompt_id===ASR)
        return Response.json({prompt_id:ASR,status:"completed",transcript:{text:"",segments:[],tokens:[]}});
      return Response.json({prompt_id:STEMS,status:"completed"});
    }
    if (path === "/outputs/"+TELA) return Response.json({items:[{index:0,filename:"current.mp4"}]});
    if (path === "/outputs/"+COMFY) return Response.json({error:"History expired"}, {status:404});
    if (path === "/_remote_mcp/studio") {
      const data=await r.clone().json();
      if(data.action==="save")projects.set(data.id,data.project);
      if(data.action==="load"&&projects.has(data.id))return Response.json({id:data.id,...projects.get(data.id)});
      if(data.action==="projects")return Response.json({items:[]});
      if(data.action==="library"&&data.kind==="video")return Response.json({error:"This client requires split mode."},{status:409});
      if(data.action==="library"&&data.kind==="image")return new Response("Invalid query",{status:400});
      if(data.action==="output")return Response.json({filename:"take.wav",subfolder:"saved"});
      if(data.action==="scenes_status")return Response.json({enabled:true});
      if(data.action==="scenes")return data.filename==="slow.mp4"
        ?Response.json({error:"Timed out"},{status:504}):Response.json({cuts:[1,2]});
      return Response.json(data);
    }
    if (path === "/_remote_mcp/h3" || path === "/_remote_mcp/magi2" || path === "/_remote_mcp/ideogram") return Response.json({prompt_id:TELA, number:1, gpu:"RTX-PRO-6000", backend:"tela"});
    if (path === "/_remote_mcp/operations") {
      const {name, arguments:args} = await r.clone().json();
      if (name === "list_inputs") return Response.json({items:[],kind:args.kind});
      if (name === "inspect_media") return Response.json({...args,video_frames_24:96,video_duration_seconds:4});
      if (name === "get_job_workflow" && args.prompt_id===SD) return Response.json({tool:"generate_sdcpp",workflow:null});
      if (name === "get_job_workflow" && args.prompt_id===STEMS) return Response.json({tool:"separate_stems",workflow:null});
      if (name === "list_outputs" && args.prompt_id===STEMS)
        return Response.json({items:["vocals","instrumental"].map((part,index)=>({part,index,kind:"audio",filename:part+".wav"}))});
      if (name === "get_job_workflow") return Response.json(args.prompt_id === TELA ? {tool:"generate_h3", workflow:null} : {workflow:{"1":{class_type:"KSampler"}}});
      if (name === "list_outputs") return args.prompt_id === COMFY
        ? Response.json({error:"Media storage temporarily unavailable; retry the read"}, {status:503})
        : Response.json({items:[{index:0, filename:"h3_fl2va.mp4", subfolder:"", kind:"video"}], next_offset:null, total:1});
    }
    if (path === "/view") {
      if (r.headers.get("Range") === "bytes=0-") throw new TypeError("network connection lost");
      if (r.headers.get("Range") === "bytes=5-") return Response.json({error:"Media storage temporarily unavailable; retry the read"}, {status:503});
      if (r.headers.get("Range") === "bytes=9-") return new Response("gone", {status:404});
      return new Response("mp4", {status:206, headers:{"Content-Type":"video/mp4", "Content-Range":"bytes 0-2/10", "Set-Cookie":"leak=1"}});
    }
    if (path === "/_remote_mcp/media") {
      const q = new URL(r.url).searchParams;
      if (q.get("name") === "slow-start.png" && hits.filter(hit => hit.url === r.url).length === 1)
        throw new DOMException("The operation timed out", "TimeoutError");
      if (q.get("name") === "cold.png") return new Response("starting", {status:503});
      if (q.get("name") === "broken.png") return Response.json({error:"failed", startup:{ready:false, failed:true}}, {status:503});
      if (q.get("op") === "status" && q.get("name").length > 220) return new Response("Invalid filename", {status:400});
      if (q.get("op") === "finish" && q.get("total") === "0") return new Response("Invalid size", {status:400});
      return Response.json({upload_id:q.get("id"), next_offset:0, complete:false});
    }
    if (path === "/_remote_mcp/cancel") return Response.json({prompt_id:(await r.clone().json()).prompt_id, status:"cancel_requested"});
    return new Response("ok");
  });
  const call = (path, token, init = {}) => worker.fetch(new Request("https://" + host + path,
    {...init, headers:{"CF-Access-Jwt-Assertion":token, ...init.headers}}), {...env,...bindings});
  return {sign, hits, call};
}

test("a Studio service token reaches only the Studio API on the split host", async t => {
  const {sign, hits, call} = await setup(t);
  const service = await sign({sub:"", common_name:"studio.access"});
  const unknown = await sign({sub:"", common_name:"other.access"});
  for (const path of ["/studio", "/studio/app.js", "/studio/api/v1/models/refmods", "/object_info", "/api/prompt", "/mcp-approvals/x", "/split/mode"])
    assert.equal((await call(path, service)).status, 403, path);
  assert.equal((await worker.fetch(new Request("https://models.example.com/studio/api/v1/jobs",
    {headers:{"CF-Access-Jwt-Assertion":service}}), env)).status, 403);
  assert.equal((await call("/studio/api/v1/jobs", unknown)).status, 403);
  assert.equal(hits.length, 0);

  const edit = {mode:"fl2va", prompt:"a cat", canvas:"scene.mp4", mask:"mask.png", facefix:true, refmods:["cat.safetensors"],
    sampler:"res_2s", quant:{text:"int4",vae_video_dec:"fp16"}, audio:"forced", refs:["voice.wav",{filename:"style.png",size:"match",prompt_only:true}],
    audio_window:{start_ms:0,end_ms:1200}};
  const response = await call("/studio/api/v1/jobs/h3", service, {method:"POST",
    headers:{"Content-Type":"application/json", "X-Split-Remote-Tool":"forged", "Idempotency-Key":"forged", "CF-Access-Client-Secret":"edge-only"},
    body:JSON.stringify({request_id:"studio-1", ...edit})});
  assert.equal(response.status, 200);
  assert.equal((await response.json()).prompt_id, TELA);
  const submit = hits.find(r => r.url === origin + "/_remote_mcp/h3");
  assert.equal(submit.headers.get("Idempotency-Key"), "remote-mcp:studio-1");
  assert.equal(submit.headers.get("X-Split-Remote-Tool"), "1");
  assert.equal(submit.headers.get("X-Modal-Execution-Mode"), "split");
  assert.equal(submit.headers.get("Modal-Secret"), "secret");
  for (const name of ["CF-Access-Jwt-Assertion", "CF-Access-Client-Secret"]) assert.equal(submit.headers.get(name), null);
  assert.deepEqual(await submit.json(), edit);

  const magi = {prompt:"figure_1 crosses the bridge",refs:["actor.png","rain.wav"],fps:12.5};
  const video = await call("/studio/api/v1/jobs/magi2", service, {method:"POST",
    body:JSON.stringify({request_id:"studio-magi2",...magi})});
  assert.equal(video.status,200);
  const render = hits.find(r=>r.url===origin+"/_remote_mcp/magi2");
  assert.equal(render.headers.get("Idempotency-Key"),"remote-mcp:studio-magi2");
  assert.deepEqual(await render.json(),magi);

  const patch = {prompt:"A red scarf",canvas:"photo.png",mask:"area.png",denoise:0.85};
  const image = await call("/studio/api/v1/jobs/ideogram", service, {method:"POST",
    body:JSON.stringify({request_id:"studio-ideogram",...patch})});
  assert.equal(image.status,200);
  assert.deepEqual(await hits.find(r=>r.url===origin+"/_remote_mcp/ideogram").json(),patch);
});

test("retired Studio pages return 404 and the API still requires authorized same-origin writes", async t => {
  const {sign, hits, call} = await setup(t);
  const owner = await sign({sub:"user", email:"Owner@example.com"}), other = await sign({sub:"user", email:"another@example.com"});
  assert.equal((await call("/studio", other)).status, 403);
  assert.equal((await call("/studio/api/v1/jobs", other)).status, 403);
  for (const path of ["/studio", "/studio/", "/studio/app.js", "/studio/app.css"]) {
    assert.equal((await call(path,owner)).status,404,path);
  }
  assert.equal(hits.length,0);
  const body = JSON.stringify({request_id:"studio-2", mode:"image", prompt:"a cat"});
  for (const headers of [{}, {Origin:"https://evil.example"}, {Origin:"null"}])
    assert.equal((await call("/studio/api/v1/jobs/h3", owner, {method:"POST", headers, body})).status, 403);
  assert.equal(hits.length, 0);
  assert.equal((await call("/studio/api/v1/jobs/h3", owner, {method:"POST", headers:{Origin:"https://" + host}, body})).status, 200);
});

test("only the owner can explicitly request cuts for an uploaded video",async t=>{
  const {sign,hits,call}=await setup(t);
  const owner=await sign({sub:"user",email:"owner@example.com"});
  const path="/studio/api/v1/inputs/scenes";
  const post=(filename,request_id=TELA)=>({method:"POST",headers:{Origin:"https://"+host},body:JSON.stringify({filename,request_id})});
  for(const token of ["",await sign({sub:"",common_name:"studio.access"}),await sign({sub:"x",email:"other@example.com"})]){
    assert.equal((await call(path,token)).status,403);
    assert.equal((await call(path,token,post("file.mp4"))).status,403);
  }
  for(const file of ["../bad.mp4","https://example.com/movie.mp4","file.m3u8","a.mp3","file:movie.mp4"])
    assert.equal((await call(path,owner,post(file))).status,400);
  assert.equal((await call(path,owner,post("ok.mp4","bad"))).status,400);
  assert.equal(hits.length,0);
  assert.deepEqual(await (await call(path,owner)).json(),{enabled:true});
  assert.deepEqual(await hits.at(-1).json(),{action:"scenes_status"});
  assert.deepEqual(await (await call(path,owner,post("clip.mp4"))).json(),{cuts:[1,2]});
  assert.deepEqual(await hits.at(-1).json(),{action:"scenes",filename:"clip.mp4",request_id:TELA});
  assert.equal((await call(path,owner,post("slow.mp4",SD))).status,504);
});

test("Studio inspects only the selected input video and passes H3 audio settings unchanged", async t => {
  const {sign,hits,call}=await setup(t);
  const owner=await sign({sub:"user",email:"owner@example.com"});
  const route="/studio/api/v1/inputs/inspect?filename=intro.mp4";
  assert.equal((await call(route,await sign({sub:"other",email:"other@example.com"}))).status,403);
  assert.equal((await call(route+".json",owner)).status,400);
  assert.equal(hits.length,0);
  assert.deepEqual(await (await call(route,owner)).json(),{filename:"intro.mp4",video_frames_24:96,video_duration_seconds:4});
  const args={mode:"fl2va",prompt:"rain",dub:"intro.mp4",frames:90,slg:{blocks:[8,9]}};
  const r=await call("/studio/api/v1/jobs/h3",owner,{method:"POST",headers:{Origin:"https://"+host},
    body:JSON.stringify({request_id:"dub",...args})});
  assert.equal(r.status,200);
  assert.deepEqual(await hits.find(r=>r.url===origin+"/_remote_mcp/h3").json(),args);
});

test("Studio lists only the model folders used by the owner's form", async t => {
  const {sign,hits,call}=await setup(t);
  const owner=await sign({sub:"user",email:"owner@example.com"});
  for(const path of ["models/refmods?offset=bad","models/vae"]){
    assert.ok((await call("/studio/api/v1/"+path,owner)).status>=400);
  }
  assert.equal(hits.length,0);
  for(const category of ["loras","refmods","model_patches","controlnet","dials","latent_upscale_models"]){
    const res=await call("/studio/api/v1/models/"+category+"?offset=0",owner);
    assert.equal(res.status,200);
    assert.deepEqual((await res.json()).models,["example.safetensors"]);
  }
});

test("speech REST enforces the same text budget as MCP",async t=>{
  const {sign,call}=await setup(t);
  const service=await sign({sub:"",common_name:"studio.access"});
  for(const [text,status] of [["㍿".repeat(83)+"abcd",200],["㍿".repeat(83)+"abcde",409],
      ["Ａ".repeat(334),409],["Ǖ\u0323".repeat(250),409]]){
    const body=JSON.stringify({request_id:"speech",text,duration:60,voice_ref:"ref.wav"});
    assert.equal((await call("/studio/api/v1/jobs/speech",service,{method:"POST",body})).status,status);
  }
});

test("voice jobs require owner or registered service authentication and preserve the input roles",async t=>{
  const {sign,hits,call}=await setup(t);
  const owner=await sign({sub:"user",email:"owner@example.com"});
  const service=await sign({sub:"",common_name:"studio.access"});
  const other=await sign({sub:"user",email:"other@example.com"});
  const unknown=await sign({sub:"",common_name:"other.access"});
  const capabilities="/studio/api/v1/voice-capabilities";
  assert.equal((await call(capabilities,other)).status,403);
  assert.deepEqual(await (await call(capabilities,owner)).json(),{speech_without_reference:true,speech_voice_gguf:true,speech_create_gguf:true});
  assert.equal(hits.length,0);
  assert.equal((await (await call("/studio/api/v1/inputs?kind=speech",owner)).json()).kind,"speech");
  for (const [route,args] of [["speech",{text:"音声のみ",duration:2,device:"CPU"}],
                             ["speech",{text:"明日",duration:1.5,voice_ref:"ref.wav"}],
                             ["speech",{text:"今夜",duration:1.5,voice_ref:"ref.wav",device:"CPU"}],
                             ["speech",{text:"今夜",duration:1.5,voice_ref:"sora.voice.gguf",device:"CPU"}],
                             ["speaker",{voice_ref:"ref.wav"}],
                             ["transcription",{filename:"source.wav"}],
                             ["voice-conversion",{filename:"source.wav",voice_ref:"ref.wav"}]]) {
    const url="/studio/api/v1/jobs/"+route;
    const init={method:"POST",headers:{Origin:"https://"+host},body:JSON.stringify({request_id:route,...args})};
    for(const token of ["",other,unknown])assert.equal((await call(url,token,init)).status,403);
    for(const token of [owner,service]){
      assert.equal((await (await call(url,token,init)).json()).backend,"voice");
      const request=hits.at(-1);
      assert.equal(request.url,origin+"/_remote_mcp/"+route.replace("-","_"));
      assert.equal(request.headers.get("Idempotency-Key"),"remote-mcp:"+route);
      assert.deepEqual(await request.json(),args);
    }
  }
});

test("a speaker job returns an input directly and only the owner can download it",async t=>{
  const {sign,hits,call}=await setup(t,{SPLIT_MEDIA_ORIGIN:JSON.stringify({hostname:host,origin:"https://media.modal.run"})});
  const owner=await sign({sub:"user",email:"owner@example.com"});
  const service=await sign({sub:"",common_name:"studio.access"});
  const result=await (await call("/studio/api/v1/jobs/"+SPEAKER,owner)).json();
  assert.equal(result.speaker_file,"saved.voice.gguf");
  assert.equal(hits.at(-1).url,origin+"/_remote_mcp/progress");
  const source="/studio/api/v1/sources?filename=";
  const url=source+result.speaker_file;
  assert.equal((await call(url,service)).status,403);
  for(const name of ["model.gguf","..%2Ftest.voice.gguf","a%5Cb.voice.gguf"])
    assert.equal((await call(source+name,owner)).status,400);
  const file=await call(url,owner);
  assert.ok(file.ok);
  assert.equal(file.headers.get("Content-Disposition"),"attachment");
  assert.equal(file.headers.get("Content-Type"),"application/octet-stream");
  assert.equal(hits.at(-1).url,"https://media.modal.run/view?type=input&filename=saved.voice.gguf&subfolder=");
});

test("silent and expired transcriptions return distinct results without media lookups",async t=>{
  const {sign,hits,call}=await setup(t);
  const service=await sign({sub:"",common_name:"studio.access"});
  const result=await (await call("/studio/api/v1/jobs/"+ASR,service)).json();
  assert.deepEqual(result,{prompt_id:ASR,status:"completed",transcript:{text:"",segments:[],tokens:[]}});
  assert.equal(hits.at(-1).url,origin+"/_remote_mcp/progress");
  const expired=await (await call("/studio/api/v1/jobs/"+EXPIRED,service)).json();
  assert.deepEqual(expired,{prompt_id:EXPIRED,status:"completed",transcript_expired:true});
  assert.equal(hits.at(-1).url,origin+"/_remote_mcp/progress");
});

test("owners and registered Studio clients can submit and cancel separation jobs and resolve the parts",async t=>{
  const {sign,hits,call}=await setup(t);
  const owner=await sign({sub:"user",email:"owner@example.com"});
  const service=await sign({sub:"",common_name:"studio.access"});
  const path="/studio/api/v1/jobs/",args={model:"bs_roformer",source_prompt_id:TELA,output_index:0};
  const init={method:"POST",body:JSON.stringify({...args,request_id:"split-song"})};
  assert.equal((await call(path+"stems","",init)).status,403);
  assert.equal((await call(path+"stems",owner,init)).status,403);
  assert.equal(hits.length,0);
  for(const token of [owner,service]){
    const headers={Origin:"https://"+host};
    const response=await call(path+"stems",token,{...init,headers});
    assert.equal((await response.json()).prompt_id,STEMS);
    assert.equal(hits.at(-1).url,origin+"/_remote_mcp/stems");
    assert.equal(hits.at(-1).headers.get("Idempotency-Key"),"remote-mcp:split-song");
    assert.deepEqual(await hits.at(-1).json(),args);
    const result=await (await call(path+STEMS,token)).json();
    assert.deepEqual(result.outputs.map(o=>[o.part,o.index,o.url]),
      [["vocals",0,path+STEMS+"/outputs/0"],["instrumental",1,path+STEMS+"/outputs/1"]]);
    assert.equal((await call(path+STEMS+"/cancel",token,{method:"POST",headers})).status,200);
  }
});

test("Studio forwards image requests once and can cancel them",async t=>{
  const {sign,hits,call}=await setup(t);
  const owner=await sign({sub:"user",email:"owner@example.com"});
  const args={model:"krea2_turbo",mode:"identity_edit",refs:["person.png"],prompt:"studio portrait"};
  const init={method:"POST",body:JSON.stringify({...args,request_id:"face-1"})};
  const path="/studio/api/v1/jobs/";
  assert.equal((await call(path+"sdcpp",owner,init)).status,403);
  const headers={Origin:"https://"+host};
  const r=await call(path+"sdcpp",owner,{...init,headers});
  assert.equal((await r.json()).prompt_id,SD);
  assert.equal(hits.at(-1).url,origin+"/_remote_mcp/sdcpp");
  assert.equal(hits.at(-1).headers.get("Idempotency-Key"),"remote-mcp:face-1");
  assert.deepEqual(await hits.at(-1).json(),args);
  assert.equal((await call(path+SD+"/cancel",owner,{method:"POST",headers})).status,200);
});

test("Studio cancels only dedicated jobs and rejects unusable request_ids before Modal", async t => {
  const {sign, hits, call} = await setup(t);
  const service = await sign({sub:"", common_name:"studio.access"});
  for (const request_id of ["", "a b", "x".repeat(97), 7]) {
    const r = await call("/studio/api/v1/jobs/h3", service, {method:"POST", body:JSON.stringify({request_id, mode:"image", prompt:"a cat"})});
    assert.equal(r.status, 400);
  }
  assert.equal((await call("/studio/api/v1/uploads/" + "a".repeat(64) + "?name=a.png", service)).status, 404);
  assert.equal(hits.length, 0);
  const cancels = () => hits.filter(r => r.url === origin + "/_remote_mcp/cancel").length;
  assert.equal((await call("/studio/api/v1/jobs/" + COMFY + "/cancel", service, {method:"POST"})).status, 403);
  assert.equal(cancels(), 0);
  const r = await call("/studio/api/v1/jobs/" + TELA + "/cancel", service, {method:"POST"});
  assert.equal(r.status, 200);
  assert.equal((await r.json()).status, "cancel_requested");
  assert.equal(cancels(), 1);
});

test("Studio streams outputs safely and keeps upstream error classes", async t => {
  const {sign, call} = await setup(t);
  const service = await sign({sub:"", common_name:"studio.access"});
  const media = await call("/studio/api/v1/jobs/" + TELA + "/outputs/0", service, {headers:{Range:"bytes=0-2"}});
  assert.equal(media.status, 206);
  assert.equal(media.headers.get("Content-Range"), "bytes 0-2/10");
  assert.match(media.headers.get("Content-Security-Policy"), /sandbox/);
  assert.equal(media.headers.get("Set-Cookie"), null);
  // A storage outage stays retryable instead of looking like a bad request.
  const outage = await call("/studio/api/v1/jobs/" + COMFY + "/outputs/0", service);
  assert.equal(outage.status, 503);
  assert.equal(outage.headers.get("Retry-After"), "2");
  // A dropped connection while reading the file still yields a JSON error.
  const dropped = await call("/studio/api/v1/jobs/" + TELA + "/outputs/0", service, {headers:{Range:"bytes=0-"}});
  assert.equal(dropped.status, 502);
  assert.ok((await dropped.json()).error);
  // Reading the file itself keeps the same classes as the listing.
  const fileOutage = await call("/studio/api/v1/jobs/" + TELA + "/outputs/0", service, {headers:{Range:"bytes=5-"}});
  assert.equal(fileOutage.status, 503);
  assert.equal(fileOutage.headers.get("Retry-After"), "2");
  assert.equal((await call("/studio/api/v1/jobs/" + TELA + "/outputs/0", service, {headers:{Range:"bytes=9-"}})).status, 404);
});

test("Studio uploads relay Modal's own validation and startup status", async t => {
  const {sign, hits, call} = await setup(t);
  const service = await sign({sub:"", common_name:"studio.access"});
  const upload = "/studio/api/v1/uploads/" + "b".repeat(64);
  const start = await call(upload + "?name=a.png", service, {method:"POST"});
  assert.equal(start.status, 200);
  const sent = new URL(hits.at(-1).url).searchParams;
  assert.equal(sent.get("op"), "status");
  assert.equal(sent.get("name"), "a.png");
  assert.equal(hits.at(-1).headers.get("X-Split-Remote-Tool"), "1");
  assert.equal((await call(upload + "?name=" + "x".repeat(221), service, {method:"POST"})).status, 400);
  assert.equal((await call(upload + "?total=0", service, {method:"POST"})).status, 400);
  const cold = await call(upload + "?name=cold.png", service, {method:"POST"});
  assert.equal(cold.status, 503);
  assert.equal(cold.headers.get("Retry-After"), "2");
  // A cold container may outlast the Worker's transfer deadline before returning any HTTP response.
  const slowStart = () => call(upload + "?name=slow-start.png", service, {method:"POST"});
  const timeout = await slowStart();
  assert.equal(timeout.status, 503);
  assert.equal(timeout.headers.get("Retry-After"), "2");
  assert.match((await timeout.json()).error, /同じファイル/);
  assert.equal((await slowStart()).status, 200);
  // A failed CPU start is final: no Retry-After, so clients stop resending.
  const broken = await call(upload + "?name=broken.png", service, {method:"POST"});
  assert.equal(broken.status, 502);
  assert.equal(broken.headers.get("Retry-After"), null);
  const before = hits.length;
  const big = await call(upload + "?offset=0", service, {method:"PUT", body:new Uint8Array(8 * 1024 ** 2 + 1)});
  assert.equal(big.status, 413);
  assert.equal(hits.length, before);
});

test("prompt enhancement reserves and settles Studio's daily budget", async t => {
  const {sign} = await setup(t);
  const service = await sign({sub:"", common_name:"studio.access"});
  const store = new Map(), budget = new AiBudget({storage:{get:async k => store.get(k), put:async (k, v) => { store.set(k, v); }}});
  const runs = [];
  let fail = false;
  let promptTokens = 1000;
  const AI = {run:async (model, input) => {
    runs.push({model, input});
    if (fail) throw new Error("4006: daily free allocation used up");
    return {choices:[{message:{content:"  夕暮れの砂漠を、ゆっくり横移動するカメラで  "}, finish_reason:"stop"}], usage:{prompt_tokens:promptTokens, completion_tokens:1000}};
  }};
  const AI_BUDGET = {getByName:() => ({fetch:(url, init) => budget.fetch(new Request(url, init))})};
  const enhance = prompt => worker.fetch(new Request("https://" + host + "/studio/api/v1/prompt/enhance", {method:"POST",
    headers:{"CF-Access-Jwt-Assertion":service}, body:JSON.stringify({prompt, mode:"fl2va"})}), {...env, AI, AI_BUDGET});

  const ok = await enhance("砂漠のキャラバン");
  assert.equal(ok.status, 200);
  assert.equal((await ok.json()).prompt, "夕暮れの砂漠を、ゆっくり横移動するカメラで");
  assert.equal(runs[0].model, "@cf/qwen/qwen3.8-27b");
  // The reservation is settled to what the call used: 1000 input and 1000 output tokens.
  assert.equal(store.get("usage").used, Math.ceil(1000 * 40909 / 1e6 + 1000 * 290909 / 1e6));

  // Near the daily cap the model is not called at all.
  store.set("usage", {day:new Date().toISOString().slice(0, 10), used:DAILY_NEURONS - 10});
  const capped = await enhance("砂漠のキャラバン");
  assert.equal(capped.status, 429);
  assert.equal(runs.length, 1);
  // Yesterday's count does not carry over.
  store.set("usage", {day:"2000-01-01", used:DAILY_NEURONS});
  assert.equal((await enhance("砂漠のキャラバン")).status, 200);

  // A failed call releases its own reservation without disturbing earlier usage.
  const beforeFailure = store.get("usage").used;
  fail = true;
  assert.equal((await enhance("砂漠のキャラバン")).status, 502);
  assert.equal(store.get("usage").used, beforeFailure);
  assert.equal(runs.length, 3);
  assert.equal((await enhance("x".repeat(4001))).status, 400);
  assert.equal(runs.length, 3);

  // A reservation fits but the reported cost takes us over budget. Record it in full.
  fail = false;
  promptTokens = 3000;
  const day = new Date().toISOString().slice(0, 10);
  const startingUsage = DAILY_NEURONS - 370;
  store.set("usage", {day, used:startingUsage});
  assert.equal((await enhance("砂漠のキャラバン")).status, 200);
  const settled = startingUsage + Math.ceil((promptTokens * 40909 + 1000 * 290909) / 1e6);
  assert.ok(settled > DAILY_NEURONS);
  assert.equal(store.get("usage").used, settled);
  assert.equal((await enhance("砂漠のキャラバン")).status, 429);
  assert.equal(runs.length, 4);
  await budget.fetch(new Request("https://ai-budget/settle?day=2000-01-01&neurons=-300", {method:"POST"}));
  assert.equal(store.get("usage").used, settled);
});

test("enhancement needs a reservation and returns the prompt if only the refund fails", async t => {
  const {sign} = await setup(t);
  const token = await sign({sub:"", common_name:"studio.access"});
  for (const [phase, promptTokens, expected] of [["/reserve", 10, 502], ["/settle", 10, 200], ["/settle", 20000, 502]]) {
    for (const throws of [true, false]) {
      let calls = 0;
      const AI = {run:async () => {
        calls++;
        return {usage:{prompt_tokens:promptTokens,completion_tokens:10},choices:[{message:{content:"結果"}}]};
      }};
      const AI_BUDGET = {getByName:() => ({fetch:async url => {
        if (new URL(url).pathname !== phase) return new Response(null, {status:204, headers:{"X-Budget-Day":"2026-01-01"}});
        if (throws) throw Error("storage unavailable");
        return new Response(null, {status:503});
      }})};
      const response = await worker.fetch(new Request("https://" + host + "/studio/api/v1/prompt/enhance", {
        method:"POST", headers:{"CF-Access-Jwt-Assertion":token}, body:JSON.stringify({prompt:"テスト"})
      }), {...env, AI, AI_BUDGET});
      assert.equal(response.status, expected);
      assert.equal(response.headers.get("Retry-After"), null);
      const body = await response.json();
      if (expected === 200) assert.equal(body.prompt, "結果");
      else assert.match(body.error, /強化/);
      assert.equal(calls, phase === "/reserve" ? 0 : 1);
    }
  }
});

test("enhancement reports an unavailable model binding or an incomplete prompt", async t => {
  const {sign} = await setup(t);
  const token = await sign({sub:"", common_name:"studio.access"});
  const enhance = bindings => worker.fetch(new Request("https://" + host + "/studio/api/v1/prompt/enhance", {
    method:"POST", headers:{"CF-Access-Jwt-Assertion":token}, body:JSON.stringify({prompt:"テスト"})
  }), {...env, ...bindings});
  assert.equal((await enhance({})).status, 501);
  const AI_BUDGET = {getByName:() => ({fetch:async () => new Response(null, {status:204, headers:{"X-Budget-Day":"2026-01-01"}})})};
  for (const choice of [{message:{content:"途中"},finish_reason:"length"}, {message:{content:" "},finish_reason:"stop"}]) {
    const response = await enhance({AI_BUDGET, AI:{run:async () => ({choices:[choice]})}});
    assert.equal(response.status, 502);
    assert.match((await response.json()).error, /強化の結果/);
  }
});

test("MV projects retain cues, references and positions, and rejected saves preserve the last version",async t=>{
  const {sign,hits,call}=await setup(t);
  const owner=await sign({sub:"user",email:"owner@example.com"});
  const service=await sign({sub:"",common_name:"studio.access"});
  const base="/studio/api/v1/projects",path=base+"/"+TELA;
  assert.deepEqual(await (await call(base,owner)).json(),{items:[],capabilities:{timeline_mv:true}});
  const timeline={sources:[
    {id:"song",name:"Music",kind:"audio",file:"song.wav"},
    {id:"still",name:"Still",kind:"image",file:"still.jpg"},
    {id:"clip",name:"Clip",kind:"video",job:SD,index:0}
  ],tracks:[],clips:[],from:0,to:0,master:1};
  const shot={id:"one",start:2,end:4,text:"空",prompt:"青空",refs:["still"],takes:["still","clip"],take:"clip",offset:1,sing:true};
  const mv={song:"song",from:2,to:6,style:"film",common:["still"],roles:{still:"背景"},
    positions:{timeline:{x:-20,y:0},still:{x:0,y:0}},sections:[{start:0,end:6,text:"A"}],
    lyrics:[{start:2.5,end:4,text:"歌詞"}],shots:[shot]};
  const put=(board,token=owner)=>call(path,token,{method:"PUT",headers:{Origin:"https://"+host},
    body:JSON.stringify({name:"Mix",timeline:{...timeline,mv:board}})});
  assert.equal((await put(undefined)).status,200);
  assert.deepEqual((await (await call(path,owner)).json()).timeline,timeline);
  assert.equal((await put(mv)).status,200);
  const count=hits.length;
  for(const change of [{song:"still"},{to:1},{lyrics:[...mv.lyrics,...mv.lyrics]},
    {shots:[{...shot,take:"missing"}]},{shots:[{...shot,refs:["clip"]}]},{common:["missing"]},
    {positions:{missing:{x:0,y:0}}},{url:"https://example.com/private"}]){
    const response=await put({...mv,...change});
    assert.equal(response.status,400);
    assert.match((await response.json()).error,/MV|ショット|timeline.mv/);
  }
  assert.equal((await put({...mv,style:"x".repeat(256*1024)})).status,413);
  assert.equal((await put(mv,service)).status,403);
  assert.equal(hits.length,count);
  assert.deepEqual((await (await call(path,owner)).json()).timeline,{...timeline,mv});
});

test("project saves preserve timeline.clips[].swap and reject invalid video references and deltas",async t=>{
  const {sign,hits,call}=await setup(t);
  const owner=await sign({sub:"user",email:"owner@example.com"});
  const path="/studio/api/v1/projects/"+TELA;
  const sources=["camera","base","take"].map(id=>({id,kind:"video",name:id,file:id+".mp4"}));
  sources.push({id:"still",kind:"image",name:"Still",file:"still.jpg"});
  const track={id:"sound",name:"Audio",gain:1,pan:0,mute:false,solo:false,low:0,mid:0,high:0,
    compress:false,threshold:-24,ratio:4,attack:.003,release:.25,decay:1.5,wet:0};
  const clip={id:"cut",source:"take",track:"video",start:0,offset:2,length:1,fadeIn:0,fadeOut:0};
  const visual={original:"camera",delta:-1.25,target:"character"};
  const lip={original:"camera",delta:86400,target:"lip"};
  const base={source:"base",delta:-86400,target:"background"};
  const timeline={sources,tracks:[track],master:1,from:0,to:0,clips:[
    clip,{...clip,id:"a",start:1,swap:visual},{...clip,id:"b",start:2,swap:{...visual,target:"background"}},
    {...clip,id:"c",start:3,swap:lip},{...clip,id:"d",start:4,swap:{...lip,base}}
  ]};
  const put=clips=>call(path,owner,{method:"PUT",headers:{Origin:"https://"+host},
    body:JSON.stringify({name:"Edit",timeline:{...timeline,clips}})});
  assert.equal((await put(timeline.clips)).status,200);
  assert.deepEqual((await (await call(path,owner)).json()).timeline,timeline);
  const count=hits.length;
  const reject=async invalid=>assert.equal((await put([invalid])).status,400,JSON.stringify(invalid));
  await reject({...clip,track:"sound",swap:visual});
  await reject({...clip,source:"still",swap:visual});
  for(const change of [{original:"missing"},{original:"take"},{original:"still"},{target:"other"},{delta:86401},{delta:"0"}])
    await reject({...clip,swap:{...visual,...change}});
  for(const change of [{source:"missing"},{source:"still"},{source:"take"},{source:"camera"},{target:"lip"},{delta:-86401},{delta:undefined}])
    await reject({...clip,swap:{...lip,base:{...base,...change}}});
  assert.equal(hits.length,count);
});

test("project saves accept adjacent video clips with floating-point rounding at a cut",async t=>{
  const {sign,call}=await setup(t);
  const owner=await sign({sub:"user",email:"owner@example.com"});
  const headers={Origin:"https://"+host,"Content-Type":"application/json"};
  const sources=[{id:"image",kind:"image",name:"Still",file:"still.png"}];
  const clip={source:"image",track:"video",offset:0,fadeIn:0,fadeOut:0};
  // A client can round either the cut or the end of the second clip up by one ULP.
  for(const [start,length,at,rest,next] of [
    [22.926,33.519000000000005,56.445,14.480999999999995,70.926],
    [8.571,12.168000000000001,20.739,34.202,54.940999999999995],
  ]){
    const clips=[{...clip,id:"a",start,length},{...clip,id:"b",start:at,length:rest},{...clip,id:"next",start:next,length:1}];
    const body=JSON.stringify({name:"Split",timeline:{sources,clips,tracks:[],master:1,from:0,to:0}});
    assert.equal((await call("/studio/api/v1/projects/"+TELA,owner,{method:"PUT",body,headers})).status,200);
  }
});

test("project saves preserve the gain on both sides of a cut inside a fade",async t=>{
  const {sign,call}=await setup(t);
  const owner=await sign({sub:"user",email:"owner@example.com"});
  const headers={Origin:"https://"+host,"Content-Type":"application/json"};
  const track={id:"t",name:"Audio",gain:1,pan:0,mute:false,solo:false,low:0,mid:0,high:0,
    compress:false,threshold:-24,ratio:4,attack:.003,release:.25,decay:1.5,wet:0};
  const sources=[{id:"song",kind:"audio",name:"song.wav",file:"song.wav"}];
  const clips=[
    {id:"a",source:"song",track:"t",start:0,offset:0,length:1,fadeIn:1,fadeOut:0,peakGain:.5},
    {id:"b",source:"song",track:"t",start:1,offset:1,length:2.75,fadeIn:1,fadeOut:.75,startGain:.5,endGain:.25},
    {id:"c",source:"song",track:"t",start:3.75,offset:3.75,length:.25,fadeIn:0,fadeOut:.25,peakGain:.25},
  ];
  const body=JSON.stringify({name:"Fades",timeline:{sources,clips,tracks:[track],master:1,from:0,to:0}});
  const response=await call("/studio/api/v1/projects/"+TELA,owner,{method:"PUT",body,headers});
  assert.equal(response.status,200);
  const [a,b,c]=(await response.json()).project.timeline.clips;
  assert.deepEqual([a.peakGain,b.startGain,b.endGain,c.peakGain],[.5,.5,.25,.25]);
  assert.deepEqual([a.fadeIn,b.fadeIn,b.fadeOut,c.fadeOut],[1,1,.75,.25]);
});

test("music uses the dedicated idempotent route, projects and library stay owner-only",async t=>{
  const {sign,hits,call}=await setup(t);
  const owner=await sign({sub:"user",email:"owner@example.com"});
  const service=await sign({sub:"",common_name:"studio.access"});
  const base="/studio/api/v1/",headers={Origin:"https://"+host,"Content-Type":"application/json"};
  for(const path of ["projects","projects/"+TELA,"library","library/"+TELA+"/0","sources?filename=test.wav"]){
    assert.equal((await call(base+path,service)).status,403);
    assert.equal((await call(base+path,await sign({sub:"other",email:"other@example.com"}))).status,403);
  }
  const path=base+"projects/"+TELA;
  const timeline={sources:[],tracks:[],clips:[],master:1,from:0,to:0};
  const body=JSON.stringify({name:"Mix",timeline});
  assert.equal((await call(path,owner,{method:"PUT",body})).status,403);
  assert.equal((await call(path,owner,{method:"PUT",body:"{}",headers})).status,400);
  assert.equal((await call(base+"sources?filename=../bad.wav",owner)).status,400);
  assert.equal((await call(base+"library?limit=200",owner)).status,400);
  assert.equal(hits.length,0);
  assert.equal((await call(base+"sources?filename=take.mp4",owner,{headers:{Range:"bytes=0-2"}})).status,206);
  assert.equal(new URL(hits.pop().url).origin,origin);
  const clip={source:"image",track:"video",length:3,offset:0,fadeIn:0,fadeOut:0};
  const withCut=start=>JSON.stringify({name:"Mix",timeline:{...timeline,
    sources:[{id:"image",kind:"image",name:"Still",file:"still.png"}],
    clips:[{...clip,id:"b",start},{...clip,id:"a",start:0}]}});
  assert.equal((await call(path,owner,{method:"PUT",body:withCut(1),headers})).status,400);
  assert.equal((await call(path,owner,{method:"PUT",body:withCut(2.999995),headers})).status,400);
  assert.equal((await call(path,owner,{method:"PUT",body:withCut(3),headers})).status,200);
  const saved=await call(path,owner,{method:"PUT",body,headers});
  assert.deepEqual(await saved.json(),{action:"save",id:TELA,project:{name:"Mix",timeline}});
  assert.equal(hits.at(-1).headers.get("X-Split-Remote-Tool"),"1");
  const read=await call(base+"library?kind=audio&limit=10",owner);
  assert.deepEqual(await read.json(),{action:"library",offset:0,limit:10,kind:"audio"});
  assert.equal((await call(base+"library/"+TELA+"/0",owner,{headers:{Range:"bytes=0-4"}})).status,206);
  assert.equal(hits.at(-1).headers.get("Range"),"bytes=0-4");
  const args={model:"ace_music",prompt:"piano",duration:30};
  const music=await call(base+"jobs/music",owner,{method:"POST",headers,body:JSON.stringify({...args,request_id:"track1"})});
  assert.equal((await music.json()).backend,"music");
  assert.equal(hits.at(-1).url,origin+"/_remote_mcp/music");
  assert.equal(hits.at(-1).headers.get("Idempotency-Key"),"remote-mcp:track1");
  assert.deepEqual(await hits.at(-1).json(),args);
});

test("Studio inputs use saved media without waking ComfyUI, including on read errors",async t=>{
  const delivery="https://media.modal.run";
  const {sign,hits,call}=await setup(t,{SPLIT_MEDIA_ORIGIN:JSON.stringify({hostname:host,origin:delivery})});
  const owner=await sign({sub:"user",email:"owner@example.com"});
  const path="/studio/api/v1/sources?filename=take.mp4";
  assert.equal((await call(path,await sign({sub:"",common_name:"studio.access"}))).status,403);
  assert.equal(hits.length,0);
  const read=range=>call(path,owner,{headers:{Range:range}});
  assert.equal((await read("bytes=0-2")).status,206);
  assert.equal(hits[0].headers.get("Range"),"bytes=0-2");
  assert.equal((await read("bytes=9-")).status,404);
  assert.equal((await read("bytes=5-")).status,503);
  assert.equal(hits.length,3);
  for(const hit of hits){
    const url=new URL(hit.url);
    assert.equal(url.origin+url.pathname,delivery+"/view");
    assert.equal(url.searchParams.get("type"),"input");
    assert.equal(url.searchParams.get("filename"),"take.mp4");
  }
});

test("Library ranges use saved media, fall back on expired metadata and report upstream errors",async t=>{
  const delivery="https://media.modal.run";
  const {sign,hits,call}=await setup(t,{SPLIT_MEDIA_ORIGIN:JSON.stringify({hostname:host,origin:delivery})});
  const owner=await sign({sub:"user",email:"owner@example.com"});
  const base="/studio/api/v1/library", headers={Range:"bytes=0-2"};
  const read=id=>call(base+"/"+id+"/0",owner,{headers});
  assert.equal((await read(TELA)).status,206);
  assert.deepEqual(hits.map(r=>new URL(r.url).origin),[delivery,delivery]);
  assert.equal(new URL(hits.at(-1).url).searchParams.get("filename"),"current.mp4");
  assert.equal(hits.at(-1).headers.get("Range"),headers.Range);
  hits.length=0;
  assert.equal((await read(COMFY)).status,206);
  assert.deepEqual(hits.map(r=>new URL(r.url).origin),[delivery,origin,delivery]);
  assert.equal(new URL(hits.at(-1).url).searchParams.get("filename"),"take.wav");
  for(const [kind,code,error] of [["video",409,"This client requires split mode."],["image",400,"Invalid query"]]){
    const r=await call(base+"?kind="+kind,owner);
    assert.equal(r.status,code);
    assert.deepEqual(await r.json(),{error});
  }
});

test("Studio Media stays optional without touching Modal",async t=>{
  const {sign,hits,call}=await setup(t);
  const owner=await sign({sub:"user",email:"owner@example.com"});
  const path="/studio/api/v1/media";
  assert.deepEqual(await (await call(path,owner)).json(),{enabled:false,items:[],next_offset:null});
  assert.equal((await call(path+"/"+COMFY+"/content",owner)).status,404);
  assert.equal(hits.length,0);
});

test("only the owner can browse Media and errors never fall back to Modal",async t=>{
  const token="x".repeat(48);
  const {sign,hits,call}=await setup(t,{MEDIA_DELIVERY:JSON.stringify({origin:"https://media.example.com",source_id:"split",token})});
  const owner=await sign({sub:"user",email:"owner@example.com"}),path="/studio/api/v1/media";
  const file=path+"/"+COMFY+"/content";
  for(const denied of [await sign({sub:"",common_name:"studio.access"}),await sign({sub:"user",email:"guest@example.com"})]){
    for(const url of [path,file])assert.equal((await call(url,denied)).status,403);
  }
  assert.equal((await call(path+"?kind=bogus",owner)).status,400);
  assert.equal((await call(path+"/"+COMFY+"/share",owner)).status,404);
  assert.equal(hits.length,0);
  const listing=await (await call(path+"?kind=h3",owner)).json();
  assert.equal(listing.items[0].media_id,COMFY);
  assert.equal(listing.items[0].private,undefined);
  const client=new AbortController();
  const r=await call(file,owner,{signal:client.signal,headers:{Range:"bytes=0-2",Cookie:"private=1"}});
  assert.equal(r.status,206);
  assert.equal(r.headers.get("Content-Range"),"bytes 0-2/10");
  assert.equal(r.headers.get("Set-Cookie"),null);
  assert.equal(hits[1].headers.get("Range"),"bytes=0-2");
  assert.equal(hits[1].signal.aborted,false);
  client.abort();
  assert.equal(hits[1].signal.aborted,true);
  assert.equal((await call(path+"?offset=1",owner)).status,502);
  assert.equal(hits.length,3);
  for(const hit of hits){
    assert.equal(new URL(hit.url).origin,"https://media.example.com");
    assert.equal(hit.headers.get("Authorization"),"Bearer "+token);
    assert.equal(hit.headers.get("Cookie"),null);
    assert.equal(hit.headers.has("CF-Access-Jwt-Assertion"),false);
  }
});
