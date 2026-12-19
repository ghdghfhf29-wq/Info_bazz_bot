// Local simulation for the self-contained HTML preview.
const demoSeed = JSON.parse(document.getElementById('seed-data').textContent);
let offlineState = structuredClone(demoSeed.state);
const originalFetch = window.fetch;
const clone = x => structuredClone(x);
function resetOffline(){
  offlineState=clone(demoSeed.state);
  const offset=Date.now()-new Date(offlineState.time).getTime();
  for(const t of offlineState.tenders){
    if(t.data.deadline)t.data.deadline=new Date(new Date(t.data.deadline).getTime()+offset).toISOString();
  }
  offlineState.time=new Date().toISOString();
}
resetOffline();
function response(data,status=200){return Promise.resolve(new Response(JSON.stringify(data),{status,headers:{'Content-Type':'application/json'}}));}
function logOffline(text,tid){
  offlineState.messages.push({type:'action',text,tid,time:new Intl.DateTimeFormat('ru-RU',{hour:'2-digit',minute:'2-digit',timeZone:'Europe/Moscow'}).format(new Date())});
  offlineState.audit.unshift({action:'status',details:JSON.stringify({id:tid,action:text}),created:new Date().toISOString()});
}
window.fetch=async function(input,options={}){
  const path=String(input);
  if(path==='/api/state')return response({...offlineState,token:'offline'});
  if(!path.startsWith('/api/'))return response({error:'Сеть отключена'},403);
  let data={};try{data=JSON.parse(options.body || '{}');}catch{return response({error:'Ошибка JSON'},400);}
  const action=path.slice(5);
  if(action==='reset'){resetOffline();return response({ok:true});}
  if(action==='settings'){offlineState.settings=data;return response({ok:true});}
  if(action==='urgent'){
    if(!offlineState.settings.urgent)return response({error:'Срочные уведомления выключены'},400);
    const urgent=offlineState.tenders.filter(t=>t.status==='Новый' && (new Date(t.data.deadline)-Date.now())/3600000<48 && new Date(t.data.deadline)>new Date());
    for(const t of urgent)offlineState.messages.push({type:'card',text:'Срочная закупка',tid:t.id});
    if(!urgent.length)offlineState.messages.push({type:'system',text:'Новых срочных закупок нет'});
    return response({ok:true});
  }
  if(action==='digest'){offlineState.messages.push({type:'digest',text:'Демо-подборка отправлена.'});return response({ok:true});}
  const t=offlineState.tenders.find(x=>x.id===Number(data.id));
  if(!t)return response({error:'Карточка не найдена'},400);
  const original=demoSeed.state.tenders.find(x=>x.id===t.id);
  if(action==='offer'){
    const n=Number(data.offer);if(!Number.isFinite(n)||n<0)return response({error:'Некорректная цена'},400);
    t.demo.offer=n;t.price=null;t.demo.package=false;
    if(['Комплект готов','На согласовании'].includes(t.status))t.status='Нужны данные';
    t.demo.draft=null;logOffline('Предложенная цена изменена',t.id);return response({ok:true});
  }
  if(action==='update'){
    t.version++;t.price=null;t.demo.package=false;t.demo.draft=null;t.status='Нужны данные';
    t.data.deadline=new Date(new Date(t.data.deadline).getTime()+12*3600000).toISOString();
    logOffline('Новая редакция. Повторите проверку.',t.id);return response({ok:true});
  }
  if(action!=='action')return response({error:'Команда не найдена'},400);
  const a=data.action;
  if(a==='work'){t.status='В работе';t.demo.package=false;}
  else if(a==='skip'){t.status='Пропущен';t.demo.package=false;}
  else if(a==='review'){t.evaluation=clone(original.evaluation);t.reviewedVersion=t.version;t.demo.package=false;}
  else if(a==='price'){
    const c=t.demo.costs;const cost=Object.values(c).reduce((x,y)=>x+Number(y),0);
    const floor=Math.ceil(cost/(1-t.demo.margin)*100)/100;
    if(Number(t.demo.offer)<floor)return response({error:'Цена ниже минимальной '+floor+' ₽'},400);
    t.demo.draft={offer:t.demo.offer,version:t.version,floor};
  }else if(a==='approve'){
    if(!t.demo.draft || t.demo.draft.version!==t.version || Number(t.demo.draft.offer)!==Number(t.demo.offer))return response({error:'Сначала рассчитайте цену'},400);
    t.price=String(t.demo.offer);t.demo.package=false;
  }else if(a==='prepare'){
    if(!t.price || Number(t.price)!==Number(t.demo.offer))return response({error:'Сначала утвердите цену'},400);
    if(t.version>1 && t.reviewedVersion!==t.version)return response({error:'Повторите проверку требований'},400);
    if(t.demo.requirements.some(c=>c.mandatory && c.status!=='подтверждено'))return response({error:'Есть неподтверждённые требования'},400);
    t.demo.package=true;t.package_version=t.version;t.status='На согласовании';
  }else if(a==='ready'){
    if(!t.demo.package || t.package_version!==t.version || !t.price)return response({error:'Сначала соберите комплект'},400);
    t.status='Комплект готов';
  }else if(a==='submitted'){
    if(t.status!=='Комплект готов')return response({error:'Сначала подтвердите комплект'},400);
    t.status='Подано';
  }else return response({error:'Неизвестное действие'},400);
  const labels={work:'Взято в работу',skip:'Пропущено',review:'Требования проверены',price:'Расчёт цены обновлён',approve:'Цена утверждена',prepare:'Комплект сформирован',ready:'Комплект подтверждён',submitted:'Подача подтверждена'};
  logOffline(labels[a],t.id);return response({ok:true});
};
document.addEventListener('click',e=>{
  const link=e.target.closest('a[href^="/api/"]');if(!link)return;
  e.preventDefault();
  const parts=link.getAttribute('href').split('/');
  const kind=parts[2], id=Number(parts[3]);
  let key=kind+'-'+id;
  if(kind==='package'){
    const t=offlineState.tenders.find(x=>x.id===id), orig=demoSeed.state.tenders.find(x=>x.id===id);
    if(!t||t.version!==1||Number(t.price)!==Number(orig.demo.offer)){
      toast('Для изменённого комплекта запустите локальный сервер демо');return;
    }
  }
  const b64=demoSeed.files[key];if(!b64){toast('Файл недоступен в офлайн-просмотре');return;}
  const bytes=Uint8Array.from(atob(b64),c=>c.charCodeAt(0));
  const url=URL.createObjectURL(new Blob([bytes],{type:kind==='package'?'application/zip':'application/octet-stream'}));
  const a=document.createElement('a');a.href=url;a.download='demo-'+key+(kind==='package'?'.zip':'.docx');a.click();
  setTimeout(()=>URL.revokeObjectURL(url),1000);
},true);
