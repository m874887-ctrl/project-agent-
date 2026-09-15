import test from 'node:test';
import assert from 'node:assert/strict';
import {Game} from '../dist/engine.mjs';
import {T, U, key, dist, adjacent} from '../dist/data.mjs';
import * as MEDIUM from '../dist/scenario_medium.mjs';
import {MAP_WIDTH, MAP_HEIGHT} from '../dist/scenario.mjs';

// Lightweight smoke tests only -- this is a scenario/deployment comparison,
// not an AI or balance test. No long simulations, no seed sweeps (see task
// notes: "AI vs AIテストは軽量にする").

test('experimental medium map is bigger and deeper than the small map, same roster', () => {
  assert.ok(MEDIUM.MAP_WIDTH > MAP_WIDTH);
  assert.ok(MEDIUM.MAP_HEIGHT > MAP_HEIGHT);
  const g = new Game(1, MEDIUM);
  assert.equal(Object.keys(g.map).length, MEDIUM.MAP_WIDTH * MEDIUM.MAP_HEIGHT);
  assert.deepEqual(g.live(0).map(u => u.type), ['scout','assault','infantry','tank','sniper','engineer','artillery','command','medic','truck']);
  assert.deepEqual(g.live(1).map(u => u.type), ['infantry','tank','engineer','scout','assault','artillery','command']);
});

test('default new Game() is completely unaffected by the scenario parameter existing', () => {
  const g = new Game();
  assert.equal(Object.keys(g.map).length, MAP_WIDTH * MAP_HEIGHT);
  assert.equal(g.mines.length, 1);
  assert.equal(g.mines[0].q, 14);
});

test('medium map deployment keeps every same-side pair at least 3hex apart (no starting pile-up)', () => {
  const g = new Game(1, MEDIUM);
  for (const side of [0, 1]) {
    const us = g.live(side);
    for (let i = 0; i < us.length; i++)
      for (let j = i + 1; j < us.length; j++)
        assert.ok(dist(us[i], us[j]) >= 3, `${us[i].id} and ${us[j].id} are too close`);
  }
});

test('medium map has a front / second-line / reserve depth structure, not everyone equidistant from the front', () => {
  const g = new Game(1, MEDIUM);
  const base0 = g.bases.find(b => b.side === 0), base1 = g.bases.find(b => b.side === 1);
  const westDistances = [...new Set(g.live(0).map(u => Math.round(dist(u, base0))))];
  const eastDistances = [...new Set(g.live(1).map(u => Math.round(dist(u, base1))))];
  // At least three distinct distance-from-own-base bands (front / second / reserve).
  assert.ok(westDistances.length >= 3, `west distances from base: ${westDistances}`);
  assert.ok(eastDistances.length >= 2, `east distances from base: ${eastDistances}`);
});

test('medium map leaves back space between reserve units and their own map edge', () => {
  const g = new Game(1, MEDIUM);
  const westReserve = g.live(0).filter(u => ['engineer','artillery','command','medic','truck'].includes(u.type));
  assert.ok(westReserve.every(u => u.q >= 2), 'west reserve units should not be flush against q=0');
  const eastReserve = g.live(1).filter(u => ['artillery','command'].includes(u.type));
  assert.ok(eastReserve.every(u => u.q <= MEDIUM.MAP_WIDTH - 3), 'east reserve units should not be flush against the east edge');
});

test('medium map has more than one river crossing, so no single bridge is a forced chokepoint', () => {
  const g = new Game(1, MEDIUM);
  const bridges = Object.values(g.map).filter(c => c.bridge);
  assert.ok(bridges.length >= 5, `expected several independent crossings, got ${bridges.length}`);
});

test('medium map: every unit has open adjacent space to deploy into (no immediate encirclement)', () => {
  const g = new Game(1, MEDIUM);
  for (const u of g.live()) {
    const exits = adjacent(u).filter(p => g.map[key(p)] && Number.isFinite(T[g.map[key(p)].terrain].move) && !g.live().some(v => key(v) === key(p)));
    assert.equal(exits.length, 6, `${u.id} has a blocked/impassable neighbor at spawn`);
  }
});

test('medium map: the two bases are connected by passable terrain (multi-move reachability, not a single move budget)', () => {
  const g = new Game(1, MEDIUM);
  const [base0, base1] = g.bases;
  const seen = new Set([key(base0)]), queue = [base0];
  while (queue.length) for (const p of adjacent(queue.shift())) {
    const tile = g.map[key(p)];
    if (tile && Number.isFinite(T[tile.terrain].move) && !seen.has(key(p))) { seen.add(key(p)); queue.push(p); }
  }
  assert.ok(seen.has(key(base1)), 'the two bases are not connected by any passable route');
});

test('medium map: a short seeded AI vs AI run advances without stalling or invalid state (smoke only, not a balance test)', () => {
  const g = new Game(7, MEDIUM);
  let steps = 0;
  while (steps < 300 && g.spectatorStep()) steps++;
  assert.ok(steps > 50, 'the medium map should not stall out almost immediately');
  assert.ok(g.live().every(u => u.next >= 0 && Number.isFinite(u.next)));
  assert.ok(g.live().every(u => u.hp > 0));
});


test('medium vanguards start 9–11 hex apart with role-ordered depth and rear space', () => {
  const g = new Game(1, MEDIUM);
  const fronts = [0, 1].map(side => g.live(side).filter(u => ['scout', 'assault'].includes(u.type)));
  const gap = Math.min(...fronts[0].flatMap(a => fronts[1].map(b => dist(a, b))));
  assert.ok(gap >= 9 && gap <= 11, `vanguard gap: ${gap}`);
  assert.ok(g.live().every(u => g.live(1 - u.side).every(v => !g.visible(u, v))), 'no initial enemy in detection range');
  for (const side of [0, 1]) {
    const depth = u => side === 0 ? u.q : MEDIUM.MAP_WIDTH - 1 - u.q;
    const second = g.live(side).filter(u => ['infantry', 'tank', 'sniper'].includes(u.type));
    const rear = g.live(side).filter(u => ['engineer', 'artillery', 'command', 'medic', 'truck'].includes(u.type));
    assert.ok(Math.min(...fronts[side].map(depth)) - Math.max(...second.map(depth)) >= 3);
    assert.ok(Math.min(...second.map(depth)) - Math.max(...rear.map(depth)) >= 3);
    assert.ok(rear.every(u => depth(u) >= 4), 'retain at least four columns of rear space');
  }
});

test('medium deployment is valid, non-overlapping and connected to both bases', () => {
  const g = new Game(1, MEDIUM);
  assert.equal(new Set(g.live().map(key)).size, g.live().length);
  const seen = new Set([key(g.bases[0])]), queue = [g.bases[0]];
  while (queue.length) for (const p of adjacent(queue.shift())) {
    const tile = g.map[key(p)];
    if (tile && Number.isFinite(T[tile.terrain].move) && !seen.has(key(p))) {
      seen.add(key(p)); queue.push(p);
    }
  }
  for (const p of [...g.live(), ...g.bases]) {
    assert.ok(g.map[key(p)] && Number.isFinite(T[g.map[key(p)].terrain].move));
    assert.ok(seen.has(key(p)), `${key(p)} disconnected from bases`);
  }
});
