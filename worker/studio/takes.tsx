import {useEffect,useRef,useState} from "react";
import type {Source} from "../src/studio-project";
import {Credit,models,type MusicArgs} from "./music-form";
import {clock,mediaUrl} from "./api";
import {bytes,decode} from "./media";
import {peaks,wav} from "./mix";
import {Empty,Icon,Region,Tool,Wave} from "./ui";
import type {EditRequest} from "./editor";

export type Take={source:Source;args:MusicArgs;created:number};
type Shape={data:Float32Array;length:number};
const shapes=new Map<string,Shape>();
let queue=Promise.resolve();
function TakeWave({source}:{source:Source}){
  const node=useRef<HTMLSpanElement>(null);
  const [shape,show]=useState(shapes.get(source.id)),[failed,fail]=useState(false);
  useEffect(()=>{
    if(shape)return;
    let live=true;
    const observer=new IntersectionObserver(([entry])=>{
      if(!entry.isIntersecting)return;
      observer.disconnect();
      queue=queue.then(async()=>{
        if(!live)return;
        const b=await decode(await bytes(source));
        const result={data:peaks(b),length:b.duration};shapes.set(source.id,result);
        if(live)show(result);
      }).catch(()=>{if(live)fail(true)});
    });
    observer.observe(node.current!);
    return ()=>{live=false;observer.disconnect()};
  },[source.id,shape]);
  return <span className="take-wave" ref={node}>{shape?<><Wave data={shape.data}/><time>{clock(shape.length)}</time></>:<small>{failed?"波形を読み込めません":"波形を読み込み中…"}</small>}</span>
}

export function Takes({active,items,edit,reuse,sendSound,more,reload,emptyTitle}:{emptyTitle?:string;reload:()=>void;active:boolean;items:Take[];edit:(a:EditRequest)=>void;
  reuse:(args:MusicArgs)=>void;sendSound:(b:Blob)=>Promise<void>;more:React.ReactNode}){
  const [current,select]=useState<Take>(),[ab,compare]=useState<(Take|undefined)[]>([]);
  const [pos,time]=useState(0),[duration,length]=useState(0),[volume,level]=useState(.8);
  const [playing,play]=useState(false),[loop,repeat]=useState(false),[from,start]=useState(0),[to,end]=useState(0);
  const [error,report]=useState(""),[busy,wait]=useState(false);
  const [stars,star]=useState<string[]>(()=>{try{return JSON.parse(localStorage.getItem("studio-stars")||"[]")}catch{return []}});
  const player=useRef<HTMLAudioElement>(null),seekTo=useRef(0);
  const [query,search]=useState(""),[favs,only]=useState(false);
  const rows=items.filter(t=>(!favs||stars.includes(t.source.id))&&(t.args.prompt+" "+models[t.args.model]).toLowerCase().includes(query.toLowerCase()));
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
  const shape=current&&shapes.get(current.source.id);
  return <div className="takes">
    <div className="takes-head"><h2>Takes</h2><small>{rows.length}</small><Tool name="reuse" label="最新の曲を取得" act={reload}/>
      <label className="finder"><Icon name="search" size={15}/><input type="search" value={query} onChange={e=>search(e.target.value)} placeholder="曲を検索" aria-label="曲を検索"/></label>
      <Tool name="star" active={favs} act={()=>only(!favs)} label="お気に入りのみ"/></div>
    {error&&<p role="alert" className="alert">{error}</p>}
    <div className="take-list">
      {!rows.length&&<Empty page="Music" title={items.length?"該当する曲がありません":emptyTitle??"最初の曲を作りましょう"} hint={items.length?"検索条件を変更してください":"完成した曲をここで試聴・比較できます。"}/>}
      {rows.map(t=>{
        const {source:s,args}=t,isCurrent=s.id===current?.source.id,fav=stars.includes(s.id);
        return <div key={s.id} className="take" data-active={isCurrent}>
          <Tool name={isCurrent&&playing?"pause":"play"} label={(isCurrent&&playing?"停止 ":"試聴 ")+args.prompt} act={()=>listen(t)}/>
          <button className="take-title" onClick={()=>listen(t)}><strong>{args.prompt}</strong><small>{models[args.model]} · {new Date(t.created).toLocaleDateString("ja-JP")}</small></button>
          <button className="take-listen" aria-label="波形から再生" onClick={()=>listen(t)}><TakeWave source={s}/></button>
          <div className="take-buttons">
            {["A","B"].map((v,i)=><button className="slot" title={v+" に割り当て"} aria-pressed={ab[i]?.source.id===s.id} key={v}
              onClick={()=>compare([0,1].map(n=>n===i&&ab[n]?.source.id!==s.id?t:ab[n]?.source.id===s.id?undefined:ab[n]))}>{v}</button>)}
            <Tool name="star" label="お気に入り" active={fav} act={()=>{
              const next=fav?stars.filter(id=>id!==s.id):[...stars,s.id];star(next);
              try{localStorage.setItem("studio-stars",JSON.stringify(next))}catch{report("お気に入りを保存できません。")}
            }}/>
            <Tool name="reuse" label="設定を再利用" act={()=>reuse(args)}/>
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
        <strong>{current?.args.prompt??"曲を選択"}</strong>
        {["A","B"].map((v,i)=><button className="slot" key={v} disabled={!ab[i]} aria-pressed={!!current&&current.source.id===ab[i]?.source.id} title={ab[i]?.args.prompt??v+" に曲を割り当ててください"} onClick={()=>listen(ab[i]!,true)}>{v}</button>)}
        <input type="range" aria-label="音量" min="0" max="1" step=".01" value={volume} onChange={e=>{player.current!.volume=+e.target.value;level(+e.target.value)}}/>
      </div>
      <div className="scrub">
        {shape&&<Wave data={shape.data}/>}
        {valid&&<div className="chosen-range" style={{left:100*from/duration+"%",width:100*(to-from)/duration+"%"}}/>}
        <i className="playhead" style={{left:duration?pos/duration*100+"%":"0"}}/>
        <input type="range" min={0} max={duration||1} step=".01" aria-label="試聴位置" value={pos} onChange={e=>seek(+e.target.value)} disabled={!duration}/>
      </div>
      <div className="player-row">
        <Region from={from} to={to} limit={duration} change={(a,b)=>{start(a);end(b);if(a>=b)repeat(false)}}/>
        <Tool name="loop" label="区間ループ" active={loop} disabled={!valid} act={()=>{if(!loop)seek(from);repeat(!loop)}}/>
        <span className="mobile-credit"><Credit/></span>
        <button className="soft" disabled={!current||busy} onClick={()=>void send()}>{busy?"転送中…":"H3に送る"}</button>
        <button className="primary" disabled={!current} onClick={()=>edit({source:current!.source,...(valid?{from,to}:{})})}>Editorで開く</button>
      </div>
    </div>
  </div>
}
