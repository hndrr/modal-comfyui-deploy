import {useEffect,useRef,useState} from "react";
import {isDeliveryLink} from "../src/delivery-link";
import {createViewer} from "../viewer/render";
import {audioBudget} from "../viewer/audio-budget.js";
import {mountReview} from "../viewer/redline-editor.js";
import {reviewMarkup} from "../src/generated/video-redline";
import {callRaw,expand,getLaunch,openLink,payload,sendReview,supportsMessages,type Args,type Result} from "./host";

export type Target = {tool:string; args:Args; label?:string};
export function mediaLink(value:unknown) {
  if(typeof value!=="string" || !URL.canParse(value)) return;
  const u=new URL(value), config=window.splitDashboardConfig;
  if(!u.username&&!u.password&&((u.origin===config.browserOrigin&&u.pathname==="/view")||isDeliveryLink(u,config.linkBase))) return u.href;
}
type Info={prompt_id?:string;index?:number;filename:string;subfolder:string;format:"glb"|"spz";size:number;mimeType:string;url?:string;delivery:string;share_error?:string;etag?:string;delivery_ref?:{media_id:string;etag:string};delivery_route?:string};
function raise(r:Result) {if(r.isError)throw Error(String(r.content?.find(x=>x.type==="text")?.text??"取得できませんでした。"))}
async function mediaBytes(kind:string, start:Info, signal:AbortSignal, progress:(n:string)=>void, onMetadata:(info:Info)=>boolean) {
  const three=kind==="get_3d",audio=kind==="get_audio",review=kind==="open_split_video_review";
  const part=audio?128*1024:512*1024,limit=(audio?64:128)*1024**2;
  const tool=three?"read_3d_part":audio?"read_audio_part":review?"read_split_review_part":"read_video_part";
  const key=three?"split/3dPart":audio?"split/audioPart":"split/videoPart";
  const parts:Uint8Array<ArrayBuffer>[]=[];
  let info={...start},offset=0;
  const until=Date.now()+110000;
  do{
    signal.throwIfAborted();
    if(info.delivery!=="starting"&&(!Number.isSafeInteger(info.size)||info.size<=0||info.size>limit))throw Error("プレビューのサイズ上限を超えています。保存リンクから開いてください。");
    const args:Args=three?{filename:info.filename,subfolder:info.subfolder,etag:info.etag}:{prompt_id:info.prompt_id,index:info.index??0};
    if(review&&info.etag)args.version=info.etag;
    if(info.delivery_ref)args.delivery_ref=info.delivery_ref;
    if(info.delivery_route)args.delivery_route=info.delivery_route;
    const r=await callRaw(tool,{...args,byte_offset:offset});
    signal.throwIfAborted();
    if(r.isError && r._meta?.["split/starting"] && Date.now()<until){
      progress("サーバーを起動中…"); await new Promise(resolve=>setTimeout(resolve,2000));continue;
    }
    raise(r);
    const m=r.structuredContent as (Info&{byte_offset:number;byte_length:number;next_offset:number|null})|undefined;
    if(!m || (three ? m.format!==info.format || m.subfolder!==info.subfolder || m.etag!==info.etag
        : m.prompt_id!==info.prompt_id || m.index!==(info.index??0)) ||
        info.delivery_ref && (m.delivery_ref?.media_id!==info.delivery_ref.media_id || m.delivery_ref?.etag!==info.delivery_ref.etag))
      throw Error("選択した出力と取得したデータが一致しません。");
    if(review&&(!m.etag||info.etag&&m.etag!==info.etag))throw Error("動画の版を確認できません。赤入れを開き直してください。");
    if(info.delivery==="starting"){
      if(!Number.isSafeInteger(m.size)||m.size<=0||m.byte_offset!==0)throw Error("ファイル情報を確認できません。");
      info={...info,...m,delivery:"player"};
      if(!onMetadata(info))return;
    }
    if(!offset&&m.delivery_route==="original")info.delivery_route="original";
    const data=r._meta?.[key];
    if(!Number.isSafeInteger(info.size)||info.size<=0||info.size>limit||m.size!==info.size||m.filename!==info.filename||
      m.mimeType!==info.mimeType||m.byte_offset!==offset||typeof data!=="string"||data.length>4*Math.ceil(part/3))throw Error("ファイルの版またはサイズが一致しません。");
    const bytes=Uint8Array.from(atob(data),c=>c.charCodeAt(0));
    offset+=bytes.length;
    if(!bytes.length||m.byte_length!==bytes.length||offset>info.size||m.next_offset!==(offset<info.size?offset:null))throw Error("ファイルの一部を取得できませんでした。");
    parts.push(bytes);progress("読み込み中 "+Math.round(100*offset/info.size)+"%");
  }while(info.delivery==="starting"||offset<info.size);
  return new Blob(parts,{type:info.mimeType||"application/octet-stream"});
}
const reviewDrafts=new Map<string,unknown>();
function AudioPlayer({blob}:{blob:Blob}) {
  const ctx=useRef<AudioContext|null>(null), buffer=useRef<AudioBuffer|null>(null),source=useRef<AudioBufferSourceNode|null>(null);
  const since=useRef(0),[pos,setPos]=useState(0),[duration,setDuration]=useState(0),[playing,setPlaying]=useState(false),[error,err]=useState(""),[busy,setBusy]=useState(false);
  const alive=useRef(true);
  useEffect(()=>{alive.current=true;return()=>{alive.current=false;source.current?.stop();if(ctx.current)void ctx.current.close()}},[]);
  useEffect(()=>{if(!playing)return;const t=setInterval(()=>setPos(Math.min(duration,ctx.current!.currentTime-since.current)),180);return()=>clearInterval(t)},[playing,duration]);
  function stop(){if(source.current){source.current.onended=null;source.current.stop();source.current.disconnect();source.current=null;}setPlaying(false)}
  function start(at:number){const c=ctx.current!,s=c.createBufferSource();s.buffer=buffer.current;s.connect(c.destination);source.current=s;since.current=c.currentTime-at;
    s.onended=()=>{s.disconnect();source.current=null;if(alive.current){setPos(buffer.current!.duration);setPlaying(false)}};s.start(0,at);setPlaying(true)}
  async function toggle(){
    if(playing){stop();return}setBusy(true);err("");
    try{const c=ctx.current??=new AudioContext({sampleRate:48000});await c.resume();
      if(!alive.current)return;
      if(!buffer.current){const bytes=await blob.arrayBuffer();
        if(!alive.current)return;
        const est=audioBudget(new Uint8Array(bytes),blob.type);
        if(!est||est.seconds>600||est.pcmBytes>128*1024**2)throw Error("展開後の音声が上限を超えるか確認できません。保存して再生してください。");
        buffer.current=await c.decodeAudioData(bytes);if(!alive.current)return;setDuration(buffer.current.duration)}
      if(alive.current)start(pos>=buffer.current.duration?0:pos);
    }catch(e){if(alive.current)err(String(e))}finally{if(alive.current)setBusy(false)}
  }
  return <div className="audio-controls"><button disabled={busy} onClick={toggle}>{playing?"一時停止":"再生"}</button><input aria-label="再生位置" type="range" value={pos} step=".1" max={duration} disabled={!duration} onChange={e=>{const t=Number(e.target.value);stop();setPos(t);if(playing&&t<duration)start(t)}}/><output>{Math.floor(pos)} / {Math.ceil(duration)} 秒</output>{error&&<p role="alert">{error}</p>}</div>
}
function ReviewVideo({src,r,onError}:{src:string;r:Result;onError:()=>void}){
  const ref=useRef<HTMLDivElement>(null),error=useRef(onError);error.current=onError;
  useEffect(()=>{
    const root=ref.current!, signal=new AbortController();
    root.innerHTML=reviewMarkup;
    const video=document.createElement("video");video.controls=true;video.playsInline=true;video.src=src;root.prepend(video);
    const update=mountReview(video,id=>root.querySelector("#"+id),(method,p)=>method==="ui/message"?sendReview(p):callRaw(p.name,p.arguments),supportsMessages,()=>getLaunch().ready,signal.signal,reviewDrafts);
    update(r.structuredContent,r._meta);video.onerror=()=>{update(null,{});error.current()};
    return()=>{signal.abort();update(null,{});video.onerror=null;video.pause();video.removeAttribute("src");video.load();root.replaceChildren()};
  },[src,r]);return <div ref={ref} className="review-video"/>;
}
function Model({blob,format,onError}:{blob:Blob;format:"glb"|"spz";onError:(msg:string)=>void}) {
  const ref=useRef<HTMLDivElement>(null),viewer=useRef<ReturnType<typeof createViewer>|null>(null),error=useRef(onError);error.current=onError;
  useEffect(()=>{let active=true;void(async()=>{try{const buf=await blob.arrayBuffer();if(!active)return;
    viewer.current=createViewer(ref.current!,e=>{if(active)error.current(String(e))});await viewer.current.load(buf,format);if(active)ref.current!.dataset.state="ready";
  }catch(e){if(active)error.current(String(e))}})();return()=>{active=false;viewer.current?.dispose();viewer.current=null}},[blob,format]);
  return <><div className="model-stage" ref={ref}/><button onClick={()=>viewer.current?.reset()}>視点をリセット</button></>
}
export function Preview({target,initial,onReview}:{target:Target;initial?:Result;onReview?:(info:Info)=>void}) {
  const [attempt,retry]=useState(0),[r,setR]=useState<Result>(),[src,setSrc]=useState(""),[blob,setBlob]=useState<Blob>(),[status,msg]=useState(""),[failed,fail]=useState(false);
  const [manual,setManual]=useState<{result:Result;attempt:number}>();
  const [original,setOriginal]=useState<Args>();
  const identity=JSON.stringify(original??target.args);
  const kind=target.tool,info=r?.structuredContent as Info|undefined;
  const media=window.splitDashboardConfig.linkBase!==undefined&&kind!=="open_split_video_review";
  const privateRead=media&&!original&&target.args.delivery_route!=="original";
  useEffect(()=>{
    const abort=new AbortController();let url="";
    setSrc("");setBlob(undefined);fail(false);setR(undefined);msg("読み込み中…");
    void(async()=>{try{
      const args=JSON.parse(identity);
      let res=manual?.attempt===attempt ? manual.result : initial && !attempt && !original ? initial : await callRaw(kind,args);
      // A cold controller hasn't selected a copy yet. Retry the initial read, never an unpinned part.
      const until=Date.now()+110000;
      while(privateRead && res.structuredContent?.delivery==="starting"){
        if(Date.now()>=until)throw Error("起動に時間がかかっています。しばらく待ってから再取得してください。");
        msg("サーバーを起動中…");
        await new Promise(resolve=>setTimeout(resolve,2000));
        abort.signal.throwIfAborted();
        res=await callRaw(kind,{prompt_id:res.structuredContent.prompt_id,index:res.structuredContent.index,...args});
      }
      abort.signal.throwIfAborted();raise(res);
      const i=res.structuredContent as Info|undefined;
      if(!i)throw Error(String(payload(res)??"ファイル情報がありません。"));
      if(privateRead&&!i.delivery_ref)throw Error("配信元を確認できません。最新のプレイヤーで開き直してください。");
      setR(res);
      if(kind==="get_image"){const image=res.content?.find(x=>x.type==="image");
        if(image&&["image/png","image/jpeg","image/webp"].includes(image.mimeType)&&image.data.length<=4*Math.ceil(8*1024**2/3)){
          setSrc("data:"+image.mimeType+";base64,"+image.data);msg("");return}
        msg(i.url?"保存ページから画像を開けます。":"画像がプレビュー上限の 8 MiB を超えています。原本が必要な場合は「原本を開く（Modal）」を選択してください。");return}
      const audio=kind==="get_audio",video=kind==="get_video"||kind==="open_split_video_review";
      const limit=(audio?64:128)*1024**2;
      function onMetadata(current:Info){
        if(kind==="open_split_video_review"){
          if(!current.etag)throw Error("動画の版を確認できません。赤入れを開き直してください。");
          const review=res._meta?.["split/review"] as {sharing?:boolean}|undefined;
          setR({...res,structuredContent:current,_meta:{...res._meta,"split/review":{...review,version:current.etag}}});
        }else if(current!==i)setR({...res,structuredContent:current});
        if(current.delivery==="link" || current.size>limit){
          const link=mediaLink(current.url);
          if(video&&!current.delivery_ref&&link&&new URL(link).origin===window.splitDashboardConfig.browserOrigin){
            const u=new URL(link);u.pathname="/api/view";
            if(kind==="open_split_video_review"&&current.etag)u.searchParams.set("split_review_version",current.etag);
            setSrc(u.href);msg("");
          }else if(audio&&privateRead&&!link&&current.size>limit)msg("64 MiB を超える音声はチャット内で再生できません。原本が必要な場合は「原本を開く（Modal）」を選択してください。");
          else msg(link?"このファイルは保存ページから開けます。":"プレビューに使えるファイルのサイズを超えています。");
          return false;
        }
        if(audio&&current.size>4*1024**2&&!manual){msg("再生するには音声を読み込んでください。");return false}
        return true;
      }
      if(i.delivery!=="starting"&&!onMetadata(i))return;
      const inline=res.content?.find(x=>x.type==="audio"),oldVideo=res._meta?.["split/video"];
      const inlineData=kind==="get_audio"&&inline?.type==="audio"?inline.data:typeof oldVideo==="string"?oldVideo:undefined;
      const loaded=i.delivery==="inline" && inlineData && i.size>0&&i.size<=limit&&inlineData.length===4*Math.ceil(i.size/3)
        ? new Blob([Uint8Array.from(atob(inlineData),c=>c.charCodeAt(0))],{type:i.mimeType})
        : await mediaBytes(kind,i,abort.signal,msg,onMetadata);
      abort.signal.throwIfAborted();
      if(loaded){setBlob(loaded);url=URL.createObjectURL(loaded);setSrc(url);msg("")}
    }catch(e){if(!abort.signal.aborted){msg(e instanceof Error?e.message:String(e));fail(true)}}})();
    return()=>{abort.abort();if(url)URL.revokeObjectURL(url)};
  },[identity,kind,initial,attempt,manual,original,privateRead]);
  function playbackError(s:string){msg(s);fail(true)}
  function openOriginal(){
    const file=info??initial?.structuredContent;
    const selection=kind==="get_image"||kind==="get_3d" ? {filename:file?.filename,subfolder:file?.subfolder}
      : {prompt_id:file?.prompt_id,index:file?.index};
    setManual(undefined);
    setOriginal({...selection,...target.args,delivery_ref:undefined,delivery_route:"original"});
  }
  const link=mediaLink(info?.url);
  return <section className="preview" aria-label="プレビュー"><header><h2>{info?.filename??target.label??"プレビュー"}</h2>
    {kind==="open_split_video_review"&&getLaunch().fullscreen&&<button onClick={()=>void expand()}>全画面</button>}</header>
    {src&&kind==="get_image"&&<div className="image-stage"><img src={src} alt={info?.filename} onError={()=>playbackError("画像を表示できません。")}/></div>}
    {src&&kind==="get_video"&&<video src={src} controls playsInline onError={()=>playbackError("動画を再生できません。")}/>}
    {src&&kind==="open_split_video_review"&&r&&<ReviewVideo src={src} r={r} onError={()=>playbackError("動画を再生できません。版を再確認してください。")}/>}
    {blob&&kind==="get_audio"&&<AudioPlayer blob={blob}/>}
    {blob&&kind==="get_3d"&&info&&<Model blob={blob} format={info.format} onError={playbackError}/>}
    {info?.share_error&&<p role="status">共有リンクを作成できませんでした（{info.share_error}）。本人用のコピーは Media に保存されています。</p>}
    {status&&<p role="status">{status}</p>}<footer className="toolbar">
      {failed&&<button onClick={()=>retry(x=>x+1)}>再取得</button>}
      {kind==="get_audio"&&r&&info&&info.delivery!=="link"&&!manual&&!src&&info.size>4*1024**2&&info.size<=64*1024**2&&<button onClick={()=>setManual({result:r,attempt})}>音声を読み込む</button>}
      {src&&/^(blob:|data:)/.test(src)&&<a download={info?.filename} href={src}>ファイルを保存</a>}
      {privateRead&&(failed||info)&&<button onClick={openOriginal}>原本を開く（Modal）</button>}
      {link&&<button onClick={()=>void openLink(link)}>保存ページを開く</button>}
      {kind==="get_video"&&info&&onReview&&<button onClick={()=>onReview(info)}>動画に赤入れ</button>}
    </footer></section>
}
