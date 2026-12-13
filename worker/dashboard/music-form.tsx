import {useEffect,useState,useRef} from "react";
import {ToggleButton,ToggleButtonGroup} from "react-aria-components";
import {useRequestIds,type FormApi,type Submitted} from "./forms";

export const models={ace_music:"ACE Music V1 Flash",ace_step:"ACE-Step 1.5 XL Turbo",yue2:"YuE2 3B",stable_audio:"Stable Audio 3 Medium"};
export type MusicArgs={model:keyof typeof models;prompt:string;duration:number;gpu:string;lyrics?:string;seed?:number;
  bpm?:number;language?:string;keyscale?:string;timesignature?:string};
const empty:MusicArgs={model:"ace_music",prompt:"",duration:30,gpu:"L4"};
export function MusicForm({api,onSubmitted,onSending,source}:{api:FormApi;onSubmitted:Submitted;onSending?:(args?:MusicArgs)=>void;source?:MusicArgs}){
  const alert=useRef<HTMLParagraphElement>(null);
  const [form,set]=useState(empty),[instrumental,toggle]=useState(false);
  const [busy,wait]=useState(false),[error,report]=useState(""),requests=useRequestIds();
  useEffect(()=>{if(error)alert.current?.scrollIntoView({block:"center"})},[error]);
  useEffect(()=>{if(source){set({...source,seed:undefined});toggle(!source.lyrics);report("")}},[source]);
  const {model,prompt,duration,gpu,lyrics,bpm,language,keyscale,timesignature,seed}=form;
  const yue=model==="yue2",ace=model==="ace_step"||model==="ace_music",vocals=yue||ace&&!instrumental;
  const requireLyrics=yue||model==="ace_music"&&vocals;
  const disabled=busy||!prompt.trim()||requireLyrics&&!lyrics?.trim();
  function edit(change:Partial<MusicArgs>){set(prev=>({...prev,...change}));report("")}
  async function submit(){
    if(disabled)return;
    const args={model,prompt:prompt.trim(),duration,gpu,seed:seed??-1,
      ...(vocals&&lyrics?.trim()?{lyrics:lyrics.trim()}:{}),...(ace&&language&&vocals?{language}:{}),
      ...(model==="ace_step"?{...(bpm?{bpm}:{}),...(keyscale?{keyscale}:{}),...(timesignature?{timesignature}:{})}:{})};
    wait(true);report("");onSending?.(args);
    try{
      const receipt=await api.submit("generate_music",{...args,request_id:requests.id(args)});
      if(!receipt?.prompt_id)throw Error("受付を確認できません。もう一度押して確認してください。");
      requests.done(args);onSubmitted(receipt.prompt_id,args.prompt,args);
    }catch(e){onSending?.(undefined);report((e as Error).message)}finally{wait(false)}
  }
  return <form className="composer song" onSubmit={e=>{e.preventDefault();void submit()}}>
    <h2>曲の設定</h2>
    <label>モデル<select value={model} onChange={e=>edit({model:e.target.value as MusicArgs["model"]})}>
      {Object.entries(models).map(([v,label])=><option key={v} value={v}>{label}</option>)}
    </select></label>
    <label>{yue?"スタイル":ace?"曲の雰囲気":"曲の雰囲気（英語）"}
      <textarea required rows={4} maxLength={4096} placeholder={model==="ace_music"&&instrumental?"曲調、楽器、テンポなど…":ace?"曲調、楽器、テンポ、声の特徴など…":"Ambient pop, soft piano, warm synths…"} value={prompt} onChange={e=>edit({prompt:e.target.value})}/>
    </label>
    {model==="ace_music"&&<ToggleButtonGroup className="c-segmented" aria-label="ボーカル" selectionMode="single" disallowEmptySelection
      selectedKeys={[instrumental?"instrumental":"vocal"]} onSelectionChange={keys=>{toggle(keys.has("instrumental"));report("")}}>
      <ToggleButton className="c-segment" id="vocal">歌あり</ToggleButton>
      <ToggleButton className="c-segment" id="instrumental">インスト</ToggleButton>
    </ToggleButtonGroup>}
    {model==="ace_step"&&<label className="instrumental"><input type="checkbox" checked={instrumental} onChange={e=>toggle(e.target.checked)}/>インストゥルメンタル</label>}
    {vocals&&<label>歌詞{requireLyrics?"（必須）":"（任意）"}<textarea required={requireLyrics} rows={6} maxLength={16384} placeholder={model==="ace_music"?"歌わせたい歌詞を入力…":"[Verse]\n\n[Chorus]"} value={lyrics??""} onChange={e=>edit({lyrics:e.target.value})}/></label>}
    <div className="song-row">
      <label>{yue?"長さの上限（秒）":"長さ（秒）"}<input type="number" min="1" max="360" required value={duration||""} onChange={e=>edit({duration:Number(e.target.value)})}/></label>
      {ace&&vocals&&<label>歌詞の言語<select value={language??""} onChange={e=>edit({language:e.target.value})}>
        <option value="">自動</option>{["ja","en","ko","zh","es","fr","de","it","pt"].map(l=><option key={l} value={l}>{new Intl.DisplayNames("ja",{type:"language"}).of(l)}</option>)}
      </select></label>}
      {model==="ace_step"&&<>
        <label>BPM<input type="number" min="30" max="300" placeholder="自動" value={bpm??""} onChange={e=>edit({bpm:Number(e.target.value)||undefined})}/></label>
        <label>キー<select value={keyscale??""} onChange={e=>edit({keyscale:e.target.value})}><option value="">自動</option>
          {["major","minor"].flatMap(s=>["C","C#","D","Eb","E","F","F#","G","Ab","A","Bb","B"].map(k=><option key={k+s}>{k+" "+s}</option>))}
        </select></label>
        <label>拍子<select value={timesignature??""} onChange={e=>edit({timesignature:e.target.value})}><option value="">自動</option>
          {["2","3","4","6"].map(n=><option key={n} value={n}>{n}/{n==="6"?8:4}</option>)}
        </select></label>
      </>}
      <label>GPU<select value={gpu} onChange={e=>edit({gpu:e.target.value})}><option>L4</option><option>L40S</option></select></label>
    </div>
    <details><summary>シード設定</summary><label>シード<input type="number" min="0" max="4294967295" placeholder="ランダム" value={seed??""} onChange={e=>edit({seed:e.target.value===""?undefined:Number(e.target.value)})}/></label>
      {source?.seed!==undefined&&<button type="button" className="c-button" onClick={()=>edit({seed:source.seed})}>元の値 {source.seed} を使う</button>}</details>
    {error&&<p ref={alert} role="alert" className="c-result" data-tone="error">{error}</p>}
    <div className="song-submit"><button className="c-submit" disabled={disabled}>{busy?"送信中…":"曲を生成"} <span aria-hidden>↑</span></button></div>
  </form>
}
