import type {CallToolResult} from "@modelcontextprotocol/sdk/types.js";
import {z} from "zod";
import {AUDIO_PART_BYTES, VIDEO_PART_BYTES, audioSchema, videoSchema, base64, outputsOfKind, playerChunkBytes} from "./media.ts";
import {THREE_PART_BYTES} from "./three-media.ts";
import {readAtMost} from "./bounded-response.ts";
import {MediaDelivery, DeliveryError, deliveryRefSchema, outputFileSchema, mediaKind,
  type MediaSend, type OutputFile, type DeliveryRef, type DeliveryState, type ReadyMedia, type SourceMedia} from "./media-delivery.ts";

export const deliveredTools=new Set(["get_image","get_audio","get_video","get_3d","read_audio_part","read_video_part","read_3d_part"]);
const problem = (e:unknown) => e instanceof DeliveryError ? e : e instanceof z.ZodError ?
  new DeliveryError("invalid_media_reference") : new DeliveryError("delivery_unavailable",60);
const unavailable = (e:unknown) => {
  const p=problem(e);
  return {delivery_status:"unavailable",delivery_reason:p.code,...(p.retry ? {retry_after_seconds:p.retry} : {})};
};
const failure = (e:unknown):CallToolResult => {
  const p=problem(e);
  const next=p.code==="delivery_reference_required" ? "最新のプレイヤーで作品を開き直してください。CLI では byte_offset 0 からやり直し、返された delivery_ref または delivery_route を引き継いでください。" :
    p.retry ? `${p.retry} 秒後に再取得してください。` :
    "作品を開き直してください。本人が原本の取得を希望した場合だけ delivery_route に original を指定してください。";
  return {isError:true,content:[{type:"text",text:`Media から取得できませんでした（${p.code}）。${next} 再生成は行っていません。`}],
    ...(p.retry ? {_meta:{"split/deliveryPending":true,retry_after_seconds:p.retry}} : {})};
};
function summary(state:DeliveryState) {
  if(state.status==="ready") return {delivery_status:"ready",media_id:state.media_id,
    mimeType:state.mime_type,size:state.size_bytes,etag:state.etag,expires_at:state.expires_at};
  if(state.status==="pending") return {delivery_status:"pending",retry_after_seconds:state.retry_after_seconds};
  return {delivery_status:"unavailable",delivery_reason:state.status==="missing" ? state.reason : state.status};
}

// Sharing is optional. A failed grant must never invalidate a ready private copy.
async function linkFields(adapter:MediaDelivery,ref:Pick<ReadyMedia,"media_id"|"etag"|"share">,
  create:boolean):Promise<{url?:string;share_expires_at?:string;share_error?:string}> {
  if(!adapter.sharing) return adapter.link(ref.media_id,ref.etag,false);
  if(!create && !ref.share) return {};
  try {
    const link=ref.share ?? await adapter.link(ref.media_id,ref.etag,true);
    return {url:link.url,share_expires_at:link.expires_at};
  } catch(e) {return {share_error:problem(e).code};}
}

export async function callDeliveredMedia(adapter:MediaDelivery,send:MediaSend,name:string,args:Record<string,unknown>):Promise<CallToolResult> {
  const kind=name.includes("3d") ? "3d" : name.includes("audio") ? "audio" : name.includes("video") ? "video" : "image";
  const part=name.startsWith("read_");
  // A stateless read cannot infer the previous route from the current copy state.
  if(args.delivery_ref===undefined && (part || Number(args.byte_offset)>0))
    return failure(new DeliveryError("delivery_reference_required"));
  let file:OutputFile, ref:DeliveryRef, count:number|undefined;
  let ready:ReadyMedia|undefined;
  let prompt_id:string|undefined, index:number|undefined;
  try {
    if(kind==="audio" || kind==="video") {
      const parsed=(kind==="audio" ? audioSchema : videoSchema).parse(args);
      prompt_id=parsed.prompt_id.toLowerCase();index=parsed.index ?? 0;
    }
    if(args.delivery_ref!==undefined) {
      ref=deliveryRefSchema.parse(args.delivery_ref);file={filename:ref.filename,subfolder:ref.subfolder};
      if(mediaKind(ref.mime_type)!==kind || (kind==="3d" &&
        (args.filename!==ref.filename || (args.subfolder || "")!==ref.subfolder)) ||
        (prompt_id!==undefined && (ref.prompt_id!==prompt_id || ref.index!==index)))
        throw new DeliveryError("invalid_delivery_reference");
    } else {
      if(kind==="audio" || kind==="video") {
        const history=await send("/history/"+prompt_id,{method:"GET",signal:AbortSignal.timeout(50_000)});
        if(!history.ok) {await history.body?.cancel();throw new DeliveryError("source_history_unavailable");}
        const bytes=await readAtMost(history,8*1024*1024);
        if(!bytes) throw new DeliveryError("source_history_too_large");
        const job=JSON.parse(new TextDecoder().decode(bytes))?.[prompt_id!];
        if(job?.status?.completed!==true || job?.status?.status_str!=="success") throw new DeliveryError("source_job_not_completed");
        const files=outputsOfKind(job.outputs,kind);count=files.length;
        if(!files[index!]) throw new DeliveryError("output_not_found");
        file=outputFileSchema.parse(files[index!]);
      } else {
        file=outputFileSchema.parse(args);
        const allowed=kind==="3d" ? /\.(glb|spz)$/i : /\.(png|jpe?g|webp)$/i;
        if(!allowed.test(file.filename)) throw new DeliveryError("unsupported_media");
      }
      const state=await adapter.prepare(send,file,prompt_id ? {prompt_id} : undefined);
      if(state.status!=="ready") return failure(new DeliveryError("delivery_pending",state.status==="pending" ? state.retry_after_seconds : 60));
      ready=state;
      ref={...file,...(prompt_id ? {prompt_id,index} : {}),media_id:state.media_id,etag:state.etag,mime_type:state.mime_type,size_bytes:state.size_bytes};
    }

    // Read the private bytes before an optional share request can exhaust the deadline.
    const inline=kind==="image" && ref.size_bytes<=8*1024*1024 && ["image/png","image/jpeg","image/webp"].includes(ref.mime_type);
    const chunks=part || args.byte_offset!==undefined || args.chunk_bytes!==undefined;
    const offset=z.number().int().nonnegative().max(Number.MAX_SAFE_INTEGER-4*1024*1024).parse(args.byte_offset ?? 0);
    if(offset>=ref.size_bytes) throw new DeliveryError("range_out_of_bounds");
    let length=inline ? ref.size_bytes : kind==="audio" || kind==="video" ? 16 : 0;
    if(part) {
      const legacySize=kind==="3d" ? THREE_PART_BYTES : kind==="audio" ? AUDIO_PART_BYTES : VIDEO_PART_BYTES;
      length=playerChunkBytes.parse(args.chunk_bytes) ?? legacySize;
    } else if(chunks) length=z.number().int().min(1).max(4*1024*1024).parse(args.chunk_bytes ?? 4*1024*1024);
    const bytes=length ? await adapter.read(ref,offset,length) : new Uint8Array();

    // Pinned reads never need to create or renew a share.
    const link=await linkFields(adapter,ready ?? ref,!!ready);
    const metadata={...file,...(prompt_id ? {prompt_id,index} : {}),
      ...(count ? {[kind+"_count"]:count} : {}),mimeType:ref.mime_type,size:ref.size_bytes,
      ...link,etag:ref.etag,delivery_status:"ready",delivery_ref:ref};
    const linkLabel=link.url ? (adapter.sharing ? "24-hour share link: " : "open or save after website login: ")+link.url :
      link.share_error ? `Private Media copy only. No share link (${link.share_error}).` : "Private Media copy only.";
    const format=kind==="3d" ? ref.mime_type==="model/gltf-binary" ? "glb" : "spz" : undefined;
    const originalHint="原本が必要な場合は「原本を開く（Modal）」を選ぶか、チャットで原本の取得を依頼してください。";
    if(kind==="image") {
      if(!inline && !link.url) return {structuredContent:{...metadata,delivery:"metadata"},
        content:[{type:"text",text:`${file.filename} は 8 MiB を超え、共有リンクも作成できませんでした（${link.share_error}）。画像本体は含まれていません。${originalHint}`}]};
      const content:CallToolResult["content"]=[{type:"text",text:`${file.filename} — ${linkLabel}`}];
      if(inline) content.unshift({type:"image",mimeType:ref.mime_type,data:base64(bytes)});
      return {structuredContent:{...metadata,delivery:inline ? "inline" : "link"},content};
    }
    if(!chunks) {
      let text=`${file.filename} — use the inline ${kind} viewer. Retrieval alone does not confirm playback. ${linkLabel}`;
      if(kind==="3d" && !link.url)
        text=`${file.filename} の共有リンクはありません。対応ビューアーで読み込んだ後は「ファイルを保存」を使えます。${originalHint}`;
      if(kind==="audio" && ref.size_bytes>64*1024**2) {
        const hint=link.url ? linkLabel : `再生リンクはありません。CLI では本人用コピーを分割取得できます。${originalHint}`;
        text=`${file.filename} は 64 MiB を超えるため、チャット内で再生できません。${hint}`;
      }
      return {structuredContent:{...metadata,...(format ? {format} : {}),delivery:kind==="3d" ? "viewer" : "player"},
        content:[{type:"text",text}]};
    }
    const blob=base64(bytes),next=offset+bytes.length;
    const complete=offset===0 && next===ref.size_bytes;
    const info={...metadata,...(format ? {format} : {}),delivery:part ? "chunk" : complete ? "inline" : "chunk",
      byte_offset:offset,byte_length:bytes.length,next_offset:next<ref.size_bytes ? next : null};
    if(part) return {structuredContent:info,content:[],_meta:{[`split/${kind}Part`]:blob}};
    return {structuredContent:info,content:[{type:"text",text:JSON.stringify(info)},
      complete && kind==="audio" ? {type:"audio",mimeType:ref.mime_type,data:blob} :
      {type:"resource",annotations:{audience:["user"]},resource:{uri:(link.url ?? "urn:uuid:"+ref.media_id)+(complete ? "" : `#bytes=${offset}-${next-1}`),
        mimeType:complete ? ref.mime_type : "application/octet-stream",blob}}]};
  } catch(e) {return failure(e);}
}

const outputPageSchema=z.object({items:z.array(z.object({filename:z.string(),subfolder:z.string().default(""),index:z.number().int().nonnegative(),
  kind:z.enum(["image","audio","video","3d"])}).passthrough()),
  next_offset:z.number().int().nonnegative().nullable(),total:z.number().int().nonnegative()}).passthrough();
export async function deliveryOutputs(adapter:MediaDelivery,send:MediaSend,value:unknown,prepare:boolean,promptId?:string) {
  const page=outputPageSchema.parse(value);
  const items:Record<string,unknown>[]=page.items.map(({url:_,...file})=>file);
  const inspected:Array<{source:SourceMedia;position:number}>=[];
  // Bound open connections while avoiding up to 32 sequential HEAD round trips.
  for(let offset=0;offset<items.length;offset+=6) {
    const batch=await Promise.all(page.items.slice(offset,offset+6).map(async(file,j)=>{
      const position=offset+j;
      try {return {source:await adapter.inspect(send,outputFileSchema.parse(file)),position};}
      catch(e) {Object.assign(items[position],unavailable(e));return undefined;}
    }));
    for(const entry of batch) if(entry) inspected.push(entry);
  }
  if(inspected.length) {
    try {
      const states=await adapter.lookup(inspected.map(({source})=>source));
      for(const [i,{source,position}] of inspected.entries()) {
        try {
          const ref=promptId ? {prompt_id:promptId,index:page.items[position].index} : undefined;
          const state=prepare ? await adapter.prepareSource(send,source,states[i],ref) : states[i];
          Object.assign(items[position],summary(state));
          if(state.status==="ready") Object.assign(items[position],await linkFields(adapter,state,prepare));
        }
        catch(e) {Object.assign(items[position],unavailable(e));}
      }
    } catch(e) {for(const {position} of inspected) Object.assign(items[position],unavailable(e));}
  }
  return {...page,items};
}
