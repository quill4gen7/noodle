"""The memo cache across file reads and inside a CodeBlock (cad_nodes/cbmemo.py).

- a CodeBlock that reads files with open() is keyed by the CONTENT of the
  files it can reach (project assets/ + path literals), not left uncacheable;
- `uncacheable` says why a node (and what hangs below it) cannot be cached;
- a CodeBlock's section ranges each get their own memo entry: a param used
  only at the bottom leaves the top restored, and the result is the same as a
  cold run (mutated lists included).
"""
import pytest

from cad_nodes import cbmemo, store
from cad_nodes.graph import Graph
from cad_nodes.transpiler import (Transpiler, _cb_literal, _codeblock_body,
                                  parse_codeblock_params)


def _cb_graph(code, name="t", cb=None):
    return Graph.from_dict({"name": name, "nodes": [
        {"id": "cb", "type": "CodeBlock", "params": {"code": code, **({"_cb": cb} if cb else {})},
         "position": [0, 0], "preview": True},
        {"id": "fil", "type": "Fillet", "params": {"radius": 0.1}, "position": [0, 0]},
    ], "connections": [{"id": "c1", "from_node": "cb", "from_socket": "result",
                        "to_node": "fil", "to_socket": "part"}]})


def _keys(g):
    t = Transpiler(g, memo=True)
    t.run()
    return t


OPEN_CODE = "t = open('assets/a.svg').read()\nresult = Box(len(t), 1, 1)\n"


def test_open_is_keyed_by_the_files_content(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DEFAULT_ROOT", str(tmp_path))
    (tmp_path / "t" / "assets").mkdir(parents=True)
    f = tmp_path / "t" / "assets" / "a.svg"
    f.write_text("<svg/>")
    t1 = _keys(_cb_graph(OPEN_CODE))
    assert "cb" in t1.key_of and "fil" in t1.key_of and not t1.uncacheable
    assert _keys(_cb_graph(OPEN_CODE)).key_of == t1.key_of          # stable
    f.write_text("<svg><path/></svg>")
    t2 = _keys(_cb_graph(OPEN_CODE))
    assert t2.key_of["cb"] != t1.key_of["cb"]                       # file edit -> new key
    assert t2.key_of["fil"] != t1.key_of["fil"]


def test_open_without_a_project_dir_stays_uncacheable(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DEFAULT_ROOT", str(tmp_path))
    t = _keys(_cb_graph(OPEN_CODE, name="nowhere"))
    assert "cb" not in t.key_of
    assert "file" in t.uncacheable["cb"]
    assert t.uncacheable["fil"].startswith("a monte non cacheabile: cb")


def test_random_is_reported_with_its_reason():
    t = _keys(_cb_graph("import random\nresult = Box(random.random() + 1, 1, 1)\n"))
    assert "random" in t.uncacheable["cb"]
    assert t.uncacheable["fil"] == f"a monte non cacheabile: cb ({t.uncacheable['cb']})"


SEC_CODE = '''\
w = 20.0  #@param float min=5 max=40
k = 3     #@param int min=1 max=9
# ---- guscio ----
shell = Box(w, w, 10)
parts = [shell]
# ---- fori ----
for i in range(2):
    parts.append(Pos(0, 0, 10 + i * 4) * Cylinder(1, 2))
# ---- manopola ----
def manopola(n):
    return Pos(0, 0, 30) * Cylinder(n, 2)
knob = manopola(k)
parts.append(knob)
result = Compound(parts)
'''


def _tokens(code, cb):
    t = {f"in_{i}": "None" for i in range(6)}
    for d in parse_codeblock_params(code):
        t[d["name"]] = _cb_literal(cb.get(d["name"], d["default"]), d["type"])
    return t


def test_a_bottom_param_leaves_the_top_sections_keys_alone():
    body, _orig = _codeblock_body(SEC_CODE)
    a = cbmemo.plan(body, SEC_CODE, _tokens(SEC_CODE, {}))
    b = cbmemo.plan(body, SEC_CODE, _tokens(SEC_CODE, {"k": 5}))
    changed = [x["writes"] for x, y in zip(a, b, strict=True) if x["key"] != y["key"]]
    assert changed and all("knob" in w or "result" in w for w in changed)
    assert a[0]["key"] == b[0]["key"]                     # the shell is reused
    c = cbmemo.plan(body, SEC_CODE, _tokens(SEC_CODE, {"w": 30.0}))
    assert all(x["key"] != y["key"] for x, y in zip(a, c, strict=True) if x["wrap"])
    # `fori` changes `parts` in place: it is one of its writes
    assert any("parts" in x["writes"] and "shell" not in x["writes"] for x in a)


def test_nomemo_and_side_effects_opt_out():
    assert not cbmemo.enabled("#@nomemo\nresult = None")
    body, _o = _codeblock_body("a = Box(1, 1, 1)\nprint(a)\nresult = a\n")
    plan = cbmemo.plan(body, "a = Box(1, 1, 1)\nprint(a)\nresult = a\n", {})
    assert not any(c["wrap"] for c in plan if "print" in "\n".join(body[c["start"]:c["end"] + 1]))


def test_section_memo_runs_like_a_cold_run():
    """Exec the generated program twice on one shared store (as the warm worker
    does), changing only `k`: the top sections come from the store, and the
    result — a list mutated by several sections — is the cold one."""
    bd = pytest.importorskip("build123d")
    memo = {}

    def run(cb, store_):
        code = Transpiler(_cb_graph(SEC_CODE, cb=cb), memo=True).run()
        g = {"__MEMO__": store_} if store_ is not None else {}
        exec(compile(code, "<t>", "exec"), g)
        return g

    g1 = run({}, memo)
    assert g1["__cbmemo__"]["miss"] >= 2 and g1["__cbmemo__"]["hit"] == 0
    g2 = run({"k": 5}, memo)
    assert g2["__cbmemo__"]["hit"] >= 1                 # shell (and fori) restored
    cold = run({"k": 5}, None)
    v_warm = g2["__previews__"]["cb"]
    v_cold = cold["__previews__"]["cb"]
    assert isinstance(v_warm, bd.Compound)
    assert len(v_warm.solids()) == len(v_cold.solids()) == 4
    assert abs(v_warm.volume - v_cold.volume) < 1e-6
    # and once more with the first value: nothing mutated the stored list
    g3 = run({}, memo)
    assert len(g3["__previews__"]["cb"].solids()) == 4
    assert abs(g3["__previews__"]["cb"].volume - g1["__previews__"]["cb"].volume) < 1e-6


def test_error_line_maps_back_through_the_rewrite():
    pytest.importorskip("build123d")
    code = SEC_CODE.replace("Cylinder(n, 2)", "Cylinder(n, undefined_name)")
    src = Transpiler(_cb_graph(code), memo=True).run()
    g = {"__MEMO__": {}}
    exec(compile(src, "<t>", "exec"), g)
    err = g["__errors__"]["cb"]
    line = code.splitlines().index("    return Pos(0, 0, 30) * Cylinder(n, undefined_name)") + 1
    assert f"(CodeBlock line {line})" in err
