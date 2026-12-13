import {useEffect,useRef,useState} from "react";
import {createRoot} from "react-dom/client";
import {Button,Dialog,Heading,Modal,ModalOverlay,ProgressBar} from "react-aria-components";
import {H3Form,UpscaleForm,type H3Draft,type UpscaleSource} from "../dashboard/forms";
import {PHASE_LABEL,STATUS_LABEL,determinate,duration,tone,type Job} from "../dashboard/jobs";
import "../dashboard/dashboard.css";
import "./studio.css";

import {API,api,request,mediaUrl} from "./api";
import type {Source} from "../src/studio-project";
import {MusicForm,type MusicArgs} from "../dashboard/music-form";
import {Takes,type Take,type TakeJob} from "./takes";
import {Editor,type EditRequest} from "./editor";
import {Icon,Tool,Empty} from "./ui";
const pages=["Create","Music","Editor","Library","Tools"] as const;
type Page=typeof pages[number];
const STORE="split-studio-jobs";
type Row={waveform?:Take["waveform"];prompt_id:string;tool:string;created:number;arguments?:MusicArgs|H3Draft|{model:string};outputs:Output[];gpu?:string;seconds?:number};
type Listing={items:Row[];next_offset:number|null};
type Project={id:string;name:string;updated:number};
type Copy={media_id:string;filename:string;kind:Source["kind"];created:number;prompt_id:string|null;output_index:number|null;thumbnail:0|1};
type MediaPage={enabled:boolean;items:Copy[];next_offset:number|null};
function source(t:Tracked,o:Output):Source{
  return {id:t.prompt_id+"-"+o.index,name:o.filename,kind:o.kind,media:o.media,
    ...(o.unlinked?{}:{job:t.prompt_id,index:o.index})};
}
const TERMINAL=new Set(["completed","failed","cancelled","not_found"]);
type Output={index:number;filename:string;kind:Source["kind"];url:string;media?:string;thumbnail?:boolean;unlinked?:boolean};
type Tracked={prompt_id:string;tool:string;created:number;prompt?:string;row?:Row;args?:Row['arguments'];status?:Job['status']};

// The jobs API reads at most 64 IDs, so the list keeps the newest 64.
const MAX_TRACKED=64;
function load():Tracked[]{try{const v=JSON.parse(localStorage.getItem(STORE)??"[]");return Array.isArray(v)?v.slice(0,MAX_TRACKED):[]}catch{return []}}

// Media copies are the only files the gallery may load automatically.
const toolLabel=(tool:string)=>tool==="generate_h3"?"H3":tool==="generate_music"?"Music":tool==="upscale_video"?"アップスケール":"Split";
const when=(ms:number)=>new Date(ms).toLocaleString("ja-JP",{month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit"});
const stateLabel=(j:Job|undefined)=>j?TERMINAL.has(j.status)?STATUS_LABEL[j.status]??j.status:PHASE_LABEL[j.phase]??j.phase:"端末の履歴";

function Thumb({t,j}:{t:Tracked;j?:Job}){
  const media=t.row?.outputs[0],progress=j&&determinate(j);
  let content;
  if(j?.status==="completed"&&t.args&&"stop_after_step" in t.args)
    content=<div className="s-thumb-note">ステップ {t.args.stop_after_step} で途中保存</div>;
  else if(media?.kind==="audio")content=<span className="audio-tile"><Icon name="Music" size={48}/></span>;
  else if(media?.media&&(media.thumbnail||media.kind==="image"))
    content=<img loading="lazy" alt="" src={media.thumbnail?API+"media/"+media.media+"/thumbnail":media.url}/>;
  else if(media?.media)content=<video src={media.url} muted loop playsInline preload="metadata"/>;
  else if(!j||TERMINAL.has(j.status))
    content=<div className="s-thumb-note" data-tone={j?tone(j):undefined}>{media?"Modal に保存済み":stateLabel(j)}</div>;
  else content=<div className="s-pending"><span>{stateLabel(j)}</span>
    {progress&&<span className="s-bar" aria-hidden><span style={{width:`${progress.value/progress.max*100}%`}}/></span>}</div>;
  return <span className="s-thumb">{content}</span>;
}

function Detail({t,j:snapshot,onClose,onUpscale,onCancelled,onRemove,onEdit,onReuse}:{onEdit:(s:Source)=>void;onReuse:(resume?:boolean)=>void;t:Tracked;j?:Job;onClose:()=>void;onUpscale:(s:UpscaleSource)=>void;onCancelled:()=>void;onRemove:()=>void}){
  const [checked,check]=useState<Job&{outputs?:Output[]}>(),[reading,read]=useState(false),[error,failed]=useState("");
  const j=checked??snapshot,progress=j&&determinate(j);
  const items=t.row?.outputs??checked?.outputs;
  const [allowOriginal,allow]=useState(false);
  async function loadOriginal(){
    read(true);failed("");
    try{
      if(!t.row){
        const job=await request<Job&{outputs?:Output[];outputs_error?:string}>("jobs/"+encodeURIComponent(t.prompt_id));
        if(job.outputs_error)throw Error(job.outputs_error);
        check(job);
      }
      allow(true);
    }catch(e){failed((e as Error).message)}finally{read(false)}
  }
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
  const stop=t.args&&"stop_after_step" in t.args?t.args.stop_after_step:undefined;
  return <div className="s-detail">
    <div className="s-detail-media">
      {stop&&j?.status==="completed"?<p className="s-detail-note">ステップ {stop} で途中保存しました。再開すると動画を生成します。</p>
        :(!j||j.status==="completed"&&!items?.[0]?.media&&!allowOriginal)?
        <div className="s-detail-note"><Button className="s-button" isDisabled={reading} onPress={()=>void loadOriginal()}>
          {reading?"読み込み中…":"Modalから読み込む（CPU起動）"}</Button>{error&&<p role="alert">{error}</p>}</div>
        :j.status!=="completed"?<div className="s-thumb-note"><span>{stateLabel(j)}</span></div>
        :!items?.length?<p className="s-detail-note">表示できる出力はありません。</p>
        :items.map(o=><figure key={o.index}>
          {o.kind==="video"?<video src={o.url} controls autoPlay={o===items[0]} loop playsInline preload="metadata"/>:o.kind==="image"?<img src={o.url} alt={o.filename}/>:o.kind==="audio"?<audio src={o.url} controls/>:null}
          <figcaption><a href={o.url} target="_blank" rel="noopener" download={o.filename}>{o.filename}</a>
            {t.row&&<Button className="s-button" onPress={()=>onEdit(source(t,o))}>Editorで開く</Button>}
            {o.kind==="video"&&!o.unlinked&&<Button className="s-button" onPress={()=>onUpscale({source_prompt_id:t.prompt_id,output_index:o.index})}>拡大</Button>}</figcaption>
        </figure>)}
    </div>
    <div className="s-detail-info">
      <div className="s-detail-head"><Heading slot="title">{toolLabel(t.tool)}</Heading>
        <Button className="s-close" aria-label="閉じる" onPress={onClose}>×</Button></div>
      <span className="status-chip" data-tone={j?tone(j):"queue"}>{j?STATUS_LABEL[j.status]??j.status:"端末の履歴"}</span>
      {progress&&<ProgressBar className="s-progress" value={progress.value} maxValue={progress.max} aria-label="生成の進捗">
        {({valueText,percentage})=><><span>{progress.percent?`生成 ${valueText}`:`${progress.value} / ${progress.max}`}</span><span className="s-bar"><span style={{width:`${percentage}%`}}/></span></>}
      </ProgressBar>}
      {t.prompt&&<p className="s-detail-prompt">{t.prompt}</p>}
      {j?.error&&<p className="msg" data-tone="error">{[j.error.exception_type,j.error.exception_message].filter(Boolean).join(": ")}</p>}
      <dl className="s-facts">
        {j&&!TERMINAL.has(j.status)&&<><dt>段階</dt><dd>{PHASE_LABEL[j.phase]??j.phase}</dd></>}
        <dt>GPU</dt><dd>{j?.gpu??"—"}</dd><dt>経過</dt><dd>{duration(j?.elapsed_seconds)}</dd>
        <dt>投入</dt><dd>{when(t.created)}</dd><dt>{items?.[0]?.unlinked?"media_id":"prompt_id"}</dt><dd><code>{t.prompt_id}</code></dd>
      </dl>
      <div className="s-actions">
        {j&&!TERMINAL.has(j.status)&&<Button className="s-button s-danger" isDisabled={cancelState==="sending"||cancelRequested} onPress={()=>void cancel()}>
          {cancelRequested?"中止を依頼しました":cancelState==="sending"?"中止を依頼中…":"中止"}</Button>}
        {stop&&j?.status==="completed"&&<Button className="s-button" onPress={()=>onReuse(true)}>途中から再開</Button>}
        {t.args&&t.tool!=="upscale_video"&&<Button className="s-button" onPress={()=>onReuse()}>設定を再利用</Button>}
        {!t.row&&<Button className="s-button" onPress={onRemove}>一覧から外す</Button>}
      </div>
      {cancelError&&<p className="msg" data-tone="error" role="alert">{cancelError}</p>}
    </div>
  </div>;
}

function Studio(){
  const [upscale,setSource]=useState<UpscaleSource>();
  const [page,show]=useState<Page>("Create"),[menu,toggle]=useState(false),[settings,configure]=useState(false);
  const [kind,filter]=useState(""),[query,search]=useState(""),[compact,density]=useState(false);
  const [listed,list]=useState<Row[]>([]),[offset,next]=useState<number|null>(null),[more,append]=useState(0);
  const [enabled,enable]=useState<boolean>(),[archive,saveArchive]=useState<Row[]>([]),[archiveNext,moreArchive]=useState<number|null>(null);
  const [syncing,sync]=useState(false),[syncError,syncFailed]=useState("");
  const [pending,watch]=useState<string[]>([]),[pollPaused,pausePoll]=useState(false);
  // Media copies arrive after job completion. Never restore this wait from browser history.
  const copyUntil=useRef(new Map<string,number>());
  const [projects,setProjects]=useState<Project[]>([]),[problem,report]=useState(""),[loading,wait]=useState(false);
  const [h3,draft]=useState<H3Draft|{sound:string}>(),[song,compose]=useState<MusicArgs>(),[edits,setEdits]=useState<EditRequest[]>([]);
  const [sending,setSending]=useState<MusicArgs>();
  const [mobileForm,write]=useState(true),finder=useRef<HTMLInputElement>(null);
  const [tracked,setTracked]=useState<Tracked[]>(load),[jobs,setJobs]=useState(new Map<string,Job>()),[status,setStatus]=useState("");
  const [open,setOpen]=useState<string>(),timer=useRef<ReturnType<typeof setTimeout>>(undefined);
  const [storageFailed,setStorageFailed]=useState(false),[refresh,setRefresh]=useState(0);
  useEffect(()=>{
    try{localStorage.setItem(STORE,JSON.stringify(tracked));setStorageFailed(false)}
    catch{setStorageFailed(true)}
  },[tracked]);
  // Never restart polling for IDs restored from localStorage or on a gallery refresh.
  const ids=pending.join(",");
  useEffect(()=>{
    if(!ids||pollPaused)return;
    // Each poll takes a ticket; a newer poll (tab shown again) makes older replies stale.
    let active=true,epoch=0,failures=0;
    async function poll(){
      clearTimeout(timer.current);const run=++epoch;if(!active||document.hidden||!ids)return;
      try{
        const data=await request<{jobs?:Job[];status?:string}>(`jobs?ids=${ids}`);
        if(!active||run!==epoch)return;
        if(data.status==="starting"){failures=0;setStatus("生成ジョブを確認中…");timer.current=setTimeout(poll,2000);return}
        if(!data.jobs?.length)throw Error("進捗を取得できませんでした。");
        failures=0;
        const rows=new Map(data.jobs.map(j=>[j.prompt_id,j]));
        setJobs(prev=>new Map([...prev,...rows]));setStatus("");
        const done=[...rows.values()].filter(j=>TERMINAL.has(j.status));
        if(done.length){
          setTracked(prev=>prev.map(t=>rows.has(t.prompt_id)?{...t,status:rows.get(t.prompt_id)!.status}:t));
          watch(prev=>prev.filter(id=>!done.some(j=>j.prompt_id===id)));
          const completed=done.filter(j=>j.status==="completed");
          if(completed.length){
            for(const j of completed){
              const args=tracked.find(t=>t.prompt_id===j.prompt_id)?.args;
              if(!args||!("stop_after_step" in args))copyUntil.current.set(j.prompt_id,Date.now()+20_000);
            }
            append(0);setRefresh(n=>n+1);
          }
        }else timer.current=setTimeout(poll,5000);
      }catch(e){
        if(!active||run!==epoch)return;
        if(++failures>3){
          pausePoll(true);setStatus("通信に失敗したため、進捗の自動確認を一時停止しました。");return;
        }
        setStatus((e as Error).message+" 5秒後に進捗を再確認します。");
        timer.current=setTimeout(poll,5000);
      }
    }
    void poll();document.addEventListener("visibilitychange",poll);
    return()=>{active=false;clearTimeout(timer.current);document.removeEventListener("visibilitychange",poll)};
  },[ids,pollPaused]);
  function submitted(tool:string){
    return (prompt_id:string,prompt:string,args?:Row["arguments"])=>{
      pausePoll(false);setStatus("");
      watch(prev=>[prompt_id,...prev.filter(id=>id!==prompt_id)].slice(0,MAX_TRACKED));
      append(0);filter("");search("");
      setTracked(t=>[{prompt_id,tool,created:Date.now(),prompt,args},...t.filter(x=>x.prompt_id!==prompt_id)].slice(0,MAX_TRACKED));
    }
  }
  function go(p:Page){
    toggle(false);setOpen(undefined);search("");filter("");append(0);show(p);
  }
  function edit(a:EditRequest){setEdits(q=>[...q,a]);go("Editor")}
  function reuse(t:Tracked,resume=false){
    if(!t.args)return;
    if(t.tool==="generate_music"){compose({...t.args as MusicArgs});write(true);go("Music")}
    else{
      const settings={...t.args as H3Draft};
      if(resume&&settings.stop_after_step){
        settings.resume_step=settings.stop_after_step;settings.resume_from=t.prompt_id;
        delete settings.stop_after_step;
      }
      draft(settings);go("Create");
    }
  }
  async function sendSound(blob:Blob){
    const sound=await api.upload(new File([blob],"studio-mix.wav",{type:"audio/wav"}),()=>{});
    draft({sound});go("Create");
  }
  function focusSearch(){
    go("Library");requestAnimationFrame(()=>finder.current?.focus());
  }
  useEffect(()=>{
    const key=(e:KeyboardEvent)=>{
      if((e.metaKey||e.ctrlKey)&&e.key.toLowerCase()==="k"){e.preventDefault();focusSearch()}
      if(e.key==="Escape"){toggle(false);configure(false)}
    };
    window.addEventListener("keydown",key);return()=>window.removeEventListener("keydown",key);
  },[]);
  async function loadArchive(offset=0){
    sync(true);syncFailed("");
    try{
      const data=await request<Listing>("library?limit=32&offset="+offset);
      saveArchive(prev=>[...(offset?prev:[]),...data.items]);moreArchive(data.next_offset);
      if(!offset)setProjects((await request<{items:Project[]}>("projects")).items);
    }catch(e){syncFailed((e as Error).message)}finally{sync(false)}
  }
  const pageTool=page==="Music"?"generate_music":page==="Tools"?"upscale_video":page==="Create"?"generate_h3":undefined;
  const mediaKind=page==="Music"?"audio":page==="Tools"?"upscale":page==="Create"?"h3":kind;
  useEffect(()=>{
    if(page==="Editor")return;
    let live=true,retry:ReturnType<typeof setTimeout>|undefined;
    wait(true);report("");
    if(!more){list([]);next(null)}
    const read=()=>request<MediaPage>("media?kind="+mediaKind+"&limit=32&offset="+more).then(data=>{
      if(!live)return;
      enable(data.enabled);
      const items=new Map<string,Row>();
      for(const item of data.items){
        const {filename,media_id,created,kind,prompt_id,output_index}=item;
        const linked=prompt_id!==null&&output_index!==null;
        const id=linked?prompt_id:media_id;
        const tool=kind==="audio"?"generate_music":/_upscaled_[24]x\.mp4$/.test(filename)?"upscale_video":/^.{6}_.{8}_h3_/.test(filename)?"generate_h3":"other";
        const row=items.get(id)??{prompt_id:id,tool,created,outputs:[] as Output[]};
        row.outputs.push({filename,kind,index:output_index??0,media:media_id,unlinked:!linked,thumbnail:!!item.thumbnail,url:""});
        items.set(id,row);
      }
      list(prev=>{
        const all=new Map((more?prev:[]).map(r=>[r.prompt_id,r]));
        for(const [id,row] of items){
          const before=all.get(id)?.outputs??[];
          all.set(id,{...row,outputs:[...new Map([...before,...row.outputs].map(o=>[o.media,o])).values()]});
        }
        return [...all.values()];
      });
      next(data.next_offset);
      const waiting=copyUntil.current;
      for(const [id,until] of waiting)
        if(!data.enabled||items.has(id)||until<=Date.now())waiting.delete(id);
      if(!more&&tracked.some(t=>waiting.has(t.prompt_id)&&(!pageTool||t.tool===pageTool)))
        retry=setTimeout(read,4000);
    }).catch(e=>{if(live)report(e.message)}).finally(()=>{if(live)wait(false)});
    void read();
    return ()=>{live=false;clearTimeout(retry)};
  },[page,mediaKind,more,refresh]);
  const map=new Map(tracked.map(t=>[t.prompt_id,t]));
  const snapshots=new Map(jobs);
  for(const t of tracked)if(t.status&&TERMINAL.has(t.status)&&!snapshots.has(t.prompt_id))
    snapshots.set(t.prompt_id,{prompt_id:t.prompt_id,status:t.status,phase:"finished"});
  for(const item of [...archive,...listed]){
    const prior=map.get(item.prompt_id),args=item.arguments??prior?.args;
    const t:Tracked={prompt_id:item.prompt_id,args,tool:prior?.tool??item.tool,created:prior?.created??item.created,
      prompt:args&&"prompt" in args?args.prompt:prior?.prompt??(item.tool==="upscale_video"?"動画を拡大":item.outputs[0]?.filename)};
    t.row={...prior?.row,...item,outputs:item.outputs.map(o=>({...o,url:mediaUrl(source(t,o))}))};
    map.set(t.prompt_id,t);
    snapshots.set(t.prompt_id,{prompt_id:t.prompt_id,status:"completed",phase:"finished",gpu:t.row.gpu,elapsed_seconds:t.row.seconds});
  }
  const takes:Take[]=[];
  if(page==="Music")for(const t of map.values())if(t.tool==="generate_music"&&t.row)
    for(const output of t.row.outputs)if(output.kind==="audio")
      takes.push({source:source(t,output),args:t.args as MusicArgs|undefined,created:t.created,waveform:t.row.waveform});
  takes.sort((a,b)=>b.created-a.created);
  const current=open?map.get(open):undefined;
  const match=(text:string)=>text.toLowerCase().includes(query.toLowerCase());
  const rows=[...map.values()].filter(t=>{
    if(pageTool&&t.tool!==pageTool)return false;
    if(page==="Music"){
      if(t.row)return false;
      if(pending.includes(t.prompt_id))return true;
    }
    if(kind&&t.row?.outputs[0]?.kind!==kind)return false;
    if(!t.row&&!snapshots.has(t.prompt_id)&&page!=="Library"&&enabled!==false)return false;
    return match([t.prompt,t.prompt_id,t.tool,t.row?.outputs[0]?.filename].join(" "));
  }).sort((a,b)=>b.created-a.created);
  const takeJobs:TakeJob[]=[];
  if(page==="Music"){
    if(sending)takeJobs.push({prompt:sending.prompt,args:sending,state:"sending",created:Date.now()});
    for(const t of rows){
      const id=t.prompt_id,job=snapshots.get(id);
      const state=pending.includes(id)?(pollPaused?"paused":"tracking"):
        enabled&&job?.status==="completed"&&copyUntil.current.has(id)&&!problem?"copying":"history";
      takeJobs.push({id,job,state,created:t.created,prompt:t.prompt??id,args:t.args as MusicArgs|undefined});
    }
  }
  if(page==="Create")rows.splice(12);
  const moreButton=page!=="Create"&&offset!=null&&!loading?<button className="soft load-more" onClick={()=>offset===more?setRefresh(n=>n+1):append(offset)}>さらに読み込む</button>:null;
  const gallery=<ul className="s-grid" data-small={compact}>
    {rows.map(t=>{
      const j=snapshots.get(t.prompt_id),o=t.row?.outputs[0],canReuse=t.args&&t.tool!=="upscale_video";
      return <li key={t.prompt_id} className="s-card"
        onPointerEnter={e=>void e.currentTarget.querySelector("video")?.play().catch(()=>{})}
        onPointerLeave={e=>e.currentTarget.querySelector("video")?.pause()}>
        <Button className="s-card-button" onPress={()=>setOpen(t.prompt_id)}>
          <Thumb t={t} j={j}/>
          <span className="s-card-caption">
            <span className="s-card-prompt">{t.prompt||t.prompt_id}</span>
            <span className="s-card-meta">{j?.status!=="completed"&&<span className="status-chip" data-tone={j?tone(j):"queue"}>{stateLabel(j)}</span>}
              <span>{toolLabel(t.tool)}</span><span>{when(t.created)}</span></span>
          </span>
        </Button>
        {(canReuse||o?.media)&&<div className="quick">
          {canReuse&&<Tool name="reuse" label="設定を再利用" act={()=>reuse(t)}/>}
          {o?.media&&<>
            <Tool name="Editor" label="Editorで開く" act={()=>edit({source:source(t,o)})}/>
            {o.kind==="video"&&!o.unlinked&&<Tool name="Tools" label="拡大" act={()=>{setSource({source_prompt_id:t.prompt_id,output_index:o.index});go("Tools")}}/>}
            <a href={o.url} download={o.filename} aria-label="保存" className="icon-btn"><Icon name="download"/></a>
          </>}
        </div>}
      </li>
    })}
  </ul>;
  return <div className="studio">
    <header className="mobile-head"><Tool name="menu" label="メニュー" act={()=>toggle(!menu)}/>Split Studio <small>{page}</small></header>
    {menu&&<button className="shade" aria-label="閉じる" onClick={()=>toggle(false)}/>}
    <aside className="rail" data-open={menu}>
      <div className="brand"><svg viewBox="0 0 30 26" width="28" height="26" aria-hidden="true"><path fill="currentColor" d="M1 22 12 3h6L7 22zM10 22 21 3h6L16 22zM19 22l5-9 5 9z"/></svg>Split Studio</div>
      <button className="nav-item nav-search" onClick={focusSearch}><Icon name="search"/>検索 <kbd>⌘ K</kbd></button>
      <nav>{pages.map(p=><button key={p} className="nav-item" aria-current={page===p?"page":undefined} onClick={()=>go(p)}>
        <Icon name={p}/>{p}</button>)}</nav>
      <div className="rail-foot">
        <button className="nav-item" onClick={()=>configure(!settings)}><Icon name="settings"/>表示設定</button>
        {settings&&<label className="density"><input type="checkbox" checked={compact} onChange={e=>density(e.target.checked)}/>小さなサムネイル</label>}
      </div>
    </aside>
    <main className="workspace">
      {(status||storageFailed||problem)&&<div className="alert" role="status">{status||problem||"この端末に履歴を保存できません。"}
        {pollPaused&&<button onClick={()=>{setStatus("");pausePoll(false)}}>進捗確認を再開</button>}
        {problem&&<button onClick={()=>setRefresh(n=>n+1)}>再読み込み</button>}</div>}
      {(page==="Create"||page==="Library"||page==="Tools")&&<div className={"gallery "+page}>
        <div className="gallery-head"><h1>{page}</h1>
          {page==="Library"&&<div className="filters">{[["","すべて"],["video","動画"],["image","画像"],["audio","音楽"]].map(([id,label])=>
            <button key={id} aria-pressed={kind===id} onClick={()=>{append(0);filter(id)}}>{label}</button>)}</div>}
          {page==="Library"&&<label className="finder"><Icon name="search" size={15}/><input ref={finder} aria-label="作品を検索" type="search" placeholder="作品を検索" value={query} onChange={e=>search(e.target.value)}/></label>}
          {page!=="Library"&&<div className="gallery-sub"><h2>{page==="Tools"?"アップスケール履歴":"最近のH3生成"}</h2>
            <button onClick={()=>go("Library")}>Libraryですべて見る →</button></div>}
          <Tool name="reuse" label="最新の作品を取得" act={()=>{append(0);setRefresh(n=>n+1)}}/>
        </div>
        {page==="Library"&&<div className="gallery-sub">
          <span>{enabled===false?"この端末の履歴":enabled?"Mediaの作品とこの端末の履歴":"作品とプロジェクト"}</span>
          <button className="soft" disabled={syncing} onClick={()=>void loadArchive()}>{syncing?"読み込み中…":"作品・設定・プロジェクトをModalから取得（CPU起動）"}</button>
          {syncError&&<span role="alert">{syncError}</span>}
        </div>}
        {page==="Library"&&!kind&&!!projects.length&&<section className="projects">
          <h2>プロジェクト</h2>
          <div>{projects.filter(p=>match(p.name)).map(p=><button key={p.id} onClick={()=>edit({project:p.id})}>
            <Icon name="folder"/><span>{p.name}</span><small>{when(p.updated)}</small></button>)}</div>
          <h2>作品</h2></section>}
        {rows.length?gallery:!problem&&<Empty page={page}
          title={loading?"読み込み中…":query||kind?"該当する作品がありません":page==="Library"?"作品はまだありません":page==="Tools"?"動画を拡大":"何を作りますか？"}
          hint={loading?"":query||kind?"検索や絞り込みを変更してください":page==="Library"?"StudioとMCPで生成した作品がここに並びます。":page==="Tools"?"下の欄に動画を追加するか、Libraryから選んでください。":"プロンプトを入力するか、＋ から参照素材を追加してください。"}/>}
        {moreButton}
        {page==="Library"&&archiveNext!==null&&<button className="soft load-more" disabled={syncing} onClick={()=>void loadArchive(archiveNext)}>Modalからさらに取得（CPU起動）</button>}
      </div>}
      <div className="s-dock" hidden={page!=="Create"}>
        <div className="s-composer"><H3Form api={api} compact source={h3} onSubmitted={submitted("generate_h3")}/></div>
      </div>
      <div className="s-dock" hidden={page!=="Tools"}><div className="s-composer tools-form"><UpscaleForm api={api} source={upscale} onSubmitted={submitted("upscale_video")}/></div></div>
      <div className="music" hidden={page!=="Music"} data-form={mobileForm}>
        <div className="mobile-tabs"><button aria-pressed={mobileForm} onClick={()=>write(true)}>曲の設定</button><button aria-pressed={!mobileForm} onClick={()=>write(false)}>Takes</button></div>
        <section className="write"><MusicForm api={api} source={song}
          onSending={args=>{setSending(args);write(!args)}}
          onSubmitted={(id,prompt,args)=>{setSending(undefined);submitted("generate_music")(id,prompt,args)}}/></section>
        <section className="listen">
          <Takes jobs={takeJobs} details={setOpen} emptyTitle={loading?"読み込み中…":undefined}
            reload={()=>{append(0);setRefresh(n=>n+1)}} active={page==="Music"} items={takes} edit={edit} sendSound={sendSound} reuse={args=>{compose({...args});write(true)}} more={moreButton}/>
        </section>
      </div>
      <div hidden={page!=="Editor"} className="edit-wrap"><Editor active={page==="Editor"} action={edits[0]} onHandled={()=>setEdits(q=>q.slice(1))}
        sendSound={sendSound} onSaved={()=>setRefresh(n=>n+1)}/></div>
    </main>
    <ModalOverlay className="s-overlay" isDismissable isOpen={!!current} onOpenChange={o=>{if(!o)setOpen(undefined)}}>
      <Modal className="s-modal"><Dialog className="s-dialog">
        {current&&<Detail key={current.prompt_id} t={current} j={snapshots.get(current.prompt_id)} onClose={()=>setOpen(undefined)} onCancelled={()=>setRefresh(n=>n+1)}
          onRemove={()=>{setTracked(x=>x.filter(y=>y.prompt_id!==current.prompt_id));setOpen(undefined)}}
          onEdit={s=>edit({source:s})} onReuse={resume=>reuse(current,resume)}
          onUpscale={s=>{setSource(s);go("Tools")}}/>}
      </Dialog></Modal>
    </ModalOverlay>
  </div>;
}
createRoot(document.getElementById("root")!).render(<Studio/>);
