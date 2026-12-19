// The emissive finish's two levels (viewer.js glowOf/makeMaterial), with the
// vendored three: the string grammar, and that `emissive` alone is unchanged.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const VIEWER = fs.readFileSync(path.join(__dirname, '../../webui/viewer.js'), 'utf8');
const cut = (a, b) => VIEWER.slice(VIEWER.indexOf(a), VIEWER.indexOf(b, VIEWER.indexOf(a)));
const URL3 = require('node:url').pathToFileURL(path.join(__dirname, '../../webui/vendor/three-0.170.0/build/three.module.min.js')).href;
async function load() {
  const THREE = await import(URL3);
  const code = 'let HQ = true;\n' + (cut('export const GLOW_LAYER', 'export const GHOST_OPACITY') +
    cut('const STYLE_PROPS', 'const EDGE_CACHE')).replace(/export /g, '');
  return { THREE, ...new Function('THREE', 'GHOST_OPACITY', code +
    '\nreturn { glowOf, glowFinish, makeMaterial, markGlow, styleMaterial, GLOW_LAYER };')(THREE, 0.15) };
}
test('the grammar: bare = 100/100, clamped, anything else is not emissive', async () => {
  const { glowOf, glowFinish } = await load();
  assert.deepEqual(glowOf('emissive'), { light: 100, halo: 100 });
  assert.deepEqual(glowOf('emissive-60-15'), { light: 60, halo: 15 });
  assert.deepEqual(glowOf('emissive-60'), { light: 60, halo: 100 });
  assert.deepEqual(glowOf('emissive-999-0'), { light: 100, halo: 0 });
  for (const f of [null, undefined, '', 'glass', 'emissivex', 'emissive-a']) assert.equal(glowOf(f), null);
  assert.equal(glowFinish(100, 100), 'emissive');
  assert.equal(glowFinish(60, 15), 'emissive-60-15');
});
test('bare emissive is the material it always was; levels move light and halo apart', async () => {
  const { THREE, makeMaterial, markGlow, styleMaterial, GLOW_LAYER } = await load();
  const on = m => { const o = new THREE.Mesh(new THREE.BufferGeometry(), m); markGlow(o); return o.layers.isEnabled(GLOW_LAYER); };
  assert.equal(makeMaterial(0xffcc00, 'emissive').emissiveIntensity, .9);
  const dark = makeMaterial(0xffcc00, 'emissive-0-40');
  assert.equal(dark.emissiveIntensity, 0); assert.equal(on(dark), true);      // halo with no light
  assert.equal(on(makeMaterial(0xffcc00, 'emissive-100-0')), false);          // light with no halo
  const m = makeMaterial(0xffcc00, 'emissive-100-15');
  styleMaterial(m, 'clay', true); assert.equal(on(m), false);                 // no glow outside Realistico
  styleMaterial(m, 'real', false); assert.equal(on(m), true); assert.ok(Math.abs(m.userData.halo - .15 ** 2.2) < 1e-9);
});
