import {useEffect,useRef,useState} from "react";
import {createRoot} from "react-dom/client";
import {Button,Dialog,Heading,Modal,ModalOverlay,ProgressBar,Tab,TabList,TabPanel,Tabs,type Key} from "react-aria-components";
import {H3Form,UpscaleForm,type FormApi,type ModelPage,type InputPage,type UpscaleSource} from "./forms";
import {PHASE_LABEL,STATUS_LABEL,determinate,duration,tone,type Job} from "../dashboard/jobs";
import "../dashboard/dashboard.css";
import "./studio.css";

// Standalone page for the dedicated Tela/VSR workers. It only calls the same-origin REST API.
const API="/studio/api/v1/",STORE="split-studio-jobs",PART=8*1024**2;
const TERMINAL=new Set(["completed","failed","cancelled","not_found"]);
type Output={index:number;filename:string;kind:string;url:string};
type Tracked={prompt_id:string;tool:string;created:number;prompt?:string};

// Every call is safe to repeat (request_id and upload IDs make retries idempotent), so a 503 while the
// split CPU starts is retried a few times before the error reaches the form.
async function request<T>(path:string,init:RequestInit={}):Promise<T>{
  let r=await fetch(API+path,{...init,headers:typeof init.body==="string"?{"Content-Type":"application/json"}:init.headers});
  for(let retry=0;r.status===503&&retry<10;retry++){
    await new Promise(done=>setTimeout(done,1000*Number(r.headers.get("Retry-After")||2)));
    r=await fetch(API+path,{...init,headers:typeof init.body==="string"?{"Content-Type":"application/json"}:init.headers});
  }
  const text=await r.text();let data:unknown=text;
  try{data=JSON.parse(text)}catch{/* plain-text errors come from the proxy */}
  if(!r.ok)throw Error(data&&typeof data==="object"&&"error" in data?String(data.error):`HTTP ${r.status}: ${text.slice(0,200)}`);
  return data as T;
}

const api:FormApi={
  listModels:(category,offset)=>request<ModelPage>(`models/${category}?offset=${offset}`),
  listInputs:(kind,offset)=>request<InputPage>("inputs?"+new URLSearchParams({limit:"100",offset:String(offset),...(kind?{kind}:{})})),
  async upload(file,progress){
    if(!file.size||file.size>256*1024**2)throw Error("256 MiB以下のファイルを選んでください。");
    const name=new TextEncoder().encode(file.name),hash=new Uint8Array(await crypto.subtle.digest("SHA-256",await file.arrayBuffer()));
    const key=new Uint8Array(32+name.length);key.set(hash);key.set(name,32);
    const id=Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256",key)),n=>n.toString(16).padStart(2,"0")).join("");
    type Receipt={complete:boolean;next_offset:number;filename?:string};
    let r=await request<Receipt>(`uploads/${id}?name=${encodeURIComponent(file.name)}`,{method:"POST"});
    while(!r.complete&&r.next_offset<file.size){
      const offset=r.next_offset,part=file.slice(offset,offset+PART);
      r=await request<Receipt>(`uploads/${id}?offset=${offset}`,{method:"PUT",body:part,headers:{"Content-Type":"application/octet-stream"}});
      if(r.next_offset!==offset+part.size)throw Error("受領した範囲が一致しません。");
      progress(Math.round(r.next_offset/file.size*100));
    }
    if(!r.complete)r=await request<Receipt>(`uploads/${id}?total=${file.size}`,{method:"POST"});
    if(!r.filename)throw Error("アップロード結果を確認できません。");
    return r.filename;
  },
  submit:(tool,args)=>request(tool==="generate_h3"?"jobs/h3":"jobs/upscale",{method:"POST",body:JSON.stringify(args)}),
  enhance:async(prompt,mode)=>(await request<{prompt:string}>("prompt/enhance",{method:"POST",body:JSON.stringify({prompt,mode})})).prompt,
};

// The jobs API reads at most 64 IDs, so the list keeps the newest 64.
const MAX_TRACKED=64;
function load():Tracked[]{try{const v=JSON.parse(localStorage.getItem(STORE)??"[]");return Array.isArray(v)?v.slice(0,MAX_TRACKED):[]}catch{return []}}

// A completed job's outputs never change: cards and the detail view share one read per job,
// while thumbnails load one at a time so a long library does not burst the split CPU.
const outputReads=new Map<string,Promise<Output[]|null>>();
let readQueue:Promise<unknown>=Promise.resolve();
function readOutputs(id:string){
  let read=outputReads.get(id);
  if(!read){
    read=request<{outputs?:Output[]|null;outputs_error?:string}>(`jobs/${id}`)
      .then(v=>{if(v.outputs_error)throw Error(v.outputs_error);return v.outputs??null});
    outputReads.set(id,read);read.catch(()=>outputReads.delete(id));
  }
  return read;
}
function useOutputs(id:string|undefined,immediate=false){
  const [state,setState]=useState<{items?:Output[]|null;error?:string}>({}),[attempt,setAttempt]=useState(0);
  useEffect(()=>{
    if(!id)return;let live=true;setState({});
    const read=immediate?readOutputs(id):readQueue.then(()=>readOutputs(id));
    if(!immediate)readQueue=read.catch(()=>{});
    read.then(items=>{if(live)setState({items})},(e:Error)=>{if(live)setState({error:e.message})});
    return()=>{live=false};
  },[id,attempt,immediate]);
  return {...state,retry:()=>setAttempt(n=>n+1)};
}

const toolLabel=(tool:string)=>tool==="generate_h3"?"H3":"アップスケール";
const when=(ms:number)=>new Date(ms).toLocaleString("ja-JP",{month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit"});
const stateLabel=(j:Job|undefined)=>j?TERMINAL.has(j.status)?STATUS_LABEL[j.status]??j.status:PHASE_LABEL[j.phase]??j.phase:"確認中";

function Thumb({t,j}:{t:Tracked;j?:Job}){
  const frame=useRef<HTMLSpanElement>(null),[seen,setSeen]=useState(false);
  const done=j?.status==="completed";
  useEffect(()=>{
    if(!done||seen||!frame.current)return;
    const observer=new IntersectionObserver(([entry])=>{
      if(entry.isIntersecting){setSeen(true);observer.disconnect()}
    });
    observer.observe(frame.current);
    return ()=>observer.disconnect();
  },[done,seen]);
  const {items,error}=useOutputs(done&&seen?t.prompt_id:undefined);
  const media=items?.find(o=>o.kind==="video"||o.kind==="image");
  const progress=j&&determinate(j);
  let content;
  if(media)content=media.kind==="video"?<video src={media.url} muted loop playsInline preload="metadata"/>:<img src={media.url} alt="" loading="lazy"/>;
  else if(j&&TERMINAL.has(j.status)&&(!done||error||items!==undefined))
    content=<div className="s-thumb-note" data-tone={tone(j)}>{done?error?"出力を読み込めません":"プレビューなし":stateLabel(j)}</div>;
  else content=<div className="s-pending"><span>{done?"読み込み中…":stateLabel(j)}</span>
    {progress&&<span className="s-bar" aria-hidden><span style={{width:`${progress.value/progress.max*100}%`}}/></span>}</div>;
  return <span className="s-thumb" ref={frame}>{content}</span>;
}

function Detail({t,j,onClose,onUpscale,onCancelled,onRemove}:{t:Tracked;j?:Job;onClose:()=>void;onUpscale:(s:UpscaleSource)=>void;onCancelled:()=>void;onRemove:()=>void}){
  const done=j?.status==="completed",{items,error,retry}=useOutputs(done?t.prompt_id:undefined,true),progress=j&&determinate(j);
  const [cancelState,setCancelState]=useState<"idle"|"sending"|"accepted">("idle"),[cancelError,setCancelError]=useState("");
  const cancelRequested=cancelState==="accepted"||j?.cancel_requested;
  async function cancel(){
    if(cancelState!=="idle"||cancelRequested)return;
    setCancelState("sending");setCancelError("");
    try{
      const result=await request<{status?:string}|null>(`jobs/${t.prompt_id}/cancel`,{method:"POST"});
      if(result?.status!=="cancel_requested"&&result?.status!=="cancelled")throw Error("ジョブの中止を確認できませんでした。");
      setCancelState("accepted");onCancelled();
    }catch(e){setCancelState("idle");setCancelError((e as Error).message)}
  }
  return <div className="s-detail">
    <div className="s-detail-media">
      {!done?<div className="s-pending"><span>{stateLabel(j)}</span></div>
        :error?<p className="s-detail-note">{error} <Button className="s-button" onPress={retry}>再読み込み</Button></p>
        :items===undefined?<p className="s-detail-note">出力を確認中…</p>
        :!items?.length?<p className="s-detail-note">表示できる出力はありません。</p>
        :items.map(o=><figure key={o.index}>
          {o.kind==="video"?<video src={o.url} controls autoPlay={o===items[0]} loop playsInline preload="metadata"/>:o.kind==="image"?<img src={o.url} alt={o.filename}/>:o.kind==="audio"?<audio src={o.url} controls/>:null}
          <figcaption><a href={o.url} target="_blank" rel="noopener" download={o.filename}>{o.filename}</a>
            {o.kind==="video"&&<Button className="s-button" onPress={()=>onUpscale({source_prompt_id:t.prompt_id,output_index:o.index})}>2倍に拡大</Button>}</figcaption>
        </figure>)}
    </div>
    <div className="s-detail-info">
      <div className="s-detail-head"><Heading slot="title">{toolLabel(t.tool)}</Heading>
        <Button className="s-close" aria-label="閉じる" onPress={onClose}>×</Button></div>
      <span className="status-chip" data-tone={j?tone(j):"queue"}>{j?STATUS_LABEL[j.status]??j.status:"確認中"}</span>
      {progress&&<ProgressBar className="s-progress" value={progress.value} maxValue={progress.max} aria-label="動画生成の進捗">
        {({valueText,percentage})=><><span>{progress.percent?`動画生成 ${valueText}`:`${progress.value} / ${progress.max}`}</span><span className="s-bar"><span style={{width:`${percentage}%`}}/></span></>}
      </ProgressBar>}
      {t.prompt&&<p className="s-detail-prompt">{t.prompt}</p>}
      {j?.error&&<p className="msg" data-tone="error">{[j.error.exception_type,j.error.exception_message].filter(Boolean).join(": ")}</p>}
      <dl className="s-facts">
        {j&&!TERMINAL.has(j.status)&&<><dt>段階</dt><dd>{PHASE_LABEL[j.phase]??j.phase}</dd></>}
        <dt>GPU</dt><dd>{j?.gpu??"—"}</dd><dt>経過</dt><dd>{duration(j?.elapsed_seconds)}</dd>
        <dt>投入</dt><dd>{when(t.created)}</dd><dt>prompt_id</dt><dd><code>{t.prompt_id}</code></dd>
      </dl>
      <div className="s-actions">
        {j&&!TERMINAL.has(j.status)&&<Button className="s-button s-danger" isDisabled={cancelState==="sending"||cancelRequested} onPress={()=>void cancel()}>
          {cancelRequested?"中止を依頼しました":cancelState==="sending"?"中止を依頼中…":"中止"}</Button>}
        <Button className="s-button" onPress={onRemove}>一覧から外す</Button>
      </div>
      {cancelError&&<p className="msg" data-tone="error" role="alert">{cancelError}</p>}
    </div>
  </div>;
}

function Studio(){
  const [tab,setTab]=useState<Key>("h3"),[source,setSource]=useState<UpscaleSource>();
  const [tracked,setTracked]=useState<Tracked[]>(load),[jobs,setJobs]=useState(new Map<string,Job>()),[status,setStatus]=useState("");
  const [open,setOpen]=useState<string>(),timer=useRef<ReturnType<typeof setTimeout>>(undefined);
  const [storageFailed,setStorageFailed]=useState(false),[refresh,setRefresh]=useState(0);
  useEffect(()=>{
    try{localStorage.setItem(STORE,JSON.stringify(tracked));setStorageFailed(false)}
    catch{setStorageFailed(true)}
  },[tracked]);
  const ids=tracked.map(t=>t.prompt_id).join(",");
  useEffect(()=>{
    // Each poll takes a ticket; a newer poll (tab shown again) makes older replies stale.
    let active=true,epoch=0;
    async function poll(){
      clearTimeout(timer.current);const run=++epoch;if(!active||document.hidden||!ids)return;
      try{
        const data=await request<{jobs?:Job[];status?:string}>(`jobs?ids=${ids}`);
        if(!active||run!==epoch)return;
        if(data.status==="starting"){setStatus("CPU起動中…");timer.current=setTimeout(poll,2000);return}
        const rows=new Map((data.jobs??[]).map(j=>[j.prompt_id,j]));
        setJobs(rows);setStatus("");
        timer.current=setTimeout(poll,[...rows.values()].some(j=>!TERMINAL.has(j.status))?5000:30000);
      }catch(e){if(active&&run===epoch){setStatus((e as Error).message);timer.current=setTimeout(poll,5000)}}
    }
    void poll();document.addEventListener("visibilitychange",poll);
    return()=>{active=false;clearTimeout(timer.current);document.removeEventListener("visibilitychange",poll)};
  },[ids,refresh]);
  function submitted(tool:string){return (prompt_id:string,prompt:string)=>setTracked(t=>[{prompt_id,tool,created:Date.now(),prompt},...t.filter(x=>x.prompt_id!==prompt_id)].slice(0,MAX_TRACKED))}
  const current=tracked.find(t=>t.prompt_id===open);
  return <div className="studio">
    <header className="s-header"><span className="s-logo" aria-hidden/><strong>Split Studio</strong><small>Tela・VSR の専用ワーカー</small>
      {status&&<span className="s-status" role="status">{status}</span>}</header>
    <main className="s-main">
      {storageFailed&&<p role="status">このブラウザにジョブ履歴を保存できません。ページを閉じると今回の変更は失われます。</p>}
      {tracked.length?<><h1 className="s-section">このブラウザから投入したジョブ</h1>
        <ul className="s-grid">{tracked.map(t=>{const j=jobs.get(t.prompt_id),running=j&&!TERMINAL.has(j.status);
          return <li key={t.prompt_id} className="s-card" data-running={running||undefined}
            onPointerEnter={e=>void e.currentTarget.querySelector("video")?.play().catch(()=>{})} onPointerLeave={e=>e.currentTarget.querySelector("video")?.pause()}>
            <Button className="s-card-button" onPress={()=>setOpen(t.prompt_id)}>
              <Thumb t={t} j={j}/>
              <span className="s-card-caption">
                <span className="s-card-prompt">{t.prompt||t.prompt_id}</span>
                <span className="s-card-meta">{j?.status!=="completed"&&<span className="status-chip" data-tone={j?tone(j):"queue"}>{stateLabel(j)}</span>}
                  <span>{toolLabel(t.tool)}</span><span>{when(t.created)}</span></span>
              </span>
            </Button>
          </li>})}</ul></>
        :<div className="s-hero"><h1>何を作りますか？</h1><p>プロンプトを書き、必要なら画像や動画を添えて生成します。投入したジョブはここに並びます。</p></div>}
    </main>
    <div className="s-dock">
      <Tabs className="s-composer" selectedKey={tab} onSelectionChange={setTab}>
        <TabList className="s-tabs" aria-label="ジョブの種類">
          <Tab id="h3" className="s-tab">生成（H3）</Tab><Tab id="upscale" className="s-tab">2倍に拡大（VSR）</Tab>
        </TabList>
        <TabPanel id="h3" shouldForceMount className="s-panel"><H3Form api={api} onSubmitted={submitted("generate_h3")}/></TabPanel>
        <TabPanel id="upscale" shouldForceMount className="s-panel"><UpscaleForm api={api} source={source} onSubmitted={submitted("upscale_video")}/></TabPanel>
      </Tabs>
    </div>
    <ModalOverlay className="s-overlay" isDismissable isOpen={!!current} onOpenChange={o=>{if(!o)setOpen(undefined)}}>
      <Modal className="s-modal"><Dialog className="s-dialog">
        {current&&<Detail key={current.prompt_id} t={current} j={jobs.get(current.prompt_id)} onClose={()=>setOpen(undefined)} onCancelled={()=>setRefresh(n=>n+1)}
          onRemove={()=>{setTracked(x=>x.filter(y=>y.prompt_id!==current.prompt_id));setOpen(undefined)}}
          onUpscale={s=>{setSource(s);setTab("upscale");setOpen(undefined)}}/>}
      </Dialog></Modal>
    </ModalOverlay>
  </div>;
}
createRoot(document.getElementById("root")!).render(<Studio/>);
