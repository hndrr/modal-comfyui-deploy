import {memo} from "react";

const icons={
  Create:"M4 20l4-1L21 6l-3-3L5 16z M14 7l3 3M5 3v6M2 6h6m11 9v6m-3-3h6",
  Music:"M3 10v4m4-9v14m5-17v20m5-15v10m4-8v6",
  Editor:"M3 4h18v6H3zM3 14h8v6H3zm12 0h6v6h-6zM8 4v6",
  Library:"M4 4v16M8 4v16m4-16v16m4-15 5 14",
  Tools:"M3 9V3h6M3 3l7 7m11 5v6h-6m6 0-7-7M3 15v6h6M15 3h6v6",
  search:"M16 16l5 5M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 1 1 15 0",
  menu:"M3 6h18M3 12h18M3 18h18",
  settings:"M3 7h3m4 0h11M8 5a2 2 0 1 0 .01 0M3 17h11m4 0h3m-5-2a2 2 0 1 0 .01 0",
  download:"M12 3v12m-5-5 5 5 5-5M4 15v5h16v-5",
  play:"M7 4l13 8-13 8z",pause:"M7 5h3v14H7zM15 5h3v14h-3z",add:"M4 12h16M12 4v16",
  reuse:"M4 11a8 8 0 1 1 1 6M4 5v6h6",undo:"M9 5l-6 6 6 6M3 11h11q7 0 7 8",
  redo:"M15 5l6 6-6 6M21 11H10q-7 0-7 8",cut:"M10 7a3 3 0 1 1-6 0 3 3 0 1 1 6 0m0 10a3 3 0 1 1-6 0 3 3 0 1 1 6 0M9 9l12 12M9 15 21 3",
  copy:"M8 8h12v13H8zM4 16V3h12",remove:"M4 6h16m-14 0 1 15h10l1-15M9 6V3h6v3m-5 4v7m4-7v7",
  star:"M12 2l3.2 6.5 7.1 1-5.2 5 1.3 7.1L12 18.2l-6.4 3.4 1.3-7.1-5.2-5 7.1-1z",
  prev:"M5 5v14M19 5 8 12l11 7z",next:"M19 5v14M5 5l11 7-11 7z",
  loop:"M4 11V7h15l-3-3m4 9v4H5l3 3",
  folder:"M3 5h7l2 2h9v12H3z",
  upload:"M12 16V4m-5 5 5-5 5 5M4 15v5h16v-5",
};
export function Icon({name,size=18}:{name:keyof typeof icons;size?:number}){
  return <svg viewBox="0 0 24 24" width={size} height={size} fill={name==="play"||name==="pause"?"currentColor":"none"} stroke="currentColor" strokeWidth="1.65" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d={icons[name]}/></svg>
}
export function Tool({name,label,act,active,disabled}:{name:keyof typeof icons;label:string;act:()=>void;active?:boolean;disabled?:boolean}){
  return <button type="button" className="icon-btn" aria-label={label} disabled={disabled} title={label} aria-pressed={active} onClick={act}><Icon name={name}/></button>
}
export const Wave=memo(function Wave({data,start=0,end=1}:{data:Float32Array|number[];start?:number;end?:number}){
  const count=160;
  let d="";
  for(let i=0;i<count;i++){
    const from=Math.floor(data.length*(start+(end-start)*i/count)),to=Math.ceil(data.length*(start+(end-start)*(i+1)/count));
    let v=.025;
    for(let j=from;j<to&&j<data.length;j++)v=Math.max(v,Math.min(1,data[j]));
    d+="M"+(i+.5)+" "+(20-19*v).toFixed(1)+"v"+(38*v).toFixed(1);
  }
  return <svg className="wave" viewBox="0 0 160 40" preserveAspectRatio="none" aria-hidden="true"><path stroke="currentColor" strokeWidth=".7" d={d}/></svg>
});
export function Empty({page,title,hint}:{page:"Create"|"Music"|"Editor"|"Library"|"Tools";title:string;hint:string}){
  return <div className="empty"><div className="empty-mark"><Icon name={page} size={28}/></div><h2>{title}</h2><p>{hint}</p></div>
}
export function Region({from,to,limit,change}:{from:number;to:number;limit:number;change:(a:number,b:number)=>void}){
  return <div className="region"><span>区間</span>
    <input type="number" aria-label="開始秒" min="0" max={limit} step=".01" value={Number(from.toFixed(3))} onChange={e=>change(Math.min(limit,Math.max(0,+e.target.value)),to)}/>
    <span>–</span><input type="number" aria-label="終了秒" min="0" max={limit} step=".01" value={Number(to.toFixed(3))} onChange={e=>change(from,Math.min(limit,Math.max(0,+e.target.value)))}/> 秒
  </div>
}
