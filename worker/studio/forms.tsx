import {useEffect,useId,useRef,useState,type InputHTMLAttributes} from "react";
import {Button,Checkbox,ComboBox,Dialog,DialogTrigger,Disclosure,DisclosurePanel,DropZone,FieldError,FileTrigger,Form,Heading,Input,Label,ListBox,ListBoxItem,
  Popover,ProgressBar,Select,SelectValue,Text,TextArea,TextField,ToggleButton,ToggleButtonGroup,type DropZoneProps,type FileDropItem} from "react-aria-components";
import {H3_AUDIO,H3_GPUS,H3_MAX_REFS,H3_PRESETS,H3_QUANT_DIT,H3_QUANT_TEXT,H3_QUANT_VAE_VIDEO_DEC,H3_SAMPLERS,UPSCALE_MODELS} from "../src/h3-options.ts";
import "./forms.css";

// Forms for the dedicated Tela (generate_h3) and VSR (upscale_video) workers, laid out as a prompt composer.
// Studio passes a REST adapter, the MCP dashboard passes its tool-call adapter.
export type Input={filename:string;kind?:string};
export type InputPage={items?:Input[];next_offset?:number|null};
export type FormApi={
  /** One list_inputs page of up to 100 files, optionally of one kind. */
  listInputs(kind:string|undefined,offset:number):Promise<InputPage>;
  upload(file:File,progress:(percent:number)=>void):Promise<string>;
  submit(tool:"generate_h3"|"upscale_video",args:Record<string,unknown>):Promise<{prompt_id?:string}>;
  /** Rewrites a draft prompt (Studio only); the button is hidden without it. */
  enhance?(prompt:string,mode:string):Promise<string>;
};
export type UpscaleSource={source_prompt_id:string;output_index:number};
/** Called with the new prompt_id and a short description of the request (the prompt). */
export type Submitted=(promptId:string,summary:string)=>void;
type Mode="fl2va"|"ref2va"|"image";
const PRESETS:Record<Mode,readonly (typeof H3_PRESETS)[number][]>={fl2va:["fl2va_turbo8","anyflow2_t2va"],ref2va:["ref2va_pika6","anyflow2_ref2va","viggle_remake_swap","viggle_remake_edit"],image:["image_pdd6"]};
const MODE_LABEL:Record<Mode,string>={fl2va:"動画",ref2va:"参照素材から動画",image:"静止画"};
const PRESET_LABEL:Record<string,string>={anyflow2_t2va:"AnyFlow 2.0（テキストから動画・4ステップ）",anyflow2_ref2va:"AnyFlow 2.0（参照素材から動画・4ステップ）",viggle_remake_swap:"viggle_remake_swap（人物の差し替え）",viggle_remake_edit:"viggle_remake_edit（動画の編集）"};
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
          <span className="c-attach-name">{upload?(upload.percent===0?"準備中…":`アップロード中 ${upload.percent}%`):value||`${kinds}を追加`}</span></span>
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

export function H3Form({api,onSubmitted}:{api:FormApi;onSubmitted:Submitted}){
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
  // The draft before the last enhancement, so it can be restored until the prompt is edited.
  const [enhancing,setEnhancing]=useState(false),[draft,setDraft]=useState<string>();
  const remake=preset.startsWith("viggle_remake_");
  async function enhance(){
    if(!api.enhance||enhancing||busy||!prompt.trim())return;
    setEnhancing(true);setResult(undefined);
    try{const next=await api.enhance(prompt,mode);setDraft(prompt);setPrompt(next)}
    catch(e){setResult({tone:"error",text:errorText(e)})}finally{setEnhancing(false)}
  }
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
      set("first_frame",first);set("last_frame",last);
      set("audio",audio);set("window_frames",number(windowFrames));set("window_blend",windowBlend.trim());
    }
    if(canvas){
      args.canvas=canvas;set("denoise",number(denoise));set("mask",mask);
      if(mask&&facefix)args.facefix=true;
    }
    const refmodFiles=refmods.split("\n").map(name=>name.trim()).filter(Boolean);
    if(refmodFiles.length)args.refmods=refmodFiles;
    if(mode!=="image"){
      const files=refs.filter(Boolean);if(files.length)args.refs=files;
      const list=pins.trim().split(/[\s,]+/).filter(Boolean).map(pin=>pin==="none"?null:Number(pin));
      if(list.some(pin=>pin!==null))args.pins=list;
      set("keyframe_until",number(until));
    }
    set("steps",number(steps));set("cfg",number(cfg));set("sampler",sampler);set("shift",shift.trim());set("checkpoint",checkpoint.trim());
    // The video VAE setting is kept while switching modes, but stills must not send it.
    const quant=Object.fromEntries(Object.entries({dit,vae_video_dec:mode==="image"?"":vae,text}).filter(([,v])=>v));
    if(Object.keys(quant).length)args.quant=quant;
    return args;
  }
  // The settings popover is closed at submit time, so its one cross-field rule is checked here.
  const denoiseError=(v:string)=>canvas&&v.trim()!==""&&!(Number(v)>0&&Number(v)<=1)?"編集の強さは 0 より大きく 1 以下で指定してください。":undefined;
  async function submit(){
    if(busy||uploads.busy||enhancing)return;
    if(mode!=="image"&&pins.trim().split(/[\s,]+/).some(pin=>pin&&pin!=="none"&&!/^\d+$/.test(pin))){
      setResult({tone:"error",text:"pins にはフレーム番号か none を入力してください。"});return
    }
    const args=build();
    if(!prompt.trim()){setResult({tone:"error",text:"プロンプトを入力してください。"});return}
    const invalid=denoiseError(denoise);if(invalid){setResult({tone:"error",text:invalid});return}
    setBusy(true);setResult(undefined);
    try{
      const receipt=await api.submit("generate_h3",{...args,request_id:requests.id(args)});
      if(!receipt?.prompt_id)throw Error("受付結果を確認できません。もう一度押すと同じ依頼を確認します。");
      requests.done(args);setResult({tone:"ok",text:"受け付けました。"});onSubmitted(receipt.prompt_id,prompt.trim());
    }catch(e){setResult({tone:"error",text:errorText(e)})}finally{setBusy(false)}
  }
  const picker=(label:string,value:string,onChange:(v:string)=>void,accept="image/*",onRemove?:()=>void)=>
    <InputPicker label={label} value={value} onChange={onChange} inputs={inputs.filter(i=>!i.kind||accept.split(",").includes(i.kind+"/*"))} api={api} onUploaded={reload} onBusy={uploads.track} accept={accept}
      onRemove={onRemove} removeDisabled={uploads.busy}/>;
  const summary=[size.trim()||"既定サイズ",mode!=="image"&&frames&&`${frames}フレーム`,seed!=="-1"&&seed&&`seed ${seed}`].filter(Boolean).join(" · ");
  return <Form className="composer" onSubmit={e=>{e.preventDefault();void submit()}}>
    <h2 className="c-title">H3 で生成（Tela）</h2>
    {error&&<p className="c-result" data-tone="warn">入力素材の一覧を取得できません: {error}</p>}
    <div className="c-attachments" key={mode}>
      {mode!=="image"&&<>{picker("最初のフレーム",first,setFirst)}{picker("最後のフレーム",last,setLast)}</>}
      {/* A finished upload writes to its row index, so rows stay put (削除 is disabled) while one is in flight. */}
      {mode!=="image"&&<>{refs.map((value,i)=><div key={i} className="c-attach-slot">{picker(`参照素材 ${i+1}`,value,v=>setRefs(r=>r.map((x,j)=>j===i?v:x)),"image/*,video/*,audio/*",
          refs.length>1?()=>setRefs(r=>r.filter((_,j)=>j!==i)):undefined)}</div>)}
        {refs.length<(mode==="ref2va"&&!remake ? H3_MAX_REFS : 9)&&<Button className="c-attach-add" onPress={()=>setRefs(r=>[...r,""])}><Plus/><span>参照素材を追加</span></Button>}</>}
      {picker("編集する素材",canvas,setCanvas,mode==="image"?"image/*,video/*":"video/*")}
      {canvas&&picker("マスク（白い部分を編集）",mask,setMask,"image/*,video/*")}
    </div>
    {mode==="ref2va"&&<small className="c-muted c-note">{remake ? "ガイド動画を1本と、参照画像または RefMod を選びます。" : "動画は選んだ順に <Video 1>、<Video 2> としてプロンプトで指定できます。"}</small>}
    <TextField className="c-prompt" aria-label="プロンプト" isRequired value={prompt} onChange={v=>{setPrompt(v);setDraft(undefined)}} maxLength={16384} isDisabled={enhancing}>
      <TextArea rows={3} placeholder={mode==="image"?"作りたい画像を説明してください":"作りたい映像を説明してください"}
        onKeyDown={e=>{if(e.key==="Enter"&&(e.metaKey||e.ctrlKey)){e.preventDefault();e.currentTarget.form?.requestSubmit()}}}/>
    </TextField>
    <div className="c-bar"><div className="c-pills">
      <Choice pill label="モード" value={mode} onChange={v=>changeMode(v as Mode)} options={(Object.keys(MODE_LABEL) as Mode[]).map(m=>[m,MODE_LABEL[m]] as const)}/>
      <Choice pill label="プリセット" value={preset} onChange={setPreset} options={[...PRESETS[mode].map(p=>[p,PRESET_LABEL[p]??p] as const),["","なし"]]}/>
      <Choice pill label="GPU" value={gpu} onChange={setGpu} options={H3_GPUS}/>
      <DialogTrigger>
        <Button className="c-pill"><span className="c-pill-key">設定</span>{summary}<Chevron/></Button>
        <Popover className="c-popover c-sheet c-settings" placement="top">
          <Dialog className="c-dialog" aria-label="生成の設定">
            <Heading slot="title" className="c-dialog-title">生成の設定</Heading>
            <div className="c-grid">
              <Field label="解像度" hint="例: 832x480、0.92mp" value={size} onChange={setSize}/>
              {mode!=="image"&&<Field label="フレーム数" hint="17k+5（22, 39, 73, 124 など）" type="number" min={5} max={719} list="h3-frames" value={frames} onChange={setFrames}/>}
              <Field label="シード" hint="-1 でランダム" type="number" min={-1} value={seed} onChange={setSeed}/>
              {mode!=="image"&&<Choice label="音声" value={audio} onChange={setAudio} options={[["","既定"],...H3_AUDIO]}/>}
              <Choice label="出力形式" value={format} onChange={setFormat} options={[["","既定"],...(mode==="image"?["png","jpg","webp"]:["mp4"])]}/>
            </div>
            <datalist id="h3-frames">{[22,39,73,124,175,226].map(v=><option key={v} value={v}/>)}</datalist>
            <Field label="ネガティブプロンプト（任意）" rows={2} maxLength={8192} value={negative} onChange={setNegative}/>
            {mode!=="image"&&<div className="c-grid">
              <Field label="pins（任意）" hint="参照画像の順にフレーム番号（0始まり）を指定。固定しない画像は none。例: none, 12" value={pins} onChange={setPins}/>
              <Field label="keyframe_until（任意）" hint="0〜1。Viggle Remake の既定は 0.9、0 で最終ステップまで固定" type="number" min={0} max={1} step={0.05} value={until} onChange={setUntil}/>
            </div>}
            {canvas&&<div className="c-grid">
              <Field label="編集の強さ" hint="0 より大きく 1 以下。小さいほど元の絵を残します" type="number" min={0} max={1} step="any" value={denoise} onChange={setDenoise} validate={denoiseError}/>
              {mask&&<Checkbox className="c-checkbox" isSelected={facefix} onChange={setFacefix}><span className="c-check" aria-hidden/>FaceFix（マスク領域を拡大して補正）</Checkbox>}
            </div>}
            <Field label="RefMod" hint="refmods/ 以下の .safetensors を1行に1つ" rows={2} value={refmods} onChange={setRefmods}/>
            <Disclosure className="c-disclosure">
              <Heading><Button slot="trigger" className="c-disclosure-trigger"><Chevron/>詳細設定</Button></Heading>
              <DisclosurePanel><div className="c-grid">
                <Field label="steps" type="number" min={1} max={100} value={steps} onChange={setSteps}/>
                <Field label="cfg" type="number" min={1} max={20} step={0.1} value={cfg} onChange={setCfg}/>
                <Choice label="sampler" value={sampler} onChange={setSampler} options={[["","既定"],...H3_SAMPLERS]}/>
                <Field label="shift" hint="例: 6/3" value={shift} onChange={setShift}/>
                <Choice label="quant.dit" value={dit} onChange={setDit} options={[["","既定"],...H3_QUANT_DIT]}/>
                {mode!=="image"&&<Choice label="quant.vae_video_dec（int4 は L40S で実行）" value={vae} onChange={setVae} options={[["","既定"],...H3_QUANT_VAE_VIDEO_DEC]}/>}
                <Field label="GPU 稼働率の目安（%）" hint="10〜100。低くすると生成に時間がかかります" type="number" min={10} max={100} placeholder="100" value={gpuLimit} onChange={setGpuLimit}/>
                {mode!=="image"&&<>
                  <Field label="ウィンドウのフレーム数" type="number" min={22} max={362} value={windowFrames} onChange={setWindowFrames}/>
                  <Field label="ウィンドウの合成方法" hint={sampler==="res_multistep"?"res_multistep で複数区間を生成する場合は pin を指定します。":"例: warmup:2:5。各区間を2ステップずつ生成し、5フレームを引き継ぎます"} value={windowBlend} onChange={setWindowBlend}/>
                </>}
                <Choice label="quant.text（nvfp4・nvfp4a8 は RTX-PRO-6000 専用）" value={text} onChange={setText} options={[["","既定"],...H3_QUANT_TEXT]}/>
                <Field label="checkpoint" hint="diffusion_models/ 以下の .safetensors" value={checkpoint} onChange={setCheckpoint}/>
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
    const args=from==="job"?{source_prompt_id:promptId.trim(),output_index:Number(index),model}:{filename,model};
    if(from==="job"?!promptId.trim():!filename){setResult({tone:"error",text:"元の動画を指定してください。"});return}
    setBusy(true);setResult(undefined);
    try{
      const receipt=await api.submit("upscale_video",{...args,request_id:requests.id(args)});
      if(!receipt?.prompt_id)throw Error("受付結果を確認できません。もう一度押すと同じ依頼を確認します。");
      requests.done(args);setResult({tone:"ok",text:"受け付けました。"});
      onSubmitted(receipt.prompt_id,from==="job"?`${promptId.trim().slice(0,8)} の出力 #${index} を2倍に拡大`:`${filename} を2倍に拡大`);
    }catch(e){setResult({tone:"error",text:errorText(e)})}finally{setBusy(false)}
  }
  return <Form className="composer" onSubmit={e=>{e.preventDefault();void submit()}}>
    <h2 className="c-title">動画を縦横2倍に拡大（VSR）</h2>
    {error&&<p className="c-result" data-tone="warn">入力素材の一覧を取得できません: {error}</p>}
    <ToggleButtonGroup className="c-segmented" aria-label="元の動画" selectionMode="single" disallowEmptySelection
      selectedKeys={[from]} onSelectionChange={k=>setFrom([...k][0] as "job"|"input")}>
      <ToggleButton id="job" className="c-segment">ジョブの出力</ToggleButton>
      <ToggleButton id="input" className="c-segment">手元の動画・入力素材</ToggleButton>
    </ToggleButtonGroup>
    {from==="job"?<div className="c-grid">
        <Field label="元ジョブの prompt_id" spellCheck={false} value={promptId} onChange={setPromptId}/>
        <Field label="出力の番号" hint="出力一覧の index（既定 0）" type="number" min={0} value={index} onChange={setIndex}/>
      </div>
      :<div className="c-attachments"><InputPicker label="元の動画" value={filename} onChange={setFilename} inputs={inputs} api={api} onUploaded={reload} onBusy={uploads.track} accept="video/*"/></div>}
    <div className="c-bar"><div className="c-pills">
      <Choice pill label="モデル" value={model} onChange={setModel} options={[["flashvsr","FlashVSR+ Turbo（既定）"],["relayvsr","RelayVSR X2"]]}/></div>
      <Submit busy={busy} uploading={uploads.busy} label="拡大"/>
    </div>
    <Result result={result}/>
  </Form>;
}

