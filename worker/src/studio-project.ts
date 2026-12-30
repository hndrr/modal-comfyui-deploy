import {z} from "zod";

// Projects contain media references only. Never store blobs, signed URLs or arbitrary paths.
const time=z.number().min(0).max(86400);
const id=z.string().min(1).max(160);
const source=z.object({
  id,name:z.string().min(1).max(512),kind:z.enum(["audio","video","image"]),
  file:z.string().regex(/^[^./\\\x00-\x1f][^/\\\x00-\x1f]*\.(wav|mp3|ogg|opus|flac|m4a|mp4|webm|mkv|mov|png|webp|jpe?g)$/i).optional(),
  media:z.uuid().optional(),job:z.uuid().optional(),index:z.number().int().min(0).optional()
}).refine(s=>s.file ? !s.job&&!s.media : s.job ? s.index!==undefined : !!s.media);
const track=z.object({
  id,name:z.string().max(100),gain:z.number().min(0).max(2),pan:z.number().min(-1).max(1),
  mute:z.boolean(),solo:z.boolean(),low:z.number().min(-18).max(18),mid:z.number().min(-18).max(18),high:z.number().min(-18).max(18),
  compress:z.boolean(),threshold:z.number().min(-100).max(0),ratio:z.number().min(1).max(20),
  attack:z.number().min(0).max(1),release:z.number().min(0).max(1),
  decay:z.number().min(.1).max(8),wet:z.number().min(0).max(1),
});
const level=z.number().min(0).max(1).optional();
const delta=z.number().min(-86400).max(86400);
const visualSwap=z.object({target:z.enum(["character","background"]),delta});
const swap=z.discriminatedUnion("target",[
  visualSwap.extend({original:id}),
  z.object({original:id,delta,target:z.literal("lip"),base:visualSwap.extend({source:id}).optional()})
]);
const clip=z.object({id,source:id,track:id,start:time,offset:time,length:time.positive(),fadeIn:time,fadeOut:time,
  startGain:level,peakGain:level,endGain:level,swap:swap.optional()});
const text=z.string().max(16384);
const cue=z.strictObject({start:time,end:time,text});
const shot=cue.extend({id,prompt:text,refs:z.array(id),takes:z.array(id),take:id.optional(),offset:time,sing:z.boolean()});
const mv=z.strictObject({
  song:id,from:time,to:time,sections:z.array(cue),lyrics:z.array(cue),shots:z.array(shot),
  style:text,common:z.array(id),roles:z.record(id,z.enum(["人物","背景","素材"])),
  positions:z.record(id,z.strictObject({x:z.number(),y:z.number()}))
});
export const projectSchema=z.object({name:z.string().trim().min(1).max(120),timeline:z.object({
  sources:z.array(source),tracks:z.array(track),clips:z.array(clip),master:z.number().min(0).max(2),
  from:time,to:time,mv:mv.optional()
})}).refine(({timeline:t})=>{
  const sources=new Map(t.sources.map(s=>[s.id,s.kind])),tracks=new Set(t.tracks.map(s=>s.id));
  const video=t.clips.filter(c=>c.track==="video").sort((a,b)=>a.start-b.start);
  for(let i=1;i<video.length;i++){
    const end=video[i-1].start+video[i-1].length;
    // Adding a split duration back to its start can round just past the next clip.
    if(end-video[i].start>Number.EPSILON*end)return false;
  }
  return sources.size===t.sources.length && tracks.size===t.tracks.length && !tracks.has("video") &&
    new Set(t.clips.map(c=>c.id)).size===t.clips.length &&
    t.clips.every(c=>{
      const kind=sources.get(c.source);
      if(!kind)return false;
      if(!c.swap)return c.track==="video"?kind!=="audio":tracks.has(c.track)&&kind!=="image";
      const {original}=c.swap;
      const base=c.swap.target==="lip"?c.swap.base:undefined;
      return c.track==="video"&&kind==="video"&&sources.get(original)==="video"&&original!==c.source&&
        (!base||sources.get(base.source)==="video"&&base.source!==c.source&&base.source!==original);
    });
}).superRefine(({timeline:t},ctx)=>{
  const b=t.mv;
  if(!b)return;
  const kinds=new Map(t.sources.map(s=>[s.id,s.kind]));
  const image=(key:string)=>kinds.get(key)==="image";
  const visual=(key:string)=>image(key)||kinds.get(key)==="video";
  const invalid=(message:string)=>ctx.addIssue({code:"custom",path:["timeline","mv"],message});
  if(kinds.get(b.song)!=="audio")return invalid("MVの対象音源を確認してください。");
  if(b.from>=b.to)return invalid("MVの使用区間を確認してください。");
  // Changing the selected range keeps the cues outside it for later editing.
  for(const rows of [b.sections,b.lyrics,b.shots]){
    if(rows.some((row,i)=>row.end<=row.start||(i>0&&row.start<rows[i-1].end-1e-8)))
      return invalid("曲構成・歌詞・ショットの時刻や重複を確認してください。");
  }
  if(new Set(b.shots.map(s=>s.id)).size!==b.shots.length)return invalid("ショットIDが重複しています。");
  if(!b.common.every(image)||!Object.keys(b.roles).every(image)||!Object.keys(b.positions).every(k=>k==="timeline"||visual(k)))
    return invalid("MVの共通素材・役割・ノード配置の参照先を確認してください。");
  for(const s of b.shots){
    if(!s.refs.every(image)||!s.takes.every(visual)||s.take!==undefined&&!s.takes.includes(s.take))
      return invalid("ショットの参照素材・採用テイクを確認してください。");
  }
});
export type Timeline=z.infer<typeof projectSchema>["timeline"];
export type Source=Timeline["sources"][number];
export type Track=Timeline["tracks"][number];
export type Clip=Timeline["clips"][number];
