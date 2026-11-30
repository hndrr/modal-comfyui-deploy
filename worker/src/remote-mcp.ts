import {receiptLink} from "./job-review.ts";
import {callSavedMedia, imageOutput, savedMediaTools, reviewPartInputs} from "./saved-media.ts";
import {callSavedCatalog, savedCatalogRequest} from "./saved-catalog.ts";
import {MediaDelivery, deliveryOutput, deliveryRefSchema} from "./media-delivery.ts";
import {callDeliveredMedia, deliveredTools, deliveryOutputs} from "./delivered-media.ts";
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { WebStandardStreamableHTTPServerTransport } from "@modelcontextprotocol/sdk/server/webStandardStreamableHttp.js";
import type { CallToolResult } from "@modelcontextprotocol/sdk/types.js";
import { z } from "zod";

import {libraryRequest} from "../../mcp/library.mjs";
import {adminTools} from "./admin-tools.ts";
import {filename, workflowInputs, production} from "./production-tools.ts";
import { readAtMost } from "./bounded-response.ts";
import { listModels, modelInputs } from "./model-inventory.ts";
import { uploadInputs, uploadMedia } from "./upload-media.ts";
import { PLAYER_MIME, PLAYER_URI, PREVIOUS_PLAYER_URIS, playerHtml } from "./video-player.ts";
import { IMAGE_VIEWER_URI, PREVIOUS_IMAGE_VIEWER_URIS, imageViewerFor } from "./image-viewer.ts";
import {THREE_VIEWER_URI, PREVIOUS_THREE_VIEWER_URIS, threeViewerHtml} from "./three-viewer.ts";
import {threeInputs, threeOutput, threePartInputs} from "./three-media.ts";
import { AUDIO_PLAYER_URI, PREVIOUS_AUDIO_PLAYER_URIS, audioPlayerFor } from "./audio-player.ts";
import { AUDIO_PART_BYTES, audioPartInputs, audioInputs, audioOutput, audioSchema, getMedia, VIDEO_PART_BYTES, videoPartInputs, videoInputs, videoOutput, videoSchema } from "./media.ts";

const graph = z.record(z.string(), z.unknown());
const relative = z.string().max(512).refine(s => !s.includes("\\") && !s.startsWith("/") &&
  !s.split("/").includes("..") && !/[\x00-\x1f]/.test(s));
const failure = (text:string): CallToolResult => ({isError:true,content:[{type:"text",text}]});
type Send = (path:string, options: RequestInit) => Promise<Response>;

async function rejected(response: Response): Promise<CallToolResult> {
  const fallback = "Request rejected with HTTP 409.";
  try {
    const bytes = await readAtMost(response, 8192);
    if (!bytes) return failure(fallback);
    const reason = JSON.parse(new TextDecoder().decode(bytes))?.error;
    if (typeof reason !== "string") return failure(fallback);
    const detail = reason.replace(/[\x00-\x1f\x7f]/g, " ").trim().slice(0, 300);
    return failure(detail ? fallback + " " + detail : fallback);
  } catch {
    return failure(fallback);
  }
}

// Only a tool invocation may call send(). No polling survives this invocation.
export async function callSplit(send:Send, name:string, args:Record<string,unknown>, browserOrigin?:string, blobHosts?:string, mediaSend?:Send, delivery?:MediaDelivery): Promise<CallToolResult> {
  // Leave room under Workers Free's subrequest limit for authentication and CPU readiness.
  if(delivery && name==="list_outputs" && (args.limit===undefined || typeof args.limit==="number" && args.limit>32))
    args={...args,limit:32};
  if(delivery && browserOrigin && deliveredTools.has(name) && (mediaSend || args.delivery_ref!==undefined || name.includes("3d")))
    return callDeliveredMedia(delivery,mediaSend || send,name,args,()=>callSplit(send,name,args,browserOrigin,blobHosts,mediaSend));
  if (name === "get_3d" || name === "read_3d_part") {
    if (!browserOrigin) return failure("Missing split browser origin.");
    return callSavedMedia(mediaSend || send,name,args,browserOrigin);
  }
  if (mediaSend && savedCatalogRequest(name,args)) {
    const result=await callSavedCatalog(mediaSend,name,args);
    if(result!==null)return result;
  }
  if (mediaSend && savedMediaTools.has(name))
    return callSavedMedia(mediaSend,name,args,browserOrigin || "https://split.invalid",delivery);
  const deadline = Date.now() + 12_000;
  try {
    for (;;) {
      const left = deadline - Date.now();
      if (left <= 0) break;
      let res:Response;
      try { res = await send("/split/startup",{signal:AbortSignal.timeout(left)}); }
      catch (e) { if (Date.now() >= deadline || (e as Error).name === "TimeoutError") break; throw e; }
      if (!res.ok) return failure("CPU readiness check failed ("+res.status+"). No tool was executed.");
      const state = await res.json<{ready:boolean;failed:boolean}>();
      if (state.failed) return failure("Split CPU initialization failed. No tool was executed.");
      if (state.ready) {
        if (name==="open_split_video_review" || name==="read_split_review_part")
          return callSavedMedia(send,name,args,browserOrigin!);
        if(delivery && browserOrigin && deliveredTools.has(name))
          return callDeliveredMedia(delivery,send,name,args,()=>callSavedMedia(send,name,args,browserOrigin));
        if (name === "get_image") {
          if (!browserOrigin) return failure("Missing split browser origin.");
          return callSavedMedia(send,name,args,browserOrigin);
        }
        if (name === "upload_media") return uploadMedia(send,args,fetch,blobHosts);
        if (name === "list_models") return await listModels(send,args);
        if (name === "cancel_job" || name === "get_job_progress") {
          const r = await send(name === "cancel_job" ? "/_remote_mcp/cancel" : "/_remote_mcp/progress",{method:"POST",headers:{"X-Split-Remote-Tool":"1"},
            body:JSON.stringify({prompt_id:args.prompt_id}),signal:AbortSignal.timeout(30_000)});
          if (r.status===409) return rejected(r);
          if (!r.ok && r.status!==404) return failure(name+" failed ("+r.status+"); check this prompt_id.");
          const progress=await r.json<Record<string,unknown>>();
          if(delivery && name==="get_job_progress" && r.ok && progress.status==="completed") {
            try {
              const offset=z.number().int().min(0).parse(args.outputs_offset ?? 0),source=mediaSend || send;
              const prompt_id=z.uuid().parse(args.prompt_id).toLowerCase();
              const outputs=mediaSend ? await mediaSend(`/outputs/${prompt_id}?offset=${offset}&limit=4`,{method:"GET",signal:AbortSignal.timeout(50_000)}) :
                await send("/_remote_mcp/operations",{method:"POST",headers:{"X-Split-Remote-Tool":"1","Content-Type":"application/json"},
                  body:JSON.stringify({name:"list_outputs",arguments:{prompt_id,offset,limit:4}}),signal:AbortSignal.timeout(50_000)});
              if(!outputs.ok) {await outputs.body?.cancel();throw new Error("Missing outputs");}
              const bytes=await readAtMost(outputs,1024*1024);
              if(!bytes) throw new Error("Oversized outputs");
              const page=await deliveryOutputs(delivery,source,JSON.parse(new TextDecoder().decode(bytes)),true,browserOrigin!,prompt_id);
              Object.assign(progress,{outputs:page.items,outputs_next_offset:page.next_offset});
            } catch {Object.assign(progress,{delivery_status:"unavailable",delivery_reason:"output_delivery_unavailable"});}
          }
          return {isError:!r.ok,...(delivery && name==="get_job_progress" && r.ok ? {structuredContent:progress} : {}),content:[{type:"text",text:JSON.stringify(progress)}]};
        }
        if (name === "get_workflow" && !libraryRequest(args)) return failure("Invalid workflow operation or library filename.");
        if (Object.hasOwn(production,name) || Object.hasOwn(adminTools,name)) {
          const r=await send("/_remote_mcp/operations",{method:"POST",headers:{"X-Split-Remote-Tool":"1","Content-Type":"application/json"},
            body:JSON.stringify({name,arguments:args}),signal:AbortSignal.timeout(55_000)});
          const bytes=await readAtMost(r,8*1024*1024);
          if(!bytes) return failure("Response too large; narrow the request.");
          let result=JSON.parse(new TextDecoder().decode(bytes));
          if(delivery && name==="list_outputs" && r.ok)
            result=await deliveryOutputs(delivery,send,result,false,browserOrigin!);
          return {isError:!r.ok || (Object.hasOwn(adminTools,name) && ["failed","unknown"].includes(result?.status)),content:[{type:"text",text:JSON.stringify(result)}]};
        }
        if (name === "get_video" || name === "get_audio" || name === "read_audio_part" || name === "read_video_part") {
          if (!browserOrigin) return failure("Missing split browser origin.");
          if (name === "read_audio_part") return await getMedia("audio", send, browserOrigin,
            {...z.object(audioPartInputs).parse(args), chunk_bytes:AUDIO_PART_BYTES}, true);
          if (name === "read_video_part") return await getMedia("video", send, browserOrigin,
            {...z.object(videoPartInputs).parse(args), chunk_bytes:VIDEO_PART_BYTES}, true);
          return name === "get_audio"
            ? await getMedia("audio", send, browserOrigin, audioSchema.parse(args))
            : await getMedia("video", send, browserOrigin, videoSchema.parse(args));
        }
        const submit = name === "enqueue_workflow";
        const r = await send(submit ? "/_remote_mcp/submit" : "/_remote_mcp/call",{
          method:"POST",signal:AbortSignal.timeout(50_000),
          headers: submit ? {"X-Split-Remote-Tool":"1","Idempotency-Key":"remote-mcp:"+args.request_id} : {"X-Split-Remote-Tool":"1"},
          body:JSON.stringify(submit ? {prompt:args.workflow,client_id:"remote-mcp",gpu:args.gpu} : {name,arguments:args}),
        });
        if (r.status === 409) return await rejected(r);
        if (!r.ok) return failure("Split tool returned HTTP "+r.status+
          (submit ? ". If retrying this submission, reuse the same request_id and workflow." : "."));
        if (submit) {
          if (r.status===202) {
            const pending=await r.json<{status:string;approval_path:string;expires_at:number;gpu?:string;gpu_reason?:string}>();
            return {content:[{type:"text",text:JSON.stringify({status:"approval_required",request_id:args.request_id,
              approval_url:receiptLink(pending,browserOrigin),expires_at:pending.expires_at,gpu:pending.gpu,gpu_reason:pending.gpu_reason,
              instructions:"Give this link to the owner. Do not open or approve it on their behalf. No job has started."})}]};
          }
          const job = await r.json<{prompt_id:string;number:number;gpu?:string;gpu_reason?:string}>();
          if (!job.prompt_id) throw new Error("Missing receipt");
          return {content:[{type:"text",text:JSON.stringify({request_id:args.request_id,prompt_id:job.prompt_id,number:job.number,gpu:job.gpu,gpu_reason:job.gpu_reason})}]};
        }
        return await r.json<CallToolResult>();
      }
      if ((name==="get_audio" || name==="get_video") && args.byte_offset===undefined && args.chunk_bytes===undefined) break;
      await new Promise(resolve=>setTimeout(resolve,Math.min(1500,Math.max(0,deadline-Date.now()))));
    }
    if ((name==="get_audio" || name==="get_video") && args.byte_offset===undefined && args.chunk_bytes===undefined) {
      const {prompt_id,index=0}=audioSchema.parse(args);
      return {structuredContent:{delivery:"starting",prompt_id,index},content:[{type:"text",
        text:"The media player is waiting for split to start. No generation was submitted. Clients without a player can retry " + name + "."}]};
    }
    const waiting=failure("Split CPU is starting. Retry after 2 seconds; keep the same request_id. No tool was executed.");
    return name==="read_audio_part" || name==="read_video_part" || name==="read_split_review_part" ? {...waiting,_meta:{"split/starting":true}} : waiting;
  } catch {
    return failure(name==="enqueue_workflow" ?
      "No receipt available. Retry only with the SAME request_id and unchanged workflow." : "Split CPU request failed; retry the read.");
  }
}

export async function remoteMcp(request:Request,send:Send, browserOrigin:string, blobHosts?:string, mediaSend?:Send, delivery?:MediaDelivery) {
  const u = new URL(request.url);
  if (request.headers.has("Origin") && request.headers.get("Origin") !== u.origin)
    return new Response("Invalid origin",{status:403});
  // Stateless HTTP: no idle SSE or client pings are forwarded to Modal.
  if (request.method !== "POST") return new Response(null,{status:405,headers:{Allow:"POST"}});
  const server = new McpServer({name:"comfyui-split",version:"1.0.0"});
  const call=(name:string,args:Record<string,unknown>,origin?:string,hosts?:string)=>
    callSplit(send,name,args,origin || browserOrigin,hosts,mediaSend,delivery);
  const read = {readOnlyHint:true,destructiveHint:false,openWorldHint:false};
  const deliveryRead=delivery ? {...read,readOnlyHint:false,idempotentHint:true,openWorldHint:true} : read;
  const deliveryNote=delivery?.sharing ? " Returns an expiring share link to a separate metadata-cleaned copy. Anyone with the link can view it without a website login for up to 24 hours. Private MCP reads use the original copy. Forward delivery_ref on subsequent parts." : delivery ? " Prepares a private external delivery copy on demand. Forward delivery_ref unchanged when reading subsequent parts, or delivery_route: original when returned by a fallback. Never omit the returned route/reference on continuation; restart at byte_offset 0 if lost." : "";
  // Even when the integration goes away, reject a pinned copy instead of reading original bytes.
  const deliveryInput: z.ZodRawShape=delivery ? {delivery_ref:deliveryRefSchema.optional(),delivery_route:deliveryOutput.delivery_route}
    : {delivery_ref:z.never().optional()};
  const deliveryFields: z.ZodRawShape=delivery ? deliveryOutput : {};
  server.registerTool("calculate",{description:"Calculate dimensions, seeds or a batch of numeric expressions.",annotations:read,
    inputSchema:{spec:z.union([z.string().max(4096),z.array(z.string().max(1024)).max(64)]),variables:z.record(z.string(),z.number()).optional(),seed:z.number().int().optional()}},a=>call("calculate",a));
  server.registerTool("search_custom_nodes",{description:"Find a node pack in the public Comfy Registry or read its release details. Does not install it.",annotations:{...read,openWorldHint:true},
    inputSchema:{action:z.enum(["search","details"]),query:z.string().max(150).optional(),id:z.string().regex(/^[a-z0-9][a-z0-9_-]{0,99}$/).optional(),limit:z.number().int().min(1).max(50).optional(),page:z.number().int().positive().optional()}},a=>call("search_custom_nodes",a));
  server.registerTool("get_workflow",{description:"List/get/analyze/query/strip/slice saved library workflows without generating. List and get(format:ui) read storage only. Default get returns API JSON; converting a UI graph starts ComfyUI for current node definitions. Analyze/query/strip/slice use ComfyUI.",annotations:read,inputSchema:workflowInputs},a=>call("get_workflow",a));
  server.registerTool("save_workflow",{description:"Save a NEW named workflow in the ComfyUI library. Existing names are never overwritten. Converts API graphs for the editor when possible.",annotations:{readOnlyHint:false,destructiveHint:false,openWorldHint:false},
    inputSchema:{filename,workflow:graph}},a=>call("save_workflow",{...a,action:"save"}));
  server.registerTool("visualize_workflow",{description:"Use render to turn workflow JSON into Mermaid; mermaid parses flowchart text back to JSON. Also converts workflow DSL. Does not generate.",annotations:read,inputSchema:{action:z.enum(["render","render_hierarchical","mermaid","to_dsl","from_dsl"]),workflow:graph.optional(),mermaid:z.string().optional(),dsl:z.string().optional(),show_values:z.boolean().optional(),direction:z.enum(["LR","TB"]).optional(),view:z.enum(["overview","detail","list","summary"]).optional(),section:z.string().optional()}},a=>call("visualize_workflow",a));
  for(const [name,tool] of Object.entries({...production,...adminTools})) {
    server.registerTool(name,{description:tool.description+(delivery && name==="list_outputs" ? " Adds existing delivery copies only, without transferring files. Pages are capped at 32 outputs; follow next_offset." : ""),annotations:{readOnlyHint:!tool.write,destructiveHint:tool.write && name!=="reuse_output",openWorldHint:name==="add_model" || name==="change_node" || !!delivery && name==="list_outputs"},
      inputSchema:tool.inputs},(a:Record<string,unknown>)=>call(name,a));
  }
  server.registerTool("upload_media",{description:"Save an attached image, audio file or video (up to 256 MiB) to split inputs. Returns the loader filename. CLI clients use resumable parts; never pass local paths.",
    annotations:{readOnlyHint:false,destructiveHint:false,idempotentHint:true,openWorldHint:true},
    _meta:{"openai/fileParams":["file"]},inputSchema:uploadInputs},a=>call("upload_media",a,undefined,blobHosts));
  server.registerTool("list_models",{description:"List saved model categories or files with sizes and modification times, without starting ComfyUI. Storage files are not guaranteed to be recognized by ComfyUI. Use source:runtime to check its actual registered models. Supports paging and substring search.",annotations:read,inputSchema:modelInputs}, a=>call("list_models",a));
  server.registerTool("get_job_progress",{description:"Inspect one split prompt_id: status, observed phase (queued, dispatching, waiting_for_gpu, initializing, executing, saving, finished or unknown), selected CPU/GPU and reason, current node and reported units (value/max), wall and execution time, and failure details. Does not start a job or subscribe."+(delivery ? " When completed, prepares at most four outputs. Follow outputs_next_offset with outputs_offset in the same request; retry pending delivery without resubmitting the job." : ""),annotations:deliveryRead,
    inputSchema:{prompt_id:z.uuid(),...(delivery ? {outputs_offset:z.number().int().nonnegative().optional()} : {})}}, a=>call("get_job_progress",a));
  server.registerTool("cancel_job",{description:"Cancel exactly one queued or running split prompt_id. cancel_requested means interruption is pending; check queue status. Finished outputs are retained.",
    annotations:{readOnlyHint:false,destructiveHint:true,idempotentHint:true,openWorldHint:false},
    inputSchema:{prompt_id:z.uuid()}},a=>call("cancel_job",a));
  server.registerTool("create_workflow",{description:"Inspect installed nodes, create, edit or validate an API workflow. Does not generate.",
    annotations:read,inputSchema:{action:z.enum(["node_info","create","modify","validate"]),node_type:z.string().optional(),
      template:z.string().optional(),params:graph.optional(),workflow:graph.optional(),operations:z.array(graph).optional(),
      health:z.boolean().optional(),verbose:z.boolean().optional(),refresh:z.boolean().optional(),raw:z.boolean().optional()}}, a=>call("create_workflow",a));
  server.registerTool("enqueue_workflow",{description:"Generate once. Choose a unique request_id for each new render; preserve it, the CPU/GPU choice and the identical graph across retries, disconnects and agents. Local generation returns prompt_id immediately. External providers return an owner review URL; only the owner may approve sending the displayed data and incurring charges.",
    annotations:{readOnlyHint:false,destructiveHint:false,idempotentHint:true,openWorldHint:true},
    inputSchema:{request_id:z.string().regex(/^[a-zA-Z0-9_-]{1,96}$/),workflow:graph,
      gpu:z.enum(["auto","auto-speed","CPU","L4","L40S","RTX-PRO-6000"]).optional().describe("CPU-supported API/media-I/O-only workflows use CPU ahead of auto (default, cost priority) or a manual GPU choice. With auto-speed and no external-provider approval wait, API/media-I/O-only workflows reuse an already-running GPU even if CPU-supported; otherwise they use CPU if supported, or L4 for recognized API/media-I/O-only workflows. Approval-waiting jobs pin this graph-based CPU/L4 choice without checking warm GPUs. Local inference uses RTX-PRO-6000 for auto-speed. Other workflows retain the existing GPU selection; L4/L40S/RTX-PRO-6000 sets a manual GPU choice. Use CPU only when the user explicitly asks to try CPU: it bypasses CPU eligibility, never MCP node restrictions or external-provider approval. CPU failures are not retried on GPU and do not register nodes as CPU-supported. Preserve the same choice on retries.")}},a=>call("enqueue_workflow",a,browserOrigin));
  server.registerTool("queue",{description:"List jobs or check prompt_id status.",annotations:read,
    inputSchema:{action:z.enum(["list","status"]),prompt_id:z.string().optional()}},a=>call("queue",a));
  server.registerTool("get_history",{description:"Read saved job history, output filenames, errors and timing without starting ComfyUI. diagnose prefers a failed job in the recent history window. Saved records are not live progress; use get_job_progress for that.",annotations:read,
    inputSchema:{action:z.enum(["list","diagnose"]),prompt_id:z.string().optional(),limit:z.number().int().min(1).max(100).optional()}},
    a=>call("get_history",a));
  for(const [i,uri] of [IMAGE_VIEWER_URI,...PREVIOUS_IMAGE_VIEWER_URIS].entries())
  server.registerResource("image-viewer-"+i,uri,{mimeType:PLAYER_MIME},async()=>({
    contents:[{uri,mimeType:PLAYER_MIME,text:imageViewerFor(delivery?.viewerLinkBase)}],
  }));
  server.registerTool("get_image",{title:"View a generated image",
    description:"View a saved PNG, JPEG or WebP using its history filename. Images up to 8 MiB display in chat using MCP authentication, without a separate website login. Prefer the inline viewer. Include the website link only if the viewer is unavailable, the image exceeds the limit, or the user asks to open or save it. Do not claim the image is displayed from tool success alone. Does not generate."+deliveryNote,annotations:deliveryRead,
    _meta:{ui:{resourceUri:IMAGE_VIEWER_URI},"openai/outputTemplate":IMAGE_VIEWER_URI},
    inputSchema:{filename:relative,subfolder:relative.optional()},outputSchema:{...imageOutput,...deliveryFields}},a=>call("get_image",a));
  for(const [i,uri] of [THREE_VIEWER_URI,...PREVIOUS_THREE_VIEWER_URIS].entries())
  server.registerResource("3d-viewer-"+i,uri,{mimeType:PLAYER_MIME},async()=>({
    contents:[{uri,mimeType:PLAYER_MIME,text:threeViewerHtml(browserOrigin,undefined,delivery?.viewerLinkBase),_meta:{
      ui:{csp:{connectDomains:["blob:","data:"],resourceDomains:["blob:","data:"]}},
      "openai/widgetCSP":{connect_domains:["blob:","data:"],resource_domains:["blob:","data:"]},
    }}],
  }));
  server.registerTool("get_3d",{title:"View a saved 3D model",
    description:"View a saved GLB mesh or SPZ Gaussian splat by filename and optional subfolder from list_outputs. Models up to 128 MiB load through MCP authentication. Prefer the inline viewer; if the host blocks 3D rendering or opening/saving is requested, give the returned website link. Files over 128 MiB cannot be previewed in chat or browser; direct the user to sign in and save the original file from the browser page. Does not generate. Tool success alone does not confirm that the model is displayed."+deliveryNote,
    annotations:deliveryRead,inputSchema:threeInputs,outputSchema:{...threeOutput,...deliveryFields},
    _meta:{ui:{resourceUri:THREE_VIEWER_URI},"openai/outputTemplate":THREE_VIEWER_URI,"openai/widgetAccessible":true}},
    a=>call("get_3d",a,browserOrigin));
  server.registerTool("read_3d_part",{description:"Read the next bounded private chunk for the 3D viewer.",
    annotations:read,inputSchema:{...threePartInputs,...deliveryInput},outputSchema:{...threeOutput,...deliveryFields,...(delivery?.sharing ? {url:threeOutput.url.optional()} : {})},
    _meta:{ui:{visibility:["app"]},"openai/visibility":"private","openai/widgetAccessible":true}},
    a=>call("read_3d_part",a,browserOrigin));
  const reviewUri="ui://split/video-redline-v9.html";
  const shareOrigins=delivery ? [delivery.origin] : [];
  const reviewResources=[browserOrigin,"blob:","data:"];
  for (const uri of [reviewUri,"ui://split/video-redline-v8.html","ui://split/video-redline-v7.html","ui://split/video-redline-v6.html","ui://split/video-redline-v5.html","ui://split/video-redline-v4.html","ui://split/video-redline-v3.html","ui://split/video-redline-v2.html","ui://split/video-redline-v1.html"]) {
    server.registerResource(uri.split("/").at(-1)!,uri,{mimeType:PLAYER_MIME},async()=>({
      contents:[{uri,mimeType:PLAYER_MIME,text:playerHtml(browserOrigin,delivery?.viewerLinkBase,true),_meta:{
        ui:{csp:{connectDomains:shareOrigins,resourceDomains:reviewResources}},
        "openai/widgetCSP":{connect_domains:shareOrigins,resource_domains:reviewResources},
      }}],
    }));
  }
  const index=z.number().int().nonnegative();
  const reviewInput={prompt_id:z.uuid(),index:index.optional(),output_index:index.optional()};
  const appOnly={ui:{visibility:["app" as const]},"openai/visibility":"private","openai/widgetAccessible":true};
  server.registerTool("open_split_video_review",{title:"Annotate a video",
    description:"Annotate a saved Split video and send selected edit instructions to chat. Use the video index from get_video (default 0), or the global output_index from list_outputs. Works using Split alone.",
    annotations:read,inputSchema:reviewInput,
    _meta:{ui:{resourceUri:reviewUri},"openai/outputTemplate":reviewUri,"openai/widgetAccessible":true}},async ({prompt_id,index,output_index})=>{
      if (index!==undefined && output_index!==undefined) return failure("Specify index or output_index, not both.");
      let file;
      if (output_index!==undefined) {
        const page=await callSplit(send,"list_outputs",{prompt_id,offset:output_index,limit:1},browserOrigin,undefined,mediaSend);
        if (page.isError) return page;
        const item=page.content[0];
        const row=item?.type==="text" && JSON.parse(item.text).items?.[0];
        if (row?.index!==output_index || row.kind!=="video") return failure("No video at that list_outputs index.");
        file=row;
      }
      const result=await callSplit(send,"open_split_video_review",{prompt_id,index,file},browserOrigin,undefined,mediaSend);
      const info=result.structuredContent;
      if (result.isError || !info) return result;
      return {content:[{type:"text",text:"Video review: "+info.filename}],structuredContent:{...info,
        ...(info.url && info.etag ? {review_open_id:crypto.randomUUID()} : {}),...(output_index!==undefined?{output_index}:{})},
        _meta:{"split/review":{sharing:!!delivery,version:info.etag}}};
    });
  server.registerTool("read_split_review_part",{description:"Read a private original-video chunk for the redline editor.",
    annotations:read,inputSchema:reviewPartInputs,_meta:appOnly},a=>callSplit(send,"read_split_review_part",a,browserOrigin,undefined,mediaSend));
  if (delivery) {
    server.registerTool("open_split_review_share",{description:"Connect this video's annotations to the optional private admin draft.",
      annotations:{readOnlyHint:false,destructiveHint:false,openWorldHint:true},inputSchema:{prompt_id:z.uuid(),index,version:z.string().max(256).optional()},_meta:appOnly},async ({prompt_id,index,version})=>{
        prompt_id=prompt_id.toLowerCase();
        const original=await callSplit(send,"open_split_video_review",{prompt_id,index},browserOrigin,undefined,mediaSend);
        if (original.isError || !original.structuredContent?.url) return failure("This video is no longer available from Split.");
        const etag=original.structuredContent.etag;
        if (version!==undefined && version!==etag) return failure("This video changed. Reopen its review before sharing.");
        const params=new URL(String(original.structuredContent.url)).searchParams;
        const path=[params.get("subfolder"),params.get("filename")].filter(Boolean).join("/");
        try {
          const source=await delivery.openReview(prompt_id,{output_path:path});
          if (source.version!==etag) return failure("This video changed. Reopen its review before sharing.");
          return {content:[],_meta:{"pmd/review":source}};
        } catch {return failure("Admin draft sharing is unavailable. You can keep editing and send your notes to chat.");}
      });
  }
  const videoCsp={ui:{csp:{connectDomains:[],resourceDomains:[browserOrigin,"blob:"]}},
    "openai/widgetCSP":{connect_domains:[],resource_domains:[browserOrigin,"blob:"]}};
  for (const [i,uri] of [PLAYER_URI,...PREVIOUS_PLAYER_URIS].entries())
    server.registerResource(i===0?"video-player":"previous-video-player-"+i,uri,{mimeType:PLAYER_MIME},async()=>({
      contents:[{uri,mimeType:PLAYER_MIME,text:playerHtml(browserOrigin,delivery?.viewerLinkBase),_meta:videoCsp}],
    }));
  server.registerTool("get_video",{title:"Show the video player",
    description:"Show the inline player for a saved MP4. Call with only prompt_id and optional index for playback, without binary chunks. Up to 128 MiB, the player uses private MCP reads without a separate website login. Larger or range-unsupported files use the authenticated website stream. Prefer the player; opening the link is only a fallback. Do not claim playback is visible based only on tool success. For CLI binary download explicitly set byte_offset:0 and follow next_offset. Does not generate."+deliveryNote,
    _meta:{ui:{resourceUri:PLAYER_URI}, "openai/outputTemplate":PLAYER_URI,"openai/widgetAccessible":true},
    annotations:deliveryRead,inputSchema:{...videoInputs,...deliveryInput},outputSchema:{...videoOutput,...deliveryFields}}, a=>call("get_video",a,browserOrigin));
  server.registerTool("read_video_part",{description:"Read the next verified chunk for the video player.",
    _meta:{ui:{visibility:["app"]},"openai/visibility":"private","openai/widgetAccessible":true},
    annotations:read,inputSchema:{...videoPartInputs,...deliveryInput},outputSchema:{...videoOutput,...deliveryFields}}, a=>call("read_video_part",a,browserOrigin));
  server.registerTool("get_audio",{title:"Retrieve generated audio",
    description:"Play saved audio in chat using private MCP reads, without a separate website login. Call with only prompt_id and optional index. Prefer the inline player; include the website link only if playback is unavailable or the user asks to open or save the file. Playback limits: 64 MiB source, 10 minutes, 128 MiB decoded audio; files over 4 MiB need the player's load button. For a binary download in a non-UI client, explicitly set byte_offset:0 and follow next_offset. Does not generate."+deliveryNote,
    _meta:{ui:{resourceUri:AUDIO_PLAYER_URI}, "openai/outputTemplate":AUDIO_PLAYER_URI,"openai/widgetAccessible":true},
    annotations:deliveryRead,inputSchema:{...audioInputs,...deliveryInput},outputSchema:{...audioOutput,...deliveryFields}}, a=>call("get_audio",a,browserOrigin));
  // Clients with cached descriptors can still read the current player at their old URI.
  for (const [index,uri] of [AUDIO_PLAYER_URI,...PREVIOUS_AUDIO_PLAYER_URIS].entries())
    server.registerResource(index===0?"audio-player":"previous-audio-player-"+index,uri,{mimeType:PLAYER_MIME},async()=>({
      contents:[{uri,mimeType:PLAYER_MIME,text:audioPlayerFor(delivery?.viewerLinkBase)}],
    }));
  server.registerTool("read_audio_part",{description:"Read the next verified chunk for the audio player.",
    _meta:{ui:{visibility:["app"]},"openai/visibility":"private","openai/widgetAccessible":true},
    annotations:read,inputSchema:{...audioPartInputs,...deliveryInput},outputSchema:{...audioOutput,...deliveryFields}}, a=>call("read_audio_part",a,browserOrigin));
  const transport = new WebStandardStreamableHTTPServerTransport({sessionIdGenerator:undefined,enableJsonResponse:true});
  await server.connect(transport);
  try { return await transport.handleRequest(request); } finally { await server.close(); }
}
