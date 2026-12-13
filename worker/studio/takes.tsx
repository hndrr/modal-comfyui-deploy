import {useEffect,useRef,useState} from "react";
import {PHASE_LABEL,STATUS_LABEL,determinate,duration as elapsed,type Job} from "../dashboard/jobs";
import type {Source} from "../src/studio-project";
import {models,type MusicArgs} from "../dashboard/music-form";
import {clock,mediaUrl} from "./api";
import {bytes,decode} from "./media";
import {wav,peaks} from "./mix";
import {Empty,Icon,Region,Tool,Wave} from "./ui";
import type {EditRequest} from "./editor";

export type Take={source:Source;args?:MusicArgs;created:number;waveform?:{peaks:number[];duration:number}|null};

export type TakeJob={id?:string;job?:Job;prompt:string;args?:MusicArgs;created:number;state:"sending"|"tracking"|"paused"|"copying"|"history"};
const phases:Record<string,string>={...PHASE_LABEL,dispatching:"割り当て中",initializing:"モデル準備中",executing:"生成中",saving:"保存中"};

function TakeStatus({entry,details}:{entry:TakeJob;details:(id:string)=>void}){
  const {id,job,prompt,args,state}=entry;
  const live=state==="tracking",history=state==="history";
  const progress=live&&job&&determinate(job);
  let label;
  if(state==="sending")label="送信中";
  else if(state==="paused")label="確認を一時停止";
  else if(state==="copying")label="音源を転送中";
  else if(history)label=job?STATUS_LABEL[job.status]:"端末の履歴";
  else if(!job)label="受付済み";
  else if(job.cancel_requested)label="中止を依頼中";
  else label=job.phase==="unknown"?STATUS_LABEL[job.status]:phases[job.phase];
  const running=live&&job?.status==="running"&&!job.cancel_requested&&job.phase!=="waiting_for_gpu";
  return <button className="take-status" data-stage={history?job?.status??"history":running?"running":state}
    disabled={!id} onClick={()=>id&&details(id)} title={id?"詳細を表示":undefined}>
    <span className="take-symbol" aria-hidden="true"><Icon name="Music"/></span>
    <span className="take-title"><strong>{prompt}</strong>
      <small>{args?[models[args.model],clock(args.duration),args.gpu].join(" · "):"Music"}
        {history&&job?.status==="completed"&&" · Modal に保存済み"}</small>
    </span>
    <span className="take-stage"><span role="status">{label}</span>
      {progress?<small>{Math.floor(progress.value/progress.max*100)}%</small>:
        job?.elapsed_seconds!=null&&!history&&state!=="copying"&&<small>経過 {elapsed(job.elapsed_seconds)}</small>}
    </span>
    {id&&<span className="take-detail" aria-hidden="true">›</span>}
  </button>
}

const title=(t:Take)=>t.args?.prompt??t.source.name;
export function Takes({active,items,jobs,details,edit,reuse,sendSound,more,reload,emptyTitle}:{
  jobs:TakeJob[];details:(id:string)=>void;emptyTitle?:string;reload:()=>void;active:boolean;items:Take[];edit:(a:EditRequest)=>void;
  reuse:(args:MusicArgs)=>void;sendSound:(b:Blob)=>Promise<void>;more:React.ReactNode}){
  const [current,select]=useState<Take>(),[ab,compare]=useState<(Take|undefined)[]>([]);
  const [pos,time]=useState(0),[duration,length]=useState(0),[volume,level]=useState(.8);
  const [playing,play]=useState(false),[loop,repeat]=useState(false),[from,start]=useState(0),[to,end]=useState(0);
  const [error,report]=useState(""),[busy,wait]=useState(false);
  const [stars,star]=useState<string[]>(()=>{try{return JSON.parse(localStorage.getItem("studio-stars")||"[]")}catch{return []}});
  const player=useRef<HTMLAudioElement>(null),seekTo=useRef(0);
  const [query,search]=useState(""),[favs,only]=useState(false);
  const [shapes,setShapes]=useState(new Map<string,Take["waveform"]>());
  useEffect(()=>{
    if(!current?.source.media||current.waveform||shapes.has(current.source.id))return;
    let active=true;
    const source=current.source;
    void bytes(source).then(decode).then(buffer=>{
      if(active)setShapes(prev=>new Map(prev).set(source.id,{peaks:Array.from(peaks(buffer)),duration:buffer.duration}));
    }).catch(()=>{/* The browser may still support playback without decoding a waveform. */});
    return ()=>{active=false};
  },[current]);
  const matches=(text:string,args?:MusicArgs)=>(text+" "+(args?models[args.model]:"")).toLowerCase().includes(query.toLowerCase());
  const rows=items.filter(t=>(!favs||stars.includes(t.source.id))&&matches(title(t),t.args));
  const queue=jobs.filter(j=>j.state!=="history");
  const history=jobs.filter(j=>j.state==="history"&&!favs&&matches(j.prompt,j.args));
  const listing=history.length?[...rows,...history].sort((a,b)=>b.created-a.created):rows;
  const queueRef=useRef<HTMLDivElement>(null);
  useEffect(()=>{
    if(queueRef.current)queueRef.current.scrollTop=0;
  },[queue[0]?.id]);
  function seek(p:number){if(player.current){player.current.currentTime=p;time(p)}}
  function listen(t:Take,match=false){
    const p=player.current!;report("");
    if(current?.source.id===t.source.id&&!match&&!p.paused){p.pause();return}
    if(current?.source.id!==t.source.id){
      seekTo.current=match?p.currentTime:0;
      p.src=mediaUrl(t.source);p.volume=volume;select(t);
      if(!match){start(0);end(0);repeat(false)}
    }
    void p.play().catch(e=>{if(e.name!=="AbortError")report("再生できません。音源をご確認ください。")});
  }
  useEffect(()=>{if(!active)player.current?.pause()},[active]);
  useEffect(()=>{
    if(!loop||!playing)return;
    const timer=setInterval(()=>{
      const audio=player.current!;
      if(audio.currentTime>=to||audio.currentTime<from)seek(from);
    },30);
    return ()=>clearInterval(timer);
  },[loop,from,to,playing]);
  const valid=from<to&&to<=duration;
  async function send(){
    if(!current)return;
    wait(true);report("");
    try{
      const b=await decode(await bytes(current.source));
      await sendSound(valid?wav(b,from,to):wav(b));
    }catch(e){report((e as Error).message)}finally{wait(false)}
  }
  const at=rows.findIndex(t=>t.source.id===current?.source.id);
  const shape=current?.waveform??(current&&shapes.get(current.source.id));
  return <div className="takes">
    <div className="takes-head"><h2>Takes</h2><small>{listing.length+queue.length}</small><Tool name="reuse" label="最新の曲を取得" act={reload}/>
      <label className="finder"><Icon name="search" size={15}/><input type="search" value={query} onChange={e=>search(e.target.value)} placeholder="曲を検索" aria-label="曲を検索"/></label>
      <Tool name="star" active={favs} act={()=>only(!favs)} label="お気に入りのみ"/></div>
    {error&&<p role="alert" className="alert">{error}</p>}
    {!!queue.length&&<div className="take-queue" ref={queueRef} role="region" aria-label="曲の生成状況">
      {queue.map(entry=><TakeStatus key={entry.id??"sending"} entry={entry} details={details}/>)}
    </div>}
    <div className="take-list">
      {!queue.length&&!listing.length&&<Empty page="Music" title={items.length||jobs.length?"該当する曲がありません":emptyTitle??"最初の曲を作りましょう"} hint={items.length||jobs.length?"検索条件を変更してください":"完成した曲をここで試聴・比較できます。"}/>}
      {listing.map(t=>{
        if(!("source" in t))return <TakeStatus key={t.id} entry={t} details={details}/>;
        const {source:s,args}=t,wave=t.waveform??shapes.get(s.id),isCurrent=s.id===current?.source.id,fav=stars.includes(s.id);
        return <div key={s.id} className="take" data-active={isCurrent}>
          <Tool name={isCurrent&&playing?"pause":"play"} label={(isCurrent&&playing?"停止 ":"試聴 ")+title(t)+(s.media?"":"（Modal CPU）")} act={()=>listen(t)}/>
          <button className="take-title" onClick={()=>listen(t)}><strong>{title(t)}</strong><small>{args?models[args.model]:"Audio"}{!s.media&&"（Modal CPU）"} · {new Date(t.created).toLocaleDateString("ja-JP")}</small></button>
          <button className="take-listen" aria-label="波形から再生" onClick={()=>listen(t)}><span className="take-wave">
            {wave&&<Wave data={wave.peaks}/>}<time>{wave||args?clock(wave?.duration??args!.duration):"—"}</time>
          </span></button>
          <div className="take-buttons">
            {["A","B"].map((v,i)=><button className="slot" title={v+" に割り当て"} aria-pressed={ab[i]?.source.id===s.id} key={v}
              onClick={()=>compare([0,1].map(n=>n===i&&ab[n]?.source.id!==s.id?t:ab[n]?.source.id===s.id?undefined:ab[n]))}>{v}</button>)}
            <Tool name="star" label="お気に入り" active={fav} act={()=>{
              const next=fav?stars.filter(id=>id!==s.id):[...stars,s.id];star(next);
              try{localStorage.setItem("studio-stars",JSON.stringify(next))}catch{report("お気に入りを保存できません。")}
            }}/>
            {args&&<Tool name="reuse" label="設定を再利用" act={()=>reuse(args)}/>}
            <Tool name="Editor" label="Editorに追加" act={()=>edit({source:s})}/>
            <a href={mediaUrl(s)} className="icon-btn" download={s.name} title="WAVを保存" aria-label="WAVを保存"><Icon name="download"/></a>
          </div>
        </div>
      })}
      {more}
    </div>
    <audio ref={player} onPlay={()=>play(true)} onPause={()=>play(false)}
      onTimeUpdate={e=>time(e.currentTarget.currentTime)} onEnded={()=>{if(loop){seek(from);void player.current?.play()}}}
      onLoadedMetadata={e=>{const d=e.currentTarget.duration;length(d);seek(Math.min(seekTo.current,d-.001));if(to>d){end(0);start(0);repeat(false)}}}/>
    <div className="player" hidden={!items.length&&!current}>
      <div className="player-row">
        <Tool name="prev" label="前の曲" act={()=>listen(rows[at-1])} disabled={at<=0}/>
        <Tool name={playing?"pause":"play"} label={playing?"一時停止":"再生"} act={()=>listen(current??rows[0])} disabled={!current&&!rows.length}/>
        <Tool name="next" label="次の曲" act={()=>listen(rows[at+1])} disabled={!rows[at+1]}/>
        <time>{clock(pos)} / {clock(duration)}</time>
        <strong>{current?title(current):"曲を選択"}</strong>
        {["A","B"].map((v,i)=><button className="slot" key={v} disabled={!ab[i]} aria-pressed={!!current&&current.source.id===ab[i]?.source.id} title={ab[i]?title(ab[i]):v+" に曲を割り当ててください"} onClick={()=>listen(ab[i]!,true)}>{v}</button>)}
        <input type="range" aria-label="音量" min="0" max="1" step=".01" value={volume} onChange={e=>{player.current!.volume=+e.target.value;level(+e.target.value)}}/>
      </div>
      <div className="scrub">
        {shape&&<Wave data={shape.peaks}/>}
        {valid&&<div className="chosen-range" style={{left:100*from/duration+"%",width:100*(to-from)/duration+"%"}}/>}
        <i className="playhead" style={{left:duration?pos/duration*100+"%":"0"}}/>
        <input type="range" min={0} max={duration||1} step=".01" aria-label="試聴位置" value={pos} onChange={e=>seek(+e.target.value)} disabled={!duration}/>
      </div>
      <div className="player-row">
        <Region from={from} to={to} limit={duration} change={(a,b)=>{start(a);end(b);if(a>=b)repeat(false)}}/>
        <Tool name="loop" label="区間ループ" active={loop} disabled={!valid} act={()=>{if(!loop)seek(from);repeat(!loop)}}/>
        <button className="soft" disabled={!current||busy} onClick={()=>void send()}>{busy?"転送中…":"H3に送る"}</button>
        <button className="primary" disabled={!current} onClick={()=>edit({source:current!.source,...(valid?{from,to}:{})})}>Editorで開く</button>
      </div>
    </div>
  </div>
}
