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
const clip=z.object({id,source:id,track:id,start:time,offset:time,length:time.positive(),fadeIn:time,fadeOut:time,
  startGain:level,peakGain:level,endGain:level});
export const projectSchema=z.object({name:z.string().trim().min(1).max(120),timeline:z.object({
  sources:z.array(source),tracks:z.array(track),clips:z.array(clip),master:z.number().min(0).max(2),
  from:time,to:time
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
    t.clips.every(c=>sources.has(c.source)&&(c.track==="video"?sources.get(c.source)!=="audio":tracks.has(c.track)&&sources.get(c.source)!=="image"));
});
export type Timeline=z.infer<typeof projectSchema>["timeline"];
export type Source=Timeline["sources"][number];
export type Track=Timeline["tracks"][number];
export type Clip=Timeline["clips"][number];
