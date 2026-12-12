import {ALL_FORMATS,AudioBufferSink,AudioBufferSource,BlobSource,BufferTarget,CanvasSink,CanvasSource,Input,
  FLAC,MP3,MP4,OGG,WAVE,Mp4OutputFormat,Output,canEncodeAudio,canEncodeVideo} from "mediabunny";
import {audioBudget} from "../viewer/audio-budget.js";
import type {Source,Timeline} from "../src/studio-project";
import {mediaUrl} from "./api";
import {bounce,peaks,endTime} from "./mix";

export type Media={duration:number;audio?:AudioBuffer;peaks?:Float32Array;video?:CanvasSink;image?:ImageBitmap;
  origin:number;width:number;height:number;dispose:()=>void};
export async function bytes(source:Source){
  const r=await fetch(mediaUrl(source));
  if(!r.ok)throw Error(source.name+" を取得できません（"+r.status+"）。");
  return r.blob();
}
export async function decode(blob:Blob){
  const maxBytes=256*1024**2;
  const input=new Input({source:new BlobSource(blob),formats:[WAVE,FLAC,MP3,OGG,MP4]});
  try{
    const format=await input.getFormat();
    const raw=await blob.arrayBuffer();
    let estimate;
    if(format===MP4){
      // M4A is outside audioBudget's packet parsers. Measure the audio track itself.
      const track=await input.getPrimaryAudioTrack();
      if(track){
        const seconds=await track.computeDuration()-await track.getFirstTimestamp();
        const rate=Math.max(48000,await track.getSampleRate());
        estimate={seconds,pcmBytes:Math.ceil(seconds*rate)*await track.getNumberOfChannels()*4};
      }
    }else{
      // Only stop the scan once even a mono 48 kHz float buffer would exceed the limit.
      estimate=audioBudget(new Uint8Array(raw),format===OGG?"audio/ogg":format.mimeType,maxBytes/(48000*4));
    }
    if(!estimate||!Number.isFinite(estimate.pcmBytes)||estimate.pcmBytes<=0)throw Error("音声の長さを確認できません。");
    if(estimate.pcmBytes>maxBytes)throw Error("展開後の音声が256 MiBを超えます。短い音源をお試しください。");
    return new OfflineAudioContext(2,1,48000).decodeAudioData(raw);
  }finally{input.dispose()}
}
export async function openMedia(source:Source,blob:Blob):Promise<Media>{
  if(source.kind==="image"){
    const image=await createImageBitmap(blob);
    // A still has no source end. The editor chooses its initial clip length.
    return {duration:Infinity,origin:0,width:image.width,height:image.height,image,dispose:()=>image.close()};
  }
  if(source.kind==="audio"){
    const audio=await decode(blob);
    return {audio,duration:audio.duration,peaks:peaks(audio),origin:0,width:0,height:0,dispose:()=>{}};
  }
  const input=new Input({source:new BlobSource(blob),formats:ALL_FORMATS});
  try{
    const video=await input.getPrimaryVideoTrack(),track=await input.getPrimaryAudioTrack();
    if(!video||!await video.canDecode())throw Error("このブラウザでは映像をデコードできません。");
    const origin=await video.getFirstTimestamp(),duration=(await video.computeDuration())-origin;
    if(!Number.isFinite(duration)||duration<=0)throw Error("映像の長さを確認できません。");
    const m:Media={duration,origin,video:new CanvasSink(video),width:await video.getDisplayWidth(),height:await video.getDisplayHeight(),dispose:()=>input.dispose()};
    if(track){
      if(!await track.canDecode())throw Error("動画の音声コーデックに対応していません。");
      const rate=await track.getSampleRate();
      if(duration*rate*8>256*1024**2)throw Error("映像の音声が長すぎます。短い素材をお試しください。");
      const audio=new AudioBuffer({numberOfChannels:2,sampleRate:rate,length:Math.ceil(rate*duration)});
      for await(const part of new AudioBufferSink(track).buffers(undefined,origin+duration)){
        const at=Math.round((part.timestamp-origin)*rate);
        if(at>=audio.length||at+part.buffer.length<=0)continue;
        for(let ch=0;ch<2;ch++){
          const samples=part.buffer.getChannelData(Math.min(ch,part.buffer.numberOfChannels-1));
          audio.copyToChannel(samples.subarray(Math.max(0,-at)),ch,Math.max(0,at));
        }
      }
      m.audio=audio;m.peaks=peaks(audio);
    }
    return m;
  }catch(e){input.dispose();throw e}
}
export function dimensions(t:Timeline,media:Map<string,Media>){
  const first=t.clips.filter(c=>c.track==="video").sort((a,b)=>a.start-b.start)[0];
  const m=first&&media.get(first.source);
  return m?[Math.ceil(m.width/2)*2,Math.ceil(m.height/2)*2]:[1280,720];
}
export async function draw(canvas:HTMLCanvasElement,t:Timeline,media:Map<string,Media>,at:number){
  const clip=t.clips.find(c=>c.track==="video"&&c.start<=at&&c.start+c.length>at);
  const m=clip&&media.get(clip.source);
  const frame=m?.image??(m?.video&&clip?(await m.video.getCanvas(m.origin+clip.offset+at-clip.start))?.canvas:null);
  paint(canvas,frame);
}

function paint(canvas:HTMLCanvasElement,frame?:HTMLCanvasElement|OffscreenCanvas|ImageBitmap|null){
  const ctx=canvas.getContext("2d")!;
  ctx.fillStyle="#080808";ctx.fillRect(0,0,canvas.width,canvas.height);
  if(frame){
    const scale=Math.min(canvas.width/frame.width,canvas.height/frame.height),w=frame.width*scale,h=frame.height*scale;
    ctx.drawImage(frame,(canvas.width-w)/2,(canvas.height-h)/2,w,h);
  }
}

// Stay on the output frame grid across non-aligned cuts. Each clip can seek
// independently, but within a clip the decoder always advances in source order.
async function* exportFrames(t:Timeline,media:Map<string,Media>,length:number,fps:number){
  const clips=t.clips.filter(c=>c.track==="video").sort((a,b)=>a.start-b.start);
  // Multiplying a time just past a frame boundary by fps can round back to that frame.
  function firstFrame(at:number){
    const i=Math.round(at*fps);
    return i/fps<at?i+1:i;
  }
  let cursor=0;
  for(const c of clips){
    const first=firstFrame(c.start),end=firstFrame(c.start+c.length);
    while(cursor<first){yield null;cursor++}
    if(cursor>=end)continue;
    const m=media.get(c.source)!;
    if(m.video){
      const times=Array.from({length:end-cursor},(_,i)=>m.origin+c.offset+((cursor+i)/fps-c.start));
      for await(const frame of m.video.canvasesAtTimestamps(times))yield frame?.canvas;
      cursor=end;
    }else{
      while(cursor<end){yield m.image;cursor++}
    }
  }
  while(cursor<firstFrame(length)){yield null;cursor++}
}

export async function mp4(t:Timeline,media:Map<string,Media>,progress:(n:number)=>void){
  const [width,height]=dimensions(t,media),fps=24;
  const video={codec:"avc" as const,bitrate:Math.max(3000000,Math.round(width*height*4))};
  const audio={codec:"aac" as const,bitrate:192000};
  if(!await canEncodeVideo("avc",{width,height,frameRate:fps,bitrate:video.bitrate})||
     !await canEncodeAudio("aac",{numberOfChannels:2,sampleRate:48000,bitrate:audio.bitrate}))
    throw Error("この端末ではH.264またはAACの書き出しが使えません。対応するPCのブラウザで開いてください。");
  const canvas=document.createElement("canvas");
  canvas.width=width;canvas.height=height;
  const target=new BufferTarget(),output=new Output({format:new Mp4OutputFormat(),target});
  const pictures=new CanvasSource(canvas,video),sound=new AudioBufferSource(audio);
  output.addVideoTrack(pictures,{frameRate:fps});output.addAudioTrack(sound);
  const mix=await bounce(t,media),length=endTime(t);
  await output.start();
  try{
    // Interleave one second at a time to bound the muxer's pending packet queue.
    let i=0;
    for await(const frame of exportFrames(t,media,length,fps)){
      if(i%fps===0){
        progress(Math.floor(i/(length*fps)*100));
        const pos=Math.round(i/fps*48000),count=Math.min(48000,mix.length-pos);
        if(count>0){
          const part=new AudioBuffer({numberOfChannels:2,sampleRate:48000,length:count});
          for(let ch=0;ch<2;ch++)part.copyToChannel(mix.getChannelData(ch).subarray(pos,pos+count),ch);
          await sound.add(part);
        }
      }
      paint(canvas,frame);
      await pictures.add(i/fps,Math.min(1/fps,length-i/fps));
      i++;
    }
    await output.finalize();
    return new Blob([target.buffer!],{type:"video/mp4"});
  }finally{if(output.state!=="finalized")await output.cancel()}
}
