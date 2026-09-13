import test from 'node:test';
import assert from 'node:assert/strict';
import {Game} from '../dist/engine.mjs';
import {direction} from '../dist/data.mjs';
import {projectMove} from '../dist/preview.mjs';

function arena(seed = 1) {
  const g = new Game(seed);
  g.units = []; g.mines = []; g.bases = [];
  for (const c of Object.values(g.map)) { c.terrain = 'plain'; delete c.side; delete c.bridge; }
  return g;
}
function intel(g, a, b, level = 3) {
  a.intel[b.id] = {id: b.id, q: b.q, r: b.r, level, current: true, time: g.time, type: b.type};
  a.progress[b.id] = 100;
}

// --- B. movement: terrain cost rules ---
test('qa-B entering an enemy-held trench costs double movement for infantry only', () => {
  const g = arena();
  g.map['2,0'].terrain = 'trench'; g.map['2,0'].side = 1;
  const inf = g.add('infantry', 0, 0, 0);
  assert.equal(g.path(inf, {q: 2, r: 0}).cost, 3); // 1 (plain) + 2 (enemy trench)
  g.map['2,0'].side = 0;
  assert.equal(g.path(inf, {q: 2, r: 0}).cost, 2); // 1 + 1 normal trench cost
  const tank = g.add('tank', 0, 0, 1);
  g.map['2,1'].terrain = 'trench'; g.map['2,1'].side = 1;
  assert.equal(g.path(tank, {q: 2, r: 1}).cost, 2); // vehicles unaffected by ownership
});

// --- E. detection / stealth ---
test('qa-E detection levels follow the 20/50/85 progress thresholds exactly', () => {
  const levels = [[19, 0], [20, 1], [49, 1], [50, 2], [84, 2], [85, 3]];
  for (const [progress, expectedLevel] of levels) {
    const g = arena();
    const o = g.add('infantry', 0, 0, 0);
    const t = g.add('infantry', 1, 3, 0);
    o.progress[t.id] = progress;
    g.detect(0);
    if (expectedLevel === 0) assert.equal(o.intel[t.id], undefined, `progress ${progress}`);
    else assert.equal(o.intel[t.id].level, expectedLevel, `progress ${progress}`);
  }
});

test('qa-E mountains block line of sight while forests do not', () => {
  const g = arena();
  const o = g.add('infantry', 0, 0, 0);
  const t = g.add('infantry', 1, 4, 0);
  g.map['2,0'].terrain = 'mountain';
  assert.equal(g.visible(o, t), false);
  g.map['2,0'].terrain = 'forest';
  assert.equal(g.visible(o, t), true);
});

test('qa-E fewer personnel meaningfully increases stealth for the same unit type and posture', () => {
  const g = arena();
  const big = g.add('infantry', 0, 0, 0); big.men = 30;
  const small = g.add('infantry', 0, 5, 0); small.men = 6;
  assert.ok(g.stealth(small) > g.stealth(big));
});

// --- F. suppression ---
test('qa-F sniper fire is more likely to hit a suppressed target', () => {
  const trial = (suppressed) => {
    const g = arena(); g.rand = () => 0.85;
    const shooter = g.add('sniper', 0, 0, 0);
    const target = g.add('infantry', 1, 3, 0);
    if (suppressed) target.suppressedUntil = g.time + 1;
    intel(g, shooter, target);
    g.act(shooter.id, 'fire', target);
    return shooter.lastHit;
  };
  assert.equal(trial(false), false);
  assert.equal(trial(true), true);
});

test('qa-F a target that just moved is harder to hit', () => {
  const trial = (moved) => {
    const g = arena(); g.rand = () => 0.7;
    const shooter = g.add('sniper', 0, 0, 0);
    const target = g.add('infantry', 1, 3, 0);
    if (moved) target.movedUntil = g.time + 1;
    intel(g, shooter, target);
    g.act(shooter.id, 'fire', target);
    return shooter.lastHit;
  };
  assert.equal(trial(false), true);
  assert.equal(trial(true), false);
});

test('qa-F a target on a full-strength friendly base is harder to hit than the same target off-base', () => {
  const trial = (hasBase) => {
    const g = arena(); g.rand = () => 0.7;
    const shooter = g.add('sniper', 0, 0, 0);
    const target = g.add('infantry', 1, 3, 0);
    intel(g, shooter, target);
    if (hasBase) g.bases.push({q: target.q, r: target.r, side: target.side, hp: 150, maxHp: 150});
    g.act(shooter.id, 'fire', target);
    return shooter.lastHit;
  };
  // dist 3, plain terrain, no base: acc = .9 - 3*.04 = .78 -> rand .7 hits
  // full-strength base: cover = (0 + 150/150*.2)*1 = .2 -> acc = .78 - .2 = .58 -> rand .7 misses
  assert.equal(trial(false), true);
  assert.equal(trial(true), false);
});

test('qa-F an assault trooper firing while still marching is more accurate than an equivalent infantry unit', () => {
  const trial = (type) => {
    const g = arena(); g.rand = () => 0.6;
    const shooter = g.add(type, 0, 0, 0);
    shooter.posture = 'march';
    const target = g.add('infantry', 1, 1, 0);
    intel(g, shooter, target);
    g.act(shooter.id, 'fire', target);
    return shooter.lastHit;
  };
  // dist 1, plain terrain (cover 0), neither side moved:
  // infantry (rifle .76): .76 - 1*.04 - .18(march) = .54 -> rand .6 misses
  // assault (smg .72, +.14 march bonus): .72 - 1*.04 - .18 + .14 = .64 -> rand .6 hits
  assert.equal(trial('infantry'), false);
  assert.equal(trial('assault'), true);
});

test('qa-F suppression can target hexes with no confirmed contact, unlike normal fire', () => {
  const g = arena();
  const shooterId = g.add('infantry', 0, 0, 0).id;
  const hidden = g.add('infantry', 1, 3, 0);
  assert.throws(() => g.act(shooterId, 'fire', hidden));
  // act() restores a snapshot on failure, which replaces every unit object's
  // identity; re-fetch by id rather than reusing the pre-throw reference.
  g.act(shooterId, 'suppress', hidden);
  const shooter = g.live().find(v => v.id === shooterId);
  assert.equal(shooter.pp.suppress, 2);
});

// --- G. communications ---
test('qa-G radio equipment tiers connect exactly to their stated range and no further', () => {
  // Each direction checked in isolation (only two units) since links() reports
  // whole-graph reachability, not direct edges: a third unit at the boundary
  // would relay the far one and mask the direct-range limit being tested.
  const directLink = (equip, distance) => {
    const g = arena();
    const a = g.add('infantry', 0, 0, 0); a.equipment = equip;
    const b = g.add('infantry', 0, distance, 0); b.equipment = equip;
    return g.links(0).some(e => e.includes(a.id) && e.includes(b.id));
  };
  assert.equal(directLink('small', 4), true);
  assert.equal(directLink('small', 5), false);
  assert.equal(directLink('radio', 7), true);
  assert.equal(directLink('radio', 8), false);
});

test('qa-G command vehicles relay communications up to range ten', () => {
  const relayRange = (range) => {
    const g = arena();
    const a = g.add('command', 0, 0, 0);
    const partner = g.add('command', 0, range, 0);
    return g.links(0).some(e => e.includes(a.id) && e.includes(partner.id));
  };
  assert.equal(relayRange(10), true);
  assert.equal(relayRange(11), false);
});

// --- H. split / merge ---
test('qa-H split at exact minimum splits evenly into two 6-person units', () => {
  const g = arena();
  const a = g.add('infantry', 0, 1, 1); a.men = 12; a.hp = 48;
  g.act(a.id, 'split');
  const b = g.units[1];
  assert.equal(a.men, 6); assert.equal(b.men, 6);
  assert.equal(a.hp, 24); assert.equal(b.hp, 24);
});

test('qa-H split below the twelve-person minimum is rejected', () => {
  const g = arena();
  const a = g.add('infantry', 0, 1, 1); a.men = 11;
  assert.throws(() => g.act(a.id, 'split'));
});

test('qa-H merge combines personnel and ammo with proper caps, and removes the absorbed unit', () => {
  const g = arena();
  const a = g.add('infantry', 0, 1, 1); a.men = 6; a.hp = 40; a.pp.fire = 4; a.pp.suppress = 3;
  const b = g.add('infantry', 0, 2, 1); b.men = 6; b.hp = 40; b.pp.fire = 4; b.pp.suppress = 3;
  g.act(a.id, 'merge', {target: b.id});
  assert.equal(a.men, 12);
  assert.equal(g.maxHP(a), 48);
  assert.equal(a.hp, 48);
  assert.equal(a.pp.fire, 6);
  assert.equal(a.pp.suppress, 4);
  assert.equal(b.alive, false);
});

test('qa-H merge is blocked when combined headcount would exceed thirty', () => {
  const g = arena();
  const a = g.add('infantry', 0, 1, 1);
  const b = g.add('infantry', 0, 2, 1);
  assert.throws(() => g.act(a.id, 'merge', {target: b.id}));
});

// --- I. vehicles / armor ---
test('qa-I directional armor produces front < side < rear effective damage against the same penetrating hit', () => {
  const hit = (offset) => {
    const g = arena(); g.rand = () => 0;
    const shooter = g.add('infantry', 0, 0, 0);
    const target = g.add('tank', 1, 2, 0);
    const dirToShooter = direction(target, shooter);
    target.facing = (dirToShooter + offset + 6) % 6;
    intel(g, shooter, target);
    const before = target.hp;
    g.act(shooter.id, 'at', target);
    return before - target.hp;
  };
  const front = hit(0), side = hit(2), rear = hit(3);
  assert.ok(front < side, `front ${front} should be < side ${side}`);
  assert.ok(side < rear, `side ${side} should be < rear ${rear}`);
});

test('qa-I penetrating anti-tank fire can immobilize armored vehicles', () => {
  const g = arena();
  const seq = [0.05, 0.5, 0.05]; let calls = 0;
  g.rand = () => seq[calls++ % seq.length];
  const shooter = g.add('hunter', 0, 0, 0);
  const target = g.add('tank', 1, 3, 0);
  target.facing = direction(target, shooter);
  intel(g, shooter, target);
  g.act(shooter.id, 'at', target);
  assert.equal(target.mobility, 2);
});

test('qa-I vehicle resistance shifts the mobility-damage threshold at the same boundary roll', () => {
  const mobilityAfterHit = (type) => {
    const g = arena();
    const seq = [0.05, 0.3, 0.05]; let calls = 0;
    g.rand = () => seq[calls++ % seq.length];
    const shooter = g.add('hunter', 0, 0, 0);
    const target = g.add(type, 1, 3, 0);
    target.facing = direction(target, shooter);
    intel(g, shooter, target);
    g.act(shooter.id, 'at', target);
    return target.mobility;
  };
  // 境界乱数 0.3 は resistance未設定(既定 .2) を上回るが、戦車の resistance .4 は下回る
  assert.equal(mobilityAfterHit('command'), 2);
  assert.equal(mobilityAfterHit('tank'), 0);
});

test('qa-I repeated small-arms fire against armor never causes mobility loss', () => {
  const g = arena(); g.rand = () => 0.05;
  const shooter = g.add('infantry', 0, 0, 0);
  const target = g.add('tank', 1, 2, 0);
  target.facing = direction(target, shooter);
  intel(g, shooter, target);
  for (let i = 0; i < 5; i++) { shooter.next = g.time; g.act(shooter.id, 'fire', target); }
  assert.equal(target.mobility, 0);
  assert.ok(target.hp < 120); // chip damage did occur
});

// --- J. mines / engineers ---
test('qa-J anti-personnel mine halts movement and damages infantry mid-route', () => {
  const g = arena();
  const u = g.add('scout', 0, 1, 4);
  g.mines = [{q: 3, r: 4, type: 'ap', strength: 3, side: 1}];
  g.rand = () => 0;
  const before = u.hp;
  g.act(u.id, 'move', {q: 6, r: 4});
  assert.equal(u.q, 3); assert.equal(u.r, 4);
  assert.equal(u.hp, before - 25);
  assert.equal(g.mines[0].strength, 2);
});

test('qa-J anti-tank mines ignore infantry entirely', () => {
  const g = arena();
  const u = g.add('infantry', 0, 1, 4);
  g.mines = [{q: 3, r: 4, type: 'at', strength: 3, side: 1}];
  g.rand = () => 0;
  const before = u.hp;
  g.act(u.id, 'move', {q: 3, r: 4});
  assert.equal(u.hp, before);
  assert.equal(g.mines[0].strength, 3);
});

test('qa-J anti-personnel mines only deplete (no damage) against heavy vehicles', () => {
  const g = arena();
  const u = g.add('tank', 0, 1, 4);
  g.mines = [{q: 3, r: 4, type: 'ap', strength: 3, side: 1}];
  g.rand = () => 0;
  const before = u.hp;
  g.act(u.id, 'move', {q: 3, r: 4});
  assert.equal(u.hp, before);
  assert.equal(g.mines[0].strength, 2);
});

test('qa-J anti-tank mines damage and immobilize heavy vehicles', () => {
  const g = arena();
  const u = g.add('tank', 0, 1, 4);
  g.mines = [{q: 3, r: 4, type: 'at', strength: 3, side: 1}];
  g.rand = () => 0;
  const before = u.hp;
  g.act(u.id, 'move', {q: 3, r: 4});
  assert.equal(u.hp, before - 18);
  assert.equal(u.mobility, 2);
  assert.equal(g.mines[0].strength, 2);
});

test('qa-J mine detonation is probabilistic and can fail', () => {
  const g = arena();
  const u = g.add('infantry', 0, 1, 4);
  g.mines = [{q: 3, r: 4, type: 'ap', strength: 3, side: 1}];
  g.rand = () => 0.9;
  const before = u.hp;
  g.act(u.id, 'move', {q: 3, r: 4});
  assert.equal(u.hp, before);
  assert.equal(g.mines[0].strength, 3);
  assert.equal(u.q, 3);
});

test('qa-J engineer clear reduces mine strength by exactly one per use', () => {
  const g = arena();
  const eng = g.add('engineer', 0, 1, 1);
  g.mines = [{q: 2, r: 1, strength: 3, type: 'at'}];
  g.act(eng.id, 'clear', {q: 2, r: 1});
  assert.equal(g.mines[0].strength, 2);
});

test('qa-J howitzer bombardment can degrade mine strength at the target point', () => {
  const g = arena();
  const art = g.add('artillery', 0, 1, 1); art.state = 'ready';
  g.mines = [{q: 4, r: 1, strength: 3, type: 'at'}];
  g.rand = () => 0;
  g.act(art.id, 'fire', {q: 4, r: 1});
  assert.equal(g.mines[0].strength, 2);
});

// --- K. supply / medical ---
test('qa-K medic heals adjacent safe infantry, capped at max HP', () => {
  const g = arena();
  const medic = g.add('medic', 0, 1, 1);
  const inf = g.add('infantry', 0, 2, 1); inf.hp = 50;
  g.act(medic.id, 'heal', {target: inf.id});
  assert.equal(inf.hp, 74);
});

test('qa-K medic cannot heal a unit past its maximum HP', () => {
  const g = arena();
  const medic = g.add('medic', 0, 1, 1);
  const inf = g.add('infantry', 0, 2, 1); inf.hp = 110;
  g.act(medic.id, 'heal', {target: inf.id});
  assert.equal(inf.hp, 120);
});

test('qa-K lethal damage near a living medic converts death into severe status at full HP', () => {
  const g = arena();
  const medic = g.add('medic', 0, 1, 1);
  const inf = g.add('infantry', 0, 2, 1);
  g.damage(inf, 9999);
  assert.equal(inf.alive, true);
  assert.equal(inf.severe, true);
  assert.equal(inf.hp, g.maxHP(inf));
  assert.equal(medic.emergency, true);
});

test('qa-K [needs spec review] a medic already flagged "emergency" cannot save a second casualty in the current implementation', () => {
  const g = arena();
  const medic = g.add('medic', 0, 1, 1); medic.emergency = true;
  const inf = g.add('infantry', 0, 2, 1);
  g.damage(inf, 9999);
  assert.equal(inf.alive, false);
});

test('qa-K severe status clears near a friendly base after enough quiet time, but persists away from any base', () => {
  const run = (nearBase) => {
    const g = arena();
    g.bases = [{q: 1, r: 1, side: 0, hp: 150, maxHp: 150, recruits: 0}];
    const inf = g.add('infantry', 0, nearBase ? 1 : 20, 1);
    inf.severe = true; inf.lastShot = -100; inf.next = 999;
    const dummy = g.add('infantry', 0, 10, 1); dummy.next = 41;
    g.advance();
    return inf.severe;
  };
  assert.equal(run(true), false);
  assert.equal(run(false), true);
});

test('qa-K units regenerate HP over time near a friendly base proportional to its condition', () => {
  const g = arena();
  g.bases = [{q: 1, r: 1, side: 0, hp: 150, maxHp: 150, recruits: 0}];
  const inf = g.add('infantry', 0, 1, 1); inf.hp = 60; inf.next = 999;
  const dummy = g.add('infantry', 0, 10, 1); dummy.next = 10;
  g.advance();
  assert.equal(inf.hp, 60 + 10 * .15 * 150 / 150);
});

// --- L. surrender ---
test('qa-L surrender is rejected outright against a healthy, mobile, armed enemy', () => {
  const g = arena();
  const a = g.add('infantry', 0, 1, 1);
  const e = g.add('tank', 1, 2, 1);
  intel(g, a, e);
  assert.throws(() => g.act(a.id, 'surrender', {target: e.id}));
});

test('qa-L surrender becomes available once the enemy is critically wounded', () => {
  const g = arena();
  const a = g.add('infantry', 0, 1, 1);
  const e = g.add('infantry', 1, 2, 1); e.hp = g.maxHP(e) * 0.25;
  intel(g, a, e);
  g.rand = () => 0;
  g.act(a.id, 'surrender', {target: e.id});
  assert.equal(e.alive, false);
});

test('qa-L surrender becomes available once the enemy is disarmed', () => {
  const g = arena();
  const a = g.add('infantry', 0, 1, 1);
  const e = g.add('infantry', 1, 2, 1); e.disarmed = true;
  intel(g, a, e);
  g.rand = () => 0;
  g.act(a.id, 'surrender', {target: e.id});
  assert.equal(e.alive, false);
});

test('qa-L surrender becomes available once the enemy is immobilized', () => {
  const g = arena();
  const a = g.add('infantry', 0, 1, 1);
  const e = g.add('infantry', 1, 2, 1);
  intel(g, a, e);
  assert.throws(() => g.act(a.id, 'surrender', {target: e.id}));
  g.units.find(u => u.id === e.id).mobility = 2;
  g.rand = () => 0;
  g.act(a.id, 'surrender', {target: e.id});
  assert.equal(g.units.find(u => u.id === e.id).alive, false);
});

test('qa-L a failed surrender attempt increases exposure without removing the enemy', () => {
  const g = arena();
  const a = g.add('infantry', 0, 1, 1);
  const e = g.add('infantry', 1, 2, 1); e.disarmed = true;
  intel(g, a, e);
  g.rand = () => 0.99;
  const before = a.exposure;
  g.act(a.id, 'surrender', {target: e.id});
  assert.equal(e.alive, true);
  assert.ok(a.exposure > before);
});

test('qa-L more supporting infantry increases surrender success probability', () => {
  const solo = () => {
    const g = arena();
    const a = g.add('infantry', 0, 1, 1);
    const e = g.add('infantry', 1, 2, 1); e.disarmed = true;
    intel(g, a, e); g.rand = () => 0.75;
    g.act(a.id, 'surrender', {target: e.id});
    return e.alive;
  };
  const supported = () => {
    const g = arena();
    const a = g.add('infantry', 0, 1, 1);
    g.add('infantry', 0, 2, 2); g.add('infantry', 0, 1, 2);
    const e = g.add('infantry', 1, 2, 1); e.disarmed = true;
    intel(g, a, e); g.rand = () => 0.75;
    g.act(a.id, 'surrender', {target: e.id});
    return e.alive;
  };
  assert.equal(solo(), true); // .70 success chance, .75 roll -> rejected
  assert.equal(supported(), false); // .70+(3-1)*.045=.79 -> succeeds
});

// --- M. movement preview vs. execution ---
test('qa-M move preview shows full arrival while an ambush reaction actually halts the unit mid-route', () => {
  const g = arena();
  const a = g.add('infantry', 0, 0, 0); // watcher; default facing 0 (east)
  const m = g.add('sniper', 1, 5, 0); // HP24, so a single rifle hit disables it
  intel(g, a, m, 3);
  g.act(a.id, 'ambush'); // a.ambushUntil = 60; m.next stays 0, still ready to move

  // Preview: projectMove never simulates ambush reactions, mines or collisions,
  // so it always reports arrival at the requested destination.
  const preview = projectMove(g, m.id, {q: 2, r: 0}, 3);
  assert.equal(preview.path.length, 3);
  const last = preview.path[preview.path.length - 1];
  assert.equal(last.q, 2); assert.equal(last.r, 0);
  const previewUnit = preview.copy.units.find(u => u.id === m.id);
  assert.equal(previewUnit.alive, true);
  assert.equal(previewUnit.q, 2); assert.equal(previewUnit.r, 0);
  assert.equal(previewUnit.hp, 24);

  // Execution: at (3,0) the mover enters a's rifle range (3) and front arc,
  // so the ambush fires mid-route and the actual outcome diverges from the preview.
  g.rand = () => 0;
  g.act(m.id, 'move', {q: 2, r: 0, facing: 3});
  assert.equal(m.alive, false);
  assert.equal(m.q, 3); assert.equal(m.r, 0);
  assert.equal(a.pp.fire, 5);
  assert.equal(a.ambushUntil, 0);
});

// --- N. disarm / snipe ---
test('qa-N disarm is rejected against a healthy enemy', () => {
  const g = arena();
  const a = g.add('infantry', 0, 1, 1);
  const e = g.add('infantry', 1, 2, 1);
  intel(g, a, e);
  assert.throws(() => g.act(a.id, 'disarm', {target: e.id}));
});

test('qa-N disarm succeeds against a critically wounded adjacent enemy on a low roll', () => {
  const g = arena();
  const a = g.add('infantry', 0, 1, 1);
  const e = g.add('infantry', 1, 2, 1); e.hp = g.maxHP(e) * 0.25;
  intel(g, a, e);
  g.rand = () => 0;
  g.act(a.id, 'disarm', {target: e.id});
  assert.equal(e.disarmed, true);
  assert.equal(e.pp.fire, 0);
  assert.equal(e.pp.at, 0);
  assert.equal(e.pp.suppress, 0);
});

test('qa-N a failed disarm attempt leaves the enemy armed', () => {
  const g = arena();
  const a = g.add('infantry', 0, 1, 1);
  const e = g.add('infantry', 1, 2, 1); e.hp = g.maxHP(e) * 0.25;
  intel(g, a, e);
  g.rand = () => 0.99;
  g.act(a.id, 'disarm', {target: e.id});
  assert.ok(!e.disarmed);
  assert.equal(e.pp.fire, 6);
  assert.equal(e.pp.at, 2);
  assert.equal(e.pp.suppress, 4);
});

test('qa-N snipe requires full identification of the target', () => {
  const g = arena();
  const a = g.add('sniper', 0, 1, 1);
  const e = g.add('infantry', 1, 2, 1);
  intel(g, a, e, 2);
  assert.throws(() => g.act(a.id, 'snipe', {target: e.id}));
});

test('qa-N a successful snipe strips the target\'s radio equipment for 45 TU', () => {
  const g = arena();
  const a = g.add('sniper', 0, 1, 1);
  const e = g.add('infantry', 1, 2, 1);
  intel(g, a, e, 3);
  g.rand = () => 0;
  g.act(a.id, 'snipe', {target: e.id});
  assert.equal(e.equipment, 'none');
  assert.equal(e.radioRestore, g.time + 45);
});

// --- O. hide / posture / dig / mine ---
test('qa-O hide zeroes out exposure', () => {
  const g = arena();
  const inf = g.add('infantry', 0, 1, 1);
  inf.exposure = 20; // keeps stealth above 0 so the hide precondition passes
  g.act(inf.id, 'hide');
  assert.equal(inf.exposure, 0);
});

test('qa-O posture changes an infantry unit\'s posture to the requested value', () => {
  const g = arena();
  const inf = g.add('infantry', 0, 1, 1);
  g.act(inf.id, 'posture', {posture: 'prone'});
  assert.equal(inf.posture, 'prone');
});

test('qa-O dig turns the digging infantry\'s plain hex into a trench owned by their side', () => {
  const g = arena();
  const inf = g.add('infantry', 1, 1, 1);
  g.act(inf.id, 'dig');
  assert.equal(g.map['1,1'].terrain, 'trench');
  assert.equal(g.map['1,1'].side, 1);
});

test('qa-O mine lays a minefield and rejects a second one on the same hex', () => {
  const g = arena();
  const eng = g.add('engineer', 0, 1, 1);
  g.act(eng.id, 'mine', {type: 'ap'});
  assert.equal(g.mines.length, 1);
  assert.equal(g.mines[0].q, 1); assert.equal(g.mines[0].r, 1);
  assert.equal(g.mines[0].type, 'ap');
  assert.equal(g.mines[0].side, 0);
  assert.throws(() => g.act(eng.id, 'mine', {type: 'ap'}));
});

// --- Q. reaction delay ---
test('qa-Q a hit from the side/rear on prone or firing infantry adds 8 extra TU to their next action, but a front hit does not', () => {
  const trial = (posture, offset) => {
    const g = arena(); g.rand = () => 0;
    const shooter = g.add('infantry', 0, 0, 0);
    const target = g.add('infantry', 1, 2, 0);
    target.posture = posture;
    const dirToShooter = direction(target, shooter);
    target.facing = (dirToShooter + offset + 6) % 6;
    intel(g, shooter, target);
    const before = target.next;
    g.act(shooter.id, 'fire', target);
    return target.next - before;
  };
  assert.equal(trial('prone', 3), 8);   // rear hit: +8 reaction delay
  assert.equal(trial('prone', 0), 0);   // front hit, same posture: no extra delay
  assert.equal(trial('firing', 2), 8);  // side hit: +8 reaction delay
  assert.equal(trial('firing', 0), 0);  // front hit, same posture: no extra delay
});

// --- P. bridge / equipment / recruit / refit / smoke ---
test('qa-P bridge converts an adjacent river into a road, and toggles back on a second use', () => {
  const g = arena();
  const eng = g.add('engineer', 0, 1, 1);
  g.map['2,1'].terrain = 'river';
  g.act(eng.id, 'bridge', {q: 2, r: 1});
  assert.equal(g.map['2,1'].terrain, 'road');
  assert.equal(g.map['2,1'].bridge, true);
  g.act(eng.id, 'bridge', {q: 2, r: 1});
  assert.equal(g.map['2,1'].terrain, 'river');
  assert.equal(g.map['2,1'].bridge, false);
});

test('qa-P equipment lets a unit adjacent to a base change its equipment', () => {
  const g = arena();
  g.bases = [{q: 1, r: 1, side: 0, hp: 150, maxHp: 150, recruits: 0}];
  const inf = g.add('infantry', 0, 2, 1); inf.equipment = 'lightAT';
  g.act(inf.id, 'equipment', {equipment: 'radio'});
  assert.equal(inf.equipment, 'radio');
});

test('qa-P recruit spends 2 command points and adds 6 recruits to the adjacent base', () => {
  const g = arena();
  g.bases = [{q: 1, r: 1, side: 0, hp: 150, maxHp: 150, recruits: 0}];
  const inf = g.add('infantry', 0, 2, 1);
  const cpBefore = g.cp[0];
  g.act(inf.id, 'recruit');
  assert.equal(g.cp[0], cpBefore - 2);
  assert.equal(g.bases[0].recruits, 6);
});

test('qa-P refit lets a truck adjacent to a base change its vehicle type', () => {
  const g = arena();
  g.bases = [{q: 1, r: 1, side: 0, hp: 150, maxHp: 150, recruits: 0}];
  const truck = g.add('truck', 0, 2, 1);
  g.act(truck.id, 'refit', {type: 'truckArmed'});
  assert.equal(truck.type, 'truckArmed');
});

test('qa-P smoke reduces exposure by 30 and consumes one smoke pp', () => {
  const g = arena();
  const inf = g.add('infantry', 0, 1, 1);
  inf.exposure = 50;
  g.act(inf.id, 'smoke');
  assert.equal(inf.exposure, 20);
  assert.equal(inf.pp.smoke, 0);
});
