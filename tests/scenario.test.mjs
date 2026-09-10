import test from 'node:test';
import assert from 'node:assert/strict';
import {Game} from '../dist/engine.mjs';
import {T, U, key, dist, adjacent} from '../dist/data.mjs';
import {MAP_WIDTH, MAP_HEIGHT} from '../dist/scenario.mjs';

test('expanded map has exactly twice the area with unchanged height and roster', () => {
  const g = new Game();
  assert.equal(MAP_WIDTH, 26);
  assert.equal(MAP_HEIGHT, 9);
  assert.equal(Object.keys(g.map).length, 234);
  assert.equal(g.live(0).length, 10);
  assert.equal(g.live(1).length, 7);
  assert.deepEqual(g.live(0).map(u => u.type), ['scout','infantry','assault','engineer','tank','artillery','truck','command','sniper','medic']);
  assert.deepEqual(g.live(1).map(u => u.type), ['infantry','tank','engineer','scout','artillery','command','assault']);
  for (const u of g.live()) {
    assert.equal(u.hp, U[u.type].hp);
    assert.equal(u.men, U[u.type].men);
    assert.equal(u.next, 0);
    assert.ok(u.side === 0 ? u.q < 13 : u.q > 13);
  }
});

test('all initial units have two empty hexes between friendly centers and six exits', () => {
  const g = new Game();
  for (const side of [0, 1]) {
    const us = g.live(side);
    for (let i = 0; i < us.length; i++) {
      for (let j = i + 1; j < us.length; j++) assert.ok(dist(us[i], us[j]) >= 3);
    }
  }
  for (const u of g.live()) {
    const exits = adjacent(u).filter(p => g.map[key(p)] && Number.isFinite(T[g.map[key(p)].terrain].move) && !g.live().some(v => key(v) === key(p)));
    assert.equal(exits.length, 6, `${u.id} needs open space for deployment / encirclement`);
    assert.ok(Object.keys(g.path(u).paths).length > 4);
  }
});

test('three independent routes cross the river without needing a new bridge', () => {
  const g = new Game();
  for (const [lo, hi, row] of [[0,2,2], [3,5,4], [6,8,7]]) {
    const start = {q:10,r:row}, goal = {q:16,r:row};
    const seen = new Set([key(start)]), queue = [start];
    while (queue.length) for (const p of adjacent(queue.shift())) {
      const tile = g.map[key(p)];
      if (tile && p.r >= lo && p.r <= hi && !['mountain','river'].includes(tile.terrain) && !seen.has(key(p))) {
        seen.add(key(p)); queue.push(p);
      }
    }
    assert.ok(seen.has(key(goal)), `route r=${row} is blocked`);
    assert.equal(g.map[`13,${row}`].bridge, true);
  }
  for (let q=0;q<26;q++) assert.equal(g.map[`${q},7`].terrain, 'road');
  assert.equal(g.map['8,1'].terrain, 'forest');
  assert.equal(g.map['11,4'].terrain, 'urban');
  assert.equal(g.map['12,5'].terrain, 'plain');
});

test('rear logistics and split deployment are reachable without moving another unit', () => {
  const g = new Game();
  const truck = g.live(0).find(u => u.type === 'truck');
  assert.ok(g.path(truck, g.bases[0]).path);
  const artillery = g.live(0).find(u => u.type === 'artillery');
  assert.ok(g.path(artillery, {q:2,r:1}).path);
  const infantry = g.live(0).find(u => u.type === 'infantry');
  g.act(infantry.id, 'split');
  const detached = g.units.at(-1);
  assert.equal(detached.men, 6);
  assert.ok(Object.keys(g.path(detached).paths).length > 6);
  assert.deepEqual(g.mines.map(m => [m.q,m.r,m.type,m.strength]), [[14,4,'at',3]]);
  assert.equal(g.mines[0].manager, g.live(1).find(u => u.type === 'engineer').id);
});
