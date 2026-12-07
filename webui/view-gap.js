// ⌇ Gioco — the clearance chart under the /view timeline (PLAN_MECHANISM §6).
//
// A Mechanism measures, per pair of bodies and per checked frame, how far apart
// they are (`_mechanism` → plan.clearance on its first body, see transpiler):
// the gap in mm, MINUS the depth while they overlap, 0 for an expected contact
// touching, null when farther apart than the window (1 mm, or 3× a declared
// clearance). This draws those curves against the same 0..1 the timeline uses,
// so a clash is a red dip you can SEE coming and click to stop the part right
// there — the print-in-place question "where is it tightest?" answered by
// looking, not by reading a report.
//
//  - the cursor is the track's own t: poseTrack() calls draw()
//  - press / drag on the chart = scrub (the timeline pauses); near the first
//    contact marker (±8 px) it snaps to it exactly — the bisected instant
//  - a legend entry seeks to that pair's tightest point (its peak overlap, or
//    its minimum gap) and highlights its curve
//  - declared clearances draw their threshold dashed in the pair's colour
//  - pairs the report does not count (already overlapping at the start) are dim

const CSS = `
  #tl-gap{display:none;flex-basis:100%;order:-1;flex-direction:column;gap:3px;
    border-bottom:1px solid var(--border);padding-bottom:5px;margin-bottom:2px;}
  #tl.gap{flex-wrap:wrap;}
  #tl.gap #tl-gap{display:flex;}
  #tl-gap canvas{width:100%;height:110px;display:block;touch-action:none;cursor:crosshair;
    background:var(--bg-1);border-radius:6px;}
  #tl-gap .lg{display:flex;flex-wrap:wrap;gap:4px 10px;font:11px var(--mono);color:var(--text-dim);
    max-height:58px;overflow-y:auto;overscroll-behavior:contain;}
  #tl-gap .lg.all{max-height:30vh;}
  #tl-gap .lg .more{color:var(--text);text-decoration:underline dotted;}
  #tl-gap .lg span{cursor:pointer;white-space:nowrap;}
  #tl-gap .lg span.on{color:var(--text);}
  #tl-gap .lg i{display:inline-block;width:10px;height:3px;border-radius:2px;margin-right:4px;vertical-align:middle;}
  #tl-gap .lg b{font-weight:normal;color:var(--text);}
  #tl-gap .lg .bad b{color:var(--accent);}
  #tl.gap #tl-gapb{border-color:var(--accent);color:var(--accent);}
  @media (max-width:760px){
    #tl-gap canvas{height:72px;}
    #tl.min #tl-gap,#tl.min #tl-gapb{display:none !important;}
  }
`;
// on a phone the player already covers half the part: the chart starts closed
export const LEGEND_MIN = 6;   // pairs listed by default when there are more
export const NARROW = () => window.matchMedia('(max-width:760px)').matches;
const COLORS = ['#4cc9f0', '#f59e0b', '#2dd4a0', '#c084fc', '#f472b6', '#a3e635', '#fb923c'];
const RED = '#e94560';

const fmt = v => v == null ? '> fin.' : (v < 0 ? `−${(-v).toFixed(3)} dentro` : `${v.toFixed(3)} mm`);

// value of a series at normalised time t (nearest checked frame)
export function valueAt(times, d, t) {
  if (!times.length) return null;
  let lo = 0, hi = times.length - 1;
  while (hi - lo > 1) { const m = (lo + hi) >> 1; if (times[m] <= t) lo = m; else hi = m; }
  return (Math.abs(times[hi] - t) < Math.abs(t - times[lo])) ? d[hi] : d[lo];
}

// the y range: up to the widest window (the farthest a gap is measured), down
// to the deepest overlap — but an overlap of 40 mm must not flatten every
// sub-millimetre gap into the axis, so the bottom is capped at 2× the top
export function yRange(clr) {
  let top = 0.5, bot = 0;
  for (const p of clr.pairs) {
    top = Math.max(top, Math.min(p.win || 1, 3));
    for (const v of p.d) if (v != null && v < bot) bot = v;
  }
  // an overlap gets at least a third of the height, or a 0.4 mm clash under a
  // 1 mm window is a hairline; none = a thin band, so 0 is still an axis
  bot = bot < 0 ? Math.max(Math.min(bot, -0.5 * top), -2 * top) : -0.12 * top;
  return { top, bot };
}

export function initGapChart({ tl, before, clr, getT, seek, onToggle }) {
  if (!document.getElementById('view-gap-css')) {
    const st = document.createElement('style'); st.id = 'view-gap-css'; st.textContent = CSS;
    document.head.appendChild(st);
  }
  const box = document.createElement('div'); box.id = 'tl-gap';
  box.innerHTML = '<canvas aria-label="Gioco tra i pezzi lungo il movimento"></canvas><div class="lg"></div>';
  tl.insertBefore(box, tl.firstChild);
  const btn = document.createElement('button');
  btn.className = 'btn'; btn.id = 'tl-gapb'; btn.textContent = '⌇ Gioco';
  btn.title = 'Il gioco tra i pezzi lungo il movimento: sotto lo zero si compenetrano';
  before.before(btn);
  const cv = box.querySelector('canvas'), lg = box.querySelector('.lg');
  const { times, pairs } = clr;
  const { top, bot } = yRange(clr);
  let focus = -1;

  const X = (t, w) => 6 + t * (w - 12);
  const Y = (v, h) => 4 + (top - Math.min(Math.max(v, bot), top)) / (top - bot) * (h - 8);

  // A Mechanism with many parts has dozens of pairs (iphone-duo-replica/g12: 90+),
  // and a legend of all of them grew over the whole viewport. By default it lists
  // only what matters — pairs out of spec, the focused one, and the LEGEND_MIN
  // tightest at this t — with «+N altre» to see the rest (still height-capped).
  let showAll = false;
  function legend() {
    lg.innerHTML = '';
    const t = getT();
    let keep = null;
    if (!showAll && pairs.length > LEGEND_MIN) {
      const val = pairs.map((p, i) => [valueAt(times, p.d, t), i]);
      const tight = val.filter(([v]) => v != null).sort((a, b) => a[0] - b[0]).slice(0, LEGEND_MIN).map(x => x[1]);
      keep = new Set(tight);
      pairs.forEach((p, i) => { if (p.counted || p.fail || i === focus) keep.add(i); });
    }
    lg.classList.toggle('all', showAll);
    pairs.forEach((p, i) => {
      if (keep && !keep.has(i)) return;
      const v = valueAt(times, p.d, t);
      const sp = document.createElement('span');
      const bad = p.counted || p.fail;
      sp.className = (focus === i ? 'on ' : '') + (bad ? 'bad' : '');
      const col = p.counted ? RED : COLORS[i % COLORS.length];
      const rule = p.mode === 'clearance' ? ` ≥${p.gap}` : p.mode === 'expected' ? ' (contatto)' : '';
      sp.innerHTML = `<i style="background:${col};opacity:${p.rest && !p.counted ? .45 : 1}"></i>${p.a} × ${p.b}${rule}: <b>${fmt(v)}</b>`;
      sp.title = 'Vai al punto più stretto' + (p.peak ? ` (picco ${p.peak[2].toFixed(2)} mm³)` : p.min ? ` (${p.min[1].toFixed(3)} mm)` : '');
      sp.onclick = () => {
        focus = focus === i ? -1 : i;
        const at = p.peak ? p.peak[0] : p.min ? p.min[0] : null;
        if (at != null && focus === i) seek(at); else draw();
      };
      lg.appendChild(sp);
    });
    if (pairs.length > LEGEND_MIN && (showAll || keep.size < pairs.length)) {
      const m = document.createElement('span'); m.className = 'more';
      m.textContent = showAll ? 'solo le più strette' : `+${pairs.length - keep.size} altre`;
      m.onclick = () => { showAll = !showAll; legend(); };
      lg.appendChild(m);
    }
  }

  function draw() {
    if (!box.offsetParent) return;
    const r = cv.getBoundingClientRect(), dpr = Math.min(window.devicePixelRatio || 1, 2);
    const w = r.width, h = r.height;
    if (cv.width !== Math.round(w * dpr)) { cv.width = Math.round(w * dpr); cv.height = Math.round(h * dpr); }
    const g = cv.getContext('2d');
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    g.clearRect(0, 0, w, h);
    // the red band below zero: inside each other
    g.fillStyle = 'rgba(233,69,96,.08)';
    g.fillRect(0, Y(0, h), w, h - Y(0, h));
    g.strokeStyle = 'rgba(197,205,216,.35)'; g.lineWidth = 1;
    g.beginPath(); g.moveTo(0, Y(0, h)); g.lineTo(w, Y(0, h)); g.stroke();
    g.fillStyle = 'rgba(197,205,216,.5)'; g.font = '10px monospace';
    g.fillText(`${top.toFixed(top < 1 ? 2 : 1)} mm`, 4, 11);
    g.fillText('0', 4, Y(0, h) - 2);
    pairs.forEach((p, i) => {
      const col = p.counted ? RED : COLORS[i % COLORS.length];
      const dim = (focus >= 0 && focus !== i) || (p.rest && !p.counted);
      g.globalAlpha = dim ? 0.3 : 1;
      if (p.mode === 'clearance' && p.gap > 0) {
        g.setLineDash([4, 3]); g.strokeStyle = col; g.lineWidth = 1;
        g.beginPath(); g.moveTo(0, Y(p.gap, h)); g.lineTo(w, Y(p.gap, h)); g.stroke();
        g.setLineDash([]);
      }
      g.strokeStyle = col; g.lineWidth = focus === i ? 2.5 : 1.6;
      g.beginPath();
      let pen = false;
      for (let k = 0; k < times.length; k++) {
        const v = p.d[k];
        if (v == null) { pen = false; continue; }
        const x = X(times[k], w), y = Y(v, h);
        if (pen) g.lineTo(x, y); else g.moveTo(x, y);
        pen = true;
      }
      g.stroke();
      // overlap frames of a counted pair: red ticks on the axis
      if (p.counted) {
        g.fillStyle = RED;
        for (let k = 0; k < times.length; k++)
          if (p.d[k] != null && p.d[k] < 0) g.fillRect(X(times[k], w) - 1, Y(0, h), 2, 4);
      }
      g.globalAlpha = 1;
    });
    if (clr.first) {                              // the bisected first contact
      const x = X(clr.first.t, w);
      g.strokeStyle = RED; g.lineWidth = 1.5;
      g.beginPath(); g.moveTo(x, 2); g.lineTo(x, h - 2); g.stroke();
      g.fillStyle = RED; g.font = 'bold 10px monospace';
      g.fillText('1° contatto', Math.min(x + 3, w - 66), h - 5);
    }
    const xt = X(getT(), w);                      // the cursor
    g.strokeStyle = 'rgba(255,255,255,.85)'; g.lineWidth = 1;
    g.beginPath(); g.moveTo(xt, 0); g.lineTo(xt, h); g.stroke();
    legend();
  }

  // press / drag = scrub; near the first-contact marker it snaps onto it
  let dragging = false;
  const tOf = e => {
    const r = cv.getBoundingClientRect();
    let t = Math.min(Math.max((e.clientX - r.left - 6) / (r.width - 12), 0), 1);
    if (clr.first && Math.abs(X(clr.first.t, r.width) - (e.clientX - r.left)) <= 8) t = clr.first.t;
    return t;
  };
  cv.addEventListener('pointerdown', e => { dragging = true; cv.setPointerCapture(e.pointerId); seek(tOf(e), true); });
  cv.addEventListener('pointermove', e => { if (dragging) seek(tOf(e), true); });
  const up = () => { if (dragging) { dragging = false; seek(null); } };
  cv.addEventListener('pointerup', up); cv.addEventListener('pointercancel', up);

  const show = on => { tl.classList.toggle('gap', on); draw(); };
  btn.onclick = () => { show(!tl.classList.contains('gap')); onToggle && onToggle(); };
  new ResizeObserver(() => draw()).observe(cv);
  return { draw, show, box, btn };
}
