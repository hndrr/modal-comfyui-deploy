import {useEffect,useId,useRef,useState,type ReactNode} from "react";
import {H3_AUDIO,H3_GPUS,H3_MAX_REFS,H3_PRESETS,H3_QUANT_DIT,H3_QUANT_TEXT,H3_QUANT_VAE_VIDEO_DEC,H3_SAMPLERS,UPSCALE_MODELS} from "../src/h3-options.ts";

// Forms for the dedicated Tela (generate_h3) and VSR (upscale_video) workers.
// Studio passes a REST adapter, the MCP dashboard passes its tool-call adapter.
export type Input={filename:string;kind?:string};
export type InputPage={items?:Input[];next_offset?:number|null};
export type FormApi={
  /** One list_inputs page of up to 100 files, optionally of one kind. */
  listInputs(kind:string|undefined,offset:number):Promise<InputPage>;
  upload(file:File,progress:(percent:number)=>void):Promise<string>;
  submit(tool:"generate_h3"|"upscale_video",args:Record<string,unknown>):Promise<{prompt_id?:string}>;
};
export type UpscaleSource={source_prompt_id:string;output_index:number};
type Mode="fl2va"|"ref2va"|"image";
const PRESETS:Record<Mode,readonly (typeof H3_PRESETS)[number][]>={fl2va:["fl2va_turbo8"],ref2va:["ref2va_pika6","viggle_remake_swap","viggle_remake_edit"],image:["image_pdd6"]};
const MODE_LABEL:Record<Mode,string>={fl2va:"動画（T2V・I2V・最初と最後のフレーム）",ref2va:"動画（参照素材・Viggle Remake）",image:"静止画"};
const PRESET_LABEL:Record<string,string>={viggle_remake_swap:"viggle_remake_swap（人物の差し替え）",viggle_remake_edit:"viggle_remake_edit（動画の編集）"};
// Fields with hints are taller; keep labels on one line across the row.
const TOP={alignItems:"start"} as const;
// Even vertical rhythm between the form's blocks; buttons keep their natural width.
const FORM={display:"grid",gap:12} as const, START={justifySelf:"start"} as const;
const errorText=(e:unknown)=>e instanceof Error?e.message:String(e);

/** Keeps one request_id per distinct submission, so pressing again after a lost reply never renders twice. */
function useRequestIds(){
  const ids=useRef(new Map<string,string>());
  return {
    id:(args:Record<string,unknown>)=>{const key=JSON.stringify(args);if(!ids.current.has(key))ids.current.set(key,crypto.randomUUID());return ids.current.get(key)!},
    done:(args:Record<string,unknown>)=>ids.current.delete(JSON.stringify(args)),
  };
}

/** Every input file (of one kind), following list_inputs pages. */
function useInputs(api:FormApi,kind?:string){
  const [inputs,setInputs]=useState<Input[]>([]),[error,setError]=useState(""),latest=useRef(0);
  async function reload(){
    // Only the newest listing may update state; an older, slower one would drop new uploads.
    const run=++latest.current;
    try{
      const all:Input[]=[];
      for(let offset:number|null|undefined=0;offset!=null;){const page=await api.listInputs(kind,offset);all.push(...page.items??[]);offset=page.next_offset}
      if(run===latest.current){setInputs(all);setError("")}
    }catch(e){if(run===latest.current)setError(errorText(e))}
  }
  useEffect(()=>{void reload()},[]);
  return {inputs,error,reload};
}

/** Counts uploads in flight, so a form never submits before its chosen files exist. */
function useUploads(){
  const [count,setCount]=useState(0);
  return {busy:count>0,track:(on:boolean)=>setCount(n=>n+(on?1:-1))};
}

function Field({label,children,hint}:{label:string;children:ReactNode;hint?:string}){
  return <label className="field"><span>{label}</span>{children}{hint&&<small>{hint}</small>}</label>;
}

const KIND_LABEL:Record<string,string>={"image/*":"画像","video/*":"動画","audio/*":"音声"};

/** An input file uploaded from this device (button or drop), or chosen from saved split inputs. */
function InputPicker({label,value,onChange,inputs,api,onUploaded,onBusy,accept,onRemove,removeDisabled}:{label:string;value:string;onChange:(v:string)=>void;inputs:Input[];api:FormApi;onUploaded:()=>void;onBusy:(on:boolean)=>void;accept:string;onRemove?:()=>void;removeDisabled?:boolean}){
  const [upload,setUpload]=useState<{name:string;percent:number}|null>(null),[error,setError]=useState(""),[done,setDone]=useState("");
  const [over,setOver]=useState(false),file=useRef<HTMLInputElement>(null),id=useId();
  // A picker removed by a mode or source switch must not write its finished upload into the form.
  const mounted=useRef(true);
  useEffect(()=>{mounted.current=true;return()=>{mounted.current=false}},[]);
  const options=inputs.some(i=>i.filename===value)||!value?inputs:[{filename:value},...inputs];
  const kinds=accept.split(",").map(a=>KIND_LABEL[a]).join("・");
  async function start(f:File|undefined){
    if(!f||upload)return;setError("");setDone("");
    // Drops skip the file dialog's accept filter.
    if(f.type && f.type!=="application/octet-stream" && !accept.split(",").some(a=>f.type.startsWith(a.replace("*",""))))return setError(`${kinds}のファイルを選んでください。`);
    setUpload({name:f.name,percent:0});onBusy(true);
    try{const name=await api.upload(f,percent=>setUpload({name:f.name,percent}));if(mounted.current){onChange(name);setDone(name)}onUploaded()}
    catch(e){if(mounted.current)setError(errorText(e))}finally{if(mounted.current)setUpload(null);onBusy(false)}
  }
  return <div className="field" role="group" aria-labelledby={id+"-label"}>
    <div className="input-slot-head"><span id={id+"-label"}>{label}</span>
      {onRemove&&<button type="button" disabled={removeDisabled} onClick={onRemove}>削除</button>}</div>
    <div className={"input-slot"+(over?" over":"")+(value?" filled":"")}
      onDragOver={e=>{e.preventDefault();setOver(true)}} onDragLeave={()=>setOver(false)}
      onDrop={e=>{e.preventDefault();setOver(false);void start(e.dataTransfer.files[0])}}>
      <input ref={file} type="file" accept={accept} hidden onChange={e=>{void start(e.target.files?.[0]);e.target.value=""}}/>
      {upload?<div className="upload-progress" role="status"><progress max={100} value={upload.percent}/>
          <span>{upload.name} {upload.percent===0?"のアップロードを準備中…":`をアップロード中 ${upload.percent}%`}</span></div>
        :<div className="input-slot-upload"><button type="button" data-variant="upload" onClick={()=>file.current?.click()}>端末から{kinds}をアップロード</button>
          <small>またはここにドロップ（256 MiBまで）</small></div>}
      <label className="input-slot-saved" htmlFor={id}><small>保存済みの入力素材から選ぶ</small>
        <select id={id} value={value} onChange={e=>{onChange(e.target.value);setDone("");setError("")}} disabled={!!upload}>
          <option value="">選択しない</option>{options.map(i=><option key={i.filename} value={i.filename}>{i.filename}</option>)}
        </select></label>
      {done&&done===value&&<small className="input-slot-done" role="status">アップロードして選択しました: {done}</small>}
      {error&&<small className="input-slot-error" role="alert">{error}</small>}
    </div></div>;
}

function Result({result}:{result?:{tone:"ok"|"error";text:string}}){
  return result?<p className="msg" data-tone={result.tone} role={result.tone==="error"?"alert":"status"}>{result.text}</p>:null;
}

export function H3Form({api,onSubmitted}:{api:FormApi;onSubmitted:(promptId:string)=>void}){
  const {inputs,error,reload}=useInputs(api),requests=useRequestIds(),uploads=useUploads();
  const [mode,setMode]=useState<Mode>("fl2va"),[preset,setPreset]=useState<string>("fl2va_turbo8");
  const [prompt,setPrompt]=useState(""),[negative,setNegative]=useState("");
  const [size,setSize]=useState("832x480"),[frames,setFrames]=useState("73"),[seed,setSeed]=useState("-1");
  const [audio,setAudio]=useState(""),[format,setFormat]=useState(""),[gpu,setGpu]=useState("auto");
  const [first,setFirst]=useState(""),[last,setLast]=useState(""),[refs,setRefs]=useState<string[]>([""]);
  const [gpuLimit,setGpuLimit]=useState("");
  const [windowFrames,setWindowFrames]=useState(""),[windowBlend,setWindowBlend]=useState("");
  const [pins,setPins]=useState(""),[until,setUntil]=useState("");
  const [canvas,setCanvas]=useState(""),[mask,setMask]=useState(""),[denoise,setDenoise]=useState("");
  const [facefix,setFacefix]=useState(false),[refmods,setRefmods]=useState("");
  const [steps,setSteps]=useState(""),[cfg,setCfg]=useState(""),[sampler,setSampler]=useState(""),[shift,setShift]=useState("");
  const [dit,setDit]=useState(""),[vae,setVae]=useState(""),[text,setText]=useState(""),[checkpoint,setCheckpoint]=useState("");
  const [busy,setBusy]=useState(false),[result,setResult]=useState<{tone:"ok"|"error";text:string}>();
  const remake=preset.startsWith("viggle_remake_");
  function changeMode(next:Mode){
    setMode(next);setPreset(PRESETS[next][0]);setFrames(next==="image"?"1":"73");setFormat("");
    setCanvas("");setMask("");setDenoise("");setFacefix(false);
  }
  function build(){
    const args:Record<string,unknown>={mode,prompt};
    const number=(v:string)=>v.trim()===""?undefined:Number(v);
    const set=(key:string,value:unknown)=>{if(value!==undefined&&value!=="")args[key]=value};
    set("preset",preset);set("prompt_neg",negative.trim());set("size",size.trim());set("frames",number(frames));set("seed",number(seed));
    set("output_format",format);if(gpu!=="auto")set("gpu",gpu);
    set("gpu_limit",number(gpuLimit));
    if(mode!=="image"){
      set("audio",audio);set("window_frames",number(windowFrames));set("window_blend",windowBlend.trim());
    }
    if(mode==="fl2va"){set("first_frame",first);set("last_frame",last)}
    if(canvas){
      args.canvas=canvas;set("denoise",number(denoise));set("mask",mask);
      if(mask&&facefix)args.facefix=true;
    }
    const refmodFiles=refmods.split("\n").map(name=>name.trim()).filter(Boolean);
    if(refmodFiles.length)args.refmods=refmodFiles;
    if(mode==="ref2va"){
      const files=refs.filter(Boolean);if(files.length)args.refs=files;
      const list=pins.split(/[\s,]+/).filter(Boolean).map(Number);if(list.length)args.pins=list;
      set("keyframe_until",number(until));
    }
    set("steps",number(steps));set("cfg",number(cfg));set("sampler",sampler);set("shift",shift.trim());set("checkpoint",checkpoint.trim());
    // The video VAE setting is kept while switching modes, but stills must not send it.
    const quant=Object.fromEntries(Object.entries({dit,vae_video_dec:mode==="image"?"":vae,text}).filter(([,v])=>v));
    if(Object.keys(quant).length)args.quant=quant;
    return args;
  }
  async function submit(){
    if(busy||uploads.busy)return;const args=build();
    if(!prompt.trim()){setResult({tone:"error",text:"プロンプトを入力してください。"});return}
    setBusy(true);setResult(undefined);
    try{
      const receipt=await api.submit("generate_h3",{...args,request_id:requests.id(args)});
      if(!receipt?.prompt_id)throw Error("受付結果を確認できません。もう一度押すと同じ依頼を確認します。");
      requests.done(args);setResult({tone:"ok",text:"受け付けました。"});onSubmitted(receipt.prompt_id);
    }catch(e){setResult({tone:"error",text:errorText(e)})}finally{setBusy(false)}
  }
  const picker=(label:string,value:string,onChange:(v:string)=>void,accept="image/*",onRemove?:()=>void)=>
    <InputPicker label={label} value={value} onChange={onChange} inputs={inputs.filter(i=>!i.kind||accept.split(",").includes(i.kind+"/*"))} api={api} onUploaded={reload} onBusy={uploads.track} accept={accept}
      onRemove={onRemove} removeDisabled={uploads.busy}/>;
  return <form className="panel" style={FORM} onSubmit={e=>{e.preventDefault();void submit()}}>
    <h2>H3 で生成（Tela）</h2>
    {error&&<p className="msg" data-tone="warn">入力素材の一覧を取得できません: {error}</p>}
    <div className="form-grid" style={TOP}>
      <Field label="モード"><select value={mode} onChange={e=>changeMode(e.target.value as Mode)}>
        {(Object.keys(MODE_LABEL) as Mode[]).map(m=><option key={m} value={m}>{MODE_LABEL[m]}</option>)}</select></Field>
      <Field label="プリセット"><select value={preset} onChange={e=>setPreset(e.target.value)}>
        {PRESETS[mode].map(p=><option key={p} value={p}>{PRESET_LABEL[p]??p}</option>)}<option value="">なし</option></select></Field>
    </div>
    <Field label="プロンプト"><textarea rows={4} value={prompt} onChange={e=>setPrompt(e.target.value)} maxLength={16384} required/></Field>
    <Field label="ネガティブプロンプト（任意）"><textarea rows={2} value={negative} onChange={e=>setNegative(e.target.value)} maxLength={8192}/></Field>
    {mode==="fl2va"&&<div className="form-grid" style={TOP}>{picker("最初のフレーム（任意）",first,setFirst)}{picker("最後のフレーム（任意）",last,setLast)}</div>}
    {mode==="ref2va"&&<>
      <small>{remake ? "ガイド動画を1本と、参照画像または RefMod を選びます。" : "動画は選んだ順に <Video 1>、<Video 2> としてプロンプトで指定できます。"}</small>
      {/* A finished upload writes to its row index, so rows stay put (削除 is disabled) while one is in flight. */}
      {refs.map((value,i)=><div key={i}>{picker(`参照素材 ${i+1}`,value,v=>setRefs(r=>r.map((x,j)=>j===i?v:x)),"image/*,video/*,audio/*",
        refs.length>1?()=>setRefs(r=>r.filter((_,j)=>j!==i)):undefined)}</div>)}
      {refs.length<(remake ? 9 : H3_MAX_REFS)&&<button type="button" style={START} onClick={()=>setRefs(r=>[...r,""])}>参照素材を追加</button>}
      <div className="form-grid" style={TOP}>
        <Field label="pins（任意）" hint="参照画像を固定する出力フレーム番号。0始まりで画像と同じ順に、例: 12, 60"><input value={pins} onChange={e=>setPins(e.target.value)} inputMode="numeric"/></Field>
        <Field label="keyframe_until（任意）" hint="0〜1。Viggle Remake の既定は 0.9、0 で最終ステップまで固定"><input type="number" min={0} max={1} step={0.05} value={until} onChange={e=>setUntil(e.target.value)}/></Field>
      </div></>}
    <div className="form-grid" style={TOP}>
      <Field label="解像度" hint="例: 832x480、0.92mp"><input value={size} onChange={e=>setSize(e.target.value)}/></Field>
      {mode!=="image"&&<Field label="フレーム数" hint="17k+5（22, 39, 73, 124 など）"><input type="number" min={5} max={719} value={frames} onChange={e=>setFrames(e.target.value)} list="h3-frames"/></Field>}
      <Field label="シード" hint="-1 でランダム"><input type="number" min={-1} value={seed} onChange={e=>setSeed(e.target.value)}/></Field>
      {mode!=="image"&&<Field label="音声"><select value={audio} onChange={e=>setAudio(e.target.value)}><option value="">既定</option>{H3_AUDIO.map(v=><option key={v}>{v}</option>)}</select></Field>}
      <Field label="出力形式"><select value={format} onChange={e=>setFormat(e.target.value)}><option value="">既定</option>
        {(mode==="image"?["png","jpg","webp"]:["mp4"]).map(v=><option key={v}>{v}</option>)}</select></Field>
      <Field label="GPU"><select value={gpu} onChange={e=>setGpu(e.target.value)}>{H3_GPUS.map(v=><option key={v}>{v}</option>)}</select></Field>
    </div>
    <datalist id="h3-frames">{[22,39,73,124,175,226].map(v=><option key={v} value={v}/>)}</datalist>
    <details key={mode}><summary>マスク編集・RefMod</summary><div className="form-grid" style={TOP}>
      {picker("編集する素材",canvas,setCanvas,mode==="image"?"image/*,video/*":"video/*")}
      {canvas&&<>
        {picker("マスク（白い部分を編集）",mask,setMask,"image/*,video/*")}
        <Field label="編集の強さ" hint="0 より大きく 1 以下。小さいほど元の絵を残します">
          <input type="number" min={0} max={1} step="any" value={denoise} onChange={e=>setDenoise(e.target.value)}
            ref={input=>{
              if (!input) return;
              const value = input.valueAsNumber;
              input.setCustomValidity(value <= 0 || value > 1 ? "編集の強さは 0 より大きく 1 以下で指定してください。" : "");
            }}/>
        </Field>
        {mask&&<label><input type="checkbox" checked={facefix} onChange={e=>setFacefix(e.target.checked)}/> FaceFix（マスク領域を拡大して補正）</label>}
      </>}
      <Field label="RefMod" hint="refmods/ 以下の .safetensors を1行に1つ"><textarea rows={2} value={refmods} onChange={e=>setRefmods(e.target.value)}/></Field>
    </div></details>
    <details><summary>詳細設定</summary><div className="form-grid" style={TOP}>
      <Field label="steps"><input type="number" min={1} max={100} value={steps} onChange={e=>setSteps(e.target.value)}/></Field>
      <Field label="cfg"><input type="number" min={1} max={20} step={0.1} value={cfg} onChange={e=>setCfg(e.target.value)}/></Field>
      <Field label="sampler"><select value={sampler} onChange={e=>setSampler(e.target.value)}><option value="">既定</option>{H3_SAMPLERS.map(v=><option key={v}>{v}</option>)}</select></Field>
      <Field label="shift" hint="例: 6/3"><input value={shift} onChange={e=>setShift(e.target.value)}/></Field>
      <Field label="quant.dit"><select value={dit} onChange={e=>setDit(e.target.value)}><option value="">既定</option>{H3_QUANT_DIT.map(v=><option key={v}>{v}</option>)}</select></Field>
      {mode!=="image"&&<Field label="quant.vae_video_dec" hint="int4 は L40S で実行"><select value={vae} onChange={e=>setVae(e.target.value)}><option value="">既定</option>{H3_QUANT_VAE_VIDEO_DEC.map(v=><option key={v}>{v}</option>)}</select></Field>}
      <Field label="GPU 稼働率の目安（%）" hint="10〜100。低くすると生成に時間がかかります"><input type="number" min={10} max={100} placeholder="100" value={gpuLimit} onChange={e=>setGpuLimit(e.target.value)}/></Field>
      {mode!=="image"&&<>
        <Field label="ウィンドウのフレーム数"><input type="number" min={22} max={362} value={windowFrames} onChange={e=>setWindowFrames(e.target.value)}/></Field>
        <Field label="ウィンドウの合成方法" hint="例: warmup:2:5。各区間を2ステップずつ生成し、5フレームを引き継ぎます"><input value={windowBlend} onChange={e=>setWindowBlend(e.target.value)}/></Field>
      </>}
      <Field label="quant.text" hint="既定は int8。nvfp4 と nvfp4a8 は RTX-PRO-6000 専用"><select value={text} onChange={e=>setText(e.target.value)}><option value="">既定</option>{H3_QUANT_TEXT.map(v=><option key={v}>{v}</option>)}</select></Field>
      <Field label="checkpoint" hint="diffusion_models/ 以下の .safetensors"><input value={checkpoint} onChange={e=>setCheckpoint(e.target.value)}/></Field>
    </div></details>
    <div className="toolbar"><button type="submit" data-variant="primary" disabled={busy||uploads.busy}>{busy?"送信中…":uploads.busy?"アップロード中…":"生成する"}</button></div>
    <Result result={result}/>
  </form>;
}

export function UpscaleForm({api,source,onSubmitted}:{api:FormApi;source?:UpscaleSource;onSubmitted:(promptId:string)=>void}){
  const {inputs,error,reload}=useInputs(api,"video"),requests=useRequestIds(),uploads=useUploads();
  const [from,setFrom]=useState<"job"|"input">(source?"job":"input");
  const [promptId,setPromptId]=useState(source?.source_prompt_id??""),[index,setIndex]=useState(String(source?.output_index??0));
  const [filename,setFilename]=useState(""),[model,setModel]=useState<string>(UPSCALE_MODELS[0]);
  const [busy,setBusy]=useState(false),[result,setResult]=useState<{tone:"ok"|"error";text:string}>();
  useEffect(()=>{if(source){setFrom("job");setPromptId(source.source_prompt_id);setIndex(String(source.output_index))}},[source]);
  async function submit(){
    if(busy||uploads.busy)return;
    const args=from==="job"?{source_prompt_id:promptId.trim(),output_index:Number(index),model}:{filename,model};
    if(from==="job"?!promptId.trim():!filename){setResult({tone:"error",text:"元の動画を指定してください。"});return}
    setBusy(true);setResult(undefined);
    try{
      const receipt=await api.submit("upscale_video",{...args,request_id:requests.id(args)});
      if(!receipt?.prompt_id)throw Error("受付結果を確認できません。もう一度押すと同じ依頼を確認します。");
      requests.done(args);setResult({tone:"ok",text:"受け付けました。"});onSubmitted(receipt.prompt_id);
    }catch(e){setResult({tone:"error",text:errorText(e)})}finally{setBusy(false)}
  }
  return <form className="panel" style={FORM} onSubmit={e=>{e.preventDefault();void submit()}}>
    <h2>動画を縦横2倍に拡大（VSR）</h2>
    {error&&<p className="msg" data-tone="warn">入力素材の一覧を取得できません: {error}</p>}
    <div className="segmented" role="group" aria-label="元の動画" style={START}>
      <button type="button" aria-pressed={from==="job"} onClick={()=>setFrom("job")}>ジョブの出力</button>
      <button type="button" aria-pressed={from==="input"} onClick={()=>setFrom("input")}>手元の動画・入力素材</button>
    </div>
    <div className="form-grid" style={TOP}>
      {from==="job"?<>
        <Field label="元ジョブの prompt_id"><input value={promptId} onChange={e=>setPromptId(e.target.value)} spellCheck={false}/></Field>
        <Field label="出力の番号" hint="出力一覧の index（既定 0）"><input type="number" min={0} value={index} onChange={e=>setIndex(e.target.value)}/></Field>
      </>:<InputPicker label="動画" value={filename} onChange={setFilename} inputs={inputs} api={api} onUploaded={reload} onBusy={uploads.track} accept="video/*"/>}
      <Field label="モデル"><select value={model} onChange={e=>setModel(e.target.value)}>
        <option value="flashvsr">FlashVSR+ Turbo（既定）</option><option value="seedvr2">SeedVR2 3B</option></select></Field>
    </div>
    <div className="toolbar"><button type="submit" data-variant="primary" disabled={busy||uploads.busy}>{busy?"送信中…":uploads.busy?"アップロード中…":"拡大する"}</button></div>
    <Result result={result}/>
  </form>;
}
