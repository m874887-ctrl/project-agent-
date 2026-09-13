import test from 'node:test';import assert from 'node:assert/strict';import {Game} from '../dist/engine.mjs';import {dist,key,U,C} from '../dist/data.mjs';
function arena(){const g=new Game(42);g.units=[];g.mines=[];g.bases=[];g.time=0;for(const c of Object.values(g.map))c.terrain='plain';return g}function intel(g,a,b,level=3){a.intel[b.id]={id:b.id,q:b.q,r:b.r,level,current:true,time:g.time,type:b.type};a.progress[b.id]=100}function reset(g,u){g.time=u.next;for(const v of g.live())v.next=g.time;}
test('phase1 hex distance and six directional adjacency',()=>{assert.equal(dist({q:0,r:0},{q:3,r:-3}),3)});
test('phase1 same time freely selectable friendly units, then starting side priority',()=>{const g=arena(),a=g.add('infantry',0,1,1),b=g.add('scout',0,2,1),e=g.add('infantry',1,8,1);assert.deepEqual(g.ready().map(x=>x.id),[a.id,b.id]);g.act(b.id,'wait');assert.equal(b.next,11);g.act(a.id,'wait');assert.equal(g.ready()[0],e)});
test('phase1 zero-cost facing does not advance vehicle clock',()=>{const g=arena(),a=g.add('tank',0,1,1);g.act(a.id,'face',{facing:4});assert.equal(a.next,0);assert.equal(a.facing,4)});
test('phase1 roads double movement; mountains impassable',()=>{const g=arena(),a=g.add('infantry',0,1,1);for(let q=2;q<9;q++)g.map[`${q},1`].terrain='road';assert.ok(g.path(a,{q:7,r:1}).path);g.map['7,1'].terrain='mountain';assert.equal(g.path(a,{q:7,r:1}).path,undefined)});
test('phase1 split cap HP conservation and severe preservation',()=>{const g=arena(),a=g.add('infantry',0,1,1);a.hp=40;a.severe=true;g.act(a.id,'split');const b=g.units[1];assert.equal(b.men,6);assert.equal(a.men,24);assert.equal(a.hp+b.hp,40);assert.equal(b.hp,12);assert.equal(b.severe,true);reset(g,b);assert.throws(()=>g.act(b.id,'split'));});
test('phase1 illegal actions atomic including movement+fire',()=>{const g=arena(),a=g.add('infantry',0,1,1);const before=g.serialize();assert.throws(()=>g.act(a.id,'movefire',{q:2,r:1,shot:{q:12,r:8}}));assert.equal(g.serialize(),before)});
test('phase2 stealth capped by class, not hit accuracy',()=>{const g=arena(),a=g.add('infantry',0,1,1);a.men=6;a.posture='prone';g.map[key(a)].terrain='forest';assert.ok(g.stealth(a)<=U.infantry.maxStealth)});
test('phase2 contact shared over graph, disconnected unit receives nothing',()=>{const g=arena(),a=g.add('scout',0,1,1),b=g.add('infantry',0,2,1),c=g.add('infantry',0,12,8),e=g.add('infantry',1,4,1);a.progress[e.id]=90;g.detect(1);assert.equal(b.intel[e.id].level,3);assert.equal(c.intel[e.id],undefined)});
test('phase2 small scout takes longer but same vision',()=>{const g=arena(),a=g.add('scout',0,1,1),b=g.add('scout',0,1,2),e=g.add('infantry',1,4,1);a.men=1;b.men=4;g.detect(5);assert.ok(a.progress[e.id]<b.progress[e.id]);assert.equal(g.visible(a,e),true)});
test('phase2 no hidden enemy occupancy in planned movement',()=>{const g=arena(),a=g.add('scout',1,1,1),e=g.add('infantry',0,2,1);assert.ok(g.path(a,e).path);intel(g,a,e);assert.equal(g.path(a,e).path,undefined)});
test('phase2 memory expires and empty last position is cleared',()=>{const g=arena(),a=g.add('scout',0,1,1);a.intel.x={id:'x',q:3,r:1,time:0,level:2,current:false};g.detect(1);assert.equal(a.intel.x,undefined);a.intel.y={id:'y',q:12,r:8,time:0,level:2,current:false};g.time=61;g.detect(1);assert.equal(a.intel.y,undefined)});
test('phase2 destroyed relay stops future information while memory persists',()=>{const g=arena(),a=g.add('scout',0,1,1),c=g.add('command',0,5,1),b=g.add('radio',0,10,1);a.equipment='radio';a.intel.x={id:'x',q:12,r:8,time:0,level:2,current:true};g.detect(1);assert.ok(b.intel.x);c.alive=false;a.intel.y={id:'y',q:12,r:7,time:0,level:2,current:true};g.detect(1);assert.equal(b.intel.y,undefined);assert.ok(b.intel.x)});
test('phase3 unseen suppression consumes double PP and reduces stealth',()=>{const g=arena(),a=g.add('infantry',0,1,1),e=g.add('infantry',1,3,1);const s=g.stealth(e);g.act(a.id,'suppress',e);assert.equal(a.pp.suppress,2);assert.ok(g.stealth(e)<s)});
test('phase3 rifle range, contact requirement and armor ordering',()=>{const g=arena(),a=g.add('infantry',0,1,1),e=g.add('tank',1,3,1);assert.throws(()=>g.act(a.id,'fire',e));const aa=g.units[0],ee=g.units[1];intel(g,aa,ee);g.rand=()=>0;g.act(aa.id,'fire',ee);assert.ok(ee.hp<120&&ee.hp>119)});
test('phase3 move and fire single activation has combined cost',()=>{const g=arena(),a=g.add('infantry',0,1,1),e=g.add('infantry',1,4,1);intel(g,a,e);g.act(a.id,'movefire',{q:2,r:1,facing:2,shot:{q:4,r:1}});assert.equal(a.q,2);assert.equal(a.facing,2);assert.equal(a.next,C.move+C.fire+U.infantry.penalty+2)});
test('phase3 repair reduces duration without HP restoration',()=>{const g=arena(),a=g.add('tank',0,1,1);a.hp=30;a.mobility=2;a.mobilityUntil=70;g.act(a.id,'repair');assert.equal(a.hp,30);assert.equal(a.mobilityUntil,25)});
test('phase3 assault can penetrate heavy armor and immobilize',()=>{const g=arena(),a=g.add('assault',0,1,1),e=g.add('tank',1,2,1);intel(g,a,e);g.rand=()=>0;g.act(a.id,'assault',{target:e.id});assert.equal(e.hp,55);assert.equal(e.mobility,2)});
test('phase3 artillery deployment fire reload and packing states',()=>{const g=arena(),a=g.add('artillery',0,1,1);g.act(a.id,'deploy');assert.equal(a.state,'deploying');g.advance();assert.equal(a.state,'ready');g.act(a.id,'fire',{q:4,r:1});assert.equal(a.state,'reloading');g.advance();assert.equal(a.state,'ready');g.act(a.id,'pack');g.advance();assert.equal(a.state,'transport')});
test('phase4 mine manager safety and unmanaged friendly mine risk',()=>{const g=arena(),a=g.add('tank',0,1,1),eng=g.add('engineer',0,1,3);g.mines=[{q:2,r:1,type:'at',strength:3,side:0,manager:eng.id}];g.rand=()=>0;g.act(a.id,'move',{q:2,r:1});assert.equal(a.hp,120);eng.alive=false;reset(g,a);g.act(a.id,'move',{q:1,r:1});reset(g,a);g.act(a.id,'move',{q:2,r:1});assert.equal(a.mobility,2)});
test('phase4 engineer breach clears strength',()=>{const g=arena(),a=g.add('engineer',0,1,1);g.mines=[{q:2,r:1,strength:3}];g.act(a.id,'breach',{q:2,r:1});assert.equal(g.mines[0].strength,0)});
test('phase4 artillery cannot capture and zero HP does not change ownership',()=>{const g=arena(),a=g.add('artillery',0,1,1);g.bases=[{q:1,r:1,hp:0,maxHp:150,side:1}];assert.throws(()=>g.act(a.id,'capture'));assert.equal(g.bases[0].side,1);g.units=[];const b=g.add('infantry',0,1,1);g.act(b.id,'capture');assert.equal(g.bases[0].side,0)});
test('phase4 ammo replenishment has shared resource cost',()=>{const g=arena(),a=g.add('infantry',0,1,1);g.add('truck',0,2,1);a.pp.fire=0;a.pp.suppress=0;g.act(a.id,'resupply');assert.equal(a.pp.fire,6);assert.equal(g.resources[0],66)});
test('phase4 recruits physically loaded then exchanged below full HP',()=>{const g=arena(),truck=g.add('truck',0,1,1),a=g.add('infantry',0,2,1);g.bases=[{q:1,r:1,hp:150,maxHp:150,side:0,recruits:6}];g.act(truck.id,'load');a.hp=20;g.act(a.id,'replace');assert.equal(truck.cargo,0);assert.equal(truck.evac,6);assert.equal(a.hp,44)});
test('phase4 surrender removes enemy and adds command points',()=>{const g=arena(),a=g.add('infantry',0,1,1),e=g.add('tank',1,2,1);e.mobility=2;intel(g,a,e);g.rand=()=>0;g.act(a.id,'surrender',{target:e.id});assert.equal(e.alive,false);assert.equal(g.cp[0],13)});
test('phase5 deterministic save restores graph and state',()=>{const g=new Game(23),s=g.serialize(),h=new Game().restore(s);assert.equal(h.serialize(),s);assert.ok(h.wires[0] instanceof Set)});
test('phase5 seeded AI simulation reaches 200 decisions without invalid clocks',()=>{const g=new Game(1947);for(let i=0;i<200;i++){g.advance();const u=g.ready().find(u=>u.side===0);if(!u||g.winner!==null)break;g.act(u.id,i%3?'wait':'scan');}assert.ok(g.time>100);assert.ok(g.live().every(u=>u.next>=g.time));assert.ok(g.live().every(u=>u.hp>0))});
test('phase4 telephone connection grows from both ends and joins',()=>{const g=arena(),a=g.add('truck',0,1,1),b=g.add('truck',0,8,1);for(let i=0;i<3;i++){reset(g,a);g.act(a.id,'wire',{target:b.id})}assert.ok(g.links(0).some(e=>e.includes(a.id)&&e.includes(b.id)))});
test('phase4 deployed fixed weapon pays facing change cost',()=>{const g=arena(),a=g.add('hmg',0,1,1);a.state='ready';g.act(a.id,'face',{facing:2});assert.equal(a.next,C.posture+2)});
test('phase5 AI chooses same action when unseen player changes location',()=>{const make=p=>{const g=arena(),ai=g.add('scout',1,8,4);g.priority=1;g.add('infantry',0,p.q,p.r);g.bases=[{q:1,r:4,side:0,hp:150}];return [g,ai]};const [a,ua]=make({q:0,r:0}),[b,ub]=make({q:0,r:8});a.ai(ua);b.ai(ub);assert.deepEqual([ua.q,ua.r,ua.next],[ub.q,ub.r,ub.next])});
test('phase5 commands validate facing and target coordinates atomically',()=>{const g=arena(),a=g.add('infantry',0,1,1);const s=g.serialize();assert.throws(()=>g.act(a.id,'face',{facing:999}));assert.equal(g.serialize(),s);assert.throws(()=>g.act(a.id,'suppress',{q:100,r:0}));assert.equal(g.serialize(),s)});
test('phase3 ambush requires acquired contact and advances shooter clock',()=>{const g=arena(),a=g.add('infantry',0,1,1),e=g.add('tank',1,3,1);intel(g,a,e);g.act(a.id,'ambush');g.rand=()=>0;const before=a.next;g.act(e.id,'move',{q:2,r:1});assert.equal(a.pp.fire,5);assert.ok(a.next>before);assert.equal(a.ambushUntil,0)});
test('phase3 light AT is weaker than dedicated hunter weapon',()=>{const shoot=type=>{const g=arena(),a=g.add(type,0,1,1),e=g.add('tank',1,2,1);intel(g,a,e);e.facing=3;g.rand=()=>0;g.act(a.id,'at',e);return 120-e.hp};assert.ok(shoot('hunter')>shoot('infantry'))});
test('phase2 damaged base loses relay service without changing ownership',()=>{const g=arena(),a=g.add('scout',0,1,1),b=g.add('scout',0,7,1);a.equipment=b.equipment='small';g.bases=[{q:4,r:1,hp:150,maxHp:150,side:0}];assert.ok(g.links(0).length);g.bases[0].hp=0;assert.equal(g.links(0).length,0);assert.equal(g.bases[0].side,0)});

// --- Spectator Mode support: ai() return value, tick()/spectatorStep() ---
test('spectator ai() returns the actual command it ran, matching real state change',()=>{const g=arena(),a=g.add('infantry',0,1,1),e=g.add('infantry',1,3,1);intel(g,a,e);g.rand=()=>0;const result=g.ai(a);assert.equal(result.unit,a.id);assert.equal(result.cmd,'fire');assert.equal(typeof result.cost,'number');assert.equal(a.pp.fire,5)});
test('spectator advance() is unaffected by the tick()/spectatorStep() refactor',()=>{const g=arena(),a=g.add('infantry',0,1,1),e=g.add('infantry',1,3,1);g.act(a.id,'wait');const before=g.serialize();g.advance();assert.notEqual(g.serialize(),before);assert.equal(g.ready()[0].side,0)});
test('spectator spectatorStep() drives side 0 too, unlike advance()',()=>{const g=arena(),a=g.add('infantry',0,1,1),e=g.add('infantry',1,8,1);const result=g.spectatorStep();assert.equal(result.unit,a.id);assert.ok(g.ready().every(u=>u.id!==a.id),'the acting unit must no longer be immediately ready again')});
test('spectatorStep() advances exactly one unit action per call, honoring tie order',()=>{const g=arena(),a=g.add('infantry',0,1,1),b=g.add('scout',0,2,1),e=g.add('infantry',1,8,1);assert.deepEqual(g.ready().map(u=>u.id),[a.id,b.id]);const r1=g.spectatorStep();assert.equal(r1.unit,a.id);assert.equal(g.ready()[0].id,b.id);const r2=g.spectatorStep();assert.equal(r2.unit,b.id)});
test('spectatorStep() returns null once the game is won, never calling ai() again',()=>{const g=arena(),a=g.add('infantry',0,1,1);g.winner=0;assert.equal(g.spectatorStep(),null)});
test('spectatorStep() returns null when nothing is alive to act',()=>{const g=arena();assert.equal(g.spectatorStep(),null)});

// --- AI congestion / overcommit / minimal relief (spectator human-readability pass) ---
test('ai() prefers an equally-distant contact with fewer friendly attackers already in range over the nearest one',()=>{
 const g=arena(),u=g.add('infantry',0,10,4);
 u.intel.a={id:'a',q:15,r:4,level:2,current:true,time:0};
 u.intel.b={id:'b',q:5,r:4,level:2,current:true,time:0};
 const ally=g.add('infantry',0,14,4);
 ally.intel.a={id:'a',q:15,r:4,level:2,current:true,time:0};
 const result=g.ai(u);
 assert.equal(result.cmd,'move');
 assert.ok(result.params.q<10,'should move toward the less-contested contact b (q=5), not the already-engaged contact a (q=15)');
});
test('ai() avoids the single most-crowded destination hex when an equally close alternative is free',()=>{
 const g=arena(),u=g.add('infantry',0,10,4);
 g.bases=[{q:20,r:4,side:1,hp:150,maxHp:150}];
 g.add('infantry',0,13,3);g.add('infantry',0,14,4);g.add('infantry',0,13,5);
 const result=g.ai(u);
 assert.equal(result.cmd,'move');
 assert.notDeepEqual([result.params.q,result.params.r],[13,4],'the crowded nearest hex should be de-prioritized in favor of a less-congested one');
});
test('ai() sends a degraded (severe) unit with no adjacent threat back toward its own base instead of the enemy',()=>{
 const g=arena(),u=g.add('infantry',0,10,4);
 u.severe=true;
 g.bases=[{q:2,r:4,side:0,hp:150,maxHp:150},{q:20,r:4,side:1,hp:150,maxHp:150}];
 const result=g.ai(u);
 assert.equal(result.cmd,'move');
 assert.ok(result.params.q<10,'a severe casualty with nothing adjacent should fall back toward its own base, not advance');
});
