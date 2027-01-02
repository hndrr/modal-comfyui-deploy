import {test} from 'node:test';
import assert from 'node:assert/strict';
import {exportJWK,generateKeyPair,SignJWT} from 'jose';
import worker,{buildUpstreamHeaders} from '../src/index.ts';
import {callSplit,remoteMcp} from '../src/remote-mcp.ts';

test("speech MCP checks the byte budget and submits the original text",async()=>{
  for(const limit of ["がな".repeat(166)+"漢a","a".repeat(1000),"🫠".repeat(250),"㍿".repeat(83)+"abcd",
      "["+"Ａ".repeat(332)+"]aa","㍿Ａ".repeat(66)+"a".repeat(10),"Ǖ\u0323".repeat(142)+"a".repeat(6)]){
    for(const text of [limit,limit+"a"]){
      const params={name:"synthesize_speech",arguments:{request_id:"long",text,voice_ref:"ref.wav",duration:60}};
      const request=new Request("https://test.example/mcp",{method:"POST",headers:{
        "content-type":"application/json",accept:"application/json, text/event-stream"},
        body:JSON.stringify({jsonrpc:"2.0",id:1,method:"tools/call",params})});
      let submitted;
      const send=async (route,init)=>{
        if(route==="/split/startup")return Response.json({ready:true});
        submitted=JSON.parse(init.body).text;
        return Response.json({prompt_id:"11111111-2222-4333-8444-555555555555"});
      };
      const {result}=await (await remoteMcp(request,send,"https://test.example")).json();
      assert.equal(submitted,text===limit?text:undefined);
      assert.equal(!!result.isError,text!==limit);
      if(result.isError)assert.match(result.content[0].text,/1000 UTF-8 bytes/);
    }
  }
});

test("MCP progress reports expired transcripts without trying to deliver media",async()=>{
  const prompt_id="11111111-2222-4333-8444-555555555555";
  const progress={prompt_id,status:"completed",transcript_expired:true};
  const paths=[];
  const send=async path=>{
    paths.push(path);
    return Response.json(path==="/split/startup"?{ready:true}:progress);
  };
  const result=await callSplit(send,"get_job_progress",{prompt_id},undefined,undefined,undefined,{});
  assert.deepEqual(result.structuredContent,progress);
  assert.deepEqual(JSON.parse(result.content[0].text),progress);
  assert.deepEqual(paths,["/split/startup","/_remote_mcp/progress"]);
});

test("voice MCP tools submit dedicated jobs with the original input names",async()=>{
  for(const [name,path,args] of [
    ["synthesize_speech","speech",{text:"話者は自動",duration:2}],
    ["synthesize_speech","speech",{text:"すご～い！①駅に着く。………",duration:2,voice_ref:"ref.wav",device:"CPU"}],
    ["transcribe_speech","transcription",{filename:"source.wav"}],
    ["synthesize_speech","speech",{text:"すご～い！①駅に着く。………",duration:2.5,voice_ref:"ref.wav"}],
    ["convert_voice","voice_conversion",{voice_ref:"ref.wav",filename:"source.wav"}],
  ]){
    let sent;
    const send=async(route,init)=>{
      if(route==="/split/startup")return Response.json({ready:true});
      sent={route,payload:JSON.parse(init.body),key:init.headers["Idempotency-Key"]};
      return Response.json({prompt_id:"11111111-2222-4333-8444-555555555555",backend:"voice"});
    };
    const request=new Request("https://test.example/mcp",{method:"POST",headers:{
      "content-type":"application/json",accept:"application/json, text/event-stream"},
      body:JSON.stringify({jsonrpc:"2.0",id:1,method:"tools/call",params:{name,arguments:{request_id:"voice",...args}}})});
    const {result}=await (await remoteMcp(request,send,"https://test.example")).json();
    assert.ok(!result.isError);
    assert.deepEqual(sent,{route:"/_remote_mcp/"+path,payload:args,key:"remote-mcp:voice"});
  }
});

test('dashboard polling treats CPU startup as a status and still reports initialization failure', async () => {
  const poll = (send) => callSplit(send, 'read_split_dashboard_jobs', {});
  const starting = [
    async () => Response.json({ready:false, failed:false}),
    async () => { throw new DOMException('Readiness timed out', 'TimeoutError'); },
  ];
  for (const readiness of starting) {
    const result = await poll(path => {
      assert.equal(path, '/split/startup');
      return readiness();
    });
    assert.ok(!result.isError);
    assert.deepEqual(result.structuredContent, {status:'starting'});
    assert.deepEqual(JSON.parse(result.content[0].text), result.structuredContent);
  }
  const failed = await poll(() => Response.json({ready:false, failed:true}));
  assert.equal(failed.isError, true);
  assert.match(failed.content[0].text, /initialization failed/);
});

test('dashboard polling stays on the control plane and catalog indices match the selected player file', async () => {
  const job = '8cd85d09-711c-440b-8125-be85010ba54b';
  const files = [{filename:'first.mp4',type:'output'}, {filename:'skip.m4a',type:'output'},
    {filename:'second.mp4',type:'output'}, {filename:'song.flac',type:'output'}];
  const routes = [];
  const send = async (path,init) => {
    routes.push(path);
    if (path === '/split/startup') return Response.json({ready:true});
    if (path === '/_remote_mcp/operations') {
      assert.deepEqual(JSON.parse(init.body),{name:'read_split_dashboard_jobs',arguments:{prompt_ids:[job]}});
      return Response.json({jobs:[{prompt_id:job,status:'completed'}],gpu:{containers:0}});
    }
    throw new Error('unexpected control request '+path);
  };
  const media = async path => {
    routes.push(path);
    if (path === '/history/'+job) return Response.json({[job]:{outputs:{2:{files}}}});
    if (path.startsWith('/outputs/')) return Response.json({items:[
      {index:2,kind:'video',filename:'second.mp4',subfolder:''}, {index:3,kind:'audio',filename:'song.flac',subfolder:''}
    ],total:4,next_offset:null});
    throw new Error('unexpected media request '+path);
  };
  const rpc = async (name,args) => {
    const request = new Request('https://test.example/mcp',{method:'POST',headers:{
      'content-type':'application/json',accept:'application/json, text/event-stream'},
      body:JSON.stringify({jsonrpc:'2.0',id:1,method:'tools/call',params:{name,arguments:args}})});
    const response = await remoteMcp(request,send,'https://test.example',undefined,media);
    const {result} = await response.json();
    assert.ok(!result.isError);
    return JSON.parse(result.content[0].text);
  };
  assert.equal((await rpc('read_split_dashboard_jobs',{prompt_ids:[job]})).jobs[0].status,'completed');
  assert.deepEqual(routes.splice(0),['/split/startup','/_remote_mcp/operations']);
  const page = await rpc('list_outputs',{prompt_id:job,offset:2,limit:2});
  assert.deepEqual(page.items.map(({index,media_index})=>[index,media_index]),[[2,1],[3,0]]);
  assert.equal(routes.length,2);
});

test('OAuth audience and owner guard discovery; discovery and ping never contact Modal',async t=>{
  const team='https://remote-test.cloudflareaccess.com', host='mcp.example.com', split='split.example.com',origin='https://split.modal.run';
  const cfg={TEAM_DOMAIN:team,POLICY_AUD:'ui-aud',MODAL_KEY:'key',MODAL_SECRET:'secret',
    MODAL_ORIGINS:JSON.stringify({[split]:origin}),SPLIT_REMOTE_MCP:JSON.stringify({hostname:host,origin,split_hostname:split,audience:'mcp-aud',owner_email:'owner@example.com'})};
  const {privateKey,publicKey}=await generateKeyPair('RS256');
  const sign=(aud,email,issuer=team)=>new SignJWT({type:'app',sub:'owner',email}).setProtectedHeader({alg:'RS256',kid:'k'})
    .setIssuer(issuer).setAudience(aud).setExpirationTime('5m').sign(privateKey);
  const jwk={...await exportJWK(publicKey),kid:'k'};
  const hits=[];
  t.mock.method(globalThis,'fetch',async r=>{
    if(r===team+'/cdn-cgi/access/certs')return Response.json({keys:[jwk]});
    hits.push(r);
    if(new URL(r.url).pathname==='/split/startup') return Response.json({ready:true,failed:false});
    return Response.json({content:[{type:'text',text:'node definition'}]});
  });
  const request=(jwt,method='tools/list',params)=>worker.fetch(new Request('https://'+host+'/mcp',{method:'POST',
    headers:{'Content-Type':'application/json',Accept:'application/json, text/event-stream',Authorization:'Bearer do-not-forward',
      Cookie:'private=secret','CF-Access-Jwt-Assertion':jwt},
    body:JSON.stringify({jsonrpc:'2.0',id:1,method,params})}),cfg);
  for(const configured of [false,true]) {
    if(configured)cfg.MEDIA_DELIVERY=JSON.stringify({origin:'https://media.example.test',source_id:'test',token:'x'.repeat(64)});
    for (const jwt of ['',await sign('ui-aud','owner@example.com'),await sign('mcp-aud','another@example.com'),await sign('mcp-aud','owner@example.com','https://wrong.example.com')])
      assert.equal((await request(jwt)).status,403);
    assert.equal(hits.length,0);
  }
  const jwt=await sign('mcp-aud','owner@example.com');
  const ownerBase='https://gallery.example.test/admin/media/';
  const shareBase='https://gallery.example.test/s/';
  for(const [setting,expected] of [[ownerBase,ownerBase],[shareBase,shareBase],['  ','https://media.example.test/media/']]){
    cfg.MEDIA_DELIVERY_LINK_BASE=setting;
    const descriptor=await (await request(jwt,'tools/list')).json();
    for(const name of ['get_image','get_audio','get_video','get_3d','open_split_video_review']){
      const uri=descriptor.result.tools.find(tool=>tool.name===name)._meta.ui.resourceUri;
      const widget=await (await request(jwt,'resources/read',{uri})).json();
      assert.ok(widget.result.contents[0].text.includes(JSON.stringify(expected)),name);
      if(name==='open_split_video_review')
        assert.deepEqual(widget.result.contents[0]._meta.ui.csp.connectDomains,['blob:','data:','https://media.example.test']);
    }
  }
  delete cfg.MEDIA_DELIVERY_LINK_BASE;
  cfg.MEDIA_DELIVERY="broken optional setting";
  const degraded=await (await request(jwt)).json();
  assert.ok(degraded.result.tools.some(t=>t.name==="open_split_video_review"));
  assert.ok(degraded.result.tools.some(t=>t.name==="enqueue_workflow"));
  assert.ok(!degraded.result.tools.some(t=>t.name==="open_split_review_share"));
  const denied=await (await request(jwt,'tools/call',{name:'get_image',arguments:{filename:'example.png'}})).json();
  assert.equal(denied.result.isError,true);
  assert.match(denied.result.content[0].text,/invalid_delivery_configuration/);
  assert.equal(hits.length,0);
  delete cfg.MEDIA_DELIVERY;
  const init=await (await request(jwt,'initialize',{protocolVersion:'2025-11-25',capabilities:{},clientInfo:{name:'test',version:'1'}})).json();
  assert.equal(init.result.serverInfo.name,'comfyui-split');
  const list=await (await request(jwt)).json();
  const upscale=list.result.tools.find(t=>t.name==='upscale_video');
  assert.deepEqual(upscale.inputSchema.properties.model.enum,['flashvsr','relayvsr']);
  assert.ok(!upscale.inputSchema.required.includes('model'));
  const h3=list.result.tools.find(t=>t.name==='generate_h3');
  assert.deepEqual(h3.inputSchema.properties.quant.properties.vae_video_dec.enum,['int8','int4','int8:bf16','fp16']);
  assert.ok(h3.inputSchema.properties.quant.properties.text.enum.includes('w4a16'));
  const enqueue=list.result.tools.find(t=>t.name==='enqueue_workflow');
  assert.deepEqual(enqueue.inputSchema.properties.gpu.enum,['auto','auto-speed','CPU','L4','L40S','RTX-PRO-6000']);
  for (const name of ["get_image", "get_video", "get_audio", "upload_media", "get_workflow", "cancel_job", "get_job_progress", "list_models","calculate","get_split_status","save_workflow","visualize_workflow","list_nodes","search_custom_nodes","get_job_workflow","reuse_output","list_inputs","list_outputs","inspect_media","prepare_environment","change_node","apply_environment","discard_environment","add_model","inspect_model","remove_model","restore_model","get_admin_operation","generate_h3","generate_sdcpp","upscale_video"])
    assert.ok(list.result.tools.some(t => t.name === name));
  const inputList=list.result.tools.find(t=>t.name==="list_inputs");
  assert.deepEqual(inputList.inputSchema.properties.kind.enum,["image","audio","video","speech"]);
  assert.match(inputList.description,/kind=speech.*WAV.*\.voice\.gguf/);
  const appReads = ["read_split_dashboard_jobs", "convert_split_workflow", "read_split_node_choices", "read_split_thumbnails"];
  for (const name of appReads) {
    assert.deepEqual(list.result.tools.find(t=>t.name===name)._meta.ui.visibility, ["app"]);
    assert.equal((await request("", "tools/call", {name, arguments:{}})).status, 403);
  }
  const views = ["open_split_dashboard","get_image","get_audio","get_video","get_3d","open_split_video_review"].sort();
  for (const uriOf of [tool=>tool._meta?.ui?.resourceUri, tool=>tool._meta?.["openai/outputTemplate"]]) {
    assert.deepEqual(list.result.tools.filter(uriOf).map(tool=>tool.name).sort(), views);
  }
  assert.equal(enqueue._meta["openai/widgetAccessible"], true);
  const oldQueue = await (await request(jwt, "resources/read", {uri:"ui://split/dashboard-v1/queue.html"})).json();
  assert.ok(oldQueue.result.contents[0].text.includes('"tool":"queue"'));
  const open = await (await request(jwt, "tools/call", {name:"open_split_dashboard",arguments:{section:"admin"}})).json();
  assert.deepEqual(open.result.structuredContent, {section:"admin"});
  const upload=list.result.tools.find(t=>t.name==='upload_media');
  const image=list.result.tools.find(t=>t.name==='get_image');
  assert.equal(image._meta['openai/outputTemplate'],image._meta.ui.resourceUri);
  assert.equal(image._meta.ui.resourceUri,'ui://split/dashboard-v4/get_image.html');
  assert.deepEqual(image.outputSchema.required.sort(),['delivery','filename','mimeType','url']);
  const viewer=await (await request(jwt,'resources/read',{uri:image._meta.ui.resourceUri})).json();
  for(const v of [2,3]){
    const previous=await (await request(jwt,'resources/read',{uri:`ui://split/dashboard-v${v}/get_image.html`})).json();
    assert.equal(previous.result.contents[0].text,viewer.result.contents[0].text);
  }
  assert.match(viewer.result.contents[0].mimeType,/profile=mcp-app/);
  assert.ok(viewer.result.contents[0].text.includes('"tool":"get_image"'));
  const video=list.result.tools.find(t=>t.name==="get_video");
  const three=list.result.tools.find(t=>t.name==="get_3d"),threePart=list.result.tools.find(t=>t.name==="read_3d_part");
  assert.deepEqual(three.inputSchema.required,["filename"]);
  assert.deepEqual(threePart._meta.ui.visibility,["app"]);
  assert.equal(threePart._meta["openai/visibility"],"private");
  const threeResource=await (await request(jwt,"resources/read",{uri:three._meta.ui.resourceUri})).json();
  assert.ok(threeResource.result.contents[0].text.includes('"tool":"get_3d"'));
  for(const v of [1,2]) {
    const old=await (await request(jwt,"resources/read",{uri:`ui://split/3d-viewer-v${v}.html`})).json();
    assert.equal(old.result.contents[0].text,threeResource.result.contents[0].text);
  }
  assert.ok(!threeResource.result.contents[0]._meta.ui.csp.connectDomains.includes("https://"+split));
  assert.deepEqual(threeResource.result.contents[0]._meta.ui.csp.connectDomains,["blob:","data:"]);
  assert.deepEqual(video.outputSchema.required.sort(),["delivery","index","prompt_id"]);
  const videoPart=list.result.tools.find(t=>t.name==="read_video_part");
  assert.deepEqual(videoPart._meta.ui.visibility,["app"]);
  assert.equal(videoPart._meta["openai/visibility"],"private");
  const playback=await (await request(jwt,"resources/read",{uri:video._meta.ui.resourceUri})).json();
  assert.deepEqual(playback.result.contents[0]._meta.ui.csp,{connectDomains:["blob:","data:"],resourceDomains:["https://"+split,"blob:","data:"]});
  assert.deepEqual(playback.result.contents[0]._meta["openai/widgetCSP"],
    {connect_domains:["blob:","data:"],resource_domains:["https://"+split,"blob:","data:"]});
  const audio=list.result.tools.find(t=>t.name==="get_audio"),
    part=list.result.tools.find(t=>t.name==="read_audio_part");
  assert.deepEqual(part._meta.ui.visibility,["app"]);
  for(const tool of [part,videoPart,threePart]){
    assert.equal(tool.inputSchema.properties.chunk_bytes.maximum,1048576);
    assert.ok(!tool.inputSchema.required.includes("chunk_bytes"));
  }
  assert.ok(audio.outputSchema.properties.delivery && part.outputSchema.properties.size);
  const resource=await (await request(jwt,"resources/read",{uri:audio._meta.ui.resourceUri})).json();
  assert.match(resource.result.contents[0].mimeType,/profile=mcp-app/);
  assert.ok(resource.result.contents[0].text.includes('"tool":"get_audio"'));
  for (const v of [1,2]) {
    const old=await (await request(jwt,"resources/read",{uri:"ui://split/audio-player-v"+v+".html"})).json();
    assert.equal(old.result.contents[0].text,resource.result.contents[0].text);
  }
  assert.deepEqual(upload._meta['openai/fileParams'],['file']);
  assert.deepEqual(upload.inputSchema.properties.file.required.sort(),['download_url','file_id']);
  assert.ok((await (await request(jwt,'ping')).json()).result);
  assert.equal(hits.length,0);
  const r=await (await request(jwt,'tools/call',{name:'create_workflow',arguments:{action:'node_info',node_type:'EmptyImage'}})).json();
  assert.equal(r.result.content[0].text,'node definition');
  assert.deepEqual(hits.map(r=>new URL(r.url).pathname),['/split/startup','/_remote_mcp/call']);
  assert.equal(new URL(hits[0].url).search,'?comfy=1');
  for(const r of hits) {
    assert.equal(r.redirect,'manual');
    assert.equal(new URL(r.url).origin,origin);
    for(const h of ['Cookie','Authorization','CF-Access-Jwt-Assertion']) assert.equal(r.headers.get(h),null);
    assert.equal(r.headers.get('X-Modal-Execution-Mode'),'split');
  }
  assert.equal(hits[1].headers.get('X-Split-Remote-Tool'),'1');
  assert.equal(buildUpstreamHeaders(new Request(origin,{headers:{'X-Split-Remote-Tool':'1'}}),cfg,origin).get('X-Split-Remote-Tool'),null);

  const prompt_id='1d366d80-54c7-4bc1-a752-c471908c0653';
  for (const [name,args] of [['get_modal_billing',{}],['get_modal_job_diagnostics',{prompt_id,source:'stderr',limit:1}]]) {
    assert.equal(list.result.tools.find(t=>t.name===name).annotations.readOnlyHint,true);
    hits.length=0;
    assert.equal((await request('','tools/call',{name,arguments:args})).status,403);
    assert.equal(hits.length,0);
    const result=await (await request(jwt,'tools/call',{name,arguments:args})).json();
    assert.equal(result.result.isError,false);
    assert.deepEqual(hits.map(r=>new URL(r.url).pathname),['/split/startup','/_remote_mcp/operations']);
    assert.equal(hits[1].headers.get('X-Split-Remote-Tool'),'1');
    assert.deepEqual(await hits[1].json(),{name,arguments:args});
  }

  // After a host rename the UI and MCP share a hostname, never their audiences.
  const shared={...cfg,SPLIT_UI_ORIGIN:JSON.stringify({[host]:origin}),
    SPLIT_REMOTE_MCP:JSON.stringify({...JSON.parse(cfg.SPLIT_REMOTE_MCP),split_hostname:host})};
  const at=(path,assertion,config=shared)=>worker.fetch(new Request('https://'+host+path,{
    headers:{'CF-Access-Jwt-Assertion':assertion}}),config);
  const browser=await sign('ui-aud','owner@example.com');
  hits.length=0;
  assert.equal((await at('/',jwt)).status,403);
  assert.equal((await at('/mcp',browser)).status,403);
  assert.equal((await at('/mcp/',browser)).status,404);
  assert.equal((await at('/mcp',browser,{...shared,SPLIT_REMOTE_MCP:undefined})).status,404);
  assert.equal(hits.length,0);
  assert.equal((await at('/',browser)).status,200);
  assert.deepEqual(hits.map(r=>r.url),[origin+'/']);
  const discovery=await worker.fetch(new Request('https://'+host+'/mcp',{method:'POST',
    headers:{'Content-Type':'application/json',Accept:'application/json, text/event-stream','CF-Access-Jwt-Assertion':jwt},
    body:JSON.stringify({jsonrpc:'2.0',id:2,method:'tools/list'})}),shared);
  assert.deepEqual((await discovery.json()).result.tools.map(t=>t.name).sort(),
    list.result.tools.map(t=>t.name).sort());
  assert.equal(hits.length,1);

  const document=token=>worker.fetch(new Request("https://"+host+"/view?type=output&filename=test.wav",{
    headers:{"CF-Access-Jwt-Assertion":token,"Sec-Fetch-Dest":"document","Sec-Fetch-Mode":"navigate","Sec-Fetch-Site":"cross-site"},
  }),shared);
  assert.equal((await document("")).status,403);
  assert.equal((await document(jwt)).status,403);
  assert.match(await (await document(browser)).text(),/<audio controls/);
  assert.equal(hits.length,1); // Rendering the signed-in page never touches Modal.

  await t.test('the signed-in Split home opens after returning from Access', async () => {
    const navigation = {
      'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-Mode': 'navigate', 'Sec-Fetch-Dest': 'document',
    };
    const open = (path, {token = browser, hostname = host, env = shared, method = 'GET', headers} = {}) =>
      worker.fetch(new Request('https://' + hostname + path, {
        method, headers: {...navigation, ...headers, 'CF-Access-Jwt-Assertion': token},
      }), env);
    const before = hits.length;
    assert.equal((await open('/', {token: ''})).status, 403);
    const landing = await open('/', {env: {...shared, SPLIT_REMOTE_MCP: undefined}});
    assert.equal(landing.status, 200);
    assert.match(landing.headers.get('Content-Type'), /text\/html/);
    assert.match(landing.headers.get('Cache-Control'), /no-store/);
    assert.equal(landing.headers.get('Content-Security-Policy'),
      "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'");
    assert.equal(landing.headers.get('Vary'), 'Sec-Fetch-Site, Sec-Fetch-Mode, Sec-Fetch-Dest');
    assert.match(await landing.text(), /http-equiv="refresh" content="0;url=\/"/);
    const query = '?workflow=A%2FB&copy=1';
    for (const path of ['/', '/index.html']) {
      const page = await open(path + query, {env: cfg, hostname: split});
      const html = await page.text();
      const target = path + '?workflow=A%2FB&amp;copy=1';
      assert.ok(html.includes(`content="0;url=${target}"`));
      assert.ok(html.includes(`href="${target}"`));
    }
    assert.equal(hits.length, before);
    await open('/index.html' + query, {env: cfg, hostname: split, headers: {'Sec-Fetch-Site': 'same-origin'}});
    assert.equal(hits.at(-1).url, origin + '/index.html' + query);
    for (const options of [{method: 'POST'}, {headers: {'Sec-Fetch-Dest': 'iframe'}},
      {headers: {'Sec-Fetch-Mode': 'cors'}}]) {
      const previous = hits.length;
      await open('/', options);
      assert.equal(hits.length, previous + 1);
      assert.equal(hits.at(-1).url, origin + '/');
    }
    await open('/', {hostname: 'ordinary.example.com', env: {...cfg,
      MODAL_ADDITIONAL_ORIGINS: JSON.stringify({'ordinary.example.com': 'https://ordinary.modal.run'})}});
    assert.equal(hits.at(-1).url, 'https://ordinary.modal.run/');
    await open('/api/queue');
    assert.equal(hits.at(-1).url, origin + '/api/queue');
    assert.equal(hits.at(-1).headers.get('Sec-Fetch-Site'), 'cross-site');
  });

  // Other ComfyUI hosts may already have custom-node routes below /mcp.
  const other = "ordinary.example.com", upstream = "https://ordinary.modal.run";
  for (const binding of [shared.SPLIT_REMOTE_MCP, undefined]) {
    const env = {...shared, MODAL_ORIGINS:JSON.stringify({[other]:upstream}), SPLIT_REMOTE_MCP:binding};
    for (const path of ["/mcp", "/mcp/panel"]) {
      const response = await worker.fetch(new Request("https://"+other+path, {
        headers:{"CF-Access-Jwt-Assertion":browser}}),env);
      assert.equal(response.status,200);
      assert.equal(hits.at(-1).url,upstream+path);
    }
  }
});

test('a lost receipt uses exactly the same queue request on retry',async()=>{
 for (const device of ['auto-speed', 'CPU']) {
  const receipts=new Map();let commits=0,calls=0;
  const send=async(path,init)=>{
    if(path==='/split/startup?comfy=1')return Response.json({ready:true});
    assert.equal(path,'/_remote_mcp/submit');assert.equal(init.headers['X-Split-Remote-Tool'],'1'); const key=init.headers['Idempotency-Key'];
    assert.equal(key,'remote-mcp:job-1');calls++;
    if(!receipts.has(key)){commits++;receipts.set(key,init.body);throw new Error('connection lost after commit');}
    return receipts.get(key)===init.body?Response.json({prompt_id:'original',number:1,gpu:device==='CPU'?'CPU':'RTX-PRO-6000',gpu_reason:'selected'}):new Response(null,{status:409});
  };
  const args={request_id:'job-1',gpu:device,workflow:{'1':{class_type:'UNETLoader'}}};
  assert.ok((await callSplit(send,'enqueue_workflow',args)).isError);
  const retried=await callSplit(send,'enqueue_workflow',args);
  assert.equal(JSON.parse(retried.content[0].text).prompt_id,'original');
  assert.ok((await callSplit(send,'enqueue_workflow',{...args,workflow:{other:1}})).isError);
  assert.equal(JSON.parse(retried.content[0].text).gpu,device==='CPU'?'CPU':'RTX-PRO-6000');
  assert.equal(JSON.parse(retried.content[0].text).gpu_reason,'selected');
  assert.equal(JSON.parse(receipts.get('remote-mcp:job-1')).gpu,device);
  assert.ok((await callSplit(send,'enqueue_workflow',{...args,gpu:'auto'})).isError);
  assert.deepEqual([commits,calls],[1,4]);
 }
});

test('409 reports a bounded gateway reason or a neutral rejection', async()=>{
  for (const [body, expected] of [
    [JSON.stringify({error:"Enable the integration before submitting these nodes."}), " Enable the integration before submitting these nodes."],
    [JSON.stringify({error:"a".repeat(1000)}), " "+"a".repeat(300)],
    [JSON.stringify({error:["invalid"]}), ""], ["upstream error page", ""],
    [JSON.stringify({error:"x".repeat(9000)}), ""],
  ]) {
    const r=await callSplit(async path => path==="/split/startup?comfy=1" ? Response.json({ready:true}) :
      new Response(body,{status:409}),"enqueue_workflow",{request_id:"key",workflow:{}});
    assert.equal(r.isError,true);
    assert.equal(r.content[0].text,"Request rejected with HTTP 409."+expected);
  }
});

test("MAGI-2 keeps the remedy after long reference names in a bounded 409",async()=>{
  const reason = "上限の 16,384 を超えます。" + ("a".repeat(150)+".jpg（11,844 トークン以上）").repeat(2) +
    " を縮小するか、参照画像の枚数や動画の本数を減らしてください。";
  for(const [error, expected] of [[reason," "+reason],["x".repeat(9000),""]]){
    const r=await callSplit(async path=>path==="/split/startup"?Response.json({ready:true}):
      Response.json({error},{status:409}),"generate_magi2",{request_id:"key",prompt:"scene"});
    assert.equal(r.isError,true);
    assert.equal(r.content[0].text,"Request rejected with HTTP 409."+expected);
  }
});

test('cold ComfyUI gates node reads and prompts across calls without replaying the operation',async t=>{
  let now=0;
  t.mock.method(Date,'now',()=>now);
  t.mock.method(globalThis,'setTimeout',(fn,ms)=>{now+=ms;queueMicrotask(fn)});
  for(const [tool,args,route] of [
    ['create_workflow',{action:'node_info',node_type:'EmptyImage'},'/_remote_mcp/call'],
    ['enqueue_workflow',{request_id:'cold',workflow:{}},'/_remote_mcp/submit'],
  ]) {
    now=0;
    const sent=[];
    const send=async(path,init)=>{
      if(path==='/split/startup?comfy=1')return Response.json({ready:now>=62_000});
      sent.push([path,now,init.headers?.['Idempotency-Key']]);
      return Response.json({prompt_id:'original',content:[]});
    };
    const pending=await callSplit(send,tool,args);
    assert.deepEqual(sent,[]);
    assert.ok(!pending.isError);
    assert.equal(pending.structuredContent.status,'starting');
    assert.equal(pending.structuredContent.service,'comfyui');
    assert.deepEqual(JSON.parse(pending.content[0].text),pending.structuredContent);
    assert.ok(now<60_000);
    now+=pending.structuredContent.retry_after_seconds*1000;
    const done=await callSplit(send,tool,args);
    assert.ok(!done.isError);
    assert.equal(sent.length,1);
    assert.equal(sent[0][0],route);
    assert.ok(sent[0][1]>=62_000);
    if(tool==='enqueue_workflow')assert.equal(sent[0][2],'remote-mcp:cold');
  }
});

test('visualization waits for ComfyUI only when it reads node definitions',async()=>{
  const api={'1':{class_type:'EmptyImage',inputs:{}}},ui={nodes:[],links:[]};
  for(const [args,needsComfy] of [
    [{action:'render',workflow:api},false], [{action:'render',workflow:ui},true],
    [{action:'render_hierarchical',workflow:api},true], [{action:'mermaid',mermaid:'graph LR'},true],
    [{action:'from_dsl',dsl:'EmptyImage'},true], [{action:'to_dsl',workflow:api},false],
  ]) {
    const paths=[];
    await callSplit(async path=>{
      paths.push(path);
      return Response.json(path.startsWith('/split/startup')?{ready:true}:{content:[]});
    },'visualize_workflow',args);
    assert.deepEqual(paths,[needsComfy?'/split/startup?comfy=1':'/split/startup','/_remote_mcp/call']);
  }
});

test('late readiness leaves only the remaining time for the operation and never retries a lost receipt',async t=>{
  let now=0;
  t.mock.method(Date,'now',()=>now);
  const timeout=t.mock.method(AbortSignal,'timeout');
  for(const tool of ['enqueue_workflow','list_nodes','list_models']) {
    const paths=[];
    const result=await callSplit(async path=>{
      paths.push(path);
      if(path==='/split/startup?comfy=1') {
        now+=39_000;
        return Response.json({ready:true});
      }
      throw new DOMException('timeout','TimeoutError');
    },tool,{});
    assert.equal(paths.length,2);
    assert.equal(timeout.mock.calls.at(-1).arguments[0],16_000);
    assert.equal(result.isError,true);
    if(tool==='enqueue_workflow')assert.match(result.content[0].text,/SAME request_id/);
  }
});

test('timeouts before or during the probe body are retryable but failed initialization is an error',async()=>{
  const timeout=async()=>{throw new DOMException('timeout','TimeoutError')};
  for(const probe of [timeout,async()=>({ok:true,json:timeout})]) {
    const paths=[];
    const pending=await callSplit(async path=>{paths.push(path);return probe()},'enqueue_workflow',{});
    assert.deepEqual(paths,['/split/startup?comfy=1']);
    assert.equal(pending.structuredContent.status,'starting');
  }
  const failed=await callSplit(async()=>Response.json({ready:false,failed:true}),'enqueue_workflow',{});
  assert.equal(failed.isError,true);
  assert.match(failed.content[0].text,/Split CPU or ComfyUI initialization failed/);
});

test('model inventory scopes reads to one category, filters and paginates filenames',async()=>{
  const paths=[];
  const send=async p=>{paths.push(p);return Response.json(p==='/split/startup?comfy=1'?{ready:true}:
    p==='/models'?['loras','checkpoints']:['sub/B.safetensors','a.safetensors','skip.pt']);};
  const call=async args=>JSON.parse((await callSplit(send,'list_models',args)).content[0].text);
  assert.deepEqual((await call({})).categories,['checkpoints','loras']);
  const first=await call({category:'loras',query:'.SAFE',limit:1});
  assert.deepEqual(first.models,['a.safetensors']);assert.equal(first.next_offset,1);
  assert.deepEqual((await call({category:'loras',query:'.SAFE',offset:1})).models,['sub/B.safetensors']);
  const bad=await callSplit(send,'list_models',{category:'../queue'});
  assert.ok(bad.isError);
  assert.ok(paths.every(p=>['/split/startup?comfy=1','/models','/models/loras'].includes(p)));
});

test('management and production perform only the named operation after readiness',async()=>{
  const hits=[];
  const send=async(path,opts)=>{
    hits.push(path);
    if(path==='/split/startup')return Response.json({ready:true});
    assert.equal(opts.headers['X-Split-Remote-Tool'],'1');
    assert.equal(JSON.parse(opts.body).name,'change_node');
    return Response.json({status:'failed',error:'Candidate version changed.'});
  };
  const result=await callSplit(send,'change_node',{candidate:'old',request_id:'test',action:'install',node:'example'});
  assert.deepEqual(hits,['/split/startup','/_remote_mcp/operations']);
  assert.equal(result.isError,true);
  assert.match(result.content[0].text,/version changed/);
});

test('an external submission advertises only its trusted browser link, never a prompt id',async()=>{
  const args={request_id:'music',workflow:{'1':{}}};
  const path='/mcp-approvals/'+Array(4).fill('a'.repeat(8)).join('.');
  for(const approval_path of [path,'//different.example/steal',path+'/media/0']){
    const send=async p=>{
      if(p==='/split/startup?comfy=1')return Response.json({ready:true});
      assert.equal(p,'/_remote_mcp/submit');
      return Response.json({status:'approval_required',approval_path,expires_at:1500,gpu:'L4',gpu_reason:'external'},{status:202});
    };
    const r=await callSplit(send,'enqueue_workflow',args,'https://split.example.com');
    if(approval_path===path){
      const info=JSON.parse(r.content[0].text);
      assert.equal(info.approval_url,'https://split.example.com'+path);
      assert.equal(info.prompt_id,undefined);
      assert.equal(info.gpu,'L4');
    }else assert.ok(r.isError);
  }
});

test("Tela tools forward reference media and reject unsupported frame rates or dimensions",async()=>{
  const args={prompt:"figure_1 smiles",first_frame:"still.jpg",refs:["face.png","hello.wav"],resolution:"720p"};
  const hits=[];
  const send=async(path,init)=>{
    if(path==="/split/startup")return Response.json({ready:true});
    hits.push([path,JSON.parse(init.body)]);
    return Response.json({prompt_id:"11111111-2222-4333-8444-555555555555"});
  };
  const edit={prompt:"Use the second outfit",refs:["person.png","outfit.png"],snapback:false,height:1024};
  for(const [name,payload,invalid] of [
    ["generate_magi2",{...args,fps:24},true],["generate_magi2",{...args,fps:12.5},false],
    ["generate_ideogram",{...edit,width:513},true],["generate_ideogram",{...edit,width:768},false],
  ]){
    const params={name,arguments:{request_id:name,...payload}};
    const request=new Request("https://test.example/mcp",{method:"POST",headers:{
      "content-type":"application/json",accept:"application/json, text/event-stream"},
      body:JSON.stringify({jsonrpc:"2.0",id:1,method:"tools/call",params})});
    const {result}=await (await remoteMcp(request,send,"https://test.example")).json();
    assert.equal(!!result.isError,invalid);
  }
  assert.deepEqual(hits,[["/_remote_mcp/magi2",{...args,fps:12.5}],["/_remote_mcp/ideogram",{...edit,width:768}]]);
});

test('generate_h3 forwards validated payload with idempotency key to /_remote_mcp/h3',async()=>{
  let sent;
  const send=async(path,opts)=>{
    if(path==='/split/startup')return Response.json({ready:true});
    sent={path,headers:opts.headers,body:JSON.parse(opts.body)};
    return Response.json({prompt_id:'33333333-3333-4333-8333-333333333333',number:5,gpu:'RTX-PRO-6000',gpu_reason:'tela',backend:'tela'});
  };
  const args={request_id:'h3-req-1',mode:'ref2va',preset:'viggle_remake_edit',prompt:'edit the background',
    first_frame:'start.png',last_frame:'end.png',refs:['guide.mp4','char.png','pose.png'],pins:[null,12],keyframe_until:0,frames:73,window_frames:39,window_blend:'warmup:2:5',gpu_limit:80,quant:{vae_video_dec:'int8:bf16',text:'w4a8'}};
  async function submit(args) {
    const request=new Request('https://test.example/mcp',{method:'POST',headers:{
      'content-type':'application/json',accept:'application/json, text/event-stream'},
      body:JSON.stringify({jsonrpc:'2.0',id:1,method:'tools/call',params:{name:'generate_h3',arguments:args}})});
    return (await (await remoteMcp(request,send,'https://test.example')).json()).result;
  }
  assert.ok((await submit({...args,gpu_limit:9})).isError);
  const r = await submit(args);
  assert.ok(!r.isError);
  assert.equal(sent.path,'/_remote_mcp/h3');
  assert.equal(sent.headers['X-Split-Remote-Tool'],'1');
  assert.equal(sent.headers['Idempotency-Key'],'remote-mcp:h3-req-1');
  const {request_id,...payload}=args;
  assert.deepEqual(sent.body,payload);
  for (const [preset,mode] of [["anyflow2_t2va","fl2va"],["anyflow2_ref2va","ref2va"]]) {
    const body={preset,mode,prompt:"a rolling ball"};
    assert.ok(!(await submit({request_id:preset,...body})).isError);
    assert.deepEqual(sent.body,body);
  }
  assert.ok(!(await submit({request_id:"res",mode:"ref2va",prompt:"a rolling ball",sampler:"res_multistep"})).isError);
  assert.equal(sent.body.sampler,"res_multistep");
  const controlnet={name:"union.safetensors",control:"pose.png",strength:1.5,start:0,end:0.75};
  for (const settings of [
    {spectral:"fixed:0.65@0,1@2",quant:{text:"w4a16",vae_video_dec:"fp16"}},
    {spectral:"speed:0.65@0,1@2",refs:["boat.png"]},
    {extend:[{filename:"intro.mp4",frames:39},{filename:"end.mp4",frames:5,at:-5,audio:false,soft:true}],prefix_noise_aug:0.05},
    {dub:"intro.mp4",frames:39},
    {cfg:4.5,guidance:{mode:"zero-star",zero_init:true,tcfg:true,norm:1},slg:{blocks:[7,8],scale:2,start:.1,end:.5,rescale:.3}},
    {controlnet,dials:[{name:"angle.safetensors",strength:-0.7,hold:true}],spark_reblock_reuse:false},
    {latent_upscaler:{name:"lift.safetensors",size:"1664x960",stage1_steps:2,stage2_steps:1,split:0.4}},
    {steps:4,stop_after_step:3},
    {steps:4,resume_from:"33333333-3333-4333-8333-333333333333",resume_step:3,resume_lifted:true},
  ]) {
    const body={mode:"fl2va",prompt:"rain",...settings};
    assert.ok(!(await submit({request_id:"h3-controls",...body})).isError);
    assert.deepEqual(sent.body,body);
  }
  assert.ok((await submit({...args,controlnet:{...controlnet,start:-1}})).isError);
  assert.ok((await submit({...args,slg:{blocks:[50]}})).isError);
  assert.ok((await submit({...args,extend:[{filename:"../clip.mp4",frames:39}]})).isError);
  const partial={mode:"ref2va",prompt:"rain",sampler:"res_2s",audio:"forced",refs:["guide.mp4"],
    audio_window:{start_ms:400,end_ms:2800}};
  assert.ok(!(await submit({request_id:"partial",...partial})).isError);
  assert.deepEqual(sent.body,partial);
  assert.ok((await submit({request_id:"invalid",...partial,audio_window:{start_ms:0.5,end_ms:100}})).isError);
  const out=JSON.parse(r.content[0].text);
  assert.equal(out.prompt_id,'33333333-3333-4333-8333-333333333333');
  assert.equal(out.backend,'tela');
  const videos = Array.from({length:16}, (_,i)=>({filename:`clip-${i+1}.mp4`,size:'0.28mp'}));
  videos[1].prompt_only=true;
  const multi = {request_id:'h3-multi',mode:'ref2va',prompt:'Use <Video 1> and <Video 2>.',refs:videos};
  assert.ok(!(await submit(multi)).isError);
  assert.deepEqual(sent.body.refs,videos);
  assert.ok((await submit({...multi,refs:[...videos,'extra.mp4']})).isError);
  const edit = {request_id:'h3-canvas',mode:'image',prompt:'Restore the portrait',canvas:'portrait.png',
    refs:[{filename:'style.png',size:'max',prompt_only:true}],
    mask:{filename:'face.png',invert:false,grow:4,feather:8},denoise:0.6,diff_diffusion:'auto',facefix:true,
    refmods:[{name:'portrait.safetensors',strength:0.75,copies:2}]};
  const edited = await submit(edit);
  assert.ok(!edited.isError);
  const {request_id:editId,...editPayload} = edit;
  assert.deepEqual(sent.body,editPayload);
  assert.equal(sent.headers['Idempotency-Key'],'remote-mcp:'+editId);
  const rejected=await callSplit(async p=>p==='/split/startup'?Response.json({ready:true}):Response.json({error:'NVFP4 requires RTX-PRO-6000'},{status:409}),
    'generate_h3',{request_id:'h3-req-2',mode:'fl2va',prompt:'hi',gpu:'L40S'});
  assert.equal(rejected.isError,true);
  assert.match(rejected.content[0].text,/NVFP4 requires RTX-PRO-6000/);
});

test('upscale_video submits a stored video once and returns the shared job receipt', async () => {
  const send = async (path, init) => {
    if (path === '/split/startup') return Response.json({ready:true});
    assert.equal(path, '/_remote_mcp/upscale_video');
    assert.equal(init.headers['Idempotency-Key'], 'remote-mcp:up-1');
    assert.deepEqual(JSON.parse(init.body), {filename:'reused/h3.mp4',model:'relayvsr',scale:4});
    return Response.json({prompt_id:'33333333-3333-4333-8333-333333333333',number:1,backend:'relayvsr'});
  };
  const result = await callSplit(send,'upscale_video',{request_id:'up-1',filename:'reused/h3.mp4',model:'relayvsr',scale:4});
  assert.equal(JSON.parse(result.content[0].text).backend,'relayvsr');
});

test("generate_sdcpp forwards ordered references and LoRA weights through the dedicated gateway", async () => {
  const sent=[];
  const send=async (path,options)=>{
    if(path==="/split/startup") return Response.json({ready:true});
    sent.push([path,options.headers["Idempotency-Key"],JSON.parse(options.body)]);
    return Response.json({prompt_id:"33333333-3333-4333-8333-333333333333",backend:"sdcpp",gpu:"L40S"});
  };
  const submit=async args=>{
    const req=new Request("https://test.example/mcp",{method:"POST",headers:{
      "content-type":"application/json",accept:"application/json, text/event-stream"},
      body:JSON.stringify({jsonrpc:"2.0",id:1,method:"tools/call",params:{name:"generate_sdcpp",arguments:{request_id:"img-1",...args}}})});
    return (await (await remoteMcp(req,send,"https://test.example")).json()).result;
  };
  const args={model:"flux3_klein",mode:"edit",refs:["a.png","b.jpg"],prompt:"merge",width:1024,height:512,
    loras:[{name:"ink.safetensors",strength:0.4}]};
  assert.ok((await submit({...args,gpu:"L4"})).isError);
  assert.ok(!(await submit(args)).isError);
  assert.deepEqual(sent,[["/_remote_mcp/sdcpp","remote-mcp:img-1",args]]);
});
