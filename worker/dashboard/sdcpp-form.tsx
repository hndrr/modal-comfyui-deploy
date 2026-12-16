import {useState} from "react";
import {Form,TextArea,TextField} from "react-aria-components";
import {Choice,Field,InputPicker,ModelFiles,Result,Submit,useInputs,useRequestIds,useUploads,type FormApi,type Submitted} from "./forms";

const models={krea2_turbo:"Krea 2 Turbo",flux3_klein:"FLUX.3 Image Klein"};
const referenceSlots=(names:string[]=[])=>Array.from({length:10},(_,id)=>({id,name:names[id]??""}));
const modes={txt2img:"テキストから生成",style_reference:"画風を参照",identity_edit:"人物を編集",edit:"画像を編集・合成"};

export function SdcppForm({api,onSubmitted}:{api:FormApi;onSubmitted:Submitted}){
  const [model,setModel]=useState<keyof typeof models>("krea2_turbo"),[mode,setMode]=useState<keyof typeof modes>("txt2img");
  const [prompt,setPrompt]=useState(""),[gpu,setGpu]=useState("L40S");
  const [steps,setSteps]=useState("8"),[seed,setSeed]=useState("");
  const [width,setWidth]=useState("1024"),[height,setHeight]=useState("1024"),[auto,setAuto]=useState(false);
  const [refs,setRefs]=useState(()=>referenceSlots());
  const [loras,setLoras]=useState<{name:string;strength:string}[]>([]);
  const [busy,wait]=useState(false),[error,report]=useState("");
  const files=useInputs(api,"image"),requests=useRequestIds(),uploads=useUploads();
  const krea=model==="krea2_turbo",identity=mode==="identity_edit",editing=mode!=="txt2img";
  const images=refs.map(r=>r.name).filter(Boolean);
  function edit(set:(value:string)=>void){
    return (value:string)=>{set(value);report("")};
  }
  function changeReference(id:number,name:string){
    report("");
    setRefs(old=>{
      // A pending upload belongs to its picker even when an earlier image is removed.
      if(!identity&&!name)return [...old.filter(r=>r.id!==id),{id,name}];
      return old.map(r=>r.id===id?{id,name}:r);
    });
  }
  function changeMode(next:keyof typeof modes){
    setMode(next);setRefs(referenceSlots());setAuto(next==="edit");report("");
  }
  function changeModel(next:keyof typeof models){
    if(next===model)return;
    setModel(next);setSteps(next==="krea2_turbo"?"8":"16");setLoras([]);changeMode("txt2img");
  }
  async function submit(){
    if(busy||uploads.busy)return;
    if(!prompt.trim())return report("プロンプトを入力してください。");
    if(identity&&prompt.includes("<image:"))return report("画像マーカーは自動で付くため、プロンプトには文章だけを入力してください。");
    if(editing&&!(identity?refs[0].name:images.length))return report(identity?"人物の画像を選んでください。":"参照画像を選んでください。");
    if(!auto&&[width,height].some(v=>!(Number(v)>=256&&Number(v)<=2048&&Number(v)%16===0)))
      return report("幅と高さは256〜2048の16の倍数で指定してください。");
    if(!Number.isInteger(+steps)||+steps<1||+steps>100)return report("ステップ数は1〜100の整数で指定してください。");
    if(seed&&(!Number.isInteger(+seed)||+seed<0||+seed>4294967295))return report("シードは0〜4294967295の整数で指定してください。");
    if(loras.some(l=>!l.strength.trim()||!(+l.strength>=-4&&+l.strength<=4)))return report("LoRA の強度は −4〜4 で指定してください。");
    const args={model,mode,prompt:prompt.trim(),gpu,seed:seed?+seed:-1,steps:+steps,
      ...(!auto?{width:+width,height:+height}:{}),...(editing?{refs:identity?[...images].reverse():images}:{}),
      ...(loras.length?{loras:loras.map(l=>({name:l.name,strength:+l.strength}))}:{})};
    wait(true);report("");
    try{
      const receipt=await api.submit("generate_sdcpp",{...args,request_id:requests.id(args)});
      if(!receipt?.prompt_id)throw Error("受付を確認できません。もう一度押して確認してください。");
      requests.done(args);onSubmitted(receipt.prompt_id);
    }catch(e){report((e as Error).message)}finally{wait(false)}
  }
  const modeChoice=<Choice label="用途" value={mode} onChange={v=>changeMode(v as keyof typeof modes)}
    options={Object.entries(modes).filter(([v])=>krea?v!=="edit":v==="txt2img"||v==="edit")}/>;
  const references=<>
    {editing&&<div className="c-attachments" key={mode}>
      {refs.slice(0,krea?2:images.length+1).map(({id,name},i)=>
        <InputPicker key={id} label={identity?(i?"背景（任意）":"人物"):"参照画像 "+(i+1)+(i?"（任意）":"")}
          value={name} inputs={files.inputs} api={api} onUploaded={files.reload} accept="image/*" onBusy={uploads.track}
          onChange={value=>changeReference(id,value)}/>)}
    </div>}
    {editing&&<small className="c-muted">{identity?"人物を別の場面に配置します。Identity Edit v1.1 を自動適用します。":
      krea?"1〜2枚の画風を取り入れます。Style Reference を自動適用します。":"最大10枚。1枚目を編集の基準にします。"} PNG・JPEG・WebP の静止画を選んでください。</small>}
    {files.error&&<small role="alert">{files.error}</small>}
  </>;
  const size=<>
    {mode==="edit"&&<Choice label="出力サイズ" value={auto?"auto":"custom"} onChange={edit(v=>setAuto(v==="auto"))}
      options={[["auto","1枚目に合わせる"],["custom","幅と高さを指定"]]}/>}
    {!auto&&<div className="c-grid">
      <Field label="幅（px）" type="number" min={256} max={2048} step={16} value={width} onChange={edit(setWidth)}/>
      <Field label="高さ（px）" type="number" min={256} max={2048} step={16} value={height} onChange={edit(setHeight)}/>
    </div>}
    <small className="c-muted">各辺 256〜2048 px、16の倍数で PNG を1枚出力します。</small>
  </>;
  const sampling=<div className="c-grid">
    <Field label="ステップ数" type="number" min={1} max={100} value={steps} onChange={edit(setSteps)}/>
    <Field label="シード" type="number" min={0} max={4294967295} placeholder="ランダム" value={seed} onChange={edit(setSeed)}/>
    <Choice label="GPU" value={gpu} onChange={edit(setGpu)} options={["L40S",["RTX-PRO-6000","RTX PRO 6000"]]}/>
  </div>;
  const adapters=<>
    <ModelFiles api={api} category="loras" values={loras.map(l=>l.name)} initial=""
      onChange={names=>{setLoras(names.map(name=>loras.find(l=>l.name===name)??{name,strength:"1"}));report("")}}/>
    <small className="c-muted">このモデルに対応する LoRA を4件まで追加できます。モデルを変えると選択が解除されます。</small>
    {loras.map((l,i)=><Field key={l.name} label={l.name+" の強度"} type="number" min={-4} max={4} step="any" value={l.strength}
      onChange={edit(strength=>setLoras(old=>old.map((item,j)=>i===j?{...item,strength}:item)))}/>)}
  </>;
  return <Form className="composer" aria-label="stable-diffusion.cpp" onSubmit={e=>{e.preventDefault();void submit()}}>
    <h2 className="c-title">画像生成・編集（stable-diffusion.cpp）</h2>
    <div className="c-grid">
      <Choice label="モデル" value={model} onChange={v=>changeModel(v as keyof typeof models)} options={Object.entries(models)}/>
      {modeChoice}
    </div>
    {references}
    <TextField className="c-prompt" aria-label="画像のプロンプト" value={prompt} onChange={edit(setPrompt)} maxLength={4096}>
      <TextArea rows={3} placeholder={editing?"どのように仕上げますか？":"生成したい画像を説明…"}/>
    </TextField>
    <details className="c-inherited"><summary>サイズ・シード・GPU・追加 LoRA</summary>
      <div className="c-field">{size}{sampling}{adapters}</div>
    </details>
    <div className="c-bar"><div className="c-pills"><span className="c-muted">{auto?"1枚目に合わせる":width+" × "+height} · {steps} ステップ · {gpu}</span></div>
      <Submit label="画像を生成" busy={busy} uploading={uploads.busy}/></div>
    <Result result={error?{tone:"error",text:error}:undefined}/>
  </Form>;
}
