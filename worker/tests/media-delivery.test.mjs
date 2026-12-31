import assert from 'node:assert/strict';
import {test} from 'node:test';
import {randomUUID} from 'node:crypto';
import {Client} from '@modelcontextprotocol/sdk/client/index.js';
import {StreamableHTTPClientTransport} from '@modelcontextprotocol/sdk/client/streamableHttp.js';
import {MediaDelivery} from '../src/media-delivery.ts';
import {isDeliveryLink} from '../src/delivery-link.ts';
import {callSplit,remoteMcp} from '../src/remote-mcp.ts';
import {deliveryOutputs} from '../src/delivered-media.ts';
import {AUDIO_PART_BYTES,VIDEO_PART_BYTES} from '../src/media.ts';
import {THREE_PART_BYTES} from '../src/three-media.ts';
import {mediaBytes as loadPreview} from '../dashboard/media-bytes.ts';

const origin='https://media.example.test', browser='https://split.example.test', token='x'.repeat(64);
const config=JSON.stringify({origin,source_id:'test',token});
const job='abcdef12-1111-4111-8111-111111111111';
const png=Buffer.from('89504e470d0a1a0a0000000000000000','hex');
function mediaBytes(mime,size,fill=1) {
  const bytes=Buffer.alloc(size,fill);
  if(mime==='audio/wav') {bytes.write('RIFF',0);bytes.write('WAVE',8);}
  if(mime==='video/mp4') bytes.write('ftyp',4);
  return bytes;
}
function fixture(count=1,ownerPath='/media/'){
  const records=new Map(),calls=[],original=[];
  const files=Array.from({length:count},(_,index)=>({filename:`image${index}.png`,subfolder:'',index,kind:'image',mime:'image/png',bytes:png,etag:'"source-v1"'}));
  const value=r=>r.state==='ready'?{status:'ready',media_id:r.id,url:origin+ownerPath+r.id,mime_type:r.mime,
    size_bytes:r.bytes.length,etag:r.etag,expires_at:'2026-12-01T00:00:00.000Z',cleansed:r.cleansed??false}:
    {status:'upload_required',media_id:r.id,upload_id:r.upload};
  const fetcher=async request=>{
    const url=new URL(request.url);calls.push({path:url.pathname,method:request.method,headers:Object.fromEntries(request.headers)});
    assert.equal(url.origin,origin);assert.equal(request.redirect,'manual');
    assert.equal(request.headers.get('Authorization'),'Bearer '+token);
    for(const key of ['cookie','cf-access-jwt-assertion','modal-key','modal-secret'])assert.equal(request.headers.get(key),null);
    if(url.pathname==='/v1/media/lookup'){
      const {source_id,references}=await request.json();assert.equal(source_id,'test');assert.ok(references.length<=24);
      return Response.json({results:references.map(ref=>{const r=records.get(JSON.stringify(ref));return r?.state==='ready'?value(r):{status:'missing',reason:r?'expired':'not_found'};})});
    }
    if(url.pathname==='/v1/media'){
      const p=await request.json();calls.at(-1).registration=p;assert.equal(p.source_id,'test');
      assert.deepEqual(Object.keys(p).sort(),['source_id','output_path','source_etag','filename','mime_type','size_bytes','kind',...(p.remix_origin ? ['remix_origin'] : [])].sort());
      const key=JSON.stringify({output_path:p.output_path,source_etag:p.source_etag});
      let r=records.get(key);if(!r){r={id:randomUUID(),upload:randomUUID(),mime:p.mime_type,size:p.size_bytes,state:'reserved',etag:'"copy-v1"'};records.set(key,r);}
      return Response.json(value(r));
    }
    const id=url.pathname.split('/')[3],r=[...records.values()].find(x=>x.id===id);assert.ok(r);
    if(request.method==='PUT'){
      assert.equal(request.headers.get('X-Upload-Id'),r.upload);assert.equal(request.headers.get('Content-Type'),r.mime);
      r.bytes=Buffer.from(await request.arrayBuffer());assert.equal(r.bytes.length,r.size);r.state='ready';return Response.json(value(r));
    }
    const [,a,b]=/^bytes=(\d+)-(\d+)$/.exec(request.headers.get('Range'));
    if(request.headers.get('If-Range')!==r.etag)return new Response(r.bytes,{headers:{ETag:r.etag}});
    const end=Math.min(+b,r.bytes.length-1);
    return new Response(r.bytes.subarray(+a,end+1),{status:206,headers:{'Content-Range':`bytes ${a}-${end}/${r.bytes.length}`,ETag:r.etag,'Content-Type':r.mime}});
  };
  const send=async(path,init)=>{
    original.push({path,method:init.method});
    const url=new URL(path,browser);
    if(path==='/history/'+job)return Response.json({[job]:{status:{completed:true,status_str:'success'},outputs:{node:{images:files.map(({filename,subfolder})=>({filename,subfolder,type:'output'}))}}}});
    if(url.pathname==='/outputs/'+job){const offset=Number(url.searchParams.get('offset')||0),limit=Number(url.searchParams.get('limit')||50);return Response.json({items:files.slice(offset,offset+limit).map(({index,filename,subfolder,kind})=>({index,filename,subfolder,kind})),total:files.length,next_offset:offset+limit<files.length?offset+limit:null});}
    assert.equal(url.pathname,'/view');const f=files.find(x=>x.filename===url.searchParams.get('filename'));assert.ok(f);
    const headers={'Content-Type':f.mime,'Content-Length':String(f.bytes.length),ETag:f.etag};
    if(init.method==='HEAD')return new Response(null,{headers});
    const range=new Headers(init.headers).get('Range');
    if(range){const [,a,b]=/^bytes=(\d+)-(\d+)$/.exec(range),end=Math.min(+b,f.bytes.length-1);return new Response(f.bytes.subarray(+a,end+1),{status:206,headers:{...headers,'Content-Length':String(end-Number(a)+1),'Content-Range':`bytes ${a}-${end}/${f.bytes.length}`}});}
    return new Response(f.bytes,{headers});
  };
  return {records,calls,original,files,fetcher,send,adapter:()=>new MediaDelivery(config,fetcher)};
}
const noGeneration=async()=>{throw Error('Unexpected Modal control-plane request');};

test('prepared and cached copies use the new owner link; API calls still authenticate to the service',async()=>{
  const f=fixture(1,'/admin/media/');
  const linkBase='https://gallery.example.test/admin/media/';
  const adapter=new MediaDelivery(config,f.fetcher,linkBase);
  const ready=await adapter.prepare(f.send,f.files[0]);
  assert.equal(ready.status,'ready');
  const expected=linkBase+ready.media_id;
  assert.equal(ready.url,expected);
  assert.equal((await adapter.link(ready.media_id,ready.etag,true)).url,expected);
  const source=await adapter.inspect(f.send,f.files[0]);
  assert.equal((await adapter.lookup([source]))[0].url,expected);
  const wrongOrigin=new MediaDelivery(config,async()=>Response.json({results:[ready]}),linkBase);
  await assert.rejects(wrongOrigin.lookup([source]),{code:'invalid_service_url'});
});

test('empty owner link bases use the service default and invalid bases are rejected',async()=>{
  for(const value of [undefined, '', '  \t ']){
    assert.equal((await new MediaDelivery(config,undefined,value).link(job,'"v1"',false)).url,origin+'/media/'+job);
  }
  for(const base of ['http://gallery.test/media/','https://user:password@gallery.test/media/',
    'https://gallery.test:8443/media/','https://gallery.test/media/?page=1','https://gallery.test/media/#section',
    'https://gallery.test/admin/media','https://gallery.test/other/']){
    assert.throws(()=>new MediaDelivery(config,undefined,base),/Invalid media delivery link base/);
  }
});

test('viewers accept only a media ID directly beneath the configured owner link base',()=>{
  for(const base of [origin+'/media/','https://gallery.example.test/admin/media/']){
    const valid=new URL(base+job);
    assert.ok(isDeliveryLink(valid,base));
    assert.equal(isDeliveryLink(valid),false);
    for(const wrong of [base+'nested/'+job,base+'not-an-id',valid.href+'?download',valid.href+'#details',
      'https://other.example.test'+valid.pathname]){
      assert.equal(isDeliveryLink(new URL(wrong),base),false,wrong);
    }
  }
});

test('a ready URL on the API host must use exactly the configured owner path',async()=>{
  for(const [returned,configured] of [['/media/','/admin/media/'],['/admin/media/','/media/']]){
    const f=fixture(1,returned);
    const adapter=new MediaDelivery(config,f.fetcher,'https://gallery.example.test'+configured);
    await assert.rejects(adapter.prepare(f.send,f.files[0]),{code:'invalid_service_url'});
  }
});

test('expiring links validate the source ID, version, lifetime and exact share path',async()=>{
  const token='a'.repeat(64), linkBase='https://gallery.example.test/s/';
  const expires_at=new Date(Date.now()+86000000).toISOString(), etag='"copy"';
  let reply={media_id:job,etag,url:origin+'/s/'+token,expires_at};
  const adapter=new MediaDelivery(config,async(request)=>{
    assert.equal(request.url,origin+'/v1/media/'+job+'/share');
    assert.equal(request.headers.get('If-Match'),etag);
    return Response.json(reply);
  },linkBase);
  assert.deepEqual(await adapter.link(job,etag,true),{url:linkBase+token,expires_at});
  assert.equal(isDeliveryLink(new URL(linkBase+token),linkBase),true);
  for(const url of [linkBase+job,linkBase+token+'?download',linkBase+token+'#x'])
    assert.equal(isDeliveryLink(new URL(url),linkBase),false);
  for(const change of [{url:linkBase+token},{media_id:randomUUID()},{etag:'"other"'},{expires_at:'2001-01-01T00:00:00.000Z'}]){
    const saved=reply;reply={...saved,...change};await assert.rejects(adapter.link(job,etag,false));reply=saved;
  }
});

test('explicit original-route CLI chunks continue when a copy appears, and CPU readiness is checked only once per call',async()=>{
  for(const separate of [true,false]) {
    const f=fixture();Object.assign(f.files[0],{kind:'audio',filename:'clip.wav',mime:'audio/wav',bytes:mediaBytes('audio/wav',6*1024*1024)});
    let startups=0,external=0;
    const control=async(p,i)=>p==='/split/startup'?(startups++,Response.json({ready:true})):f.send(p,i);
    const adapter=()=>new MediaDelivery(config,async()=>{external++;return new Response(null,{status:503});});
    const first=await callSplit(control,'get_audio',{prompt_id:job,byte_offset:0,delivery_route:'original'},browser,undefined,separate?f.send:undefined,adapter());
    assert.equal(first.isError,undefined,first.content[0].text);assert.equal(first.structuredContent.next_offset,4*1024*1024);
    assert.equal(first.structuredContent.delivery_ref,undefined);assert.equal(startups,separate?0:1);
    assert.equal(first.structuredContent.delivery_route,'original');
    // A copy becoming ready between calls must not change an original-route read.
    await f.adapter().prepare(f.send,f.files[0]);
    Object.assign([...f.records.values()][0],{bytes:mediaBytes('audio/wav',5*1024*1024,2),cleansed:true});
    const next=await callSplit(control,'get_audio',{prompt_id:job,byte_offset:first.structuredContent.next_offset,delivery_route:first.structuredContent.delivery_route},browser,undefined,separate?f.send:undefined,adapter());
    assert.equal(next.isError,undefined);assert.equal(next.structuredContent.next_offset,null);
    assert.equal(startups,separate?0:2);assert.equal(external,0);
    assert.deepEqual(Buffer.from(next.content[1].resource.blob,'base64'),f.files[0].bytes.subarray(4*1024*1024));
  }
});

test('MCP client validates the delivered audio and reads its pinned bytes',async t=>{
  const f=fixture(),bytes=mediaBytes('audio/wav',32);
  Object.assign(f.files[0],{kind:'audio',filename:'clip.wav',subfolder:'voice',mime:'audio/wav',bytes});
  const client=new Client({name:'audio-test',version:'1'});
  t.after(()=>client.close());
  await client.connect(new StreamableHTTPClientTransport(new URL(browser+'/mcp'),{
    fetch:(url,init)=>remoteMcp(new Request(url,init),noGeneration,browser,undefined,f.send,f.adapter()),
  }));
  await client.listTools(); // Registers the published output schemas with the SDK.
  const result=await client.callTool({name:'get_audio',arguments:{prompt_id:job}});
  assert.equal(result.structuredContent.subfolder,'voice');
  assert.equal(result.structuredContent.etag,'"copy-v1"');
  const part=await client.callTool({name:'read_audio_part',arguments:{
    prompt_id:job,byte_offset:0,delivery_ref:result.structuredContent.delivery_ref,
  }});
  assert.deepEqual(Buffer.from(part._meta['split/audioPart'],'base64'),bytes);
});

test('copy references cannot be reused for another audio output or job',async()=>{
  const f=fixture();Object.assign(f.files[0],{kind:'audio',filename:'clip.wav',mime:'audio/wav',bytes:mediaBytes('audio/wav',32)});
  const first=await callSplit(noGeneration,'get_audio',{prompt_id:job},browser,undefined,f.send,f.adapter());
  assert.equal(first.isError,undefined);const ref=first.structuredContent.delivery_ref;
  f.calls.length=0;f.original.length=0;
  for(const args of [{prompt_id:job,index:1},{prompt_id:randomUUID()},{prompt_id:job,delivery_ref:{...ref,media_id:'bad'}}]) {
    const result=await callSplit(noGeneration,'read_audio_part',{delivery_ref:ref,byte_offset:0,...args},browser,undefined,f.send,f.adapter());
    assert.equal(result.isError,true);assert.equal(result._meta,undefined);
  }
  assert.equal(f.calls.length,0);assert.equal(f.original.length,0);
});

test('source paths outside the service contract fail individually without reading originals',async()=>{
  const f=fixture(3);f.files[1].subfolder=Array(4).fill('a'.repeat(200)).join('/');
  for(const prepare of [false,true]) {
    const out=await deliveryOutputs(f.adapter(),f.send,{items:f.files,total:3,next_offset:null},prepare);
    assert.equal(out.items.length,3);assert.equal(out.items[1].delivery_status,'unavailable');
    assert.equal(out.items[1].delivery_reason,'invalid_media_reference');assert.equal(out.items[1].retry_after_seconds,undefined);
    assert.equal(out.items[0].delivery_status,prepare?'ready':'unavailable');
    assert.equal(out.items[1].url,undefined);
  }
  Object.assign(f.files[0],{kind:'audio',filename:'clip.wav',mime:'audio/wav',subfolder:'.hidden',bytes:mediaBytes('audio/wav',32)});
  const result=await callSplit(noGeneration,'get_audio',{prompt_id:job},browser,undefined,f.send,f.adapter());
  assert.equal(result.isError,true);assert.match(result.content[0].text,/invalid_media_reference/);assert.equal(result._meta,undefined);
  assert.equal(f.original.some(r=>r.method==='GET' && r.path.includes('.hidden')),false);
});

test('source WAV aliases and normalized copy Content-Type preserve format validation',async()=>{
  const f=fixture();Object.assign(f.files[0],{kind:'audio',filename:'clip.wav',mime:'audio/x-wav',bytes:mediaBytes('audio/wav',32)});
  const adapter=new MediaDelivery(config,async req=>{
    const response=await f.fetcher(req);
    if(req.method==='GET')response.headers.set('Content-Type','Audio/WAV ; charset=binary');
    return response;
  });
  const result=await callSplit(noGeneration,'get_audio',{prompt_id:job},browser,undefined,f.send,adapter);
  assert.equal(result.isError,undefined);assert.equal(result.structuredContent.mimeType,'audio/wav');
  assert.equal(f.calls.filter(c=>c.method==='PUT').length,1);
  for(const [kind,filename,mime] of [['image','image0.png','image/png'],['audio','clip.wav','audio/wav'],['video','clip.mp4','video/mp4']]) {
    const broken=fixture();Object.assign(broken.files[0],{kind,filename,mime,bytes:kind==='image'?png:mediaBytes(mime,32)});
    await broken.adapter().prepare(broken.send,broken.files[0]);
    [...broken.records.values()][0].bytes.fill(0);broken.original.length=0;
    for(let attempt=0;attempt<2;attempt++) {
      const out=await callSplit(noGeneration,'get_'+kind,kind==='image'?{filename}:{prompt_id:job},browser,undefined,broken.send,broken.adapter());
      assert.equal(out.isError,true);assert.match(out.content[0].text,/invalid_media_content/);
      assert.equal(broken.original.some(r=>r.method==='GET' && r.path.startsWith('/view')),false);
    }
  }
});

test('legacy parts require reopening on Media, standalone and explicit original reads still work',async()=>{
  for(const [kind,mime,filename,length] of [
    ['audio','audio/wav','clip.wav',AUDIO_PART_BYTES],
    ['video','video/mp4','clip.mp4',VIDEO_PART_BYTES],
    ['3d','model/gltf-binary','mesh.glb',THREE_PART_BYTES],
    ['3d','application/octet-stream','scene.spz',THREE_PART_BYTES],
  ]) {
    const f=fixture();Object.assign(f.files[0],{kind,mime,filename,bytes:mediaBytes(mime,length+17)});
    await f.adapter().prepare(f.send,f.files[0]);
    Object.assign([...f.records.values()][0],{bytes:mediaBytes(mime,length+9,2),cleansed:true});
    f.calls.length=0;
    for(const enabled of [false,true]) {
      const chunks=[];let offset=0,etag;
      do {
        const args={...(kind==='3d'?{filename,etag}:{prompt_id:job,index:0}),byte_offset:offset};
        if(enabled){
          const before=f.original.length;
          const legacy=await callSplit(noGeneration,`read_${kind}_part`,args,browser,undefined,f.send,f.adapter());
          assert.equal(legacy.isError,true);
          assert.match(legacy.content[0].text,/delivery_reference_required.*最新のプレイヤー/);
          assert.equal(f.original.length,before);
          args.delivery_route='original';
        }
        const result=await callSplit(noGeneration,`read_${kind}_part`,args,browser,undefined,f.send,enabled?f.adapter():undefined);
        assert.equal(result.isError,undefined,JSON.stringify(result.content));
        const info=result.structuredContent;
        assert.equal(info.delivery_route,enabled?'original':undefined);
        assert.equal(info.delivery_ref,undefined);assert.equal(info.size,f.files[0].bytes.length);
        chunks.push(Buffer.from(result._meta[`split/${kind}Part`],'base64'));
        offset=info.next_offset;etag=info.etag;
      } while(offset!==null);
      assert.equal(chunks.length,2);assert.deepEqual(Buffer.concat(chunks),f.files[0].bytes);
    }
    assert.equal(f.calls.length,0);
  }
});

test('a missing copy reference never splices original bytes into a CLI audio or video continuation',async()=>{
  for(const [kind,mime,filename] of [['audio','audio/wav','clip.wav'],['video','video/mp4','clip.mp4']]) {
    const f=fixture();Object.assign(f.files[0],{kind,mime,filename,bytes:mediaBytes(mime,6*1024*1024)});
    await f.adapter().prepare(f.send,f.files[0]);
    const copy=[...f.records.values()][0];Object.assign(copy,{bytes:mediaBytes(mime,5*1024*1024,2),cleansed:true});
    const first=await callSplit(noGeneration,'get_'+kind,{prompt_id:job,byte_offset:0},browser,undefined,f.send,f.adapter());
    assert.equal(first.isError,undefined);assert.equal(first.structuredContent.size,copy.bytes.length);
    f.original.length=0;f.calls.length=0;
    const missing=await callSplit(noGeneration,'get_'+kind,{prompt_id:job,byte_offset:first.structuredContent.next_offset},browser,undefined,f.send,f.adapter());
    assert.equal(missing.isError,true);assert.match(missing.content[0].text,/delivery_reference_required/);
    assert.equal(f.original.length,0);assert.equal(f.calls.length,0);
    const next=await callSplit(noGeneration,'get_'+kind,{prompt_id:job,byte_offset:first.structuredContent.next_offset,delivery_ref:first.structuredContent.delivery_ref},browser,undefined,f.send,f.adapter());
    assert.equal(next.isError,undefined);assert.equal(next.structuredContent.next_offset,null);
    assert.deepEqual(Buffer.concat([first,next].map(r=>Buffer.from(r.content[1].resource.blob,'base64'))),copy.bytes);
    assert.equal(f.original.length,0);
  }
});

test('missing ready content fails both initial and pinned reads without original bytes',async()=>{
  const f=fixture();Object.assign(f.files[0],{kind:'audio',mime:'audio/wav',filename:'clip.wav',bytes:mediaBytes('audio/wav',64)});
  const ready=await f.adapter().prepare(f.send,f.files[0]);
  f.original.length=0;
  const adapter=()=>new MediaDelivery(config,req=>req.method==='GET'?Promise.resolve(new Response(null,{status:404})):f.fetcher(req));
  for(const chunk of [false,true]) {
    const result=await callSplit(noGeneration,'get_audio',{prompt_id:job,...(chunk?{byte_offset:0}:{})},browser,undefined,f.send,adapter());
    assert.equal(result.isError,true);assert.match(result.content[0].text,/copy_changed_or_unavailable/);
    assert.equal(f.original.some(r=>r.method==='GET' && r.path.startsWith('/view')),false);
  }
  const ref={...ready,filename:'clip.wav',subfolder:'',prompt_id:job,index:0};
  for(const offset of [0,16]) {
    const result=await callSplit(noGeneration,'read_audio_part',{prompt_id:job,byte_offset:offset,delivery_ref:ref},browser,undefined,noGeneration,adapter());
    assert.equal(result.isError,true);assert.match(result.content[0].text,/copy_changed_or_unavailable/);
  }
  const conflict=await callSplit(noGeneration,'get_audio',{prompt_id:job,byte_offset:16,delivery_route:'original',delivery_ref:ref},browser,undefined,noGeneration,adapter());
  assert.equal(conflict.isError,true);assert.match(conflict.content[0].text,/invalid_delivery_reference/);
});

test('completed output lookup and HEAD failures preserve retry information without changing job status',async()=>{
  const control=async path=>path==='/split/startup'?Response.json({ready:true}):Response.json({prompt_id:job,status:'completed'});
  for(const failed of ['lookup','head']) {
    const f=fixture(2);f.files[1].filename='unsupported.mov';
    const adapter=new MediaDelivery(config,async()=>Response.json({error:{code:'service_unavailable',retry_after_seconds:17}},{status:503}));
    const source=(p,i)=>{if(failed==='head' && i.method==='HEAD')throw new DOMException('timeout','TimeoutError');return f.send(p,i);};
    const result=await callSplit(control,'get_job_progress',{prompt_id:job},browser,undefined,source,adapter);
    assert.equal(result.structuredContent.status,'completed');
    const [retry,unsupported]=result.structuredContent.outputs;
    assert.equal(retry.url,undefined);assert.equal(unsupported.url,undefined);
    assert.equal(retry.delivery_status,'unavailable');assert.equal(retry.retry_after_seconds,failed==='lookup'?17:60);
    assert.equal(unsupported.delivery_reason,'unsupported_media');assert.equal(unsupported.retry_after_seconds,undefined);
    assert.equal(result.structuredContent.outputs_next_offset,null);
  }
});

test('uppercase completed job IDs resolve output pages using the canonical lowercase ID',async()=>{
  const f=fixture();
  const control=async path=>path==='/split/startup'?Response.json({ready:true}):Response.json({prompt_id:job,status:'completed'});
  const result=await callSplit(control,'get_job_progress',{prompt_id:job.toUpperCase()},browser,undefined,f.send,f.adapter());
  assert.equal(result.structuredContent.status,'completed');assert.equal(result.structuredContent.outputs[0].delivery_status,'ready');
});

test('fixed configuration rejects unsafe origins and invalid credentials before any fetch',()=>{
  for(const origin of ['http://media.example.test','https://u:p@media.example.test','https://media.example.test/path','https://media.example.test?x=1','https://media.example.test:8443'])
    assert.throws(()=>new MediaDelivery(JSON.stringify({origin,source_id:'s',token})));
  assert.throws(()=>new MediaDelivery(JSON.stringify({origin,source_id:'s',token:'bad'})));
});

test('first image streams one copy, repeated retrieval and registration reuse it, disabling restores the original',async()=>{
  const f=fixture(),args={filename:f.files[0].filename};
  const first=await callSplit(noGeneration,'get_image',args,browser,undefined,f.send,f.adapter());
  assert.equal(first.isError,undefined);assert.equal(first.structuredContent.delivery_status,'ready');
  assert.deepEqual(Buffer.from(first.content[0].data,'base64'),png);
  assert.match(first.structuredContent.url,/^https:\/\/media.example.test\/media\//);
  assert.equal(f.calls.filter(c=>c.method==='PUT').length,1);
  f.original.length=0;
  const second=await callSplit(noGeneration,'get_image',args,browser,undefined,f.send,f.adapter());
  assert.deepEqual(second.structuredContent.delivery_ref,first.structuredContent.delivery_ref);
  assert.equal(f.original.filter(c=>c.method==='GET').length,0);
  assert.equal(f.calls.filter(c=>c.method==='PUT').length,1);
  const before=f.calls.length;
  const legacy=await callSplit(noGeneration,'get_image',args,browser,undefined,f.send);
  assert.equal(new URL(legacy.structuredContent.url).origin,browser);assert.equal(f.calls.length,before);
});

test('expired copies recopy the original without resubmitting generation',async()=>{
  const f=fixture();await f.adapter().prepare(f.send,f.files[0]);
  [...f.records.values()][0].state='expired';
  const state=await f.adapter().prepare(f.send,f.files[0]);assert.equal(state.status,'ready');
  assert.equal(f.records.size,1);assert.equal(f.calls.filter(c=>c.method==='PUT').length,2);
});

test('the dashboard assembles out-of-order private ranges and rejects a changed copy',async()=>{
  const mib=1024*1024,f=fixture(),adapter=f.adapter();
  const bytes=mediaBytes('video/mp4',5*mib+17);
  for(let i=1;i<=5;i++)bytes[i*mib]=i;
  Object.assign(f.files[0],{kind:'video',filename:'clip.mp4',mime:'video/mp4',bytes});
  const first=await callSplit(noGeneration,'get_video',{prompt_id:job},browser,undefined,f.send,adapter);
  const info=first.structuredContent;
  let active=0,peak=0,changed=false;
  const completed=[];
  const read=async(name,args)=>{
    assert.equal(name,'read_video_part');
    assert.deepEqual(args.delivery_ref,info.delivery_ref);
    assert.equal(args.chunk_bytes,mib);
    peak=Math.max(peak,++active);
    const result=await callSplit(noGeneration,name,args,browser,undefined,noGeneration,adapter);
    if(args.byte_offset===mib){
      await new Promise(resolve=>setImmediate(resolve));
      if(changed)result.structuredContent.delivery_ref.etag='"another-version"';
    }
    completed.push(args.byte_offset/mib);
    active--;
    return result;
  };
  const load=()=>loadPreview(read,'get_video',info,new AbortController().signal,()=>{},()=>true);
  const blob=await load();
  assert.equal(peak,4);
  assert.equal(completed.length,6);
  assert.ok(completed.indexOf(2)<completed.indexOf(1));
  assert.deepEqual(Buffer.from(await blob.arrayBuffer()),bytes);
  changed=true;
  completed.length=0;
  await assert.rejects(load(),/一致しません/);
  assert.ok(!completed.includes(5));
});

test('the dashboard follows the legacy stride when a host omits chunk_bytes',async()=>{
  const f=fixture(),adapter=f.adapter();
  const bytes=mediaBytes('audio/wav',2*AUDIO_PART_BYTES+7);
  Object.assign(f.files[0],{kind:'audio',filename:'clip.wav',mime:'audio/wav',bytes});
  const first=await callSplit(noGeneration,'get_audio',{prompt_id:job},browser,undefined,f.send,adapter);
  const read=(name,{chunk_bytes,...args})=>callSplit(noGeneration,name,args,browser,undefined,noGeneration,adapter);
  const blob=await loadPreview(read,'get_audio',first.structuredContent,new AbortController().signal,()=>{},()=>true);
  assert.deepEqual(Buffer.from(await blob.arrayBuffer()),bytes);
});

test('audio, video, GLB and SPZ parts read only the selected external copy and pin its version',async()=>{
  for(const [kind,filename,mime] of [['audio','clip.wav','audio/wav'],['video','clip.mp4','video/mp4'],['3d','model.glb','model/gltf-binary'],['3d','model.spz','application/octet-stream']]){
    const f=fixture();Object.assign(f.files[0],{kind,filename,mime,bytes:mediaBytes(mime,600000)});
    const args=kind==='3d'?{filename}:{prompt_id:job};
    const first=await callSplit(noGeneration,'get_'+kind,args,browser,undefined,f.send,f.adapter());
    assert.equal(first.isError,undefined,JSON.stringify(first));assert.ok(first.structuredContent.delivery_ref);
    f.original.length=0;
    const chunk=await callSplit(noGeneration,`read_${kind}_part`,{...args,byte_offset:0,delivery_ref:first.structuredContent.delivery_ref},browser,undefined,f.send,f.adapter());
    assert.equal(chunk.isError,undefined);assert.deepEqual(chunk.content,[]);assert.equal(f.original.length,0);
    assert.ok(chunk._meta[`split/${kind}Part`]);assert.equal(chunk.structuredContent.etag,'"copy-v1"');
    assert.ok(chunk.structuredContent.next_offset>0);
    const larger=await callSplit(noGeneration,`read_${kind}_part`,{...args,byte_offset:0,chunk_bytes:1048576,delivery_ref:first.structuredContent.delivery_ref},browser,undefined,noGeneration,f.adapter());
    assert.equal(larger.structuredContent.next_offset,null);
    assert.deepEqual(Buffer.from(larger._meta[`split/${kind}Part`],'base64'),f.files[0].bytes);
    [...f.records.values()][0].etag='"copy-v2"';
    const changed=await callSplit(noGeneration,`read_${kind}_part`,{...args,byte_offset:chunk.structuredContent.next_offset,delivery_ref:first.structuredContent.delivery_ref},browser,undefined,f.send,f.adapter());
    assert.equal(changed.isError,true);assert.match(changed.content[0].text,/changed/);assert.equal(f.original.length,0);
  }
});

test('current cleansed metadata is authoritative while lookup still uses the original version',async()=>{
  const f=fixture();await f.adapter().prepare(f.send,f.files[0]);const copy=[...f.records.values()][0];
  Object.assign(copy,{bytes:png.subarray(0,12),mime:'image/jpeg',etag:'"clean-v2"',cleansed:true});
  const ready=await f.adapter().prepare(f.send,f.files[0]);assert.equal(ready.size_bytes,12);assert.equal(ready.etag,'"clean-v2"');assert.equal(ready.mime_type,'image/jpeg');
  assert.equal(f.calls.filter(c=>c.method==='PUT').length,1);
});

test('job-based retrieval detects an overwritten output even while the previous copy is ready',async()=>{
  for(const [kind,filename,mime] of [['audio','clip.wav','audio/wav'],['video','clip.mp4','video/mp4']]){
    const f=fixture();Object.assign(f.files[0],{kind,filename,mime,bytes:mediaBytes(mime,16)});
    const args={prompt_id:job};
    const first=await callSplit(noGeneration,'get_'+kind,args,browser,undefined,f.send,f.adapter());
    assert.equal(first.isError,undefined);
    const oldCopy=[...f.records.values()][0];
    Object.assign(f.files[0],{etag:'"source-v2"',bytes:mediaBytes(mime,24,2)});
    f.original.length=0;
    const current=await callSplit(noGeneration,'get_'+kind,args,browser,undefined,f.send,f.adapter());
    assert.equal(current.isError,undefined);assert.equal(current.structuredContent.delivery_status,'ready');
    assert.notEqual(current.structuredContent.delivery_ref.media_id,first.structuredContent.delivery_ref.media_id);
    assert.equal(current.structuredContent.size,24);assert.equal(f.records.size,2);
    assert.equal(oldCopy.state,'ready');assert.deepEqual(oldCopy.bytes,mediaBytes(mime,16));
    assert.equal(f.original.filter(c=>c.method==='GET' && c.path.startsWith('/view?')).length,1);
    assert.equal(f.calls.filter(c=>c.method==='PUT').length,2);
    f.original.length=0;
    const reused=await callSplit(noGeneration,'get_'+kind,args,browser,undefined,f.send,f.adapter());
    assert.deepEqual(reused.structuredContent.delivery_ref,current.structuredContent.delivery_ref);
    assert.equal(f.original.filter(c=>c.method==='GET' && c.path.startsWith('/view?')).length,0);
    assert.equal(f.calls.filter(c=>c.method==='PUT').length,2);
  }
});

test('pending transfer does not start another PUT or return a premature URL',async()=>{
  const f=fixture();const adapter=new MediaDelivery(config,async req=>{
    if(req.url.endsWith('/lookup'))return Response.json({results:[{status:'pending',media_id:job,retry_after_seconds:60}]});
    assert.fail('Pending copies must not be registered or uploaded again');
  });
  const result=await callSplit(noGeneration,'get_image',{filename:f.files[0].filename},browser,undefined,f.send,adapter);
  assert.equal(result.isError,true);assert.equal(result._meta.retry_after_seconds,60);
  assert.equal(f.original.filter(x=>x.method==='GET').length,0);
});

test('oversized MP4 shares keep playback and downloads on the private Media copy',async()=>{
  const f=fixture(1,'/admin/media/');
  const size=25*1024*1024+1;
  const bytes={length:size,subarray:(start,end)=>start===0 ? mediaBytes('video/mp4',end) : Buffer.alloc(end-start,1)};
  Object.assign(f.files[0],{kind:'video',filename:'upscaled.mp4',mime:'video/mp4',bytes});
  f.records.set(JSON.stringify({output_path:'upscaled.mp4',source_etag:f.files[0].etag}),
    {id:randomUUID(),state:'ready',etag:'"large"',mime:'video/mp4',bytes});
  let shares=0;
  const adapter=new MediaDelivery(config,async request=>{
    if (!request.url.endsWith('/share')) return f.fetcher(request);
    shares++;
    return Response.json({error:{code:'cleansing_required'}},{status:413});
  },origin+'/s/');
  const control=async path=>path==='/split/startup'?Response.json({ready:true}):
    path==='/_remote_mcp/progress'?Response.json({prompt_id:job,status:'completed'}):assert.fail(path);
  const call=(name,args={})=>callSplit(control,name,{prompt_id:job,...args},browser,undefined,f.send,adapter);
  const progress=(await call('get_job_progress')).structuredContent;
  assert.equal(progress.status,'completed');
  const player=await call('get_video');
  assert.equal(player.isError,undefined);
  assert.equal(player.structuredContent.delivery,'player');
  const list=JSON.parse((await call('list_outputs')).content[0].text);
  assert.equal(list.items[0].delivery_status,'ready');
  assert.equal(list.items[0].url,undefined);
  const first=await call('get_video',{byte_offset:0,chunk_bytes:16});
  for (const info of [progress.outputs[0],player.structuredContent,first.structuredContent]) {
    assert.equal(info.delivery_status,'ready');
    assert.equal(info.share_error,'cleansing_required');
    assert.equal(info.delivery_route,undefined);
    assert.equal(info.url,undefined);
    assert.equal(info.share_expires_at,undefined);
  }
  assert.doesNotMatch(player.content[0].text,/undefined|https?:/);
  const ref=player.structuredContent.delivery_ref;
  assert.equal(ref.media_id,progress.outputs[0].media_id);
  assert.deepEqual(first.structuredContent.delivery_ref,ref);
  assert.equal(first.content[1].resource.uri,`urn:uuid:${ref.media_id}#bytes=0-15`);
  assert.equal(first.structuredContent.next_offset,16);
  const tail=await call('get_video',{byte_offset:size-1,delivery_ref:ref});
  assert.equal(tail.structuredContent.next_offset,null);
  assert.equal(Buffer.from(tail.content[1].resource.blob,'base64').length,1);
  const part=await call('read_video_part',{byte_offset:size-1,delivery_ref:ref});
  assert.equal(Buffer.from(part._meta['split/videoPart'],'base64').length,1);
  assert.equal(shares,3);
  assert.equal(f.original.some(r=>r.path.startsWith('/view')&&r.method==='GET'),false);
  assert.equal(f.calls.some(c=>c.method==='PUT'||c.path==='/v1/media'),false);
});

test('a failed upload reads the original only for transfer, with no playback retry or original URL',async()=>{
  for(const name of ['get_video','get_job_progress']){
    const f=fixture();
    Object.assign(f.files[0],{kind:'video',filename:'clip.mp4',mime:'video/mp4',bytes:mediaBytes('video/mp4',128)});
    const adapter=new MediaDelivery(config,async req=>req.method==='PUT' ?
      Response.json({error:{code:'service_unavailable',retry_after_seconds:12}},{status:503}):f.fetcher(req));
    const control=async path=>path==='/split/startup'?Response.json({ready:true}):Response.json({status:'completed'});
    const result=await callSplit(control,name,{prompt_id:job},browser,undefined,f.send,adapter);
    if(name==='get_video'){
      assert.equal(result.isError,true);assert.equal(result._meta.retry_after_seconds,12);
    }else{
      assert.equal(result.structuredContent.status,'completed');
      assert.equal(result.structuredContent.outputs[0].delivery_reason,'service_unavailable');
    }
    assert.doesNotMatch(JSON.stringify(result),/\/view\?/);
    assert.equal(f.original.filter(r=>r.path.startsWith('/view')&&r.method==='GET').length,1);
  }
});

test('cold playback resolves a Media copy on retry and never starts with a bare player part',async()=>{
  const f=fixture();
  Object.assign(f.files[0],{kind:'video',filename:'clip.mp4',mime:'video/mp4',bytes:mediaBytes('video/mp4',128)});
  const prepared=await f.adapter().prepare(f.send,f.files[0]);
  f.original.length=0;
  let ready=false;
  const control=async(path,init)=>path==='/split/startup'?Response.json({ready}):f.send(path,init);
  const call=name=>callSplit(control,name,{prompt_id:job,...(name==='read_video_part'?{byte_offset:0}:{})},browser,undefined,undefined,f.adapter());
  assert.equal((await call('get_video')).structuredContent.delivery,'starting');
  ready=true;
  assert.equal((await call('read_video_part')).isError,true);
  assert.equal((await call('get_video')).structuredContent.delivery_ref.media_id,prepared.media_id);
  assert.equal(f.original.some(r=>r.method==='GET'&&r.path.startsWith('/view')),false);
});

test('large R2 videos support lookup and range playback without fetching the original body',async()=>{
  const f=fixture(),size=100_000_000;
  const bytes={length:size,subarray:(start,end)=>mediaBytes('video/mp4',end-start)};
  Object.assign(f.files[0],{kind:'video',filename:'large.mp4',mime:'video/mp4',bytes});
  f.records.set(JSON.stringify({output_path:'large.mp4',source_etag:f.files[0].etag}),
    {id:randomUUID(),state:'ready',etag:'"large"',mime:'video/mp4',bytes});
  const result=await callSplit(noGeneration,'get_video',{prompt_id:job},browser,undefined,f.send,f.adapter());
  assert.equal(result.structuredContent.delivery_ref.size_bytes,size);
  const part=await callSplit(noGeneration,'read_video_part',{prompt_id:job,byte_offset:size-32,
    delivery_ref:result.structuredContent.delivery_ref},browser,undefined,noGeneration,f.adapter());
  assert.equal(part.structuredContent.byte_length,32);
  assert.equal(f.original.some(r=>r.path.startsWith('/view')&&r.method==='GET'),false);
});

test('size limits, service errors and redirects fail without reading originals or leaking secrets',async()=>{
  for(const response of [()=>new Response('TOP_SECRET',{status:503}),()=>new Response(null,{status:302,headers:{Location:'https://attacker.example'}}),()=>Response.json({results:[{status:'ready',media_id:job,url:'https://attacker.example',mime_type:'image/png',size_bytes:16,etag:'"copy"',expires_at:null,cleansed:false}]})]){
    const f=fixture(),adapter=new MediaDelivery(config,async()=>response());
    const result=await callSplit(noGeneration,'get_image',{filename:f.files[0].filename},browser,undefined,f.send,adapter);
    assert.equal(result.isError,true);assert.ok(!JSON.stringify(result).includes('TOP_SECRET'));
    assert.equal(f.original.some(r=>r.method==='GET'),false);
  }
  const f=fixture();const send=(path,init)=>init.method==='HEAD'?Promise.resolve(new Response(null,{headers:{'Content-Length':String(100_000_001)}})):f.send(path,init);
  const result=await callSplit(noGeneration,'get_image',{filename:f.files[0].filename},browser,undefined,send,f.adapter());
  assert.equal(result.isError,true);assert.match(result.content[0].text,/file_too_large/);assert.equal(f.calls.length,0);
  assert.equal(f.original.length,0);
});

test('source replacement between HEAD and GET is rejected before uploading bytes',async()=>{
  const f=fixture();const send=(p,i)=>{if(i.method==='GET')f.files[0].etag='"replaced"';return f.send(p,i);};
  await assert.rejects(f.adapter().prepare(send,f.files[0]),/source_changed/);
  assert.equal(f.calls.filter(c=>c.method==='PUT').length,0);
});

test('lost upload acknowledgement is resolved by lookup; no second original read or PUT',async()=>{
  const f=fixture();const adapter=new MediaDelivery(config,async req=>{const r=await f.fetcher(req);if(req.method==='PUT')throw Error('lost acknowledgement');return r;});
  await assert.rejects(adapter.prepare(f.send,f.files[0]),/service_unavailable/);f.original.length=0;
  assert.equal((await f.adapter().prepare(f.send,f.files[0])).status,'ready');
  assert.equal(f.original.filter(c=>c.method==='GET').length,0);assert.equal(f.calls.filter(c=>c.method==='PUT').length,1);
});

test('output listing caps pages at 32 and splits lookup into 24/8 without writing or reading original bodies',async()=>{
  const f=fixture(50);
  const result=await callSplit(noGeneration,'list_outputs',{prompt_id:job,limit:100},browser,undefined,f.send,f.adapter());
  const out=JSON.parse(result.content[0].text);
  assert.equal(out.items.length,32);assert.equal(out.next_offset,32);assert.equal(f.calls.length,2);
  assert.equal(out.items[0].delivery_reason,'not_found');
  assert.ok(f.calls.every(c=>c.path==='/v1/media/lookup'));
  assert.equal(f.original.filter(c=>c.method==='GET' && c.path.startsWith('/view')).length,0);
  assert.equal(f.original.filter(c=>c.method==='HEAD').length,32);
});

test('completed progress prepares four outputs, retains failures and pages without resubmission',async()=>{
  const f=fixture(5);f.files[1].filename='unsupported.mov';
  const control=async path=>path==='/split/startup'?Response.json({ready:true}):path==='/_remote_mcp/progress'?Response.json({prompt_id:job,status:'completed'}):assert.fail(path);
  const result=await callSplit(control,'get_job_progress',{prompt_id:job},browser,undefined,f.send,f.adapter());
  const data=result.structuredContent;assert.equal(data.status,'completed');assert.equal(data.outputs.length,4);assert.equal(data.outputs_next_offset,4);
  assert.equal(data.outputs[1].delivery_status,'unavailable');assert.equal(data.outputs[0].delivery_status,'ready');
  const next=await callSplit(control,'get_job_progress',{prompt_id:job,outputs_offset:4},browser,undefined,f.send,f.adapter());
  assert.equal(next.structuredContent.outputs.length,1);assert.equal(next.structuredContent.outputs_next_offset,null);
  assert.equal(f.calls.filter(c=>c.method==='PUT').length,4);
  assert.equal(f.calls.filter(c=>c.path==='/v1/media/lookup').length,2);
});

test('configured tool annotations, output schemas and completion paging expose the actual contract',async()=>{
  const f=fixture();let id=0;
  const rpc=async(method,params,delivery)=>{
    const r=await remoteMcp(new Request(browser+'/mcp',{method:'POST',headers:{'Content-Type':'application/json',Accept:'application/json, text/event-stream'},body:JSON.stringify({jsonrpc:'2.0',id:++id,method,params})}),noGeneration,browser,undefined,f.send,delivery);
    return (await r.json()).result;
  };
  for(const enabled of [false,true]){
    const {tools}=await rpc('tools/list',{},enabled?f.adapter():undefined);
    for(const name of ['get_image','get_audio','get_video','get_3d','get_job_progress'])assert.equal(tools.find(t=>t.name===name).annotations.readOnlyHint,!enabled);
    assert.equal('outputs_offset' in tools.find(t=>t.name==='get_job_progress').inputSchema.properties,enabled);
    for(const name of ['get_image','get_3d','get_audio','get_video','read_audio_part','read_video_part','read_3d_part'])
      assert.equal('delivery_route' in tools.find(t=>t.name===name).inputSchema.properties,enabled);
    assert.equal(tools.find(t=>t.name==='visualize_workflow').annotations.readOnlyHint,true);
  }
  const result=await rpc('tools/call',{name:'get_image',arguments:{filename:f.files[0].filename}},f.adapter());
  assert.equal(result.isError,undefined,JSON.stringify(result));assert.equal(result.structuredContent.delivery_status,'ready');
  Object.assign(f.files[0],{filename:'clip.wav',mime:'audio/wav',kind:'audio',bytes:mediaBytes('audio/wav',32)});
  const before=f.calls.length;
  const original=await rpc('tools/call',{name:'get_audio',arguments:{prompt_id:job,byte_offset:16,delivery_route:'original'}},f.adapter());
  assert.equal(original.isError,undefined);assert.equal(original.structuredContent.delivery_route,'original');
  assert.equal(original.structuredContent.byte_offset,16);assert.equal(f.calls.length,before);
});

test('MCP reports only the content available to each viewer without sharing permission',async()=>{
  for(const [kind,filename,mime,bytes] of [['image','test.png','image/png',png],
    ['image','large.png','image/png',Buffer.concat([png],8*1024*1024+1)],['3d','test.glb','model/gltf-binary'],
    ['audio','test.wav','audio/wav'],['video','test.mp4','video/mp4']]){
    const f=fixture(1,'/admin/media/');
    Object.assign(f.files[0],{kind,filename,mime,bytes:bytes??mediaBytes(mime,32)});
    const delivery=new MediaDelivery(config,async req=>{
      if(req.url.endsWith('/share') || req.url.endsWith('/lookup') && (await req.clone().json()).shared_links)
        return Response.json({error:{code:'sharing_not_allowed'}},{status:403});
      return f.fetcher(req);
    },origin+'/s/');
    const args=kind==='image'||kind==='3d'?{filename}:{prompt_id:job};
    const response=await remoteMcp(new Request(browser+'/mcp',{method:'POST',headers:{'Content-Type':'application/json',Accept:'application/json, text/event-stream'},
      body:JSON.stringify({jsonrpc:'2.0',id:1,method:'tools/call',params:{name:'get_'+kind,arguments:args}})}),noGeneration,browser,undefined,f.send,delivery);
    const {result}=await response.json();
    assert.equal(result.isError,undefined,JSON.stringify(result));
    assert.equal(result.structuredContent.delivery_status,'ready');
    assert.equal(result.structuredContent.share_error,'sharing_not_allowed');
    assert.equal(result.structuredContent.url,undefined);
    if(kind==='image'){
      const large=bytes.length>8*1024*1024;
      assert.equal(result.structuredContent.delivery,large?'metadata':'inline');
      assert.equal(result.content.some(c=>c.type==='image'),!large);
      assert.equal(f.original.filter(c=>c.method==='GET').length,1); // transfer only
    }
    if(kind==='3d'){
      assert.equal(result.structuredContent.delivery,'viewer');
      assert.ok(result.structuredContent.delivery_ref);
    }
  }
});


test('without a media CPU binding, completion and lookup use existing control operations',async()=>{
  const f=fixture(),operations=[];
  const control=async(path,init)=>{
    if(path==='/split/startup')return Response.json({ready:true});
    if(path==='/_remote_mcp/progress')return Response.json({prompt_id:job,status:'completed'});
    if(path==='/_remote_mcp/operations'){
      const operation=JSON.parse(init.body);operations.push(operation);assert.equal(operation.name,'list_outputs');
      return Response.json({items:f.files,total:1,next_offset:null});
    }
    return f.send(path,init);
  };
  const result=await callSplit(control,'get_job_progress',{prompt_id:job},browser,undefined,undefined,f.adapter());
  assert.equal(result.structuredContent.outputs[0].delivery_status,'ready');
  assert.deepEqual(operations[0].arguments,{prompt_id:job,offset:0,limit:4});
  const uploads=f.calls.filter(c=>c.method==='PUT').length;f.original.length=0;
  const list=await callSplit(control,'list_outputs',{prompt_id:job},browser,undefined,undefined,f.adapter());
  assert.equal(JSON.parse(list.content[0].text).items[0].delivery_status,'ready');
  assert.equal(f.calls.filter(c=>c.method==='PUT').length,uploads);
  assert.equal(f.original.filter(c=>c.method==='GET').length,0);
});

test('GLB/SPZ reuse the current cleansed copy without transferring the original again',async()=>{
  for(const [filename,mime] of [['model.glb','model/gltf-binary'],['cloud.spz','application/octet-stream']]){
    const f=fixture();Object.assign(f.files[0],{filename,kind:'3d',mime,bytes:Buffer.alloc(64,1)});
    const original=await callSplit(noGeneration,'get_3d',{filename},browser,undefined,f.send,f.adapter());
    const copy=[...f.records.values()][0];Object.assign(copy,{bytes:Buffer.alloc(32,2),etag:'"clean-3d-v2"',cleansed:true});
    f.original.length=0;
    const current=await callSplit(noGeneration,'get_3d',{filename},browser,undefined,f.send,f.adapter());
    assert.equal(current.structuredContent.etag,'"clean-3d-v2"');assert.equal(current.structuredContent.size,32);
    assert.equal(current.structuredContent.delivery_ref.media_id,original.structuredContent.delivery_ref.media_id);
    const chunk=await callSplit(noGeneration,'read_3d_part',{filename,byte_offset:0,delivery_ref:current.structuredContent.delivery_ref},browser,undefined,f.send,f.adapter());
    assert.deepEqual(Buffer.from(chunk._meta['split/3dPart'],'base64'),copy.bytes);
    assert.equal(f.original.filter(c=>c.method==='GET').length,0);assert.equal(f.calls.filter(c=>c.method==='PUT').length,1);
    const old=await callSplit(noGeneration,'read_3d_part',{filename,byte_offset:0,delivery_ref:original.structuredContent.delivery_ref},browser,undefined,f.send,f.adapter());
    assert.equal(old.isError,true);
  }
});

test('redline reads the original with or without sharing and opens a private draft only on request',async()=>{
  const f=fixture(6), tokenPath='/review-session/'+'1'.repeat(64);
  const webm=Buffer.from([0x1a,0x45,0xdf,0xa3,0x93,0x42,0x82,0x84]);
  const longFolder=Array(4).fill('a'.repeat(200)).join('/');
  // The saved-media server counts Unicode code points and bounds the full relative path at 1280.
  const boundaryFolder=Array(5).fill('b'.repeat(252)).join('/')+'/😀😀';
  Object.assign(f.files[0],{filename:'first.webm',subfolder:longFolder,kind:'video',mime:'video/webm',bytes:webm});
  Object.assign(f.files[4],{filename:'boundary.mp4',subfolder:boundaryFolder,kind:'video',mime:'video/mp4',bytes:mediaBytes('video/mp4',40)});
  Object.assign(f.files[5],{...f.files[4],index:5,subfolder:boundaryFolder+'x'});
  Object.assign(f.files[2],{filename:'second.mp4',kind:'video',mime:'video/mp4',bytes:mediaBytes('video/mp4',48)});
  Object.assign(f.files[3],{filename:'third.mov',kind:'video'});
  let shareCalls=0,offline=false,sharedVersion=f.files[2].etag;
  const adapter=new MediaDelivery(config,async req=>{
    shareCalls++;
    if(offline) return new Response(null,{status:503});
    assert.equal(new URL(req.url).pathname,'/v1/video-review');
    assert.deepEqual(await req.json(),{prompt_id:job,output_path:'second.mp4'});
    return Response.json({base:origin+tokenPath+'/draft',stream:origin+tokenPath+'/stream',version:sharedVersion,label:'second.mp4',ref:{prompt_id:job,index:2}});
  });
  const rpc=async(method,params,adapter)=>{
    const req=new Request(browser+'/mcp',{method:'POST',headers:{'Content-Type':'application/json',Accept:'application/json, text/event-stream'},
      body:JSON.stringify({jsonrpc:'2.0',id:1,method,params})});
    return (await (await remoteMcp(req,noGeneration,browser,undefined,f.send,adapter)).json()).result;
  };
  const call=(name,args,delivery)=>rpc('tools/call',{name,arguments:{prompt_id:job,...args}},delivery);
  const reviewOpenIds=new Set();
  for(const delivery of [undefined,adapter]) {
    const {tools}=await rpc('tools/list',{},delivery);
    const tool=tools.find(t=>t.name==='open_split_video_review');
    assert.ok(tool);
    assert.equal(tools.some(t=>t.name==='open_split_review_share'),!!delivery);
    const resource=await rpc('resources/read',{uri:tool._meta.ui.resourceUri},delivery);
    assert.ok(resource.contents[0].text.includes("read_split_review_part"));
    assert.deepEqual(resource.contents[0]._meta.ui.csp.connectDomains,["blob:","data:",...(delivery ? [origin] : [])]);
    assert.deepEqual(resource.contents[0]._meta.ui.csp.resourceDomains,[browser,"blob:","data:"]);
    for(const [selector,expected,videoIndex] of [[{},f.files[2],0],[{output_index:2},f.files[2],0],[{output_index:0},f.files[0],1],[{output_index:4},f.files[4],2]]) {
      const result=await call('open_split_video_review',selector,delivery);
      assert.equal(result.isError,undefined,JSON.stringify(result));
      assert.equal(result.structuredContent.filename,expected.filename);
      assert.equal(new URL(result.structuredContent.url).searchParams.get('subfolder'),expected.subfolder);
      assert.equal(result.structuredContent.index,videoIndex);
      assert.equal(result._meta['split/review'].sharing,!!delivery);
      const openId=result.structuredContent.review_open_id;
      assert.equal(typeof openId,'string');
      assert.ok(openId && !reviewOpenIds.has(openId));
      reviewOpenIds.add(openId);
      const chunk=await call('read_split_review_part',{index:videoIndex,byte_offset:0,version:expected.etag},delivery);
      assert.deepEqual(Buffer.from(chunk._meta['split/videoPart'],'base64'),expected.bytes);
    }
    assert.equal((await call('open_split_video_review',{index:0,output_index:2},delivery)).isError,true);
    assert.equal((await call('open_split_video_review',{output_index:1},delivery)).isError,true);
    assert.equal((await call('open_split_video_review',{output_index:5},delivery)).isError,true);
    const unsupported=await call('open_split_video_review',{output_index:3},delivery);
    assert.equal(unsupported.isError,true);
    assert.match(unsupported.content[0].text,/MP4 or WebM/);
    assert.equal((await call('read_split_review_part',{index:0,byte_offset:0,version:'"old"'},delivery)).isError,true);
  }
  const stale=await call('open_split_review_share',{index:0,version:'"old"'},adapter);
  assert.equal(stale.isError,true);
  assert.match(stale.content[0].text,/video changed/);
  assert.equal(shareCalls,0);
  const shared=await call('open_split_review_share',{index:0,version:f.files[2].etag},adapter);
  assert.equal(shared._meta['pmd/review'].stream,origin+tokenPath+'/stream');
  assert.ok(!JSON.stringify(shared.content).includes(tokenPath));
  assert.equal(shared.structuredContent,undefined);
  sharedVersion='"new"';
  const changed=await call('open_split_review_share',{index:0},adapter);
  assert.equal(changed.isError,true);
  assert.match(changed.content[0].text,/video changed/);
  offline=true;
  assert.equal((await call('open_split_review_share',{index:0},adapter)).isError,true);
  assert.equal((await call('open_split_video_review',{index:0},adapter)).structuredContent.filename,'second.mp4');
  assert.equal(shareCalls,3);
  f.files[2].etag='W/"weak"';
  assert.equal((await call('open_split_video_review',{index:0})).isError,true);
});

test('old receivers can register a copy when they reject the optional remix origin',async()=>{
  const f=fixture();
  Object.assign(f.files[0],{filename:'clip.mp4',mime:'video/mp4',kind:'video',bytes:mediaBytes('video/mp4',32)});
  const registrations=[];
  const old=new MediaDelivery(config,async request=>{
    if(new URL(request.url).pathname==='/v1/media'){
      const body=await request.clone().json();
      registrations.push(body);
      if(body.remix_origin)return Response.json({error:{code:'unknown_field'}},{status:400});
    }
    return f.fetcher(request);
  });
  const result=await callSplit(noGeneration,'get_video',{prompt_id:job},browser,undefined,f.send,old);
  assert.equal(result.structuredContent.delivery_status,'ready');
  assert.equal(registrations.length,2);
  const {remix_origin,...legacy}=registrations[0];
  assert.equal(remix_origin.prompt_id,job);
  assert.deepEqual(registrations[1],legacy);
  assert.equal(f.calls.filter(c=>c.method==='PUT').length,1);
});

test('shared review URLs and output references must match the requested draft',async()=>{
  const draftPath='/review-session/'+'2'.repeat(64)+'/draft';
  const base=origin+draftPath;
  const source={label:'clip',version:'"v1"',base,stream:base.replace(/draft$/,'stream'),ref:{prompt_id:job,index:3}};
  for(const changes of [{base:base+'?'},{base:base+'#'},{base:'https://other.test'+draftPath},
    {base:origin+'/folder/..'+draftPath,stream:origin+'/folder/..'+draftPath.replace(/draft$/,'stream')},
    {stream:base},{ref:{prompt_id:job,index:4}},{ref:{prompt_id:randomUUID(),index:3}}]) {
    const adapter=new MediaDelivery(config,async()=>Response.json({...source,...changes}));
    await assert.rejects(adapter.openReview(job,{index:3}),/Invalid review session/);
  }
});

test('registrations use the job for direct audio/video and the global index for output pages',async()=>{
  for(const [kind,filename,mime] of [['audio','a.wav','audio/wav'],['video','v.mp4','video/mp4'],['image','image0.png','image/png'],['3d','scene.glb','model/gltf-binary']]) {
    const f=fixture();
    Object.assign(f.files[0],{kind,filename,mime,bytes:kind==='image'?png:mediaBytes(mime,48)});
    const timed=kind==='audio'||kind==='video';
    await callSplit(noGeneration,'get_'+kind,timed?{prompt_id:job.toUpperCase()}:{filename,subfolder:''},browser,undefined,f.send,f.adapter());
    const [registration]=f.calls.filter(c=>c.registration);
    assert.ok(registration);
    assert.deepEqual(registration.registration.remix_origin,timed?{prompt_id:job}:undefined);
  }
  const f=fixture(2);
  await deliveryOutputs(f.adapter(),f.send,{items:[{...f.files[1],index:7}],total:8,next_offset:null},true,job);
  assert.deepEqual(f.calls.find(c=>c.registration).registration.remix_origin,{prompt_id:job,index:7});
});

test('private chunk reads do not depend on an active share grant',async()=>{
  const f=fixture();
  Object.assign(f.files[0],{filename:'model.glb',kind:'3d',mime:'model/gltf-binary',bytes:Buffer.alloc(48,2)});
  const first=await callSplit(noGeneration,'get_3d',{filename:'model.glb'},browser,undefined,f.send,f.adapter());
  const adapter=f.adapter();Object.defineProperty(adapter,'sharing',{value:true});
  adapter.link=()=>assert.fail('Private reads must not request a public share');
  const result=await callSplit(noGeneration,'read_3d_part',{filename:'model.glb',byte_offset:0,delivery_ref:first.structuredContent.delivery_ref},browser,undefined,f.send,adapter);
  assert.equal(result.isError,undefined);
  assert.deepEqual(Buffer.from(result._meta['split/3dPart'],'base64'),f.files[0].bytes);
  assert.equal(result.structuredContent.url,undefined);
});

test('an explicit API migration uses the new host for authenticated requests and returned links',async()=>{
  const migrated='https://new-media.example.test', expires_at=new Date(Date.now()+86400000).toISOString();
  const etag='"unchanged"', url=migrated+'/s/'+'a'.repeat(64);
  const adapter=new MediaDelivery(config,async request=>{
    assert.equal(request.url,migrated+'/v1/media/'+job+'/share');
    assert.equal(request.headers.get('Authorization'),'Bearer '+token);
    return Response.json({media_id:job,etag,url,expires_at});
  },migrated+'/s/',migrated);
  assert.deepEqual(await adapter.link(job,etag,true),{url,expires_at});
  for(const invalid of ['http://insecure.test','https://invalid.test/path','https://user@invalid.test'])
    assert.throws(()=>new MediaDelivery(config,undefined,undefined,invalid));
});
