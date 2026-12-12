import {useEffect,useRef,useState} from "react";
import {createRoot} from "react-dom/client";
import {Button,Dialog,Heading,Modal,ModalOverlay,ProgressBar} from "react-aria-components";
import {H3Form,UpscaleForm,type H3Draft,type UpscaleSource} from "./forms";
import {PHASE_LABEL,STATUS_LABEL,determinate,duration,tone,type Job} from "../dashboard/jobs";
import "../dashboard/dashboard.css";
import "./studio.css";

import {api,request,mediaUrl} from "./api";
import type {Source} from "../src/studio-project";
import {MusicForm,Credit,type MusicArgs} from "./music-form";
import {Takes,type Take} from "./takes";
import {Editor,type EditRequest} from "./editor";
import {Icon,Tool,Empty} from "./ui";
const pages=["Create","Music","Editor","Library","Tools"] as const;
type Page=typeof pages[number];
const STORE="split-studio-jobs";
type Row={waveform?:Take["waveform"];prompt_id:string;tool:string;created:number;arguments:MusicArgs|H3Draft|{model:string};outputs:Output[];gpu?:string;seconds?:number};
type Listing={items:Row[];next_offset:number|null};
type Project={id:string;name:string;updated:number};
function source(t:Tracked,o:Output):Source{
  return {id:t.prompt_id+"-"+o.index,name:o.filename,kind:o.kind,job:t.prompt_id,index:o.index};
}
const TERMINAL=new Set(["completed","failed","cancelled","not_found"]);
type Output={index:number;filename:string;kind:Source["kind"];url:string};
type Tracked={prompt_id:string;tool:string;created:number;prompt?:string;row?:Row};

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

const toolLabel=(tool:string)=>tool==="generate_h3"?"H3":tool==="generate_music"?"Music":"アップスケール";
const when=(ms:number)=>new Date(ms).toLocaleString("ja-JP",{month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit"});
const stateLabel=(j:Job|undefined)=>j?TERMINAL.has(j.status)?STATUS_LABEL[j.status]??j.status:PHASE_LABEL[j.phase]??j.phase:"確認中";

function Preview({media}:{media:Output}){
  const [ready,show]=useState(false),release=useRef<()=>void>(()=>{});
  useEffect(()=>{
    let live=true;
    readQueue=readQueue.then(()=>{
      if(!live)return;
      return new Promise<void>(resolve=>{
        // Mobile browsers may ignore preload. Don't stall all later thumbnails.
        const timer=setTimeout(resolve,10000);
        release.current=()=>{clearTimeout(timer);resolve()};
        show(true);
      });
    });
    return ()=>{live=false;release.current()};
  },[]);
  if(!ready)return null;
  const done=()=>release.current();
  return media.kind==="video"
    ?<video src={media.url} muted loop playsInline preload="metadata" onLoadedMetadata={done} onError={done}/>
    :<img src={media.url} alt="" onLoad={done} onError={done}/>;
}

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
  const {items:loaded,error}=useOutputs(done&&seen&&!t.row?t.prompt_id:undefined);
  const items=t.row?.outputs??loaded;
  const media=items?.find(o=>o.kind==="video"||o.kind==="image");
  const progress=j&&determinate(j);
  let content;
  if(items?.[0]?.kind==="audio")content=<span className="audio-tile"><Icon name="Music" size={48}/></span>;
  else if(media)content=seen&&<Preview key={media.url} media={media}/>;
  else if(j&&TERMINAL.has(j.status)&&(!done||error||items!==undefined))
    content=<div className="s-thumb-note" data-tone={tone(j)}>{done?error?"出力を読み込めません":"プレビューなし":stateLabel(j)}</div>;
  else content=<div className="s-pending"><span>{done?"読み込み中…":stateLabel(j)}</span>
    {progress&&<span className="s-bar" aria-hidden><span style={{width:`${progress.value/progress.max*100}%`}}/></span>}</div>;
  return <span className="s-thumb" ref={frame}>{content}</span>;
}

function Detail({t,j,onClose,onUpscale,onCancelled,onRemove,onEdit,onReuse}:{onEdit:(s:Source)=>void;onReuse:()=>void;t:Tracked;j?:Job;onClose:()=>void;onUpscale:(s:UpscaleSource)=>void;onCancelled:()=>void;onRemove:()=>void}){
  const done=j?.status==="completed",{items:loaded,error,retry}=useOutputs(done&&!t.row?t.prompt_id:undefined,true),progress=j&&determinate(j);
  const items=t.row?.outputs??loaded;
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
            {t.row&&<Button className="s-button" onPress={()=>onEdit(source(t,o))}>Editorで開く</Button>}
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
        {t.row&&t.tool!=="upscale_video"&&<Button className="s-button" onPress={onReuse}>設定を再利用</Button>}
        {t.tool==="generate_music"&&<Credit/>}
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
  const [projects,setProjects]=useState<Project[]>([]),[problem,report]=useState(""),[loading,wait]=useState(false);
  const [h3,draft]=useState<H3Draft|{sound:string}>(),[song,compose]=useState<MusicArgs>(),[edits,setEdits]=useState<EditRequest[]>([]);
  const [mobileForm,write]=useState(true),finder=useRef<HTMLInputElement>(null);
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
        if([...rows.values()].some(j=>!TERMINAL.has(j.status)))timer.current=setTimeout(poll,5000);
      }catch(e){if(active&&run===epoch){setStatus((e as Error).message);timer.current=setTimeout(poll,5000)}}
    }
    void poll();document.addEventListener("visibilitychange",poll);
    return()=>{active=false;clearTimeout(timer.current);document.removeEventListener("visibilitychange",poll)};
  },[ids,refresh]);
  function submitted(tool:string){
    return (prompt_id:string,prompt:string)=>{
      append(0);filter("");search("");
      setTracked(t=>[{prompt_id,tool,created:Date.now(),prompt},...t.filter(x=>x.prompt_id!==prompt_id)].slice(0,MAX_TRACKED));
    }
  }
  function go(p:Page){
    toggle(false);setOpen(undefined);search("");filter("");append(0);show(p);
  }
  function edit(a:EditRequest){setEdits(q=>[...q,a]);go("Editor")}
  function reuse(t:Tracked){
    if(t.tool==="generate_music"){compose({...t.row!.arguments as MusicArgs});write(true);go("Music")}
    else{draft({...t.row!.arguments as H3Draft});go("Create")}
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
  const finished=tracked.filter(t=>jobs.get(t.prompt_id)?.status==="completed").map(t=>t.prompt_id).join(",");
  const lastFinished=useRef(finished);
  const mediaKind=page==="Music"?"audio":page==="Tools"?"upscale":kind||(page==="Create"?"visual":"");
  useEffect(()=>{
    if(page==="Editor")return;
    if(lastFinished.current!==finished){
      lastFinished.current=finished;
      if(more){append(0);return}
    }
    let live=true;
    wait(true);report("");
    if(!more){list([]);next(null)}
    request<Listing>("library?kind="+mediaKind+"&limit=32&offset="+more).then(data=>{
      if(!live)return;
      list(prev=>[...new Map([...(more?prev:[]),...data.items].map(r=>[r.prompt_id,r])).values()]);
      next(data.next_offset);
    }).catch(e=>{if(live)report(e.message)}).finally(()=>{if(live)wait(false)});
    if(page==="Library")request<{items:Project[]}>("projects").then(data=>{if(live)setProjects(data.items)}).catch(e=>{if(live)report(e.message)});
    return ()=>{live=false};
  },[page,mediaKind,more,finished,refresh]);
  const map=new Map(tracked.map(t=>[t.prompt_id,t]));
  const takes:Take[]=[];
  const snapshots=new Map(jobs);
  for(const row of listed){
    const t:Tracked={prompt_id:row.prompt_id,tool:row.tool,created:row.created,prompt:"prompt" in row.arguments?row.arguments.prompt:"動画を2倍に拡大",row};
    for(const output of row.outputs){
      const s=source(t,output);
      output.url=mediaUrl(s);
      if(output.kind==="audio"&&t.tool==="generate_music")takes.push({source:s,args:row.arguments as MusicArgs,created:t.created,waveform:row.waveform});
    }
    map.set(t.prompt_id,t);
    snapshots.set(t.prompt_id,{prompt_id:t.prompt_id,status:"completed",phase:"finished",gpu:row.gpu,elapsed_seconds:row.seconds});
  }
  const current=open?map.get(open):undefined;
  const match=(text:string)=>text.toLowerCase().includes(query.toLowerCase());
  const rows=[...map.values()].filter(t=>{
    if(page==="Tools"&&t.tool!=="upscale_video")return false;
    if(page==="Create"&&t.tool==="generate_music")return false;
    if(page==="Music"&&(t.tool!=="generate_music"||t.row))return false;
    if(kind&&t.row?.outputs[0]?.kind!==kind)return false;
    // The jobs API can report completion before the work appears in the library.
    // Keep the tracked result available via its job ID until the library row replaces it.
    const status=snapshots.get(t.prompt_id)?.status;
    if(!t.row&&!problem&&(status==="completed"||status==="not_found")){
      if(loading||page==="Library"&&offset!==null)return false;
      if(page!=="Library"&&status==="not_found")return false;
    }
    return match([t.prompt,t.prompt_id,t.tool,t.row?.outputs[0]?.filename].join(" "));
  }).sort((a,b)=>b.created-a.created);
  const moreButton=offset!=null&&!loading?<button className="soft load-more" onClick={()=>offset===more?setRefresh(n=>n+1):append(offset)}>さらに読み込む</button>:null;
  const gallery=<ul className="s-grid" data-small={compact}>
    {rows.map(t=>{
      const j=snapshots.get(t.prompt_id),o=t.row?.outputs[0];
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
        {o&&<div className="quick">
          {t.tool!=="upscale_video"&&<Tool name="reuse" label="設定を再利用" act={()=>reuse(t)}/>}
          <Tool name="Editor" label="Editorで開く" act={()=>edit({source:source(t,o)})}/>
          {o.kind==="video"&&<Tool name="Tools" label="2倍に拡大" act={()=>{setSource({source_prompt_id:t.prompt_id,output_index:o.index});go("Tools")}}/>}
          <a href={o.url} download={o.filename} aria-label="保存" className="icon-btn"><Icon name="download"/></a>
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
        {problem&&<button onClick={()=>setRefresh(n=>n+1)}>再読み込み</button>}</div>}
      {(page==="Create"||page==="Library"||page==="Tools")&&<div className={"gallery "+page}>
        <div className="gallery-head"><h1>{page}</h1>
          {page!=="Tools"&&<div className="filters">{[["","すべて"],["video","動画"],["image","画像"],...(page==="Library"?[["audio","音楽"]]:[])].map(([id,label])=>
            <button key={id} aria-pressed={kind===id} onClick={()=>{append(0);filter(id)}}>{label}</button>)}</div>}
          <label className="finder"><Icon name="search" size={15}/><input ref={finder} aria-label="作品を検索" type="search" placeholder="作品を検索" value={query} onChange={e=>search(e.target.value)}/></label>
          <Tool name="reuse" label="最新の作品を取得" act={()=>{append(0);setRefresh(n=>n+1)}}/>
        </div>
        {page==="Library"&&!kind&&!!projects.length&&<section className="projects">
          <h2>プロジェクト</h2>
          <div>{projects.filter(p=>match(p.name)).map(p=><button key={p.id} onClick={()=>edit({project:p.id})}>
            <Icon name="folder"/><span>{p.name}</span><small>{when(p.updated)}</small></button>)}</div>
          <h2>作品</h2></section>}
        {rows.length?gallery:!problem&&page!=="Tools"&&<Empty page={page}
          title={loading?"読み込み中…":query||kind?"該当する作品がありません":page==="Library"?"作品はまだありません":"何を作りますか？"}
          hint={loading?"":query||kind?"検索や絞り込みを変更してください":page==="Library"?"StudioとMCPで生成した作品がここに並びます。":"プロンプトを入力するか、＋ から参照素材を追加してください。"}/>}
        {moreButton}
      </div>}
      <div className="s-dock" hidden={page!=="Create"}>
        <div className="s-composer"><H3Form api={api} compact source={h3} onSubmitted={submitted("generate_h3")}/></div>
      </div>
      <div className="tools-form" hidden={page!=="Tools"}><UpscaleForm api={api} source={upscale} onSubmitted={submitted("upscale_video")}/></div>
      <div className="music" hidden={page!=="Music"} data-form={mobileForm}>
        <div className="mobile-tabs"><button aria-pressed={mobileForm} onClick={()=>write(true)}>曲の設定</button><button aria-pressed={!mobileForm} onClick={()=>write(false)}>Takes</button></div>
        <section className="write"><MusicForm api={api} source={song} onSubmitted={(id,prompt)=>{submitted("generate_music")(id,prompt);write(false)}}/></section>
        <section className="listen">
          {!!rows.length&&page==="Music"&&<div className="pending-takes">{rows.map(t=><button className="soft" key={t.prompt_id} onClick={()=>setOpen(t.prompt_id)}>{stateLabel(snapshots.get(t.prompt_id))} · {t.prompt}</button>)}</div>}
          <Takes emptyTitle={loading?"読み込み中…":rows.some(t=>!TERMINAL.has(jobs.get(t.prompt_id)?.status??""))?"曲を生成しています":rows.length?"上の履歴から詳細を確認できます":undefined}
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
          onEdit={s=>edit({source:s})} onReuse={()=>reuse(current)}
          onUpscale={s=>{setSource(s);go("Tools")}}/>}
      </Dialog></Modal>
    </ModalOverlay>
  </div>;
}
createRoot(document.getElementById("root")!).render(<Studio/>);
