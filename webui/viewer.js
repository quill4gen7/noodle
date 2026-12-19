// ════════════════════════════════════════════════════════════════════
// CadViewer — the shared Three.js viewport for BOTH webui pages
// (the /ui code view and the /nodes editor).
//
// It owns the common, page-agnostic parts: a Z-up CAD scene (grid = XY
// construction plane, origin marker, lights), an orbit camera, the navigation
// ViewHelper, the animate loop, framing/resize, and — crucially — the
// multi-mesh preview renderer that turns an execution `view.previews` dict into
// coloured meshes / polylines / point spheres. This is the "good" render path;
// previously it lived only in nodes.html, so /ui got a worse single-STL view.
//
// Page-specific behaviour stays OUT of here and hooks onto the exposed objects:
//   - the node editor attaches its TransformControls gizmo to viewer.scene/camera
//     and its click-to-select picking via viewer.pick();
//   - both pages supply colorOf/wireOf/onEmpty callbacks to renderPreviews.
// ════════════════════════════════════════════════════════════════════
import * as THREE from 'three';
import { STLLoader } from 'three/addons/loaders/STLLoader.js';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';
import { ViewHelper } from 'three/addons/helpers/ViewHelper.js';
import { RoomEnvironment } from 'three/addons/environments/RoomEnvironment.js';
import { EffectComposer } from 'three/addons/postprocessing/EffectComposer.js';
import { RenderPass } from 'three/addons/postprocessing/RenderPass.js';
import { UnrealBloomPass } from 'three/addons/postprocessing/UnrealBloomPass.js';

// distinct, legible-on-dark palette; terminals cycle through it by default
export const PALETTE = ['#2dd4a0', '#3b82f6', '#f59e0b', '#e94560', '#a855f7',
  '#fb923c', '#22d3ee', '#84cc16', '#ec4899', '#eab308', '#14b8a6', '#8b5cf6',
  '#f43f5e', '#38bdf8'];

export function nodeNum(id) { const m = /(\d+)/.exec(id || ''); return m ? parseInt(m[1]) : 0; }

// nearest "nice" 1/2/5×10ⁿ step — used to pick grid spacing that reads cleanly
function niceStep(x) {
  if (!(x > 0)) return 1;
  const base = Math.pow(10, Math.floor(Math.log10(x))), f = x / base;
  return (f < 1.5 ? 1 : f < 3 ? 2 : f < 7 ? 5 : 10) * base;
}
// ── 👁 Vista: how the part is LOOKED AT (PLAN_VIEW_VISTA) ──
//   bg        dark | light | studio
//   floor     grid (adaptive, faded) | shadow (contact shadow only) | none
//   under     the floor sits at the part's lowest point, not at Z=0
//   axes      the axes and the red origin dot
//   headlight the key light follows the camera (no dark side)
// VISTA_VIEW is /view's default; VISTA_THUMB what every snapshot() draws with.
// The editor calls setVista only once its user leaves the default look (F3);
// until then, and after clearVista(), it keeps its fixed grid at Z=0.
//   style     real | clean | clay | xray | wire          (F2, below: «Stile»)
//   edges     the sharp edges on Realistico too (the other styles decide alone)
export const VISTA_VIEW = Object.freeze({ bg: 'dark', floor: 'grid', under: true, axes: false, headlight: false, style: 'real', edges: false });
export const VISTA_THUMB = Object.freeze({ bg: 'dark', floor: 'none', under: true, axes: false, headlight: false, style: 'real', edges: false });
export const VISTA_BG = ['dark', 'light', 'studio'];
export const VISTA_FLOOR = ['grid', 'shadow', 'none'];
export const VISTA_STYLE = ['real', 'clean', 'clay', 'xray', 'wire'];
// camera presets: the direction FROM the target TO the camera (Z-up). Iso is
// front-RIGHT-top like cad_nodes/screenshot.py (a front-left iso mirrors text).
// Top/bottom lean a hair towards -Y so «up» on screen stays +Y and OrbitControls
// is not asked to look down its own pole.
export const VIEW_DIRS = {
  iso: [1, -1, 1], front: [0, -1, 0], back: [0, 1, 0], left: [-1, 0, 0], right: [1, 0, 0],
  top: [0, -1e-3, 1], bottom: [0, -1e-3, -1],
};
// The adaptive floor grid, pure: step 1-2-5 from the part's footprint,
// half-extent ~1.1× it (the floor spans ~2.2× the part, faded from 40%
// of the way out), rounded to the step, centre snapped to the step.
// `box` = {min:[x,y,z], max:[x,y,z]}. tests/ui/view-vista.test.cjs runs it.
export function floorPlan(box, under = true) {
  const sx = box.max[0] - box.min[0], sy = box.max[1] - box.min[1], sz = box.max[2] - box.min[2];
  const md = Math.max(sx, sy, sz * 0.5, 1e-3);
  const step = niceStep(md / 8);
  const half = Math.max(Math.ceil(md * 1.1 / step), 4) * step;
  const cx = Math.round((box.min[0] + box.max[0]) / 2 / step) * step;
  const cy = Math.round((box.min[1] + box.max[1]) / 2 / step) * step;
  const diag = Math.hypot(sx, sy, sz) || md;
  // a hair below the part, so the floor never z-fights its bottom face
  const z = under ? box.min[2] - diag * 2e-3 : 0;
  return { step, half, cx, cy, z, diag };
}
// tick label: round off float dust, no trailing zeros ("40", "2.5", "-10")
function fmtTick(v) { return Math.abs(v) < 1e-6 ? '0' : String(Math.round(v * 1000) / 1000); }

// ── pure data -> THREE object builders (no app/page state) ──
function geomFromData(m, normals = true) {
  const g = new THREE.BufferGeometry();
  const verts = m.vertices, tris = m.triangles;
  const pos = new Float32Array(verts.length * 3);
  for (let i = 0; i < verts.length; i++) { pos[3 * i] = verts[i][0]; pos[3 * i + 1] = verts[i][1]; pos[3 * i + 2] = verts[i][2]; }
  g.setAttribute('position', new THREE.BufferAttribute(pos, 3));
  const idx = new Uint32Array(tris.length * 3);
  for (let i = 0; i < tris.length; i++) { idx[3 * i] = tris[i][0]; idx[3 * i + 1] = tris[i][1]; idx[3 * i + 2] = tris[i][2]; }
  g.setIndex(new THREE.BufferAttribute(idx, 1));
  if (normals) g.computeVertexNormals();
  return g;
}
// A hue per index, walked by the golden angle so neighbours never collide. It is
// deterministic, not random: "random colours" that reshuffle on every re-render
// would make a part you are looking at change identity while you turn it.
// Finish decides what a preview is MADE of. `glass` is real transmission, not
// opacity: light refracts through it and the pieces behind stay in the right
// order, which flat alpha blending cannot do at any price. It costs a render
// target per frame — Settings can turn it off (HQ = false) and everything falls
// back to cheap alpha, but in a CAD viewport being able to trust what you see
// through a wall is worth more than the frames.
let HQ = true;
export function setQuality(on) { HQ = !!on; }
// The layer the glow pass renders alone. An emitter is on 0 AND here, so it
// still draws normally in the main pass; everything else stays on 0 only.
export const GLOW_LAYER = 1;
// The emissive finish carries its two levels IN the string, so they travel
// wherever a finish does (graph.json, the API, the merge, a /view link) with no
// field of their own: `emissive-<light>-<halo>`, percent, 0-100.
//   light = how much the piece itself shines; halo = how much spills around it.
// Bare `emissive` is 100/100, the look it always had. The halo is what veils the
// neighbours: `emissive-100-25` marks a piece and leaves them readable.
const EMISSIVE = /^emissive(?:-(\d{1,3})(?:-(\d{1,3}))?)?$/;
export const GLOW_PRESETS = [[100, 25, 'Evidenzia'], [100, 60, 'Medio'], [100, 100, 'Pieno']];
export function glowOf(finish) {          // → {light, halo} or null when not emissive
  const m = EMISSIVE.exec(finish || '');
  if (!m) return null;
  const pc = v => v === undefined ? 100 : Math.min(100, +v);
  return { light: pc(m[1]), halo: pc(m[2]) };
}
export function glowFinish(light, halo) {
  const pc = v => Math.max(0, Math.min(100, Math.round(v)));
  const l = pc(light), h = pc(halo);
  return l === 100 && h === 100 ? 'emissive' : `emissive-${l}-${h}`;
}
const GLOW_RADIUS = 0.8;                  // the blur of a full halo
const haloOf = m => !m || !m.emissive ? 0
  : m.userData.halo !== undefined ? m.userData.halo
  : m.emissiveIntensity > 0 && m.emissive.getHex() !== 0 ? 1 : 0;
export function markGlow(obj) {
  obj.traverse(o => {
    const m = o.material;
    if (!m) return;
    const emits = (Array.isArray(m) ? m : [m]).some(x => haloOf(x) > 0);
    if (emits) o.layers.enable(GLOW_LAYER);
    else o.layers.disable(GLOW_LAYER);
  });
}
export function makeMaterial(color, finish) {
  const base = { color, side: THREE.DoubleSide };
  if (finish === 'glass') {
    return HQ
      ? new THREE.MeshPhysicalMaterial({ ...base, roughness: .08, metalness: 0,
          transmission: 1, thickness: 6, ior: 1.45, transparent: true })
      : new THREE.MeshStandardMaterial({ ...base, roughness: .2, metalness: 0,
          transparent: true, opacity: .35, depthWrite: false });
  }
  const lv = glowOf(finish);
  if (lv) {
    // Below 1 on purpose. Pushed past it, ACES desaturates the highlight and the
    // body goes flat WHITE — you lose the colour of the thing that is glowing.
    // The halo is what says "source"; the core only has to stay saturated.
    const m = new THREE.MeshStandardMaterial({ ...base, emissive: color,
      emissiveIntensity: .9 * lv.light / 100, roughness: .5, metalness: 0 });
    m.userData.glow = lv;                 // what the 🎨 sliders start from
    // what the glow pass reads; a «Stile» zeroes it. The glow is added in LINEAR
    // light, where 15% still looks like 43%: the power makes the slider read true.
    m.userData.halo = (lv.halo / 100) ** 2.2;
    return m;
  }
  if (finish === 'metal')
    return new THREE.MeshStandardMaterial({ ...base, roughness: .22, metalness: 1 });
  if (finish === 'ghost') {
    // The CAD «X-ray»: a faint skin that writes no depth, so whatever is inside
    // stays drawn — another ghost included, which is what glass cannot do (three
    // refracts only the OPAQUE list; a glass inside glass comes out as a ring,
    // and on Android not at all). Plain alpha, no transmission target: it costs
    // nothing and looks the same on a phone. The draw order of alpha is not
    // exact, at 0.15 nobody can tell. Its sharp edges come from ghostEdges().
    const m = new THREE.MeshStandardMaterial({ ...base, roughness: .4, metalness: 0,
      transparent: true, opacity: GHOST_OPACITY, depthWrite: false });
    m.userData.ghost = true;
    return m;
  }
  return new THREE.MeshStandardMaterial({ ...base, roughness: .4, metalness: .12 });
}
export const GHOST_OPACITY = 0.15;
// The sharp edges (dihedral > 30°) of a ghost, drawn OPAQUE — the faces alone
// at 0.15 read as fog; the edges are what say «a box, a hole, a boss». A child
// of the mesh, so it follows every pose. `range` = one geometry group (a piece
// of a fanned-out buffer). It never takes a pick: a click goes to the faces.
export function ghostEdges(geo, color, range = null) {
  let src = geo;
  if (range && geo.index) {
    src = new THREE.BufferGeometry();
    src.setAttribute('position', geo.attributes.position);
    src.setIndex(new THREE.BufferAttribute(geo.index.array.slice(range.start, range.start + range.count), 1));
  }
  const eg = new THREE.EdgesGeometry(src, 30);
  const c = new THREE.Color(color && color.isColor ? color : (color === 'rainbow' || color == null ? 0xc5cdd8 : color));
  const lines = new THREE.LineSegments(eg, new THREE.LineBasicMaterial({ color: c.lerp(new THREE.Color(0xffffff), .25) }));
  lines.raycast = () => {};
  lines.userData.ghostEdges = true;
  return lines;
}
// Keep a mesh's edge child in step with its material(s): edges when every drawn
// material is a ghost, none otherwise. The editor path (one finish per node).
export function syncGhostEdges(mesh, color) {
  if (!mesh || !mesh.isMesh || mesh.isInstancedMesh) return;
  for (const ch of [...mesh.children]) if (ch.userData.ghostEdges) {
    ch.removeFromParent(); ch.geometry.dispose(); ch.material.dispose();
  }
  const mats = Array.isArray(mesh.material) ? mesh.material : [mesh.material];
  if (mats.length && mats.every(m => m && m.userData && m.userData.ghost))
    mesh.add(ghostEdges(mesh.geometry, color));
}

// ── sharp edges, pure (no three): typed arrays in, segments out ─────────────
// The «Pulito / Argilla / Raggi X» lines. three's EdgesGeometry does the same
// in one blocking call (~1 s on a 200k-triangle scan, PLAN_VIEW_VISTA §3); this
// is a GENERATOR so the viewer can run it in idle slices, and it welds each
// vertex once (EdgesGeometry hashes three strings per triangle). Same rules:
// positions welded at 1e-4, an edge is kept when its two faces turn by more
// than `deg`, or when it has only one face (an open border); degenerate
// triangles are skipped. Yields every `slice` triangles; returns
// { pos: Float32Array (2 points per segment), tri: Uint32Array (the triangle
// each segment came from — so the caller can split them by geometry group),
// tris, segs, chain, ends, kinks } — chain / ends = the share of the edges'
// vertices met by exactly two / one of them, kinks = the share of those met by
// two where the chain turns by more than 45° (edgeVerdict reads them).
export function* sharpEdgesJob(P, I, { deg = 30, slice = 20000 } = {}) {
  const nt = I ? I.length / 3 : P.length / 9;
  const vid = I ? (k => I[k]) : (k => k);
  const nv = P.length / 3;
  const weld = new Int32Array(nv), first = [];
  const seen = new Map();
  for (let v = 0; v < nv; v++) {
    const key = Math.round(P[3 * v] * 1e4) + ',' + Math.round(P[3 * v + 1] * 1e4) + ',' + Math.round(P[3 * v + 2] * 1e4);
    let w = seen.get(key);
    if (w === undefined) { w = first.length; first.push(v); seen.set(key, w); }
    weld[v] = w;
    if (v % (slice * 3) === slice * 3 - 1) yield;
  }
  seen.clear();
  const nw = first.length, cosT = Math.cos(deg * Math.PI / 180);
  const fn = new Float32Array(3 * nt);
  const deg8 = new Uint8Array(nw);              // edges met at each welded vertex (for edgeVerdict)
  const nb = new Int32Array(2 * nw);            // its first two neighbours along the edges (kinks)
  const open = new Map();                       // edge key → triangle + 1 (and which side)
  const out = [], otri = [];
  const emit = (a, b, t) => {
    const va = first[a], vb = first[b];
    out.push(P[3 * va], P[3 * va + 1], P[3 * va + 2], P[3 * vb], P[3 * vb + 1], P[3 * vb + 2]);
    otri.push(t);
    if (deg8[a] < 2) nb[2 * a + deg8[a]] = b;
    if (deg8[b] < 2) nb[2 * b + deg8[b]] = a;
    if (deg8[a] < 255) deg8[a]++;
    if (deg8[b] < 255) deg8[b]++;
  };
  for (let t = 0; t < nt; t++) {
    const ia = vid(3 * t), ib = vid(3 * t + 1), ic = vid(3 * t + 2);
    const a = weld[ia], b = weld[ib], c = weld[ic];
    if (t % slice === slice - 1) yield;
    if (a === b || b === c || c === a) continue;
    const ux = P[3 * ib] - P[3 * ia], uy = P[3 * ib + 1] - P[3 * ia + 1], uz = P[3 * ib + 2] - P[3 * ia + 2];
    const vx = P[3 * ic] - P[3 * ia], vy = P[3 * ic + 1] - P[3 * ia + 1], vz = P[3 * ic + 2] - P[3 * ia + 2];
    let nx = uy * vz - uz * vy, ny = uz * vx - ux * vz, nz = ux * vy - uy * vx;
    const l = Math.hypot(nx, ny, nz) || 1;
    fn[3 * t] = nx / l; fn[3 * t + 1] = ny / l; fn[3 * t + 2] = nz / l;
    for (const [p, q] of [[a, b], [b, c], [c, a]]) {
      const key = p < q ? p * nw + q : q * nw + p;
      const o = open.get(key);
      if (o === undefined) { open.set(key, t + 1); continue; }
      open.delete(key);
      const s = o - 1;
      if (fn[3 * s] * fn[3 * t] + fn[3 * s + 1] * fn[3 * t + 1] + fn[3 * s + 2] * fn[3 * t + 2] <= cosT) emit(p, q, t);
    }
  }
  for (const [key, o] of open) {                 // one face only: an open border
    const p = Math.floor(key / nw), q = key - p * nw;
    emit(p, q, o - 1);
  }
  let nn = 0, n1 = 0, n2 = 0, nk = 0;
  for (let w = 0; w < nw; w++) {
    if (!deg8[w]) continue;
    nn++;
    if (deg8[w] === 1) { n1++; continue; }
    if (deg8[w] !== 2) continue;
    n2++;
    const o = 3 * first[w], p = 3 * first[nb[2 * w]], q = 3 * first[nb[2 * w + 1]];
    const ax = P[p] - P[o], ay = P[p + 1] - P[o + 1], az = P[p + 2] - P[o + 2];
    const bx = P[q] - P[o], by = P[q + 1] - P[o + 1], bz = P[q + 2] - P[o + 2];
    const d = ax * bx + ay * by + az * bz, l = Math.hypot(ax, ay, az) * Math.hypot(bx, by, bz);
    if (l > 0 && d > -0.7071 * l) nk++;       // the chain turns by more than 45° here
  }
  return { pos: new Float32Array(out), tri: new Uint32Array(otri), tris: nt, segs: otri.length,
           chain: nn ? n2 / nn : 1, ends: nn ? n1 / nn : 0, kinks: n2 ? nk / n2 : 0 };
}
// Which pieces get NO edges, and why (pure, tests/ui/view-vista.test.cjs).
// 'heavy' is decided before any work: past EDGE_MAX_TRIS the job is not run.
// 'noisy' after it, on what it found. On a CAD part the sharp edges make a
// NETWORK: rims and folds are chains (vertices met by two edges), corners meet
// three, and an edge almost never just stops. On a scan they are scratches:
// few chains and many loose ends — or, when the noise is coarse, a web over
// the whole surface. Measured with sharpEdgesJob on every local gen and on fake
// scans (120k triangles, radial noise 0.1-3%):
//   CAD   chain ≥ 0.56 (gears, lattice, jar, cables, a Lego brick's lettering,
//         smooth math surfaces), or ends ≤ 0.18
//   scans chain 0.44-0.51 with ends 0.33-0.37; coarse noise: chain 0.25,
//         segs/tris 0.78 (the web)
// A field of boxes (perlin-noise: 484 bars) is chain 0, ends 0, segs/tris 1.0:
// all corners — a network, not noise, which is why the web test wants SOME
// chain. A small piece is never called noisy.
// Those two rules MISSED the first real scan (minizprime, 98k triangles, an
// STL arriving as a Face): its noise is so fine that almost every triangle edge
// is sharp, and the edges join into long chains (chain 0.72-0.79, ends
// 0.03-0.12) — on paper a thread. What gives it away is how a chain TURNS:
// `kinks` = the share of chain vertices where it turns by more than 45°. A CAD
// rim runs straight or bends gently; scan noise zigzags. Measured 2026-12-08
// with sharpEdgesJob on all 442 gens on the gpunix (332 distinct pieces over
// 5000 triangles): the two real scans 0.62 and 0.79, then imported printer
// STLs 0.19-0.27, every modelled part ≤ 0.17. So kinks > 0.4 is noisy whatever
// the chains say.
export const EDGE_MAX_TRIS = 150000;
export const EDGE_NOISY = { tris: 5000, segs: 300, chain: 0.55, ends: 0.2, ratio: 0.7, kinks: 0.4 };
export function edgeVerdict(tris, r) {
  if (tris > EDGE_MAX_TRIS) return 'heavy';
  if (!r || tris < EDGE_NOISY.tris || r.segs < EDGE_NOISY.segs) return null;
  if (r.kinks > EDGE_NOISY.kinks) return 'noisy';                        // a zigzag
  if (r.chain >= EDGE_NOISY.chain) return null;
  if (r.ends > EDGE_NOISY.ends) return 'noisy';                          // scratches
  if (r.chain > 0.1 && r.segs / tris > EDGE_NOISY.ratio) return 'noisy'; // a web
  return null;
}
// end of the sharp edges

// ── 👁 Vista «Stile»: one material, restyled IN PLACE ─────────────────────
// A style never builds a mesh and never swaps a material: it rewrites a few
// properties of the material the piece already wears and keeps what they were
// in userData.styleBase (plain arrays/numbers — Material.clone() copies
// userData through JSON, and /view clones a fan-out's material per piece).
// That is what makes the precedence come out right with no bookkeeping:
//   - 🎨 Aspetto (view-look.js) SWAPS a piece's material for its own, marked
//     userData.lookMat — a style never touches those, so a look wins;
//   - the finish frozen in the graph (glass, emissive, metal, ghost, the
//     wireframe flag) is the BASE material, so Realistico shows it and the other
//     styles override it — a «Pulito» drawing has no glass and no glow;
//   - hide/solo (material.visible), ✂ (clippingPlanes set at draw time) and the
//     timeline (object transforms) do not care which properties changed.
const STYLE_PROPS = ['roughness', 'metalness', 'transparent', 'opacity', 'depthWrite', 'wireframe',
  'envMapIntensity', 'emissiveIntensity', 'transmission', 'polygonOffset', 'polygonOffsetFactor', 'polygonOffsetUnits'];
const CLAY = new THREE.Color(0xcfc7b9);
const EDGE_INK = { real: 0x101318, clean: 0x101318, clay: 0x3a332b };
export function styleMaterial(m, style, edges) {
  if (!m || !m.isMaterial || (m.userData && m.userData.lookMat)) return;
  const ud = m.userData;
  if (!ud.styleBase) {
    if (style === 'real' && !edges) return;          // never touched: nothing to put back
    const b = { color: m.color ? m.color.toArray() : null, ghost: !!ud.ghost, halo: ud.halo };
    for (const k of STYLE_PROPS) if (m[k] !== undefined) b[k] = m[k];
    ud.styleBase = b;
  }
  const b = ud.styleBase, prog = [m.transparent, m.wireframe, m.transmission > 0].join();
  for (const k of STYLE_PROPS) if (b[k] !== undefined) m[k] = b[k];
  if (b.color && m.color) m.color.fromArray(b.color);
  ud.ghost = b.ghost;
  if (b.halo !== undefined) ud.halo = b.halo;
  // faces pushed back so the edges on them win the depth test: 1/1 lost every
  // edge of the 550 mm Lack table (near is 0.1 mm, depth is coarse out there)
  if (edges) { m.polygonOffset = true; m.polygonOffsetFactor = 2; m.polygonOffsetUnits = 4; }
  if (style !== 'real') {                            // every other style: no glass, no glow
    if (m.transmission !== undefined) m.transmission = 0;
    if (m.emissiveIntensity !== undefined) m.emissiveIntensity = 0;
    if (ud.halo !== undefined) ud.halo = 0;
    m.wireframe = false; m.transparent = false; m.opacity = 1; m.depthWrite = true; ud.ghost = false;
    if (m.metalness !== undefined) m.metalness = 0;
  }
  if (style === 'clean' || style === 'clay') {       // flat, matte, no IBL shine
    if (m.roughness !== undefined) m.roughness = style === 'clay' ? 0.95 : 0.85;
    if (m.envMapIntensity !== undefined) m.envMapIntensity = style === 'clay' ? 0.5 : 0.45;
    if (style === 'clay' && m.color) m.color.copy(CLAY);
  } else if (style === 'xray') {                     // makeMaterial('ghost'), in place
    if (m.roughness !== undefined) m.roughness = 0.4;
    m.transparent = true; m.opacity = GHOST_OPACITY; m.depthWrite = false; ud.ghost = true;
  } else if (style === 'wire') {
    m.wireframe = true;
  }
  if ([m.transparent, m.wireframe, m.transmission > 0].join() !== prog) m.needsUpdate = true;
}
// the colour a piece really has, under whatever style it is drawn in
export function baseColorOf(m) {
  const b = m && m.userData && m.userData.styleBase;
  return b && b.color ? new THREE.Color().fromArray(b.color) : (m && m.color ? m.color.clone() : null);
}
const EDGE_CACHE = new WeakMap();                    // source BufferGeometry → entry

export function rainbowHue(i) {
  const c = new THREE.Color();
  c.setHSL(((i * 137.508) % 360) / 360, 0.62, 0.56);
  return c;
}
// A B-Rep tessellation arrives with every face's vertices of its own, so plain
// vertex normals stay sharp at the edges. A mesh-lane body (manifold3d, trimesh)
// arrives WELDED: one vertex shared by the three faces of a cube corner, and
// averaging across it shades a cube like a pillow. Crease those at 30°, which
// leaves the facets of a curved surface smooth.
const CREASE = Math.PI / 6;
// Creased normals on the mesh's OWN index. three's toCreasedNormals was the
// first answer and showed every triangle anyway: it averages UNWEIGHTED face
// normals, so the long slivers manifold3d and trimesh are full of pull a vertex
// as hard as the big triangles beside them and the shading streaks along them.
// Here each face counts by its CORNER ANGLE at the vertex (Thürmer-Wüthrich),
// which depends on the surface and not on how it happened to be triangulated.
// It also stays indexed — toCreasedNormals unrolls to 3 vertices per triangle
// and hashes every position as a string — and splits a vertex only where a
// crease actually passes through it: typed arrays, a few ms per 100k triangles.
function creasedNormals(geo, crease) {
  const P = geo.attributes.position.array, I = geo.index.array;
  const nv = P.length / 3, nk = I.length, nt = nk / 3;
  const fn = new Float32Array(nk), wk = new Float32Array(nk);   // per face / per corner
  const ang = (ax, ay, az, bx, by, bz) => {
    const l = Math.hypot(ax, ay, az) * Math.hypot(bx, by, bz);
    return l > 0 ? Math.acos(Math.max(-1, Math.min(1, (ax * bx + ay * by + az * bz) / l))) : 0;
  };
  for (let t = 0; t < nt; t++) {
    const a = 3 * I[3 * t], b = 3 * I[3 * t + 1], c = 3 * I[3 * t + 2];
    const ux = P[b] - P[a], uy = P[b + 1] - P[a + 1], uz = P[b + 2] - P[a + 2];
    const vx = P[c] - P[a], vy = P[c + 1] - P[a + 1], vz = P[c + 2] - P[a + 2];
    let nx = uy * vz - uz * vy, ny = uz * vx - ux * vz, nz = ux * vy - uy * vx;
    const l = Math.hypot(nx, ny, nz);
    if (!(l > 0)) continue;                    // degenerate: no normal, no weight
    fn[3 * t] = nx / l; fn[3 * t + 1] = ny / l; fn[3 * t + 2] = nz / l;
    const wa = ang(ux, uy, uz, vx, vy, vz);
    const wb = ang(-ux, -uy, -uz, P[c] - P[b], P[c + 1] - P[b + 1], P[c + 2] - P[b + 2]);
    wk[3 * t] = wa; wk[3 * t + 1] = wb; wk[3 * t + 2] = Math.max(0, Math.PI - wa - wb);
  }
  // vertex -> its corners (CSR)
  const start = new Uint32Array(nv + 1);
  for (let k = 0; k < nk; k++) start[I[k] + 1]++;
  for (let v = 0; v < nv; v++) start[v + 1] += start[v];
  const fill = start.slice(0, nv), cor = new Uint32Array(nk);
  for (let k = 0; k < nk; k++) cor[fill[I[k]]++] = k;
  const cosC = Math.cos(crease);
  const outP = new Float32Array(3 * nk), outN = new Float32Array(3 * nk), outI = new Uint32Array(nk);
  let no = 0;
  const mine = [];                                // output vertices of the current v
  for (let v = 0; v < nv; v++) {
    mine.length = 0;
    for (let i = start[v]; i < start[v + 1]; i++) {
      const k = cor[i], f = 3 * ((k / 3) | 0);
      let sx = 0, sy = 0, sz = 0;
      for (let j = start[v]; j < start[v + 1]; j++) {
        const k2 = cor[j], g = 3 * ((k2 / 3) | 0);
        const d = fn[f] * fn[g] + fn[f + 1] * fn[g + 1] + fn[f + 2] * fn[g + 2];
        if (d >= cosC || (fn[f] === 0 && fn[f + 1] === 0 && fn[f + 2] === 0)) {
          sx += wk[k2] * fn[g]; sy += wk[k2] * fn[g + 1]; sz += wk[k2] * fn[g + 2];
        }
      }
      const l = Math.hypot(sx, sy, sz) || 1; sx /= l; sy /= l; sz /= l;
      let o = -1;                               // same normal as a sibling -> share it
      for (const m of mine)
        if (outN[3 * m] * sx + outN[3 * m + 1] * sy + outN[3 * m + 2] * sz > 0.99999) { o = m; break; }
      if (o < 0) {
        o = no++; mine.push(o);
        outP[3 * o] = P[3 * v]; outP[3 * o + 1] = P[3 * v + 1]; outP[3 * o + 2] = P[3 * v + 2];
        outN[3 * o] = sx; outN[3 * o + 1] = sy; outN[3 * o + 2] = sz;
      }
      outI[k] = o;
    }
  }
  const g = new THREE.BufferGeometry();
  g.setAttribute('position', new THREE.BufferAttribute(outP.slice(0, 3 * no), 3));
  g.setAttribute('normal', new THREE.BufferAttribute(outN.slice(0, 3 * no), 3));
  g.setIndex(new THREE.BufferAttribute(outI, 1));
  return g;
}
export function meshFromData(m, color, parts, finish, kind) {
  let geo = geomFromData(m, kind !== 'Mesh');
  if (kind === 'Mesh') { const c = creasedNormals(geo, CREASE); geo.dispose(); geo = c; }
  const std = c => makeMaterial(c, finish);
  // Rainbow over a fanned list: one geometry group per piece (`parts` counts
  // triangles, so the offsets are 3x that) and a material per group. Without it
  // the whole buffer keeps ONE material and one draw call, exactly as before.
  if (color === 'rainbow' && parts && parts.length > 1) {
    const mats = []; let start = 0;
    parts.forEach((n, i) => {
      geo.addGroup(start * 3, n * 3, i);
      mats.push(std(rainbowHue(i)));
      start += n;
    });
    const mesh = new THREE.Mesh(geo, mats);
    if (finish === 'ghost') syncGhostEdges(mesh, null);
    return mesh;
  }
  const mesh = new THREE.Mesh(geo, std(color === 'rainbow' ? rainbowHue(0) : color));
  if (finish === 'ghost') syncGhostEdges(mesh, color);
  return mesh;
}
function lineFromPolylines(polys, color) {
  if (color === 'rainbow') color = rainbowHue(0);
  const segs = [];
  for (const poly of polys)
    for (let i = 0; i + 1 < poly.length; i++) { segs.push(poly[i], poly[i + 1]); }
  const g = new THREE.BufferGeometry();
  const pos = new Float32Array(segs.length * 3);
  for (let i = 0; i < segs.length; i++) { pos[3 * i] = segs[i][0]; pos[3 * i + 1] = segs[i][1]; pos[3 * i + 2] = segs[i][2]; }
  g.setAttribute('position', new THREE.BufferAttribute(pos, 3));
  return new THREE.LineSegments(g, new THREE.LineBasicMaterial({ color, linewidth: 2 }));
}
function spheresFromData(pts, color, r) {
  if (color === 'rainbow') color = rainbowHue(0);
  const geo = new THREE.SphereGeometry(r, 12, 12);
  const mat = new THREE.MeshStandardMaterial({ color, roughness: .45, metalness: .1 });
  const im = new THREE.InstancedMesh(geo, mat, pts.length);
  const m = new THREE.Matrix4();
  for (let i = 0; i < pts.length; i++) { m.setPosition(pts[i][0], pts[i][1], pts[i][2]); im.setMatrixAt(i, m); }
  im.instanceMatrix.needsUpdate = true;
  im.userData.points = pts;           // keep coords for picking / edit mode
  return im;
}
function previewsExtent(previews, ids) {
  const box = new THREE.Box3(); let any = false;
  for (const id of ids) {
    const e = previews[id]; if (!e || !e.bbox) continue;
    box.expandByPoint(new THREE.Vector3(...e.bbox.min));
    box.expandByPoint(new THREE.Vector3(...e.bbox.max)); any = true;
  }
  if (!any) return 50;
  const s = new THREE.Vector3(); box.getSize(s);
  return Math.max(s.length(), 1);
}
function objFromPreview(p, color, opts, scale) {
  if (p.bodies) {                              // a collide Scene: one child per body,
    const grp = new THREE.Group();             // each independently posable at scrub time
    p.bodies.forEach((b, i) => {
      // Every body of a collide scene is already its own mesh with its own
      // material, so a colour per body is free — no extra draw calls at all.
      // A body that names its OWNER node (today: a Drop container) resolves its
      // own colour and finish from that node, instead of inheriting the Drop's:
      // that is what lets a glass jar pour steel bolts. Bodies without an owner
      // are the Drop's own output and keep the node-level look.
      const own = b.owner || null;
      let bcolor = color === 'rainbow' ? rainbowHue(i) : color;
      let bfinish = opts && opts.finish;
      if (own && opts) {
        // colorOf takes (id, order) — omitting `order` used to reach
        // `order.indexOf` on undefined and kill the whole render.
        // Only an EXPLICIT value on the owner overrides: every falling body now
        // names its own source node, and treating "unset" as an override would
        // silently stop the Drop's own finish from reaching the parts it pours —
        // which is what every existing graph relies on.
        if (opts.colorOf) { const c = opts.colorOf(own, opts.order); if (c) bcolor = c; }
        if (opts.finishOf) { const f = opts.finishOf(own); if (f) bfinish = f; }
      }
      const child = objFromPreview(b, bcolor,
                                   Object.assign({}, opts, {finish: bfinish}), scale);
      if (!child) return;
      child.userData.bodyIndex = i;
      child.userData.anim = b.anim || null;
      grp.add(child);
    });
    grp.userData.isScene = true;
    return grp;
  }
  if (p.mesh) {
    const obj = meshFromData(p.mesh, color, p.parts, opts && opts.finish, p.kind);
    if (opts && opts.wireframe) {
      for (const mt of (Array.isArray(obj.material) ? obj.material : [obj.material])) {
        mt.wireframe = true; mt.metalness = 0;
      }
    }
    return obj;
  }
  if (p.polylines) return lineFromPolylines(p.polylines, color);
  if (p.points) {
    const r = Math.min(Math.max(scale * 0.012, 0.4), scale * 0.05);
    return spheresFromData(p.points, color, r);
  }
  return null;
}

// ── Drop live replay ────────────────────────────────────────────────────────
// The engine ships the WHOLE fall with the preview (previews[id].anim: bounce
// segments + topple steps, world coordinates, and the t it was baked at), so
// the browser can play any t of the timeline as pure matrix math — the same
// physics, anticipated at 60fps while the slider drags; the exact re-bake
// lands when the drag settles.
export function dropMatrixAt(anim, t){
  const M = new THREE.Matrix4();
  const n = new THREE.Vector3(anim.n[0], anim.n[1], anim.n[2]);
  const tau = Math.min(Math.max(+t || 0, 0), 1) * anim.T;
  const h0 = anim.h0;
  if (tau < anim.Tb || !(anim.steps||[]).length){      // still in the air
    const f = anim.Tb > 0 ? tau / anim.Tb : 1;
    let h = 0;
    if (h0 <= 0) h = h0 * (1 - f);
    else {
      let tn = f * anim.tot_n;
      for (const [d, up] of anim.segs){
        if (tn <= d){ h = h0 * Math.max((up == null ? 1 - tn*tn : up*tn - tn*tn), 0); break; }
        tn -= d;
      }
    }
    return M.makeTranslation(n.x*(h-h0), n.y*(h-h0), n.z*(h-h0));
  }
  M.makeTranslation(-h0*n.x, -h0*n.y, -h0*n.z);        // landed…
  let left = tau - anim.Tb;
  for (const s of anim.steps){                         // …then the topples, in order
    let deg = s.deg, partial = false;
    if (left >= s.du - 1e-12){ left -= s.du; }
    else { const fr = Math.max(0, left / s.du); deg = s.deg * fr * fr; partial = true; }
    const ax = new THREE.Vector3(s.ax[0], s.ax[1], s.ax[2]).normalize();
    M.premultiply(new THREE.Matrix4().makeTranslation(-s.p[0], -s.p[1], -s.p[2]))
     .premultiply(new THREE.Matrix4().makeRotationAxis(ax, deg * Math.PI/180))
     .premultiply(new THREE.Matrix4().makeTranslation(s.p[0], s.p[1], s.p[2]));
    if (partial) break;
  }
  return M;
}

// A collide body ships a KEYFRAME plan instead (kind "keys"): pybullet ran the
// whole scene once, and here we interpolate (lerp + slerp) the pose at any t.
export function keyInterp(anim, tau){
  const T = anim.times; if (!T || !T.length) return null;
  const q = (i)=> new THREE.Quaternion(anim.quat[i][0], anim.quat[i][1], anim.quat[i][2], anim.quat[i][3]);
  if (tau <= T[0])            return { p: anim.pos[0], q: q(0) };
  if (tau >= T[T.length-1])   return { p: anim.pos[T.length-1], q: q(T.length-1) };
  let lo = 0, hi = T.length - 1;
  while (hi - lo > 1){ const mid = (lo+hi)>>1; if (T[mid] <= tau) lo = mid; else hi = mid; }
  const f = (tau - T[lo]) / ((T[hi] - T[lo]) || 1);
  const p = [0,1,2].map(i => anim.pos[lo][i]*(1-f) + anim.pos[hi][i]*f);
  return { p, q: q(lo).slerp(q(hi), f) };
}

// Move one Scene body (baked at anim.t) to tNew. Its world vertices sit at pose
// (pB,qB); target is (pT,qT). The rigid delta is Δq = qT·qB⁻¹, and the child's
// offset = pT − Δq·pB, so vertex y → Δq·(y−pB) + pT.
export function sceneBodyPose(anim, tNew, child){
  const T = anim.T || 1;
  const at = keyInterp(anim, Math.min(Math.max(tNew,0),1) * T);
  const bk = keyInterp(anim, Math.min(Math.max(anim.t,0),1) * T);
  if (!at || !bk) return;
  const dq = at.q.clone().multiply(bk.q.clone().invert());
  const pB = new THREE.Vector3(bk.p[0], bk.p[1], bk.p[2]);
  const pT = new THREE.Vector3(at.p[0], at.p[1], at.p[2]);
  child.quaternion.copy(dq);
  child.position.copy(pT).sub(pB.clone().applyQuaternion(dq));
}

// Seat one drawn preview object at timeline position tNew (0..1), relative to
// the t its mesh was baked at. `anim` is the node-level plan (previews[id].anim);
// a collide Scene group carries one plan per body on child.userData.anim, and a
// single part falling into a container is a plain mesh with a "keys" plan.
// Returns false when there is nothing to replay. Shared by the editor's live
// scrub and the /view page's timeline, so the two cannot drift.
export function poseAnim(obj, anim, tNew) {
  if (!obj) return false;
  if (obj.userData && obj.userData.isScene) {
    let any = false;
    for (const child of obj.children) {
      const a = child.userData && child.userData.anim;
      if (a && a.kind === 'keys') { sceneBodyPose(a, tNew, child); any = true; }
    }
    return any;
  }
  if (!anim) return false;
  if (anim.kind === 'keys') { sceneBodyPose(anim, tNew, obj); return true; }
  const rel = dropMatrixAt(anim, tNew).multiply(dropMatrixAt(anim, anim.t).invert());
  rel.decompose(obj.position, obj.quaternion, obj.scale);
  return true;
}

function disposeObject(obj) {
  obj.removeFromParent();
  obj.traverse(o=>{
    if (o.geometry) o.geometry.dispose();
    for (const m of (Array.isArray(o.material) ? o.material : [o.material])) if (m){
      if (m.map) m.map.dispose(); m.dispose();
    }
  });
}

// Appearance is independent of tessellation. Keep vertex/index buffers intact.
function restylePreview(obj, p, color, opts) {
  if (p.bodies){
    for (const child of obj.children){
      const i = child.userData.bodyIndex, b = p.bodies[i];
      let c = color === 'rainbow' ? rainbowHue(i) : color, finish = opts.finish;
      if (b.owner){
        c = (opts.colorOf && opts.colorOf(b.owner, opts.order)) || c;
        finish = (opts.finishOf && opts.finishOf(b.owner)) || finish;
      }
      restylePreview(child, b, c, {...opts, finish});
    }
    return;
  }
  const look = JSON.stringify([color.isColor ? color.getHex() : color, opts.finish, opts.wireframe, HQ]);
  if (obj.userData.look === look) return;
  obj.userData.look = look;
  if (p.mesh){
    for (const m of (Array.isArray(obj.material) ? obj.material : [obj.material])) m.dispose();
    obj.geometry.clearGroups();
    if (color === 'rainbow' && p.parts && p.parts.length > 1){
      let start = 0;
      obj.material = p.parts.map((n,i)=>{
        obj.geometry.addGroup(start * 3, n * 3, i); start += n;
        return makeMaterial(rainbowHue(i), opts.finish);
      });
    } else obj.material = makeMaterial(color === 'rainbow' ? rainbowHue(0) : color, opts.finish);
    for (const m of (Array.isArray(obj.material) ? obj.material : [obj.material])){
      m.wireframe = !!opts.wireframe;
      if (m.wireframe) m.metalness = 0;
    }
    syncGhostEdges(obj, color);
  } else if (obj.material && obj.material.color){
    obj.material.color.set(color === 'rainbow' ? rainbowHue(0) : color);
  }
}

export class CadViewer {
  constructor(canvas, { background = 0x0b0e14 } = {}) {
    this.canvas = canvas;
    this.currentMesh = null;
    this._framed = false;
    this._previewCache = new Map();
    this._loadGeneration = 0;
    this._raf = 0; this._dirty = true; this._disposed = false;
    const c = canvas.parentElement;

    const scene = new THREE.Scene();
    scene.background = new THREE.Color(background);
    // Z-up (build123d/CAD convention): the grid IS the XY construction plane,
    // fixed at the world origin — it never follows the geometry.
    const grid = new THREE.GridHelper(200, 40, 0x2a3346, 0x161b25);
    grid.rotation.x = Math.PI / 2; scene.add(grid);
    // origin marker so (0,0,0) is always visible even when shapes move off it
    const origin = new THREE.Mesh(new THREE.SphereGeometry(0.8, 16, 16),
      new THREE.MeshBasicMaterial({ color: 0xe94560 }));
    origin.raycast = () => {};
    scene.add(origin);
    this._origin = origin;               // goes with the axes (Vista: «Assi e origine»)
    const previewGroup = new THREE.Group(); scene.add(previewGroup);
    const ax = new THREE.AxesHelper(20); ax.material.transparent = true; ax.material.opacity = .6; scene.add(ax);
    this.axes = ax;                      // scene furniture: hidden in thumbnails
    scene.add(new THREE.AmbientLight(0x404060, 1.1));
    const key = new THREE.DirectionalLight(0xffffff, 2); key.position.set(40, 60, 80); scene.add(key);
    scene.add(key.target);               // the headlight aims it at the orbit target
    const fill = new THREE.DirectionalLight(0x8888cc, .8); fill.position.set(-40, -20, 40); scene.add(fill);
    this._key = key;
    this._background0 = new THREE.Color(background);
    // 👁 Vista (setVista): null = the editor's look, untouched — the fixed grid
    // at Z=0, axes, origin. A page that calls setVista() takes over the floor.
    this._vista = null;
    this.floorBoxOf = null;              // page hook: () => Box3 the floor stands under

    this._fov = 40;
    const camera = new THREE.PerspectiveCamera(this._fov, c.clientWidth / c.clientHeight, .1, 5000);
    camera.up.set(0, 0, 1);                 // Z is up
    camera.position.set(60, -60, 45);

    // stencil: the ✂ section caps count faces in it (webui/section.js); three
    // r163+ no longer asks for one by default
    const renderer = new THREE.WebGLRenderer({ canvas, antialias: true, stencil: true });
  // Filmic tone mapping + an image-based environment. This is the whole
  // difference between "shaded triangles" and "a render": specular highlights
  // that wrap, and a sky/floor gradient reflected in every curved face.
  renderer.toneMapping = THREE.ACESFilmicToneMapping;
  renderer.toneMappingExposure = 1.05;
  {
    const pmrem = new THREE.PMREMGenerator(renderer);
    scene.environment = pmrem.fromScene(new RoomEnvironment(), 0.04).texture;
    pmrem.dispose();                       // the cubemap is kept, the generator is not
  }
    renderer.setSize(c.clientWidth, c.clientHeight);
    renderer.setPixelRatio(Math.min(devicePixelRatio, 2));
    renderer.autoClear = false;             // ViewHelper overlays after the main render
    // ── SELECTIVE bloom ───────────────────────────────────────────────────
    // Blooming the finished image cannot work here, and the reason is worth
    // writing down: `transmission` is not alpha blending — three renders the
    // scene into a separate target and samples it refracted through the glass,
    // so an emitter seen THROUGH a wall arrives already attenuated, lands under
    // the luminance threshold, and the bloom pass never sees it. The glow
    // stopped at the glass.
    // So the emitters get their own layer, are rendered ALONE on black, blurred,
    // and composited ADDITIVELY over the finished frame. Nothing thresholds them
    // (the buffer is black except for them, so threshold 0 and a wide radius give
    // the soft spread the old pass could not), and being additive on top they
    // spill across the glass — which is exactly what the eye reads as light
    // coming through. It is a 2D lie: no refraction of the glow, no caustics.
    // Those need rays. At screen size, in a CAD viewport, you cannot tell.
    this._glowScene = null;                 // built lazily, below
    this._glowComposer = new EffectComposer(renderer);
    this._glowComposer.renderToScreen = false;
    this._glowPass = new RenderPass(scene, camera);
    this._glowComposer.addPass(this._glowPass);
    // HALF resolution on purpose: bloom is a blur, and a blur does not need the
    // pixels. Full-res cost the bowl scene ~1fps against ~29 — the mip chain is
    // rebuilt per frame and a transmission material already re-renders the scene
    // once. Half res is visually identical here and ~4x cheaper.
    this._bloom = new UnrealBloomPass(
      new THREE.Vector2((c.clientWidth || 2) / 2, (c.clientHeight || 2) / 2),
      1.6, GLOW_RADIUS, 0.0);                       // strength, radius, threshold
    this._glowComposer.addPass(this._bloom);
    this._glowComposer.setSize((c.clientWidth || 2) / 2, (c.clientHeight || 2) / 2);
    this._bloomOn = false;

    // the full-screen quad that adds the blurred emitters back over the frame.
    // toneMapped:false — the frame underneath is already tone mapped; mapping the
    // glow a second time would grey it down to nothing.
    this._glowQuadCam = new THREE.OrthographicCamera(-1, 1, 1, -1, 0, 1);
    this._glowQuadScene = new THREE.Scene();
    // Scaled down (`color`) because the target holds LINEAR, un-tone-mapped values —
    // three only tone maps when it renders to the canvas — and because the pass
    // hands back emitters+blur, so the core would otherwise be added twice.
    this._glowQuadMat = new THREE.MeshBasicMaterial({
      color: 0x595959,
      map: this._glowComposer.renderTarget2.texture,
      blending: THREE.AdditiveBlending, transparent: true,
      depthTest: false, depthWrite: false, toneMapped: false });
    this._glowQuadScene.add(new THREE.Mesh(new THREE.PlaneGeometry(2, 2), this._glowQuadMat));

    const controls = new OrbitControls(camera, canvas);
    controls.enableDamping = true; controls.dampingFactor = .08;

    const viewHelper = new ViewHelper(camera, canvas);
    const clock = new THREE.Clock();

    Object.assign(this, { scene, camera, renderer, controls, previewGroup, grid, viewHelper, _clock: clock });
    this._persp = camera;                   // the two projection cameras; `camera` = active
    this._ortho = null;
    this._projection = 'persp';
    this.onProjectionChange = null;         // pages re-bind their gizmo camera here
    this.inspectGrid = null;                // ruled measurement grid (inspect mode)
    this._pendingInspect = false;           // arm inspect once a nav-gizmo snap lands
    this._wasAnimating = false;
    this._stl = new STLLoader();
    this._ray = new THREE.Raycaster();
    this._mouse = new THREE.Vector2();

    // A user-driven orbit exits the inspect grid (but keeps the projection).
    // (and stops a viewFrom() flight: the hand wins)
    controls.addEventListener('start', () => { this._pendingInspect = false; this._hideInspectGrid(); this._camAnim = null; });

    canvas.addEventListener('dblclick', () => this.frame());
    this._loop();
  }

  _loop() {
    this._tick = () => {
      this._raf = 0;
      if (this._disposed || document.hidden) return;
      const dt = Math.min(this._clock.getDelta(), 0.05);
      const anim = this.viewHelper.animating;
      if (anim) this.viewHelper.update(dt);
      if (this._wasAnimating && !anim && this._pendingInspect) {
        this._pendingInspect = false;
        this._enterInspectFromView();
      }
      this._wasAnimating = anim;
      const flying = this._camAnim ? this._stepCamAnim() : false;   // viewFrom()
      const moving = this.controls.update() || flying;
      // the flag is cleared BEFORE drawing: a page hook that runs inside the
      // frame (scene.onBeforeRender — the plates easing aside, view-plates.js)
      // and asks for the next one must get it. Cleared after, its request was
      // eaten and the animation froze half way.
      const dirty = this._dirty;
      this._dirty = false;
      if (dirty || anim || moving) this._renderFrame(true);
      if (anim || moving) this.invalidate();
    };
    this._onChange = () => { this._fitDepth(); this.invalidate(); };
    this.controls.addEventListener('change', this._onChange);
    this._onVisibility = () => {
      if (document.hidden){ cancelAnimationFrame(this._raf); this._raf = 0; }
      else this.invalidate();
    };
    document.addEventListener('visibilitychange', this._onVisibility);
    this.invalidate();
  }

  invalidate() {
    this._dirty = true;
    if (!this._disposed && !document.hidden && !this._raf)
      this._raf = requestAnimationFrame(this._tick);
  }

  // One frame, drawn exactly as the animate loop draws it. Extracted so that
  // snapshot() can render off-clock and read the buffer back without
  // duplicating the bloom sequence — a second copy of it would drift.
  _renderFrame(withHelper = true) {
    // Bloom is what makes an emissive surface look like a SOURCE rather than a
    // brightly painted one — the glow has to spill onto its surroundings. The
    // extra passes run only while something in the scene actually declares
    // itself emissive, and never when HQ is off.
    const glow = this._bloomOn && HQ && this._glowComposer;
    if (glow) {
      // pass 1 — the emitters ALONE, on black, blurred into the glow target.
      const mask = this.camera.layers.mask, bg = this.scene.background;
      this.camera.layers.set(GLOW_LAYER);
      this.scene.background = null;              // or the clear colour blooms too
      this._glowPass.camera = this.camera;       // the viewport swaps persp/ortho
      const put = this._dimEmitters();
      this._glowComposer.render();
      put();
      this.camera.layers.mask = mask;
      this.scene.background = bg;
    }
    if (this._vista && this._vista.headlight) this._aimHeadlight();
    if (this._edgeObjs && this._edgeObjs.size) this._syncEdges();   // «Stile»: edges follow their piece
    this.renderer.clear();
    this.renderer.render(this.scene, this.camera);
    // pass 2 — add the blur back over the finished frame, glass included.
    if (glow) this.renderer.render(this._glowQuadScene, this._glowQuadCam);
    if (withHelper) this.viewHelper.render(this.renderer);
  }

  // Each emitter enters the glow pass scaled by its own halo: the blend factor
  // multiplies the finished pixel, so no shader changes and 100% is exactly the
  // undimmed pass. The radius is one for the whole view (it is a screen blur) and
  // follows the strongest halo: a faint one stays close to its piece instead of
  // hazing the frame. Returns the function that puts the materials back.
  _dimEmitters() {
    const was = []; let top = 0;
    this.previewGroup.traverse(o => {
      if (!o.material || !o.layers.isEnabled(GLOW_LAYER)) return;
      for (const m of [].concat(o.material)) {
        const h = haloOf(m);
        if (o.visible && m.visible) top = Math.max(top, h);
        if (h >= 1) continue;
        was.push([m, m.blending, m.blendSrc, m.blendDst, m.blendAlpha]);
        m.blending = THREE.CustomBlending;
        m.blendSrc = THREE.ConstantAlphaFactor; m.blendDst = THREE.ZeroFactor; m.blendAlpha = h;
      }
    });
    this._bloom.radius = GLOW_RADIUS * top;
    return () => { for (const [m, b, s, d, a] of was) { m.blending = b; m.blendSrc = s; m.blendDst = d; m.blendAlpha = a; } };
  }

  // ── thumbnail: read the viewport back as a JPEG data URL ────────────────
  // The picture is the one already on screen, so it costs one extra render of a
  // scene that is drawn 60 times a second anyway — no re-execution, no second
  // browser (that is the agent's screenshot API, cad_nodes/screenshot.py, and
  // it drives a headless page of its own). Returns null when there is nothing
  // to show, so a caller never stores a black frame that reads as a bug.
  //
  // The read-back has to happen in the SAME task as the render: without
  // `preserveDrawingBuffer` the WebGL buffer is cleared once the browser
  // composites, and an await in between comes back blank.
  //
  // It draws with the DEFAULT look, not the one this user picked in 👁 Vista
  // (VISTA_THUMB: dark, no floor, no axes, no headlight): a generation's card
  // is write-once (§9c), so whoever opens a gen first in «Chiaro + Ombra» would
  // otherwise fix the picture /views shows for everybody, forever. The user's
  // vista is put back in the `finally` with the camera.
  snapshot({ maxSize = 480, quality = 0.85, frame = true } = {}) {
    if (!this.previewGroup.children.length && !this.currentMesh) return null;
    const cam = this.camera;
    const saved = {
      pos: cam.position.clone(), quat: cam.quaternion.clone(), zoom: cam.zoom,
      tgt: this.controls.target.clone(), grid: this.grid.visible,
      axes: this.axes.visible, origin: this._origin.visible,
      vista: this._vista ? { ...this._vista } : null,
      frustum: this.isOrtho
        ? { l: cam.left, r: cam.right, t: cam.top, b: cam.bottom } : null,
    };
    try {
      if (this._inset) cam.clearViewOffset();   // a phone sheet's inset is not the picture's
      if (frame) this.frame();       // whole part in shot, at the user's angle
      if (saved.vista) this._applyVista({ ...VISTA_THUMB });
      this.grid.visible = false;     // a 200px card wants the part, not the floor
      this.axes.visible = false;     // nor three stray lines crossing it
      this._origin.visible = false;
      this._renderFrame(false);      // and not the nav gizmo either
      const src = this.canvas;
      const s = Math.min(1, maxSize / Math.max(src.width, src.height, 1));
      const out = document.createElement('canvas');
      out.width = Math.max(1, Math.round(src.width * s));
      out.height = Math.max(1, Math.round(src.height * s));
      out.getContext('2d').drawImage(src, 0, 0, out.width, out.height);
      return out.toDataURL('image/jpeg', quality);
    } catch (e) {
      return null;                   // a thumbnail is never worth an exception
    } finally {
      cam.position.copy(saved.pos); cam.quaternion.copy(saved.quat);
      cam.zoom = saved.zoom;
      if (saved.frustum) {
        cam.left = saved.frustum.l; cam.right = saved.frustum.r;
        cam.top = saved.frustum.t; cam.bottom = saved.frustum.b;
      }
      cam.updateProjectionMatrix();
      if (this._inset) this._applyInset();
      this.controls.target.copy(saved.tgt); this.controls.update();
      if (saved.vista) this._applyVista(saved.vista);
      this.grid.visible = saved.grid;
      this.axes.visible = saved.axes;
      this._origin.visible = saved.origin;
      this.invalidate();
    }
  }

  resize() {
    this.invalidate();
    const c = this.canvas.parentElement;
    const aspect = c.clientWidth / c.clientHeight;
    this._persp.aspect = aspect;
    this._persp.updateProjectionMatrix();
    if (this._ortho) {                      // keep ortho frustum matched to the aspect
      const h = (this._ortho.top - this._ortho.bottom) / 2;
      this._ortho.left = -h * aspect; this._ortho.right = h * aspect;
      this._ortho.updateProjectionMatrix();
    }
    this.renderer.setSize(c.clientWidth, c.clientHeight);
    if (this._glowComposer) {
      this._glowComposer.setSize(c.clientWidth / 2, c.clientHeight / 2);
      // setSize rebuilds the targets, so the quad must be re-pointed at the new one
      this._glowQuadMat.map = this._glowComposer.renderTarget2.texture;
    }
    if (this._bloom) this._bloom.resolution.set(c.clientWidth / 2, c.clientHeight / 2);
    if (this._inset) this._applyInset();
  }

  setGrid(on) { this.grid.visible = on; this.invalidate(); }

  // ── 👁 Vista ────────────────────────────────────────────────────────────
  // setVista(partial) merges into the current vista (the first call starts
  // from VISTA_VIEW) and applies it; returns the whole state. From then on the
  // old fixed grid is off for good and the floor follows the part: refloor()
  // after anything that changes what is shown (renderPreviews does it itself).
  // Floor, shadow plane and axes are never raycast targets.
  getVista() { return this._vista ? { ...this._vista } : null; }
  setVista(v = {}) {
    const next = { ...(this._vista || VISTA_VIEW) };
    for (const k of Object.keys(VISTA_VIEW)) if (v[k] !== undefined) next[k] = v[k];
    if (!VISTA_BG.includes(next.bg)) next.bg = VISTA_VIEW.bg;
    if (!VISTA_FLOOR.includes(next.floor)) next.floor = VISTA_VIEW.floor;
    if (!VISTA_STYLE.includes(next.style)) next.style = VISTA_VIEW.style;
    for (const k of ['under', 'axes', 'headlight', 'edges']) next[k] = !!next[k];
    this._applyVista(next);
    return { ...next };
  }
  // clearVista(): back to the editor's own look, as if setVista had never been
  // called — the fixed grid at Z=0, axes, origin, dark background, the key light
  // where the constructor put it. The editor's «Griglia a Z=0» lands here, and so
  // does every /screenshot without `vista` (the shot page is warm and reused, so
  // a shot must not inherit the previous shot's vista). It first applies a
  // neutral vista so whatever a Vista turned on (floor, shadow map, headlight,
  // and any later per-vista state) is undone by the same code that set it.
  clearVista() {
    if (!this._vista) return;
    this._applyVista({ ...VISTA_VIEW, floor: 'none' });
    this._vista = null;
    this.grid.visible = true;
    this.axes.visible = this._origin.visible = true;
    this.scene.background = this._background0.clone();
    this.invalidate();
  }
  _applyVista(v) {
    this._vista = v;
    this.grid.visible = false;                       // the editor's grid: not in a Vista
    this.axes.visible = this._origin.visible = v.axes;
    this.scene.background = this._bgOf(v.bg);
    if (!v.headlight) {                              // back where the constructor put it
      this._key.position.set(40, 60, 80); this._key.target.position.set(0, 0, 0);
      this._key.target.updateMatrixWorld();
    }
    this.refloor();
    this._restyle();                                 // «Stile» (F2)
  }
  _bgOf(bg) {
    if (bg === 'light') return new THREE.Color(0xeef1f5);
    if (bg === 'studio') {
      if (!this._studioTex) {                        // a soft vertical gradient, made once
        const cv = document.createElement('canvas'); cv.width = 2; cv.height = 256;
        const g = cv.getContext('2d'), gr = g.createLinearGradient(0, 0, 0, 256);
        gr.addColorStop(0, '#4b5568'); gr.addColorStop(0.55, '#262c38'); gr.addColorStop(1, '#12161d');
        g.fillStyle = gr; g.fillRect(0, 0, 2, 256);
        this._studioTex = new THREE.CanvasTexture(cv);
        this._studioTex.colorSpace = THREE.SRGBColorSpace;
      }
      return this._studioTex;
    }
    return this._background0.clone();
  }
  // The box the floor stands under: the page's (floorBoxOf — /view passes the
  // visible pieces over the whole timeline, so the floor does not jitter while
  // they move) or, by default, every visible preview.
  _floorBox() {
    if (this.floorBoxOf) { const b = this.floorBoxOf(); if (b) return b; }
    const box = new THREE.Box3();
    this.previewGroup.updateMatrixWorld(true);
    this.previewGroup.traverseVisible(o => { if (o.geometry && o !== this.previewGroup) box.expandByObject(o, false); });
    if (this.currentMesh) box.expandByObject(this.currentMesh);
    return box;
  }
  refloor() {
    const v = this._vista;
    if (!v) return;
    const box = v.floor === 'none' ? null : this._floorBox();
    const empty = !box || box.isEmpty();
    const plan = empty ? null : floorPlan({ min: box.min.toArray(), max: box.max.toArray() }, v.under);
    this._setGridFloor(v.floor === 'grid' && plan ? plan : null, v.bg);
    this._setShadowFloor(v.floor === 'shadow' && plan ? plan : null, box, v.bg);
    this.invalidate();
  }
  _setGridFloor(plan, bg) {
    if (!plan) { if (this._floorGrid) this._floorGrid.visible = false; return; }
    const key = [plan.step, plan.half, plan.cx, plan.cy].join('|');
    if (!this._floorGrid || this._floorGrid.userData.key !== key) {
      if (this._floorGrid) { this.scene.remove(this._floorGrid); disposeObject(this._floorGrid); }
      this._floorU = this._floorU || { uC: { value: new THREE.Vector2() }, uR: { value: 1 } };
      const { step, half, cx, cy } = plan, n = Math.round(half / step);
      const minor = [], major = [];
      for (let i = -n; i <= n; i++) {
        const a = i * step, dst = i % 5 === 0 ? major : minor;
        dst.push(cx + a, cy - half, 0, cx + a, cy + half, 0, cx - half, cy + a, 0, cx + half, cy + a, 0);
      }
      const grp = new THREE.Group();
      const U = this._floorU;
      for (const [pts, which] of [[minor, 'minor'], [major, 'major']]) {
        if (!pts.length) continue;
        const g = new THREE.BufferGeometry();
        g.setAttribute('position', new THREE.Float32BufferAttribute(pts, 3));
        const m = new THREE.LineBasicMaterial({ transparent: true, depthWrite: false });
        // faded with the distance from the part: a floor is a reference, not a carpet
        m.onBeforeCompile = sh => {
          sh.uniforms.uC = U.uC; sh.uniforms.uR = U.uR;
          sh.vertexShader = sh.vertexShader.replace('#include <common>', '#include <common>\nvarying vec3 vW;')
            .replace('#include <fog_vertex>', '#include <fog_vertex>\nvW = (modelMatrix * vec4(position, 1.)).xyz;');
          sh.fragmentShader = sh.fragmentShader.replace('#include <common>', '#include <common>\nvarying vec3 vW;\nuniform vec2 uC;\nuniform float uR;')
            .replace('#include <opaque_fragment>', '#include <opaque_fragment>\ngl_FragColor.a *= 1. - smoothstep(uR * .4, uR, distance(vW.xy, uC));');
        };
        m.customProgramCacheKey = () => 'noodle-floor-grid';
        const ln = new THREE.LineSegments(g, m);
        ln.userData.which = which; ln.raycast = () => {}; ln.frustumCulled = false;
        grp.add(ln);
      }
      grp.userData.key = key;
      grp.raycast = () => {};
      this._floorGrid = grp; this.scene.add(grp);
    }
    const light = bg === 'light';
    for (const ln of this._floorGrid.children) {
      const major = ln.userData.which === 'major';
      ln.material.color.set(light ? (major ? 0x9aa5b4 : 0xc2cad5) : (major ? 0x3d4b63 : 0x252e3f));
      ln.material.opacity = light ? (major ? .9 : .8) : (major ? .95 : .85);
    }
    this._floorU.uC.value.set(plan.cx, plan.cy);
    this._floorU.uR.value = plan.half;
    this._floorGrid.position.z = plan.z;
    this._floorGrid.visible = true;
  }
  // Contact shadow: a light straight above that casts but does not light
  // (intensity ~0) and a ShadowMaterial plane — only the shadow is drawn. The
  // shadow map is switched on only while this floor is, so the other floors
  // cost nothing.
  _setShadowFloor(plan, box, bg) {
    const on = !!plan;
    this.renderer.shadowMap.enabled = on;
    if (!on) {
      if (this._shadow) { this._shadow.plane.visible = false; this._shadow.light.castShadow = false;
        if (this._shadow.light.parent) this.scene.remove(this._shadow.light, this._shadow.light.target); }
      return;
    }
    if (!this._shadow) {
      this.renderer.shadowMap.type = THREE.PCFShadowMap;
      const light = new THREE.DirectionalLight(0xffffff, 0.0001);
      light.shadow.mapSize.set(2048, 2048); light.shadow.radius = 5; light.shadow.bias = -0.0005;
      const plane = new THREE.Mesh(new THREE.PlaneGeometry(1, 1), new THREE.ShadowMaterial({ opacity: .45 }));
      plane.receiveShadow = true; plane.raycast = () => {}; plane.renderOrder = -1;
      this._shadow = { light, plane };
      this.scene.add(plane);
    }
    const { light, plane } = this._shadow, d = plan.diag;
    const ctr = box.getCenter(new THREE.Vector3());
    light.castShadow = true;
    if (!light.parent) this.scene.add(light, light.target);
    light.position.set(ctr.x + d * .15, ctr.y - d * .1, box.max.z + d);
    light.target.position.set(ctr.x, ctr.y, plan.z);
    light.target.updateMatrixWorld();
    const s = light.shadow.camera;
    s.left = s.bottom = -d; s.right = s.top = d; s.near = .1; s.far = d * 3 + (box.max.z - plan.z);
    s.updateProjectionMatrix();
    plane.scale.set(d * 4, d * 4, 1);
    plane.position.set(ctr.x, ctr.y, plan.z);
    plane.material.opacity = bg === 'light' ? .18 : bg === 'studio' ? .4 : .5;
    plane.visible = true;
    this.previewGroup.traverse(o => { if (o.isMesh) o.castShadow = true; });
  }
  _aimHeadlight() {
    // from the camera, lifted a little: flat frontal light shows no edges
    const cam = this.camera, t = this.controls.target, k = this._key;
    const up = new THREE.Vector3(0, 1, 0).applyQuaternion(cam.quaternion);
    const right = new THREE.Vector3(1, 0, 0).applyQuaternion(cam.quaternion);
    const d = cam.position.distanceTo(t) || 1;
    k.position.copy(cam.position).addScaledVector(up, d * .35).addScaledVector(right, -d * .2);
    k.target.position.copy(t); k.target.updateMatrixWorld();
  }

  // ── 👁 Vista «Stile» (PLAN_VIEW_VISTA F2) ─────────────────────────────────
  // real = what makeMaterial gives (the default); clean = flat opaque colours +
  // dark sharp edges; clay = one warm grey + edges; xray = every piece a ghost
  // with its edges; wire = wireframe. Applied by _applyVista / renderPreviews /
  // restyle() (after 🎨 Aspetto put a material back). Edges are computed in idle
  // slices, once per geometry (EDGE_CACHE), skipped on heavy or noisy meshes
  // (edgeStatus() says which), never a raycast target, cut by ✂ like their piece
  // (view-section hooks every drawn child) and never part of its stencil caps.
  restyle() { this._restyle(); }
  _styleTargets() {
    const out = [];
    this.previewGroup.traverse(o => {
      if (o.isMesh && !o.isInstancedMesh && !o.userData.lookProxy && o.geometry && o.geometry.attributes.position) out.push(o);
    });
    return out;
  }
  _restyle() {
    const v = this._vista; if (!v) return;
    const style = v.style || 'real';
    const edges = style === 'clean' || style === 'clay' || style === 'xray' || (style === 'real' && !!v.edges);
    for (const o of this._styleTargets()) {
      for (const m of [].concat(o.material)) styleMaterial(m, style, edges);
      // a ghost FROZEN in the graph brings its own light edges: right on
      // Realistico, doubled or wrong on top of a style's
      for (const ch of o.children) if (ch.userData.ghostEdges && !ch.userData.lookEdges) ch.visible = style === 'real';
      this._edgesFor(o, edges ? style : null);
    }
    for (const ch of this.previewGroup.children) markGlow(ch);
    this.syncGlow();                                 // bloom only where something still emits
    if (edges) this._edgesKick();
  }
  _edgeEntry(geo) {
    let ent = EDGE_CACHE.get(geo);
    if (ent) return ent;
    const tris = (geo.index ? geo.index.count : geo.attributes.position.count) / 3;
    ent = { tris, state: 'pending', reason: null, segs: 0, ms: 0 };
    if (edgeVerdict(tris, null) === 'heavy') { ent.state = 'skip'; ent.reason = 'heavy'; }
    else {
      ent.job = sharpEdgesJob(geo.attributes.position.array, geo.index ? geo.index.array : null);
      (this._edgeQueue = this._edgeQueue || []).push(ent);
    }
    EDGE_CACHE.set(geo, ent);
    return ent;
  }
  _edgesFor(o, style) {
    let E = o.children.find(c => c.userData.styleEdges);
    if (!style) { if (E) E.visible = false; return; }
    const ent = this._edgeEntry(o.geometry);
    if (ent.state !== 'done') { if (E) E.visible = false; return; }
    if (!E) {
      E = new THREE.LineSegments(new THREE.BufferGeometry(), new THREE.LineBasicMaterial());
      E.userData.styleEdges = true;
      E.raycast = () => {};                          // never a target: pen, tags, metre, selection
      o.add(E);
      (this._edgeObjs = this._edgeObjs || new Set()).add(E);
    }
    E.userData.ent = ent;
    E.userData.style = style;
    E.visible = true;
    this._syncEdge(E);
  }
  // The edge geometry for the mesh's CURRENT groups (a fan-out is one buffer,
  // a group per piece; /view adds the groups after the first draw), shared by
  // every mesh drawing the same geometry.
  _edgeGeo(ent, geo) {
    const gs = geo.groups || [], sig = gs.map(g => [g.start, g.count, g.materialIndex].join(':')).join('|');
    if (ent.built && ent.built.sig === sig) return ent.built.geo;
    if (ent.built) ent.built.geo.dispose();
    const g = new THREE.BufferGeometry();
    if (!gs.length) g.setAttribute('position', new THREE.BufferAttribute(ent.pos, 3));
    else {                                           // bucket the segments by the group of their triangle
      const n = ent.tri.length, which = new Int32Array(n).fill(-1), counts = new Array(gs.length).fill(0);
      for (let i = 0; i < n; i++) {
        const k = 3 * ent.tri[i];
        for (let j = 0; j < gs.length; j++) if (k >= gs[j].start && k < gs[j].start + gs[j].count) { which[i] = j; counts[j]++; break; }
      }
      const out = new Float32Array(6 * n), at = []; let o = 0;
      gs.forEach((gr, j) => { at[j] = o; g.addGroup(2 * o, 2 * counts[j], gr.materialIndex); o += counts[j]; });
      const fill = at.slice();
      for (let i = 0; i < n; i++) {
        const j = which[i]; if (j < 0) continue;
        out.set(ent.pos.subarray(6 * i, 6 * i + 6), 6 * fill[j]++);
      }
      g.setAttribute('position', new THREE.BufferAttribute(out.subarray(0, 6 * o), 3));
    }
    ent.built = { sig, geo: g };
    return g;
  }
  // per frame (cheap): an edge set follows its piece's materials — a hidden
  // piece of a fan-out hides its edges, a piece wearing a 🎨 look has none
  _syncEdge(E) {
    const M = E.parent; if (!M) return false;
    const ent = E.userData.ent, geo = this._edgeGeo(ent, M.geometry);
    if (E.geometry !== geo) E.geometry = geo;
    const mats = [].concat(M.material), multi = Array.isArray(M.material) && geo.groups.length;
    let em = [].concat(E.material);
    if (em.length !== (multi ? mats.length : 1)) {
      for (const m of em) m.dispose();
      em = (multi ? mats : [mats[0]]).map(() => new THREE.LineBasicMaterial());
      E.material = multi ? em : em[0];
    }
    const style = E.userData.style, light = !!(this._vista && this._vista.bg === 'light');
    em.forEach((e, i) => {
      const m = mats[i];
      e.visible = !!(m && m.visible !== false && !(m.userData && m.userData.lookMat));
      if (style === 'xray') {                        // ghostEdges' colour: the piece's own, lifted —
        const c = baseColorOf(m) || new THREE.Color(0xc5cdd8);   // darkened on a light background
        e.color.copy(c).lerp(new THREE.Color(light ? 0x000000 : 0xffffff), light ? .35 : .25);
      } else e.color.setHex(EDGE_INK[style] || EDGE_INK.real);
    });
    return true;
  }
  _syncEdges() {
    for (const E of this._edgeObjs) {
      if (!E.parent || !E.parent.parent) { this._edgeObjs.delete(E); continue; }
      if (E.visible) this._syncEdge(E);
    }
  }
  _edgesKick() {
    if (this._edgeTimer || !(this._edgeQueue && this._edgeQueue.length) || this._disposed) return;
    const run = dl => { this._edgeTimer = 0; this._edgesWork(dl); };
    this._edgeTimer = typeof requestIdleCallback === 'function'
      ? requestIdleCallback(run, { timeout: 150 }) : setTimeout(() => run(null), 16);
  }
  _edgesWork(dl) {
    const Q = this._edgeQueue, t0 = performance.now();
    const budget = dl && !dl.didTimeout ? Math.min(Math.max(dl.timeRemaining(), 4), 12) : 8;
    let finished = false;
    while (Q.length && performance.now() - t0 < budget) {
      const ent = Q[0];
      if (ent.t0 == null) ent.t0 = performance.now();
      const a = performance.now(), r = ent.job.next();
      ent.ms += performance.now() - a;
      if (!r.done) continue;
      Q.shift(); ent.job = null; finished = true;
      const res = r.value;
      ent.segs = res.segs; ent.chain = res.chain; ent.ends = res.ends; ent.kinks = res.kinks; ent.wall = performance.now() - ent.t0;
      ent.reason = edgeVerdict(ent.tris, res);
      if (ent.reason) ent.state = 'skip';
      else { ent.state = 'done'; ent.pos = res.pos; ent.tri = res.tri; }
      (this.edgeLog = this.edgeLog || []).push({ tris: ent.tris, segs: ent.segs, chain: +ent.chain.toFixed(3),
        ms: +ent.ms.toFixed(1), wall: +ent.wall.toFixed(1), ends: +ent.ends.toFixed(3), kinks: +ent.kinks.toFixed(3), state: ent.state, reason: ent.reason });
    }
    if (finished) {
      const v = this._vista, style = v && v.style;
      const on = style === 'clean' || style === 'clay' || style === 'xray' || (style === 'real' && v.edges);
      if (on) for (const o of this._styleTargets()) this._edgesFor(o, style);
      this.invalidate();
      if (this.onEdges) this.onEdges(this.edgeStatus());
    }
    if (Q.length) this._edgesKick();
    else for (const f of (this._edgeWaiters || []).splice(0)) f();
  }
  // { pending, skipped: [{nodeId, body, reason, tris}] } — a scan says why it has no lines
  edgeStatus() {
    const skipped = [], seen = new Set();
    for (const o of this._styleTargets()) {
      const ent = EDGE_CACHE.get(o.geometry); if (!ent || ent.state !== 'skip') continue;
      let p = o; while (p && p.userData.nodeId == null && p !== this.previewGroup) p = p.parent;
      const nodeId = p && p.userData.nodeId != null ? p.userData.nodeId : null;
      const body = o.userData.bodyIndex != null ? o.userData.bodyIndex : null;
      const k = nodeId + '.' + body; if (seen.has(k)) continue; seen.add(k);
      skipped.push({ nodeId, body, reason: ent.reason, tris: ent.tris });
    }
    return { pending: this._edgeQueue ? this._edgeQueue.length : 0, skipped };
  }
  // queue the edges of everything drawn (the «Stile» pictures need them all)
  prepareEdges() {
    for (const o of this._styleTargets()) this._edgeEntry(o.geometry);
    this._edgesKick();
    return this.whenEdges();
  }
  whenEdges() {
    if (!(this._edgeQueue && this._edgeQueue.length)) return Promise.resolve();
    return new Promise(res => (this._edgeWaiters = this._edgeWaiters || []).push(res));
  }

  // One small picture of the open part per style, for the «Stile» chips: drawn
  // with THIS renderer into a square in the corner of the canvas and read back
  // in the same task (like snapshot()), so the user never sees a frame of it
  // and the main camera, floor and style are back before the browser paints.
  // Iso, framed on `box` (default: what is drawn), no floor, no axes, no bloom.
  styleThumbs({ size = 96, styles = VISTA_STYLE, box = null, quality = 0.85 } = {}) {
    if (!this._vista) return null;
    const b = box && !box.isEmpty() ? box : this._modelBox();
    if (!b) return null;
    const r = this.renderer, cam = this._persp, cv = this.canvas;
    const pr = r.getPixelRatio(), W = cv.width, H = cv.height;
    // a square of 2× the picture, not of the canvas: SwiftShader pays per pixel
    // (gearbox: 1.6 s for five canvas-sized squares)
    const S = Math.min(Math.floor(Math.min(W, H) / pr), Math.ceil(size * 2 / pr));
    if (S < 8) return null;
    const vis = o => o ? o.visible : null;
    const saved = { vista: this._vista, pos: cam.position.clone(), quat: cam.quaternion.clone(),
      aspect: cam.aspect, view: cam.view && cam.view.enabled ? { ...cam.view } : null,
      grid: vis(this._floorGrid), shadow: this._shadow ? this._shadow.plane.visible : null,
      axes: this.axes.visible, origin: this._origin.visible, igrid: vis(this.inspectGrid) };
    const out = {};
    try {
      if (this._floorGrid) this._floorGrid.visible = false;
      if (this._shadow) this._shadow.plane.visible = false;
      if (this.inspectGrid) this.inspectGrid.visible = false;
      this.axes.visible = this._origin.visible = false;
      cam.clearViewOffset(); cam.aspect = 1;
      // framed on the box's 8 corners as seen from iso (a bounding sphere
      // leaves a flat part a speck in the middle of the square)
      const sph = b.getBoundingSphere(new THREE.Sphere()), dir = new THREE.Vector3(...VIEW_DIRS.iso).normalize();
      const far0 = cam.far, near0 = cam.near;
      let dist = (sph.radius || 10) / Math.sin(THREE.MathUtils.degToRad(this._fov) / 2);
      const corners = [];
      for (let i = 0; i < 8; i++) corners.push(new THREE.Vector3(i & 1 ? b.max.x : b.min.x, i & 2 ? b.max.y : b.min.y, i & 4 ? b.max.z : b.min.z));
      for (let it = 0; it < 3; it++) {
        cam.position.copy(sph.center).addScaledVector(dir, dist);
        cam.up.set(0, 0, 1); cam.lookAt(sph.center);
        cam.near = Math.max(dist / 1000, 0.01); cam.far = dist * 4 + sph.radius * 4;
        cam.updateProjectionMatrix(); cam.updateMatrixWorld();
        let m = 0;
        for (const c of corners) { const q = c.clone().project(cam); m = Math.max(m, Math.abs(q.x), Math.abs(q.y)); }
        if (!(m > 0)) break;
        dist *= m / 0.9;                             // the part fills ~90% of the square
      }
      cam.position.copy(sph.center).addScaledVector(dir, dist); cam.lookAt(sph.center);
      cam.near = Math.max(dist / 1000, 0.01); cam.far = dist * 4 + sph.radius * 4;
      cam.updateProjectionMatrix(); cam.updateMatrixWorld();
      cam.near = near0; cam.far = far0;              // the projection keeps them; restored for the page
      r.setScissorTest(true); r.setViewport(0, 0, S, S); r.setScissor(0, 0, S, S);
      for (const st of styles) {
        this._vista = { ...saved.vista, style: st };
        this._restyle();
        if (this._edgeObjs && this._edgeObjs.size) this._syncEdges();
        r.clear(); r.render(this.scene, cam);
        const c2 = document.createElement('canvas'); c2.width = c2.height = size;
        c2.getContext('2d').drawImage(cv, 0, H - S * pr, S * pr, S * pr, 0, 0, size, size);
        out[st] = c2.toDataURL('image/jpeg', quality);
      }
      return out;
    } catch (e) {
      return null;
    } finally {
      const c = cv.parentElement;
      r.setScissorTest(false); r.setViewport(0, 0, c.clientWidth, c.clientHeight);
      cam.position.copy(saved.pos); cam.quaternion.copy(saved.quat); cam.aspect = saved.aspect;
      cam.updateProjectionMatrix();
      if (saved.view) cam.setViewOffset(saved.view.fullWidth, saved.view.fullHeight, saved.view.offsetX, saved.view.offsetY, saved.view.width, saved.view.height);
      this._fitDepth();
      if (this._floorGrid && saved.grid != null) this._floorGrid.visible = saved.grid;
      if (this._shadow && saved.shadow != null) this._shadow.plane.visible = saved.shadow;
      if (this.inspectGrid && saved.igrid != null) this.inspectGrid.visible = saved.igrid;
      this.axes.visible = saved.axes; this._origin.visible = saved.origin;
      this._vista = saved.vista;
      this._restyle();
      this.invalidate();
    }
  }

  // A sheet over the bottom of the viewport (/view on a phone): move the
  // picture's centre up into the free part, same scale — the projection's own
  // offset, so picking, the gizmo and ✂ stay exact. 0 puts it back.
  setViewInset(bottom = 0) {
    const px = Math.max(0, Math.round(+bottom || 0));
    if (px === (this._inset || 0)) return;
    this._inset = px;
    this._applyInset();
    this.invalidate();
  }
  _applyInset() {
    const c = this.canvas.parentElement, w = c.clientWidth, h = c.clientHeight;
    for (const cam of [this._persp, this._ortho]) {
      if (!cam) continue;
      if (this._inset > 0 && w > 0 && h > 0) cam.setViewOffset(w, h, 0, this._inset / 2, w, h);
      else cam.clearViewOffset();
    }
  }

  // Camera presets — iso / front / back / left / right / top / bottom. Animated
  // (~0.35s, the direction turns on the sphere) and framed on `box` (default:
  // the visible previews); in ortho the frustum is fitted too.
  viewFrom(name, { box = null, animate = true } = {}) {
    const dir0 = VIEW_DIRS[name]; if (!dir0) return false;
    this._hideInspectGrid();
    const b = box && !box.isEmpty() ? box.clone() : this._modelBox();
    if (!b) return false;
    const ctr = b.getCenter(new THREE.Vector3()), size = b.getSize(new THREE.Vector3());
    const md = Math.max(size.x, size.y, size.z) || 10;
    const dir = new THREE.Vector3(...dir0).normalize();
    const cam = this.camera, tgt = this.controls.target;
    const from = { dir: cam.position.clone().sub(tgt), tgt: tgt.clone() };
    const dist0 = from.dir.length() || md * 2;
    from.dir.normalize();
    const to = { dir, tgt: ctr, dist: md * 2.0 };
    if (this.isOrtho) {                         // fit the frustum, then ease the zoom into it
      const c = this.canvas.parentElement, aspect = c.clientWidth / c.clientHeight;
      const visH = ((cam.top - cam.bottom) / 2) / cam.zoom, h = md * 0.75;
      cam.top = h; cam.bottom = -h; cam.left = -h * aspect; cam.right = h * aspect;
      cam.zoom = animate ? h / (visH || h) : 1; cam.updateProjectionMatrix();
      from.zoom = cam.zoom;
    }
    this._camAnim = { from: { ...from, dist: dist0 }, to, t0: performance.now(), dur: animate ? 350 : 0 };
    this._fitDepth();
    if (!animate) this._stepCamAnim();
    this.invalidate();
    return true;
  }
  _stepCamAnim() {
    const A = this._camAnim, cam = this.camera;
    let u = A.dur ? Math.min(1, (performance.now() - A.t0) / A.dur) : 1;
    const e = u < .5 ? 2 * u * u : 1 - Math.pow(-2 * u + 2, 2) / 2;   // ease in-out
    const q = new THREE.Quaternion().setFromUnitVectors(A.from.dir, A.to.dir);
    // antipodal (front → back): setFromUnitVectors picks any axis; turn about Z
    if (A.from.dir.dot(A.to.dir) < -0.999) q.setFromAxisAngle(new THREE.Vector3(0, 0, 1), Math.PI);
    const qe = new THREE.Quaternion().slerp(q, e);
    const dir = A.from.dir.clone().applyQuaternion(qe).normalize();
    const tgt = A.from.tgt.clone().lerp(A.to.tgt, e);
    const dist = A.from.dist + (A.to.dist - A.from.dist) * e;
    this.controls.target.copy(tgt);
    cam.position.copy(tgt).addScaledVector(dir, dist);
    cam.up.set(0, 0, 1);
    cam.lookAt(tgt);
    if (A.from.zoom != null) { cam.zoom = A.from.zoom + (1 - A.from.zoom) * e; cam.updateProjectionMatrix(); }
    this.viewHelper.center.copy(tgt);
    if (u >= 1) { this._camAnim = null; this._fitDepth(); }
    return true;
  }

  // ── projection: perspective ⇄ orthographic ─────────────────────────────
  // Ortho is the CAD measuring projection (parallel — no perspective foreshorten).
  // The swap preserves pose AND apparent scale at the orbit target, so it never
  // jumps. OrbitControls, the ViewHelper and (via onProjectionChange) each page's
  // TransformControls are all re-pointed at the newly-active camera.
  get isOrtho() { return this._projection === 'ortho'; }

  setProjection(mode) {
    if (mode === this._projection) return;
    const c = this.canvas.parentElement;
    const aspect = c.clientWidth / c.clientHeight;
    const tgt = this.controls.target;
    const from = this.camera;
    let to;
    if (mode === 'ortho') {
      const dist = from.position.distanceTo(tgt);
      const h = dist * Math.tan(THREE.MathUtils.degToRad(this._fov) / 2);  // half-height at target
      to = this._ortho || new THREE.OrthographicCamera(-h * aspect, h * aspect, h, -h, -(this._depth || 10000), this._depth || 10000);
      to.left = -h * aspect; to.right = h * aspect; to.top = h; to.bottom = -h; to.zoom = 1;
      to.up.copy(from.up); to.position.copy(from.position); to.quaternion.copy(from.quaternion);
      this._ortho = to;
    } else {
      to = this._persp;
      // carry the ortho zoom back into a perspective distance so scale matches
      const visH = ((from.top - from.bottom) / 2) / from.zoom;
      const dist = visH / Math.tan(THREE.MathUtils.degToRad(this._fov) / 2);
      const dir = new THREE.Vector3().subVectors(from.position, tgt);
      if (dir.lengthSq() < 1e-9) dir.set(1, -1, 0.8);
      dir.normalize().multiplyScalar(dist);
      to.up.copy(from.up); to.quaternion.copy(from.quaternion);
      to.position.copy(tgt).add(dir);
      to.aspect = aspect;
    }
    to.updateProjectionMatrix();
    this.camera = to;
    this._projection = mode;
    if (this._inset) this._applyInset();
    this.controls.object = to; this.controls.update();
    // re-point the nav gizmo at the active camera (ViewHelper binds one camera)
    if (this.viewHelper.dispose) this.viewHelper.dispose();
    this.viewHelper = new ViewHelper(to, this.canvas);
    this.viewHelper.center.copy(tgt);
    if (this.onProjectionChange) this.onProjectionChange(this._projection);
    this.invalidate();
  }

  toggleProjection() { this.setProjection(this.isOrtho ? 'persp' : 'ortho'); return this._projection; }

  // Re-target + re-distance the camera to fit the shown geometry WITHOUT moving
  // it: keep the current view direction, just frame the real bounds. `fit` (a
  // Box3) frames that box instead — /view passes the pieces left visible.
  // Clip planes sized to the WHOLE model as seen from where the camera is now.
  // The fixed .1–5000 mm range cut away anything past ~2 m, and sizing them to
  // the framed box broke "frame one piece, then zoom out" (the rest vanished).
  // Re-run on every camera change; small parts keep the old .1/5000 exactly.
  _fitDepth() {
    const box = this._modelBox();
    let far = 5000;
    if (box) {
      const sph = box.getBoundingSphere(new THREE.Sphere());
      far = Math.max(5000, (this.camera.position.distanceTo(sph.center) + sph.radius) * 1.5);
    }
    const near = Math.max(.1, far / 1e5);
    const p = this._persp;
    if (Math.abs(p.far - far) > far * .02 || p.near !== near) { p.far = far; p.near = near; p.updateProjectionMatrix(); }
    const o = this._ortho;
    if (o && Math.abs(o.far - far) > far * .02) { o.near = -far; o.far = far; o.updateProjectionMatrix(); }
    this._depth = far;
  }

  frame(fit = null) {
    this.invalidate();
    const box = new THREE.Box3();
    if (fit) box.copy(fit);
    else if (this.previewGroup.children.length) box.setFromObject(this.previewGroup);
    else if (this.currentMesh) box.setFromObject(this.currentMesh);
    if (box.isEmpty()) return;
    const ctr = new THREE.Vector3(); box.getCenter(ctr);
    const size = new THREE.Vector3(); box.getSize(size);
    const md = Math.max(size.x, size.y, size.z) || 10, d = md * 2.0;
    this._fitDepth();
    let dir = new THREE.Vector3().subVectors(this.camera.position, this.controls.target);
    if (dir.lengthSq() < 1e-6) dir.set(1, -1, 0.8);
    dir.normalize().multiplyScalar(d);
    this.controls.target.copy(ctr);
    this.camera.position.copy(ctr).add(dir);
    if (this.isOrtho) {                     // size the ortho frustum to fit the bounds
      const c = this.canvas.parentElement;
      const aspect = c.clientWidth / c.clientHeight;
      const h = md * 0.75;
      this.camera.top = h; this.camera.bottom = -h;
      this.camera.left = -h * aspect; this.camera.right = h * aspect;
      this.camera.zoom = 1; this.camera.updateProjectionMatrix();
    }
    this.controls.update();
  }

  // ── inspect mode: a millimetre-ruled grid on the plane you snapped to ───
  // Armed by the page right after a nav-gizmo click consumes a pointer-up; the
  // animate loop fires _enterInspectFromView once the snap animation settles.
  requestInspectOnSnap() { this._pendingInspect = true; this.invalidate(); }

  _modelBox() {
    const box = new THREE.Box3();
    if (this.previewGroup.children.length) box.setFromObject(this.previewGroup);
    else if (this.currentMesh) box.setFromObject(this.currentMesh);
    return box.isEmpty() ? null : box;
  }

  _enterInspectFromView() {
    this.setProjection('ortho');
    const box = this._modelBox();
    const ctr = new THREE.Vector3(0, 0, 0), size = new THREE.Vector3(20, 20, 20);
    if (box) { box.getCenter(ctr); box.getSize(size); }
    // grid normal = the world axis the camera looks most along
    const dir = new THREE.Vector3().subVectors(this.controls.target, this.camera.position).normalize();
    const a = [Math.abs(dir.x), Math.abs(dir.y), Math.abs(dir.z)];
    const normal = a[0] >= a[1] && a[0] >= a[2] ? 0 : (a[1] >= a[2] ? 1 : 2);
    this._buildInspectGrid(normal, ctr, size);
  }

  _hideInspectGrid() {
    if (!this.inspectGrid) return;
    this.scene.remove(this.inspectGrid);
    this.inspectGrid.traverse(o => {
      if (o.geometry) o.geometry.dispose();
      if (o.material) { if (o.material.map) o.material.map.dispose(); o.material.dispose(); }
    });
    this.inspectGrid = null;
    this.invalidate();
  }

  _buildInspectGrid(normalAxis, center, size) {
    this._hideInspectGrid();
    const AX = ['x', 'y', 'z'];
    const inPlane = [0, 1, 2].filter(i => i !== normalAxis);   // the two ruled axes
    const uA = inPlane[0], vA = inPlane[1];
    const cu = center[AX[uA]], cv = center[AX[vA]], cn = center[AX[normalAxis]];
    const span = Math.max(size[AX[uA]], size[AX[vA]], 10);
    const H = niceStep(span * 0.75);        // half-extent, rounded to a nice number (margin around the part)
    const major = niceStep(span / 5);
    let minor = major / 10;
    if ((2 * H) / minor > 600) minor = major;                  // never explode the line count

    const grp = new THREE.Group();
    const put = (arr, u, v) => {                               // world point on the grid plane
      const p = new THREE.Vector3(); p.setComponent(uA, u); p.setComponent(vA, v);
      p.setComponent(normalAxis, cn); arr.push(p.x, p.y, p.z);
    };
    const line = (pts, color, opacity) => {
      const g = new THREE.BufferGeometry();
      g.setAttribute('position', new THREE.BufferAttribute(new Float32Array(pts), 3));
      const m = new THREE.LineBasicMaterial({ color, transparent: true, opacity });
      return new THREE.LineSegments(g, m);
    };
    const minorPts = [], majorPts = [];
    const lo = k => Math.ceil((k - H) / minor) * minor;
    for (let u = lo(cu); u <= cu + H + 1e-6; u += minor) {
      const isMajor = Math.abs((u / major) - Math.round(u / major)) < 1e-6;
      const dst = isMajor ? majorPts : minorPts;
      put(dst, u, cv - H); put(dst, u, cv + H);
    }
    for (let v = lo(cv); v <= cv + H + 1e-6; v += minor) {
      const isMajor = Math.abs((v / major) - Math.round(v / major)) < 1e-6;
      const dst = isMajor ? majorPts : minorPts;
      put(dst, cu - H, v); put(dst, cu + H, v);
    }
    if (minorPts.length) grp.add(line(minorPts, 0x2a3346, 0.55));
    grp.add(line(majorPts, 0x4a6a9a, 0.9));

    // tick labels (world coords) along the two negative edges — major ticks only
    const lblScale = major * 0.55;
    for (let u = Math.ceil((cu - H) / major) * major; u <= cu + H + 1e-6; u += major) {
      const s = this._labelSprite(fmtTick(u), lblScale);
      const p = new THREE.Vector3(); p.setComponent(uA, u); p.setComponent(vA, cv - H); p.setComponent(normalAxis, cn);
      s.position.copy(p); grp.add(s);
    }
    for (let v = Math.ceil((cv - H) / major) * major; v <= cv + H + 1e-6; v += major) {
      const s = this._labelSprite(fmtTick(v), lblScale);
      const p = new THREE.Vector3(); p.setComponent(uA, cu - H); p.setComponent(vA, v); p.setComponent(normalAxis, cn);
      s.position.copy(p); grp.add(s);
    }
    this.inspectGrid = grp;
    this.scene.add(grp);
    this.invalidate();
  }

  _labelSprite(text, worldSize) {
    const cv = document.createElement('canvas'); cv.width = 128; cv.height = 64;
    const ctx = cv.getContext('2d');
    ctx.font = 'bold 34px -apple-system,Segoe UI,Roboto,sans-serif';
    ctx.fillStyle = '#8ba3c7'; ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
    ctx.fillText(text, 64, 32);
    const tex = new THREE.CanvasTexture(cv); tex.anisotropy = 4;
    const spr = new THREE.Sprite(new THREE.SpriteMaterial({ map: tex, transparent: true, depthTest: false }));
    spr.scale.set(worldSize * 2, worldSize, 1);
    return spr;
  }

  _clearPreviewGroup() {
    for (let i = this.previewGroup.children.length - 1; i >= 0; i--) {
      const c = this.previewGroup.children[i]; this.previewGroup.remove(c);
      // A collide Scene is a GROUP of bodies, not a Mesh: it carries no geometry
      // of its own, and reaching for one threw — aborting the clear mid-loop, so
      // the stale meshes stayed and every re-render after the first was broken
      // (that is what "Live doesn't work" looked like). Dispose the whole
      // subtree, and only what actually has something to dispose.
      c.traverse(o => {
        if (o.geometry) o.geometry.dispose();
        if (o.material) {
          for (const m of (Array.isArray(o.material) ? o.material : [o.material])) {
            if (m.map) m.map.dispose();
            m.dispose();
          }
        }
      });
    }
    this.previewGroup.position.set(0, 0, 0);
    this._previewCache.clear();
    this._bloomOn = false;
  }

  _dropMesh() {
    if (this.currentMesh) {
      this.scene.remove(this.currentMesh);
      this.currentMesh.geometry.dispose(); this.currentMesh.material.dispose();
      this.currentMesh = null;
    }
  }

  // Draw one mesh/polyline/point object per drawable preview entry. Returns
  // {order, colors, meshes, size}. The caller supplies:
  //   colorOf(id, order) -> hex   (default: palette by order index)
  //   wireOf(id) -> bool          (default: false)
  //   onEmpty()                   (called when nothing is drawable; e.g. STL fallback)
  renderPreviews(previews, { colorOf, wireOf, finishOf, onEmpty } = {}) {
    let glowing = false;   // does anything in this view declare itself a source?
    previews = previews || {};
    this._loadGeneration++;
    const previous = this._previewCache, next = new Map();
    const drawable = e => e && (e.mesh || e.polylines || e.points || e.bodies);
    const order = Object.keys(previews).filter(k => drawable(previews[k]))
      .sort((a, b) => nodeNum(a) - nodeNum(b));   // stable order for colour slots
    if (!order.length) {
      this._clearPreviewGroup(); this._dropMesh(); this.refloor(); this.invalidate();
      if (onEmpty) onEmpty();
      return { order: [], colors: {}, meshes: {}, size: null };
    }
    this._dropMesh();
    const scale = previewsExtent(previews, order);
    const colors = {}, meshes = {};
    for (const id of order) {
      const color = colorOf ? colorOf(id, order) : PALETTE[order.indexOf(id) % PALETTE.length];
      const finish = finishOf ? finishOf(id) : null;
      const shines = f => { const g = glowOf(f); return !!g && g.halo > 0; };
      if (shines(finish)) glowing = true;
      // A Scene body may name its own owner node (a Drop container), whose finish
      // is resolved separately — so the glow layer has to look there too, or an
      // emissive bowl would light nothing.
      for (const b of (previews[id].bodies || []))
        if (b.owner && finishOf && shines(finishOf(b.owner))) glowing = true;
      const p = previews[id], old = previous.get(id);
      const opts = {wireframe: wireOf ? wireOf(id) : false, finish, colorOf, finishOf, order};
      const reusable = old && (old.data === p || (p.cache_key && old.key === p.cache_key)) &&
        (!p.points || old.scale === scale);
      let obj;
      if (reusable){
        obj = old.obj;
        if (old.data !== p) obj.traverse(o=>{
          o.position.set(0,0,0); o.quaternion.identity(); o.scale.set(1,1,1); o.updateMatrix();
        });
        restylePreview(obj, p, color, opts);
      } else {
        obj = objFromPreview(p, color, opts, scale);
        if (old) disposeObject(old.obj);
      }
      if (!obj) continue;
      next.set(id, {obj, data:p, key:p.cache_key, scale});
      obj.userData.nodeId = id;
      markGlow(obj);                      // put its emitters on the glow layer
      if (obj.parent !== this.previewGroup) this.previewGroup.add(obj);
      colors[id] = color; meshes[id] = obj;
    }
    for (const [id, old] of previous) if (!next.has(id)) disposeObject(old.obj);
    this._previewCache = next;
    this._bloomOn = glowing;
    this.invalidate();
    const box = new THREE.Box3().setFromObject(this.previewGroup);
    const size = new THREE.Vector3(); box.getSize(size);
    if (!box.isEmpty()) this._fitDepth();
    if (!this._framed) { this.frame(); this._framed = true; }
    if (this._vista) this._restyle();     // 👁 Vista «Stile»: new/rebuilt materials take it too
    this.refloor();                       // 👁 Vista: the floor follows (no-op without one)
    return { order, colors, meshes, size };
  }

  // Fallback single-STL load (used when an execution produced no per-node mesh).
  loadSTL(url, { onSize } = {}) {
    const generation = ++this._loadGeneration;
    this._stl.load(url, (geo) => {
      if (generation !== this._loadGeneration || this._disposed){ geo.dispose(); return; }
      this._dropMesh();
      geo.computeVertexNormals();
      this.currentMesh = new THREE.Mesh(geo,
        new THREE.MeshStandardMaterial({ color: 0xe94560, roughness: .35, metalness: .15, side: THREE.DoubleSide }));
      this.scene.add(this.currentMesh);          // real coords — no recentering
      this.invalidate();
      geo.computeBoundingBox();
      this._fitDepth();
      if (!this._framed) { this.frame(); this._framed = true; }
      if (onSize) {
        geo.computeBoundingBox(); const s = new THREE.Vector3(); geo.boundingBox.getSize(s);
        onSize(s);
      }
    }, undefined, (err) => { if (generation === this._loadGeneration && onSize) onSize(null, err); });
  }

  clear() {
    this._loadGeneration++;
    this._clearPreviewGroup(); this._dropMesh(); this._hideInspectGrid(); this.invalidate();
  }
  dispose() {
    this.clear(); this._disposed = true;
    cancelAnimationFrame(this._raf); this._raf = 0;
    document.removeEventListener('visibilitychange', this._onVisibility);
    this.controls.removeEventListener('change', this._onChange);
    this.controls.dispose(); this.viewHelper.dispose();
    this._bloom.dispose(); this._glowComposer.dispose();
    this._glowQuadMat.dispose();
    this._glowQuadScene.traverse(o=>{ if (o.geometry) o.geometry.dispose(); });
    if (this.scene.environment) this.scene.environment.dispose();
    this.scene.traverse(o=>{
      if (o.geometry) o.geometry.dispose();
      for (const m of (Array.isArray(o.material) ? o.material : [o.material])) if (m) m.dispose();
    });
    this.renderer.dispose();
  }
  resetFraming() { this._framed = false; }
  // After a page restyles pieces in place (the /view 🔍 Aspetto): markGlow() the
  // objects it touched, then this — the glow passes run only while something on
  // the GLOW_LAYER is in the scene.
  syncGlow() {
    let on = false;
    this.previewGroup.traverse(o => { if (o.layers.isEnabled(GLOW_LAYER) && o.visible) on = true; });
    this._bloomOn = on;
    this.invalidate();
  }

  // Raycast the previews under a screen point; returns the owning graph node id
  // (obj.userData.nodeId) of the nearest hit, or null. For click-to-select.
  pick(clientX, clientY) {
    const r = this.canvas.getBoundingClientRect();
    this._mouse.x = ((clientX - r.left) / r.width) * 2 - 1;
    this._mouse.y = -((clientY - r.top) / r.height) * 2 + 1;
    this._ray.setFromCamera(this._mouse, this.camera);
    this._ray.params.Line.threshold = 0.5;
    this._ray.params.Points.threshold = 3;
    const hits = this._ray.intersectObjects(this.previewGroup.children, true)
      .filter(h => h.object.visible !== false);   // recurse into Scene groups
    for (const h of hits) {                        // walk up to the node-owning object
      let o = h.object;
      while (o && o.userData.nodeId == null && o !== this.previewGroup) o = o.parent;
      if (o && o.userData.nodeId != null) return o.userData.nodeId;
    }
    return null;
  }
}
