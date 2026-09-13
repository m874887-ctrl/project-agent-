// 全バランス値は仮仕様。TUは独立したタイムライン時間。
export const C={move:10,fire:20,scan:15,wait:10,hide:15,posture:8,split:20,merge:20,dig:35,mine:25,clear:25,breach:12,repair:25,resupply:20,capture:30,surrender:20,assault:40,deploy:35,pack:30,reload:30,heal:30,reinforce:25,wire:10,memory:60,suppressed:40,damageDuration:70};
export const T={plain:{name:'平地',move:1,stealth:0,cover:0,color:'#404c43'},road:{name:'道路',move:.5,stealth:-15,cover:0,color:'#74715d'},river:{name:'川',move:1.7,stealth:-15,cover:0,color:'#294f63'},urban:{name:'市街地',move:1.4,stealth:15,cover:.2,color:'#625f60'},forest:{name:'森林',move:2,stealth:30,cover:.15,color:'#254b3b'},mountain:{name:'山岳',move:Infinity,stealth:20,cover:.3,color:'#393d46'},trench:{name:'塹壕',move:1,stealth:25,cover:.3,color:'#716245'}};
export const W={rifle:{name:'小銃＋LMG',range:3,accuracy:.76,damage:24,penetration:0},smg:{name:'短機関銃',range:3,accuracy:.72,damage:27,penetration:0},sniper:{name:'狙撃銃',range:6,accuracy:.9,damage:32,penetration:0},cannon:{name:'戦車砲',range:5,accuracy:.8,damage:48,penetration:70},howitzer:{name:'榴弾砲',range:9,accuracy:.65,damage:52,penetration:45},at:{name:'対戦車装備',range:3,accuracy:.75,damage:42,penetration:90},hmg:{name:'重機関銃',range:5,accuracy:.8,damage:30,penetration:0}};
export const E={none:{name:'軽装',weight:0,radio:0},radio:{name:'通常無線',weight:3,radio:7},small:{name:'小型無線',weight:1,radio:4},wire:{name:'通信線装備',weight:2,radio:0},medical:{name:'医療装備',weight:2,radio:0},mines:{name:'地雷・爆破装備',weight:2,radio:0},ammo:{name:'予備弾薬',weight:2,radio:0},lightAT:{name:'軽対戦車装備',weight:2,radio:0}};
const inf={infantry:true,hp:120,men:30,move:3,vision:5,stealth:35,maxStealth:65,weapon:'rifle',equipment:'lightAT',penalty:12};
export const U={infantry:{...inf,name:'歩兵',symbol:'I'},assault:{...inf,name:'突撃兵',symbol:'A',weapon:'smg',move:4,penalty:2},scout:{...inf,name:'斥候',symbol:'R',move:5,vision:7,stealth:55,maxStealth:85,equipment:'small'},sniper:{...inf,name:'狙撃兵',symbol:'S',men:6,hp:24,weapon:'sniper',stealth:80,maxStealth:100,equipment:'small'},engineer:{...inf,name:'工兵',symbol:'E',equipment:'mines'},medic:{...inf,name:'衛生兵',symbol:'+',equipment:'medical'},radio:{...inf,name:'通信兵',symbol:'C',equipment:'radio'},hunter:{...inf,name:'対戦車猟兵',symbol:'AT',weapon:'at'},tank:{name:'戦車',symbol:'T',hp:120,men:4,move:4,vision:5,stealth:5,maxStealth:20,weapon:'cannon',equipment:'radio',armor:[85,45,20],resistance:.4,weight:3,penalty:0},artillery:{name:'榴弾砲',symbol:'H',hp:75,men:8,move:2,vision:4,stealth:20,maxStealth:45,weapon:'howitzer',equipment:'radio',fixed:true,penalty:20},truck:{name:'補給トラック',symbol:'L',hp:65,men:2,move:5,vision:4,stealth:15,maxStealth:35,equipment:'wire',weight:2,capacity:30,penalty:0},command:{name:'通信指揮車',symbol:'C',hp:85,men:3,move:4,vision:5,stealth:15,maxStealth:35,equipment:'radio',armor:[20,12,8],weight:2,relay:10,penalty:0},hmg:{...inf,name:'HMG',symbol:'MG',men:6,hp:24,move:2,weapon:'hmg',fixed:true,equipment:'ammo'},bike:{name:'バイク斥候',symbol:'B',hp:25,men:2,move:6,vision:7,stealth:35,maxStealth:60,weapon:'rifle',equipment:'small',weight:1,penalty:8}};
export const P={march:{name:'行軍',stealth:-10,accuracy:-.18,move:1.2},combat:{name:'戦闘体勢',stealth:5,accuracy:0,move:1},prone:{name:'伏せ',stealth:20,accuracy:.07,move:.5},firing:{name:'射撃体勢',stealth:10,accuracy:.15,move:.7}};
export const DIR=[[1,0],[0,1],[-1,1],[-1,0],[0,-1],[1,-1]];
export const key=p=>`${p.q},${p.r}`;
export const dist=(a,b)=>(Math.abs(a.q-b.q)+Math.abs(a.r-b.r)+Math.abs(a.q+a.r-b.q-b.r))/2;
export const adjacent=p=>DIR.map(([q,r])=>({q:p.q+q,r:p.r+r}));
export function direction(a,b){let best=0,v=Infinity;adjacent(a).forEach((p,i)=>{if(dist(p,b)<v){v=dist(p,b);best=i}});return best;}
export const arc=(u,p)=>{const d=Math.abs(direction(u,p)-u.facing);return Math.min(d,6-d)};
// 仮仕様: 補給車の車種差。積載と速度の交換条件を同じデータ形で表す。
U.truckArmed={...U.truck,name:'武装補給車',symbol:'LA',weapon:'rifle',move:4,capacity:24};
U.truckArmored={...U.truck,name:'装甲補給車',symbol:'LT',armor:[35,20,12],move:3,capacity:18};

W.lightAT={name:'軽対戦車装備',range:2,accuracy:.68,damage:28,penetration:45};

// 観戦・表示専用の兵科略称（内部typeキー・IDとは無関係）。実際にU/コード上に
// 存在する兵科のみを対象とし、存在しない兵科（迫撃砲など）は追加しない。
export const SHORT={infantry:'歩',assault:'突',scout:'偵',sniper:'狙',engineer:'工',medic:'衛',radio:'通',hunter:'猟',tank:'戦',artillery:'砲',truck:'補',truckArmed:'武',truckArmored:'装',command:'指',hmg:'重',bike:'単'};
