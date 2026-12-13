import type {FormApi,ModelPage,InputPage} from "../dashboard/forms";
import type {Source} from "../src/studio-project";
export const API="/studio/api/v1/";
const PART=8*1024**2;

export function mediaUrl(source:Source){
  if(source.media)return API+"media/"+source.media+"/content";
  return API+(source.file?"sources?filename="+encodeURIComponent(source.file):"library/"+source.job+"/"+source.index);
}
export function clock(seconds:number){
  return Math.floor(seconds/60)+":"+String(Math.floor(seconds%60)).padStart(2,"0");
}
export function save(blob:Blob,name:string){
  const a=document.createElement("a");
  a.download=name;a.href=URL.createObjectURL(blob);a.click();setTimeout(()=>URL.revokeObjectURL(a.href),30000);
}

// Every call is safe to repeat (request_id and upload IDs make retries idempotent), so a 503 while the
// split CPU starts is retried a few times before the error reaches the form.
export async function request<T>(path:string,init:RequestInit={}):Promise<T>{
  let r=await fetch(API+path,{...init,headers:typeof init.body==="string"?{"Content-Type":"application/json"}:init.headers});
  // Progress polling owns its retry budget and pauses when the tab is hidden.
  const retries=path.startsWith("jobs?")?0:10;
  for(let retry=0;r.status===503&&retry<retries;retry++){
    await new Promise(done=>setTimeout(done,1000*Number(r.headers.get("Retry-After")||2)));
    r=await fetch(API+path,{...init,headers:typeof init.body==="string"?{"Content-Type":"application/json"}:init.headers});
  }
  const text=await r.text();let data:unknown=text;
  try{data=JSON.parse(text)}catch{/* plain-text errors come from the proxy */}
  if(!r.ok)throw Error(data&&typeof data==="object"&&"error" in data?String(data.error):`HTTP ${r.status}: ${text.slice(0,200)}`);
  return data as T;
}

export const api:FormApi={
  listModels:(category,offset)=>request<ModelPage>(`models/${category}?offset=${offset}`),
  listInputs:(kind,offset)=>request<InputPage>("inputs?"+new URLSearchParams({limit:"100",offset:String(offset),...(kind?{kind}:{})})),
  async upload(file,progress){
    if(!file.size||file.size>256*1024**2)throw Error("256 MiB以下のファイルを選んでください。");
    const name=new TextEncoder().encode(file.name),hash=new Uint8Array(await crypto.subtle.digest("SHA-256",await file.arrayBuffer()));
    const key=new Uint8Array(32+name.length);key.set(hash);key.set(name,32);
    const id=Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256",key)),n=>n.toString(16).padStart(2,"0")).join("");
    type Receipt={complete:boolean;next_offset:number;filename?:string};
    let r=await request<Receipt>(`uploads/${id}?name=${encodeURIComponent(file.name)}`,{method:"POST"});
    while(!r.complete&&r.next_offset<file.size){
      const offset=r.next_offset,part=file.slice(offset,offset+PART);
      r=await request<Receipt>(`uploads/${id}?offset=${offset}`,{method:"PUT",body:part,headers:{"Content-Type":"application/octet-stream"}});
      if(r.next_offset!==offset+part.size)throw Error("受領した範囲が一致しません。");
      progress(Math.round(r.next_offset/file.size*100));
    }
    if(!r.complete)r=await request<Receipt>(`uploads/${id}?total=${file.size}`,{method:"POST"});
    if(!r.filename)throw Error("アップロード結果を確認できません。");
    return r.filename;
  },
  submit:(tool,args)=>request(tool==="generate_h3"?"jobs/h3":tool==="generate_music"?"jobs/music":"jobs/upscale",{method:"POST",body:JSON.stringify(args)}),
  enhance:async(prompt,mode)=>(await request<{prompt:string}>("prompt/enhance",{method:"POST",body:JSON.stringify({prompt,mode})})).prompt,
};
