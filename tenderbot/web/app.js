'use strict';
const icons = {
  layers:'<path d="m12 3 9 5-9 5-9-5 9-5Z"/><path d="m3 12 9 5 9-5M3 16l9 5 9-5"/>',
  grid:'<rect x="3" y="3" width="7" height="7" rx="2"/><rect x="14" y="3" width="7" height="7" rx="2"/><rect x="3" y="14" width="7" height="7" rx="2"/><rect x="14" y="14" width="7" height="7" rx="2"/>',
  file:'<path d="M6 3h8l5 5v13H6z"/><path d="M14 3v6h5M9 13h7M9 17h5"/>',
  folder:'<path d="M3 7V5h7l2 3h9v12H3z"/>',
  activity:'<path d="M3 12h4l3-8 4 16 3-8h4"/>',
  settings:'<circle cx="12" cy="12" r="3"/><path d="m9 3-1 3-3 1-2 4 2 2v4l4 3 3-1 3 1 4-3v-4l2-2-2-4-3-1-1-3z"/>',
  message:'<path d="M4 4h16v13H9l-5 4z"/><path d="M8 9h8M8 13h5"/>',
  send:'<path d="m3 10 18-7-7 18-4-8-7-3Z"/><path d="m10 13 11-10"/>',
  clock:'<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  pin:'<path d="M19 10c0 5-7 11-7 11S5 15 5 10a7 7 0 1 1 14 0Z"/><circle cx="12" cy="10" r="2"/>',
  brief:'<rect x="3" y="7" width="18" height="14" rx="2"/><path d="M8 7V4h8v3M3 12h18"/>',
  check:'<path d="m4 12 5 5L20 6"/>',
  alert:'<path d="M12 3 2 20h20zM12 9v4M12 16h.01"/>',
  search:'<circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 5 5"/>',
  right:'<path d="m9 5 7 7-7 7"/>',
  flask:'<path d="M9 3h6M10 3v7L4 19q-1 2 2 2h12q3 0 2-2l-6-9V3M7 15h10"/>',
  mountain:'<path d="m2 20 7-13 4 7 3-5 6 11zM7 11l2 2 2-2"/>',
  shield:'<path d="M12 2 3 6v6c0 5 5 8 9 10 4-2 9-5 9-10V6z"/><path d="m8 12 3 3 5-6"/>',
  refresh:'<path d="M20 8a8 8 0 1 0 0 8M20 3v5h-5"/>',
  download:'<path d="M12 3v12m-5-5 5 5 5-5M4 17v4h16v-4"/>',
  list:'<path d="M8 6h13M8 12h13M8 18h13M3 6h1M3 12h1M3 18h1"/>'
};
const icon = name => '<svg viewBox="0 0 24 24" aria-hidden="true">' + (icons[name] || icons.file) + '</svg>';
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const money = n => new Intl.NumberFormat('ru-RU',{maximumFractionDigits:0}).format(Number(n || 0)) + ' ₽';
const date = d => d ? new Intl.DateTimeFormat('ru-RU',{day:'2-digit',month:'short',hour:'2-digit',minute:'2-digit',timeZone:'Europe/Moscow'}).format(new Date(d)) : 'Не указано';
const navItems = [['overview','grid','Обзор'],['tenders','list','Закупки'],['documents','folder','Документы'],['activity','activity','Журнал'],['settings','settings','Настройки']];
const $ = id => document.getElementById(id);
let state, page = 'overview', filter = 'all', query = '', selected = null, toastTimer;
function decorate(root=document){root.querySelectorAll('[data-icon]').forEach(el => {el.innerHTML=icon(el.dataset.icon);});}
function toast(text){$('toast').textContent=text;$('toast').hidden=false;clearTimeout(toastTimer);toastTimer=setTimeout(()=>$('toast').hidden=true,3600);}
async function load(){
  const r=await fetch('/api/state');if(!r.ok) throw Error('Не удалось загрузить демо');
  state=await r.json();render();
}
async function post(path, data={}){
  try {
    const r=await fetch('/api/'+path,{method:'POST',headers:{'Content-Type':'application/json','X-Demo-Token':state.token},body:JSON.stringify(data)});
    const result=await r.json();if(!r.ok)throw Error(result.error || 'Ошибка');
    await load();return true;
  }catch(e){toast(e.message);return false;}
}
function urgent(t){const h=(new Date(t.data.deadline)-new Date(state.time))/3600000;return h>0 && h<48 && t.status==='Новый';}
function pill(t){
  let cls=urgent(t)?'urgent':({'В работе':'work','Нужны данные':'pending','На согласовании':'pending','Комплект готов':'ready','Подано':'ready','Пропущен':'skip'}[t.status] || '');
  return '<span class="pill '+cls+'">'+esc(urgent(t)?'Срочно':t.status)+'</span>';
}
function type(t){return ({'Изыскания':['mountain',''],'Обследование':['brief','violet'],'Испытания':['flask','teal'],'Контроль':['shield','amber']})[t.data.work_type] || ['file',''];}
function nav(){
  $('nav').innerHTML=navItems.map(([id,ic,label])=>'<button class="navitem '+(page===id?'active':'')+'" data-page="'+id+'">'+icon(ic)+label+'</button>').join('');
  $('crumb').textContent=navItems.find(x=>x[0]===page)[2];
}
function render(){
  nav();
  if(page==='overview'||page==='tenders')renderDashboard();
  else if(page==='documents')renderDocuments();
  else if(page==='activity')renderActivity();
  else renderSettings();
  renderChat();decorate();
  if(selected!==null && $('detail').open)renderDetail(selected);
}
function stats(){
  const a=state.tenders;
  const items=[['Все закупки',a.length,'grid','','all','Карточек в базе'],
    ['Срочные',a.filter(urgent).length,'clock','amber','urgent','Менее 48 часов'],
    ['В работе',a.filter(t=>['В работе','Нужны данные','На согласовании'].includes(t.status)).length,'brief','violet','active','На рассмотрении'],
    ['Готовы',a.filter(t=>t.status==='Комплект готов').length,'check','teal','ready','Можно подавать']];
  return '<div class="stats">'+items.map(([label,n,ic,cls,f,sub])=>'<button class="stat" data-filter="'+f+'"><div class="stat-top"><span>'+label+'</span><span class="stat-icon '+cls+'">'+icon(ic)+'</span></div><b>'+n+'</b><small>'+sub+'</small></button>').join('')+'</div>';
}
function renderDashboard(){
  const overview=page==='overview';
  $('content').innerHTML=(overview?'<section class="hero"><div class="hero-inner"><div class="eyebrow">'+icon('layers')+' Тендерная аналитика</div><h1>Центр закупок</h1><p>Поиск профильных процедур, проверка требований и подготовка заявок в одном рабочем пространстве.</p></div></section>'+stats():'<h1 class="page-title">Закупки</h1><p class="page-sub">Карточки процедур и их текущие статусы</p>'+stats())+
  '<div class="section-head"><div><h2>Список закупок</h2><p>Выберите карточку, чтобы увидеть требования и действия</p></div></div>'+
  '<div class="toolbar"><div class="tabs">'+[['all','Все'],['new','Новые'],['active','В работе'],['ready','Готовые'],['urgent','Срочные']].map(([v,l])=>'<button class="tab '+(filter===v?'active':'')+'" data-filter="'+v+'">'+l+'</button>').join('')+'</div>'+
  '<label class="search">'+icon('search')+'<input id="search" placeholder="Поиск закупок" value="'+esc(query)+'" aria-label="Поиск закупок"></label></div><div id="cards" class="cards"></div>';
  $('search').addEventListener('input',e=>{query=e.target.value;renderCards();});renderCards();
}
function matches(t){
  if(filter==='new' && t.status!=='Новый')return false;
  if(filter==='active' && !['В работе','Нужны данные','На согласовании'].includes(t.status))return false;
  if(filter==='ready' && t.status!=='Комплект готов')return false;
  if(filter==='urgent' && !urgent(t))return false;
  const d=t.data;return [d.title,d.customer,d.region,d.procedure,d.source].join(' ').toLowerCase().includes(query.toLowerCase().trim());
}
function renderCards(){
  const list=state.tenders.filter(matches);
  $('cards').innerHTML=list.length?list.map(t=>{
    const d=t.data,[ic,cls]=type(t);
    return '<button class="tender" data-open="'+t.id+'"><span class="typeicon '+cls+'">'+icon(ic)+'</span><span class="cardbody">'+
    '<span class="cardline"><span class="source">'+esc(d.source)+'</span><span class="dot">·</span> '+esc(d.procedure)+'</span>'+
    '<h3>'+esc(d.title)+'</h3><span class="meta"><span>'+icon('brief')+esc(d.customer)+'</span><span>'+icon('pin')+esc(d.region)+'</span><span>'+icon('clock')+date(d.deadline)+'</span></span></span>'+
    '<span class="cardright"><span class="amount">'+money(d.price)+'</span>'+pill(t)+'<span class="chevron">'+icon('right')+'</span></span></button>';
  }).join(''):'<div class="empty">По выбранным условиям закупок нет</div>';
}
function renderDocuments(){
  $('content').innerHTML='<h1 class="page-title">База документов</h1><p class="page-sub">Демонстрационные документы компании и их версии</p><div class="panel"><div class="rows">'+
  state.documents.map(d=>'<div class="row"><div><strong>'+esc(d.name)+'</strong><small>'+esc(d.entity)+' · Версия '+esc(d.version)+' · '+esc(d.scope)+'</small></div><a class="secondary" href="/api/document/'+d.id+'">'+icon('download')+' Скачать</a></div>').join('')+'</div></div>';
}
const actionNames={status:'Изменение статуса',evaluation:'Проверка требований',requirements:'Реестр требований',price_draft:'Расчёт цены',approve_price:'Утверждение цены',package:'Сборка комплекта',approve_package:'Утверждение комплекта',history_import:'Импорт истории'};
function renderActivity(){
  $('content').innerHTML='<h1 class="page-title">Журнал действий</h1><p class="page-sub">Последние операции в демо-среде</p><div class="panel rows">'+
  state.audit.map(a=>'<div class="row"><div><div class="audit-action">'+esc(actionNames[a.action] || a.action)+'</div><div class="audit-detail">'+esc(a.details)+'</div></div><small>'+date(a.created)+'</small></div>').join('')+'</div>';
}
function renderSettings(){
  const s=state.settings;
  $('content').innerHTML='<h1 class="page-title">Настройки демо</h1><p class="page-sub">Расписание симуляции уведомлений</p><form id="settings-form" class="panel"><h3>Подборка закупок</h3>'+
  '<label class="field">Частота<select name="mode"><option value="daily" '+(s.mode==='daily'?'selected':'')+'>Ежедневно</option><option value="twice_weekly" '+(s.mode==='twice_weekly'?'selected':'')+'>Дважды в неделю</option></select></label>'+
  '<label class="field">Время по Москве<input type="time" name="time" required value="'+esc(s.time)+'"></label>'+
  '<label class="check"><input type="checkbox" name="urgent" '+(s.urgent?'checked':'')+'> Срочные уведомления</label>'+
  '<button class="primary" type="submit">Сохранить</button><button class="secondary" type="button" data-command="digest">Отправить подборку</button><button class="secondary" type="button" data-command="urgent">Симулировать срочное</button></form>'+
  '<div class="panel"><h3>Демо-сессия</h3><p>Сброс восстановит исходные вымышленные закупки и документы.</p><button class="danger" data-command="reset">'+icon('refresh')+' Сбросить демо</button></div>';
  $('settings-form').addEventListener('submit',async e=>{e.preventDefault();const f=new FormData(e.target);if(await post('settings',{mode:f.get('mode'),time:f.get('time'),urgent:f.has('urgent')}))toast('Настройки сохранены');});
}
function openDetail(id){selected=Number(id);$('chat').hidden=true;renderDetail(selected);if(!$('detail').open)$('detail').showModal();}
function renderDetail(id){
  const t=state.tenders.find(x=>x.id===id);if(!t)return;
  const d=t.data, ev=t.evaluation || {}, demo=t.demo;
  const facts=[['Заказчик',d.customer],['Регион',d.region],['Дедлайн · МСК',date(d.deadline)],['Начальная цена',money(d.price)],['Оплата',d.payment],['Обеспечение',d.security],['Площадка',d.source],['Рекомендация',ev.recommendation || 'Нужна проверка']];
  const action=(name,label,primary=false)=>'<button class="'+(primary?'primary':'secondary')+'" data-action="'+name+'">'+esc(label)+'</button>';
  $('detail-content').innerHTML='<div class="modal-head"><div><div class="cardline">'+esc(d.procedure)+' · версия '+t.version+' '+pill(t)+'</div><h2 id="detail-title">'+esc(d.title)+'</h2></div><button class="iconbtn" data-command="close" aria-label="Закрыть">×</button></div>'+
  '<div class="modal-body"><div class="facts">'+facts.map(([k,v])=>'<div class="fact"><small>'+esc(k)+'</small><strong>'+esc(v || 'Не указано')+'</strong></div>').join('')+'</div>'+
  '<div class="subhead">Требования</div>'+demo.requirements.map(c=>'<div class="criterion '+(c.status==='подтверждено'?'':'warn')+'">'+icon(c.status==='подтверждено'?'check':'alert')+'<div><strong>'+esc(c.text)+'</strong><small>'+esc(c.status)+' · '+esc(c.source)+'</small></div></div>').join('')+
  (ev.chance?'<div class="insight"><strong>Шансы на победу · '+esc(ev.chance.level)+'</strong><small>'+esc((ev.chance.reasons || []).join('. '))+' · История: '+(ev.chance.sample || []).length+' процедур</small></div>':'')+
  ((ev.risks && ev.risks.customer && ev.risks.customer.length)?'<div class="subhead">Риски закупки</div>'+ev.risks.customer.map(r=>'<div class="criterion">'+icon('alert')+'<div><strong>'+esc(r.fact)+'</strong><small>'+esc(r.impact)+' · '+esc(r.source)+'</small></div></div>').join(''):'')+
  '<div class="subhead">Цена предложения</div><form id="offer-form" class="inline-form"><label class="field"><small>Сумма, ₽</small><input name="offer" type="number" min="0" step="1" required value="'+esc(demo.offer)+'"></label><button class="secondary">Изменить</button></form>'+
  '<p class="note">Минимальная маржа '+Math.round(demo.margin*100)+'%. '+(t.price?'Утверждено '+money(t.price):'Цена не утверждена')+'</p>'+
  '<div class="subhead">Документы</div><p class="note">Извещение и формы заказчика доступны в демо-комплекте. Все материалы вымышлены.</p>'+
  '<a class="secondary" href="/api/original/'+id+'">'+icon('download')+' Извещение DOCX</a>'+
  (demo.package && ['Комплект готов','Подано'].includes(t.status)?'<a class="secondary" href="/api/package/'+id+'">'+icon('download')+' Скачать комплект ZIP</a>':'')+
  '<div class="subhead">Проверка сценария</div><div class="stepbar">'+action('review','Проверить требования')+action('price','Рассчитать цену')+action('approve','Утвердить цену')+action('prepare','Собрать комплект')+action('ready','Утвердить комплект')+'</div>'+
  '<p class="note">Вторая редакция извещения сбросит согласование и потребует повторной проверки.</p></div>'+
  '<div class="actions">'+action('work','В работу',true)+action('skip','Пропустить')+'<button class="secondary" data-command="update">Новая редакция</button>'+
  (t.status==='Комплект готов'?action('submitted','Подтвердить подачу'):'')+'</div>';
  $('offer-form').addEventListener('submit',async e=>{e.preventDefault();if(await post('offer',{id,offer:new FormData(e.target).get('offer')}))toast('Цена изменена');});
}
function renderChat(){
  $('messages').innerHTML=state.messages.map(m=>{
    const t=m.tid?state.tenders.find(x=>x.id===m.tid):null;
    let body='<div class="bubble">'+(m.type==='card'?'<b>Новая закупка</b>':'')+esc(m.text);
    if(t && m.type==='card'){
      const d=t.data;
      body+='<div class="chat-card"><strong>'+esc(d.title)+'</strong><small>'+esc(d.source)+' · '+esc(d.region)+'</small><b>'+money(d.price)+'</b><small>До '+date(d.deadline)+' МСК</small></div>';
      body+='<button data-quick="work" data-id="'+t.id+'">Готовим заявку</button><button data-open="'+t.id+'">Документы и детали</button><button data-quick="skip" data-id="'+t.id+'">Пропустить</button>';
    }else if(m.tid)body+='<button data-open="'+m.tid+'">Открыть карточку #'+m.tid+'</button>';
    if(m.type==='digest')body+='<button data-page="tenders">Список закупок</button>';
    return body+'<small>'+esc(m.time || 'Демо')+'</small></div>';
  }).join('');
  $('messages').scrollTop=$('messages').scrollHeight;
}
document.addEventListener('click',async e=>{
  const b=e.target.closest('button');if(!b || b.disabled)return;
  if(b.dataset.quick){if(await post('action',{id:Number(b.dataset.id),action:b.dataset.quick}))toast('Действие выполнено');return;}
  if(b.dataset.page){page=b.dataset.page;filter='all';query='';$('chat').hidden=true;render();return;}
  if(b.dataset.filter){filter=b.dataset.filter;query='';if(page!=='overview'&&page!=='tenders')page='tenders';render();return;}
  if(b.dataset.open){openDetail(b.dataset.open);return;}
  if(b.dataset.action && selected!==null){b.disabled=true;const ok=await post('action',{id:selected,action:b.dataset.action});if(ok)toast('Действие выполнено');b.disabled=false;return;}
  const cmd=b.dataset.command;
  if(cmd==='close'){$('detail').close();selected=null;}
  if(cmd==='update' && selected!==null){if(await post('update',{id:selected}))toast('Новая редакция получена');}
  if(cmd==='reset' && confirm('Восстановить исходные демоданные?')){if(await post('reset')){filter='all';query='';render();toast('Демо сброшено');}}
  if(cmd==='urgent'){if(await post('urgent')){$('chat').hidden=false;toast('Срочное уведомление проверено');}}
  if(cmd==='digest'){if(await post('digest')){$('chat').hidden=false;toast('Подборка отправлена в демо-чат');}}
});
$('detail').addEventListener('close',()=>{selected=null;});
$('chat-toggle').addEventListener('click',()=>{$('chat').hidden=!$('chat').hidden;renderChat();});
$('chat-close').addEventListener('click',()=>$('chat').hidden=true);
decorate();load().catch(e=>toast(e.message));
