// Experimental Medium Map -- an alternate scenario, NOT a replacement for
// scenario.mjs. Selected explicitly via `new Game(seed, scenario_medium)`;
// the default `new Game()` still uses the original small map unchanged.
//
// Purpose (see agent_runs / task notes): test whether AI front-line jams
// are caused by Game.ai() itself, or by the small map's width and clustered
// initial deployment leaving no room for a front / second line / reserve
// structure. Game.ai() is NOT modified for this -- same rules, same code,
// only the battlefield and starting positions differ, so any behavioral
// difference observed is attributable to space, not tactics.
import {key} from './data.mjs';

export const MAP_WIDTH = 38;   // ~1.46x the original 26
export const MAP_HEIGHT = 13;  // deeper, not just wider

export function createBattlefield() {
  const map = {};
  for (let q = 0; q < MAP_WIDTH; q++) {
    for (let r = 0; r < MAP_HEIGHT; r++) {
      let terrain = 'plain';
      // No-man's-land forest patch, strictly between the two front lines
      // (q16 west / q21 east -- see deployment below), so it breaks
      // sightlines in the contested middle ground without sitting on top
      // of anyone's deployment column.
      if ([17, 18, 20].includes(q) && r <= 3) terrain = 'forest';
      // Central-south urban block, also between the front lines.
      if (q >= 17 && q <= 21 && (r === 6 || r === 7)) terrain = 'urban';
      // A full-width southern lateral road (flank route), plus two
      // north-south flank roads well clear of every deployment column
      // (q3 / q34), so units are never limited to a single central axis.
      if (r === 11 || ([3, 34].includes(q) && r >= 2 && r <= 11)) terrain = 'road';
      if (q === 19) terrain = 'river';
      // Five independent crossings (vs. the small map's three) spread
      // across the full depth, so no single bridge is ever the only route.
      const bridge = q === 19 && [1, 4, 7, 9, 11].includes(r);
      if (bridge) terrain = 'road';
      if ((q === 14 && r === 12) || (q === 24 && r === 0)) terrain = 'mountain';
      map[key({q, r})] = {q, r, terrain, ...(bridge ? {bridge: true} : {})};
    }
  }
  return map;
}

// Deployment is deliberately layered front / second-line / reserve, with
// back space kept behind reserve to each side's own map edge -- unlike the
// small map's roster, which is all bunched within a few columns of the
// front. Same 10-unit west roster / 7-unit east roster as scenario.mjs, in
// the same order, just placed with depth instead of packed forward.
export const FRIENDLY_DEPLOYMENT = [
  // front line (fastest / most expendable at contact)
  ['scout', 16, 3], ['assault', 16, 9],
  // second line (main line of battle)
  ['infantry', 10, 2], ['tank', 10, 6], ['sniper', 10, 10],
  // reserve / rear support, closest to own base, with back space behind
  // them to the map edge (q0-3) and kept off the very top/bottom rows
  ['engineer', 4, 1], ['artillery', 7, 1], ['command', 5, 5],
  ['medic', 4, 9], ['truck', 7, 9],
];
export const ENEMY_DEPLOYMENT = [
  // second line
  ['infantry', 27, 6], ['tank', 27, 9],
  // forward engineer (mirrors the small map's forward-deployed engineer
  // near the crossing it mines) and front line
  ['engineer', 22, 6], ['scout', 21, 3], ['assault', 21, 9],
  // reserve / rear support, back space to the q37 edge
  ['artillery', 32, 9], ['command', 32, 6],
];
export function createBases() {
  return [
    {q: 2, r: 6, side: 0, hp: 150, maxHp: 150, recruits: 0},
    {q: 35, r: 6, side: 1, hp: 150, maxHp: 150, recruits: 0},
  ];
}
export const INITIAL_MINES = [
  {q: 20, r: 4, type: 'at', side: 1},
];
