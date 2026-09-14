// 検証用の仮配置。戦闘ルール・兵種性能とは独立した地形と初期座標。
import {key} from './data.mjs';
export const MAP_WIDTH = 26;
export const MAP_HEIGHT = 9;

export function createBattlefield() {
  const map = {};
  for (let q = 0; q < MAP_WIDTH; q++) {
    for (let r = 0; r < MAP_HEIGHT; r++) {
      let terrain = 'plain';
      // 北側: 森林回廊。後方の小林では潜入・再隠匿を短距離で試せる。
      if ((q >= 8 && q <= 18 && r <= 2) ||
          (q >= 3 && q <= 5 && (r === 0 || r === 2))) terrain = 'forest';
      // 中央: 市街地を挟んだ幅のある平地。側方展開・包囲の余地を残す。
      if ([11, 15].includes(q) && [3, 4].includes(r)) terrain = 'urban';
      // 南側: 横断道路と後方・中央への接続道路。
      if (r === 7 || ([2, 23].includes(q) && r >= 4 && r <= 7) ||
          ([10, 16].includes(q) && r >= 4 && r <= 7)) terrain = 'road';
      if (q === 13) terrain = 'river';
      // 北・中央・南の独立した渡河点。中央橋の東側に地雷原を配置。
      const bridge = q === 13 && [2, 4, 7].includes(r);
      if (bridge) terrain = 'road';
      if ((q === 11 && r === 0) || (q === 16 && r === 8)) terrain = 'mountain';
      map[key({q, r})] = {q, r, terrain, ...(bridge ? {bridge: true} : {})};
    }
  }
  return map;
}

// 同陣営の部隊中心間は最低3hex（間に最低2hexの空き）。兵種・人数は据え置き。
export const FRIENDLY_DEPLOYMENT = [
  ['scout', 7, 1], ['infantry', 7, 4], ['assault', 7, 7],
  ['engineer', 10, 4], ['tank', 4, 7], ['artillery', 1, 1],
  ['truck', 1, 7], ['command', 4, 4], ['sniper', 4, 1], ['medic', 1, 4],
];
export const ENEMY_DEPLOYMENT = [
  ['infantry', 18, 4], ['tank', 18, 7], ['engineer', 15, 4],
  ['scout', 18, 1], ['artillery', 24, 7], ['command', 24, 4], ['assault', 21, 4],
];
export function createBases() {
  return [
    {q: 2, r: 4, side: 0, hp: 150, maxHp: 150, recruits: 0},
    {q: 23, r: 4, side: 1, hp: 150, maxHp: 150, recruits: 0},
  ];
}

// Initial minefields, seeded the same way Game's constructor always has
// (engine.mjs resolves `manager` to that side's own engineer once units
// exist). Kept here, per scenario, so an alternate scenario (see
// scenario_medium.mjs) can place its own without engine.mjs hardcoding
// small-map coordinates.
export const INITIAL_MINES = [
  {q: 14, r: 4, type: 'at', side: 1},
];
