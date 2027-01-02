import {dashboardHtml} from "./dashboard.ts";
import {receiptLink} from "./job-review.ts";
import {callSavedMedia, imageOutput, savedMediaTools, reviewPartInputs} from "./saved-media.ts";
import {callSavedCatalog, savedCatalogRequest} from "./saved-catalog.ts";
import {MediaDelivery, deliveryOutput, deliveryRefSchema} from "./media-delivery.ts";
import {callDeliveredMedia, deliveredTools, deliveryOutputs} from "./delivered-media.ts";
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { WebStandardStreamableHTTPServerTransport } from "@modelcontextprotocol/sdk/server/webStandardStreamableHttp.js";
import type { CallToolResult } from "@modelcontextprotocol/sdk/types.js";
import { z } from "zod";
import {H3_AUDIO, H3_GPUS, H3_MAX_REFS, H3_MODES, H3_OUTPUT_FORMATS, H3_PRESETS, H3_QUANT_DIT, H3_QUANT_TEXT, H3_QUANT_VAE_VIDEO_DEC, H3_SAMPLERS, UPSCALE_MODELS} from "./h3-options.ts";

import {libraryRequest} from "../../mcp/library.mjs";
import {adminTools} from "./admin-tools.ts";
import {filename, workflowInputs, production} from "./production-tools.ts";
import { readAtMost } from "./bounded-response.ts";
import { listModels, modelInputs } from "./model-inventory.ts";
import { uploadInputs, uploadMedia } from "./upload-media.ts";
import { PLAYER_MIME, PLAYER_URI, PREVIOUS_PLAYER_URIS } from "./video-player.ts";
import { IMAGE_VIEWER_URI, PREVIOUS_IMAGE_VIEWER_URIS } from "./image-viewer.ts";
import {THREE_VIEWER_URI, PREVIOUS_THREE_VIEWER_URIS} from "./three-viewer.ts";
import {threeInputs, threeOutput, threePartInputs} from "./three-media.ts";
import { AUDIO_PLAYER_URI, PREVIOUS_AUDIO_PLAYER_URIS } from "./audio-player.ts";
import { audioPartInputs, audioInputs, audioOutput, audioSchema, base64, getMedia, outputsOfKind, videoPartInputs, videoInputs, videoOutput, videoSchema } from "./media.ts";

const dedicatedRoutes = new Map([
  ["generate_h3","/_remote_mcp/h3"], ["generate_magi2","/_remote_mcp/magi2"], ["generate_music","/_remote_mcp/music"],
  ["separate_stems","/_remote_mcp/stems"],
  ["transcribe_speech","/_remote_mcp/transcription"], ["create_speaker","/_remote_mcp/speaker"],
  ["synthesize_speech","/_remote_mcp/speech"], ["convert_voice","/_remote_mcp/voice_conversion"],
  ["generate_ideogram","/_remote_mcp/ideogram"], ["generate_sdcpp","/_remote_mcp/sdcpp"], ["upscale_video","/_remote_mcp/upscale_video"],
]);
const graph = z.record(z.string(), z.unknown());
const viewerTools = new Set(["open_split_dashboard","get_image","get_audio","get_video","get_3d","open_split_video_review"]);
const relative = z.string().max(512).refine(s => !s.includes("\\") && !s.startsWith("/") &&
  !s.split("/").includes("..") && !/[\x00-\x1f]/.test(s));
const failure = (text:string): CallToolResult => ({isError:true,content:[{type:"text",text}]});
type Send = (path:string, options: RequestInit) => Promise<Response>;

async function rejected(response: Response, tool: string): Promise<CallToolResult> {
  const fallback = "Request rejected with HTTP 409.";
  try {
    const bytes = await readAtMost(response, 8192);
    if (!bytes) return failure(fallback);
    const reason = JSON.parse(new TextDecoder().decode(bytes))?.error;
    if (typeof reason !== "string") return failure(fallback);
    const detail = reason.replace(/[\x00-\x1f\x7f]/g, " ").trim();
    // MAGI-2 lists the largest references before the remedy. Keep the whole reason within the 8 KiB response limit.
    const message = tool === "generate_magi2" ? detail : detail.slice(0, 300);
    return failure(message ? fallback + " " + message : fallback);
  } catch {
    return failure(fallback);
  }
}

const speechTextBytes = 1000;
const speechTextLimit = `Maximum ${speechTextBytes} UTF-8 bytes (about 333 Japanese characters). Count the larger of the original and NFKC sizes per code point, plus 3 bytes per U+0300–U+036F combining mark.`;

// JSON Schema maxLength counts characters. Mirror voice.speech_text_fits for REST and MCP.
function speechTextFits(text:string) {
  const encoder=new TextEncoder();
  let size=0;
  for(const char of text) {
    size+=Math.max(encoder.encode(char).length,encoder.encode(char.normalize("NFKC")).length);
    if(char>="\u0300" && char<="\u036f")size+=3;
    if(size>speechTextBytes)return false;
  }
  return true;
}

// Only a tool invocation may call send(). No polling survives this invocation.
export async function callSplit(send:Send, name:string, args:Record<string,unknown>, browserOrigin?:string, blobHosts?:string, mediaSend?:Send, delivery?:MediaDelivery|null): Promise<CallToolResult> {
  if(name==="synthesize_speech" && typeof args.text==="string" && !speechTextFits(args.text))
    return failure(`Request rejected with HTTP 409. ${speechTextLimit}`);
  // Leave room under Workers Free's subrequest limit for authentication and CPU readiness.
  if(delivery && name==="list_outputs" && (args.limit===undefined || typeof args.limit==="number" && args.limit>32))
    args={...args,limit:32};
  // undefined is a standalone Split installation. null is a broken Media configuration.
  if(delivery!==undefined && deliveredTools.has(name)) {
    if(args.delivery_route!==undefined) {
      if(args.delivery_route!=="original" || args.delivery_ref!==undefined) return failure("invalid_delivery_reference");
      const result=await callSplit(send,name,args,browserOrigin,blobHosts,mediaSend);
      if(result.structuredContent) result.structuredContent.delivery_route="original";
      return result;
    }
    if(!delivery) return failure("Media delivery: invalid_delivery_configuration. Check the Worker configuration and retry this read.");
    if(mediaSend || args.delivery_ref!==undefined || name.startsWith("read_") || name==="get_3d")
      return callDeliveredMedia(delivery,mediaSend || send,name,args);
  }
  if (name === "read_split_thumbnails") {
    // Small previews come from the saved-media app only. Missing ones fall back to a type badge.
    if (!mediaSend) return failure("Thumbnails need the saved-media endpoint.");
    const {files}=z.object({files:z.array(z.object({filename:relative,subfolder:relative.optional()})).max(24)}).parse(args);
    const items=await Promise.all(files.map(async ({filename,subfolder=""})=>{
      try {
        const r=await mediaSend("/thumbnail?"+new URLSearchParams({filename,subfolder}),{method:"GET",signal:AbortSignal.timeout(20_000)});
        if (!r.ok) {await r.body?.cancel();return {filename,subfolder};}
        const bytes=await readAtMost(r,512*1024);
        return bytes?.length ? {filename,subfolder,mimeType:"image/webp",data:base64(bytes)} : {filename,subfolder};
      } catch {return {filename,subfolder};}
    }));
    return {structuredContent:{items},content:[{type:"text",text:items.filter(i=>"data" in i).length+"/"+items.length+" thumbnails"}]};
  }
  if (name === "get_3d" || name === "read_3d_part") {
    if (!browserOrigin) return failure("Missing split browser origin.");
    return callSavedMedia(mediaSend || send,name,args,browserOrigin);
  }
  const startedAt = Date.now();
  if (mediaSend && savedCatalogRequest(name,args)) {
    const result=await callSavedCatalog(mediaSend,name,args);
    if(result!==null)return result;
  }
  if (mediaSend && savedMediaTools.has(name))
    return callSavedMedia(mediaSend,name,args,browserOrigin || "https://split.invalid",delivery ?? undefined);
  if (name === "get_workflow" && !libraryRequest(args)) return failure("Invalid workflow operation or library filename.");
  // The gateway can be ready a minute before ComfyUI. Only probe the lazy runtime
  // after saved reads have had a chance to return without starting it.
  const workflow = args.workflow as z.infer<typeof graph> | undefined;
  const needsComfy = name === "enqueue_workflow" || name === "list_nodes" || name === "list_models" ||
    name === "get_workflow" || name === "save_workflow" ||
    name === "read_split_node_choices" || name === "convert_split_workflow" ||
    (name === "visualize_workflow" && (args.action === "render_hierarchical" || args.action === "mermaid" ||
      args.action === "from_dsl" || (args.action === "render" && Array.isArray(workflow?.nodes) && Array.isArray(workflow.links)))) ||
    (name === "create_workflow" && (args.action === "node_info" || args.action === "validate"));
  const startup = needsComfy ? "/split/startup?comfy=1" : "/split/startup";
  const deadline = startedAt + (needsComfy ? 40_000 : 12_000);
  try {
    for (;;) {
      const left = deadline - Date.now();
      if (left <= 0) break;
      const signal = AbortSignal.timeout(left);
      let state:{ready:boolean;failed:boolean};
      try {
        const res = await send(startup,{signal});
        if (!res.ok) return failure("CPU readiness check failed ("+res.status+"). No tool was executed.");
        state = await res.json();
      } catch (e) {
        if (signal.aborted || Date.now() >= deadline || (e as Error).name === "TimeoutError") break;
        throw e;
      }
      if (state.failed) return failure((needsComfy ? "Split CPU or ComfyUI" : "Split CPU")+" initialization failed. No tool was executed.");
      if (state.ready) {
        const now = Date.now();
        if (now >= deadline) break;
        // Leave time for the response within the MCP client's 60-second timeout.
        const operationMs = needsComfy ? startedAt + 55_000 - now : 55_000;
        if (name==="open_split_video_review" || name==="read_split_review_part")
          return callSavedMedia(send,name,args,browserOrigin!);
        if(delivery && deliveredTools.has(name)) return callDeliveredMedia(delivery,send,name,args);
        if (name === "get_image") {
          if (!browserOrigin) return failure("Missing split browser origin.");
          return callSavedMedia(send,name,args,browserOrigin);
        }
        if (name === "upload_media") return uploadMedia(send,args,fetch,blobHosts);
        if (name === "list_models") return await listModels(send,args,operationMs);
        if (name === "cancel_job" || name === "get_job_progress") {
          const r = await send(name === "cancel_job" ? "/_remote_mcp/cancel" : "/_remote_mcp/progress",{method:"POST",headers:{"X-Split-Remote-Tool":"1"},
            body:JSON.stringify({prompt_id:args.prompt_id}),signal:AbortSignal.timeout(30_000)});
          if (r.status===409) return rejected(r, name);
          if (!r.ok && r.status!==404) return failure(name+" failed ("+r.status+"); check this prompt_id.");
          const progress=await r.json<Record<string,unknown>>();
          if(delivery && name==="get_job_progress" && r.ok && progress.status==="completed" && !progress.transcript && !progress.transcript_expired && !progress.speaker_file) {
            try {
              const offset=z.number().int().min(0).parse(args.outputs_offset ?? 0),source=mediaSend || send;
              const prompt_id=z.uuid().parse(args.prompt_id).toLowerCase();
              const outputs=mediaSend ? await mediaSend(`/outputs/${prompt_id}?offset=${offset}&limit=4`,{method:"GET",signal:AbortSignal.timeout(50_000)}) :
                await send("/_remote_mcp/operations",{method:"POST",headers:{"X-Split-Remote-Tool":"1","Content-Type":"application/json"},
                  body:JSON.stringify({name:"list_outputs",arguments:{prompt_id,offset,limit:4}}),signal:AbortSignal.timeout(50_000)});
              if(!outputs.ok) {await outputs.body?.cancel();throw new Error("Missing outputs");}
              const bytes=await readAtMost(outputs,1024*1024);
              if(!bytes) throw new Error("Oversized outputs");
              const page=await deliveryOutputs(delivery,source,JSON.parse(new TextDecoder().decode(bytes)),true,prompt_id);
              Object.assign(progress,{outputs:page.items,outputs_next_offset:page.next_offset});
            } catch {Object.assign(progress,{delivery_status:"unavailable",delivery_reason:"output_delivery_unavailable"});}
          }
          return {isError:!r.ok,...(delivery && name==="get_job_progress" && r.ok ? {structuredContent:progress} : {}),
            ...(r.ok ? {} : {_meta:{"split/http_status":r.status}}),content:[{type:"text",text:JSON.stringify(progress)}]};
        }
        if (name === "read_split_dashboard_jobs" || Object.hasOwn(production,name) || Object.hasOwn(adminTools,name)) {
          const r=await send("/_remote_mcp/operations",{method:"POST",headers:{"X-Split-Remote-Tool":"1","Content-Type":"application/json"},
            body:JSON.stringify({name,arguments:args}),signal:AbortSignal.timeout(operationMs)});
          const bytes=await readAtMost(r,8*1024*1024);
          if(!bytes) return failure("Response too large; narrow the request.");
          let result=JSON.parse(new TextDecoder().decode(bytes));
          if(delivery && name==="list_outputs" && r.ok)
            result=await deliveryOutputs(delivery,send,result,false);
          return {isError:!r.ok || (Object.hasOwn(adminTools,name) && ["failed","unknown"].includes(result?.status)),
            ...(r.ok ? {} : {_meta:{"split/http_status":r.status}}),content:[{type:"text",text:JSON.stringify(result)}]};
        }
        if (name === "get_video" || name === "get_audio" || name === "read_audio_part" || name === "read_video_part") {
          if (!browserOrigin) return failure("Missing split browser origin.");
          if (name === "read_audio_part") return await getMedia("audio", send, browserOrigin,
            z.object(audioPartInputs).parse(args), true);
          if (name === "read_video_part") return await getMedia("video", send, browserOrigin,
            z.object(videoPartInputs).parse(args), true);
          return name === "get_audio"
            ? await getMedia("audio", send, browserOrigin, audioSchema.parse(args))
            : await getMedia("video", send, browserOrigin, videoSchema.parse(args));
        }
        const submit = name === "enqueue_workflow";
        const dedicated = dedicatedRoutes.get(name);
        const { request_id: _, ...payload } = args;
        const r = await send(submit ? "/_remote_mcp/submit" : dedicated ?? "/_remote_mcp/call",{
          method:"POST",signal:AbortSignal.timeout(Math.min(50_000,operationMs)),
          headers: (submit || dedicated)
            ? {"X-Split-Remote-Tool":"1","Content-Type":"application/json","Idempotency-Key":"remote-mcp:"+args.request_id}
            : {"X-Split-Remote-Tool":"1"},
          body:JSON.stringify(submit ? {prompt:args.workflow,client_id:"remote-mcp",gpu:args.gpu} : dedicated ? payload : {name,arguments:args}),
        });
        if (r.status === 409) return await rejected(r, name);
        if (!r.ok) return failure("Split tool returned HTTP "+r.status+
          ((submit || dedicated) ? ". If retrying this submission, reuse the same request_id and unchanged parameters." : "."));
        if (submit || dedicated) {
          if (submit && r.status===202) {
            const pending=await r.json<{status:string;approval_path:string;expires_at:number;gpu?:string;gpu_reason?:string}>();
            return {content:[{type:"text",text:JSON.stringify({status:"approval_required",request_id:args.request_id,
              approval_url:receiptLink(pending,browserOrigin),expires_at:pending.expires_at,gpu:pending.gpu,gpu_reason:pending.gpu_reason,
              instructions:"Give this link to the owner. Do not open or approve it on their behalf. No job has started."})}]};
          }
          const job = await r.json<{prompt_id:string;number:number;gpu?:string;gpu_reason?:string;backend?:string}>();
          if (!job.prompt_id) throw new Error("Missing receipt");
          return {content:[{type:"text",text:JSON.stringify({request_id:args.request_id,prompt_id:job.prompt_id,number:job.number,gpu:job.gpu,gpu_reason:job.gpu_reason,...(job.backend ? {backend:job.backend} : {})})}]};
        }
        return await r.json<CallToolResult>();
      }
      if (name==="read_split_dashboard_jobs" || (name==="get_audio" || name==="get_video") && args.byte_offset===undefined && args.chunk_bytes===undefined) break;
      await new Promise(resolve=>setTimeout(resolve,Math.min(1500,Math.max(0,deadline-Date.now()))));
    }
    if (needsComfy) {
      const result = {status:"starting", service:"comfyui", retry_after_seconds:2,
        instructions:"No operation was submitted. Retry this tool after 2 seconds with unchanged arguments, including the same request_id if supplied."};
      return {structuredContent:result,content:[{type:"text",text:JSON.stringify(result)}]};
    }
    if (name==="read_split_dashboard_jobs") {
      const result = {status:"starting"};
      return {structuredContent:result,content:[{type:"text",text:JSON.stringify(result)}]};
    }
    if ((name==="get_audio" || name==="get_video") && args.byte_offset===undefined && args.chunk_bytes===undefined) {
      const {prompt_id,index=0}=audioSchema.parse(args);
      return {structuredContent:{delivery:"starting",prompt_id,index},content:[{type:"text",
        text:"The media player is waiting for split to start. No generation was submitted. Clients without a player can retry " + name + "."}]};
    }
    const waiting=failure("Split CPU is starting. Retry after 2 seconds; keep the same request_id. No tool was executed.");
    return name==="read_audio_part" || name==="read_video_part" || name==="read_split_review_part" ? {...waiting,_meta:{"split/starting":true}} : waiting;
  } catch {
    return failure((name==="enqueue_workflow" || dedicatedRoutes.has(name)) ?
      "No receipt available. Retry only with the SAME request_id and unchanged parameters." : "Split CPU request failed; retry the read.");
  }
}

export async function remoteMcp(request:Request,send:Send, browserOrigin:string, blobHosts?:string, mediaSend?:Send, delivery?:MediaDelivery|null) {
  const u = new URL(request.url);
  if (request.headers.has("Origin") && request.headers.get("Origin") !== u.origin)
    return new Response("Invalid origin",{status:403});
  // Stateless HTTP: no idle SSE or client pings are forwarded to Modal.
  if (request.method !== "POST") return new Response(null,{status:405,headers:{Allow:"POST"}});
  const server = new McpServer({name:"comfyui-split",version:"1.0.0"});
  const call=async (name:string,args:Record<string,unknown>,origin?:string,hosts?:string)=> {
    const result = await callSplit(send,name,args,origin || browserOrigin,hosts,mediaSend,delivery);
    if (name !== "list_outputs" || result.isError) return result;
    const first = result.content[0];
    if (first?.type !== "text") return result;
    const page = JSON.parse(first.text);
    if (!Array.isArray(page.items) || !page.items.some((row:{kind:string}) => row.kind === "audio" || row.kind === "video")) return result;
    // Players index their own formats in JS history order. The saved catalog
    // indexes every durable file in storage order, including other formats.
    const promptId = String(args.prompt_id).toLowerCase();
    try {
      const response = await (mediaSend || send)("/history/" + promptId, {method:"GET", signal:AbortSignal.timeout(50_000)});
      const bytes = response.ok ? await readAtMost(response, 8*1024*1024) : null;
      if (!response.ok) await response.body?.cancel();
      const outputs = bytes ? JSON.parse(new TextDecoder().decode(bytes))?.[promptId]?.outputs : undefined;
      const files = {audio:outputsOfKind(outputs,"audio"), video:outputsOfKind(outputs,"video")};
      for (const row of page.items) {
        if (row.kind !== "audio" && row.kind !== "video") continue;
        const matches = row.kind === "audio" ? files.audio : files.video;
        const index = matches.findIndex(file => file.filename === row.filename && file.subfolder === row.subfolder);
        row.media_index = index < 0 ? null : index;
      }
    } catch {
      for (const row of page.items) if (row.kind === "audio" || row.kind === "video") row.media_index = null;
    }
    return {...result, content:[{type:"text" as const, text:JSON.stringify(page)}, ...result.content.slice(1)]};
  };
  const read = {readOnlyHint:true,destructiveHint:false,openWorldHint:false};
  const deliveryRead=delivery ? {...read,readOnlyHint:false,idempotentHint:true,openWorldHint:true} : read;
  const deliveryNote=delivery===undefined ? "" :
    " Private playback uses Media. Forward delivery_ref unchanged for subsequent parts. Only set delivery_route to original when the owner explicitly requests the Modal original, and keep that route for all parts."+
    (delivery?.sharing ? " Anyone with the returned share link can view a metadata-cleaned copy for up to 24 hours. A share_error leaves the private copy available without a URL." : "");
  // Even when the integration goes away, reject a pinned copy instead of reading original bytes.
  const routeInput: z.ZodRawShape=delivery!==undefined ? {delivery_route:deliveryOutput.delivery_route} : {};
  const deliveryInput: z.ZodRawShape=delivery!==undefined ? {delivery_ref:deliveryRefSchema.optional(),...routeInput}
    : {delivery_ref:z.never().optional()};
  const deliveryFields: z.ZodRawShape=delivery!==undefined ? deliveryOutput : {};
  const optionalLink=delivery?.sharing ? {url:z.url().optional()} : {};
  const imageDelivery=delivery?.sharing ? imageOutput.delivery.or(z.literal("metadata")) : imageOutput.delivery;
  const appOnly = {ui:{visibility:["app" as const]},"openai/visibility":"private","openai/widgetAccessible":true};
  function dashboard(tool: string, aliases: string[] = []) {
    const opensView = viewerTools.has(tool);
    const previous = "ui://split/dashboard-v1/" + tool + ".html";
    const v2 = "ui://split/dashboard-v2/" + tool + ".html";
    const v3 = "ui://split/dashboard-v3/" + tool + ".html";
    const uri = "ui://split/dashboard-v4/" + tool + ".html";
    const connectDomains = ["blob:", "data:", ...(delivery ? [delivery.origin] : [])];
    const resourceDomains = [browserOrigin, "blob:", "data:"];
    // Previously opened chats can still request their original resource.
    for (const address of [...(opensView ? [uri,v3,v2] : []), previous, ...aliases]) {
      server.registerResource(address, address, {mimeType:PLAYER_MIME}, async () => ({
        contents: [{uri:address, mimeType:PLAYER_MIME, text:dashboardHtml(tool, browserOrigin, delivery===null ? null : delivery?.viewerLinkBase), _meta:{
          ui:{csp:{connectDomains, resourceDomains}},
          "openai/widgetCSP":{connect_domains:connectDomains, resource_domains:resourceDomains},
        }}],
      }));
    }
    return opensView ? {ui:{resourceUri:uri}, "openai/outputTemplate":uri, "openai/widgetAccessible":true}
      : {"openai/widgetAccessible":true};
  }
  server.registerTool("open_split_dashboard", {title:"Open the Split dashboard", description:"Open the Split workspace when the user asks to see the dashboard, jobs, workflow editor, assets or management screen. Open it once for the request. Use the regular tools for background work.",
    annotations:read, _meta:dashboard("open_split_dashboard"), inputSchema:{
      section:z.enum(["jobs","generate","workflows","assets","admin"]).default("jobs"), prompt_id:z.uuid().optional(),
    }}, (args) => ({content:[{type:"text", text:JSON.stringify(args)}], structuredContent:args}));
  server.registerTool("read_split_dashboard_jobs", {description:"Read active and tracked job snapshots without preparing or transferring outputs.",
    annotations:read, _meta:appOnly, inputSchema:{prompt_ids:z.array(z.uuid()).max(64).optional()}}, a=>call("read_split_dashboard_jobs",a));
  server.registerTool("convert_split_workflow", {description:"Convert an unsaved editor document or API graph with current Split node definitions.",
    annotations:read, _meta:appOnly, inputSchema:{workflow:graph, format:z.enum(["ui","api"])}}, a=>call("convert_split_workflow",a));
  server.registerTool("read_split_node_choices", {description:"Read the current dropdown choices of the given node types for the workflow editor.",
    annotations:read, _meta:appOnly, inputSchema:{node_types:z.array(z.string().min(1).max(200)).max(64)}}, a=>call("read_split_node_choices",a));
  server.registerTool("read_split_thumbnails", {description:"Read small WebP previews of saved output images for the dashboard.",
    annotations:read, _meta:appOnly, inputSchema:{files:z.array(z.object({filename:relative,subfolder:relative.optional()})).max(24)}}, a=>call("read_split_thumbnails",a));
  server.registerTool("calculate",{_meta:dashboard("calculate"),description:"Calculate dimensions, seeds or a batch of numeric expressions.",annotations:read,
    inputSchema:{spec:z.union([z.string().max(4096),z.array(z.string().max(1024)).max(64)]),variables:z.record(z.string(),z.number()).optional(),seed:z.number().int().optional()}},a=>call("calculate",a));
  server.registerTool("search_custom_nodes",{_meta:dashboard("search_custom_nodes"),description:"Find a node pack in the public Comfy Registry or read its release details. Does not install it.",annotations:{...read,openWorldHint:true},
    inputSchema:{action:z.enum(["search","details"]),query:z.string().max(150).optional(),id:z.string().regex(/^[a-z0-9][a-z0-9_-]{0,99}$/).optional(),limit:z.number().int().min(1).max(50).optional(),page:z.number().int().positive().optional()}},a=>call("search_custom_nodes",a));
  server.registerTool("get_workflow",{_meta:dashboard("get_workflow"),description:"List/get/analyze/query/strip/slice saved library workflows without generating. List and get(format:ui) read storage only. Default get returns API JSON; converting a UI graph starts ComfyUI for current node definitions. Analyze/query/strip/slice use ComfyUI.",annotations:read,inputSchema:workflowInputs},a=>call("get_workflow",a));
  server.registerTool("save_workflow",{_meta:dashboard("save_workflow"),description:"Save a NEW named workflow in the ComfyUI library. Existing names are never overwritten. Converts API graphs for the editor when possible.",annotations:{readOnlyHint:false,destructiveHint:false,openWorldHint:false},
    inputSchema:{filename,workflow:graph}},a=>call("save_workflow",{...a,action:"save"}));
  server.registerTool("visualize_workflow",{_meta:dashboard("visualize_workflow"),description:"Use render to turn workflow JSON into Mermaid; mermaid parses flowchart text back to JSON. Also converts workflow DSL. Does not generate.",annotations:read,inputSchema:{action:z.enum(["render","render_hierarchical","mermaid","to_dsl","from_dsl"]),workflow:graph.optional(),mermaid:z.string().optional(),dsl:z.string().optional(),show_values:z.boolean().optional(),direction:z.enum(["LR","TB"]).optional(),view:z.enum(["overview","detail","list","summary"]).optional(),section:z.string().optional()}},a=>call("visualize_workflow",a));
  for(const [name,tool] of Object.entries({...production,...adminTools})) {
    server.registerTool(name,{_meta:dashboard(name),description:tool.description+(delivery && name==="list_outputs" ? " Adds existing delivery copies only, without transferring files. Pages are capped at 32 outputs; follow next_offset." : ""),annotations:{readOnlyHint:!tool.write,destructiveHint:tool.write && name!=="reuse_output",openWorldHint:name==="add_model" || name==="change_node" || !!delivery && name==="list_outputs"},
      inputSchema:tool.inputs},(a:Record<string,unknown>)=>call(name,a));
  }
  server.registerTool("upload_media",{description:"Save an image, audio file or video (up to 256 MiB), or an Irodori .voice.gguf speaker (up to 8 MiB), to split inputs. Returns the loader filename. CLI clients use resumable parts; never pass local paths.",
    annotations:{readOnlyHint:false,destructiveHint:false,idempotentHint:true,openWorldHint:true},
    _meta:{...dashboard("upload_media"),"openai/fileParams":["file"]},inputSchema:uploadInputs},a=>call("upload_media",a,undefined,blobHosts));
  server.registerTool("list_models",{_meta:dashboard("list_models"),description:"List saved model categories or files with sizes and modification times, without starting ComfyUI. Storage files are not guaranteed to be recognized by ComfyUI. Use source:runtime to check its actual registered models. Supports paging and substring search.",annotations:read,inputSchema:modelInputs}, a=>call("list_models",a));
  server.registerTool("get_job_progress",{_meta:dashboard("get_job_progress"),description:"Inspect one split prompt_id: status, observed phase (queued, dispatching, waiting_for_gpu, initializing, executing, saving, finished or unknown), selected CPU/GPU and reason, current node and reported units (value/max; H3 video generation reports unit=percent and max=100), wall and execution time, and failure details. Does not start a job or subscribe."+(delivery ? " When completed, prepares at most four outputs. Follow outputs_next_offset with outputs_offset in the same request; retry pending delivery without resubmitting the job." : "")+
      (delivery?.sharing ? " A ready output with share_error has a private copy but no share URL. Viewer size limits still apply." : ""),annotations:deliveryRead,
    inputSchema:{prompt_id:z.uuid(),...(delivery ? {outputs_offset:z.number().int().nonnegative().optional()} : {})}}, a=>call("get_job_progress",a));
  server.registerTool("cancel_job",{_meta:dashboard("cancel_job"),description:"Cancel exactly one queued or running split prompt_id. cancel_requested means interruption is pending; check queue status. Finished outputs are retained.",
    annotations:{readOnlyHint:false,destructiveHint:true,idempotentHint:true,openWorldHint:false},
    inputSchema:{prompt_id:z.uuid()}},a=>call("cancel_job",a));
  server.registerTool("create_workflow",{_meta:dashboard("create_workflow"),description:"Inspect installed nodes, create, edit or validate an API workflow. Does not generate.",
    annotations:read,inputSchema:{action:z.enum(["node_info","create","modify","validate"]),node_type:z.string().optional(),
      template:z.string().optional(),params:graph.optional(),workflow:graph.optional(),operations:z.array(graph).optional(),
      health:z.boolean().optional(),verbose:z.boolean().optional(),refresh:z.boolean().optional(),raw:z.boolean().optional()}}, a=>call("create_workflow",a));
  server.registerTool("enqueue_workflow",{_meta:dashboard("enqueue_workflow"),description:"Generate once. Choose a unique request_id for each new render; preserve it, the CPU/GPU choice and the identical graph across retries, disconnects and agents. If status is starting, nothing was submitted. Retry after retry_after_seconds. Accepted local jobs return prompt_id. External providers return an owner review URL; only the owner may approve sending the displayed data and incurring charges.",
    annotations:{readOnlyHint:false,destructiveHint:false,idempotentHint:true,openWorldHint:true},
    inputSchema:{request_id:z.string().regex(/^[a-zA-Z0-9_-]{1,96}$/),workflow:graph,
      gpu:z.enum(["auto","auto-speed","CPU","L4","L40S","RTX-PRO-6000"]).optional().describe("CPU-supported API/media-I/O-only workflows use CPU ahead of auto (default, cost priority) or a manual GPU choice. With auto-speed and no external-provider approval wait, API/media-I/O-only workflows reuse an already-running GPU even if CPU-supported; otherwise they use CPU if supported, or L4 for recognized API/media-I/O-only workflows. Approval-waiting jobs pin this graph-based CPU/L4 choice without checking warm GPUs. Local inference uses RTX-PRO-6000 for auto-speed. Other workflows retain the existing GPU selection; L4/L40S/RTX-PRO-6000 sets a manual GPU choice. Use CPU only when the user explicitly asks to try CPU: it bypasses CPU eligibility, never MCP node restrictions or external-provider approval. CPU failures are not retried on GPU and do not register nodes as CPU-supported. Preserve the same choice on retries.")}},a=>call("enqueue_workflow",a,browserOrigin));
  const dimension=z.number().int().min(256).max(2048).multipleOf(16).optional();
  server.registerTool("generate_sdcpp",{_meta:dashboard("generate_sdcpp"),
    description:"Generate one PNG with stable-diffusion.cpp. Both models support txt2img (default, no refs). Krea 2 Turbo supports style_reference (1-2 images) and identity_edit (subject alone or scene then subject). Krea adapters and prompt markers are automatic. FLUX.3 Image Klein supports edit (1-10 images). Use upload_media or reuse_output for refs. Provide both dimensions or neither (default 1024 square, edit follows first image). Returns prompt_id for get_job_progress, get_image and cancel_job. Preserve request_id and arguments when retrying.",
    annotations:{readOnlyHint:false,destructiveHint:false,idempotentHint:true,openWorldHint:false},
    inputSchema:{request_id:z.string().regex(/^[a-zA-Z0-9_-]{1,96}$/),model:z.enum(["krea2_turbo","flux3_klein"]),
      mode:z.enum(["txt2img","style_reference","identity_edit","edit"]).optional(),
      prompt:z.string().min(1).max(4096),refs:z.array(relative).max(10).optional(),width:dimension,height:dimension,
      steps:z.number().int().min(1).max(100).optional().describe("Defaults to 8 for Krea and 16 for FLUX."),
      seed:z.number().int().min(-1).max(4294967295).optional(),
      loras:z.array(z.object({name:relative,strength:z.number().min(-4).max(4).optional()}).strict()).max(4).optional()
        .describe("Additional compatible .safetensors files from list_models category loras. Default strength 1."),
      gpu:z.enum(["L40S","RTX-PRO-6000"]).optional().describe("Defaults to L40S.")}
  }, a=>call("generate_sdcpp",a,browserOrigin));
  server.registerTool("generate_music",{_meta:dashboard("generate_music"),
    description:"Generate one WAV with audio.cpp. For ACE Music, supply lyrics for vocals. Omitting lyrics always produces an instrumental. ACE-Step accepts optional lyrics. YuE2 requires lyrics and uses prompt for style and duration as a ceiling. Stable Audio uses an English instrumental prompt. Only ACE-Step accepts bpm, keyscale and timesignature. Returns prompt_id for get_job_progress, get_audio and cancel_job. Reuse the same request_id on retry.",
    annotations:{readOnlyHint:false,destructiveHint:false,idempotentHint:true,openWorldHint:false},
    inputSchema:{request_id:z.string().regex(/^[a-zA-Z0-9_-]{1,96}$/),model:z.enum(["ace_music","ace_step","yue2","stable_audio"]).optional(),
      prompt:z.string().min(1).max(4096),lyrics:z.string().max(16384).optional(),language:z.string().optional(),
      duration:z.number().int().min(1).max(360).optional(),seed:z.number().int().min(-1).max(4294967295).optional(),
      bpm:z.number().int().min(30).max(300).optional(),keyscale:z.string().optional(),timesignature:z.enum(["2","3","4","6"]).optional(),
      gpu:z.enum(["L4","L40S"]).optional()}
  }, a=>call("generate_music",a,browserOrigin));
  const voiceRequest = {request_id:z.string().regex(/^[a-zA-Z0-9_-]{1,96}$/),voice_ref:relative,
    device:z.enum(["L4","L40S"]).optional()};
  const voiceAnnotations = {readOnlyHint:false,destructiveHint:false,idempotentHint:true,openWorldHint:false};
  server.registerTool("transcribe_speech",{
    description:"Transcribe one Japanese utterance (PCM WAV, up to 20 seconds) verbatim on CPU. Split longer recordings by utterance first to avoid missing sentences. Pass the prompt_id to get_job_progress for transcript.text, segments and tokens with approximate start and end in seconds from the start of the input. Check timing against the audio before cutting. Silence returns an empty transcript. Save the result within 7 days of completion. If transcript_expired is true, the result is gone. Reuse request_id on retry.",
    annotations:voiceAnnotations,inputSchema:{request_id:voiceRequest.request_id,filename:relative}
  },a=>call("transcribe_speech",a,browserOrigin));
  server.registerTool("synthesize_speech",{
    description:`Synthesize Japanese text with Irodori-TTS v5 Small MF. ${speechTextLimit} Select CPU to reuse a stored speaker while the reference WAV is available, or L4 (default) or L40S. Supply target duration in seconds. Omit voice_ref for an automatic voice, or provide an uploaded 0.5-60 second PCM WAV to match a speaker. On CPU you can also pass an uploaded Irodori .voice.gguf speaker directly as voice_ref. Long GPU requests may be split at sentence boundaries. Use get_job_progress for model and actual duration_seconds and get_audio for the WAV. Reuse request_id on retry.`,
    annotations:voiceAnnotations,
    inputSchema:{...voiceRequest,voice_ref:relative.optional(),device:z.enum(["CPU","L4","L40S"]).optional(),text:z.string().min(1),duration:z.number().min(0.5).max(60)}
  },a=>call("synthesize_speech",a,browserOrigin));
  server.registerTool("convert_voice",{
    description:"Convert source speech (filename) to the voice of another upload (voice_ref) with MioCodec v2 on GPU. Both inputs must be 0.5-60 seconds each (PCM WAV, FLAC, MP3, M4A, Ogg or Opus). No transcript required. Use get_job_progress for model and actual duration_seconds and get_audio for the WAV. Reuse request_id on retry.",
    annotations:voiceAnnotations,inputSchema:{...voiceRequest,filename:relative}
  },a=>call("convert_voice",a,browserOrigin));
  server.registerTool("upscale_video",{_meta:dashboard("upscale_video"),
    description:"Upscale one video with FlashVSR+ Turbo (default, 2x) or RelayVSR (2x or 4x) on the dedicated Split GPU. Preserve timing and original audio. For an H3 or other completed video, pass source_prompt_id and the video output_index from list_outputs (defaults to 0). For a local video, use upload_media and pass its returned filename. Specify one source. Returns prompt_id for get_job_progress, cancel_job and get_video. Reuse the same request_id and arguments on retries.",
    annotations:{readOnlyHint:false,destructiveHint:false,idempotentHint:true,openWorldHint:false},
    inputSchema:{request_id:z.string().regex(/^[a-zA-Z0-9_-]{1,96}$/),filename:relative.optional(),
      model:z.enum(UPSCALE_MODELS).optional().describe("Upscaler: flashvsr = FlashVSR+ Turbo (default), relayvsr = RelayVSR."),
      scale:z.union([z.literal(2),z.literal(4)]).optional().describe("Width and height multiplier (default 2). 4 requires relayvsr."),
      source_prompt_id:z.uuid().optional(),output_index:z.number().int().nonnegative().optional()}
  }, a=>call("upscale_video",a,browserOrigin));
  server.registerTool("generate_ideogram",{_meta:dashboard("generate_ideogram"),
    description:"Ideogram 4.6 dev で PNG を生成・編集します。参照画像は refs に順番に指定し、元画像は canvas、任意のマスクは mask に指定します（白を編集、黒を保持）。既定は1024×1024、編集では元画像または最初の参照画像に合わせます。幅と高さを指定する場合は16の倍数、縦横比は6:1以内です。既定は12ステップ、L40S です。プロンプトは4,096文字以内で、実行時の上限は2,048トークンです（日本語は約2,500文字が目安）。参照画像は縮小後の合計で20,480トークンまでです。",
    annotations:{readOnlyHint:false,destructiveHint:false,idempotentHint:true,openWorldHint:false},
    inputSchema:{
      request_id:z.string().regex(/^[a-zA-Z0-9_-]{1,96}$/),prompt:z.string().min(1).max(4096),
      width:z.int().min(256).max(4096).multipleOf(16).optional(),height:z.int().min(256).max(4096).multipleOf(16).optional(),
      refs:z.array(relative).max(10).optional(),canvas:relative.optional(),mask:relative.optional(),
      snapback:z.boolean().optional().describe("参照画像だけの編集で1枚目と同じ寸法の背景を保ちます。寸法を省くと既定は true、指定すると false です。"),
      denoise:z.number().positive().max(1).optional().describe("元画像の編集の強さ。既定は0.8です。"),
      steps:z.int().min(1).max(100).optional(),seed:z.int().min(-1).max(4294967295).optional().describe("省略・-1・0はランダム。実際のシードを履歴に記録します。"),
      gpu:z.enum(H3_GPUS).optional(),
    }},a=>call("generate_ideogram",a,browserOrigin));
  server.registerTool("generate_magi2",{_meta:dashboard("generate_magi2"),
    description:"Generate an MP4 with synchronized audio using MAGI-2 482B on Tela v0.6.4+. Use plain text or a SandAI JSON prompt string. Optional first_frame pins the opening image. Refer to uploaded refs as figure_1, video_1 or audio_1 in order within each type (16 refs total). Videos and standalone audio clips are each limited to 10 per type, 2-30 seconds per clip and 60 seconds total per type. Defaults to EXL3, 540p 16:9, 25 fps, 5 seconds, 16 Euler steps. NVFP4 requires RTX-PRO-6000.",
    annotations:{readOnlyHint:false,destructiveHint:false,idempotentHint:true,openWorldHint:false},
    inputSchema:{
      request_id:z.string().regex(/^[a-zA-Z0-9_-]{1,96}$/),prompt:z.string().min(1).max(32768),
      checkpoint:z.enum(["exl3","nvfp4"]).optional(),gpu:z.enum(H3_GPUS).optional(),
      resolution:z.enum(["540p","720p"]).optional(),aspect_ratio:z.enum(["16:9","9:16","4:3","3:4","1:1","21:9"]).optional(),
      fps:z.union([z.literal(12.5),z.literal(25)]).optional(),seconds:z.int().min(1).max(15).optional(),
      steps:z.int().min(1).max(100).optional(),sampler:z.enum(["euler","res_2s","dpmpp_2m","unipc"]).optional(),
      seed:z.int().min(-1).max(4294967295).optional(),first_frame:relative.optional(),refs:z.array(relative).max(16).optional(),
    }},a=>call("generate_magi2",a,browserOrigin));
  server.registerTool("generate_h3",{_meta:dashboard("generate_h3"),description:"Generate MiniMax-H3 video+audio (fl2va/ref2va) or stills (image) on the dedicated Tela GPU worker. For Viggle Remake character swaps and video edits, use ref2va with a guide video and reference images or visual RefMods. Returns prompt_id immediately. Inspect progress and outputs with get_job_progress, list_outputs, get_video and get_image. Use a unique request_id per new render and reuse it unchanged on retries. Input files must already be stored in split inputs (via upload_media, reuse_output or list_inputs).",
    annotations:{readOnlyHint:false,destructiveHint:false,idempotentHint:true,openWorldHint:false},
    inputSchema:{
      request_id:z.string().regex(/^[a-zA-Z0-9_-]{1,96}$/),
      mode:z.enum(H3_MODES).describe("fl2va for T2V/I2V/first+last-frame video+audio, ref2va for multi-reference video+audio, image for MiniMax-H3-Image stills."),
      preset:z.enum(H3_PRESETS).optional().describe("Sets model and sampling defaults. anyflow2_t2va (fl2va) and anyflow2_ref2va (ref2va) use their respective 4-step AnyFlow basis LoRA. viggle_remake_swap replaces a character and viggle_remake_edit edits a guide video."),
      prompt:z.string().min(1).max(16384),
      prompt_neg:z.string().max(8192).optional(),
      checkpoint:relative.optional().describe("Relative .safetensors filename under diffusion_models/."),
      loras:z.array(z.union([relative,z.object({name:relative,strength:z.number().min(-4).max(4).optional(),mode:z.enum(["fold","branch","ref"]).optional()})])).max(4).optional(),
      first_frame:relative.optional().describe("Opening keyframe image under split inputs, for either video mode."),
      last_frame:relative.optional().describe("Closing keyframe image under split inputs, for either video mode."),
      extend:z.array(z.object({filename:relative,frames:z.number().int().min(1).max(719),
        at:z.number().int().min(-719).max(718).optional(),audio:z.boolean().optional(),soft:z.boolean().optional()
      }).strict()).min(1).max(H3_MAX_REFS).optional().describe("Tela v0.5.21+. Continue input videos within the total output frames. at defaults to 0, negatives count from end. Locked: frames=5+17k, at=17k. With audio (default): frames=39+51k, at=51k. soft allows arbitrary offsets. No overlapping locks or full coverage."),
      prefix_noise_aug:z.number().min(0).max(0.5).optional().describe("Tela v0.6.0+. Noise on pinned video frames in locked extend clips or multi-window pin/warmup. Default 0 (off), try 0.05. Incompatible with dub, canvas, mask, facefix or resume."),
      dub:relative.optional().describe("Tela v0.5.21+. Copy all source video and generate new audio. Inspect the input first. Set frames explicitly to 5+17k <= video_frames_24 (max 719). Remaining video may be silent. No extend, canvas, ControlNet or upscaling."),
      guidance:z.object({mode:z.enum(["linear","zero-star","apg"]).optional(),zero_init:z.boolean().optional(),
        eta:z.number().optional(),norm_threshold:z.number().nonnegative().optional(),momentum:z.number().optional(),
        tcfg:z.boolean().optional(),norm:z.number().nonnegative().optional(),norm_pre:z.boolean().optional()
      }).strict().optional().describe("Tela v0.5.21+. Requires cfg > 1. Combine zero-star (optional zero_init) or apg (eta, norm_threshold, momentum) with optional tcfg and norm. No multi-window rendering."),
      slg:z.object({blocks:z.array(z.number().int().min(0).max(49)).min(1).max(50),scale:z.number().positive().optional(),
        start:z.number().min(0).max(1).optional(),end:z.number().min(0).max(1).optional(),rescale:z.number().min(0).max(1).optional()
      }).strict().optional().describe("Tela v0.5.21+. Skip-layer guidance. Defaults scale=3, start=0.01, end=0.15, rescale=0. No ControlNet or multi-window rendering."),
      refs:z.array(z.union([relative,z.object({
        filename:relative,
        size:z.string().max(32).optional().describe("Megapixels for images or videos, e.g. 0.28mp. Images also accept WxH, or on Tela v0.5.20+ 'match' (default) or 'max' (short edge up to 2048px without enlargement)."),
        prompt_only:z.boolean().optional().describe("Tela v0.5.20+. Use an unpinned image or video guide only in the prompt encoder. Unavailable for audio files and Viggle Remake. To force audio with a prompt-only video, add a separate audio file."),
      })])).max(H3_MAX_REFS).optional().describe("Split input filenames. Both video modes can combine refs with opening and closing keyframes. In ref2va, refer to videos in order as <Video 1>, <Video 2>, etc. Multiple videos require no window_frames; forced audio requires a separate audio file. Viggle Remake takes one video."),
      controlnet:z.object({name:relative,control:relative,strength:z.number().nonnegative().optional(),
        start:z.number().min(0).max(1).optional(),end:z.number().min(0).max(1).optional()}).strict().optional()
        .describe("Tela v0.5.20+ video. ControlNet weight in model_patches/ or controlnet/ and an input image/video. Defaults 1,0,1. Requires int8/bf16 DiT, no canvas, window_frames, caches or ref LoRA."),
      dials:z.array(z.object({name:relative,strength:z.number().optional(),hold:z.boolean().optional()}).strict()).max(16).optional()
        .describe("H3 steering vectors under dials/ or loras/dials/. Signed strengths default to 1. Hold protects a direction from other dials."),
      spark_reblock_reuse:z.boolean().optional().describe("With video Spark, reuse sparse block ordering between steps (default true)."),
      latent_upscaler:z.object({name:relative,scale:z.number().gt(0).max(4).optional(),size:z.string().max(32).optional(),
        stage1_steps:z.number().int().positive().optional(),stage2_steps:z.number().int().positive().optional(),
        split:z.number().gt(0).lt(1).optional(),denoise:z.number().gt(0).lte(1).optional()}).strict().optional()
        .describe("H3 video 3D-Conv in latent_upscale_models/. Set scale (default 2) or size WxH. For automatic SelfLift use stage1_steps + stage2_steps (e.g. 2+1) and optional split sigma. For refinement use denoise alone. No remake, audio_window or manual steps."),
      stop_after_step:z.number().int().positive().optional().describe("Manual SelfLift. Stop before the last step and save a private AV latent instead of an MP4. Keep the prompt_id and sampling schedule."),
      resume_from:z.uuid().optional().describe("Manual SelfLift source prompt_id. Repeat the original settings and specify resume_step. Size must match the latent, or omit size."),
      resume_step:z.number().int().positive().optional().describe("Original stop_after_step. Requires resume_from."),
      resume_lifted:z.boolean().optional().describe("Use the separately uploaded lifted AV latent for resume_from (default false)."),
      canvas:relative.optional().describe("Split input to edit. For video output, supply a video with at least the requested number of frames."),
      mask:z.union([relative,z.object({
        filename:relative, invert:z.boolean().optional(), grow:z.number().int().min(0).max(256).optional(),
        feather:z.number().int().min(0).max(256).optional(),
      })]).optional().describe("Image or video mask under split inputs. White edits the canvas, black preserves it. Grow and feather are in pixels."),
      denoise:z.number().gt(0).max(1).optional().describe("Canvas edit strength. Lower values preserve more of the source."),
      diff_diffusion:z.enum(["auto","on","off"]).optional().describe("Differential diffusion for a canvas mask."),
      facefix:z.boolean().optional().describe("Render a crop around the masked region and composite it back. Requires canvas and mask. Incompatible with keyframes and Viggle Remake."),
      refmods:z.array(z.union([relative,z.object({
        name:relative, strength:z.number().min(0).max(1).optional(), copies:z.number().int().min(1).max(10).optional(),
      })])).max(9).optional().describe("Pre-encoded H3 reference .safetensors files under models/refmods/. Strength and copies default to 1."),
      pins:z.array(z.number().int().nonnegative().nullable()).max(H3_MAX_REFS).optional().describe("One entry per reference image in order. Use a unique zero-based frame index or null to leave an image unpinned. Reserve 0 for first_frame and the final index for last_frame when supplied. Omit pins to leave all images unpinned."),
      keyframe_until:z.number().min(0).max(1).optional().describe("Release pinned keyframes when denoising sigma falls below this value. Viggle Remake defaults to 0.9. Use 0 to hold through the last step."),
      size:z.string().max(32).optional().describe("Target resolution such as '832x480' or '0.92mp' (alternative to width+height)."),
      width:z.number().int().min(256).max(4096).optional(),
      height:z.number().int().min(256).max(4096).optional(),
      frames:z.number().int().min(1).max(719).optional().describe("Frame count (17*k + 5 in 5..719 for video, e.g. 22, 39, 73, 124; 1 for image)."),
      seed:z.number().int().min(-1).max(0xFFFFFFFF).optional().describe("Seed >= 0 or -1 for random."),
      audio:z.enum(H3_AUDIO).optional().describe("Video audio mode (video modes only; pass external audio files via refs)."),
      audio_window:z.object({start_ms:z.number().int().nonnegative(),end_ms:z.number().int().positive()}).strict().optional()
        .describe("Tela v0.5.19+. With forced audio, keep only [start_ms, end_ms) from the reference track and generate sound outside it. Omit to keep the full track."),
      output_format:z.enum(H3_OUTPUT_FORMATS).optional(),
      crf:z.number().int().min(0).max(51).optional(),
      quant:z.object({dit:z.enum(H3_QUANT_DIT).optional(),vae_video_dec:z.enum(H3_QUANT_VAE_VIDEO_DEC).optional().describe("Video only, no DWD. fp16 requires Tela v0.5.22+ and the FP16 video VAE. int4 requires L40S."),text:z.enum(H3_QUANT_TEXT).optional().describe("Defaults to int8. On Tela v0.5.22+, int4 and w4a8 use compact INT4 weights. w4a16 requires v0.5.22+ and preserves the earlier int4 behavior. nvfp4 and nvfp4a8 require RTX-PRO-6000.")}).optional(),
      spectral:z.string().min(1).max(2048).optional().describe("Tela v0.5.23+ coarse-to-fine generation. off (default), on, or speed (v0.5.24+, also shrinks dense reference images and guide videos on coarse steps). Both on and speed accept :delta[:min_scale] or :schedule, e.g. on:0.01:0.65, speed:0.65@0,1@2, on:16x20@0,24x32@2 (latent HxW at step, pixels divided by 16). fixed:schedule remains an alias for on:schedule. Start at 0, increase steps without shrinking. Fixed latent dimensions require explicit output WxH. Use scales for MP. Set steps or knots for a custom checkpoint without a known schedule. No res_2s, window_frames, Viggle, extend, dub, guidance, slg, canvas, ControlNet, SelfLift, latent upscaling or keyframe_until > 0."),
      sampler:z.enum(H3_SAMPLERS).optional().describe("Use window_blend=pin for res_multistep across multiple windows with a guide video unless it is prompt-only. res_2s (Tela v0.5.19+) supports blended windows, usually evaluates twice per step, and disables tea/taylor caching."),
      steps:z.number().int().min(1).max(100).optional(),
      knots:z.union([z.string().max(1024),z.array(z.number().min(0).max(1)).min(2).max(101)]).optional(),
      cfg:z.number().min(1).max(20).optional(),
      shift:z.string().max(32).optional().describe("Video/audio flow shift such as '6/3' or '12/3'."),
      spark:z.boolean().optional().describe("Enable Spark-H3 block-sparse attention (default true for video)."),
      ref_cache:z.string().max(64).optional().describe("Reference KV cache: 'off', 'auto', 'dna', or 'dna:0,3'."),
      step_cache:z.enum(["off","reuse","tea","taylor"]).optional(),
      step_cache_thresh:z.number().gt(0).lte(2).optional(),
      dwd_adapter:relative.optional().describe("Optional pi-H3 DWD adapter filename under loras/ (video only, CFG 1)."),
      window_frames:z.number().int().min(22).max(362).optional(),
      window_overlap:z.number().int().min(5).max(120).optional(),
      window_blend:z.string().max(32).optional().describe("Multi-window blending: auto, average, pin[:carry] or warmup[:steps[:carry]]. Example: warmup:2:5."),
      window_rope:z.enum(["local","global"]).optional(),
      cuda_graph:z.enum(["off","on","auto"]).optional(),
      gpu_limit:z.number().int().min(10).max(100).optional().describe("GPU duty cycle in percent for this render (default 100). Lower values may increase render time."),
      gpu:z.enum(H3_GPUS).optional().describe("GPU choice (default auto -> RTX-PRO-6000, or L40S when w4a4/int4 video VAE is requested; L40S is also available for non-NVFP4 runs)."),
    }},a=>call("generate_h3",a,browserOrigin));
  server.registerTool("queue",{_meta:dashboard("queue"),description:"List jobs or check prompt_id status.",annotations:read,
    inputSchema:{action:z.enum(["list","status"]),prompt_id:z.string().optional()}},a=>call("queue",a));
  server.registerTool("get_history",{_meta:dashboard("get_history"),description:"Read saved job history, output filenames, errors and timing without starting ComfyUI. diagnose prefers a failed job in the recent history window. Saved records are not live progress; use get_job_progress for that.",annotations:read,
    inputSchema:{action:z.enum(["list","diagnose"]),prompt_id:z.string().optional(),limit:z.number().int().min(1).max(100).optional()}},
    a=>call("get_history",a));
  server.registerTool("get_image",{title:"View a generated image",
    description:"View a saved PNG, JPEG or WebP using its history filename. Images up to 8 MiB display in chat using MCP authentication, without a separate website login. Prefer the inline viewer. Only offer a returned URL if the viewer is unavailable, the image exceeds the limit, or the user asks to open or save it. A metadata-only result has no image bytes or URL. Explain the limit and ask whether the owner wants the original. Do not claim the image is displayed from tool success alone. Does not generate."+deliveryNote,annotations:deliveryRead,
    _meta:dashboard("get_image", [IMAGE_VIEWER_URI, ...PREVIOUS_IMAGE_VIEWER_URIS]),
    inputSchema:{filename:relative,subfolder:relative.optional(),...routeInput},outputSchema:{...imageOutput,...deliveryFields,...optionalLink,delivery:imageDelivery}},a=>call("get_image",a));
  server.registerTool("get_3d",{title:"View a saved 3D model",
    description:"View a saved GLB mesh or SPZ Gaussian splat by filename and optional subfolder from list_outputs. Models up to 128 MiB load through MCP authentication. Prefer the inline viewer, which can save the loaded file even without a URL. If the viewer is unavailable, offer the returned URL only if present. Otherwise ask whether the owner wants the original. Files over 128 MiB require a browser download. Does not generate. Tool success alone does not confirm that the model is displayed."+deliveryNote,
    annotations:deliveryRead,inputSchema:{...threeInputs,...routeInput},outputSchema:{...threeOutput,...deliveryFields,...optionalLink},
    _meta:dashboard("get_3d", [THREE_VIEWER_URI, ...PREVIOUS_THREE_VIEWER_URIS])},
    a=>call("get_3d",a,browserOrigin));
  server.registerTool("read_3d_part",{description:"Read the next bounded private chunk for the 3D viewer.",
    annotations:read,inputSchema:{...threePartInputs,...deliveryInput},outputSchema:{...threeOutput,...deliveryFields,...optionalLink},
    _meta:{ui:{visibility:["app"]},"openai/visibility":"private","openai/widgetAccessible":true}},
    a=>call("read_3d_part",a,browserOrigin));
  const index=z.number().int().nonnegative();
  const reviewInput={prompt_id:z.uuid(),index:index.optional(),output_index:index.optional()};
  server.registerTool("open_split_video_review",{title:"Annotate a video",
    description:"Annotate a saved Split video and send selected edit instructions to chat. Use the video index from get_video (default 0), or the global output_index from list_outputs. Works using Split alone.",
    annotations:read,inputSchema:reviewInput,
    _meta:dashboard("open_split_video_review", Array.from({length:9}, (_, i) => "ui://split/video-redline-v" + (i+1) + ".html"))},async ({prompt_id,index,output_index})=>{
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
  server.registerTool("get_video",{title:"Show the video player",
    description:"Show the inline player for a saved MP4. Call with only prompt_id and optional index for playback, without binary chunks. Up to 128 MiB, the player uses private MCP reads without a separate website login. Only standalone Split or explicit original reads can stream a large or range-unsupported file from the authenticated Split website. Prefer the player unless the host cannot display it or the user wants to save the file. Do not claim playback is visible based only on tool success. For binary download set byte_offset:0 and follow next_offset until null. Does not generate."+
      deliveryNote,
    _meta:dashboard("get_video", [PLAYER_URI, ...PREVIOUS_PLAYER_URIS]),
    annotations:deliveryRead,inputSchema:{...videoInputs,...deliveryInput},outputSchema:{...videoOutput,...deliveryFields}}, a=>call("get_video",a,browserOrigin));
  server.registerTool("read_video_part",{description:"Read the next verified chunk for the video player.",
    _meta:{ui:{visibility:["app"]},"openai/visibility":"private","openai/widgetAccessible":true},
    annotations:read,inputSchema:{...videoPartInputs,...deliveryInput},outputSchema:{...videoOutput,...deliveryFields}}, a=>call("read_video_part",a,browserOrigin));
  server.registerTool("get_audio",{title:"Retrieve generated audio",
    description:"Play saved audio in chat using private MCP reads, without a separate website login. Call with only prompt_id and optional index. Prefer the inline player. Playback limits: 64 MiB source, 10 minutes, 128 MiB decoded audio. Files over 4 MiB within these limits need the player's load button. If playback is unavailable or the user wants to open or save the file, offer a URL only if returned. Without a URL, explain that a binary download is available and ask whether the owner wants the original before requesting it. For a binary download in a non-UI client, set byte_offset:0 and follow next_offset. Does not generate."+deliveryNote,
    _meta:dashboard("get_audio", [AUDIO_PLAYER_URI, ...PREVIOUS_AUDIO_PLAYER_URIS]),
    annotations:deliveryRead,inputSchema:{...audioInputs,...deliveryInput},outputSchema:{...audioOutput,...deliveryFields}}, a=>call("get_audio",a,browserOrigin));
  server.registerTool("read_audio_part",{description:"Read the next verified chunk for the audio player.",
    _meta:{ui:{visibility:["app"]},"openai/visibility":"private","openai/widgetAccessible":true},
    annotations:read,inputSchema:{...audioPartInputs,...deliveryInput},outputSchema:{...audioOutput,...deliveryFields}}, a=>call("read_audio_part",a,browserOrigin));
  const transport = new WebStandardStreamableHTTPServerTransport({sessionIdGenerator:undefined,enableJsonResponse:true});
  await server.connect(transport);
  try { return await transport.handleRequest(request); } finally { await server.close(); }
}
