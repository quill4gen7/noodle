"""api.export_pieces — one file per body, checked, and versioned in a gen —
plus forks of graphs and cad_get_graph's grep/lines.

The export contract (fetta uses it): the overrides never reach graph.json, a
NEW gen freezes the exact graph used (overrides applied) unless an existing
gen is exported as is, and the files + manifest.json + zip land in
gens/<gN>/exports/<stamp>/.
"""
import json
import zipfile

import pytest

from cad_nodes import api
from cad_nodes.graph import Graph
from cad_nodes.store import GraphStore

CODE = '''\
w = 10.0  #@param float min=2 max=40
#@out vite: solid
#@out coppia: solid
vite = Box(w, w, 4)
coppia = Compound([Box(4, 4, 4), Pos(20, 0, 0) * Box(4, 4, 4)])
result = vite
'''


def _graph():
    return Graph.from_dict({"name": "pz", "nodes": [
        {"id": "cb", "type": "CodeBlock", "title": "Pezzi", "params": {"code": CODE},
         "position": [0, 0], "preview": True}], "connections": []})


@pytest.fixture
def store(tmp_path):
    s = GraphStore(tmp_path)
    s.save("pz", _graph())
    (tmp_path / "pz" / "assets").mkdir()
    (tmp_path / "pz" / "assets" / "a.txt").write_text("x")
    return s


def test_export_pieces_overrides_gen_and_split(store):
    pytest.importorskip("build123d")
    before = (store.dir("pz") / "graph.json").read_text()
    out = api.export_pieces(store, "pz", nodes=["cb"], overrides={"Pezzi": {"w": 20.0}},
                            label="prova", by="test")
    # the saved graph is untouched
    assert (store.dir("pz") / "graph.json").read_text() == before
    man = out["manifest"]
    assert set(man) >= {"graph", "gen", "graph_version", "overrides", "parent_gen",
                        "created", "pieces"}
    assert man["graph"] == "pz" and man["gen"] == out["gen"] == "g1"
    assert man["overrides"] == {"cb": {"w": 20.0}} and man["parent_gen"] is None
    # each named output is a piece; the compound of two boxes is split in two
    files = sorted(p["file"] for p in man["pieces"])
    assert files == ["Pezzi_coppia_1.stl", "Pezzi_coppia_2.stl", "Pezzi_vite.stl"]
    for p in man["pieces"]:
        assert set(p) >= {"file", "node", "output", "body", "checks", "bbox", "volume"}
        assert p["checks"]["watertight"] and p["checks"]["open_edges"] == 0
        assert p["checks"]["is_valid"]
    vite = next(p for p in man["pieces"] if p["output"] == "vite")
    assert abs(vite["volume"] - 20 * 20 * 4) < 1e-6                   # the override took
    # the gen froze the graph WITH the override, and says where it came from
    g = store.load_gen("pz", "g1", "graph")
    assert g["nodes"][0]["params"]["_cb"]["w"] == 20.0
    meta = store.load_gen("pz", "g1", "meta")
    assert meta["export"]["overrides"] == {"cb": {"w": 20.0}} and meta["export"]["by"] == "test"
    # files, manifest and zip are in the gen's exports folder
    d = store.dir("pz") / "gens" / "g1" / "exports" / out["export"]
    assert (d / "manifest.json").exists()
    with zipfile.ZipFile(out["zip"]) as z:
        assert set(z.namelist()) == set(files) | {"manifest.json"}
    assert api.list_gen_exports(store, "pz", "g1")[0]["export"] == out["export"]
    # the zip is also in exports/ with its index line
    idx = (store.dir("pz") / "exports" / "index.jsonl").read_text().splitlines()
    assert json.loads(idx[-1])["via"] == "pieces" and json.loads(idx[-1])["gen"] == "g1"


def test_export_from_a_gen_reuses_it_and_split_off(store):
    pytest.importorskip("build123d")
    first = api.export_pieces(store, "pz", nodes=["cb.coppia"], overrides={"cb": {"w": 12.0}})
    again = api.export_pieces(store, "pz", nodes=["cb.coppia"], gen=first["gen"],
                              split=False, fmt="3mf")
    assert again["gen"] == first["gen"] and again["manifest"]["gen_reused"]
    assert again["manifest"]["parent_gen"] == first["gen"]
    (p,) = again["manifest"]["pieces"]
    assert p["file"] == "Pezzi_coppia.3mf" and p["bodies"] == 2
    with zipfile.ZipFile(again["files"][0]) as z:                    # a real 3MF
        assert "3D/3dmodel.model" in z.namelist()
    assert len(api.list_gen_exports(store, "pz", first["gen"])) == 2
    with pytest.raises(ValueError):
        api.export_pieces(store, "pz", nodes=["cb.nope"])


def test_fork_copies_graph_assets_and_lineage(store):
    out = api.fork_graph(store, "pz", "pz-v2")
    assert out["fork_of"]["graph"] == "pz" and out["fork_of"]["gen"] is None
    assert (store.dir("pz-v2") / "assets" / "a.txt").read_text() == "x"
    assert store.load("pz-v2").name == "pz-v2"
    lin = api.graphs_with_lineage(store)
    assert "pz-v2" in lin["graphs"] and lin["forks"]["pz-v2"]["graph"] == "pz"
    g = api.get_graph_compact(store, "pz")
    assert g["forks"] == ["pz-v2"]
    assert api.get_graph_compact(store, "pz-v2")["fork_of"]["graph"] == "pz"
    with pytest.raises(ValueError):
        api.fork_graph(store, "pz", "pz-v2")                           # exists
    # saving the fork keeps its lineage
    store.save("pz-v2", store.load("pz-v2"))
    assert store.meta("pz-v2")["fork_of"]["graph"] == "pz"


def test_fork_from_a_gen(store):
    store.save_gen("pz", {"previews": {}}, {**_graph().to_dict(), "name": "pz"},
                   {"label": "x", "version": "v0"})
    out = api.fork_graph(store, "pz", "pz-g1", from_gen="g1")
    assert out["fork_of"] == {**out["fork_of"], "graph": "pz", "gen": "g1", "version": "v0"}


def test_get_graph_grep_and_lines(store):
    g = api.get_graph_compact(store, "pz", node="cb", grep="^#@out")
    code = g["nodes"][0]["params"]["code"]
    assert code["matches"] == 2 and code["text"].startswith("2: #@out vite")
    g = api.get_graph_compact(store, "pz", node="cb", lines="4-5")
    assert g["nodes"][0]["params"]["code"]["text"] == "4: vite = Box(w, w, 4)\n5: coppia = Compound([Box(4, 4, 4), Pos(20, 0, 0) * Box(4, 4, 4)])"
    assert api.get_graph_compact(store, "pz", grep="nomatch-xyz")["nodes"] == []


def test_touching_solids_are_one_piece():
    """A part modelled as several solids that touch (a thread not fused to its
    nut) is ONE piece; only detached bodies are split."""
    bd = pytest.importorskip("build123d")
    from cad_nodes.pieces import bodies_of, pieces_of
    touching = bd.Compound([bd.Box(4, 4, 4), bd.Pos(4, 0, 0) * bd.Box(4, 4, 4)])
    assert len(pieces_of(bodies_of(touching))) == 1
    apart = bd.Compound([bd.Box(4, 4, 4), bd.Pos(10, 0, 0) * bd.Box(4, 4, 4)])
    assert len(pieces_of(bodies_of(apart))) == 2


def test_legacy_export_of_a_mesh_result(tmp_path):
    """⬇ export/stl of a graph whose result is a MESH used to fail with
    "'Mesh' object has no attribute 'wrapped'" (build123d's exporter)."""
    pytest.importorskip("build123d")
    pytest.importorskip("trimesh")
    from cad_nodes.executor import export_graph
    g = Graph.from_dict({"name": "m", "nodes": [
        {"id": "b", "type": "Box", "params": {}, "position": [0, 0]},
        {"id": "m", "type": "ToMesh", "params": {}, "position": [0, 0]}],
        "connections": [{"id": "c", "from_node": "b", "from_socket": "result",
                         "to_node": "m", "to_socket": "shape"}]})
    out = export_graph(g, tmp_path, "stl")
    assert out.exists() and out.stat().st_size > 100
    with pytest.raises(RuntimeError):
        export_graph(g, tmp_path, "step")
