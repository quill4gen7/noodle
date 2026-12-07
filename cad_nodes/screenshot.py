"""Render the live viewport to a PNG — the agent's eyes.

Why this exists: numbers do not catch everything. The Thread node shipped with a
correct volume (1922mm3), a watertight mesh, exact major diameter and 237 green
tests — and no thread on the bolt at all, because the example wired a shank as
fat as the nominal diameter and the union filled every groove. Nothing in the
API could have reported that. A picture reported it immediately.

So the renderer is **the real viewer**, not a second one. This drives headless
Chromium over the actual `/nodes` page: same `viewer.js`, same materials,
finishes, selective bloom, same camera code. What the agent sees is what the
user sees — which is the entire point, and the reason a numpy rasterizer was
rejected: it would be a second renderer, free to drift from the first, and blind
to exactly the things (glass, emissive, rainbow, bloom) most recently worked on.

No GPU needed: verified pixel-identical under SwiftShader with `--disable-gpu`.
One can be used when there is one — see `NOODLE_BROWSER_GPU` below.

The browser is kept WARM, like the execution worker, because the cost is all in
the launch and none in the frame. But the page is FROZEN between shots: it is
the real editor, whose animate loop redraws the viewport 60 times a second
forever, and on SwiftShader every one of those frames is software rasterised.
Measured, the hard way: a page left warm after one shot held ~11 cores
(gpu-process at 1076% CPU) for ten hours with nobody looking at it.
"""

from __future__ import annotations

import asyncio
import os
from typing import Optional

from .vista import parse_vista

# Camera presets, as (azimuth, elevation) in degrees. Azimuth is measured in the
# XY plane from +X; elevation from that plane. The scene is Z-up (CAD), so the
# poles are top/bottom rather than the graphics convention.
VIEWS = {
    # Front-RIGHT-top, the CAD convention, and the elevation is the true
    # isometric atan(1/sqrt2). This matters more than it looks: with a positive
    # azimuth the camera sits BEHIND anything modelled facing front, and every
    # default screenshot comes back with its lettering mirrored — which is
    # exactly what the first version did.
    "iso": (-45.0, 35.264),
    "front": (-90.0, 0.0),
    "back": (90.0, 0.0),
    "right": (0.0, 0.0),
    "left": (180.0, 0.0),
    "top": (-90.0, 89.9),          # not 90: straight down leaves `up` undefined
    "bottom": (-90.0, -89.9),
}

_BASE_URL = os.environ.get("NOODLE_BASE_URL", "http://127.0.0.1:8090")

# Launch flags. --no-sandbox because the container runs unprivileged as uid 1000;
# --disable-dev-shm-usage because Docker's default /dev/shm is 64MB and Chromium
# will crash on a large canvas; the SwiftShader pair because there is no GPU.
# Only the headless shell is installed (the full browser is 549MB we never open
# a window with), so the channel is named rather than left to playwright's
# implicit pick. It does WebGL2 through SwiftShader.
_CHANNEL = os.environ.get("NOODLE_BROWSER_CHANNEL", "chromium-headless-shell")

_BASE_ARGS = ["--no-sandbox", "--disable-dev-shm-usage"]
_SWIFTSHADER = ["--disable-gpu", "--use-gl=swiftshader", "--enable-unsafe-swiftshader"]

# NOODLE_BROWSER_GPU picks a hardware backend instead: "vulkan" (ANGLE on
# Vulkan) or "gl" (ANGLE on EGL). Empty = SwiftShader, which runs anywhere. The
# container must be given the GPU AND the vendor's ICD/EGL manifests — see
# docker-compose.gpu.yml; without them Chromium quietly falls back to
# SwiftShader, so a wrong setup costs speed, never a picture.
_GPU = os.environ.get("NOODLE_BROWSER_GPU", "").strip().lower()
_GPU_ARGS = {
    "vulkan": ["--use-angle=vulkan", "--enable-features=Vulkan",
               "--ignore-gpu-blocklist"],
    "gl": ["--use-gl=angle", "--use-angle=gl-egl", "--ignore-gpu-blocklist"],
}
_ARGS = _BASE_ARGS + _GPU_ARGS.get(_GPU, _SWIFTSHADER)

_lock = asyncio.Lock()
_pw = None
_browser = None
_page = None
_cdp = None                    # CDP session on _page, for freezing it between shots
_page_key: tuple = ()          # (scale, hq) — a change means a fresh page
# graph_id -> graph.json mtime when the warm page last loaded it. The page is
# only re-navigated when the URL changes, which silently returns a STALE picture
# after the graph is edited: an agent that changes a graph and shoots it with
# run=0 would be handed the geometry it had before the edit, with nothing to say
# so. Reloading unconditionally would cost a navigation on every extra camera
# angle, so the mtime decides.
_loaded_mtime: dict = {}


def _graph_mtime(graph_id: str) -> float:
    try:
        import pathlib

        from .store import DEFAULT_ROOT

        return (pathlib.Path(DEFAULT_ROOT) / graph_id / "graph.json").stat().st_mtime
    except Exception:
        return -1.0        # unknown: reload rather than risk a stale picture


class ScreenshotUnavailable(RuntimeError):
    """Playwright or its browser is missing — a deployment problem, not a bug."""


async def _freeze(page, frozen: bool) -> None:
    """Freeze or thaw the warm page.

    A frozen page runs no JavaScript at all — no requestAnimationFrame, no
    timers, so neither the viewer's 60fps loop nor the editor's health/log
    polling — yet keeps its DOM, scene and loaded graph, so the next shot is
    still warm (thawing takes ~3ms).

    It is a debugger pause, and that is not the obvious tool: CDP's own
    `Page.setWebLifecycleState {state: "frozen"}` answers OK and then freezes
    nothing, because Chromium only freezes HIDDEN pages and a headless page is
    always visible (measured: the rAF loop kept ticking at 60fps). The debugger
    is enabled only while frozen, so a stray `debugger;` in page code cannot
    stall a shot. Returns False when CDP failed: a page that cannot be thawed
    must be replaced, never shot."""
    global _cdp
    try:
        if _cdp is None:
            _cdp = await page.context.new_cdp_session(page)
        if frozen:
            await _cdp.send("Debugger.enable")
            await _cdp.send("Debugger.pause")
        else:
            await _cdp.send("Debugger.disable")    # resumes, and lets go
        return True
    except Exception:
        _cdp = None
        return False


async def _drop_page() -> None:
    global _page, _cdp
    try:
        if _page is not None and not _page.is_closed():
            await _page.close()
    except Exception:
        pass
    _page = _cdp = None


async def _ensure_page(scale: int, hq: bool, width: int, height: int):
    global _pw, _browser, _page, _page_key, _cdp
    try:
        from playwright.async_api import async_playwright
    except ImportError as e:                       # pragma: no cover - deploy path
        raise ScreenshotUnavailable(
            "playwright is not installed — screenshots need it plus a Chromium "
            "build (`pip install playwright && playwright install chromium`)."
        ) from e

    if _browser is None or not _browser.is_connected():
        if _pw is None:
            _pw = await async_playwright().start()
        try:
            _browser = await _pw.chromium.launch(
                channel=_CHANNEL, args=_ARGS)
        except Exception as e:                     # pragma: no cover - deploy path
            raise ScreenshotUnavailable(
                "could not launch Chromium (%s). Run `playwright install "
                "chromium-headless-shell` in the image." % e) from e
        _page = None

    key = (scale, hq)
    if (_page is not None and not _page.is_closed() and key == _page_key
            and not await _freeze(_page, False)):   # parked by the last shot
        await _page.close()                         # stuck paused: start over
    if _page is None or _page.is_closed() or key != _page_key:
        if _page is not None and not _page.is_closed():
            await _page.close()
        _cdp = None
        _page = await _browser.new_page(
            viewport={"width": width, "height": height},
            device_scale_factor=scale)
        # The HQ path is read from localStorage at boot, so it has to be set
        # before the page script runs — not toggled afterwards.
        #
        # __noodleShot marks this page as NOT a user: the editor saves a
        # workflow thumbnail from its own canvas on every save, and this page
        # saves too (runGraph does) — without the flag every agent screenshot
        # would overwrite the user's thumbnail with whatever angle the agent
        # asked for.
        await _page.add_init_script(
            "window.__noodleShot = true;"
            "localStorage.setItem('noodle:settings:hqRender', %r);"
            % ("1" if hq else "0"))
        await _page.add_init_script(_SHOT_LAYOUT)
        _page_key = key
    else:
        await _page.set_viewport_size({"width": width, "height": height})
    return _page


# The shot page shows the 3D viewport ALONE, filling the window. Two bugs were
# one cause: the page is the real editor, and the editor lays itself out for a
# human. (1) At width <= 800 it switches to the phone layout — one pane at a
# time, the GRAPH pane by default — so the viewport canvas was display:none and
# every shot narrower than 801px spent its 30s waiting for "element is not
# visible" and came back a 502 (measured: 900 → 200 in 3s, 800 and 700 → 502,
# with or without node/isolate, which is what it was first blamed on). (2) On a
# desktop width the viewport is only the right half under a toolbar, so a
# requested 900x600 came back 944x614 at scale 2, i.e. ~472x307 — the size an
# agent asked for was never the size it got. Hiding everything but the viewport
# fixes both, on the shot page only: no human ever sees it.
_SHOT_LAYOUT = """
(() => {
  // .app is a grid whose rows are toolbar / workspace / statusbar: with those two
  // hidden the workspace lands in the first row and gets ITS height (measured:
  // 600 requested, 307 drawn). So no grid at all, and an explicit height.
  const css = `.app{display:block !important;height:100vh !important}
    .toolbar,.statusbar,.mtabs,.graph-pane,.split,.panel,#sel-toolbar,.sys-banner{display:none !important}
    .workspace{display:flex !important;flex-direction:row !important;height:100vh !important}
    .right-pane{display:flex !important;flex:1 1 auto !important;width:100% !important;min-width:0 !important}
    .viewer-wrap{display:block !important;flex:1 1 auto !important;border:0 !important}`;
  const put = () => {
    if (document.getElementById('__noodle_shot_layout__')) return true;
    const root = document.head || document.documentElement;
    if (!root) return false;
    const st = document.createElement('style');
    st.id = '__noodle_shot_layout__'; st.textContent = css;
    root.appendChild(st);
    return true;
  };
  if (!put()) document.addEventListener('DOMContentLoaded', put);
})();
"""

# The camera work happens in the page because that is where the real viewer is:
# frame() already knows how to fit the shown geometry without moving the eye.
_CAMERA_JS = """
([azim, elev, zoom, nodeId, isolate]) => {
  const v = window._noodle.viewer, THREE = window._noodle.THREE;
  let framed = null;
  if (nodeId) {
    v.previewGroup.traverse(o => {
      if (!framed && o.userData && o.userData.nodeId === nodeId) framed = o;
    });
    if (!framed) return {error: 'no preview for node ' + nodeId};
    if (isolate) v.previewGroup.children.forEach(c => {
      c.visible = (c === framed || c.getObjectById(framed.id) != null);
    });
  }
  v.frame();
  const box = new THREE.Box3();
  box.setFromObject(framed || v.previewGroup);
  if (box.isEmpty()) return {error: 'nothing to frame'};
  const tgt = new THREE.Vector3(); box.getCenter(tgt);
  const size = new THREE.Vector3(); box.getSize(size);
  const md = Math.max(size.x, size.y, size.z) || 10;
  const d = md * 2.0 * zoom;
  const a = azim * Math.PI / 180, e = elev * Math.PI / 180;
  v.camera.up.set(0, 0, 1);                       // Z-up CAD scene
  v.controls.target.copy(tgt);
  v.camera.position.set(tgt.x + d * Math.cos(e) * Math.cos(a),
                        tgt.y + d * Math.cos(e) * Math.sin(a),
                        tgt.z + d * Math.sin(e));
  v.camera.lookAt(tgt);
  if (v.camera.isOrthographicCamera) { v.camera.zoom = 1 / zoom; }
  v.camera.updateProjectionMatrix();
  v.controls.update();
  return {size: [size.x, size.y, size.z]};
}
"""

# Where things land on the picture: world points -> CSS pixels of the canvas
# (the screenshot is the canvas at `scale`), plus the camera itself, so a
# caption can say exactly where the eye was.
_PROBE_JS = """
([pts]) => {
  const v = window._noodle.viewer, THREE = window._noodle.THREE;
  const c = document.getElementById('viewer-canvas');
  const r = c.getBoundingClientRect();
  v.camera.updateMatrixWorld(); v.camera.updateProjectionMatrix();
  const P = (x, y, z) => {
    const q = new THREE.Vector3(x, y, z).project(v.camera);
    return [ (q.x + 1) / 2 * r.width, (1 - q.y) / 2 * r.height, q.z ];
  };
  const t = v.controls.target;
  const L = v.camera.position.distanceTo(t) * 0.12;
  const o = P(t.x, t.y, t.z);
  const ax = [[L,0,0],[0,L,0],[0,0,L]].map(d => {
    const q = P(t.x + d[0], t.y + d[1], t.z + d[2]);
    return [q[0] - o[0], q[1] - o[1]];
  });
  const cam = v.camera;
  return {
    px: pts.map(p => P(p[0], p[1], p[2])),
    axes: {x: ax[0], y: ax[1], z: ax[2]},
    canvas: [r.width, r.height],
    camera: {position: cam.position.toArray().map(n => +n.toFixed(3)),
             target: [t.x, t.y, t.z].map(n => +n.toFixed(3)),
             up: cam.up.toArray(),
             projection: cam.isOrthographicCamera ? 'ortho' : 'persp',
             fov: cam.isOrthographicCamera ? null : cam.fov,
             distance: +cam.position.distanceTo(t).toFixed(3)},
  };
}
"""

# 👁 Vista on the shot page (PLAN_VIEW_VISTA F3). `v` is the parsed dict
# (cad_nodes/vista.py) or null. Cleared first, so the vista is exactly the one
# asked for — /view's default plus these keys — never the previous shot's.
_VISTA_JS = """
(v) => {
  const vw = window._noodle.viewer;
  if (vw.getVista()) vw.clearVista();
  if (v) vw.setVista(v);
  return vw.getVista();
}
"""

_HIDE_CHROME = """
() => {
  const s = document.createElement('style');
  s.id = '__noodle_shot__';
  s.textContent = '.viewer-wrap > *:not(canvas){display:none !important}';
  document.head.appendChild(s);
}
"""


def plan(view: str = "iso", azim: Optional[float] = None,
         elev: Optional[float] = None, zoom: float = 1.0, width: int = 900,
         height: int = 700, scale: int = 2, vista: Optional[str] = None) -> dict:
    """Resolve and clamp the camera request. Pure, and separate from render()
    so the bounds are testable without a browser in the room: an agent picking
    width=100000 should get a clamped picture, not an out-of-memory browser.
    `vista` (👁 Vista, e.g. 'clean,light,none') is validated here too — an
    unknown token is a ValueError (a 400) before Chromium is touched; None/''
    means the editor's own look (grid at Z=0, axes, origin)."""
    if view and view not in VIEWS and (azim is None or elev is None):
        raise ValueError("unknown view %r — pick one of %s, or give azim+elev"
                         % (view, ", ".join(sorted(VIEWS))))
    a, e = VIEWS.get(view, VIEWS["iso"])
    if azim is not None:
        a = float(azim)
    if elev is not None:
        e = float(elev)
    return {"azim": a, "elev": e,
            "zoom": max(0.05, min(float(zoom), 20.0)),
            "width": max(64, min(int(width), 4000)),
            "height": max(64, min(int(height), 4000)),
            "scale": max(1, min(int(scale), 4)),
            "vista": parse_vista(vista)}


async def render(graph_id: str, *, view: str = "iso",
                 azim: Optional[float] = None, elev: Optional[float] = None,
                 zoom: float = 1.0, width: int = 900, height: int = 700,
                 projection: str = "", node: str = "", isolate: bool = False,
                 hq: bool = True, chrome: bool = False, run: bool = True,
                 scale: int = 2, base_url: str = "",
                 probe: Optional[list] = None, vista: Optional[str] = None,
                 timeout: float = 90.0) -> tuple[bytes, dict]:
    """Screenshot `graph_id`'s viewport. Returns (png_bytes, meta).

    `probe` = [[x, y, z], ...] world points to project onto the picture: meta
    then carries `probe_px` ([u, v, depth] in CSS pixels of the shot, depth
    -1..1 in front of the camera) — how the lens draws a section ON the part.
    meta always carries `camera` (position, target, up, fov, projection) and
    `axes_px`, the screen directions of +X/+Y/+Z from the target.

    `meta` reports what actually happened — notably whether the graph was
    re-executed, since `run=False` falls back to running when the viewport has
    nothing on it rather than handing back an empty frame.
    """
    p = plan(view, azim, elev, zoom, width, height, scale, vista)
    a, e, zoom = p["azim"], p["elev"], p["zoom"]
    width, height, scale = p["width"], p["height"], p["scale"]
    base = (base_url or _BASE_URL).rstrip("/")
    ms = int(timeout * 1000)

    async with _lock:                    # one shared page: shots are serialised
        page = await _ensure_page(scale, hq, width, height)
        shot = False
        try:
            url = f"{base}/nodes?p={graph_id}"
            mtime = _graph_mtime(graph_id)
            stale = mtime < 0 or _loaded_mtime.get(graph_id) != mtime
            if page.url.split("#")[0] != url:
                await page.goto(url, timeout=ms)
            elif stale:
                # Re-read the edited graph WITHOUT navigating: the editor guards
                # `beforeunload` while the doc is dirty, and a reload stalls on it
                # until the element screenshot times out. openGraph re-reads from the
                # server, which is all this needs.
                await page.evaluate("(n) => window.openGraph(n)", graph_id)
                await page.wait_for_timeout(400)
            await page.wait_for_function(
                "() => window._noodle && window._noodle.viewer && window._noodle.lgraph"
                " && window._noodle.lgraph._nodes.length > 0", timeout=ms)

            # openGraph is async: running before it has settled executes an EMPTY
            # graph, and then the wait below times out with nothing to explain it.
            await page.wait_for_timeout(400)

            ran = False
            have = await page.evaluate(
                "() => window._noodle.viewer.previewGroup.children.length")
            # `stale` forces a run: the previews still on screen were computed from
            # the graph as it was BEFORE the edit, and handing those back is exactly
            # the silent lie this whole path exists to avoid.
            if run or not have or stale:
                ran = True
                await page.evaluate("() => window.runGraph()")
                await page.wait_for_function(
                    "() => window._noodle.viewer.previewGroup.children.length > 0",
                    timeout=ms)
                await page.wait_for_timeout(250)

            # Record the mtime AFTER the run, not before: runGraph() saves the graph
            # first, so noting it earlier leaves every later shot looking stale and
            # re-running forever — the warm page would never be reused again.
            _loaded_mtime[graph_id] = _graph_mtime(graph_id)

            # the viewer sized itself before the shot layout (or a new viewport
            # size) took effect: re-measure before framing, or the aspect is wrong
            await page.evaluate("() => window.dispatchEvent(new Event('resize'))")
            await page.wait_for_timeout(100)

            if projection in ("persp", "ortho"):
                await page.evaluate("(m) => window._noodle.viewer.setProjection(m)",
                                    projection)
            info = await page.evaluate(_CAMERA_JS, [a, e, zoom, node or None, isolate])
            if isinstance(info, dict) and info.get("error"):
                raise ValueError(info["error"])
            # 👁 Vista: EVERY shot sets it, absent included — the page is warm
            # and reused, so a shot without `vista` must not inherit the last
            # shot's (it goes back to the editor's own look). After the camera,
            # so an `isolate`d shot's floor stands under the isolated node only.
            await page.evaluate(_VISTA_JS, p["vista"])
            if not chrome:
                await page.evaluate(_HIDE_CHROME)
            await page.wait_for_timeout(200)           # let a frame land

            cam = await page.evaluate(_PROBE_JS, [probe or []])

            png = await page.locator("#viewer-canvas").screenshot()

            if not chrome:                             # leave the page as we found it
                await page.evaluate(
                    "() => { const s = document.getElementById('__noodle_shot__');"
                    " if (s) s.remove(); }")
            if isolate:
                await page.evaluate(
                    "() => window._noodle.viewer.previewGroup.children"
                    ".forEach(c => c.visible = true)")
            shot = True
        finally:
            # Park the page: left running, the editor redraws the viewport
            # forever (see module docstring). A FAILED shot drops it instead —
            # it may be half booted (a load that timed out), and reusing it
            # failed every later shot with "reading 'clear'" until a restart.
            if shot:
                await _freeze(page, True)
            else:
                await _drop_page()

    meta = {"graph": graph_id, "view": view, "azim": a, "elev": e, "zoom": zoom,
            "width": width, "height": height, "scale": scale, "ran": ran,
            "bytes": len(png), "vista": p["vista"]}
    if isinstance(info, dict) and info.get("size"):
        meta["size_mm"] = [round(v, 3) for v in info["size"]]
    if isinstance(cam, dict):
        meta["camera"] = cam.get("camera")
        meta["axes_px"] = cam.get("axes")
        meta["canvas_css"] = cam.get("canvas")
        if probe:
            meta["probe_px"] = cam.get("px")
    return png, meta


async def render_html(html: str, width: int = 1600, height: int = 900,
                      scale: int = 1, timeout: float = 60.0) -> bytes:
    """Rasterise a self-contained HTML page (inline SVG / data: images) with
    the same warm Chromium the shots use — the montage engine of the lens and
    the multi-view sheet, so the container needs no image library. The whole
    page is captured (full_page), `width` is the layout width."""
    async with _lock:
        if _browser is None or not _browser.is_connected():
            await _ensure_page(2, True, 900, 700)      # boots the browser
        page = await _browser.new_page(
            viewport={"width": int(width), "height": int(height)},
            device_scale_factor=max(1, min(int(scale), 3)))
        try:
            await page.set_content(html, timeout=int(timeout * 1000))
            await page.wait_for_load_state("load")
            return await page.screenshot(full_page=True, type="png")
        finally:
            await page.close()


async def shutdown() -> None:
    """Drop the warm browser (server shutdown, or to reclaim its ~100MB)."""
    global _pw, _browser, _page, _page_key, _cdp
    try:
        if _browser is not None and _browser.is_connected():
            await _browser.close()
    finally:
        _browser = _page = _cdp = None
        _page_key = ()
    if _pw is not None:
        try:
            await _pw.stop()
        finally:
            _pw = None
