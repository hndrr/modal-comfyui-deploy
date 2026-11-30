import {useEffect,useRef,useState} from "react";
import {call,openLink,payload,type Args,type Result} from "./host";
import {Preview,mediaLink,type Target} from "./media";
type Row={index:number;filename:string;subfolder?:string;kind:string;size_bytes?:number;media_index?:number|null;delivery_ref?:unknown;url?:string};
type Page={items:Row[];next_offset:number|null;total:number};
const directTools=["get_image","get_audio","get_video","get_3d","open_split_video_review"];
export const isDirectMedia=(name:string)=>directTools.includes(name);
function targetFor(r:Row,id:string):Target|undefined {
  const file={filename:r.filename,subfolder:r.subfolder??""}, ref=r.delivery_ref?{delivery_ref:r.delivery_ref}:{};
  if(r.kind==="video" && /\.mp4$/i.test(r.filename) && r.media_index!=null)return {tool:"get_video",args:{prompt_id:id,index:r.media_index,...ref},label:r.filename};
  if(r.kind==="video"&&/\.(mp4|webm)$/i.test(r.filename))return {tool:"open_split_video_review",args:{prompt_id:id,output_index:r.index},label:r.filename};
  if(r.kind==="3d"||r.kind==="image"&&/\.(png|jpe?g|webp)$/i.test(r.filename))return {tool:r.kind==="3d"?"get_3d":"get_image",args:{...file,...(r.kind==="3d"?ref:{})},label:r.filename};
  if(r.kind==="audio"&&r.media_index!=null)return {tool:"get_audio",args:{prompt_id:id,index:r.media_index,...ref},label:r.filename};
}
async function upload(file:File,progress:(s:string)=>void) {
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
    if(r.next_offset!==offset+bytes.length)throw Error("受領した範囲が一致しません。");progress(Math.round(r.next_offset/file.size*100)+"%");}
  return call("upload_media",{upload_id,total_bytes:file.size});
}
export function Assets({tool,args,initial,promptId}:{tool:string;args:Args;initial?:Result;promptId?:string}) {
  const direct=isDirectMedia(tool);
  const [mode,setMode]=useState<"outputs"|"inputs">(["list_inputs","upload_media"].includes(tool)||tool==="inspect_media"&&args.filename?"inputs":"outputs");
  const [job,setJob]=useState(promptId??""),[history,setHistory]=useState<{prompt_id:string;number?:number}[]>([]),[query,setQuery]=useState(String(args.query??"")),[term,setTerm]=useState(query);
  const [rows,setRows]=useState<Row[]>([]),[next,setNext]=useState<number|null>(null),[index,select]=useState(0),[show,setShow]=useState(direct||!!promptId),[directTarget,setDirect]=useState<Target|undefined>(direct?{tool,args}:undefined);
  const [revision,bump]=useState(0),[loading,load]=useState(false),[failure,err]=useState(""),[report,note]=useState(""),[busy,act]=useState(false);
  const picker=useRef<HTMLInputElement>(null),sequence=useRef(0),list=useRef<HTMLDivElement>(null),scroll=useRef(0);
  const [annotating,annotate]=useState<{job:string;index:number}>();
  const selectionVersion=useRef(0);
  const firstPage=useRef(initial&&["list_inputs","list_outputs"].includes(tool)?initial:undefined);
  const selected=rows[index], identity=mode+job+term, selectedKey=identity+index, identityRef=useRef(selectedKey);identityRef.current=selectedKey;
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
    }catch(e){if(serial===sequence.current)err(String(e));return false}finally{if(serial===sequence.current)load(false)}
  }
  useEffect(()=>{note("")},[identity,!!directTarget]);
  useEffect(()=>{setRows([]);select(0);setNext(null);err("");load(false);
    if(mode==="inputs"||job&&!directTarget)void page();
    else if(mode==="outputs"&&!directTarget){let alive=true;void call("get_history",{action:"list",limit:100}).then(v=>{if(alive)setHistory((v as {items:typeof history}).items??[])}).catch(e=>{if(alive)err(String(e))});return()=>{alive=false}}
    return()=>{sequence.current++};
  },[identity,revision,!!directTarget]);
  function choose(i:number){selectionVersion.current++;annotate(undefined);scroll.current=list.current?.scrollTop??0;select(i);setShow(true);note("");}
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
  async function action(fn:()=>Promise<unknown>){if(busy)return;const from=selectedKey;act(true);
    try{const data=await fn();if(from===identityRef.current)note(typeof data==="string"?data:JSON.stringify(data,null,2))}catch(e){if(from===identityRef.current)note(String(e))}finally{act(false)}}
  const target=directTarget??(selected&&mode==="outputs"?(annotating?.job===job&&annotating.index===selected.index?{tool:"open_split_video_review",args:{prompt_id:job,output_index:selected.index},label:selected.filename}:targetFor(selected,job)):undefined);
  async function openReview(prompt_id:string, mediaIndex:number, filename:string){
    if(!directTarget&&selected){annotate({job,index:selected.index});return}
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
    }catch(error){if(selectionVersion.current===version)note(String(error))}
  }
  const fallback=selected&&new URL("/view?"+new URLSearchParams({type:"output",filename:selected.filename,subfolder:selected.subfolder??""}),window.splitDashboardConfig.browserOrigin).href;
  return <section><div className="toolbar"><button aria-pressed={mode==="outputs"} onClick={()=>{setMode("outputs");back()}}>出力</button><button aria-pressed={mode==="inputs"} onClick={()=>{setMode("inputs");back()}}>入力素材</button>
    {job&&mode==="outputs"&&<button onClick={()=>{setJob("");back()}}>ジョブを選ぶ</button>}</div>
    {mode==="inputs"&&<div className="toolbar"><form onSubmit={e=>{e.preventDefault();setTerm(query)}}><input aria-label="素材名" value={query} onChange={e=>setQuery(e.target.value)}/><button>検索</button></form>
      <input type="file" accept="image/*,audio/*,video/*" ref={picker} aria-label="アップロードする素材"/><button disabled={busy} onClick={()=>{const f=picker.current?.files?.[0];if(f)void action(async()=>{const r=await upload(f,note);bump(x=>x+1);return r})}}>アップロード</button></div>}
    {mode==="outputs"&&!job&&!directTarget&&<div className="list">{history.map(h=><button key={h.prompt_id} onClick={()=>setJob(h.prompt_id)}>{h.number!=null?"ジョブ "+h.number:h.prompt_id}</button>)}{!history.length&&!failure&&<p>出力を確認するジョブがありません。</p>}</div>}
    <div className={"workspace-split "+(show?"detail-open":"")+(directTarget?" direct-preview":"")}>
      <div className="asset-list list" ref={list} aria-label={mode==="outputs"?"出力一覧":"素材一覧"}>
        {rows.map((r,i)=><button className="asset-row" data-selected={i===index} key={r.index??r.filename} onClick={()=>choose(i)}><small>{r.kind.toUpperCase()}</small><strong>{r.filename}</strong></button>)}
        {next!=null&&<button disabled={loading} onClick={()=>void page(next)}>続きを表示</button>}
        {loading&&<p role="status">一覧を読み込み中…</p>}{!loading&&!failure&&!rows.length&&!directTarget&&(job||mode==="inputs")&&<p>ファイルはありません。</p>}</div>
      <div className="asset-detail">{(directTarget||selected)&&<div className="toolbar"><button className={directTarget?"":"mobile-only"} onClick={back}>一覧に戻る</button>
        {!directTarget&&mode==="outputs"&&<><button aria-label="前の出力" disabled={index===0} onClick={()=>move(-1)}>←</button><span>{index+1} / {rows.length}{next!=null?"＋":""}</span><button aria-label="次の出力" disabled={index+1>=rows.length&&next===null} onClick={()=>move(1)}>→</button></>}</div>}
        {target&&<Preview key={target.tool+JSON.stringify(target.args)} target={target} initial={directTarget?.tool===tool?initial:undefined}
          onReview={i=>{if(i.prompt_id)void openReview(i.prompt_id,i.index??0,i.filename)}}/>}
        {selected&&!target&&<><h2>{selected.filename}</h2>{mode==="outputs"&&fallback&&<button onClick={()=>void openLink(mediaLink(selected.url)??fallback)}>保存ページを開く</button>}</>}
        {!directTarget&&selected&&<div className="toolbar"><button disabled={busy} onClick={()=>void action(()=>call("inspect_media",mode==="inputs"?{filename:selected.filename}:{prompt_id:job,index:selected.index}))}>情報を調べる</button>
          {mode==="outputs"&&selected.kind!=="3d"&&<button disabled={busy} onClick={()=>void action(()=>call("reuse_output",{prompt_id:job,index:selected.index}))}>入力素材に追加</button>}</div>}
      </div></div>{report&&<pre role="status">{report}</pre>}{failure&&<p role="alert">{failure} <button onClick={()=>bump(x=>x+1)}>再取得</button></p>}</section>
}
