"""👁 Vista in /view (PLAN_VIEW_VISTA, phase F1) — what is pinned here without a
browser: the look lives in viewer.js (one renderer), the editor keeps its own
look until it asks for a Vista, every thumbnail draws with the DEFAULT look,
the floor is never a raycast target, Persp/Ortho left the pieces' bar, the
`vista=` hash key does not collide, and the keys stay out of ✎ Disegna's way.
The pure grammar and the floor plan run in node: tests/ui/view-vista.test.cjs
(executed from here when node is on PATH)."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "webui"
VIEW = (WEB / "view.html").read_text()
VIEWER = (WEB / "viewer.js").read_text()
VISTA = (WEB / "view-vista.js").read_text()
NODES = (WEB / "nodes.html").read_text()


def _method(src, name):
    """The body of a class method `name(` in viewer.js, up to the next method."""
    start = src.index("\n  " + name + "(")
    nxt = re.search(r"\n  (?:get |async )?[_a-zA-Z]+\([^)]*\) *\{", src[start + 3:])
    return src[start: start + 3 + (nxt.start() if nxt else len(src))]


# --- the grammar, run for real ---------------------------------------------
@pytest.mark.skipif(not shutil.which("node"), reason="node not on PATH")
def test_the_vista_grammar_and_the_floor_plan_in_node():
    r = subprocess.run(["node", "--test", str(ROOT / "tests/ui/view-vista.test.cjs")],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]


def test_the_hash_key_is_new_and_written_only_when_not_default():
    # the keys /view already writes — `vista` must not be one of them
    for k in ("hide", "look", "tags", "measures", "play", "t", "mode", "tt", "tracks", "gap", "cut"):
        assert k != "vista"
    assert "ps.push(...VISTA.hashParts());" in VIEW
    hp = VISTA.split("hashParts()")[1].split("\n")[0]
    assert "formatVista(state, VISTA_VIEW)" in hp and "s ? ['vista=' + s] : []" in hp


def test_the_link_wins_over_this_device_and_a_link_is_not_remembered():
    init = VISTA.split("export function initVista")[1]
    assert "api.hashParam('vista')" in init               # read once, from HASH0
    assert "fromLink != null ? fromLink : saved" in init
    # localStorage is written by a user's change (set → remember), never at load
    load = init.split("const remember")[0]
    assert "localStorage.setItem" not in load
    assert "'noodle:view:vista'" in VISTA


# --- one renderer, and the editor untouched -------------------------------
def test_the_api_lives_in_viewer_js():
    for sig in ("getVista()", "setVista(v = {})", "refloor()",
                "viewFrom(name, { box = null, animate = true } = {})"):
        assert "\n  " + sig in VIEWER, sig
    assert "export const VISTA_VIEW = Object.freeze({ bg: 'dark', floor: 'grid', under: true, axes: false, headlight: false })" in VIEWER
    for v in ("iso", "front", "back", "left", "right", "top", "bottom"):
        assert re.search(r"\b%s: \[" % v, VIEWER), v


def test_the_editor_keeps_its_grid_axes_and_origin_until_it_asks():
    ctor = VIEWER.split("constructor(canvas")[1].split("\n  _loop()")[0]
    assert "new THREE.GridHelper(200, 40, 0x2a3346, 0x161b25)" in ctor
    assert "this._vista = null;" in ctor
    # F3: the editor asks only when its user leaves the default look, and
    # going back is clearVista() — the old path (tests/test_vista_editor_agent.py)
    assert "if (editorVistaIsLegacy(edVista)) viewer.clearVista();" in NODES
    # without a Vista the floor code does nothing
    assert "const v = this._vista;\n    if (!v) return;" in _method(VIEWER, "refloor")


def test_the_floor_is_never_a_target():
    for name in ("_setGridFloor", "_setShadowFloor"):
        assert "raycast = () => {}" in _method(VIEWER, name), name
    ctor = VIEWER.split("constructor(canvas")[1].split("\n  _loop()")[0]
    assert "origin.raycast = () => {};" in ctor


def test_the_floor_follows_what_is_shown_not_each_frame():
    assert "this.refloor();" in _method(VIEWER, "renderPreviews")
    apply = VIEW.split("function apply() {")[1].split("\n}")[0]
    assert "refloor();" in apply
    assert "viewer.floorBoxOf = () => floorBox;" in VIEW
    rf = VIEW.split("function refloor()")[1].split("\n")[0]
    assert "floorBox = motionBox();" in rf                  # the timeline's union, like framing
    tick = VIEW.split("function tick(now)")[1].split("\n}")[0]
    assert "refloor" not in tick


# --- thumbnails: write-once, so always the default look --------------------
def test_the_snapshot_draws_with_the_default_vista_and_restores_the_users():
    snap = VIEWER.split("snapshot({")[1].split("\n  }")[0]
    assert "this._applyVista({ ...VISTA_THUMB })" in snap
    assert "if (saved.vista) this._applyVista(saved.vista);" in snap
    fin = snap.split("finally")[1]
    assert "this._applyVista(saved.vista)" in fin
    assert "this._origin.visible = false;" in snap and "this._origin.visible = saved.origin;" in fin
    assert "export const VISTA_THUMB = Object.freeze({ bg: 'dark', floor: 'none'" in VIEWER


# --- the page -------------------------------------------------------------
def test_persp_ortho_left_the_pieces_bar_and_the_phone_menu():
    assert 'id="b-ortho"' not in VIEW and "b-ortho" not in VIEW
    assert 'id="m-ortho"' not in VIEW and "m-ortho" not in VIEW
    assert "else if (k === 'o') toggleOrtho();" in VIEW       # O still works
    assert "VISTA.projectionChanged()" in VIEW
    assert "['persp', 'Prospettiva'], ['ortho', 'Ortografica']" in VISTA


def test_the_keys_do_not_collide_and_stay_out_of_drawing_and_typing():
    main = VIEW.split("addEventListener('keydown', e => {")[1].split("\n});")[0]
    used = set(re.findall(r"k === '(.)'", main))
    assert not used & {"p", "v", "0", "1", "3", "7"}, used & {"p", "v", "0", "1", "3", "7"}
    keys = VISTA.split("addEventListener('keydown'")[1].split("\n  });")[0]
    assert "api.isDrawing()" in keys
    assert "'INPUT', 'SELECT', 'TEXTAREA'" in keys and "isContentEditable" in keys
    assert "isDrawing: () => drawing" in VIEW


def test_the_panel_has_rows_a_later_phase_can_extend():
    assert "export function addRow(row, before = null)" in VISTA
    ids = re.findall(r"\{ id: '(\w+)', title:", VISTA)
    assert ids == ["bg", "floor", "camera"]
    assert "↺ Predefinita" in VISTA and "set({ ...VISTA_VIEW })" in VISTA
