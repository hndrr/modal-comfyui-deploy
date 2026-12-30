import {App} from "@modelcontextprotocol/ext-apps";
import type {CallToolResult} from "@modelcontextprotocol/sdk/types.js";

export type Args = Record<string, unknown>;
export type Result = Pick<CallToolResult, "content"|"structuredContent"|"_meta"|"isError">;
export type Section = "jobs"|"generate"|"workflows"|"assets"|"admin";
interface LegacyHost {
  toolInput?: Args;
  toolOutput?: Args;
  toolResponseMetadata?: Args & {mcp_tool_result?:Result; call_tool_result?:Result};
  callTool?(name:string,args:Args):Promise<Result>;
  openExternal?(args:{href:string}):void;
  requestDisplayMode?(args:{mode:string}):Promise<unknown>;
}
declare global {
  interface Window {
    splitDashboardConfig:{tool:string;browserOrigin:string;linkBase?:string|null};
  }
}
const legacy = ():LegacyHost|undefined => (window as unknown as {openai?:LegacyHost}).openai;
const app = new App({name:"ComfyUI Split",version:"1.0.0"}, {availableDisplayModes:["inline","fullscreen"]});
const subscribers = new Set<() => void>();
type Launch = {args:Args; result?:Result; ready:boolean; revision:number; fullscreen:boolean; error?:string};
let state:Launch = {args:{},ready:false,revision:0,fullscreen:false};
let standard = false;
function update(patch:Partial<Launch>) {
  state = {...state,...patch};
  for (const fn of subscribers) fn();
}
export const getLaunch = () => state;
export function subscribe(fn:()=>void) { subscribers.add(fn); return ()=>{subscribers.delete(fn)} }
function acceptLegacy(host:LegacyHost | undefined) {
  if (!host || standard) return;
  const meta = host.toolResponseMetadata;
  const result = meta?.mcp_tool_result ?? meta?.call_tool_result ??
    (host.toolOutput ? {content:[],structuredContent:host.toolOutput,_meta:meta} : undefined);
  const ready=!!host.callTool || !!legacy()?.callTool;
  update({args:host.toolInput ?? state.args,ready,...(ready?{error:undefined}:{}),fullscreen:!!legacy()?.requestDisplayMode,
    ...(result ? {result,revision:state.revision+1} : {})});
}
export function connect(teardown:()=>void) {
  app.ontoolinput = p=>update({args:p.arguments ?? {}});
  app.ontoolresult = result=>update({result:result as Result,revision:state.revision+1});
  app.onhostcontextchanged = context=>{
    if (context.theme) document.documentElement.style.colorScheme = context.theme;
    if (context.availableDisplayModes) update({fullscreen:context.availableDisplayModes.includes("fullscreen")});
  };
  app.onteardown = async ()=>{teardown(); return {}};
  window.addEventListener("openai:set_globals",e=>acceptLegacy({...legacy(),...(e as CustomEvent).detail?.globals}));
  acceptLegacy(legacy());
  void app.connect().then(()=>{
    standard=true;
    const context = app.getHostContext();
    if (context?.theme) document.documentElement.style.colorScheme=context.theme;
    const ready=!!app.getHostCapabilities()?.serverTools || !!legacy()?.callTool;
    update({ready,error:ready?undefined:"このMCPホストはツール呼び出しに対応していません。",fullscreen:context?.availableDisplayModes?.includes("fullscreen") ?? false});
  }).catch(()=>{if (!legacy()?.callTool) update({error:"MCPホストに接続できません。チャットから画面を開き直してください。"})});
}
export function callRaw(name:string,args:Args={}):Promise<Result> {
  if (standard && app.getHostCapabilities()?.serverTools) return app.callServerTool({name,arguments:args}) as Promise<Result>;
  const host=legacy();
  if (host?.callTool) return host.callTool(name,args);
  return Promise.reject(Error("このホストではツールを呼び出せません。"));
}
export function payload(result:Result):unknown {
  if(result.structuredContent) return result.structuredContent;
  const text = result.content?.find(item=>item.type==="text")?.text;
  if (typeof text!=="string") return undefined;
  try{return JSON.parse(text)}catch{return text}
}
export function asDedicatedJob(r:Args) {
  if(typeof r.tool!=="string" || !r.tool || !r.arguments || typeof r.arguments!=="object" || Array.isArray(r.arguments))return null;
  return {
    tool:r.tool,
    note:typeof r.note==="string" && r.note ? r.note : "下の引数を使って専用ツールから再実行できます。",
    arguments:r.arguments as Args,
  };
}
export function startingComfy(result?:Result) {
  return !result?.isError && result?.structuredContent?.service==="comfyui" && result.structuredContent.status==="starting";
}
// Keep input metadata in this dashboard only. Never cache playback data or output links.
const inputPages=new Map<string,{expires:number,page:Promise<unknown>}>();
export function clearInputPages(){inputPages.clear()}
export async function call(name:string,args:Args={}):Promise<unknown> {
  if(name!=="list_inputs")return request(name,args);
  const key=JSON.stringify([args.kind,args.query??"",args.offset??0,args.limit??50]);
  const now=Date.now();
  for(const [id,entry] of inputPages)if(entry.expires<=now)inputPages.delete(id);
  const cached=inputPages.get(key);
  if(cached)return cached.page;
  const page=request(name,args).then(data=>{
    if(!Array.isArray((data as Args)?.items))throw Error("ファイル一覧の形式を確認できません。");
    return data;
  });
  inputPages.set(key,{expires:now+30_000,page});
  page.catch(()=>{
    if(inputPages.get(key)?.page===page)inputPages.delete(key);
  });
  return page;
}
async function request(name:string,args:Args):Promise<unknown> {
  let result=await callRaw(name,args);
  // Only the readiness probe ran. A lost receipt or a tool error must never trigger a resend.
  if(startingComfy(result)){
    await new Promise(resolve=>setTimeout(resolve,2000));
    result=await callRaw(name,args);
    if(startingComfy(result))throw Error("ComfyUI の起動中です。操作はまだ実行されていません。少し待ってから再試行してください。");
  }
  const data=payload(result);
  if(result.isError) throw Error(typeof data==="string"?data:JSON.stringify(data));
  if(name==="reuse_output" || (name==="upload_media" && (data as Args)?.complete===true))clearInputPages();
  return data;
}
export function openLink(url:string) {
  if(standard && app.getHostCapabilities()?.openLinks) return app.openLink({url});
  if(legacy()?.openExternal) return legacy()!.openExternal!({href:url});
  window.open(url,"_blank","noopener,noreferrer");
}
export function expand() {
  const mode = app.getHostContext()?.displayMode==="fullscreen" ? "inline" : "fullscreen";
  return standard ? app.requestDisplayMode({mode}) : legacy()?.requestDisplayMode?.({mode});
}
export function sendReview(params:Parameters<typeof app.sendMessage>[0]) {return app.sendMessage(params)}
export const supportsMessages=()=>standard && !!app.getHostCapabilities()?.message;
