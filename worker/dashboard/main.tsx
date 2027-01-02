import {useEffect,useMemo,useRef,useState,useSyncExternalStore} from "react";
import {createRoot} from "react-dom/client";
import {Tabs,TabsList,TabsTab} from "@ui-sdk/react/tabs";
import {call,connect,getLaunch,openLink,payload,startingComfy,subscribe,type Section,type Args} from "./host";
import {Jobs,type JobsData,type Job} from "./jobs";
import {Assets,isDirectMedia,upload} from "./assets";
import {MusicForm} from "./music-form";
import {SdcppForm} from "./sdcpp-form";
import {H3Form,UpscaleForm,type FormApi,type ModelPage,type InputPage} from "./forms";
import {Workflows} from "./workflows";
import {Admin} from "./admin";
import {Facts,errorText} from "./facts";
import "./dashboard.css";

const labels={jobs:"ジョブ",generate:"生成",workflows:"ワークフロー",assets:"素材・出力",admin:"管理"};
const tool=window.splitDashboardConfig.tool;
function entry(args:Args):Section{
  if(tool==="open_split_dashboard")return Object.hasOwn(labels,String(args.section))?args.section as Section:"jobs";
  if(isDirectMedia(tool)||["inspect_media","reuse_output","list_inputs","list_outputs","upload_media"].includes(tool))return "assets";
  if(["get_workflow","save_workflow","get_job_workflow","create_workflow","visualize_workflow","calculate"].includes(tool))return "workflows";
  if(["enqueue_workflow","generate_h3","generate_magi2","generate_ideogram","generate_sdcpp","generate_music","upscale_video","queue","get_history","cancel_job","get_job_progress","get_modal_job_diagnostics"].includes(tool))return "jobs";
  return "admin";
}
const formApi:FormApi={
  listModels:(category,offset)=>call("list_models",{source:"storage",category,query:".safetensors",offset,limit:200}) as Promise<ModelPage>,
  inspectVideo:filename=>call("inspect_media",{filename}) as ReturnType<FormApi["inspectVideo"]>,
  listInputs:(kind,offset)=>call("list_inputs",{limit:100,offset,...(kind?{kind}:{})}) as Promise<InputPage>,
  upload:async(file,progress)=>{const r=await upload(file,progress);if(!r.filename)throw Error("アップロード結果を確認できません。");return r.filename},
  submit:(tool,args)=>call(tool,args) as Promise<{prompt_id?:string}>,
};
const CANCEL:Record<string,string>={cancel_requested:"中断を要求しました。実行中のノードが終わるまで処理が続くことがあります。",cancelled:"ジョブを中止しました。"};
/** A short summary of a tool reply opened directly from chat. */
function Receipt({tool,value}:{tool:string;value:unknown}){
  const o=value&&typeof value==="object"&&!Array.isArray(value)?value as Args:{};
  const name=typeof o.filename==="string"?o.filename:undefined;
  const line=typeof value==="string"?value
    :tool==="save_workflow"?(name?`保存しました: ${name}`:undefined)
    :tool==="reuse_output"||tool==="upload_media"?(name?`入力素材に追加しました: ${name}`:undefined)
    :tool==="cancel_job"&&typeof o.status==="string"?CANCEL[o.status]??`中止の応答時の状態: ${o.status}`
    :undefined;
  if(tool==="inspect_media")return <div className="panel"><h2>素材の情報</h2><Facts value={value}/></div>;
  return <>{line&&<p className="msg" data-tone="ok">{line}</p>}
    <details><summary>{line?"応答の詳細":"操作結果"}</summary><pre>{typeof value==="string"?value:JSON.stringify(value,null,2)}</pre></details></>;
}
const terminal=new Set(["completed","failed","cancelled","canceled","not_found"]);
function Workspace(){
  const launch=useSyncExternalStore(subscribe,getLaunch);
  const starting=startingComfy(launch.result);
  const initial=useMemo(()=>launch.result&&!starting?payload(launch.result):undefined,[launch.result,starting]), receipt=initial as Args|undefined;
  const first=entry(launch.args),[override,navigate]=useState<Section>(),section=override??first;
  const initialId=String(launch.args.prompt_id??receipt?.prompt_id??"").toLowerCase()||undefined;
  const [visited,visit]=useState<Section[]>([]);
  useEffect(()=>{visit(prev=>prev.includes(section)?prev:[...prev,section])},[section]);
  const [chosen,choose]=useState<string>(),[assetJob,out]=useState<string>(),[editJob,edit]=useState<string>(),[editRequest,requestEdit]=useState(0);
  const [jobs,setJobs]=useState<JobsData>({jobs:[],gpu:{containers:null}}),tracked=useRef<string[]>([]),closed=useRef(new Map<string,Job>());
  const [receivedAt,setReceivedAt]=useState(Date.now);
  const [generation,refresh]=useState(0),[err,setErr]=useState("");
  const [progressStatus,setProgressStatus]=useState<"loading"|"starting"|"idle">("loading");
  const [history,setHistory]=useState<Job[]>([]),[showHistory,openHistory]=useState(tool==="get_history");
  const usedHistory=useRef(false);
  const jobId=chosen??initialId;
  useEffect(()=>{
    if(section!=="jobs"||!launch.ready||!launch.result)return;
    let active=true,visible=false,epoch=0,timer:ReturnType<typeof setTimeout>;
    async function poll(){
      clearTimeout(timer);const run=++epoch;if(document.hidden||!visible)return;
      const ids=[...new Set([...(jobId&&!closed.current.has(jobId)?[jobId]:[]),...tracked.current])].slice(0,64);
      try{const data=await call("read_split_dashboard_jobs",{prompt_ids:ids}) as JobsData | {status:"starting"};
        if(!active||run!==epoch)return;
        if("status" in data && data.status==="starting"){
          setErr("");setProgressStatus("starting");
          timer=setTimeout(poll,2000);
          return;
        }
        if(!("jobs" in data) || !Array.isArray(data.jobs))throw Error("ジョブ一覧を読み取れません。");
        const live=data.jobs.filter(j=>!terminal.has(j.status));
        tracked.current=live.map(j=>j.prompt_id).slice(0,64);
        for(const j of data.jobs){
          if(terminal.has(j.status))closed.current.set(j.prompt_id,j);
          else closed.current.delete(j.prompt_id);
        }
        setErr("");setProgressStatus("idle");setJobs({...data,jobs:[...live,...closed.current.values()]});
        setReceivedAt(Date.now());
        timer=setTimeout(poll,live.length?5000:30000);
      }catch(e){if(active&&run===epoch){setProgressStatus("idle");setErr(errorText(e));timer=setTimeout(poll,5000)}}
    }
    const observer=new IntersectionObserver(([entry])=>{if(visible!==entry.isIntersecting){visible=entry.isIntersecting;void poll()}});
    observer.observe(document.getElementById("root")!);document.addEventListener("visibilitychange",poll);return()=>{active=false;observer.disconnect();clearTimeout(timer);document.removeEventListener("visibilitychange",poll)};
  },[section,launch.ready,!!launch.result,jobId,generation]);
  useEffect(()=>{if(!showHistory||!launch.ready||!launch.result||section!=="jobs")return;let active=true;
    const reuse=!usedHistory.current&&tool==="get_history"&&!launch.result.isError&&Array.isArray(receipt?.items);
    usedHistory.current=true;
    const existing=reuse?Promise.resolve(receipt):call("get_history",{action:"list",limit:64});
    void existing.then(r=>{if(active)setHistory(((r as {items:Job[]}).items??[]).map(j=>({...j,phase:"finished"})))}).catch(e=>{if(active)setErr(errorText(e))});
    return()=>{active=false};
  },[showHistory,launch.ready,section,launch.revision,generation]);
  const items=showHistory?{...jobs,jobs:[...jobs.jobs,...history.filter(j=>!jobs.jobs.some(row=>row.prompt_id===j.prompt_id))]}:jobs;
  const showJobs = progressStatus!=="starting" || items.jobs.length>0 || jobs.gpu.containers!==null;
  const approval=typeof receipt?.approval_url==="string"&&URL.canParse(receipt.approval_url)?new URL(receipt.approval_url):undefined;
  const ownerUrl=approval?.origin===window.splitDashboardConfig.browserOrigin&&approval.pathname.startsWith("/mcp-approvals/")?approval.href:undefined;
  const directReceipt=first===section&&!launch.result?.isError&&["reuse_output","upload_media","inspect_media","cancel_job","get_modal_job_diagnostics","save_workflow","calculate","visualize_workflow","create_workflow"].includes(tool);
  return <main className="app"><header className="app-header"><strong>ComfyUI Split</strong></header>
    <Tabs value={section} onValueChange={v=>{if(v)navigate(v)}}><TabsList aria-label="制作・管理"><>{(Object.keys(labels) as Section[]).map(s=><TabsTab key={s} value={s}>{labels[s]}</TabsTab>)}</></TabsList></Tabs>
    {launch.error&&<p className="msg" data-tone="error" role="alert">{launch.error}</p>}
    {starting&&<p className="msg" data-tone="info" role="status">ComfyUI の起動中です。操作はまだ実行されていません。少し待ってからチャットで同じ操作を再試行してください。</p>}
    {launch.result?.isError&&<p className="msg" data-tone="error" role="alert">{typeof initial==="string"?initial:initial!=null?JSON.stringify(initial):"ツールの呼び出しが失敗しました。"}</p>}
    {ownerUrl&&<div className="msg" data-tone="warn">外部サービスへの送信には本人の承認が必要です。 <button onClick={()=>void openLink(ownerUrl)}>承認内容を確認</button></div>}
    {directReceipt&&initial!=null&&<Receipt tool={tool} value={initial}/>}
    {!launch.ready||!launch.result?(!launch.error&&<p className="msg" data-tone="info" role="status">MCPに接続中…</p>):<>
      {section==="jobs"&&<>{showJobs&&<Jobs data={items} receivedAt={receivedAt} initialId={jobId} call={call} refresh={()=>refresh(n=>n+1)} onOutputs={id=>{choose(id);out(id);navigate("assets")}} onEdit={id=>{choose(id);edit(id);requestEdit(n=>n+1);navigate("workflows")}}/>}
        <div className="toolbar"><button onClick={()=>openHistory(!showHistory)}>{showHistory?"履歴を閉じる":"過去のジョブ"}</button>{progressStatus!=="idle"&&<span className="muted" role="status">{progressStatus==="starting"?"CPU起動中…":"進捗を取得中…"}</span>}</div>{err&&<p className="msg" data-tone="error" role="alert">{err}</p>}</>}
      {(section==="generate"||visited.includes("generate"))&&<div hidden={section!=="generate"}>
        <H3Form api={formApi} onSubmitted={id=>{choose(id);navigate("jobs")}}/><SdcppForm api={formApi} onSubmitted={id=>{choose(id);navigate("jobs")}}/><MusicForm api={formApi} onSubmitted={id=>{choose(id);navigate("jobs")}}/><UpscaleForm api={formApi} onSubmitted={id=>{choose(id);navigate("jobs")}}/></div>}
      {section==="assets"&&<Assets key={assetJob??"launch"} promptId={assetJob??initialId} tool={assetJob?"list_outputs":first==="assets"?tool:""} args={assetJob?{}:launch.args} initial={first==="assets"&&!assetJob?launch.result:undefined} onJob={id=>{choose(id);navigate("jobs")}}/>}
      {(section==="workflows"||visited.includes("workflows"))&&<div hidden={section!=="workflows"}><Workflows request={editRequest} promptId={editJob??(!launch.result.isError&&(tool==="get_job_workflow"||tool==="open_split_dashboard"&&first==="workflows")?initialId:undefined)} filename={!editJob&&!launch.result.isError&&typeof launch.args.filename==="string"&&tool==="get_workflow"?launch.args.filename:undefined}
        initial={!launch.result.isError&&first==="workflows"&&!editJob&&(tool==="get_workflow"&&["list","get"].includes(String(launch.args.action))||tool==="get_job_workflow"||tool==="create_workflow"&&["create","modify"].includes(String(launch.args.action)))?initial:undefined} onJob={id=>{choose(id);navigate("jobs")}}/></div>}
      {(section==="admin"||visited.includes("admin"))&&<div hidden={section!=="admin"}><Admin tool={first==="admin"?tool:""} args={first==="admin"?launch.args:{}} result={first==="admin"&&!starting?launch.result:undefined}/></div>}
    </>}
  </main>
}
const root=createRoot(document.getElementById("root")!);root.render(<Workspace/>);connect(()=>root.unmount());
