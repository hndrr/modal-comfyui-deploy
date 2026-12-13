import {useEffect,useId,useRef,useState,type InputHTMLAttributes} from "react";
import {Button,Checkbox,ComboBox,Dialog,DialogTrigger,Disclosure,DisclosurePanel,DropZone,FieldError,FileTrigger,Form,Heading,Input,Label,ListBox,ListBoxItem,
  Popover,ProgressBar,Select,SelectValue,Text,TextArea,TextField,ToggleButton,ToggleButtonGroup,type DropZoneProps,type FileDropItem} from "react-aria-components";
import {H3_GPUS,H3_MAX_REFS,H3_PRESETS,H3_QUANT_DIT,H3_QUANT_TEXT,H3_QUANT_VAE_VIDEO_DEC,H3_SAMPLERS,UPSCALE_MODELS,upscaleArgs} from "../src/h3-options.ts";
import "./forms.css";

// Forms for the dedicated Tela (generate_h3) and VSR (upscale_video) workers, laid out as a prompt composer.
// Studio passes a REST adapter, the MCP dashboard passes its tool-call adapter.
export type Input={filename:string;kind?:string};
export type InputPage={items?:Input[];next_offset?:number|null};
export type ModelPage={models:string[];next_offset?:number|null};
const modelLabels={diffusion_models:"チェックポイント",refmods:"保存済みの参照素材（RefMod）",model_patches:"ControlNet",controlnet:"ControlNet",dials:"Steering Vector",latent_upscale_models:"3D-Conv モデル"};
type ModelCategory=keyof typeof modelLabels;
export type FormApi={
  listModels(category:ModelCategory,offset:number):Promise<ModelPage>;
  /** One list_inputs page of up to 100 files, optionally of one kind. */
  listInputs(kind:string|undefined,offset:number):Promise<InputPage>;
  upload(file:File,progress:(percent:number)=>void):Promise<string>;
  submit(tool:"generate_h3"|"generate_music"|"upscale_video",args:Record<string,unknown>):Promise<{prompt_id?:string}>;
  /** Rewrites a draft prompt (Studio only); the button is hidden without it. */
  enhance?(prompt:string,mode:string):Promise<string>;
};
export type UpscaleSource={source_prompt_id:string;output_index:number};
/** Called with the new prompt_id and a short description of the request (the prompt). */
export type Submitted=(promptId:string,summary:string,args?:H3Draft|import("./music-form").MusicArgs)=>void;
type Mode="fl2va"|"ref2va"|"image";
const PRESETS:Record<Mode,readonly (typeof H3_PRESETS)[number][]>={fl2va:["fl2va_turbo8","anyflow2_t2va"],ref2va:["ref2va_pika6","anyflow2_ref2va","viggle_remake_swap","viggle_remake_edit"],image:["image_pdd6"]};
const PRESET_LABEL:Record<(typeof H3_PRESETS)[number],string>={
  fl2va_turbo8:"Turbo · 8ステップ",ref2va_pika6:"Pika Flex · 6ステップ",image_pdd6:"PDD · 6ステップ",
  anyflow2_t2va:"AnyFlow 2.0 · 4ステップ",anyflow2_ref2va:"AnyFlow 2.0 · 4ステップ",
  viggle_remake_swap:"Viggle Remake · 人物を差し替え",viggle_remake_edit:"Viggle Remake · 動画を編集",
};
const FPS=24;
const secondsLabel=(frames:number)=>`${Number((frames/FPS).toFixed(2))} 秒`;
const VIDEO_LENGTHS=Array.from({length:43},(_,i)=>5+17*i);
const RESOLUTIONS=[
  ["832x480","横長 832 × 480"],["480x832","縦長 480 × 832"],["768x768","正方形 768 × 768"],
  ["1280x704","横長 1280 × 704"],["704x1280","縦長 704 × 1280"],
  ["pixels","幅と高さを選ぶ"],["mp","画素数で指定（MP）"],
] as const;
const DIMENSIONS=Array.from({length:121},(_,i)=>String(256+i*32));
const MODEL_CHECKPOINT:Record<Mode,string>={
  fl2va:"minimax_h3_fl2va_pruned_int8_convrot.safetensors",ref2va:"minimax_h3_ref2va_pruned_int8_convrot.safetensors",
  image:"minimax_h3_image_pruned_int8_convrot.safetensors",
};
const PRESET_CHECKPOINT:Record<string,string>={
  anyflow2_ref2va:"Minimax-h3_Singularity_ref2va_Pruned_v1.3_int8.safetensors",
  viggle_remake_swap:"viggle_remake_swap_pruned_int8_convrot.safetensors",
  viggle_remake_edit:"viggle_remake_edit_pruned_int8_convrot.safetensors",
};
const errorText=(e:unknown)=>e instanceof Error?e.message:String(e);

/** Keeps one request_id per distinct submission, so pressing again after a lost reply never renders twice. */
export function useRequestIds(){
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

  return {inputs,error,reload};
}

/** Counts uploads in flight, so a form never submits before its chosen files exist. */
function useUploads(){
  const [count,setCount]=useState(0);
  return {busy:count>0,track:(on:boolean)=>setCount(n=>n+(on?1:-1))};
}

type FieldProps={label:string;hint?:string;value:string;onChange:(v:string)=>void;rows?:number;maxLength?:number;validate?:(v:string)=>string|undefined}
  &Pick<InputHTMLAttributes<HTMLInputElement>,"type"|"min"|"max"|"step"|"inputMode"|"placeholder"|"spellCheck"|"list">;
function Field({label,hint,value,onChange,rows,maxLength,validate,...input}:FieldProps){
  return <TextField className="c-field" value={value} onChange={onChange} maxLength={maxLength} validate={validate}>
    <Label>{label}</Label>{rows?<TextArea rows={rows}/>:<Input {...input}/>}
    {hint&&<Text slot="description">{hint}</Text>}<FieldError className="c-error"/>
  </TextField>;
}

/** A Select over string values; "" (the worker's default) is a regular option. */
function Choice({label,value,onChange,options,pill}:{label:string;value:string;onChange:(v:string)=>void;options:readonly (string|readonly [string,string])[];pill?:boolean}){
  const key=(v:string)=>v||"(default)";
  const items=options.map(o=>typeof o==="string"?[o,o] as const:o);
  return <Select className={pill?"c-choice c-pill-choice":"c-choice c-field"} selectedKey={key(value)}
    onSelectionChange={k=>onChange(items.find(([v])=>key(v)===k)?.[0]??"")}>
    <Label className={pill?"c-sr":undefined}>{label}</Label>
    <Button className={pill?"c-pill":"c-select"}>{pill&&<span className="c-pill-key" aria-hidden>{label}</span>}<SelectValue/><Chevron/></Button>
    <Popover className="c-popover"><ListBox className="c-listbox">
      {items.map(([v,text])=><ListBoxItem key={key(v)} id={key(v)} textValue={text} className="c-option">{text}</ListBoxItem>)}
    </ListBox></Popover>
  </Select>;
}

/** File names come from the same saved-model inventory used by the dashboard. */
function ModelFiles({api,category,values,onChange,initial}:{api:FormApi;category:ModelCategory;values:string[];onChange:(files:string[])=>void;initial:string}){
  const [files,setFiles]=useState<string[]>([]),[status,setStatus]=useState("");
  const [unavailable,setUnavailable]=useState(false),[manual,setManual]=useState("");
  const [requested,requestFiles]=useState(false);
  useEffect(()=>{
    if(!requested)return;
    let active=true;setStatus("ファイルを読み込み中…");
    async function load(folder:ModelCategory){
      const names:string[]=[];
      for(let offset:number|null|undefined=0;offset!=null;){
        const page=await api.listModels(folder,offset);
        names.push(...page.models.filter(name=>name.toLowerCase().endsWith(".safetensors")));
        offset=page.next_offset;
      }
      return names;
    }
    // Either ControlNet directory may be absent on an existing Volume.
    const folders:ModelCategory[]=category==="model_patches"?["model_patches","controlnet"]:[category];
    void Promise.allSettled(folders.map(load)).then(results=>{
      if(!active)return;
      const names=[...new Set(results.flatMap(r=>r.status==="fulfilled"?r.value:[]))];
      const failed=results.every(r=>r.status==="rejected");
      setFiles(names);setUnavailable(failed);
      setStatus(failed?"ファイル一覧を取得できません。保存名でも指定できます。":names.length?"":"保存済みファイルはありません。");
    });
    return ()=>{active=false};
  },[api,category,requested]);
  const multi=category==="refmods"||category==="dials", label=modelLabels[category];
  const canAdd=!multi||values.length<(category==="dials"?16:9);
  return <div className="c-field">
    {!requested&&<Button className="c-button" onPress={()=>requestFiles(true)}>{label}一覧を取得（Modal CPU）</Button>}
    {canAdd&&<Choice label={label} value={multi||values[0]===initial?"":values[0]??""}
      options={[["",multi?(values.length?"追加する":"使用しない"):initial],...(multi?files.filter(f=>!values.includes(f)):[...new Set([...values,...files])].filter(f=>f!==initial))]}
      onChange={name=>onChange(multi?(name?[...values,name]:values):(name?[name]:[]))}/>}
    {multi&&values.map(name=><Button key={name} className="c-button" onPress={()=>onChange(values.filter(f=>f!==name))}>{name} を外す</Button>)}
    {status&&<small className="c-muted">{status}</small>}
    {(unavailable||category==="dials"||category==="model_patches"||category==="latent_upscale_models")&&canAdd&&<details className="c-inherited" open={unavailable}>
      <summary>ファイル名で指定</summary>
      <Field label={label+"のファイル名"} value={manual} onChange={setManual}/>
      <Button className="c-button" isDisabled={!manual.trim()||values.includes(manual.trim())}
        onPress={()=>{onChange(multi?[...values,manual.trim()]:[manual.trim()]);setManual("")}}>このファイルを使う</Button>
    </details>}
  </div>;
}

const Chevron=()=><svg className="c-chevron" viewBox="0 0 16 16" aria-hidden><path d="m4 6 4 4 4-4" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round"/></svg>;
const Plus=()=><svg viewBox="0 0 24 24" aria-hidden><path d="M12 5v14M5 12h14" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round"/></svg>;
const Sparkle=()=><svg viewBox="0 0 24 24" aria-hidden><path d="M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8zM19 15l.8 2.2L22 18l-2.2.8L19 21l-.8-2.2L16 18l2.2-.8z" fill="currentColor"/></svg>;
const Arrow=()=><svg viewBox="0 0 24 24" aria-hidden><path d="M12 19V5m-6 6 6-6 6 6" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"/></svg>;

const KIND_LABEL:Record<string,string>={"image/*":"画像","video/*":"動画","audio/*":"音声"};

/** An attachment tile: upload from this device (button or drop) or choose one of the saved split inputs. */
function InputPicker({label,value,onChange,inputs,api,onUploaded,onBusy,accept,onRemove,removeDisabled}:{label:string;value:string;onChange:(v:string)=>void;inputs:Input[];api:FormApi;onUploaded:()=>void;onBusy:(on:boolean)=>void;accept:string;onRemove?:()=>void;removeDisabled?:boolean}){
  const [upload,setUpload]=useState<{name:string;percent:number}|null>(null),[error,setError]=useState(""),[done,setDone]=useState("");
  const [open,setOpen]=useState(false),[preview,setPreview]=useState<{url:string;video:boolean;name:string}>();
  const triggerRef=useRef<HTMLButtonElement>(null),dialogId=useId();
  // A picker removed by a mode or source switch must not write its finished upload into the form.
  const mounted=useRef(true),inFlight=useRef(false);
  useEffect(()=>{mounted.current=true;return()=>{mounted.current=false}},[]);
  useEffect(()=>()=>{if(preview)URL.revokeObjectURL(preview.url)},[preview]);
  const options=inputs.some(i=>i.filename===value)||!value?inputs:[{filename:value},...inputs];
  const acceptedTypes=accept.split(",");
  const kinds=acceptedTypes.map(a=>KIND_LABEL[a]).join("・");
  if(acceptedTypes.includes("audio/*"))acceptedTypes.push("application/ogg");
  async function start(source:File|FileDropItem|undefined){
    if(!source||inFlight.current||!mounted.current)return;
    inFlight.current=true;onBusy(true);
    setUpload({name:source.name,percent:0});setError("");setDone("");setOpen(false);
    try{
      const f="getFile" in source?await source.getFile():source;
      if(!mounted.current)return;
      // Drops skip the file dialog's accept filter.
      if(f.type && f.type!=="application/octet-stream" && !acceptedTypes.includes(f.type) && !acceptedTypes.includes(f.type.split("/")[0]+"/*"))throw Error(`${kinds}のファイルを選んでください。`);
      const name=await api.upload(f,percent=>{if(mounted.current)setUpload({name:f.name,percent})});
      if(mounted.current){onChange(name);setDone(name);
        if(/^(image|video)\//.test(f.type))setPreview({url:URL.createObjectURL(f),video:f.type.startsWith("video/"),name})}
      onUploaded();
    }catch(e){if(mounted.current)setError(errorText(e))}finally{inFlight.current=false;if(mounted.current)setUpload(null);onBusy(false)}
  }
  const shown=preview?.name===value?preview:undefined;
  const dropProps:DropZoneProps={
    isDisabled:!!upload,"aria-label":`${label}（ファイルをドロップしてアップロード）`,
    onDrop:e=>{const item=e.items.find(i=>i.kind==="file");if(item?.kind==="file")void start(item)}
  };
  return <div className="c-attach" data-filled={value||undefined} data-busy={upload?true:undefined}>
    <DropZone className="c-attach-drop" {...dropProps}>
      <Button ref={triggerRef} className="c-attach-button" isDisabled={!!upload} onPress={()=>setOpen(true)}
        aria-haspopup="dialog" aria-expanded={open} aria-controls={open?dialogId:undefined}>
        <span className="c-attach-media">{shown?(shown.video?<video src={shown.url} muted playsInline preload="metadata"/>:<img src={shown.url} alt=""/>)
          :<span className="c-attach-icon"><Plus/></span>}</span>
        <span className="c-attach-text"><span className="c-attach-label">{label}</span>
          <span className="c-attach-name">{upload?(upload.percent===0?"準備中…":`アップロード中 ${upload.percent}%`):value||(acceptedTypes.length>1?kinds:`${kinds}を追加`)}</span></span>
      </Button>
    </DropZone>
    <Popover className="c-popover c-sheet" placement="top start" triggerRef={triggerRef} isOpen={open} onOpenChange={setOpen}>
      <Dialog className="c-dialog" id={dialogId} aria-label={label}>
        <Heading slot="title" className="c-dialog-title">{label}</Heading>
        <DropZone className="c-upload-zone" {...dropProps}>
          <FileTrigger acceptedFileTypes={acceptedTypes} onSelect={files=>void start(files?.[0])}>
            <Button className="c-button c-accent" isDisabled={!!upload}>端末から{kinds}をアップロード</Button>
          </FileTrigger>
          <Text className="c-muted">またはこの枠へドロップ（256 MiBまで）</Text>
        </DropZone>
        <Button className="c-button" isDisabled={!!upload} onPress={onUploaded}>保存済みの入力素材を取得（Modal CPU）</Button>
        <ComboBox className="c-field" selectedKey={value||null} menuTrigger="focus" isDisabled={!!upload}
          onSelectionChange={k=>{if(k!=null){onChange(String(k));setDone("");setError("");setOpen(false)}}}>
          <Label>保存済みの入力素材から選ぶ</Label>
          <div className="c-combo"><Input placeholder="ファイル名で絞り込む"/><Button className="c-combo-button"><Chevron/></Button></div>
          <Popover className="c-popover"><ListBox className="c-listbox" renderEmptyState={()=><p className="c-muted c-empty">該当する素材はありません。</p>}>
            {options.map(i=><ListBoxItem key={i.filename} id={i.filename} textValue={i.filename} className="c-option">{i.filename}</ListBoxItem>)}
          </ListBox></Popover>
        </ComboBox>
        {value&&<Button className="c-button" isDisabled={!!upload} onPress={()=>{onChange("");setDone("");setOpen(false)}}>選択を解除</Button>}
      </Dialog>
    </Popover>
    {upload&&<ProgressBar className="c-attach-progress" value={upload.percent} aria-label={`${upload.name}のアップロード`}>
      {({percentage})=><span style={{width:`${percentage}%`}}/>}</ProgressBar>}
    {onRemove&&<Button className="c-attach-remove" aria-label={`${label}を削除`} isDisabled={removeDisabled} onPress={onRemove}>×</Button>}
    <span className="c-sr" role="status">{done&&done===value?`アップロードして選択しました: ${done}`:""}</span>
    {error&&<small className="c-attach-error" role="alert">{error}</small>}
  </div>;
}

function Result({result}:{result?:{tone:"ok"|"error";text:string}}){
  return result?<p className="c-result" data-tone={result.tone} role={result.tone==="error"?"alert":"status"}>{result.text}</p>:null;
}

function Submit({busy,uploading,enhancing=false,label}:{busy:boolean;uploading:boolean;enhancing?:boolean;label:string}){
  return <Button type="submit" className="c-submit" isDisabled={busy||uploading||enhancing}>
    <span>{busy?"送信中…":uploading?"アップロード中…":label}</span><Arrow/></Button>;
}

// Normalized settings without individual form controls are kept until the preset changes.
const EXTRA_KEYS=["loras","knots","ref_cache","step_cache","step_cache_thresh","cuda_graph","window_overlap","window_rope",
  "crf","spark","dwd_adapter","diff_diffusion"] as const;
type ExtraSettings=Partial<Record<typeof EXTRA_KEYS[number],unknown>>;
type Reference={filename:string;size?:string;prompt_only?:boolean};
type Dial={name:string;strength?:number;hold?:boolean};
type Control={name:string;control:string;strength?:number;start?:number;end?:number};
type Lift={name:string;size?:string;scale?:number;stage1_steps?:number;stage2_steps?:number;split?:number;denoise?:number};
type RefMod={name:string;strength?:number;copies?:number};
type Mask=string|{filename:string;invert?:boolean;grow?:number;feather?:number};
export type H3Draft=ExtraSettings & {mode:Mode;preset?:string;prompt:string;prompt_neg?:string;size?:string;width?:number;height?:number;
  frames:number;seed:number;audio?:string;audio_window?:{start_ms:number;end_ms:number};output_format:string;gpu?:string;gpu_limit?:number;first_frame?:string;last_frame?:string;
  refs?:(string|Reference)[];pins?:(number|null)[];canvas?:string;mask?:Mask;denoise?:number;facefix?:boolean;
  controlnet?:Control;dials?:Dial[];spark_reblock_reuse?:boolean;latent_upscaler?:Lift;
  stop_after_step?:number;resume_step?:number;resume_from?:string;resume_lifted?:boolean;
  refmods?:RefMod[];steps?:number;cfg?:number;sampler?:string;shift?:string;quant?:Record<string,string>;checkpoint?:string;
  window_frames?:number;window_blend?:string;keyframe_until?:number};
export function H3Form({api,onSubmitted,compact=false,source}:{api:FormApi;onSubmitted:Submitted;compact?:boolean;source?:H3Draft|{sound:string}}){
  const [attached,showAttachments]=useState(false),[attachmentKey,rekey]=useState(0);
  const [expanded,setExpanded]=useState(false);
  const currentSource=useRef(source);
  const {inputs,error,reload}=useInputs(api),requests=useRequestIds(),uploads=useUploads();
  const [mode,setMode]=useState<Mode>("fl2va"),[preset,setPreset]=useState<string>("fl2va_turbo8");
  const [prompt,setPrompt]=useState(""),[negative,setNegative]=useState("");
  const [resolution,setResolution]=useState("832x480"),[width,setWidth]=useState("832"),[height,setHeight]=useState("480"),[mp,setMp]=useState("0.92");
  const size=resolution==="pixels"?`${width}x${height}`:resolution==="mp"?`${Number(mp)}mp`:resolution;
  const [videoFrames,setVideoFrames]=useState("73"),[seed,setSeed]=useState("-1");
  const frames=mode==="image"?1:Number(videoFrames);
  const [audioStart,setAudioStart]=useState("0"),[audioEnd,setAudioEnd]=useState("");
  const [audio,setAudio]=useState(""),[format,setFormat]=useState(""),[gpu,setGpu]=useState("auto");
  const [first,setFirst]=useState(""),[last,setLast]=useState(""),[refs,setRefs]=useState<(Reference&{pin:string})[]>([{filename:"",pin:""}]);
  const [gpuLimit,setGpuLimit]=useState("100");
  const [windowFrames,setWindowFrames]=useState(""),[windowBlend,setWindowBlend]=useState("");
  const [until,setUntil]=useState("0");
  const [warmup,setWarmup]=useState("2"),[carry,setCarry]=useState("5");
  const [shiftVideo,setShiftVideo]=useState("6"),[shiftAudio,setShiftAudio]=useState("3");
  const [canvas,setCanvas]=useState(""),[mask,setMask]=useState<Mask>(""),[denoise,setDenoise]=useState("1.0");
  const [facefix,setFacefix]=useState(false),[refmods,setRefmods]=useState<RefMod[]>([]);
  const [extra,setExtra]=useState<ExtraSettings>({});
  const [controlModel,setControlModel]=useState(""),[control,setControl]=useState("");
  const [strength,setStrength]=useState("1"),[start,setStart]=useState("0"),[end,setEnd]=useState("1");
  const [dials,setDials]=useState<{name:string;strength:string;hold:boolean}[]>([]);
  const [reblock,setReblock]=useState("");
  const [liftMode,setLiftMode]=useState(""),[liftModel,setLiftModel]=useState(""),[target,setTarget]=useState("2");
  const [stage1,setStage1]=useState("2"),[stage2,setStage2]=useState("1"),[sigma,setSigma]=useState(""),[refine,setRefine]=useState("0.3");
  const [resumeId,setResumeId]=useState(""),[manualStep,setManualStep]=useState("2"),[lifted,setLifted]=useState(false);
  const nativeLift=["lift","split","refine"].includes(liftMode),manualLift=liftMode==="stop"||liftMode==="resume";
  const [steps,setSteps]=useState(""),[cfg,setCfg]=useState("1.0"),[sampler,setSampler]=useState(""),[shift,setShift]=useState("");
  const [dit,setDit]=useState(""),[vae,setVae]=useState(""),[text,setText]=useState(""),[checkpoint,setCheckpoint]=useState("");
  const [busy,setBusy]=useState(false),[result,setResult]=useState<{tone:"ok"|"error";text:string}>();
  // The draft before the last enhancement, so it can be restored until the prompt is edited.
  const [enhancing,setEnhancing]=useState(false),[draft,setDraft]=useState<string>();
  const remake=preset.startsWith("viggle_remake_");
  const turbo=preset==="fl2va_turbo8",anyflow=preset.startsWith("anyflow2");
  const inheritedSteps=turbo?"8":anyflow?"4":"6";
  const modelSchedule=!!checkpoint&&!turbo&&!anyflow&&!remake;
  const stepLabel=modelSchedule?"ステップ数は重みファイルから取得":inheritedSteps+"ステップ";
  const inheritedSampler=turbo||anyflow||remake||mode==="image"?"euler":"lcm";
  const inheritedShift=turbo?"6/3":"12/3";
  const inheritedCheckpoint=PRESET_CHECKPOINT[preset]??MODEL_CHECKPOINT[mode];
  const referenceImages=refs.filter(ref=>/\.(png|jpe?g|webp|bmp)$/i.test(ref.filename));
  const referenceVideos=refs.filter(ref=>/\.(mp4|mov|mkv|webm|avi)$/i.test(ref.filename));
  const hasKeyframes=remake||!!first||!!last||referenceImages.some(ref=>ref.pin!=="");
  const gpuAuto=dit==="w4a4"||mode!=="image"&&vae==="int4"?"L40S":"RTX PRO 6000";
  function changePreset(next:string){
    if(next.startsWith("viggle_remake_"))setRefs(rows=>rows.map(r=>({...r,prompt_only:false})));
    setLiftMode("");setReblock("");setControlModel("");setControl("");setDials([]);
    setExtra({});setPreset(next);setSteps("");setCfg("1.0");setSampler("");setShift("");setCheckpoint("");setUntil(next.startsWith("viggle_remake_")?"0.9":"0");setAudio("");
  }
  useEffect(()=>{
    if(!source)return;
    currentSource.current=source;rekey(n=>n+1);setExpanded(false);
    setResult(undefined);setDraft(undefined);setEnhancing(false);
    if("sound" in source){
      if(mode==="image")changeMode("fl2va");
      const keep=refs.filter(r=>r.filename&&!/\.(wav|mp3|ogg|m4a|flac)$/i.test(r.filename));
      if(keep.length>=(mode==="ref2va"&&!remake?H3_MAX_REFS:9)){
        setResult({tone:"error",text:"音声を追加するには参照素材を1つ外してください。"});showAttachments(true);return;
      }
      setAudioStart("0");setAudioEnd("");
      setRefs([...keep,{filename:source.sound,pin:""}]);setAudio("forced");showAttachments(true);void reload();return;
    }
    const s=source;
    changeMode(s.mode);changePreset(s.preset??"");
    setExtra(Object.fromEntries(EXTRA_KEYS.filter(k=>s[k]!==undefined).map(k=>[k,s[k]])));
    setPrompt(s.prompt);setNegative(s.prompt_neg??"");setGpu(s.gpu??"auto");setFormat(s.output_format);
    setVideoFrames(String(s.mode==="image"?73:s.frames));setSeed("-1");
    setAudio(s.audio_window?"window":s.audio??"");
    setAudioStart(s.audio_window?String(s.audio_window.start_ms/1000):"0");
    setAudioEnd(s.audio_window?String(s.audio_window.end_ms/1000):"");
    setGpuLimit(String(s.gpu_limit??100));setFirst(s.first_frame??"");setLast(s.last_frame??"");
    const dims=s.size??(s.width?s.width+"x"+s.height:"832x480");
    if(dims.endsWith("mp")){setResolution("mp");setMp(dims.slice(0,-2))}
    else if(RESOLUTIONS.some(([v])=>v===dims))setResolution(dims);
    else{const [w,h]=dims.split("x");setResolution("pixels");setWidth(w);setHeight(h)}
    let pin=0;
    setRefs(s.refs?.length?s.refs.map(ref=>{
      const {filename,size,prompt_only}=typeof ref==="string"?{filename:ref}:ref;
      return {filename,size,prompt_only,pin:/\.(png|jpe?g|webp|bmp)$/i.test(filename)?String(s.pins?.[pin++]??""):""};
    }):[{filename:"",pin:""}]);
    setCanvas(s.canvas??"");setMask(s.mask??"");setDenoise(String(s.denoise??1));setFacefix(!!s.facefix);
    const cn=s.controlnet,lift=s.latent_upscaler;
    setControlModel(cn?.name??"");setControl(cn?.control??"");setStrength(String(cn?.strength??1));
    setStart(String(cn?.start??0));setEnd(String(cn?.end??1));
    setDials((s.dials??[]).map(d=>({name:d.name,strength:String(d.strength??1),hold:!!d.hold})));
    setReblock(s.spark_reblock_reuse===undefined?"":s.spark_reblock_reuse?"on":"off");
    setLiftMode(s.stop_after_step?"stop":s.resume_from?"resume":lift?.stage1_steps?"split":lift?.denoise?"refine":lift?"lift":"");
    setLiftModel(lift?.name??"");setTarget(lift?.size??String(lift?.scale??2));
    setStage1(String(lift?.stage1_steps??2));setStage2(String(lift?.stage2_steps??1));
    setSigma(String(lift?.split??""));setRefine(String(lift?.denoise??0.3));
    setManualStep(String(s.stop_after_step??s.resume_step??2));setResumeId(s.resume_from??"");setLifted(!!s.resume_lifted);
    setRefmods(s.refmods??[]);setSteps(String(s.steps??""));setCfg(String(s.cfg??1));setSampler(s.sampler??"");
    setDit(s.quant?.dit??"");setVae(s.quant?.vae_video_dec??"");setText(s.quant?.text??"");setCheckpoint(s.checkpoint??"");
    if(!s.shift||s.shift==="6/3"||s.shift==="12/3")setShift(s.shift??"");
    else{
      const [video,audio]=s.shift.split("/");
      setShift("custom");setShiftVideo(video);setShiftAudio(audio);
    }
    setUntil(String(s.keyframe_until??0));setWindowFrames(String(s.window_frames??""));
    const blend=s.window_blend??"";
    const [method,n,m]=blend.split(":");
    const pinCarry=method==="pin"&&n&&/^\d+$/.test(n);
    setWindowBlend(pinCarry?"pin-carry":method==="warmup"?"warmup":blend);
    setWarmup(method==="warmup"?n??"":"2");
    setCarry(pinCarry?n:method==="warmup"?m??"":"5");
    showAttachments(!!(s.refs?.length||s.first_frame||s.last_frame||s.canvas));
  },[source]);
  async function enhance(){
    if(!api.enhance||enhancing||busy||!prompt.trim())return;
    setEnhancing(true);setResult(undefined);
    try{
      const next=await api.enhance(prompt,mode);
      if(currentSource.current===source){setDraft(prompt);setPrompt(next)}
    }catch(e){if(currentSource.current===source)setResult({tone:"error",text:errorText(e)})}
    finally{if(currentSource.current===source)setEnhancing(false)}
  }
  function changeMode(next:Mode){
    if(next===mode)return;
    setMode(next);changePreset(PRESETS[next][0]);setExpanded(false);
    // Keep completed previews between video modes, but discard unfinished uploads on a switch.
    if(uploads.busy)rekey(n=>n+1);
    if(next==="image"||mode==="image"){setFormat("");setCanvas("");setMask("");setDenoise("1.0");setFacefix(false)}
  }
  function build(){
    const args:Record<string,unknown>={...extra,mode,prompt};
    if(!canvas||!mask)delete args.diff_diffusion;
    const number=(v:string)=>v.trim()===""?undefined:Number(v);
    const set=(key:string,value:unknown)=>{if(value!==undefined&&value!=="")args[key]=value};
    set("preset",preset);set("prompt_neg",negative.trim());set("size",size.trim());set("frames",frames);set("seed",number(seed));
    set("output_format",format);if(gpu!=="auto")set("gpu",gpu);
    set("gpu_limit",number(gpuLimit));
    if(mode!=="image"){
      set("first_frame",first);set("last_frame",last);
      set("audio",audio==="window"?"forced":audio);
      if(audio==="window")args.audio_window={start_ms:Math.round(Number(audioStart)*1000),end_ms:Math.round(Number(audioEnd)*1000)};
      set("window_frames",number(windowFrames));
      if(windowBlend==="warmup"){
        args.window_blend="warmup"+(warmup||carry?":"+(warmup||"auto"):"")+(carry?":"+carry:"");
      }else set("window_blend",windowBlend==="pin-carry"?"pin:"+carry:windowBlend);
    }
    if(canvas){
      args.canvas=canvas;set("denoise",number(denoise));set("mask",mask);
      if(mask&&facefix)args.facefix=true;
    }
    if(refmods.length)args.refmods=refmods;
    if(dials.length)args.dials=dials.map(d=>({...d,strength:Number(d.strength)}));
    if(mode!=="image"){
      if(controlModel)args.controlnet={name:controlModel,control,strength:Number(strength),start:Number(start),end:Number(end)};
      if(reblock)args.spark_reblock_reuse=reblock==="on";
      if(nativeLift){
        const lift:Lift={name:liftModel,...(/x/i.test(target)?{size:target.trim()}:{scale:Number(target)})};
        if(liftMode==="split"){
          lift.stage1_steps=Number(stage1);lift.stage2_steps=Number(stage2);
          if(sigma)lift.split=Number(sigma);
        }
        if(liftMode==="refine")lift.denoise=Number(refine);
        args.latent_upscaler=lift;
      }else if(liftMode==="stop")args.stop_after_step=Number(manualStep);
      else if(liftMode==="resume"){
        args.resume_from=resumeId.trim();args.resume_step=Number(manualStep);args.resume_lifted=lifted;
        // Tela reads the exact output dimensions from the latent, including external lifts.
        delete args.size;
      }
      const files=refs.filter(r=>r.filename).map(({filename,size,prompt_only})=>
        size||prompt_only?{filename,size,prompt_only:prompt_only||undefined}:filename);
      if(files.length)args.refs=files;
      const pins=referenceImages.map(ref=>ref.pin===""?null:Number(ref.pin));
      if(pins.some(pin=>pin!==null))args.pins=pins;
      if(remake||first||last||pins.some(pin=>pin!==null))set("keyframe_until",number(until));
    }
    set("steps",number(steps));set("cfg",number(cfg));set("sampler",sampler||inheritedSampler);set("shift",shift==="custom"?`${shiftVideo}/${shiftAudio}`:shift);set("checkpoint",checkpoint.trim());
    if(manualLift&&!steps&&!extra.knots&&!turbo)args.steps=Number(inheritedSteps);
    // The video VAE setting is kept while switching modes, but stills must not send it.
    const quant=Object.fromEntries(Object.entries({dit,vae_video_dec:mode==="image"?"":vae,text}).filter(([,v])=>v));
    if(Object.keys(quant).length)args.quant=quant;
    return args;
  }
  // The settings popover can be closed when the form is submitted.
  const denoiseError=(v:string)=>canvas&&!(Number(v)>0&&Number(v)<=1)?"編集の強さは 0 より大きく 1 以下で指定してください。":undefined;
  // Numeric controls live in a popover outside the form. Validate them again at submission.
  function validateSettings(){
    const inRange=(s:string,min:number,max:number,integer=false)=>s.trim()!==""&&Number(s)>=min&&Number(s)<=max&&(!integer||Number.isInteger(Number(s)));
    if(!inRange(seed,-1,4294967295,true))return "シード値は 0〜4294967295 の整数で指定してください。";
    if(!inRange(cfg,1,20))return "プロンプトの強さは 1〜20 で指定してください。";
    if(!inRange(gpuLimit,10,100,true))return "GPU 稼働率は 10〜100 の整数で指定してください。";
    if(shift==="custom"&&![shiftVideo,shiftAudio].every(v=>/^\d+(?:\.\d+)?$/.test(v)))return "シフトには 0 以上の数値を指定してください。";
    if(dials.some(d=>!d.strength.trim()||!Number.isFinite(Number(d.strength))))return "Steering Vector の強さを入力してください。";
    if(mode!=="image"){
      if(controlModel){
        if(!control)return "ControlNet に使う画像か動画を選んでください。";
        if(canvas||windowFrames||dit&&dit!=="int8"&&dit!=="bf16")return "ControlNet は編集元と区間分割を外し、DiT は INT8 か BF16 にしてください。";
        if(!inRange(strength,0,Number.MAX_VALUE)||!inRange(start,0,1)||!inRange(end,Number(start),1))return "ControlNet の強さは 0 以上、適用範囲は 0 ≦ 開始 ≦ 終了 ≦ 1 で指定してください。";
      }
      if(nativeLift){
        if(!liftModel)return "3D-Conv モデルを選んでください。";
        if(remake||audio==="window")return "潜在拡大は Viggle Remake や音声の区間指定とは併用できません。";
        if(!/^\d+[xX]\d+$/.test(target.trim())&&!(Number(target)>0&&Number(target)<=4))return "拡大倍率か出力サイズ（例 1664x960）を指定してください。";
        if(liftMode==="split"){
          const total=Number(stage1)+Number(stage2);
          if(![stage1,stage2].every(v=>inRange(v,1,99,true))||total>100||steps&&Number(steps)!==total)return "前半と後半の合計を生成ステップ数に合わせてください。";
          if(sigma&&!(Number(sigma)>0&&Number(sigma)<1))return "分割時の σ は 0 より大きく 1 未満で指定してください。";
        }
        if(liftMode==="refine"&&!(Number(refine)>0&&Number(refine)<=1))return "再生成の強さは 0 より大きく 1 以下で指定してください。";
      }
      if(manualLift){
        if(controlModel||canvas)return "途中保存と再開には、ControlNet と編集元を外してください。";
        if(!inRange(manualStep,1,Number(steps||inheritedSteps)-1,true))return "途中保存のステップは最終ステップより前にしてください。";
        if(liftMode==="resume"&&!resumeId.trim())return "途中保存したジョブの prompt_id を入力してください。";
      }
      if((audio==="forced"||audio==="window")&&referenceVideos.some(r=>r.prompt_only)&&!refs.some(r=>/\.(wav|mp3|ogg|m4a|flac)$/i.test(r.filename)))
        return "プロンプトの解釈だけに使う動画からは音声を固定できません。参照素材に音声ファイルを追加してください。";
      if(audio==="window"){
        if(![audioStart,audioEnd].every(v=>/^(?:\d+|\d*\.\d{1,3})$/.test(v)))return "音声の開始と終了を秒単位で、小数第3位まで指定してください。";
        if(Number(audioStart)>=Number(audioEnd)||Number(audioEnd)>frames/FPS)return "音声の終了は開始より後、動画の長さ以内にしてください。";
      }
      if(hasKeyframes&&!inRange(until,0,1))return "固定を解除するノイズレベルは 0〜1 で指定してください。";
      if(windowBlend==="warmup"&&warmup&&warmup!=="auto"&&!/^[1-9]\d{0,8}$/.test(warmup))return "先行生成のステップ数には正の整数を指定してください。";
      if((windowBlend==="pin-carry"||windowBlend==="warmup"&&carry&&carry!=="auto")&&!/^(?:[5-9]|[1-9]\d{1,8})$/.test(carry))return "引き継ぐフレーム数には 5 以上の整数を指定してください。";
      const pins=referenceImages.filter(r=>r.pin!=="").map(r=>Number(r.pin));
      if(first&&pins.includes(0)||last&&pins.includes(frames-1))return "最初・最後のフレームと参照画像の固定位置が重なっています。";
    }
  }
  async function submit(){
    if(busy||uploads.busy||enhancing)return;
    if(resolution==="mp"&&!(Number(mp)>=0.05&&Number(mp)<=20)){
      setResult({tone:"error",text:"画素数は 0.05〜20 MP で指定してください。"});return
    }
    if(mode!=="image"&&(mode==="fl2va"||remake)&&referenceVideos.length>1){
      setResult({tone:"error",text:"この組み合わせで使える参照動画は1本です。複数使う場合は Ref2VA の Pika Flex または AnyFlow を選んでください。"});return
    }
    const error=validateSettings();
    if(error){setResult({tone:"error",text:error});return}
    const args=build();
    if(!prompt.trim()){setResult({tone:"error",text:"プロンプトを入力してください。"});return}
    const invalid=denoiseError(denoise);if(invalid){setResult({tone:"error",text:invalid});return}
    setBusy(true);setResult(undefined);
    try{
      const receipt=await api.submit("generate_h3",{...args,request_id:requests.id(args)});
      if(!receipt?.prompt_id)throw Error("受付結果を確認できません。もう一度押すと同じ依頼を確認します。");
      requests.done(args);setResult({tone:"ok",text:"受け付けました。"});onSubmitted(receipt.prompt_id,prompt.trim(),args as H3Draft);
    }catch(e){setResult({tone:"error",text:errorText(e)})}finally{setBusy(false)}
  }
  const picker=(label:string,value:string,onChange:(v:string)=>void,accept="image/*",onRemove?:()=>void)=>
    <InputPicker label={label} value={value} onChange={onChange} inputs={inputs.filter(i=>!i.kind||accept.split(",").includes(i.kind+"/*"))} api={api} onUploaded={reload} onBusy={uploads.track} accept={accept}
      onRemove={onRemove} removeDisabled={uploads.busy}/>;
  const hasRefs=refs.some(ref=>ref.filename);
  const hasSecondary=mode==="fl2va"?hasRefs:!!(first||last);
  const frameInputs=<div key="frames" className="c-attach-slot">
    {picker("最初のフレーム",first,setFirst)}{picker("最後のフレーム",last,setLast)}
  </div>;
  // A finished upload writes to its row index, so rows stay put while one is in flight.
  const referenceInputs=<div key="refs" className="c-attach-slot">
    {refs.map((ref,i)=><div key={i} className="c-attach-slot">{picker(`参照素材 ${i+1}`,ref.filename,v=>setRefs(r=>r.map((x,j)=>j===i?{filename:v,pin:""}:x)),"image/*,video/*,audio/*",
      refs.length>1?()=>setRefs(r=>r.filter((_,j)=>j!==i)):undefined)}</div>)}
    {hasRefs&&refs.length<(mode==="ref2va"&&!remake?H3_MAX_REFS:9)&&<Button className="c-attach-add" onPress={()=>setRefs(r=>[...r,{filename:"",pin:""}])}><Plus/>参照素材を追加</Button>}
  </div>;
  const summary=[size.replace("x"," × "),mode!=="image"&&secondsLabel(frames),seed!=="-1"&&seed&&`seed ${seed}`].filter(Boolean).join(" · ");
  return <Form className={compact?"composer floating":"composer"} onSubmit={e=>{e.preventDefault();void submit()}}>
    <h2 className="c-title">H3 で生成（Tela）</h2>
    {compact?<Button className="attach-toggle" aria-label="参照素材を選択" aria-expanded={attached} onPress={()=>showAttachments(!attached)}>
      <Plus/>{((mode!=="image"&&(hasRefs||first||last))||canvas)&&<i/>}</Button>:<>
    <ToggleButtonGroup className="c-segmented" aria-label="作るもの" selectionMode="single" disallowEmptySelection
      selectedKeys={[mode==="image"?"image":"video"]} onSelectionChange={keys=>changeMode(keys.has("image")?"image":mode==="image"?"fl2va":mode)}>
      <ToggleButton className="c-segment" id="video">動画</ToggleButton><ToggleButton className="c-segment" id="image">画像</ToggleButton>
    </ToggleButtonGroup>
    <div className="c-grid">
      <Choice label="モデル" value={mode} onChange={v=>changeMode(v as Mode)}
        options={mode==="image"?[["image","H3 Image"]]:[["fl2va","FL2VA（参照動画は1本まで）"],["ref2va","Ref2VA（複数の参照動画に対応）"]]}/>
      <Choice label="プリセット" value={preset} onChange={changePreset} options={[...PRESETS[mode].map(p=>[p,PRESET_LABEL[p]] as const),["","追加のプリセットなし"]]}/>
    </div>
    <small className="c-muted c-note">{liftMode==="split"?`${stage1}+${stage2}ステップ`:steps?`${steps}ステップ`:stepLabel} · {sampler||inheritedSampler} · CFG {cfg}</small></>}
    {error&&<p className="c-result" data-tone="warn">入力素材の一覧を取得できません: {error}</p>}
    <div hidden={compact&&!attached}><div className={mode==="image"?"c-attachments":"c-attachments c-video-inputs"} key={mode==="image"?"image"+attachmentKey:attachmentKey}>
      {mode!=="image"&&<>
        {mode==="fl2va"?frameInputs:referenceInputs}
        {!hasSecondary&&<Button className="c-attach-add" aria-expanded={expanded} isDisabled={uploads.busy} onPress={()=>setExpanded(!expanded)}>
          {expanded?<Chevron/>:<Plus/>}{mode==="fl2va"?"参照素材":"開始・終了フレーム"}
        </Button>}
        {(expanded||hasSecondary)&&(mode==="fl2va"?referenceInputs:frameInputs)}
      </>}
      {picker("編集する素材",canvas,setCanvas,mode==="image"?"image/*,video/*":"video/*")}
      {canvas&&picker("マスク（白い部分を編集）",typeof mask==="string"?mask:mask.filename,setMask,"image/*,video/*")}
    </div>
    {mode==="ref2va"&&<small className="c-muted c-note">{remake ? "ガイド動画を1本と、参照画像または RefMod を選びます。" : "動画は選んだ順に <Video 1>、<Video 2> としてプロンプトで指定できます。"}</small>}
    </div>
    <TextField className="c-prompt" aria-label="プロンプト" isRequired value={prompt} onChange={v=>{setPrompt(v);setDraft(undefined)}} maxLength={16384} isDisabled={enhancing}>
      <TextArea rows={compact?1:3} placeholder={mode==="image"?"作りたい画像を説明してください":"作りたい映像を説明してください"}
        onKeyDown={e=>{if(e.key==="Enter"&&(e.metaKey||e.ctrlKey)){e.preventDefault();e.currentTarget.form?.requestSubmit()}}}/>
    </TextField>
    <div className="c-bar"><div className="c-pills">
      {compact?<>
        <Choice pill label="モデル" value={mode} onChange={v=>changeMode(v as Mode)} options={[["fl2va","H3 · FL2VA"],["ref2va","H3 · Ref2VA"],["image","H3 · 画像"]]}/>
        <Choice pill label="画質" value={preset} onChange={changePreset} options={[...PRESETS[mode].map(p=>[p,PRESET_LABEL[p].split(" · ")[0]] as const),["","標準"]]}/>
        {mode!=="image"&&<Choice pill label="長さ" value={videoFrames} onChange={v=>{setVideoFrames(v);setRefs(rows=>rows.map(r=>Number(r.pin)>=Number(v)?{...r,pin:""}:r))}}
          options={VIDEO_LENGTHS.map(f=>[String(f),secondsLabel(f)] as const)}/>}
        <Choice pill label="サイズ" value={resolution} onChange={setResolution} options={RESOLUTIONS.map(([v,label])=>[v,v.includes("x")&&v!=="pixels"?v.replace("x","×"):label] as const)}/>
      </>:<Choice pill label="GPU" value={gpu} onChange={setGpu} options={H3_GPUS.map(g=>[g,g==="auto"?`自動（${gpuAuto} 優先）`:g] as const)}/>}
      <DialogTrigger>
        <Button className="c-pill">{compact?"詳細":<><span className="c-pill-key">設定</span>{summary}</>}<Chevron/></Button>
        <Popover className="c-popover c-sheet c-settings" placement="top">
          <Dialog className="c-dialog" aria-label="生成の設定">
            <Heading slot="title" className="c-dialog-title">生成の設定</Heading>
            <div className="c-grid">
              {compact&&<Choice label="GPU" value={gpu} onChange={setGpu} options={H3_GPUS.map(g=>[g,g==="auto"?"自動（"+gpuAuto+" 優先）":g] as const)}/>}
              <Choice label="解像度" value={resolution} onChange={setResolution} options={RESOLUTIONS}/>
              {resolution==="pixels"&&<>
                <Choice label="幅（px）" value={width} onChange={setWidth} options={DIMENSIONS}/>
                <Choice label="高さ（px）" value={height} onChange={setHeight} options={DIMENSIONS}/>
              </>}
              {resolution==="mp"&&<Field label="画素数（MP）" type="number" min={0.05} max={20} step="any" value={mp} onChange={setMp}/>}
              {mode!=="image"&&<Choice label="動画の長さ（約）" value={videoFrames} onChange={v=>{
                setVideoFrames(v);setRefs(rows=>rows.map(r=>Number(r.pin)>=Number(v)?{...r,pin:""}:r));
              }} options={VIDEO_LENGTHS.map(f=>[String(f),secondsLabel(f)] as const)}/>}
              <Choice label="シード" value={seed==="-1"?"random":"fixed"} onChange={v=>setSeed(v==="random"?"-1":"0")}
                options={[["random","毎回ランダム"],["fixed","数値を固定"]]}/>
              {source&&"seed" in source&&source.seed>=0&&
                <Button className="c-button" onPress={()=>setSeed(String(source.seed))}>元のシード {source.seed} を使う</Button>}
              {seed!=="-1"&&<Field label="シード値" type="number" min={0} max={4294967295} value={seed} onChange={setSeed}/>}
              {mode!=="image"&&<Choice label="音声" value={audio||(remake?"forced":"generate")} onChange={setAudio}
                options={[["generate","音声を生成"],["forced","参照素材の音声を使う"],["window","指定区間だけ音声を固定"],["none","音声なし"]]}/>}
              <Choice label="出力形式" value={format||(mode==="image"?"png":"mp4")} onChange={setFormat}
                options={(mode==="image"?["png","jpg","webp"]:["mp4"]).map(f=>[f,f.toUpperCase()] as const)}/>
            </div>
            {mode!=="image"&&audio==="window"&&<>
              <div className="c-grid">
                <Field label="音声の開始（秒）" type="number" min={0} step={0.001} value={audioStart} onChange={setAudioStart}/>
                <Field label="音声の終了（秒）" type="number" min={0.001} step={0.001} placeholder={String(Math.floor(frames*1000/FPS)/1000)} value={audioEnd} onChange={setAudioEnd}/>
              </div>
              <small className="c-muted c-note">参照音声または参照動画の音を指定区間だけ残し、前後の音を生成します。</small>
            </>}
            <Field label="ネガティブプロンプト（任意）" rows={2} maxLength={8192} value={negative} onChange={setNegative}/>
            {mode!=="image"&&refs.map((ref,i)=>{
              const image=referenceImages.includes(ref);
              if(!image&&(remake||!referenceVideos.includes(ref)))return null;
              return <div className="c-grid" key={i}>
                <label className="c-field">
                  <span>参照{image?"画像":"動画"} {i+1} の使い方（{ref.filename}）</span>
                  <select className="c-select" value={ref.prompt_only?"prompt":ref.pin} onChange={e=>{
                    const value=e.target.value;
                    setRefs(rows=>rows.map((r,j)=>i===j?{...r,prompt_only:value==="prompt",pin:value==="prompt"?"":value}:r));
                  }}>
                    <option value="">{image?"固定しない":"通常の参照"}</option>
                    {!remake&&<option value="prompt">プロンプトの解釈のみ</option>}
                    {image&&Array.from({length:frames},(_,f)=><option key={f} value={f}
                      disabled={first!==""&&f===0||last!==""&&f===frames-1||referenceImages.some(r=>r!==ref&&r.pin===String(f))}>{secondsLabel(f)}に固定</option>)}
                  </select>
                </label>
                {image&&<Choice label={`参照画像 ${i+1} のサイズ`} value={ref.size??"match"}
                  onChange={v=>setRefs(rows=>rows.map((r,j)=>i===j?{...r,size:v==="match"?undefined:v}:r))}
                  options={[["match","出力に合わせる"],["max","短辺を最大 2048 px にする"],
                    ...ref.size&&!["match","max"].includes(ref.size)?[ref.size]:[]]}/>}
              </div>;
            })}
            {mode!=="image"&&hasKeyframes&&<Field label="キーフレームの固定を解除するノイズレベル"
              hint="0 は最後まで固定。値が大きいほど早く解除します。" type="number" min={0} max={1} step="any" placeholder={remake?"0.9":"0"} value={until} onChange={setUntil}/>}
            {canvas&&<div className="c-grid">
              <Field label="編集の強さ" hint="小さいほど元の絵を残します" placeholder="1.0" type="number" min={0} max={1} step="any" value={denoise} onChange={setDenoise} validate={denoiseError}/>
              {mask&&<Checkbox className="c-checkbox" isSelected={facefix} onChange={setFacefix}><span className="c-check" aria-hidden/>FaceFix（マスク領域を拡大して補正）</Checkbox>}
            </div>}
            <ModelFiles api={api} category="refmods" values={refmods.map(r=>r.name)}
              onChange={names=>setRefmods(names.map((name,i)=>refmods[i]?.name===name?refmods[i]:refmods.find(r=>r.name===name)??{name}))} initial=""/>
            {!!Object.keys(extra).length&&<details className="c-inherited">
              <summary>元の作品から引き継ぐ追加設定</summary>
              <p>モデルやプリセットを変更すると、以下の設定は解除されます。</p>
              <pre>{JSON.stringify(extra,null,2)}</pre>
              <Button className="c-button" onPress={()=>setExtra({})}>追加設定を外す</Button>
            </details>}
            <Disclosure className="c-disclosure">
              <Heading><Button slot="trigger" className="c-disclosure-trigger"><Chevron/>{mode==="image"?"Steering Vectors":"生成制御 · ControlNet / Steering Vectors"}</Button></Heading>
              <DisclosurePanel><div className="c-field">
                {mode!=="image"&&<>
                  <ModelFiles api={api} category="model_patches" initial="使用しない" values={controlModel?[controlModel]:[]} onChange={v=>setControlModel(v[0]??"")}/>
                  {controlModel&&<>
                    <div className="c-attachments"><InputPicker label="制御画像・動画" api={api} value={control} onChange={setControl} onUploaded={reload} onBusy={uploads.track}
                      inputs={inputs.filter(i=>i.kind!=="audio")} accept="image/*,video/*"/></div>
                    <div className="c-grid">
                      <Field label="ControlNet の強さ" type="number" min={0} step="any" value={strength} onChange={setStrength}/>
                      <Field label="適用開始（0〜1）" type="number" min={0} max={1} step="any" value={start} onChange={setStart}/>
                      <Field label="適用終了（0〜1）" type="number" min={0} max={1} step="any" value={end} onChange={setEnd}/>
                    </div>
                  </>}
                  {extra.spark!==false&&<Choice label="Spark のブロック順" value={reblock} onChange={setReblock}
                    options={[["","既定（再利用）"],["on","前のステップを再利用"],["off","毎ステップ計算"]]}/>}
                </>}
                <ModelFiles api={api} category="dials" initial="" values={dials.map(d=>d.name)}
                  onChange={names=>setDials(names.map(name=>dials.find(d=>d.name===name)??{name,strength:"1",hold:false}))}/>
                {dials.map((dial,i)=><div className="c-grid" key={dial.name}>
                  <Field label={dial.name+" の強さ"} type="number" step="any" value={dial.strength}
                    onChange={strength=>setDials(dials.map((d,n)=>i===n?{...d,strength}:d))}/>
                  <Checkbox className="c-checkbox" isSelected={dial.hold} onChange={hold=>setDials(dials.map((d,n)=>i===n?{...d,hold}:d))}>
                    <span className="c-check" aria-hidden/>この方向を固定</Checkbox>
                </div>)}
              </div></DisclosurePanel>
            </Disclosure>
            {mode!=="image"&&<Disclosure className="c-disclosure">
              <Heading><Button slot="trigger" className="c-disclosure-trigger"><Chevron/>高解像度生成 · 3D-Conv / SelfLift</Button></Heading>
              <DisclosurePanel><div className="c-field">
                <Choice label="潜在拡大と途中保存" value={liftMode} onChange={setLiftMode}
                  options={[["","使用しない"],["lift","3D-Conv で拡大"],["split","SelfLift · 自動で2段階生成"],["refine","拡大して再生成"],["stop","途中で保存"],["resume","途中から再開"]]}/>
                {nativeLift&&<>
                  <ModelFiles api={api} category="latent_upscale_models" initial="モデルを選択" values={liftModel?[liftModel]:[]} onChange={v=>setLiftModel(v[0]??"")}/>
                  <Field label="拡大倍率または出力サイズ" hint="例 2 または 1664x960（縦横とも32の倍数）" value={target} onChange={setTarget}/>
                  {liftMode==="split"&&<div className="c-grid">
                    <Field label="拡大前のステップ数" type="number" min={1} max={99} value={stage1} onChange={setStage1}/>
                    <Field label="拡大後のステップ数" type="number" min={1} max={99} value={stage2} onChange={setStage2}/>
                    <Field label="分割時の σ（任意）" type="number" step="any" placeholder="自動" value={sigma} onChange={setSigma}/>
                  </div>}
                  {liftMode==="refine"&&<Field label="再生成の強さ" type="number" min={0} max={1} step="any" value={refine} onChange={setRefine}/>}
                </>}
                {manualLift&&<>
                  <Field label="途中保存のステップ" type="number" min={1} max={99} value={manualStep} onChange={setManualStep}/>
                  {liftMode==="stop"?<small className="c-muted">映像と音声の途中データを非公開で保存します。完了後にジョブの詳細から再開できます。</small>:<>
                    <Field label="途中保存したジョブの prompt_id" spellCheck={false} value={resumeId} onChange={setResumeId}/>
                    <Checkbox className="c-checkbox" isSelected={lifted} onChange={setLifted}><span className="c-check" aria-hidden/>外部で拡大して戻したデータを使う</Checkbox>
                    <small className="c-muted">出力サイズは再開するデータに合わせます。モデルと生成ステップの設定は保存時と同じにしてください。</small>
                  </>}
                </>}
              </div></DisclosurePanel>
            </Disclosure>}
            <Disclosure className="c-disclosure">
              <Heading><Button slot="trigger" className="c-disclosure-trigger"><Chevron/>詳細設定</Button></Heading>
              <DisclosurePanel><div className="c-grid">
                <Choice label="生成ステップ数" value={steps} onChange={v=>{setSteps(v);setExtra(({knots:_,...rest})=>rest)}}
                  options={[["",modelSchedule?stepLabel:`${inheritedSteps}（ステップ配分を維持）`],...Array.from({length:100},(_,i)=>String(i+1))]}/>
                <Field label="プロンプトの強さ（CFG）" type="number" min={1} max={20} step="any" placeholder="1.0" value={cfg} onChange={setCfg}/>
                <div>
                  <Choice label="サンプラー" value={sampler||inheritedSampler} onChange={setSampler} options={H3_SAMPLERS}/>
                  {sampler==="res_2s"&&<small className="c-muted">各ステップで原則2回計算するため、生成に時間がかかります。tea・taylor キャッシュは自動で無効になります。</small>}
                </div>
                <Choice label="シフト（映像 / 音声）" value={shift||inheritedShift} onChange={setShift}
                  options={[["6/3","映像 6・音声 3"],["12/3","映像 12・音声 3"],["custom","個別に指定"]]}/>
                {shift==="custom"&&<>
                  <Field label="映像シフト" type="number" min={0} step="any" value={shiftVideo} onChange={setShiftVideo}/>
                  <Field label="音声シフト" type="number" min={0} step="any" value={shiftAudio} onChange={setShiftAudio}/>
                </>}
                <Choice label="生成モデルの量子化（DiT）" value={dit} onChange={setDit}
                  options={[["",checkpoint?"重みの形式から判定（INT8・W4A8・NVFP4）":"INT8（モデルの重み）"],...H3_QUANT_DIT]}/>
                {mode!=="image"&&<Choice label="動画デコーダーの量子化（int4 は L40S）" value={vae||"int8"} onChange={setVae} options={H3_QUANT_VAE_VIDEO_DEC}/>}
                <Field label="GPU 稼働率の目安（%）" hint="低くすると生成に時間がかかります" type="number" min={10} max={100} placeholder="100" value={gpuLimit} onChange={setGpuLimit}/>
                {mode!=="image"&&<>
                  <label className="c-field"><span>分割生成の区間長</span>
                    <select className="c-select" value={windowFrames} onChange={e=>setWindowFrames(e.target.value)}>
                      <option value="">メモリに収まれば一括生成</option>
                      {Array.from({length:341},(_,i)=>i+22).map(f=><option key={f} value={f}>{secondsLabel(f)}</option>)}
                    </select>
                  </label>
                  <Choice label="区間のつなぎ方" value={windowBlend} onChange={setWindowBlend}
                    options={[["",referenceVideos.length?"重なる区間を平均（参照動画あり）":"前の区間に固定（参照動画なし）"],
                      ["auto","自動"],["average","重なる区間を平均"],["pin","前の区間に固定"],["pin:auto","自動の長さで固定"],["pin:full","重なる範囲をすべて固定"],
                      ["pin-carry","引き継ぐ長さを指定して固定"],["warmup","区間ごとに先行生成して合成"]]}/>
                  {windowBlend==="warmup"&&<Field label="先行生成のステップ数" inputMode="numeric" placeholder="自動" value={warmup} onChange={setWarmup}/>}
                  {(windowBlend==="warmup"||windowBlend==="pin-carry")&&<Field label="引き継ぐフレーム数" inputMode="numeric" placeholder={windowBlend==="warmup"?"自動":"5 以上"} value={carry} onChange={setCarry}/>}
                </>}
                <Choice label="テキストの量子化（NVFP4 系は RTX PRO 6000）" value={text||"int8"} onChange={setText} options={H3_QUANT_TEXT}/>
                <ModelFiles api={api} category="diffusion_models" initial={inheritedCheckpoint}
                  values={checkpoint?[checkpoint]:[]} onChange={files=>setCheckpoint(files[0]??"")}/>
              </div></DisclosurePanel>
            </Disclosure>
          </Dialog>
        </Popover>
      </DialogTrigger></div>
      {draft!==undefined&&<Button className="c-pill" isDisabled={busy||enhancing} onPress={()=>{setPrompt(draft);setDraft(undefined)}}>元に戻す</Button>}
      {api.enhance&&<Button className="c-pill c-enhance" isDisabled={busy||enhancing||!prompt.trim()} onPress={()=>void enhance()}>
        <Sparkle/>{enhancing?"強化中…":"強化"}</Button>}
      <Submit busy={busy} uploading={uploads.busy} enhancing={enhancing} label="生成"/>
    </div>
    <Result result={result}/>
  </Form>;
}

export function UpscaleForm({api,source,onSubmitted}:{api:FormApi;source?:UpscaleSource;onSubmitted:Submitted}){
  const {inputs,error,reload}=useInputs(api,"video"),requests=useRequestIds(),uploads=useUploads();
  const [from,setFrom]=useState<"job"|"input">(source?"job":"input");
  const [promptId,setPromptId]=useState(source?.source_prompt_id??""),[index,setIndex]=useState(String(source?.output_index??0));
  const [filename,setFilename]=useState(""),[model,setModel]=useState<string>(UPSCALE_MODELS[0]);
  const [busy,setBusy]=useState(false),[result,setResult]=useState<{tone:"ok"|"error";text:string}>();
  useEffect(()=>{if(source){setFrom("job");setPromptId(source.source_prompt_id);setIndex(String(source.output_index))}},[source]);
  async function submit(){
    if(busy||uploads.busy)return;
    const args={...(from==="job"?{source_prompt_id:promptId.trim(),output_index:Number(index)}:{filename}),...upscaleArgs(model)};
    if(from==="job"?!promptId.trim():!filename){setResult({tone:"error",text:"元の動画を指定してください。"});return}
    setBusy(true);setResult(undefined);
    try{
      const receipt=await api.submit("upscale_video",{...args,request_id:requests.id(args)});
      if(!receipt?.prompt_id)throw Error("受付結果を確認できません。もう一度押すと同じ依頼を確認します。");
      requests.done(args);setResult({tone:"ok",text:"受け付けました。"});
      onSubmitted(receipt.prompt_id,from==="job"?`${promptId.trim().slice(0,8)} の出力 #${index} を${args.scale??2}倍に拡大`:`${filename} を${args.scale??2}倍に拡大`);
    }catch(e){setResult({tone:"error",text:errorText(e)})}finally{setBusy(false)}
  }
  return <Form className="composer" onSubmit={e=>{e.preventDefault();void submit()}}>
    <h2 className="c-title">動画を拡大（VSR）</h2>
    {error&&<p className="c-result" data-tone="warn">入力素材の一覧を取得できません: {error}</p>}
    <ToggleButtonGroup className="c-segmented" aria-label="元の動画" selectionMode="single" disallowEmptySelection
      selectedKeys={[from]} onSelectionChange={k=>setFrom([...k][0] as "job"|"input")}>
      <ToggleButton id="job" className="c-segment">ジョブの出力</ToggleButton>
      <ToggleButton id="input" className="c-segment">手元の動画・入力素材</ToggleButton>
    </ToggleButtonGroup>
    {from==="job"?<div className="c-grid">
        <Field label="元ジョブの prompt_id" spellCheck={false} value={promptId} onChange={setPromptId}/>
        <Field label="出力の番号" hint="最初の出力は 0" type="number" min={0} value={index} onChange={setIndex}/>
      </div>
      :<div className="c-attachments"><InputPicker label="元の動画" value={filename} onChange={setFilename} inputs={inputs} api={api} onUploaded={reload} onBusy={uploads.track} accept="video/*"/></div>}
    <div className="c-bar"><div className="c-pills">
      <Choice pill label="モデル" value={model} onChange={setModel} options={[["flashvsr","FlashVSR+ Turbo"],["relayvsr","RelayVSR X2"],["relayvsr4","RelayVSR X4"]]}/></div>
      <Submit busy={busy} uploading={uploads.busy} label="拡大"/>
    </div>
    <Result result={result}/>
  </Form>;
}

