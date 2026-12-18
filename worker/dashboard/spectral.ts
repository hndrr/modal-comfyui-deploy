// Tela uses latent height × width. The editor displays output pixels in width × height order.
export function spectralSettings(value="off") {
  const [prefix,arg,minScale]=value.split(":");
  const fixed=arg?.includes("@");
  const mode=prefix==="off"?"off":fixed?"fixed":arg?"custom":"on";
  const rows=fixed?arg.split(",").map(item=>{
    const [target,step]=item.split("@");
    const [h,w]=target.split("x");
    return {step,scale:w?"":target,width:w?String(Number(w)*16):"",height:w?String(Number(h)*16):""};
  }):[{step:"0",scale:"0.65",width:"",height:""}];
  return {mode,speed:prefix==="speed",delta:mode==="custom"?arg:"0.01",minScale:minScale??(mode==="custom"?"0":"0.65"),
    unit:rows[0].width?"pixels":"scale",rows};
}

export function spectralOption(settings:ReturnType<typeof spectralSettings>,steps:number|undefined,size:string) {
  const {mode,delta,minScale,unit,rows}=settings;
  if(mode==="off")return {};
  const prefix=settings.speed?"speed":"on";
  if(mode==="on")return {value:prefix};
  if(mode==="custom"){
    if(!(Number(delta)>0&&Number(delta)<1))return {error:"しきい値は 0 より大きく 1 未満にしてください。"};
    if(!minScale||!(Number(minScale)>=0&&Number(minScale)<=1))return {error:"開始倍率は 0〜1 で指定してください。"};
    return {value:prefix+":"+Number(delta)+":"+Number(minScale)};
  }
  if(steps===undefined)return {error:"このモデルで手動設定を使うには、生成ステップ数を指定してください。"};
  const [width,height]=size.split("x").map(Number);
  if(unit==="pixels"&&!(width>0&&height>0))
    return {error:"出力が MP 指定の場合は倍率を使ってください。幅と高さで指定するには出力解像度をピクセルで選んでください。"};
  const stages:string[]=[];
  let lastStep=-1,lastW=0,lastH=0;
  for(const row of rows){
    const step=Number(row.step);
    if(!row.step||!Number.isInteger(step)||step<=lastStep||step>=steps||(lastStep<0&&step!==0))
      return {error:"ステップは 0 から始め、生成ステップ数未満の整数を昇順で入力してください。"};
    const pixels=unit==="pixels";
    const w=Number(pixels?row.width:row.scale),h=Number(pixels?row.height:row.scale);
    if(pixels){
      if(![w,h].every(n=>n>0&&n<=8192&&n%32===0)||w>width||h>height)
        return {error:"幅と高さは出力サイズ以下の 32 の倍数で指定してください。"};
    }else if(!(w>0&&w<=1))return {error:"倍率は 0 より大きく 1 以下にしてください。"};
    if(w<lastW||h<lastH)return {error:"途中で解像度を下げることはできません。"};
    stages.push((pixels?h/16+"x"+w/16:String(w))+"@"+step);
    lastStep=step;lastW=w;lastH=h;
  }
  return {value:(settings.speed?"speed:":"fixed:")+stages.join(",")};
}
