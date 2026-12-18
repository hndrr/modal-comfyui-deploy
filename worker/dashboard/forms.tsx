import {spectralSettings,spectralOption} from "./spectral.ts";
import {useEffect,useId,useRef,useState,type InputHTMLAttributes} from "react";
import {Button,Checkbox,ComboBox,Dialog,DialogTrigger,Disclosure,DisclosurePanel,DropZone,FieldError,FileTrigger,Form,Heading,Input,Label,ListBox,ListBoxItem,
  Popover,ProgressBar,Select,SelectValue,Text,TextArea,TextField,ToggleButton,ToggleButtonGroup,type DropZoneProps,type FileDropItem} from "react-aria-components";
import {H3_GPUS,H3_MAX_REFS,H3_PRESETS,H3_QUANT_DIT,H3_QUANT_TEXT,H3_QUANT_VAE_VIDEO_DEC,H3_SAMPLERS,UPSCALE_MODELS,upscaleArgs} from "../src/h3-options.ts";
import "./forms.css";

// Forms for the dedicated Tela (generate_h3) and VSR (upscale_video) workers, laid out as a prompt composer.

export type Input={filename:string;kind?:string};
export type InputPage={items?:Input[];next_offset?:number|null};
export type ModelPage={models:string[];next_offset?:number|null};
const modelLabels={loras:"追加 LoRA",diffusion_models:"チェックポイント",refmods:"保存済みの参照素材（RefMod）",model_patches:"ControlNet",controlnet:"ControlNet",dials:"Steering Vector",latent_upscale_models:"3D-Conv モデル"};
type ModelCategory=keyof typeof modelLabels;
export type FormApi={
  listModels(category:ModelCategory,offset:number):Promise<ModelPage>;
  inspectVideo(filename:string):Promise<{video_frames_24?:number;video_duration_seconds?:number}>;
  /** One list_inputs page of up to 100 files, optionally of one kind. */
  listInputs(kind:string|undefined,offset:number):Promise<InputPage>;
  upload(file:File,progress:(percent:number)=>void):Promise<string>;
  submit(tool:"generate_sdcpp"|"generate_h3"|"generate_music"|"upscale_video",args:Record<string,unknown>):Promise<{prompt_id?:string}>;
};
export type Submitted=(promptId:string)=>void;

type Clip={filename:string;frames:number;at?:number;audio?:boolean;soft?:boolean};
type Guidance={mode?:"linear"|"zero-star"|"apg";zero_init?:boolean;eta?:number;norm_threshold?:number;momentum?:number;
  tcfg?:boolean;norm?:number;norm_pre?:boolean};
type Slg={blocks:number[];scale?:number;start?:number;end?:number;rescale?:number};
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
export function useInputs(api:FormApi,kind?:string){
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
export function useUploads(){
  const [count,setCount]=useState(0);
  return {busy:count>0,track:(on:boolean)=>setCount(n=>n+(on?1:-1))};
}

type FieldProps={label:string;hint?:string;value:string;onChange:(v:string)=>void;rows?:number;maxLength?:number;validate?:(v:string)=>string|undefined}
  &Pick<InputHTMLAttributes<HTMLInputElement>,"type"|"min"|"max"|"step"|"inputMode"|"placeholder"|"spellCheck"|"list"|"onBlur">;
export function Field({label,hint,value,onChange,rows,maxLength,validate,...input}:FieldProps){
  return <TextField className="c-field" value={value} onChange={onChange} maxLength={maxLength} validate={validate}>
    <Label>{label}</Label>{rows?<TextArea rows={rows}/>:<Input {...input}/>}
    {hint&&<Text slot="description">{hint}</Text>}<FieldError className="c-error"/>
  </TextField>;
}

// Keep partial numbers such as "-0." while typing, including in the settings popover.
function NumericField({value,onChange,...props}:Omit<FieldProps,"value"|"onChange">&{value?:number;onChange:(v?:number)=>void}){
  const [editing,setEditing]=useState<string>();
  return <Field {...props} type="number" value={editing??String(value??"")} onBlur={()=>setEditing(undefined)}
    onChange={v=>{setEditing(v);onChange(v?Number(v):undefined)}}/>;
}

/** A Select over string values; "" (the worker's default) is a regular option. */
export function Choice({label,value,onChange,options,pill}:{label:string;value:string;onChange:(v:string)=>void;options:readonly (string|readonly [string,string])[];pill?:boolean}){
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
export function ModelFiles({api,category,values,onChange,initial}:{api:FormApi;category:ModelCategory;values:string[];onChange:(files:string[])=>void;initial:string}){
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
      const choices=category==="loras"?names.filter(n=>!["krea2_style_reference.safetensors","krea2_identity_edit_v1_1.safetensors"].includes(n)):names;
      setFiles(choices);
      setUnavailable(failed);
      setStatus(failed?"ファイル一覧を取得できません。保存名でも指定できます。":choices.length?"":"選択できるファイルはありません。");
    });
    return ()=>{active=false};
  },[api,category,requested]);
  const multi=category==="loras"||category==="refmods"||category==="dials", label=modelLabels[category];
  const canAdd=!multi||values.length<(category==="loras"?4:category==="dials"?16:9);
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

const Arrow=()=><svg viewBox="0 0 24 24" aria-hidden><path d="M12 19V5m-6 6 6-6 6 6" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"/></svg>;

const KIND_LABEL:Record<string,string>={"image/*":"画像","video/*":"動画","audio/*":"音声"};

/** An attachment tile: upload from this device (button or drop) or choose one of the saved split inputs. */
export function InputPicker({label,value,onChange,inputs,api,onUploaded,onBusy,accept,onRemove,removeDisabled}:{label:string;value:string;onChange:(v:string)=>void;inputs:Input[];api:FormApi;onUploaded:()=>void;onBusy:(on:boolean)=>void;accept:string;onRemove?:()=>void;removeDisabled?:boolean}){
  const [upload,setUpload]=useState<{name:string;percent:number}|null>(null),[error,setError]=useState(""),[done,setDone]=useState("");
  const [open,setOpen]=useState(false),[preview,setPreview]=useState<{url:string;video:boolean;name:string}>();
  const triggerRef=useRef<HTMLButtonElement>(null),dialogId=useId();
  // A picker removed by a mode switch must not write its finished upload into the form.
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

export function Result({result}:{result?:{tone:"ok"|"error";text:string}}){
  return result?<p className="c-result" data-tone={result.tone} role={result.tone==="error"?"alert":"status"}>{result.text}</p>:null;
}

export function Submit({busy,uploading,label}:{busy:boolean;uploading:boolean;label:string}){
  return <Button type="submit" className="c-submit" isDisabled={busy||uploading}>
    <span>{busy?"送信中…":uploading?"アップロード中…":label}</span><Arrow/></Button>;
}

type Reference={filename:string;size?:string;prompt_only?:boolean};
type Lift={name:string;size?:string;scale?:number;stage1_steps?:number;stage2_steps?:number;split?:number;denoise?:number};
export function H3Form({api,onSubmitted}:{api:FormApi;onSubmitted:Submitted}){
  const [attachmentKey,rekey]=useState(0);
  const [expanded,setExpanded]=useState(false);

  const {inputs,error,reload}=useInputs(api),requests=useRequestIds(),uploads=useUploads();
  const [mode,setMode]=useState<Mode>("fl2va"),[preset,setPreset]=useState<string>("fl2va_turbo8");
  const [prompt,setPrompt]=useState(""),[negative,setNegative]=useState("");
  const [resolution,setResolution]=useState("832x480"),[width,setWidth]=useState("832"),[height,setHeight]=useState("480"),[mp,setMp]=useState("0.92");
  const size=resolution==="pixels"?`${width}x${height}`:resolution==="mp"?`${Number(mp)}mp`:resolution;
  const [videoFrames,setVideoFrames]=useState("73"),[seed,setSeed]=useState("-1");
  const [clips,setClips]=useState<Clip[]>([]),[dub,setDub]=useState<string>();
  const [dubLength,setDubLength]=useState<number>();
  const [probeAttempt,setProbeAttempt]=useState(0);
  const [probe,setProbe]=useState<{file:string;max:number;seconds:number;error?:string}>();
  useEffect(()=>{
    setProbe(undefined);
    if(!dub)return;
    let active=true;
    api.inspectVideo(dub).then(info=>{
      if(!active)return;
      const max=VIDEO_LENGTHS.filter(f=>f<=(info.video_frames_24??0)).at(-1)??0;
      setProbe({file:dub,max,seconds:info.video_duration_seconds??(info.video_frames_24??0)/FPS,
        error:info.video_frames_24===undefined?"映像の長さを判定できません。別の動画を選んでください。":
          max?undefined:"音声を生成するには、24fps 換算で5フレーム以上の動画が必要です。"});
    },()=>{if(active)setProbe({file:dub,max:0,seconds:0,error:"動画の長さを取得できませんでした。"})});
    return ()=>{active=false};
  },[api,dub,probeAttempt]);
  const dubbing=dub!==undefined;
  const measured=probe?.file===dub?probe:undefined;
  const frames=mode==="image"?1:dubbing?dubLength??measured?.max??0:Number(videoFrames);
  const [guidance,setGuidance]=useState<Guidance>({});
  const [blocks,setBlocks]=useState(""),[slg,setSlg]=useState<Omit<Slg,"blocks">>({});
  const guided=!!(guidance.mode&&guidance.mode!=="linear"||guidance.tcfg||guidance.norm);
  const layerIds=blocks.trim()?blocks.split(",").map(v=>/^\d+$/.test(v.trim())?Number(v):NaN):[];
  const dubHint=dub&&measured&&!measured.error?
    `元の映像（${Number(measured.seconds.toFixed(2))} 秒）を全編残し、冒頭から ${secondsLabel(frames)}の音を生成します。`+
    (measured.seconds-frames/FPS>0.001?"残りの区間は無音になります。":""):undefined;
  const [audioStart,setAudioStart]=useState("0"),[audioEnd,setAudioEnd]=useState("");
  const [audio,setAudio]=useState(""),[format,setFormat]=useState(""),[gpu,setGpu]=useState("auto");
  const [first,setFirst]=useState(""),[last,setLast]=useState(""),[refs,setRefs]=useState<(Reference&{pin:string})[]>([{filename:"",pin:""}]);
  const [gpuLimit,setGpuLimit]=useState("100");
  const [windowFrames,setWindowFrames]=useState(""),[windowBlend,setWindowBlend]=useState("");
  // Tela rounds the requested window to 5 + 17k frames, with a minimum of 39.
  const windowLimit=5+17*Math.max(2,Math.round((Number(windowFrames)-5)/17));
  const splitConflict=mode!=="image"&&!!windowFrames&&frames>windowLimit&&(guided||layerIds.length>0);
  const [until,setUntil]=useState("0");
  const [warmup,setWarmup]=useState("2"),[carry,setCarry]=useState("5");
  const [shiftVideo,setShiftVideo]=useState("6"),[shiftAudio,setShiftAudio]=useState("3");
  const [canvas,setCanvas]=useState(""),[mask,setMask]=useState(""),[denoise,setDenoise]=useState("1.0");
  const [facefix,setFacefix]=useState(false),[refmods,setRefmods]=useState<string[]>([]);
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
  const remake=preset.startsWith("viggle_remake_");
  const turbo=preset==="fl2va_turbo8",anyflow=preset.startsWith("anyflow2");
  const inheritedSteps=turbo?"8":anyflow||sampler==="piflow"?"4":"6";
  const modelSchedule=!!checkpoint&&checkpoint!==MODEL_CHECKPOINT[mode]&&!turbo&&!anyflow&&!remake;
  const stepLabel=modelSchedule?"ステップ数は重みファイルから取得":inheritedSteps+"ステップ";
  const inheritedSampler=turbo||anyflow||remake||mode==="image"?"euler":"lcm";
  const inheritedShift=turbo?"6/3":"12/3";
  const inheritedCheckpoint=PRESET_CHECKPOINT[preset]??MODEL_CHECKPOINT[mode];
  const referenceImages=refs.filter(ref=>/\.(png|jpe?g|webp|bmp)$/i.test(ref.filename));
  const referenceVideos=refs.filter(ref=>/\.(mp4|mov|mkv|webm|avi)$/i.test(ref.filename));
  const hasKeyframes=remake||!!first||!!last||referenceImages.some(ref=>ref.pin!=="");
  const gpuAuto=dit==="w4a4"||mode!=="image"&&vae==="int4"?"L40S":"RTX PRO 6000";
  const [spectral,setSpectral]=useState(()=>spectralSettings());
  const spectralSteps=steps?Number(steps):modelSchedule?undefined:Number(inheritedSteps);
  const trace=spectralOption(spectral,spectralSteps,size);
  const conflict=remake?"Viggle Remake":dubbing?"音声生成（映像固定）":clips.length?"動画の延長":
    guided?"Guidance":layerIds.length?"SLG":canvas?"編集元":sampler==="res_2s"?"res_2s":
    mode==="image"?"":controlModel?"ControlNet":liftMode?"潜在空間での拡大・途中保存":
    windowFrames?"分割生成":hasKeyframes&&Number(until)>0?"キーフレームの途中解除":"";
  const spectralError=spectral.mode!=="off"&&conflict?`Spectral Tracing と ${conflict} は同時に使えません。`:trace.error;
  function changePreset(next:string){
    if(next.startsWith("viggle_remake_"))setRefs(rows=>rows.map(r=>({...r,prompt_only:false})));
    setSpectral(spectralSettings());
    setClips([]);setDub(undefined);setDubLength(undefined);setGuidance({});setBlocks("");setSlg({});
    setLiftMode("");setReblock("");setControlModel("");setControl("");setDials([]);
    setPreset(next);setSteps("");setCfg("1.0");setSampler("");setShift("");setCheckpoint("");setUntil(next.startsWith("viggle_remake_")?"0.9":"0");setAudio("");
  }

  function changeMode(next:Mode){
    if(next===mode)return;
    setMode(next);changePreset(PRESETS[next][0]);setExpanded(false);
    // Keep completed previews between video modes, but discard unfinished uploads on a switch.
    if(uploads.busy)rekey(n=>n+1);
    if(next==="image"||mode==="image"){setFormat("");setCanvas("");setMask("");setDenoise("1.0");setFacefix(false)}
  }
  function build(){
    const args:Record<string,unknown>={mode,prompt};
    const number=(v:string)=>v.trim()===""?undefined:Number(v);
    const set=(key:string,value:unknown)=>{if(value!==undefined&&value!=="")args[key]=value};
    set("preset",preset);set("prompt_neg",negative.trim());set("size",size.trim());set("frames",frames);set("seed",number(seed));
    set("output_format",format);if(gpu!=="auto")set("gpu",gpu);
    set("gpu_limit",number(gpuLimit));
    if(trace.value)args.spectral=trace.value;
    if(guided)args.guidance=guidance;
    if(layerIds.length)args.slg={...slg,blocks:layerIds};
    if(dub)args.dub=dub;
    if(clips.length)args.extend=clips;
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
    if(refmods.length)args.refmods=refmods.map(name=>({name}));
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
    if(manualLift&&!steps&&!turbo)args.steps=Number(inheritedSteps);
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
    if(spectralError)return spectralError;
    if(splitConflict)return "Guidance と SLG を使うには、分割生成の区間長を延ばすか、指定を外してください。";
    if([guidance.norm,guidance.norm_threshold,guidance.eta,guidance.momentum].some(v=>v!==undefined&&(!Number.isFinite(v)||Math.abs(v)>3.4e38)))
      return "Guidance の各値は ±3.4e38 の範囲内で入力してください。";
    if((guidance.norm??0)<0||(guidance.norm_threshold??0)<0)return "Norm の強さとノルムのしきい値は 0 以上にしてください。";
    if(guided&&!(Number(cfg)>1))return "Guidance を使うにはプロンプトの強さ（CFG）を 1 より大きくしてください。";
    if(layerIds.some(n=>!Number.isInteger(n)||n>49)||new Set(layerIds).size!==layerIds.length)
      return "SLG の層は 0〜49 の整数をカンマで区切り、重複しないように入力してください。";
    if(layerIds.length&&controlModel)return "SLG と ControlNet は同時に使えません。";
    if(layerIds.length&&((slg.scale??3)<=0||(slg.start??0.01)<0||(slg.end??0.15)>1||(slg.start??0.01)>(slg.end??0.15)
      ||(slg.rescale??0)<0||(slg.rescale??0)>1))return "SLG の強さは正の値、開始・終了・再調整は 0〜1 で、終了を開始以降にしてください。";
    if(dubbing){
      if(!dub)return "音声を付ける動画を選択してください。";
      if(!measured||measured.error)return measured?.error??"動画の長さを確認しています。";
      if(frames>measured.max)return "生成する音声を元の動画の長さ以内にしてください。";
      if(controlModel||canvas||liftMode||audio==="none"||audio==="forced")
        return "元の映像に音声を付けるには、ControlNet・編集元・拡大を外し、音声の生成か区間指定を選んでください。";
    }
    for(const clip of clips){
      const at=clip.at??0,start=at<0?frames+at:at;
      if(!Number.isInteger(start))return "開始フレームは整数で入力してください。";
      if(!clip.filename)return "延長する動画を選択してください。";
      if(start<0||start+clip.frames>frames)return "延長素材が完成動画に収まるように開始位置か長さを変更してください。";
      if(!clip.soft&&start%(clip.audio?51:17))return "固定する開始位置は音声ありで51、映像だけなら17の倍数にしてください。";
      if(clip.audio&&audio==="none")return "音声なしで生成するには、延長素材の音声の引き継ぎを外してください。";
    }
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
    if(busy||uploads.busy)return;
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
      requests.done(args);setResult({tone:"ok",text:"受け付けました。"});onSubmitted(receipt.prompt_id);
    }catch(e){setResult({tone:"error",text:errorText(e)})}finally{setBusy(false)}
  }
  const picker=(label:string,value:string,onChange:(v:string)=>void,accept="image/*",onRemove?:()=>void)=>
    <InputPicker label={label} value={value} onChange={onChange} inputs={inputs.filter(i=>!i.kind||accept.split(",").includes(i.kind+"/*"))} api={api} onUploaded={reload} onBusy={uploads.track} accept={accept}
      onRemove={onRemove} removeDisabled={uploads.busy}/>;
  const videoTools=mode!=="image"&&!remake&&<div className="c-field">
    <Choice label="動画の使い方" value={dubbing?"dub":clips.length?"extend":""}
      options={[["","通常の生成"],["extend","動画を延長"],["dub","映像を残して音声を生成"]]}
      onChange={v=>{
        setClips(v==="extend"?[{filename:"",frames:39,audio:audio!=="none"}]:[]);
        setDub(v==="dub"?"":undefined);setDubLength(undefined);
        if(v==="dub")setAudio("generate");
      }}/>
    {dubbing&&<>
      <div className="c-attachments">{picker("音声を付ける動画",dub,v=>{
        if(v===dub&&measured?.error)setProbeAttempt(n=>n+1);
        setDub(v);setDubLength(undefined);
      },"video/*")}</div>
      {!!measured?.max&&<Choice label="生成する音声の長さ" value={String(frames)} onChange={v=>setDubLength(Number(v))}
        options={VIDEO_LENGTHS.filter(f=>f<=measured.max).map(f=>[String(f),secondsLabel(f)] as const)}/>}
      <small className="c-muted" role="status">{dubHint||measured?.error||(dub?"長さを確認しています…":"元の音声を、新しく生成した音声に差し替えます。")}</small>
      {measured?.error&&<Button className="c-button" onPress={()=>setProbeAttempt(n=>n+1)}>動画の長さを再確認</Button>}
    </>}
    {clips.map((clip,i)=>{
      const update=(patch:Partial<Clip>)=>setClips(rows=>rows.map((c,j)=>j===i?{...c,...patch}:c));
      const sound=clip.audio??audio!=="none";
      const lengths=clip.soft?[1,...VIDEO_LENGTHS]:VIDEO_LENGTHS.filter(f=>!sound||f%51===39);
      return <div key={i} className="c-field">
        <div className="c-attachments">{picker("延長する動画 "+(i+1),clip.filename,filename=>update({filename}),"video/*",
          clips.length>1?()=>setClips(rows=>rows.filter((_,j)=>i!==j)):undefined)}</div>
        <div className="c-grid">
          <Choice label="引き継ぎ方" value={clip.soft?"soft":"lock"} options={[["lock","固定"],["soft","緩く参照"]]}
            onChange={v=>update({soft:v==="soft",frames:v==="lock"&&(clip.frames===1||sound&&clip.frames%51!==39)?39:clip.frames})}/>
          <Choice label="冒頭から使う長さ" value={String(clip.frames)} onChange={v=>update({frames:Number(v)})}
            options={lengths.map(f=>[String(f),f+" フレーム（"+secondsLabel(f)+"）"] as const)}/>
          <NumericField label="開始フレーム" min={-frames} max={frames-1} value={clip.at??0}
            onChange={at=>update({at})} hint="0 は先頭、負の値は末尾からの位置"/>
        </div>
        <Checkbox className="c-checkbox" isSelected={sound} onChange={audio=>update({audio,frames:audio&&!clip.soft&&clip.frames%51!==39?39:clip.frames})}>
          <span className="c-check" aria-hidden/>元の音声も引き継ぐ</Checkbox>
      </div>
    })}
    {clips.length>0&&<>
      <small className="c-muted">完成動画は全体で {frames} フレームです。固定する位置は映像だけなら17、音声も使う場合は51の倍数です。</small>
      {clips.length<H3_MAX_REFS&&<Button className="c-button" isDisabled={uploads.busy}
        onPress={()=>setClips(rows=>[...rows,{filename:"",frames:39,audio:audio!=="none"}])}>動画を追加</Button>}
    </>}
  </div>;
  const spectralTools=<div className="c-field">
    <Choice label="Spectral Tracing" value={spectral.mode} onChange={mode=>setSpectral({...spectral,mode})}
      options={[["off","オフ"],["on","自動"],["custom","自動・詳細設定"],["fixed","手動"]]}/>
    <small className="c-muted">低い解像度から始め、最終ステップで出力サイズに仕上げます。</small>
    {spectral.mode!=="off"&&<>
      <Checkbox className="c-checkbox" isSelected={spectral.speed} onChange={speed=>setSpectral({...spectral,speed})}>
        <span className="c-check" aria-hidden/>参照素材も縮小して高速化（speed）</Checkbox>
      <small className="c-muted">Tela v0.5.24 以降で、序盤に参照画像やガイド動画も縮小します。参照素材が少ない場合は効果がありません。</small>
    </>}
    {spectral.mode==="custom"&&<div className="c-grid">
      <Field label="開始倍率" hint="0 で自動" type="number" step="any" min={0} max={1} value={spectral.minScale}
        onChange={minScale=>setSpectral({...spectral,minScale})}/>
      <Field label="しきい値" type="number" step="any" min={0} max={1} value={spectral.delta}
        onChange={delta=>setSpectral({...spectral,delta})}/>
    </div>}
    {spectral.mode==="fixed"&&<>
      <Choice label="解像度の指定" value={spectral.unit} onChange={unit=>setSpectral({...spectral,unit})}
        options={[["scale","倍率"],["pixels","幅と高さ（px）"]]}/>
      {spectral.rows.map((row,i)=>{
        const update=(key:keyof typeof row,value:string)=>setSpectral({...spectral,
          rows:spectral.rows.map((r,j)=>j===i?{...r,[key]:value}:r)});
        return <div key={i} className="c-spectral-row">
          <Field label="ステップ" type="number" min={0} step={1} value={row.step} onChange={v=>update("step",v)}/>
          {spectral.unit==="scale"?
            <Field label="倍率" type="number" min={0} max={1} step="any" value={row.scale} onChange={v=>update("scale",v)}/>:
            (["width","height"] as const).map(key=><Field key={key} label={key==="width"?"幅":"高さ"} type="number"
              min={32} step={32} value={row[key]} onChange={v=>update(key,v)}/>)}
          {i>0&&<Button className="c-button" aria-label={`段階 ${i+1} を削除`} onPress={()=>setSpectral({...spectral,
            rows:spectral.rows.filter((_,j)=>j!==i)})}>削除</Button>}
        </div>
      })}
      <Button className="c-button" isDisabled={!!trace.error||spectralSteps===undefined||spectral.rows.length>=spectralSteps} onPress={()=>{
        const [w,h]=size.split("x");
        setSpectral({...spectral,rows:[...spectral.rows,{step:String(Number(spectral.rows.at(-1)!.step)+1),
          scale:"1",width:h?w:"",height:h??""}]});
      }}>＋ 段階を追加</Button>
    </>}
    {spectralError&&<small className="c-error" role="alert">{spectralError}</small>}
  </div>;
  const guidanceTools=<div className="c-field">
    <div className="c-grid">
      <Choice label="Guidance" value={guidance.mode??"linear"} options={[["linear","標準"],["zero-star","Zero-Star"],["apg","APG"]]}
        onChange={mode=>setGuidance(({tcfg,norm,norm_pre})=>({mode:mode as Guidance["mode"],tcfg,norm,norm_pre}))}/>
      {guidance.mode==="zero-star"&&<Checkbox className="c-checkbox" isSelected={!!guidance.zero_init} onChange={zero_init=>setGuidance({...guidance,zero_init})}>
        <span className="c-check" aria-hidden/>ゼロから開始</Checkbox>}
      {guidance.mode==="apg"&&(["eta","norm_threshold","momentum"] as const).map((k,i)=>
        <NumericField key={k} label={["APG η","ノルムのしきい値","モメンタム"][i]} step="any" min={i===1?0:undefined}
          value={guidance[k]} placeholder={["1","5","0"][i]} onChange={v=>setGuidance({...guidance,[k]:v})}/>)}
      <NumericField label="Norm の強さ" min={0} step="any" value={guidance.norm} placeholder="オフ"
        onChange={v=>setGuidance({...guidance,norm:v,norm_pre:v!==undefined?guidance.norm_pre:undefined})}/>
      {guidance.norm!==undefined&&<Checkbox className="c-checkbox" isSelected={!!guidance.norm_pre} onChange={norm_pre=>setGuidance({...guidance,norm_pre})}>
        <span className="c-check" aria-hidden/>CFG の前に正規化</Checkbox>}
      <Checkbox className="c-checkbox" isSelected={!!guidance.tcfg} onChange={tcfg=>setGuidance({...guidance,tcfg})}>
        <span className="c-check" aria-hidden/>TCFG を使う</Checkbox>
    </div>
    {guided&&Number(cfg)<=1&&<small className="c-muted">プロンプトの強さ（CFG）を 1 より大きくしてください。</small>}
    {splitConflict&&<small className="c-error">Guidance と SLG は複数の区間に分割した動画には使えません。</small>}
    <Field label="SLG でスキップする層" placeholder="例 7,8,9" hint="0〜49 をカンマで区切って指定。空欄でオフ" maxLength={180} value={blocks} onChange={setBlocks}/>
    {layerIds.length>0&&<div className="c-grid">
      {(["scale","start","end","rescale"] as const).map((k,i)=>
        <NumericField key={k} label={["SLG の強さ","開始（0〜1）","終了（0〜1）","再調整（0〜1）"][i]} step="any" min={0} max={i?1:undefined}
          value={slg[k]} placeholder={["3","0.01","0.15","0"][i]} onChange={v=>setSlg({...slg,[k]:v})}/>)}
    </div>}
  </div>;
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
  return <Form className="composer" onSubmit={e=>{e.preventDefault();void submit()}}>
    <h2 className="c-title">H3 で生成（Tela）</h2>
    <ToggleButtonGroup className="c-segmented" aria-label="作るもの" selectionMode="single" disallowEmptySelection
      selectedKeys={[mode==="image"?"image":"video"]} onSelectionChange={keys=>changeMode(keys.has("image")?"image":mode==="image"?"fl2va":mode)}>
      <ToggleButton className="c-segment" id="video">動画</ToggleButton><ToggleButton className="c-segment" id="image">画像</ToggleButton>
    </ToggleButtonGroup>
    <div className="c-grid">
      <Choice label="モデル" value={mode} onChange={v=>changeMode(v as Mode)}
        options={mode==="image"?[["image","H3 Image"]]:[["fl2va","FL2VA（参照動画は1本まで）"],["ref2va","Ref2VA（複数の参照動画に対応）"]]}/>
      <Choice label="プリセット" value={preset} onChange={changePreset} options={[...PRESETS[mode].map(p=>[p,PRESET_LABEL[p]] as const),["","追加のプリセットなし"]]}/>
    </div>
    <small className="c-muted c-note">{liftMode==="split"?`${stage1}+${stage2}ステップ`:steps?`${steps}ステップ`:stepLabel} · {sampler||inheritedSampler} · CFG {cfg}</small>
    {error&&<p className="c-result" data-tone="warn">入力素材の一覧を取得できません: {error}</p>}
    <div className={mode==="image"?"c-attachments":"c-attachments c-video-inputs"} key={mode==="image"?"image"+attachmentKey:attachmentKey}>
      {mode!=="image"&&<>
        {mode==="fl2va"?frameInputs:referenceInputs}
        {!hasSecondary&&<Button className="c-attach-add" aria-expanded={expanded} isDisabled={uploads.busy} onPress={()=>setExpanded(!expanded)}>
          {expanded?<Chevron/>:<Plus/>}{mode==="fl2va"?"参照素材":"開始・終了フレーム"}
        </Button>}
        {(expanded||hasSecondary)&&(mode==="fl2va"?referenceInputs:frameInputs)}
      </>}
      {picker("編集する素材",canvas,setCanvas,mode==="image"?"image/*,video/*":"video/*")}
      {canvas&&picker("マスク（白い部分を編集）",mask,setMask,"image/*,video/*")}
    </div>
    {mode==="ref2va"&&<small className="c-muted c-note">{remake ? "ガイド動画を1本と、参照画像または RefMod を選びます。" : "動画は選んだ順に <Video 1>、<Video 2> としてプロンプトで指定できます。"}</small>}
    {videoTools}
    <TextField className="c-prompt" aria-label="プロンプト" isRequired value={prompt} onChange={setPrompt} maxLength={16384}>
      <TextArea rows={3} placeholder={mode==="image"?"作りたい画像を説明してください":"作りたい映像を説明してください"}
        onKeyDown={e=>{if(e.key==="Enter"&&(e.metaKey||e.ctrlKey)){e.preventDefault();e.currentTarget.form?.requestSubmit()}}}/>
    </TextField>
    <div className="c-bar"><div className="c-pills">
      <Choice pill label="GPU" value={gpu} onChange={setGpu} options={H3_GPUS.map(g=>[g,g==="auto"?`自動（${gpuAuto} 優先）`:g] as const)}/>
      <DialogTrigger>
        <Button className="c-pill"><span className="c-pill-key">設定</span>{summary}<Chevron/></Button>
        <Popover className="c-popover c-sheet c-settings" placement="top">
          <Dialog className="c-dialog" aria-label="生成の設定">
            <Heading slot="title" className="c-dialog-title">生成の設定</Heading>
            <div className="c-grid">

              <Choice label="解像度" value={resolution} onChange={setResolution} options={RESOLUTIONS}/>
              {resolution==="pixels"&&<>
                <Choice label="幅（px）" value={width} onChange={setWidth} options={DIMENSIONS}/>
                <Choice label="高さ（px）" value={height} onChange={setHeight} options={DIMENSIONS}/>
              </>}
              {resolution==="mp"&&<Field label="画素数（MP）" type="number" min={0.05} max={20} step="any" value={mp} onChange={setMp}/>}
              {mode!=="image"&&!dubbing&&<Choice label="動画の長さ（約）" value={videoFrames} onChange={v=>{
                setVideoFrames(v);setRefs(rows=>rows.map(r=>Number(r.pin)>=Number(v)?{...r,pin:""}:r));
              }} options={VIDEO_LENGTHS.map(f=>[String(f),secondsLabel(f)] as const)}/>}
              <Choice label="シード" value={seed==="-1"?"random":"fixed"} onChange={v=>setSeed(v==="random"?"-1":"0")}
                options={[["random","毎回ランダム"],["fixed","数値を固定"]]}/>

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
            <ModelFiles api={api} category="refmods" values={refmods} onChange={setRefmods} initial=""/>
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
                  <Choice label="Spark のブロック順" value={reblock} onChange={setReblock}
                    options={[["","既定（再利用）"],["on","前のステップを再利用"],["off","毎ステップ計算"]]}/>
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
                  {liftMode==="stop"?<small className="c-muted">映像と音声の途中データを非公開で保存します。再開にはジョブの prompt_id と停止位置を使います。</small>:<>
                    <Field label="途中保存したジョブの prompt_id" spellCheck={false} value={resumeId} onChange={setResumeId}/>
                    <Checkbox className="c-checkbox" isSelected={lifted} onChange={setLifted}><span className="c-check" aria-hidden/>外部で拡大して戻したデータを使う</Checkbox>
                    <small className="c-muted">出力サイズは再開するデータに合わせます。モデルと生成ステップの設定は保存時と同じにしてください。</small>
                  </>}
                </>}
              </div></DisclosurePanel>
            </Disclosure>}
            <Disclosure className="c-disclosure">
              <Heading><Button slot="trigger" className="c-disclosure-trigger"><Chevron/>Guidance と SLG</Button></Heading>
              <DisclosurePanel>{guidanceTools}</DisclosurePanel>
            </Disclosure>
            <Disclosure className="c-disclosure">
              <Heading><Button slot="trigger" className="c-disclosure-trigger"><Chevron/>Spectral Tracing</Button></Heading>
              <DisclosurePanel>{spectralTools}</DisclosurePanel>
            </Disclosure>
            <Disclosure className="c-disclosure">
              <Heading><Button slot="trigger" className="c-disclosure-trigger"><Chevron/>詳細設定</Button></Heading>
              <DisclosurePanel><div className="c-grid">
                <Choice label="生成ステップ数" value={steps} onChange={setSteps}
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
                <Choice label="テキストの量子化（NVFP4 系は RTX PRO 6000）" value={text||"int8"} onChange={setText} options={H3_QUANT_TEXT.map(v=>
                  v==="int4"?[v,"int4（w4a8 と同じ）"] as const:v==="w4a16"?[v,"w4a16（従来の int4）"] as const:v)}/>
                <ModelFiles api={api} category="diffusion_models" initial={inheritedCheckpoint}
                  values={checkpoint?[checkpoint]:[]} onChange={files=>setCheckpoint(files[0]??"")}/>
              </div></DisclosurePanel>
            </Disclosure>
          </Dialog>
        </Popover>
      </DialogTrigger></div>
      <Submit busy={busy} uploading={uploads.busy} label="生成"/>
    </div>
    <Result result={result}/>
  </Form>;
}

export function UpscaleForm({api,onSubmitted}:{api:FormApi;onSubmitted:Submitted}){
  const {inputs,error,reload}=useInputs(api,"video"),requests=useRequestIds(),uploads=useUploads();
  const [from,setFrom]=useState<"job"|"input">("input");
  const [promptId,setPromptId]=useState(""),[index,setIndex]=useState("0");
  const [filename,setFilename]=useState(""),[model,setModel]=useState<string>(UPSCALE_MODELS[0]);
  const [busy,setBusy]=useState(false),[result,setResult]=useState<{tone:"ok"|"error";text:string}>();

  async function submit(){
    if(busy||uploads.busy)return;
    const args={...(from==="job"?{source_prompt_id:promptId.trim(),output_index:Number(index)}:{filename}),...upscaleArgs(model)};
    if(from==="job"?!promptId.trim():!filename){setResult({tone:"error",text:"元の動画を指定してください。"});return}
    setBusy(true);setResult(undefined);
    try{
      const receipt=await api.submit("upscale_video",{...args,request_id:requests.id(args)});
      if(!receipt?.prompt_id)throw Error("受付結果を確認できません。もう一度押すと同じ依頼を確認します。");
      requests.done(args);setResult({tone:"ok",text:"受け付けました。"});
      onSubmitted(receipt.prompt_id);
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
