import {useEffect,useRef,useState} from "react";
import {createRoot} from "react-dom/client";
import {H3Form,UpscaleForm,type FormApi,type InputPage,type UpscaleSource} from "./forms";
import {PHASE_LABEL,STATUS_LABEL,determinate,duration,tone,type Job} from "../dashboard/jobs";
import "../dashboard/dashboard.css";
import "./studio.css";

// Standalone page for the dedicated Tela/VSR workers. It only calls the same-origin REST API.
const API="/studio/api/v1/",STORE="split-studio-jobs",PART=8*1024**2;
const TERMINAL=new Set(["completed","failed","cancelled","not_found"]);
type Output={index:number;filename:string;kind:string;url:string};
type Tracked={prompt_id:string;tool:string;created:number};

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
};

// The jobs API reads at most 64 IDs, so the list keeps the newest 64.
const MAX_TRACKED=64;
function load():Tracked[]{try{const v=JSON.parse(localStorage.getItem(STORE)??"[]");return Array.isArray(v)?v.slice(0,MAX_TRACKED):[]}catch{return []}}

function Outputs({id,onUpscale}:{id:string;onUpscale:(s:UpscaleSource)=>void}){
  const [items,setItems]=useState<Output[]|null>(),[error,setError]=useState(""),[attempt,retry]=useState(0);
  useEffect(()=>{setItems(undefined);setError("");void request<{outputs?:Output[]|null;outputs_error?:string}>(`jobs/${id}`)
    .then(v=>{if(v.outputs_error)setError(v.outputs_error);else setItems(v.outputs??null)}).catch(e=>setError(String(e.message??e)))},[id,attempt]);
  if(error)return <p className="msg" data-tone="error">{error}<button type="button" onClick={()=>retry(n=>n+1)}>再読み込み</button></p>;
  if(items===undefined)return <p className="muted">出力を確認中…</p>;
  if(!items?.length)return <p className="muted">表示できる出力はありません。</p>;
  return <div className="studio-outputs">{items.map(o=><figure key={o.index}>
    {o.kind==="video"?<video src={o.url} controls preload="metadata"/>:o.kind==="image"?<img src={o.url} alt={o.filename}/>:o.kind==="audio"?<audio src={o.url} controls/>:null}
    <figcaption className="row-actions"><a href={o.url} target="_blank" rel="noopener">{o.filename}</a>
      {o.kind==="video"&&<button type="button" onClick={()=>onUpscale({source_prompt_id:id,output_index:o.index})}>2倍に拡大</button>}</figcaption>
  </figure>)}</div>;
}

function Studio(){
  const [tab,setTab]=useState<"h3"|"upscale">("h3"),[source,setSource]=useState<UpscaleSource>();
  const [tracked,setTracked]=useState<Tracked[]>(load),[jobs,setJobs]=useState(new Map<string,Job>()),[status,setStatus]=useState("");
  const [open,setOpen]=useState<string>(),timer=useRef<ReturnType<typeof setTimeout>>(undefined);
  useEffect(()=>{localStorage.setItem(STORE,JSON.stringify(tracked))},[tracked]);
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
  },[ids]);
  function submitted(tool:string){return (prompt_id:string)=>{setTracked(t=>[{prompt_id,tool,created:Date.now()},...t.filter(x=>x.prompt_id!==prompt_id)].slice(0,MAX_TRACKED));setOpen(prompt_id)}}
  async function cancel(id:string){try{await request(`jobs/${id}/cancel`,{method:"POST"});setTracked(t=>[...t])}catch(e){setStatus((e as Error).message)}}
  return <main className="app"><header className="app-header"><strong>Split Studio</strong><small>Tela・VSR の専用ワーカー</small></header>
    <div role="tablist" aria-label="ジョブの種類">
      {(["h3","upscale"] as const).map(t=><button key={t} role="tab" aria-selected={tab===t} onClick={()=>setTab(t)}>{t==="h3"?"生成（H3）":"アップスケール"}</button>)}
    </div>
    <div hidden={tab!=="h3"}><H3Form api={api} onSubmitted={submitted("generate_h3")}/></div>
    <div hidden={tab!=="upscale"}><UpscaleForm api={api} source={source} onSubmitted={submitted("upscale_video")}/></div>
    <section className="panel" style={{marginTop:16}}><h2>このブラウザから投入したジョブ</h2>
      {status&&<p className="muted" role="status">{status}</p>}
      {!tracked.length&&<p className="empty">まだジョブはありません。</p>}
      <ul className="rows">{tracked.map(t=>{const j=jobs.get(t.prompt_id),done=j?.status==="completed";
        const progress=j&&determinate(j);
        return <li key={t.prompt_id}>
          <div className="row-actions"><span className="status-chip" data-tone={j?tone(j):"queue"}>{j?STATUS_LABEL[j.status]??j.status:"確認中"}</span>
            <strong>{t.tool==="generate_h3"?"H3":"アップスケール"}</strong>
            <code className="small">{t.prompt_id}</code>
            {progress?.percent&&<strong>動画生成 {progress.value}%</strong>}
            <span className="muted small">{[j?.phase&&!TERMINAL.has(j.status)?PHASE_LABEL[j.phase]??j.phase:null,j?.gpu,duration(j?.elapsed_seconds)].filter(Boolean).join("・")}</span>
            {j&&!TERMINAL.has(j.status)&&<button type="button" data-variant="danger" onClick={()=>void cancel(t.prompt_id)}>中止</button>}
            {done&&<button type="button" aria-expanded={open===t.prompt_id} onClick={()=>setOpen(open===t.prompt_id?undefined:t.prompt_id)}>出力</button>}
            <button type="button" onClick={()=>setTracked(x=>x.filter(y=>y.prompt_id!==t.prompt_id))}>一覧から外す</button>
          </div>
          {j?.error&&<p className="msg" data-tone="error">{[j.error.exception_type,j.error.exception_message].filter(Boolean).join(": ")}</p>}
          {done&&open===t.prompt_id&&<Outputs id={t.prompt_id} onUpscale={s=>{setSource(s);setTab("upscale");scrollTo({top:0})}}/>}
        </li>})}</ul>
    </section>
  </main>;
}
createRoot(document.getElementById("root")!).render(<Studio/>);
