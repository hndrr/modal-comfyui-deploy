import type {CallToolResult} from "@modelcontextprotocol/sdk/types.js";
import {z} from "zod";
import {readAtMost} from "./bounded-response.ts";
import {AUDIO_PART_BYTES, audioPartInputs, audioSchema, base64, getMedia, mediaHeaderValid, savedOutputFileSchema, VIDEO_PART_BYTES, videoPartInputs, videoSchema} from "./media.ts";
import {get3D} from "./three-media.ts";
import type {MediaDelivery} from "./media-delivery.ts";
import {deliveryOutputs} from "./delivered-media.ts";

type Send = (path:string, init:RequestInit) => Promise<Response>;
const failure=(text:string):CallToolResult=>({isError:true,content:[{type:"text",text}]});
export const savedMediaTools=new Set(["get_image","get_audio","get_video","read_audio_part","read_video_part","get_3d","read_3d_part","list_outputs","open_split_video_review","read_split_review_part"]);
export const reviewPartInputs={...videoPartInputs, version:z.string().max(256).optional()};
export const imageOutput={filename:z.string(),mimeType:z.enum(["image/png","image/jpeg","image/webp"]),
  url:z.url(),delivery:z.enum(["inline","link"])};

// Credentials and the fixed origin are deployment configuration, never tool arguments.
export function mediaSender(raw:string, hostname:string, credentials:Headers):Send {
  const cfg=JSON.parse(raw), url=new URL(cfg.origin);
  const key=credentials.get("Modal-Key"),secret=credentials.get("Modal-Secret");
  if (cfg.hostname!==hostname || url.protocol!=="https:" || !url.hostname.endsWith(".modal.run") ||
      url.port || url.username || url.password || url.pathname!=="/" || url.search || url.hash ||
      !key || !secret)
    throw new Error("Invalid saved-media binding");
  return (path,init)=>{
    const target=new URL(path,url.origin);
    if (target.origin!==url.origin || !/^\/(?:view|api\/view|thumbnail|history\/[0-9a-f-]+|outputs\/[0-9a-f-]+|catalog\/(?:models|workflows|history|job-workflow))$/.test(target.pathname) ||
        !["GET","HEAD"].includes(init.method || "GET")) throw new Error("Invalid media operation");
    const headers=new Headers({"Modal-Key":key,"Modal-Secret":secret,"X-Modal-Execution-Mode":"split"});
    const supplied=new Headers(init.headers);
    for (const key of ["Range","If-Range","If-None-Match"])
      if (supplied.has(key)) headers.set(key,supplied.get(key)!);
    return fetch(new Request(target,{method:init.method || "GET",headers,signal:init.signal,redirect:"manual"}));
  };
}

// Keep original browser requests outside these formats on the ComfyUI route.
const savedExtensions=new Set(["png","jpg","jpeg","webp","gif","mp3","wav","flac","ogg","opus","m4a","mp4","mov","webm","mkv","glb","spz"]);
export function savedOutputRequest(request:Request):boolean {
  const url=new URL(request.url),q=url.searchParams;
  // Archived previews remain readable by the ComfyUI route, whose output root
  // includes .split-temp. The saved-media server deliberately rejects dot paths.
  if ((q.get("subfolder") || "").split("/")[0] === ".split-temp") return false;
  return ["GET","HEAD"].includes(request.method) && ["/view","/api/view"].includes(url.pathname) &&
    (q.get("type") || "output")==="output" && !q.has("preview") && !q.has("channel") &&
    savedExtensions.has((q.get("filename") || "").split(".").at(-1)!.toLowerCase());
}

async function image(send:Send,origin:string,args:Record<string,unknown>):Promise<CallToolResult> {
  const segment=(v:unknown):v is string=>typeof v==="string" && v.length>0 && v.length<=255 &&
    !v.startsWith(".") && !/[/\\:\x00-\x1f\x7f]/.test(v);
  const {filename,subfolder=""}=args;
  if (!segment(filename) || typeof subfolder!=="string" || subfolder.length>1024 ||
      (subfolder && !subfolder.split("/").every(segment))) return failure("Invalid output image name.");
  const ext=filename.split(".").at(-1)!.toLowerCase();
  const mime=({png:"image/png",jpg:"image/jpeg",jpeg:"image/jpeg",webp:"image/webp"} as Record<string,string>)[ext];
  if (!mime) return failure("Supported output images: PNG, JPEG and WebP.");
  const path="/view?"+new URLSearchParams({type:"output",filename,subfolder});
  const response=await send(path,{method:"GET",signal:AbortSignal.timeout(50_000)});
  if (response.status!==200) {await response.body?.cancel();return failure("Cannot read saved image (HTTP "+response.status+").");}
  const bytes=await readAtMost(response,8*1024*1024);
  const url=new URL(path,origin).href;
  // This URL requires browser Access login; an MCP host cannot materialize it as an attachment.
  const result:CallToolResult={structuredContent:{filename,mimeType:mime,url,delivery:bytes?"inline":"link"},
    content:[{type:"text",text:bytes ?
      filename+" — use the inline image viewer; no separate website login is needed. Give this link only if the viewer is unavailable or opening/saving is requested (website login required): "+url :
      "This image exceeds 8 MiB. Open or save it after signing in: "+url}]};
  if (!bytes) return result;
  if (!mediaHeaderValid(mime,bytes))
    return failure("Saved image content does not match its format.");
  result.content.unshift({type:"image",mimeType:mime,data:base64(bytes)});
  return result;
}

export async function callSavedMedia(send:Send,name:string,args:Record<string,unknown>,origin:string,delivery?:MediaDelivery):Promise<CallToolResult> {
  try {
    if(typeof args.prompt_id==="string")args={...args,prompt_id:args.prompt_id.toLowerCase()};
    if (name==="get_3d" || name==="read_3d_part") return await get3D(send,origin,args,name==="read_3d_part");
    if (name==="get_image") return await image(send,origin,args);
    if (name==="open_split_video_review" || name==="read_split_review_part") {
      const part=name==="read_split_review_part";
      if (part) {
        const {version,...values}=z.object(reviewPartInputs).parse(args);
        return await getMedia("video",send,origin,{...values,chunk_bytes:VIDEO_PART_BYTES},true,{version});
      }
      const selector=savedOutputFileSchema.optional().safeParse(args.file);
      if (!selector.success) return failure("Invalid saved video reference.");
      return await getMedia("video",send,origin,videoSchema.parse(args),false,{file:selector.data});
    }
    if (name==="list_outputs") {
      const values=z.object({prompt_id:z.uuid(),offset:z.number().int().min(0).default(0),
        limit:z.number().int().min(1).max(100).default(50)}).parse(args);
      const r=await send("/outputs/"+values.prompt_id+"?"+new URLSearchParams({offset:String(values.offset),limit:String(values.limit)}),
        {method:"GET",signal:AbortSignal.timeout(50_000)});
      const bytes=await readAtMost(r,1024*1024);
      if (!bytes) return failure("Output metadata exceeds the read limit.");
      const data=JSON.parse(new TextDecoder().decode(bytes));
      const result=delivery && r.ok ? await deliveryOutputs(delivery,send,data,false,origin) : data;
      return {isError:!r.ok,...(r.ok ? {} : {_meta:{"split/http_status":r.status}}),content:[{type:"text",text:JSON.stringify(result)}]};
    }
    if (name==="read_audio_part") return await getMedia("audio",send,origin,
      {...z.object(audioPartInputs).parse(args),chunk_bytes:AUDIO_PART_BYTES},true);
    if (name==="read_video_part") return await getMedia("video",send,origin,
      {...z.object(videoPartInputs).parse(args),chunk_bytes:VIDEO_PART_BYTES},true);
    return name==="get_audio" ? await getMedia("audio",send,origin,audioSchema.parse(args)) :
      await getMedia("video",send,origin,videoSchema.parse(args));
  } catch {
    return failure("Saved-media delivery is unavailable. Retry the read; no generation was submitted.");
  }
}
