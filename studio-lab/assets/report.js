'use strict';
const icons={flow:'M3 4h7v6H3z M14 14h7v6h-7z M6.5 10v7H14 M10 7h7v7',ab:'M3 4h7v16H3z M14 4h7v16h-7z',clock:'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0 M12 7v5l3 2',tick:'M5 12l4 4L19 6',ok:'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0 M8 12l3 3 5-6',go:'M5 12h14m-5-5 5 5-5 5',doc:'M5 3h10l4 4v14H5zM14 3v5h5M8 12h8m-8 4h6',edit:'M15 5l4 4M4 20l5-1L21 7l-4-4L5 15z',copy:'M9 8h11v13H9z M5 16H3V3h12v2',search:'M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 1 1 15 0m-2 5.5 5 5',play:'M8 6l11 6-11 6z',movie:'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0M10 8l6 4-6 4z',film:'M2 4h20v16H2z M6 4v16M18 4v16M2 9h4m-4 6h4M18 9h4m-4 6h4',image:'M3 4h18v16H3zM3 17l6-6 4 4 3-3 5 5M16 8a1 1 0 1 1-2 0 1 1 0 1 1 2 0',in:'M4 5h16v6M4 15v4h16v-4M12 3v12m-4-4 4 4 4-4',stack:'M2 7l10-5 10 5-10 5zM2 12l10 5 10-5M2 17l10 5 10-5',out:'M3 4h18v16H3z M8 4v16m4-11h5m-5 5h4',code:'M7 6l-5 6 5 6m10-12 5 6-5 6M14 3l-4 18',info:'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0M12 11v5m0-9v.5',close:'M6 6l12 12M6 18L18 6',export:'M12 3v12m-5-5 5 5 5-5M4 15v5h16v-5',import:'M12 15V3m-5 5 5-5 5 5M4 15v5h16v-5',full:'M3 9V3h6m6 0h6v6M3 15v6h6m6 0h6v-6',arrow:'M9 5l7 7-7 7',prev:'M15 5l-7 7 7 7',activity:'M2 12h4l3-8 5 16 3-8h5',dots:'M5 4h15v16H5zM8 8h9m-9 4h9m-9 4h5',pin:'M12 21s-7-8-7-12a7 7 0 1 1 14 0c0 4-7 12-7 12zM14 9a2 2 0 1 1-4 0 2 2 0 0 1 4 0',disk:'M4 4h13l3 3v13H4zM8 4v6h8V4M8 20v-6h8v6',bar:'M4 20V9m8 11V3m8 17V12',rev:'M4 10a8 8 0 1 1 1 7M4 4v6h6m2-3v5l3 2',cube:'M12 2l9 5v10l-9 5-9-5V7z M3 7l9 5 9-5M12 12v10'};
const ico=k=>k?`<svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="${icons[k]}"/></svg>`:'',e=x=>String(x??'').replace(/[&<>"']/g,a=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[a])),nn=x=>Number(x).toLocaleString('en-US',{maximumFractionDigits:3}),pad=n=>String(n).padStart(2,'0'),fmt=n=>Math.floor(Math.round(n)/60)+'′'+pad(Math.round(n)%60)+'″',sec=n=>n==null?'未返回':Number(n.toFixed(2))+' s',kv=o=>Object.entries(o).map(([k,v])=>`<span>${e(k)}</span><span>${e(v)}</span>`).join(''),json=o=>typeof o==='string'?o:JSON.stringify(o,null,2),parse=s=>{try{return JSON.parse(s)}catch{return s}},metric=(n,l)=>`<div class="metric"><span>${l}</span><b>${n}</b></div>`;
const btn=(name,action,ic='',cls='',tip='')=>`<button type="button" class="btn ${cls}" data-do="${e(action)}" ${tip?'title="'+e(tip)+'"':''}>${ico(ic)}${name}</button>`, ib=(ic,key,tip)=>`<button type="button" title="${e(tip)}" aria-label="${e(tip)}" class="iconbtn plain" data-do="${e(key)}">${ico(ic)}</button>`,link=(name,key,ic='')=>`<button class="link" data-do="${e(key)}">${name}${ico(ic)}</button>`,pill=(s,c='',ic='')=>`<span class="pill ${c}">${ico(ic)}${s}</span>`, ph=(a,k,r='')=>`<div class="phead"><h3>${ico(k)}${a}</h3>${r}</div>`,box=(head,body,c='')=>`<section class="panel ${c}">${head}<div class="pad">${body}</div></section>`,details=(name,v,open=false)=>`<details ${open?'open':''}><summary>${name}</summary><div class="dd">${v}</div></details>`,pre=v=>`<pre class="payload">${e(json(v))}</pre>`,raw=(name,v,open=false)=>details(name,pre(v),open),tabs=(labels,key,value,c='')=>`<div class="tabs ${c}">${labels.map((l,i)=>`<button data-do="${key}:${i}" class="${i===value?'on':''}" aria-pressed="${i===value}">${l}</button>`).join('')}</div>`,chips=(labels,key,value)=>`<div class="chiprow">${labels.map((l,i)=>`<button data-do="${key}:${i}" class="${i===value?'on':''}">${l}</button>`).join('')}</div>`;
const logo=`<div class="brand"><svg viewBox="0 0 32 32" style="stroke:none" aria-hidden="true"><rect width="32" height="32" rx="9" fill="#057b6d"/><g fill="white"><rect x="6" y="7" width="8" height="8" rx="2"/><rect x="18" y="17" width="8" height="8" rx="2"/><path d="M18 7h8v3h-8zM18 12h8v3h-8zM6 17h8v3H6zM6 22h8v3H6z" opacity=".65"/></g></svg>Studio Lab</div>`;

// The embedded JSON is immutable. The browser only edits a separate draft dictionary.
const $=q=>document.querySelector(q), main=$('#main'), pop=$('#pop');
const d=JSON.parse($('#raw').textContent);$('#raw').remove();
const preview=d.mode==='请求预览', historyMode=d.mode==='历史回放';
const logName=preview?'待发请求':'调用记录', processName=preview?'请求预览':historyMode?'归档信息':'执行记录';
const usageName=preview?'预览统计':'阶段用量', recordUnit=preview?' 条':' 次';
const stages=['剧本','地点平面图','导演分镜','资产','首帧与提示词','视频与交付'];
const stageIcons=['doc','pin','film','stack','image','movie'];
const statuses={reused:['复用','teal','rev'],ok:['完成','teal','ok'],error:['失败','danger','info'],planned:['待运行','','clock'],skipped:['未运行','','dots'],partial:['部分完成','amber','info']};
const status=s=>preview&&s.status==='planned'?['未发送','teal','doc']:statuses[s.status]||['状态未知','','info'];
const badge=s=>pill(...status(s)), num=n=>n==null?'—':nn(n), duration=n=>n==null?'—':Number(n)>=60?fmt(n):sec(+n);
const nonempty=x=>x!=null&&x!==''&&(!Array.isArray(x)||x.length>0);
const clip=(x,limit=80)=>{const s=String(x||'').trim().replace(/\s+/g,' ');return s.length>limit?s.slice(0,limit)+'…':s};
const empty=(s)=>`<p class="hint">${e(s)}</p>`;
const sources=d.groups, active=s=>s.status!=='skipped', isImage=x=>x?.mime?.startsWith('image/'), isVideo=x=>x?.mime?.startsWith('video/');
// In preview mode a model request or a planned media submission is an unsent draft.
const entries=s=>preview?[...s.calls,...(s.raw?.['媒体请求']||[]).map(j=>({title:'媒体请求 · '+j.key,model:j.model,messages:j}))]:s.calls;
const preferred=s=>Math.max(0,s.outputs.findIndex(s.id===6?isVideo:isImage));
let group=0,page=0,stg=d.end-1,selected=0,side=0,filter=-1,current=0,tab=0,search='',errors=false,compareKey='',editorKey='',draft={},persisted=true;
let toast;
const records=sources.map(g=>g.stages.flatMap((s,i)=>entries(s).map(c=>({...c,stage:i}))));
const stage=()=>sources[group].stages[stg], sum=(arr,f)=>arr.filter(x=>x[f]!=null).reduce((a,x)=>a+Number(x[f]),0);
function tokenCount(arr){
 const r=arr.filter(x=>x.input!=null||x.output!=null);
 if(!r.length)return '—';
 return nn(sum(r,'input')+sum(r,'output'))+(arr.some(x=>x.input==null||x.output==null)?' *':'')
}
const mediaUrls=new Map(), items=[], templates=new Map();
sources.forEach((g,gi)=>g.stages.forEach(s=>[...s.inputs,...s.outputs].forEach(x=>{
 x.id=items.length;x.group=gi;x.stage=s.id;items.push(x);
 if(x.edit&&typeof x.text==='string'){
   x.dk=JSON.stringify([g.name,x.edit]);
   templates.set(x.dk,x)
 }
})));
let refIndex=0;
const refGroups=sources.map((g,gi)=>{
 const pairs=new Map();
 for(const stage of g.stages.slice(4,6)){
  for(const row of stage.ref_sets||[]){
   if(!pairs.has(row.segment))pairs.set(row.segment,{sid:row.segment});
   pairs.get(row.segment)[stage.id]=row;
   for(const x of row.images){
    x.id=items.length;x.group=gi;x.stage=stage.id;items.push(x);
   }
  }
 }
 return [...pairs.values()];
});
const refRows=()=>refGroups[group];
const segmentLabel=sid=>/^segment_\d+$/.test(sid)?'第 '+sid.slice(8)+' 段':sid;
function currentRef(s){
 const x=s.outputs[selected];
 return refRows().findIndex(r=>r.sid===x?.key||r.sid===x?.detail?.segment_id||r.sid===x?.detail?.key);
}
// The newest editable value wins; never export a stale input as a later-stage output.
for(const x of items)if(x.dk&&templates.get(x.dk).text!==x.text)delete x.dk;
function media(x){
 if(!mediaUrls.has(x.media)){
  const block=$('#m'+x.media), raw=block.textContent.trim(),parts=[];
  for(let i=0;i<raw.length;i+=65536){
   const s=atob(raw.slice(i,i+65536)),u=new Uint8Array(s.length);
   for(let j=0;j<u.length;j++)u[j]=s.charCodeAt(j);
   parts.push(u)
  }
  mediaUrls.set(x.media,URL.createObjectURL(new Blob(parts,{type:x.mime})));
  block.remove()
 }
 return mediaUrls.get(x.media)
}
function image(x){return `<img alt="${e(x.name)}" src="${media(x)}" decoding="async">`}
function mediaPanel(x,cls='mainimage'){
 if(isImage(x))return `<button class="thumb ${cls}" data-do="zoom:${x.id}" title="点击放大">${image(x)}<span class="zoom">${ico('full')}</span></button>`;
 if(isVideo(x))return `<video controls preload="metadata" playsinline src="${media(x)}"></video>`;
 return x.missing?empty(x.missing):''
}
function showToast(t){const n=$('#toast');n.textContent=t;n.className='show';clearTimeout(toast);toast=setTimeout(()=>n.className='',2000)}
function modal(title,body,cls=''){
 pop.className=cls;pop.innerHTML=`<div class="modalhead between"><h2>${title}</h2>${ib('close','close','关闭')}</div><div class="modalbody">${body}</div>`;
 if(!pop.open)pop.showModal();pop.scrollTop=0
}
function controls(x){
 return `<div class="toolbar">${x.dk&&Object.hasOwn(draft,x.dk)?pill('有草稿','amber'):''}${x.text?ib('copy','copy:'+x.id,'复制原文'):''}${x.dk?btn('改写','edit:'+x.id,'edit'):''}</div>`
}
function textPanel(x,showMedia=false){
 if(!x)return empty('没有选中产物。');
 return `${showMedia?mediaPanel(x):''}<div class="between mt mobilewrap"><h4>${e(x.name)}</h4>${controls(x)}</div>
 ${x.key?'<div class="sm mono tiny">'+e(x.key)+'</div>':''}
 ${x.text?'<div class="prompt mt scroll">'+e(x.text)+'</div>':''}
 ${x.dk&&Object.hasOwn(draft,x.dk)?details('人工草稿 · 未重新运行',pre(draft[x.dk])):''}
 ${nonempty(x.detail)?raw('查看结构化数据',x.detail,!x.text):''}`
}
const listref=x=>x.key||x.name;
const select=(k,options,sel)=>`<select aria-label="${e(k)}" data-select="${k}">${options.map((v,i)=>`<option value="${i}" ${i===sel?'selected':''}>${e(v)}</option>`).join('')}</select>`;
function nav(){
 $('#nav').innerHTML=logo+`<nav class="navlinks" aria-label="报告页面">${[preview?'流程预览':'流程回放','实验对比',logName].map((n,i)=>`<button data-do="nav:${i}" class="navitem ${i===page?'on':''}">${ico(['flow','ab','activity'][i])}${n}${i?'<span class="cnt">'+[0,sources.length,records[group].length][i]+'</span>':''}</button>`).join('')}${refGroups.some(rows=>rows.length)?`<button data-do="nav:3" class="navitem ${page===3?'on':''}">${ico('image')}分段参考图</button>`:''}</nav>
 <div class="end row"><span class="row sm off">${ico('disk')}离线报告</span><span class="split off"></span>${btn('修改草稿'+(Object.keys(draft).length?' · '+Object.keys(draft).length:''),'drafts','edit',Object.keys(draft).length?'sel':'')}${ib('info','about','报告说明')}</div>`
}
function heading(){
 const gs=sources[group].stages, logs=records[group], times=gs.filter(q=>q.seconds!=null&&q.status!=='reused');
 const frames=gs[4].outputs.filter(isImage).length,videos=gs[5].outputs.filter(isVideo).length;
 const metrics=preview?[['实际调用','activity',0,'次'],['请求预览','doc',logs.length,'条'],['消耗 Token','stack',0,''],['分组','ab',sources.length,'组']]:
 historyMode?[['首帧图','image',frames,'张'],['视频','movie',videos,'条'],['新增调用','activity',0,'次'],['分组','ab',sources.length,'组']]:
 [['阶段耗时合计','clock',times.length?duration(sum(times,'seconds')):'—',''],['模型调用','activity',logs.length,'次'],['已记录 Token','stack',tokenCount(logs),''],['分组','ab',sources.length,'组']];
 const choices=sources.map(x=>x.name);
 return `<div class="between metahead"><div class="grow"><div class="wrap gap12"><h1>${e(d.title)}</h1>${pill(e(d.mode),'teal')}</div>
 <div class="wrap tiny sm"><span>${stages[d.start-1]}${d.end!==d.start?' → '+stages[d.end-1]:''}</span>
 ${d.source?'<span class="split"></span><span class="mono" title="'+e(d.source)+'">'+e(clip(d.source,32))+'</span>':''}
 ${d.version?'<span class="split"></span><span class="mono" title="'+e(d.version)+'">'+e(clip(d.version,22))+'</span>':''}</div></div>
 <div class="stats ${preview||historyMode?'offlineStats':''}">${metrics.map(v=>`<div class="stat"><div class="sm">${ico(v[1])}${v[0]}</div><strong>${v[2]}</strong><small>${v[3]}</small></div>`).join('')}</div></div>
 <div class="between mb mobilewrap">${choices.length>1?`<div class="row mobilewrap"><small>当前组</small>${choices.length<=6?chips(choices.map(v=>e(v)),'group',group):select('实验组',choices,group)}</div>`:pill(e(choices[0]),'','stack')}
 <div class="wrap">${page===0&&frames?btn('首帧图 · '+frames,'stage:4','image',stg===4?'sel':''):''}${page===0&&videos?btn('视频 · '+videos,'stage:5','movie',stg===5?'sel':''):''}${link('查看实验条件与版本','about','info')}</div></div>`
}
function cover(s,i){
 const pics=s.outputs.filter(isImage).slice(0,3);
 if(pics.length)return `<div class="cover mont">${pics.map(image).join('')}</div>`;
 const video=s.outputs.find(isVideo);
 if(video){
  const preview=s.inputs.find(isImage);
  return `<div class="cover video">${preview?image(preview):''}<span class="playIcon">${ico('movie')}</span></div>`
 }
 const first=s.outputs.find(x=>x.text||x.detail);
 if(first){
  return `<div class="cover story"><strong class="ell bl">${e(first.name)}</strong><p>${e(clip(first.text||json(first.detail),70))}</p></div>`
 }
 return `<div class="cover blank">${ico(stageIcons[i])}<span>${status(s)[0]}</span></div>`
}
function graph(){
 return `<div class="graph"><div class="nodes">${sources[group].stages.map((s,i)=>`<button class="node ${i===stg?'active':i===stg-1?'prev':''} ${s.status==='skipped'?'skip':''}" data-do="stage:${i}" aria-pressed="${i===stg}"><div class="ntitle"><span class="nlabel">${pad(i+1)}</span>${stages[i]}<span class="end ${status(s)[1]}">${ico(status(s)[2])}</span></div>
 ${cover(s,i)}
 <div class="nfoot"><span>${status(s)[0]}${s.outputs.length?' · '+s.outputs.length+' 项':''}</span><i>${duration(s.seconds)}</i></div>${i!==5?'<span class="wire"></span>':''}</button>`).join('')}</div></div>`
}
function stageHeader(){
 const s=stage(),n=entries(s).length;
 return `<div class="headrow"><div class="wrap"><span class="idx">${pad(stg+1)}</span><h2>${stages[stg]}</h2>${badge(s)}
 ${n?'<small class="hideMob"> · '+n+(preview?' 条请求，均未发送':' 次调用 · '+tokenCount(s.calls)+' Token')+'</small>':''}</div>
 <div class="wrap">${btn('输入与产物','details','stack')}${nonempty(s.raw)?btn('节点数据','raw','code'):''}${n?btn((preview?'查看请求 · ':'查看调用 · ')+n,'trace','activity','strong'):''}</div></div>
 ${s.note?'<div class="hint '+(s.status==='error'||s.status==='partial'?'warn':'')+' mb">'+e(s.note)+'</div>':''}`
}
function referenceGrid(row,other,small=false){
 if(!row)return empty('没有该段的参考图记录，无法确认。');
 if(!row.images.length)return empty('该版本记录的参考图为 0 张。');
 return `<div class="refgrid ${small?'':'refslots'}">`+row.images.map((x,j)=>{
  const title='Image '+(j+1)+' · '+x.name;
  const sha=x.detail?.content_sha256;
  const matched=sha&&other?.images.findIndex(y=>y.detail?.content_sha256===sha);
  const mark=small||!other||!sha?'':matched>=0?
   `<small class="linkslot">${x.stage===5?'视频':'首帧生图'} Image ${matched+1}</small>`:
   other.images.every(y=>y.detail?.content_sha256)?'<small class="onlyslot">仅本侧使用</small>':'';
  return `<div class="refslot">${isImage(x)?`<button class="thumb" data-do="zoom:${x.id}" title="${e(title)}" aria-label="放大 ${e(title)}">${image(x)}<span class="cap">Image ${j+1}</span></button>`:`<div class="refmiss"><b>Image ${j+1}</b>未嵌入原图</div>`}<small title="${e(x.key)}">${e(x.name)}</small>${mark}</div>`
 }).join('')+'</div>'
}
function referencePage(){
 const rows=refRows();
 if(!rows.length)return empty('当前组未记录首帧或视频的参考图。');
 const pair=rows[refIndex]||rows[0];
 const choices=rows.map(r=>segmentLabel(r.sid));
 const panel=(id,title,icon)=>{
  const row=pair[id],other=pair[id===5?6:5];
  return box(ph(title,icon,row?pill(row.images.length+' 张',id===5?'teal':''):''),`<div class="sm mb">${e(row?.source||'暂无记录')}</div>`+referenceGrid(row,other),'reflane lane'+id)
 };
 return `<div class="between mb mobilewrap"><div class="wrap gap12"><h2>分段参考图</h2>${rows.length<=9?chips(choices.map(e),'refseg',refIndex):select('参考图分段',choices,refIndex)}</div><small>两侧按各自的 Image 顺序编号，点击可放大</small></div>
 <div class="refpair">${panel(5,'首帧生图参考','image')}${panel(6,'视频生成参考','movie')}</div>
 <p class="sm mt">下方标注另一侧相同图片的编号，按原文件摘要匹配。未嵌入的图片保留原编号。</p>`
}
function inputBody(s){
 const pics=s.inputs.filter(isImage), others=s.inputs.filter(x=>!isImage(x));
 const idx=s.id>=5?currentRef(s):-1, row=refRows()[idx]?.[s.id];
 const bound=row?`<h4>${e(segmentLabel(row.segment))} · ${s.id===5?'首帧生图':'视频生成'}参考图</h4><div class="sm mt mb">${e(row.source)} · ${row.images.length} 张</div>${referenceGrid(row,null,true)}<div class="mt mb">${link('并排查看两套参考图','nav:3','go')}</div>`:'';
 const linked=pics.map((x,i)=>`<div><button class="thumb" data-do="item:${x.id}">${image(x)}${s.id<5?`<span class="cap">${pad(i+1)}</span>`:''}</button><small title="${e(x.name)}">${e(x.name)}</small></div>`).join('');
 const otherRows=others.map(x=>`<button class="choice" data-do="item:${x.id}">${ico(isVideo(x)?'film':'doc')}<span class="grow"><b>${e(x.name)}</b><small>${e(clip(x.text||x.key||'',58))}</small></span>${ico('arrow')}</button>`).join('');
 const all=linked?'<div class="refgrid mb">'+linked+'</div>':'';
 return `${bound}${all&&s.id>=5?details('全部上游素材 · '+pics.length+' 张',all,!row):all}
 ${others.length>5&&pics.length?details('文字与其他输入 · '+others.length,otherRows):'<div class="inputRows">'+otherRows+'</div>'}
 ${s.inputs.length?'':empty('阶段快照中未提供单独的输入项。')}
 ${entries(s).length?'<div class="bottom">'+link(preview?'查看待发内容':'查阅实际模型输入','inputs','go')+'</div>':''}`
}
function selector(s){
 const nav=s.outputs.map((x,i)=>`<button data-do="out:${i}" title="${e(x.name)}" class="shot ${i===selected?'on':''}">${isImage(x)?image(x):'<span class="cover blank">'+ico(isVideo(x)?'movie':'doc')+'</span>'}${pad(i+1)}</button>`);
 return s.outputs.length>1?`<div class="film mt">${nav.join('')}</div>`:''
}
function process(s){
 const logs=entries(s);
 return `<div class="dataList mb">${kv(preview?{'阶段状态':status(s)[0],'预览请求':logs.length+' 条','实际调用':'0 次','消耗 Token':0}:historyMode&&!logs.length?{'归档状态':status(s)[0],'留存产物':s.outputs.length+' 项','本次新增调用':'0 次'}:{'阶段状态':status(s)[0],'阶段耗时':duration(s.seconds),'调用次数':s.calls.length,'已记录 Token':tokenCount(s.calls)})}</div>
 ${logs.length?'<div class="scroll">'+logs.map((c,i)=>`<button class="choice" data-do="launch:${i}"><span class="mono">${pad(i+1)}</span><span class="grow"><b>${e(c.title||(preview?'待发请求':'模型调用'))}</b><small>${e(c.model||'')} · ${preview?'未发送':duration(c.seconds)}</small></span>${c.error?pill('失败','danger'):ico('arrow')}</button>`).join('')+'</div>':empty(preview?'这个阶段没有待发请求。':historyMode?'历史产物按快照回放，全程计量见实验说明。':'没有逐轮模型记录。')}
 ${nonempty(s.raw)?'<div class="mt">'+link('查看节点数据','raw','code')+'</div>':''}`
}
function workflow(){
 const s=stage(), list=s.outputs;
 if(selected>=list.length)selected=0;
 const x=list[selected], visual=x?.media!=null;
 let middle=empty(s.status==='skipped'?'本次没有运行这个阶段。':preview?'没有可展示的请求。请查看阶段输入。':'没有可展示的产物。请查看输入和调用记录。');
 if(x){
  middle=`<div class="between mobilewrap mb"><h4>${e(x.name)}</h4><div class="row">${list.length>1?ib('prev','previous','上一项')+pill((selected+1)+' / '+list.length)+ib('arrow','next','下一项'):''}</div></div>
  ${visual?mediaPanel(x):textPanel(x)}
  ${selector(s)}
  <div class="between mt mobilewrap"><span class="sm">${e(clip(x.key||'',32))}</span>${link('展开本项','item:'+x.id,'full')}</div>`
 }
 return `${graph()}${stageHeader()}<div class="tri">
 ${box(ph('阶段输入','in',s.id>=5&&refRows().length?link('分段参考图','nav:3','image'):pill(s.inputs.length+' 项')),inputBody(s))}
 ${box(ph(preview&&s.status==='planned'?'请求内容':'阶段输出','out',list.length>1?select('产物',list.map(x=>x.name),selected):''),middle,'primary')}
 ${box(visual?`<div class="phead">${tabs(['提示词与详情',processName],'side',side,'line')}${ib('full','item:'+x.id,'打开产物')}</div>`:ph(processName,'activity'),visual&&side===0?(x.text||x.detail?textPanel(x):empty('这里仅有媒体文件。')+process(s)):process(s),'last')}
 </div>`
}


function stageSelect(){return `<div class="wrap mb">${chips(stages.map(v=>e(v)),'compareStage',stg)}${link(preview?'预览统计':'查看组间用量','usage','bar')}</div>`}
function comparable(){
 const all=new Map();
 for(const g of sources){
  const seen=new Map();
  for(const x of g.stages[stg].outputs){
   const key=listref(x), num=seen.get(key)||0;
   x.compare=JSON.stringify([key,num]);seen.set(key,num+1);
   if(!all.has(x.compare))all.set(x.compare,x.name+(num?' · '+(num+1):''))
  }
 }
 return [...all.entries()]
}
function compareText(record){
 if(!record)return '';
 if(preview && Array.isArray(record.detail) && record.detail[0]?.content){
   return record.detail.map(m=>typeof m.content==='string'?m.content:JSON.stringify(m.content||'')).join('\n');
 }
 return String(record.text||'');
}
function excerpt(record,other,first){
 if(!record || !other || sources.length<2)return '';
 const a=compareText(record),b=compareText(other);
 if(!a&&!b)return '';
 const label=first?'与第二组比较':'与第一组比较';
 if(a===b)return '<p class="hint mb">'+label+' · 文本相同</p>';
 let p=0,q=0,n=Math.min(a.length,b.length);
 while(p<n&&a[p]===b[p])p++;
 while(q<n-p&&a[a.length-1-q]===b[b.length-1-q])q++;
 const end=a.length-q,cut=end-p>225;
 const lead=(p>48?'…':'')+a.slice(Math.max(0,p-48),p);
 const tail=cut?'…':a.slice(end,end+60)+(q>60?'…':'');
 const change=a.slice(p,Math.min(p+225,end))||'〔此处无文字〕';
 return '<div class="hint mb" style="overflow-wrap:anywhere"><b>'+label+' · '+(cut?'首处差异节选':'差异所在片段')+'</b><br>'+e(lead)+'<mark style="background:#ffedb7;color:#674009">'+e(change)+'</mark>'+e(tail)+'</div>';
}
function compare(){
 const candidates=comparable();
 if(!candidates.find(([k])=>k===compareKey))compareKey=candidates[0]?.[0]||'';
 const cols=sources.map((g,i)=>{
  const s=g.stages[stg],x=s.outputs.find(q=>q.compare===compareKey);
  return box(ph(e(g.name),'ab',badge(s)),`<div class="metrics mb">${preview?metric(entries(s).length,'预览请求')+metric(0,'实际调用'):historyMode&&!s.calls.length?metric(s.inputs.length,'留存输入')+metric(s.outputs.length,'留存产物'):metric(duration(s.seconds),'耗时')+metric(tokenCount(s.calls),'Token')}</div>
    ${s.note?'<p class="sm mb">'+e(s.note)+'</p>':''}
    ${excerpt(x,sources[i?0:1]?.stages[stg].outputs.find(q=>q.compare===compareKey),i===0)}
    ${x?textPanel(x,true):empty(candidates.length?'这组没有对应产物。':'这个阶段没有可对照的输出。')}
    <div class="bottom">${link('查看本组流程','review:'+i,'arrow')}</div>`)
 });
 return `${stageSelect()}<div class="headrow"><div class="wrap"><h2>${stages[stg]} · 对照</h2>${pill(sources.length+' 组','teal')}</div>
 ${candidates.length?select('对照产物',candidates.map(q=>q[1]),candidates.findIndex(([k])=>k===compareKey)):''}</div>
 <p class="hint mb">${preview?'对照各组独立组装的请求。所有请求均未发送。':sources.length<2?'这份报告只有一组。多组运行时会在这里并排展示同一产物。':'按产物标识或名称配对。对比前请核对各组的上游输入、模型与分段。'}</p>
 <div class="gallery compare" style="--n:${Math.min(3,sources.length)}">${cols.join('')}</div>`
}
function payload(label,x,open){
 if(!nonempty(x))return '';
 const body=typeof x==='string'?parse(x):x;
 return raw(label,body,open)
}
function logs(){
 return `<div class="headrow"><div class="wrap"><h2>${logName}</h2>${pill(records[group].length+recordUnit,'teal')}</div><div class="row">${preview?pill('实际调用 0 次') :btn(errors?'全部状态':'仅显示异常','errors','activity',errors?'sel':'')}${link(usageName,'usage','bar')}</div></div>
 <div class="panel pad mb"><div class="between mobilewrap">${chips(['全部阶段',...stages],'scope',filter+1)}<input style="width:224px" id="find" aria-label="搜索${logName}" placeholder="搜索模型、步骤或工具" value="${e(search)}"></div></div>
 <div class="logs"><section class="panel"><div class="pad sm">当前组 · ${e(sources[group].name)}</div><div class="results" id="matches"></div></section><section class="grow" id="detail"></section></div>`
}
function showLog(){
 const arr=records[group],list=arr.map((x,i)=>[x,i]).filter(([x,i])=>(filter===-1||x.stage===filter)&&(!errors||x.error)&&(!search||[x.title,x.model,i+1,stages[x.stage],JSON.stringify(x.tools||'')].join(' ').toLowerCase().includes(search.toLowerCase())));
 const matches=$('#matches'), pane=$('#detail');
 if(!list.some(([x,i])=>current===i))current=list[0]?.[1];
 matches.innerHTML=`<div class="sm mb">共 ${list.length}${recordUnit}</div>`+list.map(([x,i])=>`<button data-do="record:${i}" class="choice ${i===current?'on':''}"><span class="code">${pad(i+1)}</span><span class="grow"><b>${e(x.title||(preview?'待发请求':'模型调用'))}</b><small>${stages[x.stage]} · ${preview?'未发送':duration(x.seconds)}</small></span>${x.error?pill('异常','danger'):ico('arrow')}</button>`).join('');
 if(current==null){pane.innerHTML=empty('没有符合条件的'+logName+'。可以切换阶段或清空筛选。');return}
 const it=matches.querySelector('.choice.on');
 if(it){const y=it.getBoundingClientRect(),r=matches.getBoundingClientRect();if(y.top<r.top||y.bottom>r.bottom)matches.scrollTop+=y.top-r.top-25}
 const x=arr[current],t=x.tools,ms=x.messages;
 let content='';
 if(tab===1){
  if(Array.isArray(ms))content=ms.map((m,i)=>payload(pad(i+1)+' · '+e(m?.name||m?.title||({human:'用户输入',system:'系统指令',user:'用户消息',tool:'工具回执',ai:'模型回复',assistant:'模型回复'})[m?.role||m?.type]||'输入信息'),m,ms.length===1)).join('');
  else content=payload(preview?'待发内容':'模型输入',ms,true);
 }else if(tab===0){
  if(nonempty(t))content+=Array.isArray(t)?t.map((v,i)=>payload(pad(i+1)+' · '+e(v?.name||v?.tool||'工具调用'),v,i===0)).join(''):payload('工具调用与回执',t,true);
  content+=payload('模型输出',x.reply,true);
 }else if(preview)content=pre({阶段:stages[x.stage],模型:x.model,状态:'未发送',标题:x.title});
 else content=pre(Object.fromEntries(Object.entries(x).filter(([k])=>!['tools','messages','reply'].includes(k))));
 pane.innerHTML=box(`<div class="phead"><div class="wrap"><span class="idx">#${pad(current+1)}</span><h3>${e(x.title||(preview?'请求信息':'调用信息'))}</h3>${pill(stages[x.stage])}</div>${link('回看阶段','stage:'+x.stage,'arrow')}</div>`,
 `<div class="mono mb">${e(x.model||'模型未记录')}</div>${preview?'<div class="hint mb">仅预览组装内容，未发送请求，未消耗 Token。</div>':`<div class="metrics mb">${metric(duration(x.seconds),'耗时')+metric(num(x.input),'输入 Token')+metric(num(x.output),'输出 Token')+metric(num(x.reasoning),'推理 Token')}</div>`}
 ${x.error?'<div class="hint warn mb">'+e(x.error)+'</div>':''}
 ${preview?tabs(['待发内容','请求信息'],'previewtab',tab-1,'big'):tabs(['模型输出与工具','模型输入','调用信息'],'logtab',tab,'big')}<div class="mt">${content||empty('本轮未记录该部分内容。')}</div>`)
}
function usage(){
 if(preview)return modal('按阶段查看预览请求',`<p class="hint mb">本次实际调用 0 次，消耗 0 Token。按组统计待发送的写词与媒体请求，每条只计一次。</p>${sources.map(g=>`<h3 class="mt">${e(g.name)}</h3>${g.stages.map((s,i)=>`<div class="wrap choice"><b class="grow">${stages[i]}</b>${badge(s)}<span>写词 ${s.calls.length} 条</span><span>媒体 ${entries(s).length-s.calls.length} 条</span></div>`).join('')}`).join('')}`)

 modal('按阶段查看用量',`<p class="hint mb">每项显示阶段耗时、模型调用次数和有记录的输入与输出 Token 总和。缺少用量时显示“—”，部分缺失标记 *。推理已计入输出，缓存已计入输入。</p>${sources.map(g=>`<h3 class="mt">${e(g.name)}</h3>${g.stages.map((s,i)=>`<div class="wrap choice"><b class="grow">${stages[i]}</b>${badge(s)}<span>${duration(s.seconds)}</span><span>${s.calls.length} 次</span><span>${tokenCount(s.calls)} Token</span></div>`).join('')}`).join('')}`)
}
function about(){
 const notes=Array.isArray(d.notes)?d.notes:[d.notes];
 modal('实验条件与版本',`<div class="dataList">${kv({'来源':d.source||'未注明','生产代码版本':d.version||'未记录','模式':d.mode,'实验区间':stages[d.start-1]+' → '+stages[d.end-1],'分组':sources.map(g=>g.name).join('、')})}</div><hr>
 <div class="reader">${notes.map(t=>'<p>'+e(t)+'</p>').join('')}<p>节点按制作顺序排列。输入项展示阶段可用的资料，${preview?'逐条展示拟发送的请求，本次没有模型调用或 Token 消耗。':'模型实际接收的消息以逐轮记录为准。每个阶段的耗时可包含并行任务。'}</p><p>标注“复用”的结果来自上游快照。人工改写会另存为草稿，不替换历史输出，也不会直接调用模型。</p><p>本页离线可用，保留了实验内容与已嵌入的媒体。请在授权范围内分享。</p></div>${link(usageName,'usage','arrow')}`)
}
function stageDetails(){
 const s=stage();
 modal(stages[stg]+' · 输入与产物',`<div class="framepair">${[s.inputs,s.outputs].map((xs,j)=>`<section><h3 class="mb">${j?'阶段输出':'阶段输入'} · ${xs.length}</h3>${xs.map((x,i)=>`<button class="choice" data-do="item:${x.id}"><span class="mono">${pad(i+1)}</span>${isImage(x)?image(x):''}<span class="grow">${e(x.name)}<small>${e(clip(x.key||x.text||'',58))}</small></span>${ico('arrow')}</button>`).join('')}</section>`).join('')}</div>`,'wide')
}
const draftId='studio-lab:'+d.report_id;
function loadDraft(v){
 const out={};for(const [k,s]of Object.entries(v||{})){if(templates.has(k)&&typeof s==='string'&&s!==templates.get(k).text)out[k]=s}return out
}
try{draft=loadDraft(JSON.parse(localStorage.getItem(draftId)||'{}'))}catch{persisted=false}
function storeDraft(){
 try{localStorage.setItem(draftId,JSON.stringify(draft));persisted=true}catch{persisted=false}
}
function showDrafts(){
 const keys=Object.keys(draft);
 modal('人工修改 · '+keys.length+' 项',`<div class="hint mb">${persisted?'草稿单独保存在当前浏览器，分享原报告不会带上这些修改。':'当前草稿只保留在本页，请在关闭前导出。'}导出后交给 Codex，使用原始输入与对应分组重新测试。</div>${keys.map(k=>{const x=templates.get(k);return `<div class="between mobilewrap mt"><h4>${e(sources[x.group].name+' · '+x.name)}</h4><div class="row">${btn('继续编辑','edit:'+x.id,'edit')}${btn('移除','remove:'+x.id)}</div></div>${details('对照原文与修改','<div class="framepair"><div>'+pre(x.text)+'</div><div>'+pre(draft[k])+'</div></div>')}`}).join('')||'<p class="pad center">暂无草稿，可在支持编辑的文字旁点击「改写」。</p>'}
 <div class="between bottom">${btn('导入草稿','import','import')}${keys.length?btn('导出草稿 JSON','export','export','strong'):''}</div>`)
}
function edit(x){
 if(!x?.dk)return;
 editorKey=x.dk;
 modal('改写草稿 · '+e(x.name),`<p class="hint tip mb">${e(sources[x.group].name)} · ${stages[x.stage-1]}　只保存副本，不会改动原任务。</p><div class="framepair"><section><h4 class="mb">原始内容</h4><div class="scroll prompt" style="height:320px">${e(x.text)}</div></section><section><h4 class="mb">人工修改</h4><textarea id="editor" aria-label="人工修改" style="height:320px">${e(draft[x.dk]??x.text)}</textarea></section></div>
 <div class="between mt">${btn('恢复原文','revert','rev')}<div class="row">${btn('取消','close')}${btn('保存草稿','save','disk','strong')}</div></div>`,'wide')
}
function exportDraft(){
 const changes=Object.entries(draft).map(([k,value])=>{const x=templates.get(k);return {field:x.edit,original:x.text,value,group:sources[x.group].name}});
 const data=new Blob([JSON.stringify({source:d.source,changes},null,2)],{type:'application/json'});
 const a=document.createElement('a');a.href=URL.createObjectURL(data);a.download='studio-lab-'+d.report_id.slice(0,8)+'-修改草稿.json';pop.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(a.href),2000)
}
$('#upl').onchange=async ev=>{
 const file=ev.target.files[0];if(!file)return;
 try{
  const v=JSON.parse(await file.text());
  if(v.source!==d.source||!Array.isArray(v.changes)||!v.changes.length)throw Error();
  const add={};for(const z of v.changes){
   const k=JSON.stringify([z.group,z.field]),x=templates.get(k);
   if(!x||x.text!==z.original||typeof z.value!=='string'||Object.hasOwn(add,k))throw Error();
   add[k]=z.value
  }
  if(Object.keys(add).some(k=>Object.hasOwn(draft,k))&&!confirm('覆盖本地的同字段草稿？'))return;
  draft=loadDraft({...draft,...add});storeDraft();draw();showDrafts()
 }catch{alert('导入失败。请核对来源、分组、字段名和修改前的原文。')}
};
async function copy(x){
 try{await navigator.clipboard.writeText(x.text);if(!pop.open)showToast('原文已复制')}
 catch{modal('手动复制原文',pre(x.text))}
}
function draw(up=false){
 if(pop.open)pop.close();
 nav();main.innerHTML=heading()+[workflow,compare,logs,referencePage][page]()+`<footer><span>Studio Lab　/　${preview?'预览请求均未发送':historyMode?'历史回放 · 未重新生成':'* 表示部分调用缺少用量'}</span>${link('实验说明','about','info')}</footer>`;
 if(page===2)showLog();
 if(page===0){
  const g=$('.graph'),n=$('.node.active');
  if(g.scrollWidth>g.clientWidth)g.scrollLeft=n.offsetLeft+n.clientWidth/2-g.clientWidth/2
 }
 if(up)window.scrollTo(0,0)
}
function logsOpen(scope=-1,round=0,section=0){
 page=2;filter=scope;current=scope===-1?0:records[group].findIndex(x=>x.stage===scope)+round;
 errors=false;search='';tab=preview?1:section
}
function act(code){
 const [action,value]=code.split(':'),n=Number(value),x=items[n],s=stage();
 let up=false;
 switch(action){
 case 'refseg':refIndex=n;break;
 case 'nav':if(n===3&&page===0&&stg>=4)refIndex=Math.max(0,currentRef(s));page=n;if(page===2)logsOpen();if(page===1){comparable();compareKey=s.outputs[selected]?.compare||''}up=true;break;
 case 'group':{
  const sid=refRows()[refIndex]?.sid;group=n;refIndex=Math.max(0,refRows().findIndex(r=>r.sid===sid));
 }selected=preferred(stage());side=0;current=0;break;
 case 'stage':page=0;stg=n;selected=preferred(stage());side=0;up=true;break;
 case 'compareStage':stg=n;compareKey='';break;
 case 'review':group=n;page=0;side=0;selected=Math.max(0,stage().outputs.findIndex(t=>t.compare===compareKey));up=true;break;
 case 'out':selected=n;side=0;break;
 case 'previous':case 'next':selected=(selected+(action==='next'?1:-1)+s.outputs.length)%s.outputs.length;side=0;break;
 case 'side':side=n;break;
 case 'item':modal(e(x.name),textPanel(x,true));return;
 case 'zoom':modal(e((x.detail?.slot?'Image '+x.detail.slot+' · ':'')+x.name)+'　<small>点击切换原尺寸</small>',image(x),'view');return;
 case 'copy':copy(x);return;
 case 'close':pop.close();return;
 case 'raw':modal(stages[stg]+' · 节点数据',pre(s.raw),'wide');return;
 case 'details':stageDetails();return;
 case 'trace':case 'inputs':case 'launch':logsOpen(stg,n||0,action==='inputs'?1:0);up=true;break;
 case 'record':current=n;showLog();if(innerWidth<781)$('#detail').scrollIntoView({block:'start'});return;
 case 'scope':logsOpen(n-1);break;
 case 'errors':errors=!errors;break;
 case 'previewtab':tab=n+1;showLog();return;
 case 'logtab':tab=n;showLog();return;
 case 'drafts':showDrafts();return;
 case 'edit':edit(x);return;
 case 'revert':$('#editor').value=templates.get(editorKey).text;return;
 case 'save':draft=loadDraft({...draft,[editorKey]:$('#editor').value});storeDraft();draw();showToast(persisted?'已更新本地草稿':'已暂存，关闭前请导出');return;
 case 'remove':if(confirm('移除这项本地草稿？')){delete draft[x.dk];storeDraft();draw();showDrafts()}return;
 case 'export':exportDraft();return;
 case 'import':$('#upl').value='';$('#upl').click();return;
 case 'usage':usage();return;
 case 'about':about();return;
 default:return
 }
 draw(up)
}
document.addEventListener('click',ev=>{
 const target=ev.target.closest('[data-do]');
 if(target){act(target.dataset.do);return}
 if(ev.target.matches('dialog.view img'))ev.target.classList.toggle('expand');
 if(ev.target===pop&&ev.clientX!==0){let r=pop.getBoundingClientRect();if(ev.clientX<r.x||ev.clientX>r.right||ev.clientY<r.y||ev.clientY>r.bottom)pop.close()}
});
document.addEventListener('input',ev=>{if(ev.target.id==='find'){search=ev.target.value;showLog()}});
document.addEventListener('change',ev=>{
 const t=ev.target;switch(t.dataset.select){
 case '实验组':act('group:'+t.value);return;
 case '参考图分段':act('refseg:'+t.value);return;
 case '产物':act('out:'+t.value);return;
 case '对照产物':compareKey=comparable()[+t.value][0];draw();return
 }
});
for(const g of sources){
 const last=g.stages.filter(q=>q.id>=d.start&&q.id<=d.end&&active(q)).at(-1);
 if(g===sources[0]&&last){
  const featured=historyMode?g.stages.filter(q=>q.id>=d.start&&q.id<=d.end&&q.outputs.some(x=>isImage(x)||isVideo(x))).at(-1):null;
  stg=(featured||last).id-1;selected=preferred(stage())
 }
}
if(refRows().length&&(d.open_references||location.hash==='#references'))page=3;
draw();
