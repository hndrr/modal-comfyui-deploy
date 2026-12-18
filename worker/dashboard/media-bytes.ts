import type {Args,Result,callRaw} from "./host.ts";

export type Info={prompt_id?:string;index?:number;filename:string;subfolder:string;format:"glb"|"spz";size:number;mimeType:string;url?:string;delivery:string;share_error?:string;etag?:string;delivery_ref?:{media_id:string;etag:string};delivery_route?:string};
export function raise(r:Result) {if(r.isError)throw Error(String(r.content?.find(x=>x.type==="text")?.text??"取得できませんでした。"))}

export async function mediaBytes(call:typeof callRaw,kind:string,start:Info,signal:AbortSignal,
  progress:(n:string)=>void,onMetadata:(info:Info)=>boolean) {
  const three=kind==="get_3d",audio=kind==="get_audio",review=kind==="open_split_video_review";
  const tool=three?"read_3d_part":audio?"read_audio_part":review?"read_split_review_part":"read_video_part";
  const key=three?"split/3dPart":audio?"split/audioPart":"split/videoPart";
  const limit=(audio?64:128)*1024**2;
  const until=Date.now()+110000;
  let info={...start},part=1024*1024;
  async function read(offset:number) {
    const args:Args=three?{filename:info.filename,subfolder:info.subfolder,etag:info.etag}:{prompt_id:info.prompt_id,index:info.index??0};
    if(review&&info.etag)args.version=info.etag;
    if(info.delivery_ref)args.delivery_ref=info.delivery_ref;
    if(info.delivery_route)args.delivery_route=info.delivery_route;
    let r:Result;
    for(;;){
      signal.throwIfAborted();
      r=await call(tool,{...args,byte_offset:offset,chunk_bytes:part});
      signal.throwIfAborted();
      if(!r.isError||!r._meta?.["split/starting"]||Date.now()>=until)break;
      progress("サーバーを起動中…");
      await new Promise(resolve=>setTimeout(resolve,2000));
    }
    raise(r);
    const m=r.structuredContent as (Info&{byte_offset:number;byte_length:number;next_offset:number|null})|undefined;
    if(!m || (three ? m.format!==info.format || m.subfolder!==info.subfolder || m.etag!==info.etag
        : m.prompt_id!==info.prompt_id || m.index!==(info.index??0)) ||
        info.delivery_ref && (m.delivery_ref?.media_id!==info.delivery_ref.media_id || m.delivery_ref?.etag!==info.delivery_ref.etag) ||
        info.delivery_route && m.delivery_route!==info.delivery_route)
      throw Error("選択した出力と取得したデータが一致しません。");
    if(review&&(!m.etag||info.etag&&m.etag!==info.etag))throw Error("動画の版を確認できません。赤入れを開き直してください。");
    if(info.delivery==="starting"){
      if(!Number.isSafeInteger(m.size)||m.size<=0||m.byte_offset!==0)throw Error("ファイル情報を確認できません。");
      info={...info,...m,delivery:"player"};
      if(!onMetadata(info))return;
    }
    if(!offset&&m.delivery_route==="original")info.delivery_route="original";
    // A host with a cached tool schema can omit chunk_bytes. Respect its original stride.
    if(!offset&&m.byte_length===(audio?128:512)*1024)part=m.byte_length;
    const length=Math.min(part,info.size-offset),end=offset+length;
    const data=r._meta?.[key];
    if(!Number.isSafeInteger(info.size)||info.size<=0||info.size>limit||m.size!==info.size||m.filename!==info.filename||
      m.mimeType!==info.mimeType||m.byte_offset!==offset||typeof data!=="string"||data.length!==4*Math.ceil(length/3))
      throw Error("ファイルの版またはサイズが一致しません。");
    const binary=atob(data);
    if(binary.length!==length||m.byte_length!==length||m.next_offset!==(end<info.size?end:null))
      throw Error("ファイルの一部を取得できませんでした。");
    const bytes=new Uint8Array(length);
    for(let i=0;i<length;i++)bytes[i]=binary.charCodeAt(i);
    return bytes;
  }

  // Establish the size, route and stride before issuing independent reads.
  if(info.delivery!=="starting"&&(!Number.isSafeInteger(info.size)||info.size<=0||info.size>limit))
    throw Error("プレビューのサイズ上限を超えています。保存リンクから開いてください。");
  const first=await read(0);
  if(!first)return;
  const parts=[first];
  let offset=first.length;
  while(offset<info.size){
    progress("読み込み中 "+Math.round(100*offset/info.size)+"%");
    const batch=[];
    while(batch.length<4&&offset<info.size){
      batch.push(read(offset));
      offset+=part;
    }
    // Promise.all retains byte order even if the last range arrives first.
    for(const bytes of await Promise.all(batch)){
      if(!bytes)return;
      parts.push(bytes);
    }
  }
  return new Blob(parts,{type:info.mimeType||"application/octet-stream"});
}
