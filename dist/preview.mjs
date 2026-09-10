import {U, T, key} from './data.mjs';

// No Game constructors, actions, dice rolls or live object references in preview state.
export function cloneGame(game) {
  return Object.assign(Object.create(Object.getPrototypeOf(game)), structuredClone({...game}));
}
export function moveOptions(game, id) {
  const u=game.live().find(v=>v.id===id), result=new Map();
  if(!u || !game.ready().includes(u))return result;
  // Candidate generation and final legality both belong to the engine.
  for(const cell of Object.values(game.map)) {
    try { const route=game.validateMove(u,cell);result.set(key(cell),route); } catch {}
  }
  return result;
}
export function attackOptions(game,id,kind='fire') {
  const u=game.live().find(v=>v.id===id),result=new Set();
  if(!u || !game.ready().includes(u))return result;
  for(const cell of Object.values(game.map)) {
    try {game.validateShot(u,cell,kind);result.add(key(cell));}catch{}
  }
  return result;
}
export function projectMove(game,id,to,facing,kind='fire') {
  const original=game.live().find(v=>v.id===id);
  if(!original || !game.ready().includes(original))throw Error('現在行動可能な部隊を選択してください');
  if(!Number.isInteger(facing)||facing<0||facing>5)throw Error('Facingは0〜5');
  const route=game.validateMove(original,to),copy=cloneGame(game),u=copy.units.find(v=>v.id===id);
  // Match the movement's per-hex information refresh, without resolving hidden
  // collisions, mines or reactions. Those are uncertain execution events, not previews.
  for(const step of route.path){Object.assign(u,step);copy.detect(0);}
  u.facing=facing;
  const cost=game.actionDelay(original,game.moveCost(route));
  const costs=game.path(original).costs;let previousCost=0;
  const steps=route.path.map(p=>{
    const terrain=game.map[key(p)].terrain;
    const terrainCost=costs[key(p)]-previousCost;previousCost=costs[key(p)];
    return {...p,terrain,label:T[terrain].name,terrainCost};
  });
  return {from:{q:original.q,r:original.r},to:{q:to.q,r:to.r},facing,
    path:steps,distance:steps.length,weightedDistance:route.cost,cost,next:original.next+cost,
    attacks:attackOptions(copy,id,kind),vision:new Set(Object.values(copy.map).filter(p=>copy.visible(u,p)).map(key)),
    copy};
}
export class MovePlan {
  constructor(game,id){this.game=game;this.id=id;this.facing=game.units.find(u=>u.id===id).facing;this.kind='fire';this.cancel();}
  cancel(){this.destination=null;this.shot=null;this.snapshot=null;}
  stage(to){this.snapshot=this.game.serialize();this.destination={q:to.q,r:to.r};this.shot=null;return this.preview();}
  setFacing(facing){this.facing=facing;this.shot=null;return this.destination?this.preview():null;}
  setKind(kind){this.kind=kind;this.shot=null;}
  preview(){
    if(!this.destination)return null;
    const p=projectMove(this.game,this.id,this.destination,this.facing,this.kind);
    if(this.shot){
      const u=p.copy.units.find(v=>v.id===this.id);
      p.copy.validateShot(u,this.shot,this.kind);
      const original=this.game.units.find(v=>v.id===this.id);
      p.cost=this.game.actionDelay(original,this.game.moveCost(this.game.validateMove(original,this.destination))+this.game.shotCost(u)+U[u.type].penalty);
      p.next=original.next+p.cost;p.shot={...this.shot};p.ammo=this.kind==='suppress'?2:1;
    }
    return p;
  }
  aim(to){const p=this.preview();if(!p?.attacks.has(key(to)))throw Error('移動後に射撃できない地点です');this.shot={q:to.q,r:to.r};return this.preview();}
  commit(){
    if(!this.destination)throw Error('移動先を指定してください');
    if(this.snapshot!==this.game.serialize())throw Error('戦況が変わりました。移動先を選び直してください');
    const params={...this.destination,facing:this.facing,...(this.shot?{shot:{...this.shot},kind:this.kind}:{})};
    const result=this.game.act(this.id,this.shot?'movefire':'move',params);this.cancel();return result;
  }
}
// Small common overlay vocabulary; renderers choose fill/stroke/pattern independently.
export function overlays(game,id,kind='fire',projection=null){return [
  {id:'movement',cells:new Set(moveOptions(game,id).keys())},
  {id:'attack',cells:attackOptions(game,id,kind)},
  {id:'futureAttack',cells:projection?.attacks||new Set()},
];}
