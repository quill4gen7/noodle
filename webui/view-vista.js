// 👁 Vista in /view — HOW the part is looked at, for every piece at once
// (PLAN_VIEW_VISTA §2, phases F1 + F2): Stile, Sfondo, Piano, Camera. What a PIECE looks
// like stays in 🎨 Aspetto (view-look.js); the pieces' bar stays for pieces.
//
// The look itself lives in viewer.js (setVista / viewFrom), so the editor, the
// thumbnails and /screenshot can draw the same thing later (F3). This module is
// only the button, the panel (a popover on a desktop, a bottom sheet on a
// phone), the quick floor toggle by the nav gizmo, the keys, and the state:
//
//   localStorage noodle:view:vista   the choice on THIS device
//   #vista=clean,light,shadow        in the link, only when not the default —
//                                    read once (HASH0), and a link wins
//
// The panel is a list of ROWS, «Stile» first. Each row is
// { id, title, build(el, ctx) → sync() }; addRow() for a later phase.
//
// «Stile» shows the open part itself in each style: viewer.styleThumbs() draws
// five 96px pictures with the page's own renderer, once, the first time the
// panel opens (after the edges are ready), and keeps them per background.
import { VISTA_VIEW, VISTA_BG, VISTA_FLOOR, VISTA_STYLE } from '/static/viewer.js';

// ── the `vista=` grammar (pure: tests/ui/view-vista.test.cjs) ────────────
// Comma-separated tokens, any order; a token names a NON-default value, so a
// link says only what differs. Unknown tokens are skipped, not fatal — a link
// written by a later version still opens, and an F1 link reads the same.
const VISTA_TOKENS = {
  style: { real: 'real', clean: 'clean', clay: 'clay', xray: 'xray', wire: 'wire' },
  edges: { edges: true, noedges: false },
  bg: { dark: 'dark', light: 'light', studio: 'studio' },
  floor: { grid: 'grid', shadow: 'shadow', none: 'none' },
  under: { z0: false, under: true },
  axes: { axes: true, noaxes: false },
  headlight: { head: true, nohead: false },
};
export function parseVista(s, def) {
  const out = { ...def };
  for (const raw of String(s || '').split(',')) {
    const t = raw.trim().toLowerCase(); if (!t) continue;
    for (const [k, map] of Object.entries(VISTA_TOKENS))
      if (Object.prototype.hasOwnProperty.call(map, t)) out[k] = map[t];
  }
  return out;
}
export function formatVista(v, def) {
  const out = [];
  for (const [k, map] of Object.entries(VISTA_TOKENS)) {
    if (v[k] === undefined || v[k] === def[k]) continue;
    const tok = Object.keys(map).find(t => map[t] === v[k]);
    if (tok) out.push(tok);
  }
  return out.join(',');
}
// end of the pure part

const LS_KEY = 'noodle:view:vista';
export const STYLE_LABEL = { real: 'Realistico', clean: 'Pulito', clay: 'Argilla', xray: 'Raggi X', wire: 'Fil di ferro' };
const STYLE_TITLE = {
  real: 'Com\'è sempre stata: materiali, riflessi, vetro e bagliore',
  clean: 'Colori pieni e opachi, spigoli vivi in nero: la vista da disegno tecnico',
  clay: 'Tutto grigio caldo opaco + spigoli: si legge solo la forma',
  xray: 'Tutti i pezzi fantasma, con i loro spigoli: si vede dentro',
  wire: 'Fil di ferro: i triangoli',
};
const SKIP_WHY = { heavy: 'troppi triangoli', noisy: 'scansione' };
const BG_LABEL = { dark: 'Scuro', light: 'Chiaro', studio: 'Studio' };
const FLOOR_LABEL = { grid: ['▦', 'Griglia'], shadow: ['◐', 'Ombra'], none: ['∅', 'Niente'] };
export const CAMERAS = [   // id, label, key, title
  ['iso', 'Iso', '0', 'Isometrica (0)'],
  ['front', 'Fronte', '1', 'Dal davanti (1)'],
  ['back', 'Retro', '⌃1', 'Da dietro (Ctrl/Maiusc+1)'],
  ['left', 'Sinistra', '⌃3', 'Da sinistra (Ctrl/Maiusc+3)'],
  ['right', 'Destra', '3', 'Da destra (3)'],
  ['top', 'Alto', '7', "Dall'alto (7)"],
  ['bottom', 'Basso', '⌃7', 'Dal basso (Ctrl/Maiusc+7)'],
];
// keys → camera: plain digit, or with Ctrl / Alt / Shift the opposite side
const KEY_CAM = { '0': ['iso', 'iso'], '1': ['front', 'back'], '3': ['right', 'left'], '7': ['top', 'bottom'] };

const CSS = `
  #vv-open{position:absolute;top:10px;left:10px;z-index:6;font-size:13px;font-weight:600;
    background:rgba(26,32,48,.92);backdrop-filter:blur(4px);}
  #vv-open.on{border-color:var(--accent);}
  #vp.drawing #vv-open,#vp.drawing #vv-quick{display:none;}
  #vv-panel{position:absolute;top:52px;left:10px;z-index:9;width:340px;max-width:calc(100% - 20px);
    max-height:calc(100% - 62px);overflow:auto;display:none;flex-direction:column;gap:10px;
    background:rgba(21,26,34,.97);border:1px solid var(--border);border-radius:12px;padding:10px 12px 10px;
    box-shadow:0 10px 30px rgba(0,0,0,.5);backdrop-filter:blur(4px);}
  #vv-panel.open{display:flex;}
  #vv-panel .vv-grab{display:none;}
  #vv-panel .vv-head{display:flex;align-items:center;gap:8px;}
  #vv-panel .vv-head b{font-size:14px;}
  #vv-panel .vv-head .sub{color:var(--text-dim);font-size:11px;flex:1;}
  #vv-panel .vv-head .btn{min-width:var(--tap);padding:0 8px;margin-left:auto;}
  #vv-panel .vv-row{display:flex;flex-direction:column;gap:6px;}
  #vv-panel .vv-t{color:var(--text-dim);font-size:10px;text-transform:uppercase;letter-spacing:.6px;
    display:flex;justify-content:space-between;gap:8px;}
  #vv-panel .vv-t kbd{text-transform:none;}
  .vv-seg{display:flex;background:var(--bg-0);border:1px solid var(--border);border-radius:9px;padding:2px;gap:2px;}
  .vv-seg .btn{flex:1;border:0;background:none;min-height:30px;padding:3px 6px;color:var(--text-dim);border-radius:7px;}
  .vv-seg .btn.on{background:var(--bg-3);color:#fff;box-shadow:inset 0 -2px 0 var(--accent);}
  .vv-cams{display:grid;grid-template-columns:repeat(7,1fr);gap:3px;}
  .vv-cams .btn{flex-direction:column;gap:0;padding:3px 0;min-height:40px;font-size:11px;min-width:0;}
  .vv-cams .btn i{font:9px var(--mono);font-style:normal;color:var(--text-dim);}
  .vv-cams .btn.on{border-color:var(--accent);}
  .vv-chk{display:flex;gap:14px;flex-wrap:wrap;}
  .vv-chk label{display:inline-flex;align-items:center;gap:6px;cursor:pointer;font-size:12px;min-height:28px;}
  .vv-chk input{accent-color:var(--accent);width:15px;height:15px;margin:0;}
  .vv-chk .dim{color:var(--text-dim);font-size:11px;}
  #vv-panel .vv-foot{display:flex;align-items:center;gap:8px;border-top:1px solid var(--border);padding-top:8px;
    color:var(--text-dim);font-size:11px;}
  #vv-panel .vv-foot span{flex:1;}
  .vv-styles{display:grid;grid-template-columns:repeat(5,1fr);gap:4px;}
  .vv-styles .btn{display:flex;flex-direction:column;align-items:stretch;gap:3px;padding:3px 3px 4px;min-height:0;min-width:0;
    font-size:11px;line-height:1.15;text-align:center;white-space:nowrap;}
  .vv-styles .btn .th{display:block;width:100%;aspect-ratio:1;border-radius:6px;background:var(--bg-0) center/cover no-repeat;
    border:1px solid var(--border);}
  .vv-styles .btn .th.wait{background-image:linear-gradient(110deg,transparent 30%,rgba(255,255,255,.06) 50%,transparent 70%);
    background-size:200% 100%;animation:vvwait 1.2s linear infinite;}
  @keyframes vvwait{to{background-position:-200% 0;}}
  .vv-styles .btn.on{border-color:var(--accent);color:#fff;box-shadow:inset 0 -2px 0 var(--accent);}
  .vv-note{font-size:11px;color:var(--text-dim);}
  .vv-note:empty{display:none;}
  .vv-chk label.off{opacity:.5;cursor:default;}
  /* the floor, one tap away, beside the nav gizmo (which is 128px in the corner) */
  #vv-quick{position:absolute;right:140px;bottom:14px;z-index:4;display:flex;gap:2px;padding:2px;
    background:rgba(21,26,34,.88);border:1px solid var(--border);border-radius:10px;backdrop-filter:blur(4px);}
  #vv-quick .btn{border:0;background:none;min-height:28px;padding:2px 8px;color:var(--text-dim);font-size:11px;}
  #vv-quick .btn.on{background:var(--bg-3);color:#fff;box-shadow:inset 0 -2px 0 var(--accent);}
  #vp.has-anim #vv-quick{bottom:calc(var(--tlh,52px) + 34px);}   /* above the player at its REAL height (⌇ Gioco makes it tall) */
  /* light background: the overlays that sit straight on the canvas */
  #vp[data-bg=light] #stats{color:#4b5563;}
  @media (pointer:coarse){
    #vv-panel .vv-t .k{display:none;}       /* no keyboard on a phone */
    .vv-cams .btn i{display:none;}
    .vv-seg .btn{min-height:40px;}
    .vv-chk label{min-height:40px;font-size:14px;}
    .vv-chk input{width:20px;height:20px;}
    #vv-quick .btn{min-height:40px;min-width:40px;}
  }
  @media (max-width:760px){
    #vv-open{top:8px;left:8px;}
    #stats{left:auto;right:10px;text-align:right;max-width:calc(100% - 150px);}
    #vv-open .vv-w{display:none;}
    #vp #cutbar{top:56px;}
    #vv-quick{right:auto;left:8px;bottom:12px;}
    #vv-quick .btn .lb{display:none;}
    #vp.has-anim #vv-quick{bottom:calc(var(--tlh,104px) + 16px);}
    /* the bottom sheet: the pieces sheet's look, over it */
    /* compact (≤ 45% of the screen, the rest scrolls): the part has to stay in
       sight above it, or you cannot see what the tap you just made did */
    #vv-panel{position:fixed;top:auto;left:0;right:0;bottom:0;width:auto;max-width:none;max-height:45vh;
      border-radius:14px 14px 0 0;border-left:0;border-right:0;border-bottom:0;z-index:30;gap:6px;
      padding:0 10px calc(8px + env(safe-area-inset-bottom));box-shadow:0 -6px 20px rgba(0,0,0,.45);
      overscroll-behavior:contain;}
    #vv-panel .vv-head{display:none;}            /* the handle and 👁 close it; a row is worth more */
    #vv-panel .vv-row{gap:4px;}
    #vv-panel .vv-t{font-size:9px;}
    #vv-panel .vv-foot{padding-top:6px;}
    #vv-panel .vv-foot span{font-size:10px;}
    .vv-styles{display:flex;overflow-x:auto;scrollbar-width:none;gap:6px;}
    .vv-styles .btn{flex:0 0 66px;}
    .vv-seg .btn{min-height:36px;}
    .vv-chk{gap:4px 14px;}
    .vv-chk label{min-height:32px;font-size:13px;}
    /* the floor toggle and ✎ Disegna would peek out half-covered over the sheet */
    #vp.vv-sheet #vv-quick,#vp.vv-sheet #d-open{display:none;}
    #vv-panel .vv-grab{display:flex;justify-content:center;align-items:center;height:30px;flex:0 0 auto;
      cursor:grab;touch-action:none;margin:0 -10px -6px;position:sticky;top:0;z-index:1;
      background:linear-gradient(rgba(21,26,34,.98) 70%,rgba(21,26,34,0));}   /* stays while the sheet scrolls */
    #vv-panel .vv-grab::before{content:"";width:52px;height:6px;border-radius:3px;background:var(--text-dim);opacity:.7;}
    #vv-panel .vv-head .sub{display:none;}
    .vv-cams{display:flex;overflow-x:auto;scrollbar-width:none;gap:4px;}
    .vv-cams .btn{flex:0 0 auto;min-width:64px;min-height:38px;font-size:12px;}
    .vv-cams .btn i{display:none;}
  }
`;

let ROWS = null;                    // filled by initVista; addRow() before or after
export function addRow(row, before = null) {
  if (!ROWS) throw new Error('initVista first');
  const i = before ? ROWS.findIndex(r => r.id === before) : -1;
  if (i < 0) ROWS.push(row); else ROWS.splice(i, 0, row);
}

// api: { viewer, $, vp, isDrawing(), frameBox() → Box3 to frame (visible
//        pieces over the timeline), hashParam(name), changed() (rewrite hash),
//        pieceName(nodeId, body) → what the list calls a piece (optional) }
export function initVista(api) {
  const { viewer, vp } = api;
  const st = document.createElement('style'); st.textContent = CSS; document.head.appendChild(st);

  // ── state: link > this device > default ──
  let saved = null;
  try { saved = localStorage.getItem(LS_KEY); } catch {}
  const fromLink = api.hashParam('vista');
  let state = viewer.setVista(parseVista(fromLink != null ? fromLink : saved, VISTA_VIEW));
  const remember = () => {
    try {
      const s = formatVista(state, VISTA_VIEW);
      if (s) localStorage.setItem(LS_KEY, s); else localStorage.removeItem(LS_KEY);
    } catch {}
  };
  function set(partial) {
    state = viewer.setVista(partial);
    remember(); sync(); api.changed();
  }

  // ── the button, the panel, the quick toggle ──
  const btn = document.createElement('button');
  btn.className = 'btn'; btn.id = 'vv-open';
  btn.title = 'Vista: stile, sfondo, piano, camera (V)';
  btn.innerHTML = '👁 Vista';
  vp.appendChild(btn);
  const panel = document.createElement('div');
  panel.id = 'vv-panel'; panel.setAttribute('role', 'dialog'); panel.setAttribute('aria-label', 'Vista');
  vp.appendChild(panel);
  const quick = document.createElement('div');
  quick.id = 'vv-quick'; quick.setAttribute('role', 'radiogroup'); quick.setAttribute('aria-label', 'Piano');
  quick.innerHTML = VISTA_FLOOR.map(f => `<button class="btn" data-floor="${f}" role="radio"
    title="Piano: ${FLOOR_LABEL[f][1]} (P)">${FLOOR_LABEL[f][0]}<span class="lb"> ${f === 'none' ? '' : FLOOR_LABEL[f][1]}</span></button>`).join('');
  for (const b of quick.querySelectorAll('[data-floor]')) b.onclick = () => set({ floor: b.dataset.floor });
  vp.appendChild(quick);

  const seg = (items, on) => `<div class="vv-seg" role="radiogroup">${items.map(([v, l]) =>
    `<button class="btn" data-v="${v}" role="radio">${l}</button>`).join('')}</div>`;
  const paintSeg = (el, v) => { for (const b of el.querySelectorAll('[data-v]')) b.classList.toggle('on', b.dataset.v === v); };

  // ── «Stile»: five chips with the part itself in each style ──
  const thumbs = {};                                   // bg|edges → {style: dataURL}
  let thumbsBusy = false;
  async function drawThumbs(el) {
    const key = state.bg + '|' + state.edges;
    if (thumbs[key]) return paintThumbs(el, thumbs[key]);
    if (thumbsBusy) return;
    thumbsBusy = true;
    try {
      if (viewer.prepareEdges) await viewer.prepareEdges();
      // two frames: the page has drawn the panel; nothing is mid-render
      await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
      // one style per frame, painted as it comes: five renders of a heavy scene
      // in one task froze SwiftShader for ~2.5 s (a GPU does it in a blink)
      const out = {};
      for (const st of VISTA_STYLE) {
        const one = viewer.styleThumbs({ size: 96, styles: [st] });   // the part as it stands now
        if (!one) break;
        out[st] = one[st];
        paintThumbs(el, out, true);
        await new Promise(r => requestAnimationFrame(r));
      }
      if (Object.keys(out).length === VISTA_STYLE.length) thumbs[key] = out;
    } finally { thumbsBusy = false; }
    if (thumbs[key]) paintThumbs(el, thumbs[key]);
    else for (const t of el.querySelectorAll('.th')) t.classList.remove('wait');
  }
  function paintThumbs(el, out, partial = false) {
    for (const b of el.querySelectorAll('[data-style]')) {
      const t = b.querySelector('.th'), u = out[b.dataset.style];
      if (u) { t.style.backgroundImage = `url(${u})`; t.classList.remove('wait'); }
      else if (!partial) t.classList.remove('wait');
    }
  }
  function skippedNote() {
    const st = viewer.edgeStatus ? viewer.edgeStatus() : { skipped: [] };
    if (!st.skipped.length) return '';
    const names = st.skipped.slice(0, 4).map(x =>
      `${esc(api.pieceName ? api.pieceName(x.nodeId, x.body) : x.nodeId)} <i>(${SKIP_WHY[x.reason] || x.reason}: niente spigoli)</i>`);
    return `⚠ ${names.join(', ')}${st.skipped.length > 4 ? ` e altri ${st.skipped.length - 4}` : ''}`;
  }

  ROWS = [
    { id: 'style', title: 'Stile', keys: '<kbd>S</kbd>', build(el) {
      el.insertAdjacentHTML('beforeend', `<div class="vv-styles" role="radiogroup" aria-label="Stile">${VISTA_STYLE.map(s =>
        `<button class="btn" data-style="${s}" role="radio" title="${STYLE_TITLE[s]}"><span class="th wait"></span>${STYLE_LABEL[s]}</button>`).join('')}</div>
        <div class="vv-chk"><label data-edges title="Gli spigoli vivi in nero anche su Realistico (Pulito, Argilla e Raggi X li hanno sempre)"><input type="checkbox" data-k="edges">Spigoli</label></div>
        <div class="vv-note" role="status"></div>`);
      for (const b of el.querySelectorAll('[data-style]')) b.onclick = () => set({ style: b.dataset.style });
      const chk = el.querySelector('[data-k=edges]'), lab = el.querySelector('[data-edges]');
      chk.onchange = () => set({ edges: chk.checked });
      drawThumbs(el);
      return () => {
        for (const b of el.querySelectorAll('[data-style]')) {
          const on = b.dataset.style === state.style;
          b.classList.toggle('on', on); b.setAttribute('aria-checked', on);
        }
        const own = state.style === 'real';               // the others decide their edges alone
        chk.disabled = !own;
        chk.checked = own ? state.edges : ['clean', 'clay', 'xray'].includes(state.style);
        lab.classList.toggle('off', !own);
        el.querySelector('.vv-note').innerHTML = skippedNote();
        if (panel.classList.contains('open')) drawThumbs(el);
      };
    } },
    { id: 'bg', title: 'Sfondo', build(el) {
      el.insertAdjacentHTML('beforeend', seg(VISTA_BG.map(b => [b, BG_LABEL[b]])));
      for (const b of el.querySelectorAll('[data-v]')) b.onclick = () => set({ bg: b.dataset.v });
      return () => paintSeg(el, state.bg);
    } },
    { id: 'floor', title: 'Piano', keys: '<kbd>P</kbd>', build(el) {
      el.insertAdjacentHTML('beforeend', seg(VISTA_FLOOR.map(f => [f, `${FLOOR_LABEL[f][0]} ${FLOOR_LABEL[f][1]}`])) +
        `<div class="vv-chk">
          <label title="Il piano si appoggia al punto più basso dei pezzi visibili, invece che a Z=0"><input type="checkbox" data-k="under">Sotto il pezzo <span class="dim">(non a Z=0)</span></label>
          <label title="Gli assi X/Y/Z e il pallino rosso dell'origine"><input type="checkbox" data-k="axes">Assi e origine</label>
        </div>`);
      for (const b of el.querySelectorAll('[data-v]')) b.onclick = () => set({ floor: b.dataset.v });
      for (const c of el.querySelectorAll('[data-k]')) c.onchange = () => set({ [c.dataset.k]: c.checked });
      return () => {
        paintSeg(el, state.floor);
        for (const c of el.querySelectorAll('[data-k]')) c.checked = !!state[c.dataset.k];
      };
    } },
    { id: 'camera', title: 'Camera', keys: '<kbd>0</kbd> <kbd>1</kbd> <kbd>3</kbd> <kbd>7</kbd> · <kbd>O</kbd>', build(el) {
      el.insertAdjacentHTML('beforeend', `<div class="vv-cams">${CAMERAS.map(([id, l, k, t]) =>
        `<button class="btn" data-cam="${id}" title="${t}">${l}<i>${k}</i></button>`).join('')}</div>` +
        seg([['persp', 'Prospettiva'], ['ortho', 'Ortografica']]) +
        `<div class="vv-chk"><label title="La luce principale segue la camera: niente lati bui girando intorno"><input type="checkbox" data-k="headlight">Luce dalla camera</label></div>`);
      for (const b of el.querySelectorAll('[data-cam]')) b.onclick = () => viewFrom(b.dataset.cam);
      for (const b of el.querySelectorAll('.vv-seg [data-v]')) b.onclick = () => { viewer.setProjection(b.dataset.v); sync(); };
      el.querySelector('[data-k=headlight]').onchange = e => set({ headlight: e.target.checked });
      return () => {
        paintSeg(el, viewer.isOrtho ? 'ortho' : 'persp');
        el.querySelector('[data-k=headlight]').checked = state.headlight;
      };
    } },
  ];
  let syncs = [];
  function build() {
    panel.innerHTML = `<div class="vv-grab" title="Tocca o trascina giù per chiudere"></div>
      <div class="vv-head"><b>👁 Vista</b><span class="sub">come si guarda, per tutti i pezzi</span>
        <button class="btn vv-x" aria-label="Chiudi" title="Chiudi (V, Esc)">✕</button></div>`;
    syncs = [];
    for (const r of ROWS) {
      if (!r.build) continue;
      const el = document.createElement('div');
      el.className = 'vv-row'; el.dataset.row = r.id;
      el.innerHTML = `<div class="vv-t"><span>${r.title}</span><span class="k">${r.keys || ''}</span></div>`;
      panel.appendChild(el);
      syncs.push(r.build(el, { set, state: () => state }));
    }
    panel.insertAdjacentHTML('beforeend', `<div class="vv-foot"><span>Ricordata su questo dispositivo · va nel link copiato</span>
      <button class="btn vv-reset" title="Torna alla vista predefinita">↺ Predefinita</button></div>`);
    panel.querySelector('.vv-x').onclick = () => openPanel(false);
    panel.querySelector('.vv-reset').onclick = () => set({ ...VISTA_VIEW });
    // the sheet's handle: a tap or a pull down closes it
    const grab = panel.querySelector('.vv-grab');
    let y0 = null;
    grab.addEventListener('pointerdown', e => { y0 = e.clientY; grab.setPointerCapture(e.pointerId); });
    grab.addEventListener('pointerup', e => {
      if (y0 == null) return;
      const dy = e.clientY - y0; y0 = null;
      if (Math.abs(dy) < 8 || dy > 40) openPanel(false);
    });
    sync();
  }
  function sync() {
    for (const s of syncs) s();
    // «👁 Vista · Pulito» — on a phone just «👁 Pulito», the row is narrow
    btn.innerHTML = state.style === VISTA_VIEW.style ? '👁 Vista'
      : `👁 <span class="vv-w">Vista · </span>${STYLE_LABEL[state.style]}`;
    for (const b of quick.querySelectorAll('[data-floor]')) {
      const on = b.dataset.floor === state.floor;
      b.classList.toggle('on', on); b.setAttribute('aria-checked', on);
    }
    vp.dataset.bg = state.bg;
  }
  // a phone: the panel is a sheet over the bottom of the viewport — the
  // picture's centre moves up into what is left (viewer.setViewInset), and the
  // controls that sat under it step aside (#vp.vv-sheet)
  const phone = matchMedia('(max-width:760px)');
  function inset() {
    const open = panel.classList.contains('open') && phone.matches;
    vp.classList.toggle('vv-sheet', open);
    if (!viewer.setViewInset) return;
    if (!open) { viewer.setViewInset(0); return; }
    const c = viewer.canvas.getBoundingClientRect(), p = panel.getBoundingClientRect();
    let top = p.top;
    // the timeline player sits just above the sheet on a phone: the part has to
    // clear it too, or its lower half stays behind the ▶ bar
    const tl = api.$ && api.$('tl');
    if (tl && tl.getClientRects().length) {
      const r = tl.getBoundingClientRect();
      if (r.height && r.bottom >= top - 4 && r.top < top) top = r.top;
    }
    viewer.setViewInset(Math.max(0, Math.min(c.bottom, p.bottom) - top));
  }
  if (typeof ResizeObserver === 'function') new ResizeObserver(() => inset()).observe(panel);
  phone.addEventListener && phone.addEventListener('change', inset);
  function openPanel(on = !panel.classList.contains('open')) {
    if (on && !panel.childElementCount) build();
    panel.classList.toggle('open', on);
    btn.classList.toggle('on', on);
    if (on) sync();
    inset();
  }
  viewer.onEdges = () => { if (panel.childElementCount) sync(); };
  btn.onclick = e => { e.stopPropagation(); openPanel(); };
  // outside the panel: closed — except on the canvas, where you orbit to SEE the change
  document.addEventListener('pointerdown', e => {
    if (!panel.classList.contains('open')) return;
    if (panel.contains(e.target) || btn.contains(e.target) || e.target === viewer.canvas) return;
    openPanel(false);
  });

  function viewFrom(name) { viewer.viewFrom(name, { box: api.frameBox() }); }
  function cycleFloor() { set({ floor: VISTA_FLOOR[(VISTA_FLOOR.indexOf(state.floor) + 1) % VISTA_FLOOR.length] }); }
  function cycleStyle(dir = 1) {
    const n = VISTA_STYLE.length;
    set({ style: VISTA_STYLE[(VISTA_STYLE.indexOf(state.style) + dir + n) % n] });
  }

  // keys: S style (Shift+S back) · P floor · V panel · 0 1 3 7 camera
  // (Ctrl/Alt/Shift = the opposite side).
  // Never while typing, never while ✎ Disegna owns the keyboard (1-4 are its tabs,
  // P its pen).
  addEventListener('keydown', e => {
    const t = e.target;
    if (api.isDrawing() || e.metaKey) return;
    const box = t && t.tagName === 'INPUT' && ['checkbox', 'radio'].includes(t.type);   // a tick is not typing
    if (t && !box && (['INPUT', 'SELECT', 'TEXTAREA'].includes(t.tagName) || t.isContentEditable)) return;
    const digit = /^(?:Digit|Numpad)([0-9])$/.exec(e.code || '');
    const d = digit ? digit[1] : (/^[0-9]$/.test(e.key) ? e.key : null);
    if (d && KEY_CAM[d]) {
      const opp = e.ctrlKey || e.altKey || e.shiftKey;
      if (d === '0' && opp) return;                 // Ctrl+0 = the browser's zoom reset
      e.preventDefault(); viewFrom(KEY_CAM[d][opp ? 1 : 0]); return;
    }
    if (e.ctrlKey || e.altKey) return;
    const k = (e.key || '').toLowerCase();
    if (k === 'p') cycleFloor();
    else if (k === 's') cycleStyle(e.shiftKey ? -1 : 1);
    else if (k === 'v') openPanel();
    else if (k === 'escape' && panel.classList.contains('open')) openPanel(false);
  });

  sync();
  return {
    get state() { return { ...state }; },
    set, sync, viewFrom, cycleFloor, cycleStyle, openPanel,
    // the hash part, only when the look differs from the default
    hashParts() { const s = formatVista(state, VISTA_VIEW); return s ? ['vista=' + s] : []; },
    // after a projection change from outside (O key, a note's camera)
    projectionChanged() { sync(); },
  };
}

const esc = s => String(s ?? '').replace(/[&<>"]/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[ch]));
