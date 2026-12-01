import {test} from 'node:test';
import assert from 'node:assert/strict';
import {createServer} from 'node:http';
import {mkdtemp,rm} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {invoke} from './remote-call.mjs';

test('unsaved editor conversion uses live node definitions and preserves the source document',async t=>{
  const requests=[];
  const server=createServer((req,res)=>{
    requests.push([req.method,req.url,req.headers['x-modal-execution-mode']]);
    res.end(JSON.stringify({
      EmptyImage:{name:'EmptyImage',input:{required:{width:['INT',{default:64}]}},output:['IMAGE'],output_name:['IMAGE']},
      SaveImage:{name:'SaveImage',input:{required:{images:['IMAGE']}},output:[],output_name:[]},
    }));
  });
  await new Promise(r=>server.listen(0,'127.0.0.1',r));
  t.after(()=>new Promise(r=>server.close(r)));
  const convert=async(workflow,format)=>invoke({name:'convert_split_workflow',arguments:{workflow,format}},tmpdir(),'http://127.0.0.1:'+server.address().port);
  const api={'1':{class_type:'EmptyImage',inputs:{width:96}},'2':{class_type:'SaveImage',inputs:{images:['1',0]}}};
  const canvas=JSON.parse((await convert(api,'ui')).content[0].text).workflow;
  canvas.links=canvas.links.map(([id,origin_id,origin_slot,target_id,target_slot,type])=>
    ({id,origin_id,origin_slot,target_id,target_slot,type}));
  canvas.groups=[{title:'入力',bounding:[20,30,200,160]}];
  canvas.nodes[0].properties.extension_marker='keep';
  const saved=structuredClone(canvas);
  const output=JSON.parse((await convert(canvas,'api')).content[0].text);
  assert.equal(output.workflow['1'].inputs.width,96);
  assert.deepEqual(output.workflow['2'].inputs.images,['1',0]);
  assert.deepEqual(canvas,saved);
  canvas.nodes[0].type='UnavailableCustomNode';
  const skipped=await convert(canvas,'api');
  assert.ok(skipped.isError);
  assert.match(skipped.content[0].text,/UnavailableCustomNode/);
  assert.deepEqual(requests,Array(3).fill(['GET','/object_info','split']));
});

test('node choices list combo values of the requested types only',async t=>{
  const server=createServer((req,res)=>res.end(JSON.stringify({
    Loader:{input:{required:{model:['MODEL'],ckpt_name:[['a.safetensors','b.safetensors']],seed:['INT'],text:['STRING',{forceInput:true}]},optional:{mode:['COMBO',{options:['x','y']}]}}},
    Image:{input:{required:{image:[['a.png'],{image_upload:true}],size:['FLOAT,INT'],count:['INT',null]}},input_order:{required:['size','image','count']}},
    Other:{input:{required:{name:[['hidden']]}}},
  })));
  await new Promise(r=>server.listen(0,'127.0.0.1',r));
  t.after(()=>new Promise(r=>server.close(r)));
  const read=types=>invoke({name:'read_split_node_choices',arguments:{node_types:types}},tmpdir(),'http://127.0.0.1:'+server.address().port);
  const result=JSON.parse((await read(['Loader','Image','Missing'])).content[0].text);
  assert.deepEqual(result.choices,{Loader:{ckpt_name:['a.safetensors','b.safetensors'],mode:['x','y']},Image:{image:['a.png']}});
  assert.deepEqual(result.widgets,{Loader:['ckpt_name','seed','mode'],Image:['size','image','upload','count']});
  assert.equal((await read(['toString','__proto__','constructor'])).content[0].text,'{"choices":{},"widgets":{}}');
  await assert.rejects(read('Loader'),/node_types/);
});

test('CPU runs the pinned package against its loopback split gateway',async t=>{
  const dir=await mkdtemp(join(tmpdir(),'split-remote-'));
  t.after(()=>rm(dir,{recursive:true,force:true}));
  const requests=[];
  const server=createServer((req,res)=>{
    requests.push([req.url,req.headers['x-modal-execution-mode']]);
    res.setHeader('content-type','application/json');
    res.end(JSON.stringify({EmptyImage:{name:'EmptyImage',display_name:'EmptyImage',input:{required:{width:['INT']}},output:['IMAGE'],output_name:['IMAGE'],category:'image'}}));
  });
  await new Promise(r=>server.listen(0,'127.0.0.1',r));
  t.after(()=>new Promise(r=>server.close(r)));
  const result=await invoke({name:'create_workflow',arguments:{action:'node_info',node_type:'EmptyImage',refresh:true}},
    dir,'http://127.0.0.1:'+server.address().port);
  assert.ok(!result.isError,JSON.stringify(result.content));
  assert.match(result.content[0].text,/width/);
  assert.ok(requests.some(([url,mode])=>url.startsWith('/object_info') && mode==='split'));
  await assert.rejects(invoke({name:'get_image',arguments:{action:'get',filename:'output.png'}},dir),/Unsupported action/);
});

test('saved workflows use the pinned library with encoded names and no path access',async t=>{
  const dir=await mkdtemp(join(tmpdir(),'split-workflow-'));
  t.after(()=>rm(dir,{recursive:true,force:true}));
  const name='日本語/短い 動画.json', graph={'1':{class_type:'EmptyImage',inputs:{width:64}}};
  const seen=[];
  const server=createServer((req,res)=>{
    seen.push(req.url);
    res.setHeader('content-type','application/json');
    if (decodeURIComponent(req.url).includes(name)) res.end(JSON.stringify(graph));
    else res.end(JSON.stringify([name]));
  });
  await new Promise(r=>server.listen(0,'127.0.0.1',r));
  t.after(()=>new Promise(r=>server.close(r)));
  const invokeWorkflow=args=>invoke({name:'get_workflow',arguments:args},dir,'http://127.0.0.1:'+server.address().port);
  for(const filename of ['/absolute.json','../secrets.json','a/%2e%2e/file.json','C:/private.json']){
    await assert.rejects(invokeWorkflow({action:'get',filename}));
  }
  await assert.rejects(invokeWorkflow({action:'list',path:'/tmp'}));
  const listing=await invokeWorkflow({action:'list'});
  assert.match(listing.content[0].text,/日本語/);
  for(const format of ['api','ui']){
    const result=await invokeWorkflow({action:'get',filename:name,format});
    assert.deepEqual(JSON.parse(result.content[0].text),graph);
  }
  assert.ok(seen.some(u=>u.includes(encodeURIComponent('workflows/'+name))));
});

test('analyze/query a saved graph, save a new name and surface overwrite conflicts',async t=>{
  const dir=await mkdtemp(join(tmpdir(),'split-create-'));
  t.after(()=>rm(dir,{recursive:true,force:true}));
  const graph={'1':{class_type:'EmptyImage', inputs:{width:64,height:64}},'2':{class_type:'SaveImage',inputs:{images:['1',0]}}};
  const saved=new Map(), seen=[];
  const server=createServer(async(req,res)=>{
    const url=new URL(req.url,'http://localhost');
    res.setHeader('content-type','application/json');
    if (url.pathname.includes('/userdata/')) {
      const name=decodeURIComponent(url.pathname.split('/').at(-1));
      if(req.method==='POST') {
        seen.push([name,url.search,req.headers['x-modal-execution-mode']]);
        if(saved.has(name)){res.writeHead(409);res.end('{}');return;}
        const chunks=[];for await(const chunk of req)chunks.push(chunk);
        saved.set(name,JSON.parse(Buffer.concat(chunks)));res.end('{}');return;
      }
      res.end(JSON.stringify(saved.get(name)??graph));return;
    }
    res.end('{}');
  });
  await new Promise(r=>server.listen(0,'127.0.0.1',r));t.after(()=>new Promise(r=>server.close(r)));
  const run=(name,args)=>invoke({name,arguments:args},dir,'http://127.0.0.1:'+server.address().port);
  for(const action of ['query','analyze']) {
    const result=await run('get_workflow',{action,filename:'source.json',...(action==='query'?{types:['EmptyImage']}:{})});
    assert.ok(!result.isError,JSON.stringify(result));assert.match(result.content[0].text,/EmptyImage|SaveImage/i);
  }
  const args={action:'save',filename:'日本語/コピー.json',workflow:{nodes:[],links:[]}};
  assert.ok(!(await run('save_workflow',args)).isError);
  assert.ok((await run('save_workflow',args)).isError);
  assert.deepEqual(seen,Array(2).fill(['workflows/日本語/コピー.json','?overwrite=false','split']));
  assert.deepEqual([...saved.values()],[args.workflow]);
  const calc=await run('calculate',{spec:'64 * 64'});
  assert.match(calc.content[0].text,/4096/);
});
