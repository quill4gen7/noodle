// webui/view-vista.js + viewer.js — 👁 Vista. The modules need three and a page,
// so only their pure parts run here: the `vista=` link grammar and the adaptive
// floor's plan (step, extent, height).
const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

const read = f => fs.readFileSync(path.join(__dirname, '../../webui', f), 'utf8');
const cut = (src, a, b) => src.slice(src.indexOf(a), src.indexOf(b, src.indexOf(a)));
const VISTA = read('view-vista.js'), VIEWER = read('viewer.js');
const c = {};
vm.createContext(c);
vm.runInContext(
  cut(VISTA, 'const VISTA_TOKENS', '// end of the pure part').replace(/export /g, '') + '\n' +
  cut(VIEWER, 'function niceStep', '// tick label').replace(/export /g, '') + '\n' +
  'this.parseVista = parseVista; this.formatVista = formatVista; this.floorPlan = floorPlan; this.VISTA_VIEW = VISTA_VIEW;', c);
const DEF = { bg: 'dark', floor: 'grid', under: true, axes: false, headlight: false };
const plain = o => JSON.parse(JSON.stringify(o));

test('the page default is the one viewer.js declares', () => {
  assert.deepEqual(plain(c.VISTA_VIEW), DEF);
});
test('the default writes nothing, so a plain link stays plain', () => {
  assert.equal(c.formatVista(DEF, DEF), '');
  assert.deepEqual(plain(c.parseVista('', DEF)), DEF);
  assert.deepEqual(plain(c.parseVista(null, DEF)), DEF);
});
test('only what differs is written, and it reads back the same', () => {
  const v = { bg: 'light', floor: 'shadow', under: false, axes: true, headlight: true };
  const s = c.formatVista(v, DEF);
  assert.equal(s, 'light,shadow,z0,axes,head');
  assert.deepEqual(plain(c.parseVista(s, DEF)), v);
  assert.equal(c.formatVista({ ...DEF, floor: 'none' }, DEF), 'none');
});
test('any order, any case; unknown tokens (a later version\'s styles) are skipped', () => {
  assert.deepEqual(plain(c.parseVista('HEAD, studio ,clean,,none', DEF)),
    { ...DEF, bg: 'studio', floor: 'none', headlight: true });
  assert.deepEqual(plain(c.parseVista('under,noaxes,nohead,dark,grid', DEF)), DEF);
});
test('the floor grid: 1-2-5 step from the footprint, ~1.1x half extent, under the part', () => {
  const p = c.floorPlan({ min: [-60, -40, 5], max: [60, 40, 35] }, true);
  assert.equal(p.step, 20);                 // 120/8 = 15 → 20
  assert.equal(p.half, 140);                // ceil(132/20) = 7 steps
  assert.equal(p.cx, 0); assert.equal(p.cy, 0);
  assert.ok(p.z < 5 && p.z > 4.5, 'a hair below the lowest point');
  assert.equal(c.floorPlan({ min: [-60, -40, 5], max: [60, 40, 35] }, false).z, 0);
});
test('a tiny part gets a fine grid, a big one a coarse grid, never fewer than 4 steps', () => {
  assert.equal(c.floorPlan({ min: [0, 0, 0], max: [4, 4, 4] }).step, 0.5);
  assert.equal(c.floorPlan({ min: [0, 0, 0], max: [2000, 500, 100] }).step, 200);
  const flat = c.floorPlan({ min: [0, 0, 0], max: [0.001, 0.001, 0] });
  assert.ok(flat.half >= 4 * flat.step);
});
test('a tall thin part still gets a floor wider than a pencil', () => {
  const p = c.floorPlan({ min: [-2, -2, 0], max: [2, 2, 200] });
  assert.ok(p.half >= 100, String(p.half));
});
