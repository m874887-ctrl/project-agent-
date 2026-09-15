import * as STANDARD_SCENARIO from './scenario.mjs';
import {C,T,W,E,U,P,DIR,key,dist,adjacent,direction,arc} from './data.mjs';
export class Game{
 // scenario defaults to the original small map (scenario.mjs) so every
 // existing call site (new Game(), new Game(seed)) is unaffected; passing a
 // second argument (e.g. scenario_medium.mjs's exports) selects an
 // alternate map/deployment/initial-mines set through the same shape,
 // without engine.mjs hardcoding any one scenario's coordinates.
 constructor(seed=1947,scenario=STANDARD_SCENARIO){this.seed=seed;this.time=0;this.priority=0;this.units=[];this.map={};this.mines=[];this.wires=[new Set(),new Set()];this.resources=[80,80];this.cp=[10,10];this.log=[];this.serial=0;this.winner=null;this.map=scenario.createBattlefield();this.bases=scenario.createBases();
 scenario.FRIENDLY_DEPLOYMENT.forEach(([t,q,r])=>this.add(t,0,q,r));
 scenario.ENEMY_DEPLOYMENT.forEach(([t,q,r])=>this.add(t,1,q,r));
 for(const m of scenario.INITIAL_MINES||[]){const manager=this.units.find(u=>u.side===m.side&&u.type==='engineer');if(manager)this.mines.push({q:m.q,r:m.r,type:m.type,strength:3,side:m.side,manager:manager.id});}
 this.note('灰色の電波 / 1947年。東岸陣地を歩兵で占領せよ。');this.detect(1);}
 // Shared read-only legality and cost queries. Execution calls the same methods.
 validateMove(u,p){
  if(U[u.type].fixed&&u.state!=='transport')throw Error('火器を撤収してください');
  const route=this.path(u,p);
  if(!route.path?.length)throw Error('移動範囲外、または進路が塞がれています');
  return route;
 }
 actionDelay(u,cost){return cost===0?0:Math.max(0,cost+E[u.equipment].weight)}
 moveCost(route){return route.cost*C.move}
 shotCost(u){return C.fire+(U[u.type].weapon==='howitzer'?C.reload:0)}
 rand(){this.seed=(1664525*this.seed+1013904223)>>>0;return this.seed/4294967296}
 note(s){this.log.unshift(`[${this.time} TU] ${s}`);this.log=this.log.slice(0,100)}
 add(type,side,q,r){const d=U[type];const u={id:`u${++this.serial}`,type,side,q,r,hp:d.hp,men:d.men,facing:side?3:0,posture:'combat',equipment:d.equipment,next:this.time,pp:{fire:6,suppress:4,at:2,smoke:1},intel:{},progress:{},exposure:0,lastAct:this.time,lastShot:-100,movedUntil:0,suppressedUntil:0,mobility:0,mobilityUntil:0,severe:false,emergency:false,state:d.fixed?'transport':'ready',cargo:0,evac:0,alive:true};this.units.push(u);return u}
 live(side){return this.units.filter(u=>u.alive&&(side===undefined||u.side===side))}
 maxHP(u){return (U[u.type].infantry?u.men*4:U[u.type].hp)*(u.severe?.5:1)}
 ready(){const us=this.live();if(!us.length)return[];const n=Math.min(...us.map(u=>u.next));const side=us.some(u=>u.next===n&&u.side===this.priority)?this.priority:1-this.priority;return us.filter(u=>u.next===n&&u.side===side)}
 stealth(u){const d=U[u.type],t=T[this.map[key(u)].terrain];return Math.max(0,Math.min(d.maxStealth,d.stealth+t.stealth+(d.infantry?P[u.posture].stealth:0)+(30-u.men)*.6-E[u.equipment].weight*2-u.exposure-(u.suppressedUntil>this.time?45:0)))}
 links(side){
 const units=this.live(side),bases=this.bases.filter(b=>b.side===side&&b.hp>0).map((b,i)=>({...b,id:'base'+side+'_'+i,base:true,equipment:'radio',type:'command'}));
 const nodes=[...units,...bases],edges=[];
 for(let i=0;i<nodes.length;i++)for(let j=i+1;j<nodes.length;j++){
 const a=nodes[i],b=nodes[j],ra=a.base?7*a.hp/a.maxHp:(U[a.type].relay||E[a.equipment].radio),rb=b.base?7*b.hp/b.maxHp:(U[b.type].relay||E[b.equipment].radio);
 let wire=false;
 if(this.wires[side].has(key(a))&&this.wires[side].has(key(b))){const seen=new Set([key(a)]),queue=[a];while(queue.length)for(const p of adjacent(queue.shift()))if(this.wires[side].has(key(p))&&!seen.has(key(p))){seen.add(key(p));queue.push(p)}wire=seen.has(key(b));}
 if(dist(a,b)<=2||(ra&&rb&&dist(a,b)<=Math.min(ra,rb))||wire)edges.push([a.id,b.id]);
 }
 const result=[];for(let i=0;i<units.length;i++){const seen=new Set([units[i].id]),queue=[units[i].id];while(queue.length){const id=queue.shift();for(const e of edges)if(e.includes(id)){const other=e.find(x=>x!==id);if(!seen.has(other)){seen.add(other);queue.push(other)}}}for(let j=i+1;j<units.length;j++)if(seen.has(units[j].id))result.push([units[i].id,units[j].id]);}return result;
 }

 visible(observer,target){const terrain=this.map[key(target)].terrain;const range=U[observer.type].vision-(arc(observer,target)>1?2:0)-(terrain==='urban'?1:0);if(dist(observer,target)>range)return false;const steps=dist(observer,target);for(let i=1;i<steps;i++){const q=observer.q+(target.q-observer.q)*i/steps,r=observer.r+(target.r-observer.r)*i/steps;let best=null,bd=Infinity;for(const p of Object.values(this.map)){const d=Math.abs(p.q-q)+Math.abs(p.r-r)+Math.abs(p.q+p.r-q-r);if(d<bd){best=p;bd=d}}if(best.terrain==='mountain')return false;}return true}
 detect(dt){for(const o of this.live()){for(const [id,m] of Object.entries(o.intel)){if(this.time-m.time>C.memory)delete o.intel[id];else if(!m.current&&this.visible(o,m)&&!this.live(1-o.side).some(t=>key(t)===key(m)))delete o.intel[id];else m.current=false;}for(const t of this.live(1-o.side)){if(!this.visible(o,t))continue;const efficiency=o.type==='scout'?[0,.4,.65,.85,1][Math.min(4,o.men)]:Math.min(1,.4+o.men/50);const gain=dt*Math.max(.2,(105-this.stealth(t))/30)*(o.type==='scout'?1.5:1)*efficiency;o.progress[t.id]=(o.progress[t.id]||0)+gain;const v=o.progress[t.id];const level=v>=85?3:v>=50?2:v>=20?1:0;if(level)o.intel[t.id]={id:t.id,q:level===1?Math.floor(t.q/2)*2:t.q,r:level===1?Math.floor(t.r/2)*2:t.r,level,time:this.time,current:true,type:level===3?t.type:undefined,category:level>=2?(U[t.type].infantry?'歩兵':'車両・火器'):undefined};}}
 for(const side of [0,1]){const edges=this.links(side);for(let i=0;i<this.live(side).length;i++)for(const [a,b] of edges){const ua=this.units.find(u=>u.id===a),ub=this.units.find(u=>u.id===b);for(const [x,y] of [[ua,ub],[ub,ua]])for(const [id,m] of Object.entries(x.intel)){const old=y.intel[id];if(!old||old.time<m.time||(old.time===m.time&&old.level<m.level))y.intel[id]={...m};}}}}
 // One time-tick: advance to the next ready moment and apply the same
 // per-tick housekeeping (radio/mobility/state recovery, exposure decay,
 // base healing/recruits) and detection pass advance() always ran inline.
 // Returns false when nothing is left to advance to.
 tick(){if(!this.ready().length)return false;const next=this.ready()[0].next,dt=next-this.time;this.time=next;for(const u of this.live()){if(u.radioRestore&&u.radioRestore<=this.time){u.equipment=U[u.type].equipment;delete u.radioRestore;}if(u.mobilityUntil<=this.time)u.mobility=0;if(u.stateUntil<=this.time){u.state=u.state==='packing'?'transport':'ready';delete u.stateUntil;}if(this.time-u.lastAct>=20&&T[this.map[key(u)].terrain].cover>0)u.exposure=Math.max(0,u.exposure-dt);const base=this.bases.find(b=>b.side===u.side&&dist(u,b)<=1&&b.hp>0);if(base){u.hp=Math.min(this.maxHP(u),u.hp+dt*.15*base.hp/base.maxHp);if(u.severe&&this.time-u.lastShot>40){u.severe=false;}if(u.evac&&key(u)===key(base)){base.recruits+=u.evac;u.evac=0;}}}this.detect(dt);return true;}
 advance(){let guard=0;while(this.ready().length&&guard++<100){if(!this.tick())break;if(this.ready()[0].side===0||this.winner!==null)break;this.ai(this.ready()[0]);}}
 // Spectator Mode: identical tick housekeeping and the same ai()/act()
 // legality path as advance(), but never stops early for side 0 -- both
 // sides are AI-driven. Advances exactly one unit's action per call so a
 // caller can pace/highlight/pause between individual actions. Returns
 // the acting unit's decision (see ai()) or null when there is nothing
 // left to do (nothing ready, or the game has already been won).
 spectatorStep(){if(this.winner!==null||!this.tick())return null;if(this.winner!==null||!this.ready().length)return null;return this.ai(this.ready()[0]);}
 movementBudget(u){return U[u.type].move*(U[u.type].infantry?P[u.posture].move:1)*(u.mobility===1?.5:u.mobility===2?0:1)}
 path(u,to,budget=this.movementBudget(u),edgeLimit=Infinity){const costs={[key(u)]:0},paths={[key(u)]:[]},queue=[u];while(queue.length){queue.sort((a,b)=>costs[key(a)]-costs[key(b)]);const a=queue.shift();for(const p of adjacent(a)){const cell=this.map[key(p)];if(!cell||this.live().some(v=>v.id!==u.id&&key(v)===key(p)&&(v.side===u.side||(u.intel[v.id]?.current&&u.intel[v.id].level>=2))))continue;let c=T[cell.terrain].move;if(cell.terrain==='trench'&&cell.side!==u.side&&U[u.type].infantry)c=2;const n=costs[key(a)]+c;if(c<=edgeLimit&&n<=budget&&(costs[key(p)]===undefined||n<costs[key(p)])){costs[key(p)]=n;paths[key(p)]=[...paths[key(a)],p];queue.push(p)}}}return to?{path:paths[key(to)],cost:costs[key(to)]}:{costs,paths}}
 safe(u){return this.time-u.lastShot>=20&&!this.live(1-u.side).some(e=>e.intel[u.id]?.current&&e.intel[u.id].level>=2)}
 damage(u,n){u.hp=Math.max(0,u.hp-n);if(!u.hp){const med=this.live(u.side).find(v=>v.type==='medic'&&!v.emergency&&dist(v,u)<=1);if(U[u.type].infantry&&med){med.emergency=true;u.severe=true;u.hp=this.maxHP(u);this.note(`${u.id} 緊急処置・重症`)}else {u.alive=false;this.note(`${u.id} 戦闘不能`)}}}
 validateShot(u,p,kind='fire'){const d=U[u.type],w=kind==='at'?(d.weapon==='cannon'?W.cannon:d.weapon==='at'?W.at:W.lightAT):W[d.weapon];if(!w)throw Error('武器を装備していません');if(kind==='at'&&u.equipment!=='lightAT'&&d.weapon!=='at'&&d.weapon!=='cannon')throw Error('対戦車装備が必要');if(kind==='suppress'&&d.weapon==='sniper')throw Error('制圧可能な火器が必要');if(u.disarmed)throw Error('武装が破壊されています');if(d.fixed&&u.state!=='ready')throw Error('展開・再装填完了が必要');if(d.fixed&&arc(u,p)>1)throw Error('固定火器の射界外です');if(dist(u,p)>w.range)throw Error('射程外です');if(u.pp[kind]<(kind==='suppress'?2:1))throw Error('弾薬不足');const target=this.live(1-u.side).find(t=>key(t)===key(p));if(kind!=='suppress'&&d.weapon!=='howitzer'&&(!target||!u.intel[target.id]?.current||u.intel[target.id].level<2))throw Error('接触以上の現在位置情報が必要');return {d,w,target};}
 shoot(u,p,kind='fire',moved=false){const {d,w,target}=this.validateShot(u,p,kind);u.pp[kind]-=kind==='suppress'?2:1;u.exposure+=35;u.lastShot=this.time;
 u.lastHit=false;if(target){if(kind==='suppress'){target.suppressedUntil=this.time+C.suppressed;target.exposure+=d.weapon==='hmg'?65:35;if(this.stealth(target)<20)u.progress[target.id]=Math.max(20,u.progress[target.id]||0);this.note(`${u.id} 制圧射撃`)}else{const fort=this.bases.find(b=>key(b)===key(target)&&b.side===target.side);const cover=(T[this.map[key(target)].terrain].cover+(fort?.hp||0)/150*.2)*(arc(target,u)<=1?1:.35);const acc=Math.max(.1,Math.min(.95,w.accuracy-dist(u,target)*.04+(d.infantry?P[u.posture].accuracy:0)+(u.type==='assault'&&u.posture==='march'?.14:0)-(moved?.15:0)-cover-(target.movedUntil>this.time?.1:0)+(d.weapon==='sniper'&&target.suppressedUntil>this.time?.2:0)));if(this.rand()<acc){u.lastHit=true;const td=U[target.type],armor=td.armor?.[arc(target,u)<=1?0:arc(target,u)===2?1:2]||0;const factor=armor?(w.penetration?Math.max(.15,Math.min(1.3,w.penetration/armor)): .025):1;const n=w.damage*factor*(d.infantry?Math.max(.2,u.men/30):1);this.damage(target,n);if(td.infantry&&['prone','firing'].includes(target.posture)&&arc(target,u)>1)target.next+=8;this.note(`${u.id} → ${target.id} 命中 ${n.toFixed(1)}HP`);if(!td.infantry&&w.penetration&&this.rand()>(td.resistance||.2)){target.mobility=this.rand()<.4?2:1;target.mobilityUntil=this.time+C.damageDuration;}}else this.note(`${u.id} 射撃・外れ`);}}
 if(d.weapon==='howitzer'){const b=this.bases.find(b=>key(b)===key(p));if(b&&this.rand()<w.accuracy)b.hp=Math.max(0,b.hp-35);const mine=this.mines.find(m=>key(m)===key(p));if(mine&&this.rand()<.6)mine.strength=Math.max(0,mine.strength-1);u.state='reloading';u.stateUntil=this.time+C.fire+C.reload;}this.detect(0);return this.shotCost(u)}
 act(id,cmd,p={}){const u=this.live().find(u=>u.id===id);if(!u||!this.ready().includes(u))throw Error('現在時刻に行動可能な部隊を選んでください');const backup=this.serialize();try{const cost=this.perform(u,cmd,p);u.next+=this.actionDelay(u,cost);u.lastAct=this.time;this.note(`${u.id} ${cmd} / 次回 ${u.next} TU`);if(cost>0)this.detect(0);return cost;}catch(e){this.restore(backup);throw e}}
 perform(u,cmd,p){const d=U[u.type],cell=this.map[key(u)],near=this.live(u.side).find(v=>v.id!==u.id&&v.id===p.target&&dist(u,v)<=1),enemy=this.live(1-u.side).find(v=>v.id===p.target),base=this.bases.find(b=>dist(u,b)<=1&&b.side===u.side);const need=(v,s)=>{if(!v)throw Error(s)};
 if(p.facing!==undefined)need(Number.isInteger(p.facing)&&p.facing>=0&&p.facing<6,'Facingは0〜5');if(['fire','suppress','at','move','movefire'].includes(cmd))need(this.map[key(p)],'戦場内のhexを指定');switch(cmd){case 'wait':return C.wait;
 case 'ambush':need(d.weapon&&(!d.fixed||u.state==='ready'),'射撃可能な展開状態が必要');u.ambushUntil=this.time+60;u.posture=d.infantry?'firing':u.posture;return 15;
 case 'scan':for(const t of this.live(1-u.side))if(this.visible(u,t))u.progress[t.id]=(u.progress[t.id]||0)+30*Math.min(1,u.men/4);this.detect(1);return C.scan;
 case 'hide':need(this.stealth(u)>0,'実効ステルスが0です');u.exposure=0;return C.hide;
 case 'face':u.facing=p.facing;return d.fixed&&u.state==='ready'?C.posture:0;
 case 'posture':need(d.infantry&&P[p.posture],'歩兵の姿勢を指定');u.posture=p.posture;return u.type==='assault'&&p.posture==='combat'?0:C.posture;
 case 'move':case 'movefire':{const route=this.validateMove(u,p);if(cmd==='movefire')need(p.shot,'射撃地点を指定');const origin={q:u.q,r:u.r};for(const step of route.path){if(this.live().some(v=>v.id!==u.id&&key(v)===key(step))){this.note('進路上で接触・移動停止');break;}if(u.equipment==='wire'){this.wires[u.side].add(key(u));this.wires[u.side].add(key(step));}Object.assign(u,step);this.detect(0);for(const watcher of this.live(1-u.side)){if(watcher.ambushUntil>this.time&&arc(watcher,u)<=1&&watcher.intel[u.id]?.current&&watcher.intel[u.id].level>=2&&dist(watcher,u)<=(W[U[watcher.type].weapon]?.range||0)&&watcher.pp.fire>0){const reaction=this.shoot(watcher,u);watcher.next+=reaction;watcher.ambushUntil=0;this.note(watcher.id+' 待ち伏せ射撃');if(!u.alive)break;}}if(!u.alive)break;const m=this.mines.find(m=>m.strength>0&&key(m)===key(u));if(m&&!(m.side===u.side&&this.live().some(v=>v.id===m.manager))){if(m.type==='ap'&&!d.infantry&&d.weight>=2)m.strength--;else if((m.type==='ap'&&(d.infantry||d.weight===1))||(m.type==='at'&&d.weight>=2)){if(this.rand()<.65){this.damage(u,m.type==='ap'?25:18);m.strength--;if(m.type==='at'){u.mobility=2;u.mobilityUntil=this.time+C.damageDuration;}this.note(`${u.id} 地雷作動`);break;}}}if(!u.alive)break;}u.facing=p.facing??direction(origin,u);u.exposure+=15;u.movedUntil=this.time+20;let cost=this.moveCost(route);if(cmd==='movefire'&&u.alive)cost+=this.shoot(u,p.shot,p.kind||'fire',true)+d.penalty;return cost;}
 case 'fire':case 'suppress':case 'at':return this.shoot(u,p,cmd);
 case 'snipe':need(u.type==='sniper'&&enemy&&u.intel[enemy.id]?.level===3,'識別済みの敵を指定');{const c=this.shoot(u,enemy);if(u.lastHit&&enemy.alive&&this.rand()<.6){enemy.equipment='none';enemy.radioRestore=this.time+45;this.note('通信要員無力化。交代まで45TU');}return c;}
 case 'assault':need(u.type==='assault'&&enemy&&!U[enemy.type].infantry&&dist(u,enemy)<=1&&u.intel[enemy.id]?.level>=2,'隣接した接触以上の車両が必要');need(u.suppressedUntil<=this.time,'制圧中は肉薄不可');u.exposure+=70;u.lastShot=this.time;if(this.rand()<.7){this.damage(enemy,65);enemy.mobility=2;enemy.mobilityUntil=this.time+C.damageDuration}else this.damage(u,35);return C.assault;
 case 'split':need(d.infantry&&u.men>=12,'分割には12人以上が必要（最小6人）');{const pos=adjacent(u).find(p=>this.map[key(p)]&&T[this.map[key(p)].terrain].move<Infinity&&!this.live().some(v=>key(v)===key(p)));need(pos,'隣接空きhexが必要');const old=u.hp,n=this.add(u.type,u.side,pos.q,pos.r);n.men=6;n.emergency=u.emergency;n.severe=u.severe;n.hp=Math.min(Math.floor(old/2),this.maxHP(n));u.men-=6;u.hp=old-n.hp;n.next=this.time+C.split+E[u.equipment].weight;n.facing=u.facing;n.posture=u.posture;n.equipment=u.equipment;n.pp={};for(const k of Object.keys(u.pp)){n.pp[k]=Math.floor(u.pp[k]/2);u.pp[k]-=n.pp[k]}n.intel=structuredClone(u.intel);return C.split;}
 case 'merge':need(near&&near.type===u.type&&d.infantry&&near.men+u.men<=30&&near.next<=this.time,'隣接・行動可能・同兵種・合計30人以内');u.men+=near.men;u.severe ||=near.severe;u.emergency ||=near.emergency;u.hp=Math.min(this.maxHP(u),u.hp+near.hp);for(const k of Object.keys(u.pp))u.pp[k]=Math.min(k==='fire'?6:k==='suppress'?4:k==='at'?2:1,u.pp[k]+near.pp[k]);near.alive=false;return C.merge;
 case 'dig':need(d.infantry&&cell.terrain==='plain','平地の歩兵のみ');cell.terrain='trench';cell.side=u.side;return C.dig;
 case 'mine':need(u.type==='engineer'&&['ap','at'].includes(p.type),'工兵と地雷種別が必要');need(!this.mines.some(m=>key(m)===key(u)&&m.strength),'既に地雷原があります');this.mines.push({...{q:u.q,r:u.r},side:u.side,type:p.type,strength:3,manager:u.id});return C.mine;
 case 'clear':case 'breach':need(u.type==='engineer'&&dist(u,p)<=1,'工兵が隣接している必要があります');{const m=this.mines.find(m=>key(m)===key(p)&&m.strength);need(m,'対象地点に地雷がありません');m.strength=Math.max(0,m.strength-(cmd==='breach'?3:1));return C[cmd];}
 case 'bridge':need(u.type==='engineer'&&dist(u,p)<=1&&this.map[key(p)],'工兵が隣接する地点を指定');{const c=this.map[key(p)];need(c.terrain==='river'||c.bridge,'川・橋のみ');c.bridge=!c.bridge;c.terrain=c.bridge?'road':'river';return 40;}
 case 'repair':need(!d.infantry&&u.mobility>0,'機動損傷した車両のみ');u.mobilityUntil=Math.max(this.time,u.mobilityUntil-45);return C.repair;
 case 'deploy':need(d.fixed&&u.state==='transport','輸送状態の固定火器のみ');u.state='deploying';u.stateUntil=this.time+C.deploy;return C.deploy;
 case 'pack':need(d.fixed&&u.state==='ready','準備完了の固定火器のみ');u.state='packing';u.stateUntil=this.time+C.pack;return C.pack;
 case 'resupply':{const source=base||this.live(u.side).find(v=>v.type.startsWith('truck')&&dist(v,u)<=1);need(source,'味方陣地または補給車に隣接してください');need(!base||base.hp>0,'陣地が機能停止しています');const info=this.resupplyInfo(u);need(info,'補給物資不足');this.resources[u.side]-=info.cost;u.pp={fire:6,suppress:4,at:2,smoke:1};return C.resupply+(base?Math.ceil(10*(1-base.hp/base.maxHp)):0);}
 case 'recruit':need(base&&base.hp>0&&this.cp[u.side]>=2,'稼働陣地と指揮ポイント2が必要');this.cp[u.side]-=2;base.recruits+=6;return C.reinforce;
 case 'load':need(u.type.startsWith('truck')&&base&&base.recruits>=6&&u.cargo+6<=d.capacity,'陣地に補充人員6人と空き積載が必要');base.recruits-=6;u.cargo+=6;return C.reinforce;
 case 'replace':{const truck=this.live(u.side).find(v=>v.type.startsWith('truck')&&dist(v,u)<=1&&v.cargo>=6);need(d.infantry&&truck&&this.safe(u),'安全な歩兵と補充人員搭載の補給車が必要');truck.cargo-=6;truck.evac+=6;u.severe=false;u.hp=Math.max(u.hp,Math.min(this.maxHP(u)*.8,u.hp+24));return C.reinforce;}
 case 'heal':need(u.type==='medic'&&near&&U[near.type].infantry&&this.safe(near)&&this.stealth(near)>0,'安全・隠匿可能な隣接歩兵が必要');near.hp=Math.min(this.maxHP(near),near.hp+24);return C.heal;
 case 'capture':{const b=this.bases.find(b=>key(b)===key(u));need(d.infantry&&b&&b.side!==u.side,'敵陣地上の歩兵のみ');need(!this.live(1-u.side).some(v=>dist(v,b)<=1),'隣接敵部隊を排除してください');b.capture=(b.capture||0)+u.men;need(u.men>0,'人数不足');if(b.capture>=30){b.side=u.side;b.capture=0;this.note('陣地占領');if(this.bases.every(v=>v.side===u.side))this.winner=u.side;}return C.capture;}
 case 'surrender':need(d.infantry&&enemy&&dist(u,enemy)<=1&&u.intel[enemy.id]?.level>=2&&(enemy.hp<=this.maxHP(enemy)*.3||enemy.mobility===2||enemy.disarmed),'追い詰めた隣接敵が必要');{const supporters=this.live(u.side).filter(v=>U[v.type].infantry&&dist(v,enemy)<=1);supporters.forEach(v=>v.exposure+=50);if(this.rand()<Math.min(.98,.7+(supporters.length-1)*.045)){enemy.alive=false;this.cp[u.side]+=3;this.note('降伏受諾・指揮ポイント +3')}else{this.note('降伏拒否');if(this.rand()<.5)this.damage(u,12)}return C.surrender;}
 case 'disarm':need(enemy&&dist(u,enemy)<=1&&enemy.hp<this.maxHP(enemy)*.3&&u.intel[enemy.id]?.level>=2,'瀕死の隣接敵が必要');if(this.rand()<.6){enemy.disarmed=true;enemy.pp.fire=0;enemy.pp.at=0;enemy.pp.suppress=0}return C.fire;
 case 'wire':{const other=this.live(u.side).find(v=>v.id===p.target)||this.bases.find(v=>v.side===u.side&&v.hp>0&&key(v)===p.target);need(u.equipment==='wire'&&other&&(other.equipment==='wire'||other.maxHp),'両端に通信線装備部隊が必要');const queue=[u],routes={[key(u)]:[u]};while(queue.length&&!routes[key(other)]){const point=queue.shift();for(const n of adjacent(point))if(this.map[key(n)]&&T[this.map[key(n)].terrain].move<Infinity&&!routes[key(n)]){routes[key(n)]=[...routes[key(point)],n];queue.push(n)}}const route=routes[key(other)];need(route,'敷設可能な経路がありません');this.wires[u.side].add(key(u));this.wires[u.side].add(key(other));const left=route.find(n=>!this.wires[u.side].has(key(n)));if(left)this.wires[u.side].add(key(left));const right=[...route].reverse().find(n=>!this.wires[u.side].has(key(n)));if(right)this.wires[u.side].add(key(right));return C.wire;}
 case 'refit':need(base&&u.type.startsWith('truck')&&['truck','truckArmed','truckArmored'].includes(p.type)&&u.cargo<=U[p.type].capacity,'陣地・補給車・積載上限内で変更');u.type=p.type;u.hp=Math.min(u.hp,this.maxHP(u));return 30;
 case 'equipment':need(base&&E[p.equipment],'陣地で装備を変更できます');u.equipment=p.equipment;return 15;
 case 'smoke':need(u.pp.smoke>0,'煙幕不足');u.pp.smoke--;u.exposure=Math.max(0,u.exposure-30);return 10;
 default:throw Error('未実装の行動です');}}
 // Read-only resupply eligibility, shared by execution and recovery planning.
 resupplyInfo(u){
  const base=this.bases.find(b=>dist(u,b)<=1&&b.side===u.side);
  const source=base||this.live(u.side).find(v=>v.type.startsWith('truck')&&dist(v,u)<=1);
  if(!source||base&&base.hp<=0)return null;
  let cost=0;for(const [k,max] of Object.entries({fire:6,suppress:4,at:2,smoke:1}))cost+=(max-u.pp[k])*(k==='fire'?1:k==='suppress'?2:3);
  return this.resources[u.side]>=cost?{source,cost}:null;
 }
 ammoRecovery(u){
  if(this.resupplyInfo(u))return {cmd:'resupply',params:{}};
  const budget=this.movementBudget(u);
  if(budget<=0)return null;
  // Same weighted movement graph and known occupancy; only the planning
  // horizon is extended. Each actual move still uses validateMove()/act().
  const routes=this.path(u,undefined,Infinity,budget);
  const destinations=Object.values(this.map).filter(p=>routes.paths[key(p)]?.length&&this.resupplyInfo({...u,q:p.q,r:p.r}));
  destinations.sort((a,b)=>routes.costs[key(a)]-routes.costs[key(b)]);
  if(!destinations.length)return null;
  if(U[u.type].fixed&&u.state!=='transport')return u.state==='ready'?{cmd:'pack',params:{}}:{cmd:'wait',params:{}};
  const route=routes.paths[key(destinations[0])];
  const reachable=this.path(u).costs;
  let end=null;for(const p of route){if(reachable[key(p)]===undefined)break;end=p;}
  return end?{cmd:'move',params:{...end,facing:direction(u,end)}}:null;
 }
 ai(u){ // Tactical decisions read only this unit's acquired intelligence; no hidden player coordinate lookup.
 // Returns {unit,cmd,params,cost,error?} describing the action actually
 // taken (via the same act()/perform() legality path below), so a caller
 // (e.g. Spectator Mode) can display/trace AI decisions without
 // re-deciding or duplicating this logic.
 const contacts=Object.values(u.intel).filter(m=>m.level>=2).sort((a,b)=>dist(u,a)-dist(u,b));const target=contacts[0];
 const run=(cmd,params={})=>({unit:u.id,cmd,params,cost:this.act(u.id,cmd,params)});
 // Congestion/overcommit shaping: reads only this side's own units (always
 // public to their own side, like this.bases/path() already assume) and
 // each ally's own already-shared .intel -- never the enemy's hidden state.
 // Goal is to spread units out and avoid every unit converging on the same
 // hex/target, not to add a hard cap on attackers.
 const allies=this.live(u.side).filter(v=>v.id!==u.id);
 const attackersOn=m=>allies.filter(v=>{const w=W[U[v.type].weapon];return w&&v.intel[m.id]?.current&&v.intel[m.id].level>=2&&dist(v,v.intel[m.id])<=w.range}).length;
 const congestion=hex=>allies.filter(v=>dist(v,hex)<=1).length;
 const ammoEmpty=!!U[u.type].weapon&&u.pp.fire===0&&u.pp.suppress===0&&u.pp.at===0;
 try{
  if(ammoEmpty){const recovery=this.ammoRecovery(u);if(recovery)return run(recovery.cmd,recovery.params);}
  if(!ammoEmpty&&U[u.type].infantry&&this.bases.some(b=>key(b)===key(u)&&b.side!==u.side)&&!contacts.some(v=>v.current&&dist(v,u)<=1))return run('capture');
  if(!ammoEmpty&&U[u.type].fixed&&u.state==='transport')return run('deploy');
  if(target&&target.current&&U[u.type].weapon&&dist(u,target)<=W[U[u.type].weapon].range&&u.pp.fire)return run('fire',target);
  // Minimal relief/rotation: a degraded unit (severe casualties, pinned by
  // suppression, out of ammunition, or mobility-killed) that isn't forced
  // to fight right now falls back toward its own base instead of adding to
  // a front-line jam -- existing move legality only, no new occupancy or
  // swap rules.
  const ownBase=this.bases.find(b=>b.side===u.side);
  const degraded=(u.severe||u.suppressedUntil>this.time||u.mobility===2||ammoEmpty)&&!contacts.some(v=>v.current&&dist(v,u)<=1);
  const objective=ammoEmpty?ownBase:degraded&&ownBase?ownBase:(contacts.length?[...contacts].sort((a,b)=>(dist(u,a)+attackersOn(a)*1.5)-(dist(u,b)+attackersOn(b)*1.5))[0]:this.bases.find(b=>b.side!==u.side));
  if(objective&&!U[u.type].fixed){const choices=Object.values(this.path(u).paths).filter(p=>p.length).map(p=>p.at(-1)).sort((a,b)=>(dist(a,objective)+congestion(a)*.5)-(dist(b,objective)+congestion(b)*.5));if(choices.length&&dist(choices[0],objective)<dist(u,objective))return run('move',{...choices[0],facing:direction(u,objective)});}
  return run('scan');
 }catch(e){this.act(u.id,'wait');return {unit:u.id,cmd:'wait',params:{},cost:C.wait,error:e.message};}
 }
 serialize(){return JSON.stringify({...this,wires:this.wires.map(s=>[...s])})}
 restore(s){Object.assign(this,JSON.parse(s));this.wires=this.wires.map(s=>new Set(s));return this}
}
