// webui/view-vista.js + viewer.js — 👁 Vista. The modules need a page, so only
// their pure parts run here: the `vista=` link grammar, the adaptive floor's
// plan (step, extent, height), the sharp edges of «Stile» and which pieces get
// none — and, with the vendored three (no page needed for materials), the
// precedence of a style over the frozen finish and under 🎨 Aspetto.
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
const DEF = { bg: 'dark', floor: 'grid', under: true, axes: false, headlight: false, style: 'real', edges: false };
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
  const v = { ...DEF, bg: 'light', floor: 'shadow', under: false, axes: true, headlight: true };
  const s = c.formatVista(v, DEF);
  assert.equal(s, 'light,shadow,z0,axes,head');
  assert.deepEqual(plain(c.parseVista(s, DEF)), v);
  assert.equal(c.formatVista({ ...DEF, floor: 'none' }, DEF), 'none');
});
test('any order, any case; unknown tokens (a later version\'s) are skipped', () => {
  assert.deepEqual(plain(c.parseVista('HEAD, studio ,toon,,none', DEF)),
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

// ── F2: «Stile» ───────────────────────────────────────────────────────────
test('the style and the edges in the link: the style first, only what differs', () => {
  assert.equal(c.formatVista({ ...DEF, style: 'clean' }, DEF), 'clean');
  assert.equal(c.formatVista({ ...DEF, style: 'clay', bg: 'light', floor: 'none' }, DEF), 'clay,light,none');
  assert.equal(c.formatVista({ ...DEF, edges: true }, DEF), 'edges');
  assert.equal(c.formatVista({ ...DEF, style: 'real' }, DEF), '');
  for (const st of ['real', 'clean', 'clay', 'xray', 'wire'])
    assert.equal(c.parseVista(st, DEF).style, st);
  assert.deepEqual(plain(c.parseVista('XRAY,edges,light', DEF)), { ...DEF, style: 'xray', edges: true, bg: 'light' });
  assert.deepEqual(plain(c.parseVista('noedges,real', DEF)), DEF);
});
test('an F1 link reads exactly as before: the style stays the default', () => {
  assert.deepEqual(plain(c.parseVista('light,shadow,z0,axes,head', DEF)),
    { ...DEF, bg: 'light', floor: 'shadow', under: false, axes: true, headlight: true });
});

const E = {};
vm.createContext(E);
vm.runInContext(cut(VIEWER, 'export function* sharpEdgesJob', '// end of the sharp edges').replace(/export /g, '') +
  '\nthis.sharpEdgesJob = sharpEdgesJob; this.edgeVerdict = edgeVerdict; this.EDGE_MAX_TRIS = EDGE_MAX_TRIS;', E);
const runJob = j => { let r; while (!(r = j.next()).done); return r.value; };
// a box as a B-Rep tessellation ships it: every face its own 4 vertices
function box(skip = -1) {
  const pos = [], idx = [];
  const faces = [
    [[0, 0, 0], [0, 1, 0], [1, 1, 0], [1, 0, 0]], [[0, 0, 1], [1, 0, 1], [1, 1, 1], [0, 1, 1]],
    [[0, 0, 0], [1, 0, 0], [1, 0, 1], [0, 0, 1]], [[0, 1, 0], [0, 1, 1], [1, 1, 1], [1, 1, 0]],
    [[0, 0, 0], [0, 0, 1], [0, 1, 1], [0, 1, 0]], [[1, 0, 0], [1, 1, 0], [1, 1, 1], [1, 0, 1]],
  ];
  faces.forEach((f, i) => {
    if (i === skip) return;
    const b = pos.length / 3;
    for (const p of f) pos.push(...p.map(u => u * 10));
    idx.push(b, b + 1, b + 2, b, b + 2, b + 3);
  });
  return [new Float32Array(pos), new Uint32Array(idx)];
}
test('sharp edges: a box has its 12, the face diagonals are not edges', () => {
  const r = runJob(E.sharpEdgesJob(...box()));
  assert.equal(r.tris, 12);
  assert.equal(r.segs, 12);
  assert.equal(r.pos.length, 12 * 6);
  assert.equal(r.tri.length, 12);
  for (let i = 0; i < r.pos.length; i += 6) {      // every segment is 10 mm along one axis
    const d = [0, 1, 2].map(k => Math.abs(r.pos[i + k] - r.pos[i + 3 + k]));
    assert.deepEqual(d.sort((a, b) => a - b), [0, 0, 10]);
  }
  assert.equal(r.chain, 0); assert.equal(r.ends, 0); // 8 corners of 3: a network, no loose end
});
test('sharp edges: an open box keeps its rim (one face only = a border)', () => {
  const r = runJob(E.sharpEdgesJob(...box(1)));      // no +z face
  assert.equal(r.tris, 10);
  assert.equal(r.segs, 12);                          // 8 sides/bottom + the 4 of the open rim
});
test('sharp edges: a smooth fan below the angle has none; the job yields in slices', () => {
  // a shallow pyramid: four faces at ~11° from each other, plus nothing else
  const P = new Float32Array([0, 0, 1, -10, -10, 0, 10, -10, 0, 10, 10, 0, -10, 10, 0]);
  const I = new Uint32Array([0, 1, 2, 0, 2, 3, 0, 3, 4, 0, 4, 1]);
  const r = runJob(E.sharpEdgesJob(P, I));
  assert.equal(r.segs, 4);                           // only the open border
  const j = E.sharpEdgesJob(...box(), { slice: 2 });
  let steps = 0; while (!j.next().done) steps++;
  assert.ok(steps >= 5, String(steps));
});
test('which pieces get no edges: heavy before any work, noisy after', () => {
  assert.equal(E.edgeVerdict(E.EDGE_MAX_TRIS + 1, null), 'heavy');
  assert.equal(E.edgeVerdict(1000, null), null);
  // measured (sharpEdgesJob on the local gens and on fake scans)
  assert.equal(E.edgeVerdict(51380, { segs: 23811, chain: 0.933, ends: 0 }), null);      // a voronoi lattice
  assert.equal(E.edgeVerdict(25558, { segs: 6491, chain: 0.638, ends: 0.309 }), null);   // cables
  assert.equal(E.edgeVerdict(3248, { segs: 1744, chain: 0.852, ends: 0 }), null);        // a gear
  assert.equal(E.edgeVerdict(5808, { segs: 5808, chain: 0, ends: 0 }), null);            // 484 bars: corners
  assert.equal(E.edgeVerdict(17929, { segs: 1398, chain: 0.564, ends: 0.333 }), null);   // a Lego brick's lettering
  assert.equal(E.edgeVerdict(120000, { segs: 39272, chain: 0.442, ends: 0.371 }), 'noisy');
  assert.equal(E.edgeVerdict(120000, { segs: 1727, chain: 0.508, ends: 0.369 }), 'noisy');
  assert.equal(E.edgeVerdict(120000, { segs: 93419, chain: 0.248, ends: 0.032 }), 'noisy');  // the web
  assert.equal(E.edgeVerdict(12, { segs: 12, chain: 0, ends: 1 }), null);                // a cube is not a scan
  // the real scans on the gpunix (minizprime): long chains that zigzag
  assert.equal(E.edgeVerdict(97980, { segs: 70679, chain: 0.723, ends: 0.026, kinks: 0.794 }), 'noisy'); // telaio
  assert.equal(E.edgeVerdict(97995, { segs: 21263, chain: 0.787, ends: 0.116, kinks: 0.624 }), 'noisy'); // testa
  // the highest kinks among modelled/printed parts: they keep their edges
  assert.equal(E.edgeVerdict(38722, { segs: 1433, chain: 0.94, ends: 0.013, kinks: 0.265 }), null);     // imported STL
  assert.equal(E.edgeVerdict(36218, { segs: 20716, chain: 0.80, ends: 0.002, kinks: 0.09 }), null);     // a Tr16 thread
});
test('kinks: a zigzag chain turns, a polygon rim does not', () => {
  // a flat strip folded every other edge (a zigzag of creases) vs a 64-gon prism
  const zig = [], zi = [];
  for (let i = 0; i <= 40; i++) { const x = i, y = (i % 2) * 1; zig.push(x, y, 0, x, y, 4); }
  for (let i = 0; i < 40; i++) { const a = 2 * i; zi.push(a, a + 2, a + 1, a + 1, a + 2, a + 3); }
  const rz = runJob(E.sharpEdgesJob(new Float32Array(zig), new Uint32Array(zi)));
  const n = 64, pr = [], pi = [];
  for (let i = 0; i < n; i++) { const t = 2 * Math.PI * i / n; pr.push(10 * Math.cos(t), 10 * Math.sin(t), 0, 10 * Math.cos(t), 10 * Math.sin(t), 5); }
  for (let i = 0; i < n; i++) { const a = 2 * i, b = 2 * ((i + 1) % n); pi.push(a, b, a + 1, a + 1, b, b + 1); }
  const rp = runJob(E.sharpEdgesJob(new Float32Array(pr), new Uint32Array(pi)));
  assert.ok(rp.kinks < 0.05, 'rim ' + rp.kinks);
  assert.ok(rz.kinks > 0.4, 'zigzag ' + rz.kinks);
});

// precedence: run viewer.js's styleMaterial against the vendored three
const THREE_URL = require('node:url').pathToFileURL(path.join(__dirname, '../../webui/vendor/three-0.170.0/build/three.module.min.js')).href;
async function styler() {
  const THREE = await import(THREE_URL);
  const code = cut(VIEWER, 'const STYLE_PROPS', 'const EDGE_CACHE').replace(/export /g, '');
  return { THREE, ...new Function('THREE', 'GHOST_OPACITY', code + '\nreturn { styleMaterial, baseColorOf };')(THREE, 0.15) };
}
test('a style rewrites the frozen finish in place, and Realistico puts it back exactly', async () => {
  const { THREE, styleMaterial, baseColorOf } = await styler();
  const glass = new THREE.MeshPhysicalMaterial({ color: 0x3366ff, roughness: .08, transmission: 1, transparent: true });
  const glow = new THREE.MeshStandardMaterial({ color: 0xffaa00, emissive: 0xffaa00, emissiveIntensity: .9 });
  const before = [glass.toJSON(), glow.toJSON()].map(j => JSON.stringify({ ...j, uuid: 0 }));
  for (const st of ['clean', 'clay', 'xray', 'wire']) {
    styleMaterial(glass, st, st !== 'wire'); styleMaterial(glow, st, st !== 'wire');
    assert.equal(glass.transmission, 0, st);          // no glass and no glow outside Realistico
    assert.equal(glow.emissiveIntensity, 0, st);
  }
  styleMaterial(glass, 'clay', true);
  assert.notEqual(glass.color.getHex(), 0x3366ff);    // clay: one grey for all…
  assert.equal(baseColorOf(glass).getHex(), 0x3366ff); // …but the piece's own colour is still known
  assert.equal(glass.polygonOffset, true);            // the edges sit on top
  styleMaterial(glass, 'xray', true);
  assert.equal(glass.userData.ghost, true); assert.equal(glass.opacity, 0.15); assert.equal(glass.depthWrite, false);
  assert.equal(glass.color.getHex(), 0x3366ff);
  styleMaterial(glass, 'real', false); styleMaterial(glow, 'real', false);
  const after = [glass, glow].map(m => { const j = m.toJSON(); delete j.userData; return JSON.stringify({ ...j, uuid: 0 }); });
  assert.deepEqual(after, before.map(b => { const j = JSON.parse(b); delete j.userData; return JSON.stringify(j); }));
  assert.equal(glass.userData.ghost, false);
});
test('a 🎨 Aspetto material wins: no style ever touches it', async () => {
  const { THREE, styleMaterial } = await styler();
  const look = new THREE.MeshPhysicalMaterial({ color: 0x00ff00, transmission: 1 });
  look.userData.lookMat = true;
  for (const st of ['clean', 'clay', 'xray', 'wire']) styleMaterial(look, st, true);
  assert.equal(look.transmission, 1); assert.equal(look.color.getHex(), 0x00ff00);
  assert.equal(look.userData.styleBase, undefined);
});
test('a material never styled stays untouched by Realistico; a clone carries its base', async () => {
  const { THREE, styleMaterial, baseColorOf } = await styler();
  const m = new THREE.MeshStandardMaterial({ color: 0x123456 });
  styleMaterial(m, 'real', false);
  assert.equal(m.userData.styleBase, undefined);
  styleMaterial(m, 'clay', true);
  const k = m.clone();                                 // /view clones a fan-out's material per piece
  assert.equal(baseColorOf(k).getHex(), 0x123456);
  styleMaterial(k, 'real', false);
  assert.equal(k.color.getHex(), 0x123456); assert.equal(k.polygonOffset, false);
});
