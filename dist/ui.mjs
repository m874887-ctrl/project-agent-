import {Game} from './engine.mjs';
import {T,U,E,P,dist,key,DIR} from './data.mjs';
import {MovePlan,moveOptions,attackOptions,projectMove} from './preview.mjs';

const $=id=>document.getElementById(id);
const facingNames=['東','南東','南西','西','北西','北東'];
const modes={fire:'通常射撃',suppress:'制圧射撃',at:'対戦車射撃'};
const stateNames={ready:'準備完了',transport:'輸送状態',deploying:'展開中',reloading:'再装填中',packing:'撤収中'};
const names={ambush:'待ち伏せ',wait:'待機',scan:'索敵',hide:'隠匿',move:'移動先を指定',fire:'通常射撃',suppress:'制圧射撃',at:'対戦車射撃',assault:'肉薄攻撃',split:'6人分割',merge:'再統合',dig:'塹壕構築',clear:'地雷除去',breach:'爆破突破',bridge:'橋設置／破壊',repair:'応急修理',deploy:'展開',pack:'撤収',resupply:'弾薬補給',recruit:'補充人員生成',load:'人員搭載',replace:'人員交代',heal:'治療',capture:'占領',surrender:'降伏勧告',disarm:'武装破壊',wire:'通信線接続',smoke:'煙幕',snipe:'通信要員狙撃'};
let g=new Game(),selected=g.ready()[0].id,target=null,plan=new MovePlan(g,selected),aiming=false,hover=null;
let movement=new Map(),attacks=new Set(),projection=null,cacheKey='';
const pos=p=>({x:45+Math.sqrt(3)*26*(p.q+p.r/2),y:42+39*p.r});
const polygon=(p,size=25)=>{const {x,y}=pos(p);return Array.from({length:6},(_,i)=>{const a=(i*60-30)*Math.PI/180;return `${x+size*Math.cos(a)},${y+size*Math.sin(a)}`}).join(' ')};
const coords=p=>`${p.q}:${p.r}`;
const number=n=>Number(n.toFixed(2));
function message(s){$('message').textContent=s}
function refreshQueries(){
  const k=selected+plan.kind+g.serialize();
  if(k!==cacheKey){movement=moveOptions(g,selected);attacks=attackOptions(g,selected,plan.kind);cacheKey=k;}
  projection=plan.preview();
}
function choose(id){selected=id;plan=new MovePlan(g,id);target=null;hover=null;aiming=false;render();}
function render(){
  const u=g.live(0).find(v=>v.id===selected)||g.live(0)[0];
  $('victory').textContent=g.winner===null?'':g.winner===0?'西方遠征隊の勝利：東岸陣地をすべて確保しました。':'西方遠征隊の敗北：陣地をすべて奪われました。';
  if(!u){message('全部隊が戦闘不能です。再開始できます。');return}
  if(u.id!==selected){selected=u.id;plan=new MovePlan(g,selected)}
  refreshQueries();const ready=g.ready();
  $('time').textContent=`${g.time} TU`;
  $('resources').textContent=`補給 ${g.resources[0]} / 指揮 ${g.cp[0]}`;
  $('queue').innerHTML=g.live(0).sort((a,b)=>a.next-b.next).map(v=>`<button data-unit="${v.id}">${v.id} ${U[v.type].name} · ${v.next}</button>`).join('');
  $('roster').innerHTML=g.live(0).map(v=>`<button class="unit ${v.id===selected?'selected':''} ${ready.includes(v)?'ready':''} ${v.severe?'severe':''}" data-unit="${v.id}">${U[v.type].symbol}　${U[v.type].name}<small><span>${v.id} · ${v.men}人</span><span>${v.next} TU</span></small><progress value="${v.hp}" max="${g.maxHP(v)}"></progress></button>`).join('');
  document.querySelectorAll('[data-unit]').forEach(el=>el.onclick=()=>choose(el.dataset.unit));
  renderMap(u);renderPanel(u,ready.includes(u));
  $('log').innerHTML=g.log.map(s=>`<div>${s}</div>`).join('');
  $('attackmode').value=plan.kind;$('mapmode').disabled=!!plan.destination;
  $('rangeinfo').textContent=`移動 ${movement.size}hex / ${modes[plan.kind]} ${attacks.size}hex${attacks.size?'':'（現在の条件で射撃可能な地点なし）'}`;
}
function renderMap(u){
  const overlay=$('overlay').value,marks=Object.values(u.intel).filter(m=>m.current||overlay==='memory');
  let svg='<defs><pattern id="attack-hatch" width="7" height="7" patternUnits="userSpaceOnUse"><path d="M-2 2L2-2 M0 7L7 0 M5 9L9 5" stroke="#ffc384" stroke-width="1.4"/></pattern></defs>';
  for(const c of Object.values(g.map)){
    const p=pos(c);let color=T[c.terrain].color;
    if(overlay==='vision'&&g.visible(u,c))color='#4c6566';
    if(overlay==='comms'&&dist(u,c)<=(U[u.type].relay||E[u.equipment].radio||2))color='#345d68';
    if(overlay==='base'&&g.bases.some(b=>dist(c,b)<=1))color='#6c6250';
    svg+=`<g data-hex="${key(c)}" role="button" tabindex="0" aria-label="hex ${coords(c)} ${T[c.terrain].name}${movement.has(key(c))?' 移動可能':''}${attacks.has(key(c))?' 攻撃可能':''}" title="${T[c.terrain].name} 移動コスト:${T[c.terrain].move===Infinity?'進入不可':T[c.terrain].move} 隠蔽補正:${T[c.terrain].stealth} 遮蔽補正:${T[c.terrain].cover}"><polygon points="${polygon(c)}" fill="${color}" stroke="#72827255"/><text x="${p.x}" y="${p.y+18}" fill="#c8d1c099" text-anchor="middle" font-size="9">${coords(c)}</text>${['forest','mountain','trench'].includes(c.terrain)?`<text x="${p.x}" y="${p.y+4}" fill="#a8bdaa88" text-anchor="middle" font-size="17">${c.terrain==='forest'?'♠':c.terrain==='mountain'?'△':'≡'}</text>`:''}</g>`;
  }
  // Overlay primitives share a cells set and independent visual treatment.
  const layers=[{id:'movement',cells:new Set(movement.keys()),fill:'#8ac58a35',stroke:'#a6d7a6',dash:'',size:23},{id:'attack',cells:attacks,fill:'url(#attack-hatch)',stroke:'#ffbb75',dash:'3 3',size:19}];
  svg+='<g pointer-events="none" aria-hidden="true">';
  for(const layer of layers)for(const cellKey of layer.cells){const c=g.map[cellKey];svg+=`<polygon data-overlay="${layer.id}" points="${polygon(c,layer.size)}" fill="${layer.fill}" stroke="${layer.stroke}" stroke-dasharray="${layer.dash}"/>`;}
  if(overlay==='comms')for(const s of g.wires[0]){const [q,r]=s.split(',').map(Number),a=pos({q,r});for(const [dq,dr] of DIR)if(g.wires[0].has(key({q:q+dq,r:r+dr}))){const b=pos({q:q+dq,r:r+dr});svg+=`<line x1="${a.x}" y1="${a.y}" x2="${b.x}" y2="${b.y}" stroke="#76d4e7" stroke-width="3"/>`;}}
  for(const b of g.bases){const p=pos(b);svg+=`<text x="${p.x}" y="${p.y-11}" text-anchor="middle" fill="${b.side?'#f49b86':'#ead299'}" font-size="24">⚑</text>`;}
  for(const m of g.mines.filter(m=>m.strength&&(m.side===0||u.type==='engineer'&&dist(u,m)<=2))){const p=pos(m);svg+=`<text x="${p.x+12}" y="${p.y-8}" fill="#f1ac70" font-size="18">×</text>`;}
  for(const m of marks){const p=pos(m);svg+=`<g opacity="${m.current?1:.4}"><circle cx="${p.x}" cy="${p.y}" r="16" fill="#482b28" stroke="#ec8d77" ${m.level===1?'stroke-dasharray="3"':''}/><text x="${p.x}" y="${p.y+5}" fill="#ffd0b8" text-anchor="middle" font-size="15">${m.level===1?'?':m.level===2?'◇':U[m.type].symbol}</text></g>`;}
  for(const v of g.live(0)){const p=pos(v);svg+=`<g data-current-unit="${v.id}"><circle cx="${p.x}" cy="${p.y}" r="16" fill="${v.id===selected?'#d6c294':'#173e37'}" stroke="${readyColor(v)}" stroke-width="2"/><text x="${p.x}" y="${p.y+5}" text-anchor="middle" fill="${v.id===selected?'#18251e':'#e3eee4'}" font-size="13" font-weight="bold">${U[v.type].symbol}</text>${arrow(v,v.facing)}</g>`;}
  svg+='</g><g id="preview-layer" pointer-events="none" aria-hidden="true"></g>';
  const width=Math.ceil(Math.max(...Object.values(g.map).map(c=>pos(c).x))+35),height=Math.ceil(Math.max(...Object.values(g.map).map(c=>pos(c).y))+46);
  $('map').style.setProperty('--map-width',`${width}px`);
  $('map').innerHTML=`<svg viewBox="0 0 ${width} ${height}" aria-label="六角形戦術マップ">${svg}</svg>`;
  drawPreview();
}
function readyColor(v){return g.ready().includes(v)?'#efe0a9':'#91b6a0'}
function arrow(p,facing,color='#f6e2ae'){const a=pos(p);return `<path d="M${a.x+19},${a.y-4} l6,4 l-6,4" fill="none" stroke="${color}" stroke-width="2" transform="rotate(${facing*60},${a.x},${a.y})"/>`}
function drawPreview(){
  const u=g.units.find(v=>v.id===selected);let p=projection;
  if(hover&&movement.has(key(hover)))try{p=projectMove(g,selected,hover,plan.facing,plan.kind)}catch{}
  let svg='';
  if(p){
    for(const k of p.attacks)svg+=`<polygon data-overlay="futureAttack" points="${polygon(g.map[k],16)}" fill="#b8a2f32b" stroke="#d8bdff" stroke-width="2" stroke-dasharray="2 4"/>`;
    if($('overlay').value==='vision')for(const k of p.vision)svg+=`<polygon points="${polygon(g.map[k],21)}" fill="none" stroke="#79d7ef88" stroke-dasharray="5 5"/>`;
    const path=[p.from,...p.path].map(c=>{const a=pos(c);return `${a.x},${a.y}`}).join(' '),a=pos(p.from),b=pos(p.to);
    svg+=`<polygon points="${polygon(p.from,24)}" fill="none" stroke="#fff3bd" stroke-width="3"/><polyline data-preview="route" points="${path}" fill="none" stroke="#fff0bd" stroke-width="3" stroke-dasharray="7 4"/><polygon points="${polygon(p.to,24)}" fill="#d9e6c422" stroke="#fff0bd" stroke-width="3"/><g data-preview="ghost" opacity=".65"><circle cx="${b.x}" cy="${b.y}" r="16" fill="#243c32" stroke="#fff0bd" stroke-width="2" stroke-dasharray="4 2"/><text x="${b.x}" y="${b.y+5}" text-anchor="middle" fill="#fff0bd">${U[u.type].symbol}</text>${arrow(p.to,p.facing)}</g><text x="${a.x}" y="${a.y-28}" fill="#fff3bd" text-anchor="middle" font-size="12">現在</text><text x="${b.x}" y="${b.y-28}" fill="#fff3bd" text-anchor="middle" font-size="12">${hover?'候補':'予定'}</text>`;
    if(p.shot){const t=pos(p.shot);svg+=`<line x1="${b.x}" y1="${b.y}" x2="${t.x}" y2="${t.y}" stroke="#d8bdff" stroke-width="2" stroke-dasharray="3 3"/><circle cx="${t.x}" cy="${t.y}" r="21" stroke="#d8bdff" stroke-width="3" fill="none"/>`;}
    $('hoverinfo').textContent=`${hover?'候補':'予定'} ${coords(p.from)} → ${coords(p.to)} / ${p.distance}hex / ${number(p.cost)} TU / ${facingNames[p.facing]}${p.attacks.size?' / 移動後射撃 '+p.attacks.size+'hex':' / 移動後に射撃可能な地点なし'}`;
  }else $('hoverinfo').textContent='移動可能hexにカーソルを置くと、経路と移動後の攻撃範囲を表示します。';
  if(target)svg+=`<polygon points="${polygon(target)}" fill="none" stroke="#ffe1a0" stroke-width="2"/>`;
  $('preview-layer').innerHTML=svg;
}
function renderPanel(u,ready){
  const linked=g.links(0).filter(e=>e.includes(u.id)).length;
  const enemyBase=g.bases.find(b=>key(b)===key(u)&&b.side!==u.side);
  const friendlyBase=g.bases.find(b=>b.side===u.side&&dist(u,b)<=1);
  $('detail').innerHTML=`<span class="badge">${ready?'行動可能':'行動待機'} / ${u.id}</span><h2>${U[u.type].name}<span>現在 ${coords(u)} · ${u.men}人 · ${E[u.equipment].name}</span></h2><progress value="${u.hp}" max="${g.maxHP(u)}"></progress><div class="stats"><div><span>HP</span>${u.hp.toFixed(1)} / ${g.maxHP(u)}</div><div><span>次回行動</span>${u.next} TU</div><div><span>ステルス</span>${g.stealth(u).toFixed(0)}</div><div><span>通信</span>${linked?'接続 '+linked+'部隊':'孤立'}</div><div><span>現在Facing</span>${facingNames[u.facing]}</div><div><span>姿勢</span>${P[u.posture].name}</div><div><span>状態</span>${u.severe?'重症 / ':''}${u.mobility===2?'移動不能':u.mobility===1?'機動低下':'正常'}${u.suppressedUntil>g.time?' / 制圧':''}${u.ambushUntil>g.time?' / 待ち伏せ':''}${u.disarmed?' / 武装破壊':''}${u.radioRestore?' / 通信途絶':''}</div><div><span>火器・積載</span>${stateNames[u.state]||u.state} / ${U[u.type].capacity!=null?`${u.cargo} / ${U[u.type].capacity}人`:`${u.cargo}人`}</div>${enemyBase?`<div><span>占領進捗</span>${enemyBase.capture||0} / 30</div>`:''}${friendlyBase?`<div><span>待機人員</span>${friendlyBase.recruits||0}人</div>`:''}</div><small>通常 ${u.pp.fire}/6　制圧 ${u.pp.suppress}/4<br>対戦車 ${u.pp.at}/2　煙幕 ${u.pp.smoke}/1</small>`;
  const p=projection;
  $('planpanel').innerHTML=`<h2>${p?'移動予定':'移動先を指定'}</h2>${p?`<div class="plan-location">${coords(p.from)} → ${coords(p.to)}</div><dl class="plan-values"><dt>移動距離</dt><dd>${p.distance}hex</dd><dt>地形加重距離</dt><dd>${number(p.weightedDistance)}</dd><dt>消費予定</dt><dd>${number(p.cost)} TU</dd><dt>次回行動</dt><dd>${number(p.next)} TU</dd></dl><p class="terrain-route">経路：${p.path.map(c=>`${c.label} ×${number(c.terrainCost)}`).join(' → ')}</p>`:'<p>緑の実線hexをクリック。移動は確定するまで実行されません。</p>'}<label>予定Facing<select id="facing">${facingNames.map((n,i)=>`<option value="${i}" ${i===plan.facing?'selected':''}>${n}</option>`).join('')}</select></label>${p?`<p class="planned-shot">${p.shot?`${modes[plan.kind]} → ${coords(p.shot)}${shotLabel(u,p.shot)} / 弾薬 ${p.ammo}回分`:'射撃なし（移動のみ）'}</p><button id="aim" ${p.attacks.size?'':'disabled'}>${aiming?'移動先指定に戻る':'移動後の射撃対象を指定'}</button><div class="controls"><button id="confirm-move" class="primary">${p.shot?'移動＋射撃を実行':'移動確定'}</button><button id="cancel-plan">キャンセル</button></div><small class="plan-warning">地雷・未発見敵・待ち伏せで移動や射撃が中断する可能性があります。</small>`:''}`;
  $('facing').onchange=()=>{plan.setFacing(Number($('facing').value));hover=null;render()};
  if(p){$('confirm-move').onclick=confirmMove;$('cancel-plan').onclick=cancelPlan;$('aim').onclick=()=>{aiming=!aiming;hover=null;render();message(aiming?'紫の点線hexを選んで射撃を追加してください。':'移動先を変更できます。')}}
  let commands=['wait','ambush','scan','hide','move','fire','suppress','at','resupply','smoke'];const d=U[u.type];
  if(d.infantry)commands.push('split','merge','dig','capture','surrender','disarm','replace');
  if(u.type==='engineer')commands.push('clear','breach','bridge');if(u.type==='assault')commands.push('assault');if(u.type==='sniper')commands.push('snipe');if(u.type==='medic')commands.push('heal');if(!d.infantry)commands.push('repair');if(d.fixed)commands.push('deploy','pack');if(u.type.startsWith('truck'))commands.push('load');commands.push('recruit');if(u.equipment==='wire')commands.push('wire');
  const blocked=p?'disabled':'';
  $('commands').innerHTML=`${d.infantry?`<label>姿勢（即時変更）<select id="posture" ${blocked}>${Object.entries(P).map(([k,v])=>`<option value="${k}" ${k===u.posture?'selected':''}>${v.name}</option>`).join('')}</select></label>`:''}<div class="target">${target?`${coords(target)} · ${T[g.map[key(target)].terrain].name}`:'対象hexを選択'}</div><div class="controls"><button data-cmd="face" ${blocked}>向きのみ確定</button>${commands.map(c=>`<button data-cmd="${c}" ${blocked}>${names[c]}</button>`).join('')}${u.type==='engineer'?`<button data-mine="ap" ${blocked}>対人地雷設置</button><button data-mine="at" ${blocked}>対戦車地雷設置</button>`:''}</div>${u.type.startsWith('truck')?`<label>補給車仕様（陣地）<select id="variant" ${blocked}><option value="truck">非武装高速 / 30人</option><option value="truckArmed">自衛武装 / 24人</option><option value="truckArmored">装甲 / 18人</option></select></label><button id="refit" ${blocked}>車種を変更</button>`:''}<details class="section"><summary>装備プリセット（陣地）</summary><select id="equipment" ${blocked}>${Object.entries(E).map(([k,e])=>`<option value="${k}" ${k===u.equipment?'selected':''}>${e.name}</option>`).join('')}</select><button id="equip" ${blocked}>変更</button></details>`;
  document.querySelectorAll('[data-cmd]').forEach(el=>el.onclick=()=>{if(el.dataset.cmd==='move'){if(target&&movement.has(key(target)))stage(target);else message('緑の実線hexをクリックしてください。')}else run(el.dataset.cmd)});
  document.querySelectorAll('[data-mine]').forEach(el=>el.onclick=()=>run('mine',{type:el.dataset.mine}));
  if($('posture'))$('posture').onchange=()=>run('posture',{posture:$('posture').value});if($('refit'))$('refit').onclick=()=>run('refit',{type:$('variant').value});$('equip').onclick=()=>run('equipment',{equipment:$('equipment').value});
}
function shotLabel(u,p){const m=Object.values(u.intel).find(m=>m.current&&m.level>=2&&key(m)===key(p));return m?` · ${m.type?U[m.type].name:m.category} ${m.id}`:''}
function stage(p){try{$('mapmode').value='move';plan.stage(p);target={q:p.q,r:p.r};hover=null;aiming=false;render();message('移動予定を表示しました。Facingを選び「移動確定」。別の移動可能hexで予定先を変更できます。')}catch(e){message(e.message)}}
function cancelPlan(){plan=new MovePlan(g,selected);hover=null;aiming=false;target=null;render();message('予定をキャンセルしました。ゲーム状態は変更していません。')}
function confirmMove(){try{plan.commit();finishAction('移動を実行しました。')}catch(e){message(e.message)}}
function finishAction(text){g.advance();selected=g.ready().find(u=>u.side===0)?.id||selected;plan=new MovePlan(g,selected);hover=null;aiming=false;target=null;render();message(text)}
function run(cmd,extra={}){try{const u=g.units.find(v=>v.id===selected),friend=target&&g.live(0).find(v=>key(v)===key(target)&&v.id!==selected),mark=target&&Object.values(u.intel).find(v=>key(v)===key(target));g.act(selected,cmd,{...(target||{}),target:friend?.id||mark?.id||(target&&g.bases.some(b=>b.side===0&&key(b)===key(target))?key(target):undefined),facing:plan.facing,...extra});finishAction(`${names[cmd]||cmd} 完了。`)}catch(e){message(e.message)}}
function hexFromEvent(e){const el=e.target.closest('[data-hex]');return el?g.map[el.dataset.hex]:null}
function clickHex(p){if(!p)return;target={q:p.q,r:p.r};hover=null;if($('mapmode').value==='target'&&!plan.destination){render();message('行動対象を選択しました。右パネルで射撃・工兵作業などを実行してください。');return}if(aiming&&projection){try{plan.aim(p);aiming=false;render();message('移動＋射撃の予定を追加しました。内容を確認して実行してください。')}catch(e){message(e.message)}return}if(movement.has(key(p)))stage(p);else {render();message(projection?'この地点には移動できません。予定は維持しています。':'対象地点を選択しました。移動範囲外です。')}}
$('map').onclick=e=>clickHex(hexFromEvent(e));
$('map').onkeydown=e=>{if(['Enter',' '].includes(e.key)){e.preventDefault();clickHex(hexFromEvent(e))}if(e.key==='Escape')cancelPlan()};
$('map').onpointermove=e=>{const p=hexFromEvent(e);const next=!aiming&&p&&movement.has(key(p))?p:null;if((next&&key(next))!==(hover&&key(hover))){hover=next;drawPreview()}};
$('map').onpointerleave=()=>{hover=null;drawPreview()};
$('overlay').onchange=render;
$('mapmode').onchange=()=>{hover=null;target=null;render();message($('mapmode').value==='target'?'対象hexを選び、右パネルで行動を実行してください。':'移動可能hexを選び、予定を確認してください。')};
$('attackmode').onchange=()=>{plan.setKind($('attackmode').value);hover=null;aiming=false;render()};
$('help').onclick=()=>$('guide').showModal();
$('save').onclick=()=>{try{localStorage.setItem('hex-front-v1',g.serialize());message('戦況を保存しました。予定は保存に含まれません。')}catch{message('保存できません。')}};
$('load').onclick=()=>{try{const s=localStorage.getItem('hex-front-v1');if(!s)throw Error('保存がありません');g=new Game().restore(s);choose(g.live(0)[0].id);message('戦況を読み込みました。')}catch(e){message(e.message)}};
$('reset').onclick=()=>{if(confirm('現在の戦況を破棄して再開始しますか？')){g=new Game();choose(g.ready()[0].id);message('作戦を再開始しました。')}};
render();
if(!localStorage.getItem('hex-front-guide-shown')){$('guide').showModal();localStorage.setItem('hex-front-guide-shown','1')}
// Existing optional agent interface: stage movement first; commit is explicit.
if(document.modelContext?.registerTool){const lifecycle=new AbortController(),reg=t=>Promise.resolve(document.modelContext.registerTool(t,{signal:lifecycle.signal})).catch(()=>{});
reg({name:'read_tactical_view',description:'選択部隊の取得情報と移動予定を取得',inputSchema:{type:'object',properties:{},additionalProperties:false},annotations:{readOnlyHint:true},execute(){const u=g.live(0).find(v=>v.id===selected);return {time:g.time,selected,ready:g.ready().filter(v=>v.side===0).map(v=>v.id),contacts:u?.intel,position:u?{q:u.q,r:u.r}:null,planned:projection?{from:projection.from,to:projection.to,cost:projection.cost,next:projection.next}:null}}});
reg({name:'execute_tactical_action',description:'移動指令は予定を作成。確定はconfirm_moveを明示。その他の指令は実行',inputSchema:{type:'object',properties:{unit:{type:'string'},command:{type:'string'},params:{type:'object'}},required:['unit','command'],additionalProperties:false},annotations:{readOnlyHint:false},execute(input){if(!input||!g.live(0).some(v=>v.id===input.unit))throw Error('有効な味方部隊を指定');if(input.command==='confirm_move'){if(input.unit!==selected)throw Error('予定の部隊と一致しません');plan.commit();finishAction('移動を実行しました。')}else if(['move','movefire'].includes(input.command)){choose(input.unit);plan.setFacing(input.params?.facing??plan.facing);plan.stage(input.params);if(input.command==='movefire'){plan.setKind(input.params.kind||'fire');plan.aim(input.params.shot)}render();}else {g.act(input.unit,input.command,input.params||{});finishAction('指令を実行しました。')}return {time:g.time,selected,planned:!!plan.destination}}});window.addEventListener('pagehide',()=>lifecycle.abort(),{once:true});}
