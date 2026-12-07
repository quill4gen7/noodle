"""👁 Vista, phase F3 (PLAN_VIEW_VISTA §5): the editor and the agent.

Pure-Python, no browser. What is pinned here:
- the `vista=` grammar on the server mirrors view-vista.js, and REJECTS what it
  does not know (the browser skips unknown tokens; an agent must be told);
- /screenshot, cad_screenshot and api.screenshot are one operation with one
  `vista` argument, validated before Chromium or the graph is touched, and the
  warm shot page has its vista RESET on every shot (absent = the editor look);
- cad_snapshot / POST snapshot put `#vista=…` on the link, not in the gen;
- the editor keeps its old look unless its user leaves it, in its own
  localStorage key, never on the headless shot page, and thumbnails stay on
  the default look.
"""

import inspect
import json
import re
from pathlib import Path

import pytest

from cad_nodes import api, screenshot
from cad_nodes.graph import Graph
from cad_nodes.store import GraphStore
from cad_nodes.vista import TOKENS, normalize_vista, parse_vista, valid_tokens

ROOT = Path(__file__).resolve().parent.parent
SERVER = (ROOT / "server.py").read_text()
MCP = (ROOT / "mcp_server.py").read_text()
NODES = (ROOT / "webui" / "nodes.html").read_text()
VIEWER = (ROOT / "webui" / "viewer.js").read_text()
VISTA_JS = (ROOT / "webui" / "view-vista.js").read_text()
HELP = (ROOT / "cad_nodes" / "AGENT_HELP.md").read_text()


# --- the grammar ------------------------------------------------------------
def test_parse_names_only_the_keys_given():
    assert parse_vista("clean,light,none") == {"style": "clean", "bg": "light", "floor": "none"}
    assert parse_vista(" Shadow , Z0 ,AXES,head,edges") == {
        "floor": "shadow", "under": False, "axes": True, "headlight": True, "edges": True}


@pytest.mark.parametrize("empty", [None, "", " , ,"])
def test_empty_means_no_vista_the_editor_look(empty):
    assert parse_vista(empty) is None
    assert normalize_vista(empty) == ""


def test_last_token_of_a_key_wins_like_the_browser():
    assert parse_vista("grid,none") == {"floor": "none"}
    assert normalize_vista("grid,Light,none,dark") == "none,dark"


def test_an_unknown_token_is_an_error_that_lists_the_valid_ones():
    with pytest.raises(ValueError) as e:
        parse_vista("clean,clear")
    msg = str(e.value)
    assert "'clear'" in msg
    for tok in valid_tokens():
        assert tok in msg


def test_not_a_string_is_an_error():
    with pytest.raises(ValueError):
        parse_vista(["clean"])


def test_the_browser_tokens_are_all_known_here():
    """view-vista.js is the grammar's home; every token it accepts must be
    accepted here with the same value (F2 adds style tokens on both sides)."""
    block = VISTA_JS.split("const VISTA_TOKENS = {")[1].split("\n};")[0]
    for key, body in re.findall(r"(\w+): \{([^}]*)\}", block):
        for tok, val in re.findall(r"(\w+): ([\w']+)", body):
            val = {"true": True, "false": False}.get(val, val.strip("'"))
            assert TOKENS[key][tok] == val, (key, tok)


def test_the_style_tokens_pass_through_for_f2():
    assert parse_vista("clay,xray,wire,real") == {"style": "real"}
    assert parse_vista("noedges") == {"edges": False}


# --- the shot: one operation, validated early, reset every time -------------
def test_plan_validates_the_vista_before_a_browser():
    assert screenshot.plan(vista="clean,none")["vista"] == {"style": "clean", "floor": "none"}
    assert screenshot.plan()["vista"] is None
    with pytest.raises(ValueError):
        screenshot.plan(vista="bogus")


def test_every_shot_sets_the_vista_even_when_absent():
    """The page is warm and reused: a shot without `vista` must go back to the
    editor look, not inherit the last shot's «clean, light»."""
    src = inspect.getsource(screenshot.render)
    assert 'await page.evaluate(_VISTA_JS, p["vista"])' in src
    assert "if " not in src.split('await page.evaluate(_VISTA_JS')[0].splitlines()[-1]
    assert "vw.clearVista()" in screenshot._VISTA_JS
    assert "if (v) vw.setVista(v);" in screenshot._VISTA_JS
    # after the camera: an isolated node's floor stands under that node
    assert src.index("_CAMERA_JS, [a, e") < src.index("_VISTA_JS, p[")
    assert "\n  clearVista() {" in VIEWER


def test_the_api_validates_before_touching_the_graph():
    src = inspect.getsource(api.screenshot)
    assert src.index('parse_vista(opts.get("vista"))') < src.index("store.save(graph_id, graph)")


def test_http_and_mcp_take_vista_and_pass_it_on():
    route = SERVER.split('@app.get("/api/graph/{name}/screenshot")')[1].split("\n@app.")[0]
    assert 'vista: str = "",' in route and "vista=vista)" in route
    tool = MCP.split("async def cad_screenshot(")[1].split("\n@mcp.tool()")[0]
    assert 'vista: str = ""' in tool and "vista=vista)" in tool
    snap_route = SERVER.split('@app.post("/api/graph/{name}/snapshot")')[1].split("\n@app.")[0]
    assert 'vista: str = ""' in snap_route and "vista=vista)" in snap_route
    snap_tool = MCP.split("def cad_snapshot(")[1].split("\n@mcp.tool()")[0]
    assert 'vista: str = ""' in snap_tool and "vista=vista)" in snap_tool


def test_the_help_documents_it():
    shots = HELP.split("## topic: screenshots")[1].split("\n## topic:")[0]
    assert "`vista`" in shots and "clean,light,none" in shots
    assert "#vista=" in HELP


# --- snapshot: the vista goes on the LINK ------------------------------------
BOX = {"id": "n1", "type": "Box", "params": {"length": 10, "width": 10, "height": 10}}
VIEW = {"previews": {"n1": {"kind": "Solid", "mesh": {
    "vertices": [[0, 0, 0], [1, 0, 0], [0, 1, 0]], "triangles": [[0, 1, 2]]}}}}


@pytest.fixture
def store(tmp_path):
    s = GraphStore(tmp_path)
    s.save("demo", Graph.from_dict({"name": "demo", "nodes": [BOX], "connections": []}))
    (s.dir("demo") / "view.json").write_text(json.dumps(VIEW))
    return s


def test_snapshot_puts_the_vista_on_the_url_hash(store):
    out = api.snapshot(store, "demo", run=False, base_url="http://h:1", vista="Clean, light,none")
    assert out["url"] == "http://h:1/view/demo/g1#vista=clean,light,none"
    assert out["vista"] == "clean,light,none"
    # a property of the link, not of the gen: the same result is reused
    again = api.snapshot(store, "demo", run=False, base_url="http://h:1")
    assert again["reused"] and again["url"] == "http://h:1/view/demo/g1"
    assert "vista" not in again
    assert "vista" not in store.load_gen("demo", "g1", "meta")


def test_snapshot_rejects_a_bad_vista_before_freezing_anything(store):
    with pytest.raises(ValueError):
        api.snapshot(store, "demo", run=False, vista="glossy")
    assert store.list_gens("demo") == []


# --- the editor ---------------------------------------------------------------
def test_the_editor_has_its_own_key_and_a_default_that_is_the_old_look():
    assert "const EDITOR_VISTA_KEY = 'noodle:editor:vista';" in NODES
    assert "localStorage.setItem('noodle:view:vista'" not in NODES
    assert ("const EDITOR_VISTA_DEFAULT = Object.freeze({floor:'z0', bg:'dark', axes:true, "
            "headlight:false, style:'real', edges:false});") in NODES
    legacy = NODES.split("function editorVistaIsLegacy(s){")[1].split("\n}")[0]
    for cond in ("s.floor==='z0'", "s.bg==='dark'", "s.axes", "!s.headlight", "s.style==='real'", "!s.edges"):
        assert cond in legacy


def test_the_default_look_runs_the_old_path():
    apply = NODES.split("function applyEditorVista(){")[1].split("\n}")[0]
    assert "if (editorVistaIsLegacy(edVista)) viewer.clearVista();" in apply
    # at boot: nothing called unless the stored choice is not the default
    assert "if (viewer && !editorVistaIsLegacy(edVista)) applyEditorVista();" in NODES
    # and a default choice is not even stored
    assert "if (editorVistaIsLegacy(edVista)) localStorage.removeItem(EDITOR_VISTA_KEY);" in NODES


def test_the_shot_page_never_reads_the_users_editor_vista():
    boot = NODES.split("try { initViewer(); }")[1].split("syncFloorButton();")[0]
    assert "if (!window.__noodleShot){ loadEditorVista();" in boot


def test_the_grid_button_is_the_floor_control_with_four_states():
    assert 'id="btn-grid" onclick="toggleGrid()" oncontextmenu="openFloorMenu(event)"' in NODES
    assert "window.toggleGrid = window.cycleFloor;" in NODES
    floors = NODES.split("const EV_FLOORS = [")[1].split("];")[0]
    assert re.findall(r"\['(\w+)'", floors) == ["z0", "under", "shadow", "none"]
    conv = NODES.split("function editorVistaToViewer(s){")[1].split("\n}")[0]
    assert "under:s.floor!=='z0'" in conv


def test_settings_and_palette_carry_the_vista():
    assert "vistaSettingsHTML()+" in NODES and "wireVistaSettings(m.ov);" in NODES
    for id_ in ("sv-style", "sv-edges", "sv-bg", "sv-floor", "sv-axes", "sv-head", "sv-reset"):
        assert f"'{id_}'" in NODES or f"#{id_}" in NODES or f"('{id_}')" in NODES, id_
    pal = NODES.split("function paletteCommands(){")[1].split("\n}")[0]
    assert "cycleFloor()" in pal and "viewFrom(k)" in pal and "openSettings('vista')" in pal


def test_the_editor_thumbnail_still_draws_the_default_look():
    """postThumb goes through viewer.snapshot(), which draws with VISTA_THUMB
    when a vista is set and hides the legacy grid/axes when not."""
    post = NODES.split("async function postThumb(){")[1].split("\n}")[0]
    assert "viewer.snapshot()" in post
    snap = VIEWER.split("snapshot({")[1].split("\n  }")[0]
    assert "this._applyVista({ ...VISTA_THUMB })" in snap
