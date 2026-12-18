import {useEffect,useRef,useState} from "react";
import {upscaleArgs} from "../src/h3-options.ts";
import {call,clearInputPages,openLink,payload,type Args,type Result} from "./host";
import {Preview,mediaLink,type Target} from "./media";
import {Facts,bytes,errorText} from "./facts";
import {STATUS_LABEL,duration,tone,type Job} from "./jobs";
type Row={index:number;filename:string;subfolder?:string;kind:string;size_bytes?:number;media_index?:number|null;delivery_ref?:unknown;url?:string};
type Page={items:Row[];next_offset:number|null;total:number};
type File_={filename:string;subfolder?:string;type?:string};
type HistoryJob=Job&{outputs?:Record<string,Record<string,unknown>>};
type Report={tone:"ok"|"error";text?:string;facts?:unknown;promptId?:string};
const directTools=["get_image","get_audio","get_video","get_3d","open_split_video_review"];
export const isDirectMedia=(name:string)=>directTools.includes(name);
const KIND_LABEL:Record<string,string>={image:"画像",video:"動画",audio:"音声","3d":"3D",none:"出力なし"};
const IMAGE=/\.(png|jpe?g|webp|gif)$/i;
const kindOf=(name:string)=>IMAGE.test(name)?"image":/\.(mp4|mov|webm|mkv)$/i.test(name)?"video":/\.(mp3|wav|flac|ogg|opus|m4a)$/i.test(name)?"audio":/\.(glb|spz)$/i.test(name)?"3d":"file";

// Thumbnails are cached for the page's lifetime. null means "no thumbnail" and shows the type badge.
// Every mounted caller is notified, so a fetch that outlives the effect that started it still shows up.
const thumbs=new Map<string,string|null>(),asked=new Set<string>(),listeners=new Set<()=>void>();
const thumbKey=(f:File_)=>(f.subfolder?f.subfolder+"/":"")+f.filename;
function useThumbnails(files:File_[]) {
  const [,bump]=useState(0);
  const key=files.map(thumbKey).join("\n");
  useEffect(()=>{const f=()=>bump(n=>n+1);listeners.add(f);return()=>{listeners.delete(f)}},[]);
  useEffect(()=>{
    const missing=files.filter(f=>IMAGE.test(f.filename)&&!asked.has(thumbKey(f)));
    if(!missing.length)return;
    missing.forEach(f=>asked.add(thumbKey(f)));
    void(async()=>{
      for(let i=0;i<missing.length;i+=24){
        const chunk=missing.slice(i,i+24);
        try{
          const r=await call("read_split_thumbnails",{files:chunk.map(f=>({filename:f.filename,subfolder:f.subfolder??""}))}) as {items?:(File_&{data?:string;mimeType?:string})[]};
          for(const it of r.items??[])thumbs.set(thumbKey(it),it.data?`data:${it.mimeType};base64,${it.data}`:null);
        }catch{chunk.forEach(f=>thumbs.set(thumbKey(f),null))}
        listeners.forEach(f=>f());
      }
    })();
  },[key]);
  return (f:File_)=>thumbs.get(thumbKey(f));
}
function Thumb({src,kind}:{src?:string|null;kind:string}) {
  return <span className="thumb" data-kind={kind}>{src?<img src={src} alt="" loading="lazy"/>:<span className="badge">{KIND_LABEL[kind]??"ファイル"}</span>}</span>;
}
function jobFiles(job:HistoryJob):File_[] {
  return Object.values(job.outputs??{}).flatMap(node=>Object.values(node).flatMap(v=>Array.isArray(v)?v as File_[]:[]))
    .filter(f=>f&&typeof f.filename==="string"&&f.type==="output");
}
function targetFor(r:Row,id:string):Target|undefined {
  const file={filename:r.filename,subfolder:r.subfolder??""}, ref=r.delivery_ref?{delivery_ref:r.delivery_ref}:{};
  if(r.kind==="video" && /\.mp4$/i.test(r.filename) && r.media_index!=null)return {tool:"get_video",args:{prompt_id:id,index:r.media_index,...ref},label:r.filename};
  if(window.splitDashboardConfig.linkBase===undefined && r.kind==="video" && /\.(mp4|webm)$/i.test(r.filename))
    return {tool:"open_split_video_review",args:{prompt_id:id,output_index:r.index},label:r.filename};
  if(r.kind==="3d"||r.kind==="image"&&/\.(png|jpe?g|webp)$/i.test(r.filename))return {tool:r.kind==="3d"?"get_3d":"get_image",args:{...file,...(r.kind==="3d"?ref:{})},label:r.filename};
  if(r.kind==="audio"&&r.media_index!=null)return {tool:"get_audio",args:{prompt_id:id,index:r.media_index,...ref},label:r.filename};
}
export async function upload(file:File,progress:(percent:number)=>void) {
  if(!file.size||file.size>256*1024**2)throw Error("256 MiB以下のファイルを選んでください。");
  const name=new TextEncoder().encode(file.name),hash=await crypto.subtle.digest("SHA-256",await file.arrayBuffer());
  const key=new Uint8Array(32+name.length);key.set(new Uint8Array(hash));key.set(name,32);
  const upload_id=Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256",key)),n=>n.toString(16).padStart(2,"0")).join("");
  type Receipt={complete:boolean;next_offset:number;filename?:string};
  let r=await call("upload_media",{upload_id,filename:file.name}) as Receipt;
  if(r.complete)return r;
  while(r.next_offset<file.size){const offset=r.next_offset,bytes=new Uint8Array(await file.slice(offset,offset+1024**2).arrayBuffer());
    let binary="";for(let i=0;i<bytes.length;i+=8192)binary+=String.fromCharCode(...bytes.subarray(i,i+8192));
    r=await call("upload_media",{upload_id,offset,data:btoa(binary)}) as Receipt;
    if(r.next_offset!==offset+bytes.length)throw Error("受領した範囲が一致しません。");progress(Math.round(r.next_offset/file.size*100));}
  return call("upload_media",{upload_id,total_bytes:file.size}) as Promise<Receipt>;
}
function JobPicker({jobs,failure,onPick}:{jobs:HistoryJob[];failure:string;onPick:(id:string)=>void}) {
  const thumb=useThumbnails(jobs.map(j=>jobFiles(j).find(f=>IMAGE.test(f.filename))).filter((f):f is File_=>!!f));
  if(!jobs.length)return failure?null:<p className="empty">出力を確認できるジョブはまだありません。</p>;
  return <div className="job-picker" role="list" aria-label="出力のあるジョブ">{jobs.map(j=>{
    const files=jobFiles(j),first=files.find(f=>IMAGE.test(f.filename));
    return <button role="listitem" key={j.prompt_id} className="job-pick" onClick={()=>onPick(j.prompt_id)}>
      <Thumb src={first?thumb(first):null} kind={files.length?kindOf((first??files[0]).filename):"none"}/>
      <span className="job-pick-main"><strong>{j.title??(j.number!=null?`ジョブ #${j.number}`:j.prompt_id.slice(0,8))}</strong>
        <span className="muted">{[j.gpu,duration(j.elapsed_seconds),`出力${files.length}件`].filter(Boolean).join("・")}</span></span>
      <span className="status-chip" data-tone={tone(j)}>{STATUS_LABEL[j.status]??j.status}</span>
    </button>})}</div>;
}
export function Assets({tool,args,initial,promptId,onJob}:{tool:string;args:Args;initial?:Result;promptId?:string;onJob:(id:string)=>void}) {
  const direct=isDirectMedia(tool);
  const [mode,setMode]=useState<"outputs"|"inputs">(["list_inputs","upload_media"].includes(tool)||tool==="inspect_media"&&args.filename?"inputs":"outputs");
  const [job,setJob]=useState(promptId??""),[history,setHistory]=useState<HistoryJob[]>([]),[query,setQuery]=useState(String(args.query??"")),[term,setTerm]=useState(query);
  const [rows,setRows]=useState<Row[]>([]),[next,setNext]=useState<number|null>(null),[index,select]=useState(0),[show,setShow]=useState(direct||!!promptId),[directTarget,setDirect]=useState<Target|undefined>(direct?{tool,args}:undefined);
  const [revision,bump]=useState(0),[loading,load]=useState(false),[failure,err]=useState(""),[report,setReport]=useState<Report>(),[busy,act]=useState(false);
  const [dragging,setDragging]=useState(false),[percent,setPercent]=useState<number|null>(null);
  const picker=useRef<HTMLInputElement>(null),sequence=useRef(0),list=useRef<HTMLDivElement>(null),scroll=useRef(0);
  const [upscaleModel,setUpscaleModel]=useState("flashvsr");
  const upscaleRequests=useRef(new Map<string,string>());
  const [annotating,annotate]=useState<{job:string;index:number}>();
  const selectionVersion=useRef(0);
  const firstPage=useRef(initial&&["list_inputs","list_outputs"].includes(tool)?initial:undefined);
  const selected=rows[index], identity=mode+job+term, selectedKey=identity+index, identityRef=useRef(selectedKey);identityRef.current=selectedKey;
  const thumb=useThumbnails(mode==="outputs"?rows.filter(r=>r.kind==="image"):[]);
  async function page(offset=0) {
    const serial=++sequence.current;load(true);err("");
    try{
      const launch=firstPage.current;
      firstPage.current=undefined;
      const value=launch?payload(launch):await call(mode==="outputs"?"list_outputs":"list_inputs",mode==="outputs"?{prompt_id:job,offset,limit:32}:{query:term,offset,limit:32});
      if(serial!==sequence.current)return false;
      if(launch?.isError)throw Error(typeof value==="string"?value:"一覧を取得できませんでした。");
      if(!value||typeof value!=="object"||!("items" in value)||!Array.isArray(value.items))throw Error("ファイル一覧の形式を確認できません。");
      const p=value as Page;
      setRows(old=>offset?[...old,...p.items]:p.items);setNext(p.next_offset);
      if(!offset&&mode==="outputs"&&typeof args.index==="number"){const i=p.items.findIndex(r=>r.index===args.index);if(i>=0)select(i)}
      return true;
    }catch(e){if(serial===sequence.current)err(errorText(e));return false}finally{if(serial===sequence.current)load(false)}
  }
  useEffect(()=>{setReport(undefined)},[identity,!!directTarget]);
  useEffect(()=>{setRows([]);select(0);setNext(null);err("");load(false);
    if(mode==="inputs"||job&&!directTarget)void page();
    // Refresh the job list whenever the picker shows, keeping the previous rows until it arrives.
    if(mode==="outputs"&&!directTarget&&(!job||!history.length)){let alive=true;void call("get_history",{action:"list",limit:100}).then(v=>{if(alive)setHistory((v as {items?:HistoryJob[]}).items??[])}).catch(e=>{if(alive&&!job)err(errorText(e))});return()=>{alive=false;sequence.current++}}
    return()=>{sequence.current++};
  },[identity,revision,!!directTarget]);
  function choose(i:number){selectionVersion.current++;annotate(undefined);scroll.current=list.current?.scrollTop??0;select(i);setShow(true);setReport(undefined);}
  function back(){selectionVersion.current++;setShow(false);if(directTarget)setDirect(undefined);requestAnimationFrame(()=>{if(list.current)list.current.scrollTop=scroll.current})}
  function move(delta:number){
    const i=index+delta;
    if(i>=0&&i<rows.length)choose(i);
    else if(i===rows.length&&next!==null&&!loading){
      const version=selectionVersion.current;
      void page(next).then(ok=>{if(ok&&selectionVersion.current===version)choose(i)});
    }
  }
  useEffect(()=>{function key(e:KeyboardEvent){if(e.defaultPrevented||directTarget||mode!=="outputs"||!selected||!show||e.altKey||e.ctrlKey||e.metaKey||(e.target as Element).closest("input,textarea,select,video,[contenteditable],#rl"))return;
    if(e.key==="ArrowLeft"||e.key==="ArrowRight"){e.preventDefault();move(e.key==="ArrowLeft"?-1:1)}}
    window.addEventListener("keydown",key);return()=>window.removeEventListener("keydown",key)},[selected,show,next,loading,directTarget,mode]);
  async function action(fn:()=>Promise<Report>){if(busy)return;const from=selectedKey;act(true);
    try{const r=await fn();if(from===identityRef.current)setReport(r)}catch(e){if(from===identityRef.current)setReport({tone:"error",text:errorText(e)})}finally{act(false)}}
  async function upscale():Promise<Report> {
    const source=mode==="inputs"?{filename:selected.filename}:{source_prompt_id:job,output_index:selected.index};
    const args={...source,...upscaleArgs(upscaleModel)};
    const key=JSON.stringify(args);
    const requestId=upscaleRequests.current.get(key)??crypto.randomUUID();
    upscaleRequests.current.set(key,requestId);
    const result=await call("upscale_video",{...args,request_id:requestId}) as {prompt_id?:string};
    if(!result?.prompt_id)throw Error("受付結果を確認できません。もう一度押すと、同じ依頼を確認します。");
    upscaleRequests.current.delete(key);
    return {tone:"ok",text:"アップスケールを受け付けました。",promptId:result.prompt_id};
  }
  function startUpload(file:File|undefined){
    if(!file)return;
    void action(async()=>{setPercent(0);try{const r=await upload(file,setPercent);bump(x=>x+1);return {tone:"ok",text:`アップロードしました: ${r.filename??file.name}`}}finally{setPercent(null);if(picker.current)picker.current.value=""}});
  }
  const target=directTarget??(selected&&mode==="outputs"?(annotating?.job===job&&annotating.index===selected.index?{tool:"open_split_video_review",args:{prompt_id:job,output_index:selected.index},label:selected.filename}:targetFor(selected,job)):undefined);
  async function openReview(prompt_id:string, mediaIndex:number, filename:string){
    let offset:number|null=0;
    const version=++selectionVersion.current;
    try{
      while(offset!==null){
        const page=await call("list_outputs",{prompt_id,offset,limit:32}) as Page;
        if(selectionVersion.current!==version)return;
        const item=page.items.find(row=>row.kind==="video"&&row.media_index===mediaIndex&&row.filename===filename);
        if(item){setDirect({tool:"open_split_video_review",args:{prompt_id,output_index:item.index},label:filename});return}
        offset=page.next_offset;
      }
      throw Error("この動画の出力番号を確認できません。");
    }catch(error){if(selectionVersion.current===version)setReport({tone:"error",text:errorText(error)})}
  }
  const pageLink=mediaLink(selected?.url);
  function openOriginal(){
    const params=new URLSearchParams({type:"output",filename:selected.filename,subfolder:selected.subfolder??""});
    void openLink(new URL("/view?"+params,window.splitDashboardConfig.browserOrigin).href);
  }
  const current=history.find(h=>h.prompt_id===job);
  const choosing=mode==="outputs"&&!job&&!directTarget;
  return <section className="assets">
    <div className="toolbar">
      <div className="segmented" role="group" aria-label="表示する素材">
        <button aria-pressed={mode==="outputs"} onClick={()=>{setMode("outputs");back()}}>出力</button>
        <button aria-pressed={mode==="inputs"} onClick={()=>{setMode("inputs");back()}}>入力素材</button>
      </div>
      {job&&mode==="outputs"&&!directTarget&&<>
        <button onClick={()=>{setJob("");back()}}>← ジョブを選び直す</button>
        <span className="job-heading"><strong>{current?.title??(current?.number!=null?`ジョブ #${current.number}`:job.slice(0,8))}</strong>
          {current&&<span className="status-chip" data-tone={tone(current)}>{STATUS_LABEL[current.status]??current.status}</span>}
          {current&&<span className="muted">{duration(current.elapsed_seconds)}</span>}</span>
        <button onClick={()=>onJob(job)}>ジョブの詳細へ</button>
      </>}
    </div>
    {mode==="inputs"&&<>
      <div className={"dropzone"+(dragging?" over":"")} onDragOver={e=>{e.preventDefault();setDragging(true)}} onDragLeave={()=>setDragging(false)}
        onDrop={e=>{e.preventDefault();setDragging(false);startUpload(e.dataTransfer.files[0])}}>
        <span>画像・音声・動画をここにドロップ（256 MiBまで）</span>
        <button disabled={busy} onClick={()=>picker.current?.click()}>ファイルを選ぶ</button>
        <input hidden type="file" accept="image/*,audio/*,video/*" ref={picker} onChange={e=>startUpload(e.target.files?.[0])}/>
        {percent!==null&&<span className="upload-progress"><progress max={100} value={percent}/>{percent}%</span>}
      </div>
      <form className="toolbar" onSubmit={e=>{e.preventDefault();setTerm(query)}}><input type="search" aria-label="素材名" placeholder="素材名で絞り込む" value={query} onChange={e=>setQuery(e.target.value)}/><button>検索</button>
        <button type="button" disabled={loading} onClick={()=>{clearInputPages();bump(x=>x+1)}}>一覧を更新</button>
      </form>
    </>}
    {report&&<div className="msg" data-tone={report.tone} role="status">{report.text}{report.promptId&&<button onClick={()=>onJob(report.promptId!)}>ジョブを開く</button>}{report.facts!==undefined&&<Facts value={report.facts}/>}</div>}
    {failure&&<p className="msg" data-tone="error" role="alert">{failure} <button onClick={()=>bump(x=>x+1)}>再取得</button></p>}
    {choosing?<JobPicker jobs={history} failure={failure} onPick={id=>{setJob(id);setShow(false)}}/>:
    <div className={"workspace-split "+(show?"detail-open":"")+(directTarget?" direct-preview":"")}>
      <div className={"asset-list list"+(mode==="outputs"?" grid":"")} ref={list} aria-label={mode==="outputs"?"出力一覧":"素材一覧"}>
        {rows.map((r,i)=><button className="asset-row" data-selected={i===index} key={r.index??r.filename} onClick={()=>choose(i)} title={r.filename}>
          {mode==="outputs"?<Thumb src={r.kind==="image"?thumb(r):null} kind={r.kind}/>:<span className="badge">{KIND_LABEL[r.kind]??r.kind}</span>}
          <span className="asset-name">{r.filename}</span>
          {mode==="inputs"&&r.size_bytes!=null&&<small>{bytes(r.size_bytes)}</small>}
        </button>)}
        {next!=null&&<button className="more" disabled={loading} onClick={()=>void page(next)}>続きを表示</button>}
        {loading&&<p className="muted" role="status">一覧を読み込み中…</p>}{!loading&&!failure&&!rows.length&&!directTarget&&<p className="empty">{mode==="inputs"?"素材はありません。上の欄からアップロードできます。":"このジョブには出力ファイルがありません。"}</p>}</div>
      <div className="asset-detail">{(directTarget||selected)&&<div className="toolbar"><button className={directTarget?"":"mobile-only"} onClick={back}>一覧に戻る</button>
        {!directTarget&&mode==="outputs"&&<><button aria-label="前の出力" disabled={index===0} onClick={()=>move(-1)}>←</button><span>{index+1} / {rows.length}{next!=null?"＋":""}</span><button aria-label="次の出力" disabled={index+1>=rows.length&&next===null} onClick={()=>move(1)}>→</button></>}</div>}
        {target&&<Preview key={target.tool+JSON.stringify(target.args)} target={target} initial={directTarget?.tool===tool?initial:undefined}
          onReview={directTarget?i=>{if(i.prompt_id)void openReview(i.prompt_id,i.index??0,i.filename)}:undefined}/>}
        {selected&&!target&&<div className="preview"><h2>{selected.filename}</h2>{mode==="outputs"&&<div className="toolbar">
          {pageLink&&new URL(pageLink).pathname!=="/view"&&<button onClick={()=>void openLink(pageLink)}>保存ページを開く</button>}
          <button onClick={openOriginal}>原本を開く（Modal）</button>
        </div>}</div>}
        {!directTarget&&selected?.kind==="video"&&kindOf(selected.filename)==="video"&&<div className="toolbar">
          {mode==="outputs"&&target?.tool!=="open_split_video_review"&&/\.(mp4|webm)$/i.test(selected.filename)&&<button onClick={()=>annotate({job,index:selected.index})}>動画に赤入れ</button>}
          <label>アップスケールモデル <select value={upscaleModel} disabled={busy} onChange={e=>setUpscaleModel(e.target.value)}>
            <option value="flashvsr">FlashVSR+ Turbo</option><option value="relayvsr">RelayVSR X2</option><option value="relayvsr4">RelayVSR X4</option>
          </select></label>
          <button disabled={busy} onClick={()=>void action(upscale)}>{upscaleArgs(upscaleModel).scale??2}倍に拡大</button>
        </div>}
        {!directTarget&&selected&&<div className="toolbar"><button disabled={busy} onClick={()=>void action(async()=>({tone:"ok",facts:await call("inspect_media",mode==="inputs"?{filename:selected.filename}:{prompt_id:job,index:selected.index})}))}>情報を調べる</button>
          {mode==="outputs"&&selected.kind!=="3d"&&<button disabled={busy} onClick={()=>void action(async()=>{const r=await call("reuse_output",{prompt_id:job,index:selected.index}) as {filename?:string};return {tone:"ok",text:`入力素材に追加しました: ${r.filename??selected.filename}`}})}>入力素材に追加</button>}</div>}
      </div></div>}
  </section>
}
