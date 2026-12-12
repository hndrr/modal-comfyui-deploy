import {useEffect,useRef,useState,type PointerEvent} from "react";
import type {Timeline,Source,Track,Clip} from "../src/studio-project";
import {api,request,save,clock} from "./api";
import {type Media,bytes,openMedia,mp4,draw,dimensions} from "./media";
import {newTrack,splitClip,endTime,mix,bounce,wav} from "./mix";
import {Icon,Tool,Wave,Region} from "./ui";

type Project={id:string;name:string;timeline:Timeline};
export type EditRequest={project:string}|{source:Source;from?:number;to?:number};
const blank=():Timeline=>({tracks:[newTrack(1),newTrack(2)],sources:[],clips:[],master:1,from:0,to:0});
const uuid=():string=>crypto.randomUUID();
const limit=(v:number,min:number,max:number)=>Math.max(min,Math.min(max,v));
const percent=new Intl.NumberFormat("ja-JP",{style:"percent",maximumFractionDigits:1});

function Slider({label,value,min=0,max=1,step=.01,change}:{label:string;value:number;min?:number;max?:number;step?:number;change:(n:number)=>void}){
  return <label className="slider">{label}<input type="range" min={min} max={max} step={step} value={value} onChange={e=>change(+e.target.value)}/><output>{Number(value.toFixed(3))}</output></label>
}

function Mixer({track,update}:{track:Track;update:(p:Partial<Track>)=>void}){
  const slider=(key:keyof Track,label:string,min:number,max:number,step=.01)=>
    <Slider value={track[key] as number} label={label} min={min} max={max} step={step} change={v=>update({[key]:v})}/>;
  return <>
    <h3>{track.name}</h3>
    {slider("gain","音量",0,2)}{slider("pan","パン",-1,1)}
    <details open><summary>Equalizer</summary>{slider("low","Low",-18,18,.5)}{slider("mid","Mid",-18,18,.5)}{slider("high","High",-18,18,.5)}</details>
    <details><summary>Compressor</summary>
      <label><input type="checkbox" checked={track.compress} onChange={e=>update({compress:e.target.checked})}/> 有効</label>
      {slider("threshold","Threshold",-100,0,1)}{slider("ratio","Ratio",1,20,.5)}
      {slider("attack","Attack",0,1,.001)}{slider("release","Release",0,1)}
    </details>
    <details><summary>Reverb</summary>{slider("decay","残響（秒）",.1,8,.1)}{slider("wet","Wet",0,1)}</details>
  </>
}

export function Editor({active,action,onHandled,sendSound,onSaved}:{active:boolean;action?:EditRequest;onHandled:()=>void;sendSound:(b:Blob)=>Promise<void>;onSaved:()=>void}){
  const [project,setProject]=useState(()=>({id:uuid(),name:"新しいプロジェクト"}));
  const [t,set]=useState(blank),[picked,pick]=useState(""),[channel,channelSelect]=useState("");
  const media=useRef(new Map<string,Media>()),files=useRef(new Map<string,File>());
  const past=useRef<Timeline[]>([]),future=useRef<Timeline[]>([]);
  const [pos,seek]=useState(0),[playing,play]=useState(false),[zoom,scale]=useState(46);
  const [busy,progress]=useState(""),[error,report]=useState(""),[note,notify]=useState("");
  const [panel,selectPanel]=useState("preview"),[exporting,showExport]=useState(false);
  const canvas=useRef<HTMLCanvasElement>(null),audio=useRef<AudioContext|null>(null),meter=useRef<HTMLMeterElement>(null);
  const fileInput=useRef<HTMLInputElement>(null),dirty=useRef(false);
  const selected=t.clips.find(c=>c.id===picked),track=t.tracks.find(r=>r.id===(selected?.track??channel))??(!selected?t.tracks[0]:undefined);
  const splitLevels=selected?[
    selected.startGain!==undefined&&`開始 ${percent.format(selected.startGain)}`,
    selected.peakGain!==undefined&&`最大 ${percent.format(selected.peakGain)}`,
    selected.endGain!==undefined&&`終了 ${percent.format(selected.endGain)}`,
  ].filter(Boolean):[];
  const previous=selected&&selected.track!=="video"?t.clips.filter(c=>c.track!=="video"&&c.start<selected.start&&
    c.start+c.length>selected.start&&c.start+c.length<=selected.start+selected.length).sort((a,b)=>b.start-a.start)[0]:undefined;
  const end=endTime(t),width=Math.max(18,end+2)*zoom;
  const hasVideo=t.clips.some(c=>c.track==="video"),valid=t.from<t.to&&t.to<=end+.0001;
  const [w,h]=dimensions(t,media.current);
  const issue=(e:unknown)=>report(e instanceof Error?e.message:String(e));
  const lastEdit=useRef({key:"",time:0});
  function commit(next:Timeline,key=""){
    const now=Date.now();
    if(!key||lastEdit.current.key!==key||now-lastEdit.current.time>480){
      past.current=[...past.current.slice(-79),t];future.current=[];
    }
    lastEdit.current={key,time:now};dirty.current=true;notify("");set(next);
    if(pos>endTime(next))seek(endTime(next));
  }
  function history(redo=false){
    const [a,b]=redo?[future,past]:[past,future],next=a.current.pop();
    if(!next)return;
    play(false);b.current.push(t);set(next);seek(Math.min(pos,endTime(next)));dirty.current=true;notify("");lastEdit.current.key="";
  }
  function changeClip(p:Partial<Clip>){
    const next={...selected!,...p};
    next.fadeIn=Math.min(next.fadeIn,next.length);
    next.fadeOut=Math.min(next.fadeOut,next.length-next.fadeIn);
    commit({...t,clips:t.clips.map(c=>c.id===picked?next:c)},picked+Object.keys(p)[0]);
  }
  function crossfade(){
    if(!previous||!selected)return;
    const overlap=previous.start+previous.length-selected.start;
    commit({...t,clips:t.clips.map(c=>{
      if(c===previous)return {...c,endGain:undefined,fadeOut:overlap,fadeIn:Math.min(c.fadeIn,c.length-overlap)};
      if(c===selected)return {...c,startGain:undefined,fadeIn:overlap,fadeOut:Math.max(0,Math.min(c.fadeOut,c.length-overlap))};
      return c;
    })});
  }
  function updateTrack(id:string,p:Partial<Track>){
    commit({...t,tracks:t.tracks.map(r=>r.id===id?{...r,...p}:r)},id+Object.keys(p)[0]);
  }
  function choose(id:string){pick(id);channelSelect("");selectPanel("inspector")}
  function insert(source:Source,m:Media,from=0,to=m.image?5:m.duration){
    const length=Math.min(to,m.duration)-from;
    if(length<=0)throw Error("選択区間が素材の範囲を超えています。");
    const tracks=t.tracks.slice(),clips=t.clips.slice();
    const start=source.kind==="audio"?pos:clips.reduce((n,c)=>c.track==="video"?Math.max(n,c.start+c.length):n,0);
    const clip={id:uuid(),track:"video",source:source.id,offset:from,start,length,fadeIn:0,fadeOut:0};
    if(source.kind!=="audio")clips.push(clip);
    if(m.audio){
      let lane=tracks.find(r=>!clips.some(c=>c.track===r.id&&c.start<start+length&&c.start+c.length>start));
      if(!lane){lane=newTrack(tracks.length+1);tracks.push(lane)}
      clips.push({...clip,id:uuid(),track:lane.id});
    }
    commit({...t,tracks,clips,sources:t.sources.some(s=>s.id===source.id)?t.sources:[...t.sources,source]});
    pick(clips.at(-1)!.id);seek(start);selectPanel("preview");
  }
  async function add(source:Source,file?:File,from?:number,to?:number){
    play(false);report("");progress("素材を読み込み中…");
    try{
      const m=media.current.get(source.id)??await openMedia(source,file??await bytes(source));
      media.current.set(source.id,m);if(file)files.current.set(source.id,file);
      insert(source,m,from,to);
    }catch(e){issue(e)}finally{progress("")}
  }
  function clear(){
    for(const m of media.current.values())m.dispose();
    media.current.clear();files.current.clear();past.current=[];future.current=[];dirty.current=false;
    seek(0);play(false);pick("");channelSelect("");report("");notify("");showExport(false);selectPanel("preview");
  }
  function leave(){return !dirty.current||confirm("未保存の編集を破棄して切り替えますか？")}
  async function load(id:string){
    if(!leave())return;
    play(false);progress("プロジェクトを読み込み中…");
    const loaded=new Map<string,Media>();
    try{
      const p=await request<Project>("projects/"+id);
      for(const s of p.timeline.sources)loaded.set(s.id,await openMedia(s,await bytes(s)));
      for(const c of p.timeline.clips){
        const m=loaded.get(c.source)!;
        if((c.track!=="video"&&!m.audio)||c.offset+c.length>m.duration+.001)
          throw Error("保存したクリップに合う素材を確認できません。");
      }
      clear();media.current=loaded;setProject({id:p.id,name:p.name});set(p.timeline);
    }catch(e){for(const m of loaded.values())m.dispose();issue(e)}finally{progress("")}
  }
  // Library and Music can send a request while the previous project is still saving.
  useEffect(()=>{
    if(!action||busy)return;
    onHandled();
    if("project" in action)void load(action.project);
    else void add(action.source,undefined,action.from,action.to);
  },[action,busy]);
  useEffect(()=>{
    function guard(e:BeforeUnloadEvent){if(dirty.current){e.preventDefault();e.returnValue=true}}
    window.addEventListener("beforeunload",guard);
    return ()=>{window.removeEventListener("beforeunload",guard);void audio.current?.close();for(const m of media.current.values())m.dispose()};
  },[]);
  async function persist(){
    progress("保存中…");report("");play(false);
    try{
      const sources:Source[]=[];
      for(const s of t.sources){
        const file=!s.file&&files.current.get(s.id);
        sources.push(file?{...s,file:await api.upload(file,p=>progress("素材を保存中 "+p+"%"))}:s);
      }
      const timeline={...t,sources};
      await request("projects/"+project.id,{method:"PUT",body:JSON.stringify({name:project.name,timeline})});
      set(timeline);dirty.current=false;notify("保存済み");onSaved();
    }catch(e){issue(e)}finally{progress("")}
  }
  async function render(kind:"wav"|"range"|"h3"|"mp4"){
    report("");play(false);showExport(false);progress("書き出し中…");
    try{
      if(kind==="mp4")save(await mp4(t,media.current,n=>progress("MP4 "+n+"%")),project.name+".mp4");
      else{
        const audio=await bounce(t,media.current);
        const file=kind==="wav"?wav(audio):wav(audio,t.from,t.to);
        if(kind==="h3")await sendSound(file);else save(file,project.name+".wav");
      }
    }catch(e){issue(e)}finally{progress("")}
  }
  const clockRef=useRef(0);
  function toggle(){
    if(playing){play(false);return}
    if(!end||busy)return;
    const ctx=audio.current??=new AudioContext({sampleRate:48000});
    void ctx.resume().catch(issue);
    if(pos>=end)seek(0);
    play(true);
  }
  function jump(n:number){play(false);seek(limit(n,0,end))}
  useEffect(()=>{if(!active)play(false)},[active]);
  useEffect(()=>{
    if(!playing||!active)return;
    const ctx=audio.current!,start=ctx.currentTime+.025;
    clockRef.current=pos-start;
    const graph=mix(ctx,t,media.current,pos,start);
    const analyser=ctx.createAnalyser();analyser.fftSize=2048;
    graph.master.connect(analyser).connect(ctx.destination);
    const samples=new Float32Array(analyser.fftSize);
    let raf=0;
    function tick(){
      const now=Math.max(0,clockRef.current+ctx.currentTime);
      if(now>=end){seek(end);play(false);return}
      seek(now);analyser.getFloatTimeDomainData(samples);
      if(meter.current){
        let peak=0;for(const x of samples)peak=Math.max(peak,Math.abs(x));
        meter.current.value=Math.min(peak,1);
        if(peak>=1)meter.current.dataset.clip="true";
      }
      raf=requestAnimationFrame(tick);
    }
    if(meter.current)delete meter.current.dataset.clip;
    tick();
    return ()=>{cancelAnimationFrame(raf);graph.stop();analyser.disconnect();if(meter.current)meter.current.value=0};
  },[playing,t,active]);
  const drawing=useRef(false),pending=useRef<(()=>void)|null>(null);
  useEffect(()=>{
    if(!canvas.current||!active||!hasVideo)return;
    const c=canvas.current;
    function paint(){
      drawing.current=true;pending.current=null;
      void draw(c,t,media.current,Math.min(pos,end-.00001)).catch(issue).finally(()=>{
        drawing.current=false;pending.current?.();
      });
    }
    if(drawing.current)pending.current=paint;else paint();
    return ()=>{pending.current=null};
  },[pos,t,active,hasVideo]);
  function remove(){
    if(!selected)return;
    commit({...t,clips:t.clips.filter(c=>c.id!==picked)});pick("");
  }
  function split(){
    if(selected&&pos>selected.start&&pos<selected.start+selected.length)
      commit({...t,clips:t.clips.flatMap(c=>c.id===picked?splitClip(c,pos):c)});
  }
  function duplicate(){
    if(!selected)return;
    const next={...selected,id:uuid(),start:selected.start+selected.length};
    if(next.track==="video")next.start=t.clips.filter(c=>c.track==="video").reduce((n,c)=>Math.max(n,c.start+c.length),0);
    commit({...t,clips:[...t.clips,next]});pick(next.id);
  }
  function drag(e:PointerEvent<HTMLButtonElement>,c:Clip){
    if(e.button!==0)return;
    play(false);choose(c.id);
    const handle=(e.target as HTMLElement).dataset.edge,x=e.clientX,button=e.currentTarget;
    button.setPointerCapture(e.pointerId);
    let moved=false;
    function move(ev:globalThis.PointerEvent){
      const d=(ev.clientX-x)/zoom;
      if(!moved&&Math.abs(d*zoom)<2&&Math.abs(ev.movementY)<2)return;
      const next={...c};
      if(handle==="left"){
        const delta=limit(d,-Math.min(c.start,c.offset),c.length-.02);
        next.start+=delta;next.offset+=delta;next.length-=delta;
      }else if(handle==="right"){
        const remaining=Math.min(86400,media.current.get(c.source)!.duration-c.offset);
        next.length=limit(c.length+d,Math.min(.02,remaining),remaining);
      }else{
        next.start=Math.max(0,c.start+d);
        const lane=document.elementFromPoint(ev.clientX,ev.clientY)?.closest<HTMLElement>("[data-lane]")?.dataset.lane;
        if(c.track!=="video"&&lane&&lane!=="video")next.track=lane;
      }
      if(next.track==="video"&&t.clips.some(v=>v.id!==c.id&&v.track==="video"&&v.start<next.start+next.length&&next.start<v.start+v.length))return;
      if(!moved){past.current=[...past.current.slice(-79),t];future.current=[];dirty.current=true;notify("");moved=true}
      next.fadeIn=Math.min(next.fadeIn,next.length);next.fadeOut=Math.min(next.fadeOut,next.length-next.fadeIn);
      set({...t,clips:t.clips.map(v=>v.id===c.id?next:v)});
    }
    function done(){
      window.removeEventListener("pointermove",move);
      window.removeEventListener("pointerup",done);window.removeEventListener("pointercancel",done);
    }
    window.addEventListener("pointermove",move);window.addEventListener("pointerup",done);window.addEventListener("pointercancel",done);
  }
  useEffect(()=>{
    function key(e:KeyboardEvent){
      if(!active||busy||e.target instanceof HTMLInputElement||e.target instanceof HTMLTextAreaElement||e.target instanceof HTMLSelectElement)return;
      if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==="z"){e.preventDefault();history(e.shiftKey)}
      else if(e.code==="Space"&&!(e.target instanceof HTMLButtonElement)){e.preventDefault();toggle()}
      else if(e.key==="Delete"||e.key==="Backspace"){e.preventDefault();remove()}
      else if(e.key.toLowerCase()==="s"&&!e.metaKey&&!e.ctrlKey)split();
    }
    document.addEventListener("keydown",key);return ()=>document.removeEventListener("keydown",key);
  });
  function lane(id:string,r?:Track){
    return <div key={id} className="lane" data-lane={id} data-selected={id===track?.id}>
      <div className="lane-name"><button onClick={()=>{pick("");channelSelect(id);selectPanel("inspector")}}>{r?.name??"Video 1"}</button>
        {r&&<div><button aria-pressed={r.mute} aria-label={r.name+" ミュート"} onClick={()=>updateTrack(id,{mute:!r.mute})}>M</button>
          <button aria-pressed={r.solo} aria-label={r.name+" ソロ"} onClick={()=>updateTrack(id,{solo:!r.solo})}>S</button></div>}</div>
      <div className="lane-strip" onClick={e=>{if(e.target===e.currentTarget)jump((e.clientX-e.currentTarget.getBoundingClientRect().left)/zoom)}}>
        {t.clips.filter(c=>c.track===id).map(c=>{
          const m=media.current.get(c.source)!,s=t.sources.find(s=>s.id===c.source)!;
          return <button key={c.id} className="clip" title={s.name} aria-pressed={picked===c.id}
            style={{left:c.start*zoom,width:Math.max(3,c.length*zoom)}} onPointerDown={e=>drag(e,c)} onClick={()=>choose(c.id)}>
            <span>{s.name}</span>
            {r&&m.peaks&&<Wave data={m.peaks} start={c.offset/m.duration} end={(c.offset+c.length)/m.duration}/>}
            {c.fadeIn>0&&<span className="ramp" style={{width:100*c.fadeIn/c.length+"%"}}/>}
            {c.fadeOut>0&&<span className="ramp out" style={{width:100*c.fadeOut/c.length+"%"}}/>}
            <i data-edge="left"/><i data-edge="right"/>
          </button>
        })}
      </div>
    </div>
  }
  return <div className="editor">
    <header className="edit-header"><Tool name="add" disabled={!!busy} label="新規プロジェクト" act={()=>{if(leave()){clear();set(blank());setProject({name:"新しいプロジェクト",id:uuid()})}}}/>
      <input disabled={!!busy} aria-label="プロジェクト名" maxLength={120} value={project.name} onChange={e=>{dirty.current=true;notify("");setProject({...project,name:e.target.value})}}/>
      <small>{busy||note}</small><button className="soft" disabled={!!busy||!project.name.trim()} onClick={()=>void persist()}>保存</button>
      <button className="primary" disabled={!end||!!busy} onClick={()=>showExport(!exporting)}>書き出し</button>
      {exporting&&!busy&&<div className="exports">
        <button onClick={()=>void render("wav")}>全体をWAVで保存</button>
        <button disabled={!valid} onClick={()=>void render("range")}>選択区間をWAVで保存</button>
        <button disabled={!valid} onClick={()=>void render("h3")}>選択区間をH3に送る</button>
        <button disabled={!hasVideo} onClick={()=>void render("mp4")}>MP4を保存</button>
      </div>}
    </header>
    {error&&<button className="alert" role="alert" onClick={()=>report("")}>{error} ×</button>}
    <div className="mobile-tabs">{["素材","プレビュー","設定"].map((label,i)=><button key={label} aria-pressed={panel===["bin","preview","inspector"][i]} onClick={()=>selectPanel(["bin","preview","inspector"][i])}>{label}</button>)}</div>
    <div className="edit-top" data-panel={panel} inert={!!busy}>
      <section className="bin"><h3>素材</h3>
        <input ref={fileInput} type="file" hidden accept="audio/*,video/*,image/png,image/jpeg,image/webp" onChange={e=>{
          const f=e.target.files?.[0];e.target.value="";
          if(!f||busy)return;
          if(f.size>256*1024**2||!/[.](mp3|wav|flac|m4a|ogg|opus|mp4|webm|mkv|mov|png|jpe?g|webp)$/i.test(f.name)){report("対応する256 MiB以下の素材を選んでください。");return}
          void add({id:uuid(),name:f.name,kind:f.type.startsWith("image")||/\.(png|jpe?g|webp)$/i.test(f.name)?"image":f.type.startsWith("video")||/\.(mkv|mov|mp4|webm)$/i.test(f.name)?"video":"audio"},f);
        }}/>
        <button className="file-add" onClick={()=>fileInput.current?.click()}><Icon name="upload"/>素材を追加</button>
        <p>手元の素材はプロジェクト保存時にアップロードします。</p>
        {t.sources.map(s=><button className="bin-row" key={s.id} title="タイムラインに追加" onClick={()=>insert(s,media.current.get(s.id)!)}>
          <Icon name={s.kind==="audio"?"Music":"Editor"}/><span>{s.name}</span><Icon name="add" size={15}/></button>)}
      </section>
      <section className="monitor">
        <canvas width={w} height={h} ref={canvas} hidden={!hasVideo}/>
        {!hasVideo&&<div><Icon name={end?"Music":"Editor"} size={32}/><p>{end?"音声プレビュー":"動画や音楽を追加してください"}</p></div>}
      </section>
      <section className="inspector">
        {selected&&<><h3>クリップ · {selected.length.toFixed(2)} 秒</h3>
          <p>{t.sources.find(s=>s.id===selected.source)?.name}</p>
          {selected.track!=="video"&&<>
            {splitLevels.length>0&&<div className="split-levels">
              <div>分割時の音量<output>{splitLevels.join(" · ")}</output></div>
              <button className="soft" aria-label="分割時の音量を標準に戻す"
                onClick={()=>changeClip({startGain:undefined,peakGain:undefined,endGain:undefined})}>標準に戻す</button>
            </div>}
            <Slider label="フェードイン" max={selected.length-selected.fadeOut} value={selected.fadeIn} change={n=>changeClip({fadeIn:n})}/>
            <Slider label="フェードアウト" max={selected.length-selected.fadeIn} value={selected.fadeOut} change={n=>changeClip({fadeOut:n})}/>
            <button className="soft" disabled={!previous} title="前の音声と重なる部分で切り替えます" onClick={crossfade}>クロスフェード</button>
          </>}</>}
        {track&&<Mixer track={track} update={p=>updateTrack(track.id,p)}/>}
        <h3>Master</h3>
        <Slider label="出力" max={2} value={t.master} change={master=>commit({...t,master},"master")}/>
        <meter ref={meter} min={0} max={1} high={.95} optimum={.4} aria-label="出力レベル"/><small className="clip-warning">クリッピングを検出しました</small>
      </section>
    </div>
    <div className="transport" inert={!!busy}>
      <Tool name="undo" label="元に戻す" disabled={!past.current.length} act={()=>history()}/>
      <Tool name="redo" label="やり直す" disabled={!future.current.length} act={()=>history(true)}/>
      <Tool name="cut" label="分割" act={split} disabled={!selected||pos<=selected.start||pos>=selected.start+selected.length}/>
      <Tool name="copy" label="複製" act={duplicate} disabled={!selected}/><Tool name="remove" label="削除" act={remove} disabled={!selected}/>
      <Tool name="prev" label="先頭へ" act={()=>jump(0)}/><Tool name={playing?"pause":"play"} label={playing?"一時停止":"再生"} act={toggle} disabled={!end}/>
      <output>{clock(pos)}.{String(Math.floor(pos*1000)%1000).padStart(3,"0")} / {clock(end)}</output>
      <Region from={t.from} to={t.to} limit={end} change={(from,to)=>commit({...t,from,to},"range")}/>
      <input type="range" aria-label="ズーム" min="4" max="150" value={zoom} onChange={e=>scale(+e.target.value)}/>
    </div>
    <div className="timeline" inert={!!busy}>
      <div className="strips" style={{minWidth:width+104,"--sec":zoom+"px"} as React.CSSProperties}>
        <div className="ruler">
          <button className="add-lane" onClick={()=>commit({...t,tracks:[...t.tracks,newTrack(t.tracks.length+1)]})}>＋ トラック</button>
          <input type="range" min={0} max={width/zoom} value={pos} step=".001" style={{width}} aria-label="再生位置" onChange={e=>jump(+e.target.value)}/>
          {Array.from({length:Math.ceil(width/zoom/(Math.ceil(55/zoom)))},(_,i)=><span key={i} style={{left:104+i*Math.ceil(55/zoom)*zoom}}>{clock(i*Math.ceil(55/zoom))}</span>)}
        </div>
        {lane("video")}{t.tracks.map(r=>lane(r.id,r))}
        {valid&&<div className="chosen-range" style={{left:104+t.from*zoom,width:(t.to-t.from)*zoom}}/>}
        <div className="playhead" style={{left:104+pos*zoom}}/>
      </div>
    </div>
  </div>
}
