import type {Clip,Timeline,Track} from "../src/studio-project";

export function newTrack(n:number):Track{
  return {id:crypto.randomUUID(),name:"Audio "+n,gain:1,pan:0,mute:false,solo:false,low:0,mid:0,high:0,
    compress:false,threshold:-24,ratio:4,attack:.003,release:.25,decay:1.5,wet:0};
}
export function endTime(t:Timeline){
  return t.clips.reduce((end,c)=>Math.max(end,c.start+c.length),0);
}
// A clip cut inside a fade may start or end partway between silence and its peak.
function envelope(c:Clip,at:number){
  const {startGain=0,peakGain=1,endGain=0}=c;
  const rampIn=Math.min(c.fadeIn,c.length),rampOut=Math.min(c.fadeOut,c.length-rampIn);
  const outStart=c.length-rampOut;
  const level=at<rampIn?startGain+(peakGain-startGain)*(at/rampIn):
    at>outStart?endGain+(peakGain-endGain)*((c.length-at)/rampOut):peakGain;
  return {level,peakGain,endGain,rampIn,rampOut,outStart};
}

export function splitClip(c:Clip,at:number):Clip[]{
  // Use the computed left end as the cut. Adding n back can differ from at by one ulp.
  const n=at-c.start,start=c.start+n,length=c.start+c.length-start;
  if(n<=0||length<=0)return [c];
  const {level,rampIn,rampOut,outStart}=envelope(c,n);
  const left:Clip={...c,length:n,fadeIn:Math.min(rampIn,n),fadeOut:Math.max(0,n-outStart),endGain:undefined};
  const right:Clip={...c,id:crypto.randomUUID(),start,offset:c.offset+n,length,
    fadeIn:Math.max(0,rampIn-n),fadeOut:Math.min(rampOut,length),startGain:undefined};
  if(n<rampIn)left.peakGain=right.startGain=level;
  if(n>outStart)left.endGain=right.peakGain=level;
  return [left,right];
}

// Deterministic stereo impulse, so playback and offline exports have the same room.
function impulse(ctx:BaseAudioContext,decay:number){
  const ir=ctx.createBuffer(2,Math.round(decay*ctx.sampleRate),ctx.sampleRate);
  let state=17;
  for(let ch=0;ch<2;ch++){
    const b=ir.getChannelData(ch);
    for(let i=0;i<b.length;i++){
      state=(Math.imul(1664525,state)+1013904223)>>>0;
      b[i]=(state/2147483648-1)*(1-i/b.length)**3;
    }
  }
  return ir;
}

export function mix(ctx:BaseAudioContext,t:Timeline,media:Map<string,{audio?:AudioBuffer}>,from:number,when:number){
  const master=ctx.createGain(),playing:AudioBufferSourceNode[]=[];
  master.gain.value=t.master;
  const solo=t.tracks.some(tr=>tr.solo);
  for(const tr of t.tracks){
    if(tr.mute||solo&&!tr.solo)continue;
    const input=ctx.createGain();
    let node:AudioNode=input;
    for(const [type,hz,gain] of [["lowshelf",180,tr.low],["peaking",1200,tr.mid],["highshelf",6000,tr.high]] as const){
      if(!gain)continue;
      const eq=ctx.createBiquadFilter();
      eq.type=type;eq.frequency.value=hz;eq.gain.value=gain;node=node.connect(eq);
    }
    if(tr.compress){
      const comp=ctx.createDynamicsCompressor();
      comp.threshold.value=tr.threshold;comp.ratio.value=tr.ratio;comp.attack.value=tr.attack;comp.release.value=tr.release;
      node=node.connect(comp);
    }
    if(tr.wet){
      const convolver=ctx.createConvolver(),dry=ctx.createGain(),wet=ctx.createGain(),sum=ctx.createGain();
      convolver.buffer=impulse(ctx,tr.decay);dry.gain.value=1-tr.wet;wet.gain.value=tr.wet;
      node.connect(dry).connect(sum);node.connect(convolver).connect(wet).connect(sum);node=sum;
    }
    const pan=ctx.createStereoPanner(),gain=ctx.createGain();
    pan.pan.value=tr.pan;gain.gain.value=tr.gain;node.connect(pan).connect(gain).connect(master);
    for(const c of t.clips){
      if(c.track!==tr.id||c.start+c.length<=from)continue;
      const b=media.get(c.source)?.audio;
      if(!b)throw Error("音源を読み込めません。素材を確認してください。");
      const skip=Math.max(0,from-c.start),begin=when+Math.max(0,c.start-from),finish=begin+c.length-skip;
      const src=ctx.createBufferSource();
      src.buffer=b;
      const fader=ctx.createGain();
      const {level,peakGain,endGain,rampIn,rampOut,outStart}=envelope(c,skip);
      fader.gain.setValueAtTime(level,begin);
      if(skip<rampIn)fader.gain.linearRampToValueAtTime(peakGain,begin+rampIn-skip);
      if(rampOut){
        if(skip<outStart&&rampIn<outStart)fader.gain.setValueAtTime(peakGain,finish-rampOut);
        fader.gain.linearRampToValueAtTime(endGain,finish);
      }
      src.connect(fader).connect(input);
      src.start(begin,c.offset+skip,c.length-skip);playing.push(src);
    }
  }
  return {master,stop:()=>{master.disconnect();for(const src of playing)src.stop()}};
}

export async function bounce(t:Timeline,media:Map<string,{audio?:AudioBuffer}>){
  const frames=Math.round(endTime(t)*48000);
  if(!frames||frames>48000*1200)throw Error("書き出しには20分以内のタイムラインを使用してください。");
  const ctx=new OfflineAudioContext(2,frames,48000);
  mix(ctx,t,media,0,0).master.connect(ctx.destination);
  return ctx.startRendering();
}

export function wav(b:AudioBuffer,from=0,to=b.duration){
  const start=Math.max(0,Math.round(from*b.sampleRate)),end=Math.min(b.length,Math.round(to*b.sampleRate));
  if(end<=start)throw Error("書き出す区間を選択してください。");
  const data=new DataView(new ArrayBuffer(44+4*(end-start)));
  function tag(at:number,text:string){for(let i=0;i<text.length;i++)data.setUint8(at+i,text.charCodeAt(i))}
  const u32=(at:number,n:number)=>data.setUint32(at,n,true),u16=(at:number,n:number)=>data.setUint16(at,n,true);
  tag(0,"RIFF");u32(4,data.byteLength-8);tag(8,"WAVEfmt ");u32(16,16);u16(20,1);u16(22,2);
  u32(24,b.sampleRate);u32(28,b.sampleRate*4);u16(32,4);u16(34,16);tag(36,"data");u32(40,data.byteLength-44);
  const left=b.getChannelData(0),right=b.getChannelData(b.numberOfChannels>1?1:0);
  for(let i=start,at=44;i<end;i++,at+=4){
    data.setInt16(at,Math.max(-32768,Math.min(32767,Math.round(left[i]*32768))),true);
    data.setInt16(at+2,Math.max(-32768,Math.min(32767,Math.round(right[i]*32768))),true);
  }
  return new Blob([data.buffer],{type:"audio/wav"});
}

export function peaks(b:AudioBuffer,bins=512){
  const values=new Float32Array(bins);
  for(let ch=0;ch<b.numberOfChannels;ch++){
    const a=b.getChannelData(ch);
    for(let i=0;i<a.length;i++){
      const j=Math.floor(i*bins/a.length);
      values[j]=Math.max(values[j],Math.abs(a[i]));
    }
  }
  return values;
}
