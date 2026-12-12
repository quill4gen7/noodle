"""
Transpiler: Graph -> build123d Python source.

Primary path is *algebra mode*: a flat sequence of assignments
`__out_N = <code_template>` in topological order, with placeholders replaced by
upstream variables (inputs) and formatted parameter values.

Group nodes (BuildPart/BuildSketch) emit nested `with ... as __ctx_N:` blocks;
their children are emitted with the *builder* template, indented inside the
block.

The generated module exposes `__result__` (the shape to preview) and
`__panels__` (a dict of Panel-node values for inspection).
"""

from __future__ import annotations

import hashlib
import re

from . import catalog
from .graph import Graph
from .toposort import toposort

_PLACEHOLDER = re.compile(r"\{(\w+)(![rs])?\}")

# Invisible sentinels used only by the instrumented transpile (run(emit_map=True)).
# A parameter value that lands in the generated source is wrapped as
#   <A><span-id><SEP><literal><B>
# so that after the whole program is built we can scan the FINAL text, measure
# each value's (row, col) — immune to indentation / group nesting / fan-out
# wrapping — strip the sentinels, and emit a param<->code source map. These are
# NUL-class control chars that never occur in real Python source.
_SP_A = "\x00"
_SP_SEP = "\x1f"
_SP_B = "\x01"
_SP_RE = re.compile(_SP_A + r"(\d+)" + _SP_SEP + r"([^" + _SP_B + r"]*)" + _SP_B)

# A `#@param` annotation on a CodeBlock declaration line, e.g.
#   teeth = 12   #@param int min=6 max=40
#   mode  = "a"  #@param select=a,b,c
_CB_PARAM = re.compile(r"#@param\b(.*)$")


def _parse_annot(annot: str) -> dict:
    """Parse the `#@param ...` tail into {type?, min?, max?, step?, options?}."""
    spec: dict = {}
    for tok in annot.strip().split():
        if "=" in tok:
            key, _, val = tok.partition("=")
            key, val = key.strip(), val.strip()
            if key in ("min", "max", "step"):
                try:
                    spec[key] = float(val)
                except ValueError:
                    pass
            elif key in ("select", "options"):
                opts = [o for o in val.split(",") if o]
                if opts:
                    spec["options"] = opts
                    spec.setdefault("type", "select")
        elif tok in ("int", "float", "bool", "str", "select"):
            spec["type"] = tok
    return spec


def _parse_cb_line(line: str) -> dict | None:
    """A single `name = <literal>  #@param ...` declaration -> a param schema,
    or None. Uses `ast.literal_eval` on the RHS literal only — never `exec`."""
    import ast
    m = _CB_PARAM.search(line)
    if not m:
        return None
    code_part = line[: m.start()]
    if "=" not in code_part:
        return None
    name, _, rhs = code_part.partition("=")
    name, rhs = name.strip(), rhs.strip()
    if not name.isidentifier():
        return None
    try:
        default = ast.literal_eval(rhs)
    except Exception:
        return None
    spec = _parse_annot(m.group(1))
    kind = spec.get("type")
    if kind is None:
        if isinstance(default, bool):
            kind = "bool"
        elif isinstance(default, int):
            kind = "int"
        elif isinstance(default, float):
            kind = "float"
        else:
            kind = "str"
    return {"name": name, "type": kind, "default": default,
            "min": spec.get("min"), "max": spec.get("max"),
            "step": spec.get("step"), "options": spec.get("options")}


def parse_codeblock_params(code: str) -> list[dict]:
    """Every `#@param` declaration in a CodeBlock's source, in order."""
    out, seen = [], set()
    for line in (code or "").splitlines():
        decl = _parse_cb_line(line)
        if decl and decl["name"] not in seen:
            seen.add(decl["name"])
            out.append(decl)
    return out


# A `#@out` declaration: a standalone comment line naming an extra OUTPUT socket
# of a CodeBlock, e.g.
#   #@out body: solid
#   #@out lid solid        (the colon is optional; the type defaults to data)
# The block then returns those variables (or a `result` dict carrying them) on
# same-named sockets. `result` always stays the first output (back-compat).
_CB_OUT = re.compile(r"^\s*#@out\s+([A-Za-z_]\w*)\s*(?::\s*|\s+)?(\w+)?")
_CB_OUT_ALIASES = {
    "shape": "solid", "part": "solid", "brep": "solid", "compound": "solid",
    "sketch": "surface", "face": "surface",
    "wire": "curve", "edge": "curve", "line": "curve",
    "number": "data", "float": "data", "int": "data", "bool": "data",
    "str": "data", "list": "data", "any": "data",
    "point": "vector", "location": "plane",
}


def parse_codeblock_outputs(code: str) -> list[dict]:
    """Every `#@out name[: type]` declaration in a CodeBlock's source, in order:
    [{"name", "type"}]. `type` is a wire type (casts.WIRE_TYPES; common aliases
    like shape/part/sketch/number are folded, unknown -> data). `result` is
    reserved (it is always the block's first output) and ignored here."""
    from .casts import WIRE_TYPES
    out, seen = [], {"result"}
    for line in (code or "").splitlines():
        m = _CB_OUT.match(line)
        if not m or m.group(1) in seen:
            continue
        kind = (m.group(2) or "data").lower()
        kind = _CB_OUT_ALIASES.get(kind, kind)
        if kind not in WIRE_TYPES:
            kind = "data"
        seen.add(m.group(1))
        out.append({"name": m.group(1), "type": kind})
    return out


def _codeblock_body(code: str) -> tuple[list[str], list[int]]:
    """The user lines that land in the generated function (every line except a
    `#@param` declaration, which becomes an argument) and, for each, its 1-based
    line number in the ORIGINAL block — so an error on generated body line k
    maps back to the line the user actually wrote."""
    body, orig = [], []
    for i, raw in enumerate((code or "").splitlines() or ["result = None"], 1):
        if _parse_cb_line(raw) is not None:
            continue
        body.append(raw)
        orig.append(i)
    return body, orig


def check_codeblock(code: str) -> dict | None:
    """Compile a CodeBlock's body exactly as it will be emitted. None when it
    compiles; else {"line", "col", "message", "text"} with a block-relative
    (1-based) line/col — the location in the code the user wrote."""
    body, orig = _codeblock_body(code)
    src = ("def __cb_check__():\n" + "\n".join("    " + b for b in body)
           + "\n    return result\n")
    try:
        compile(src, "<codeblock>", "exec")
    except SyntaxError as e:
        idx = (e.lineno or 2) - 2                  # 0-based into `body`
        line = orig[max(0, min(idx, len(orig) - 1))] if orig else 1
        col = max(1, e.offset - 4) if e.offset else None
        return {"line": line, "col": col, "message": e.msg or "invalid syntax",
                "text": (e.text or "").strip()}
    return None


def _dropped_lines(orig: list[int]) -> tuple:
    """Original line numbers NOT emitted (the #@param declarations), sorted —
    handed to the runtime _cb_where() so it can undo the renumbering."""
    have = set(orig)
    return tuple(i for i in range(1, (orig[-1] if orig else 0) + 1) if i not in have)


def _cb_literal(value, kind: str) -> str:
    """Render a CodeBlock param override value as a Python source literal."""
    try:
        if kind == "bool":
            return "True" if value else "False"
        if kind == "int":
            return str(int(value))
        if kind == "float":
            return repr(float(value))
    except (TypeError, ValueError):
        pass
    return repr(value)


def _annot(node) -> str:
    """Trailing marker so a runtime traceback line maps back to its node.

    Parsed by the executor (see `_NODE_MARK`); kept as a Python comment so it
    never affects execution.
    """
    return f"  # @node:{node.id} ({node.type})"

PREAMBLE = """\
import copy as _copy
import json as _json
import math
import os
import random
from time import perf_counter as _perf

from build123d import *

# --- runtime helpers (injected by the transpiler) ---
__panels__ = {}
__previews__ = {}
__errors__ = {}
__timings__ = {}     # per-node wall-clock seconds, keyed by node id
__hashes__ = {}      # node id -> content key (memo mode; drives the mesh cache)
__cached__ = {}      # node id -> True when the memo store served it (no re-run)

# Persistent memo store. The warm worker injects __MEMO__ (a plain dict that
# survives across runs) into the script globals; a cold subprocess has none, so
# every _memo_get misses and the graph executes exactly as before. Entries are
# content-addressed (see Transpiler._memo_plan), so a param edit re-runs ONLY
# the dirty subtree — everything upstream/sideways is restored from the cache.
try:
    __MEMO__
except NameError:
    __MEMO__ = None

_MEMO_CAP = 1024     # LRU entries (node outputs + preview meshes + views + CodeBlock sections)

# Live progress. The executor points __PROGRESS_PATH__ at a per-run NDJSON file
# (see executor.build_script) and the editor tails it WHILE the run is still going,
# so nodes light up as they execute instead of being replayed afterwards. It is the
# only channel that works on BOTH paths: the warm worker redirects stdout into a
# buffer during exec, and the cold subprocess has no pipe home at all. No path set
# (the /ui code view, tests) = every _ev is a no-op.
try:
    __PROGRESS_PATH__
except NameError:
    __PROGRESS_PATH__ = None

_PROG_F = None


def _ev(_kind, _nid, _dt=None, _cached=False, _err=None):
    global _PROG_F
    if not __PROGRESS_PATH__:
        return
    try:
        if _PROG_F is None:
            _PROG_F = open(__PROGRESS_PATH__, "a")
        _e = {"k": _kind, "n": _nid}
        if _dt is not None:
            _e["t"] = round(_dt, 4)
        if _cached:
            _e["c"] = True
        if _err:
            _e["x"] = True
        _PROG_F.write(_json.dumps(_e) + "\\n")
        _PROG_F.flush()      # the tailer reads this file while we're still running
    except Exception:
        pass                 # progress is a nicety: never let it break a run


def _memo_get(_k):
    if __MEMO__ is None:
        return None
    _v = __MEMO__.get(_k)
    if _v is not None:
        __MEMO__.pop(_k, None)   # LRU touch (dict keeps insertion order)
        __MEMO__[_k] = _v
    return _v


def _memo_put(_k, _v):
    if __MEMO__ is None:
        return
    while len(__MEMO__) >= _MEMO_CAP:
        __MEMO__.pop(next(iter(__MEMO__)))
    __MEMO__[_k] = _v


try:
    __GRAPH_KEY__
except NameError:
    __GRAPH_KEY__ = None


def _out(_path, _nid=None):
    \"\"\"Resolve an Export node's path into the project's exports/ folder.
    The worker runs with cwd = the project dir, so exports land in
    projects/<name>/exports/. The path is sandboxed to a basename (any
    directory components / traversal are stripped) so an Export node can
    never write outside its own project. Feeds the global file library.
    With the node id it also appends a provenance line to exports/index.jsonl
    (format: cad_nodes/export_index.py) so the library can say WHICH node
    wrote the file and whether the graph changed since.\"\"\"
    _name = os.path.basename(str(_path).strip()) or "output"
    os.makedirs("exports", exist_ok=True)
    if _nid is not None:
        try:
            _e = {"file": _name, "via": "node", "node": _nid,
                  "fmt": os.path.splitext(_name)[1].lstrip(".").lower(),
                  "t": round(__import__("time").time(), 3)}
            if __GRAPH_KEY__:
                _e["graph"] = __GRAPH_KEY__
            with open(os.path.join("exports", "index.jsonl"), "a") as _f:
                _f.write(_json.dumps(_e) + "\\n")
        except Exception:
            pass             # a lost label must never fail the export
    return os.path.join("exports", _name)


def _panel(_id, _value, _text="", _mode="friendly"):
    \"\"\"Dual-mode Panel. When a value is wired it DISPLAYS it (pass-through);
    when nothing is wired it is a data SOURCE that parses its own text into
    value(s) on the wire. Multi-line text -> a list (fans out downstream).\"\"\"
    if _value is not None:
        __panels__[_id] = _value
        return _value
    _parsed = _panel_parse(_text, _mode)
    __panels__[_id] = _parsed
    return _parsed


def _probe(_id, _value):
    \"\"\"Typed container / legend: record the value for the inspector (Panels tab)
    and pass it through UNCHANGED. One per wire type — colours the wire and lets
    you label/inspect what flows, without altering the data. (Cast/transform role
    comes later — see PLAN_DATA_PROTOCOL.md.)\"\"\"
    __panels__[_id] = _value
    return _value


def _panel_one(_line, _mode):
    \"\"\"Parse a single line into a value per the chosen syntax.\"\"\"
    import json as _json
    _s = _line.strip()
    if _mode == "build123d":
        return eval(_s, globals())              # build123d expression (arbitrary)
    if _mode == "json":
        return _json.loads(_s)
    # friendly: JSON scalar/array first, else "x, y, z" numbers -> Vector, else str
    try:
        return _json.loads(_s)
    except Exception:
        pass
    import re as _re
    _parts = [p for p in _re.split(r"[,\\s]+", _s.strip("()[] ")) if p]
    try:
        _nums = [float(p) for p in _parts]
    except ValueError:
        return _s
    if len(_nums) == 3:
        return Vector(*_nums)
    if len(_nums) == 2:
        return Vector(_nums[0], _nums[1], 0)
    if len(_nums) == 1:
        return _nums[0]
    return _nums


def _panel_parse(_text, _mode="friendly"):
    \"\"\"Text -> value(s). One item per non-empty line; >1 line -> a list.\"\"\"
    if not _text or not str(_text).strip():
        return None
    if _mode == "json":
        import json as _json
        try:
            return _json.loads(_text)           # whole block as one JSON document
        except Exception:
            pass
    _lines = [ln for ln in str(_text).splitlines() if ln.strip()]
    if not _lines:
        return None
    _vals = []
    for _ln in _lines:
        try:
            _vals.append(_panel_one(_ln, _mode))
        except Exception as _e:
            _vals.append("⚠ " + str(_e))
    return _vals[0] if len(_vals) == 1 else _vals


def _subshape_fingerprint(_s, _kind):
    \"\"\"A pick's identity beyond position: (anchor, size, orient) — mirrors the
    layout the picker stores in `sig`. size = edge length / face area; orient =
    edge tangent / face normal (unit). Vertices carry only an anchor.\"\"\"
    try:
        if _kind == "edge":
            _m, _d = _s @ 0.5, _s % 0.5
            _o = _d if _d.length == 0 else _d.normalized()
            return ((_m.X, _m.Y, _m.Z), float(_s.length), (_o.X, _o.Y, _o.Z))
        if _kind == "face":
            _c = _s.center()
            _n = _s.normal_at(_c)
            _o = _n if _n.length == 0 else _n.normalized()
            return ((_c.X, _c.Y, _c.Z), float(_s.area), (_o.X, _o.Y, _o.Z))
        if _kind == "shape":
            # a WHOLE object picked from a list: bbox centre + a size metric
            # (volume, else area, else length) — universal across solids/faces/curves.
            _bb = _bbox(_s)
            _c = (_bb.min + _bb.max) * 0.5
            _sz = 0.0
            for _attr in ("volume", "area", "length"):
                try:
                    _v = float(getattr(_s, _attr))
                    if _v:
                        _sz = _v
                        break
                except Exception:
                    pass
            return ((_c.X, _c.Y, _c.Z), _sz, None)
        return ((_s.X, _s.Y, _s.Z), None, None)
    except Exception:
        return None


def _select_subshapes(_shape, _kind, _indices, _sigs, _nid=None):
    \"\"\"Resolve a picked sub-shape set against a (possibly recomputed) shape.

    Matches each stored pick by a FINGERPRINT — position + size (length/area) +
    orientation (tangent/normal), not position alone — with a confidence gate:
    if the best candidate is clearly not the same feature (moved far AND changed
    size/orientation), the pick is left UNRESOLVED and a warning is recorded in
    __errors__[_nid] ("re-pick") instead of silently grabbing the nearest shape.
    Survives OCC re-ordering and honest parameter tweaks; flags real breakage.
    Falls back to raw indices when no signatures were stored.\"\"\"
    if _shape is None:
        return ShapeList([])
    if _kind == "shape":
        # Pick WHOLE objects from a list: the pickable units are the list items
        # themselves (a Compound is exploded into its children), NOT decomposed.
        if _is_seq(_shape):
            subs = [s for s in _flatten(list(_shape)) if s is not None]
        else:
            try:
                _ch = list(_shape.children) if getattr(_shape, "children", None) else []
            except Exception:
                _ch = []
            subs = _ch or [_shape]
    else:
        # Multi-piece input (a list / ShapeList of solids — e.g. from a Geometry
        # container or a fanned upstream): merge into ONE Compound so faces/edges/
        # vertices enumerate across ALL pieces, matching the picker's enumeration
        # (mesh_extractor._as_shape does the same). Without this, `.faces()` on a
        # bare list is missing and every pick reads as "stale".
        if _is_seq(_shape):
            _pieces = [s for s in _flatten(list(_shape)) if s is not None]
            if not _pieces:
                return ShapeList([])
            try:
                _shape = Compound(children=_pieces)
            except Exception:
                _shape = _pieces[0]
        _get = {"edge": getattr(_shape, "edges", None),
                "face": getattr(_shape, "faces", None),
                "vertex": getattr(_shape, "vertices", None)}.get(_kind)
        subs = list(_get()) if _get else []
    fps = [_subshape_fingerprint(s, _kind) for s in subs]

    # part scale, to judge "moved far" relative to the model (not absolute mm)
    _xs = [fp[0][0] for fp in fps if fp] or [0.0]
    _ys = [fp[0][1] for fp in fps if fp] or [0.0]
    _zs = [fp[0][2] for fp in fps if fp] or [0.0]
    _diag = max(((max(_xs) - min(_xs)) ** 2 + (max(_ys) - min(_ys)) ** 2 +
                 (max(_zs) - min(_zs)) ** 2) ** 0.5, 1e-6)
    _THRESH = 0.45                        # accept a match below this combined cost
    #                                       (margin so honest tweaks don't false-flag)

    def _cost(fp, want):
        (ca, cs, co) = fp
        wa = (want[0], want[1], want[2])
        dp = ((ca[0] - wa[0]) ** 2 + (ca[1] - wa[1]) ** 2 + (ca[2] - wa[2]) ** 2) ** 0.5 / _diag
        ss = 0.0
        if cs is not None and len(want) >= 4 and want[3]:
            ss = abs(cs - want[3]) / max(abs(want[3]), 1e-6)
        oo = 0.0
        if co is not None and len(want) >= 7:
            _wl = (want[4] ** 2 + want[5] ** 2 + want[6] ** 2) ** 0.5 or 1.0
            _dot = (co[0] * want[4] + co[1] * want[5] + co[2] * want[6]) / _wl
            oo = 1.0 - min(abs(_dot), 1.0)         # tangent/normal sign is ambiguous
        return dp * 1.0 + min(ss, 1.0) * 0.6 + oo * 0.5

    chosen, used, _unresolved = [], set(), 0
    for want in (_sigs or []):
        best, best_c = None, None
        for j, fp in enumerate(fps):
            if j in used or fp is None:
                continue
            c = _cost(fp, want)
            if best_c is None or c < best_c:
                best_c, best = c, j
        if best is not None and best_c is not None and best_c <= _THRESH:
            used.add(best)
            chosen.append(subs[best])
        else:
            _unresolved += 1
    if _unresolved and _nid is not None:
        __errors__[_nid] = (f"selection stale: {_unresolved} of {len(_sigs)} picked "
                            f"{_kind}(s) no longer match (geometry changed) — re-pick")
    if not _sigs:
        for idx in (_indices or []):
            if 0 <= idx < len(subs) and idx not in used:
                used.add(idx)
                chosen.append(subs[idx])
    return ShapeList(chosen)


def _faces_by_normal(_shape, _axis="Z", _sign="+", _tol=0.1):
    \"\"\"PREDICATE selector: faces whose outward normal aligns with a world axis.
    +Z is 'the top face(s)', -Z the bottom, 'both' either. Re-evaluated against
    the CURRENT geometry, so it survives parameter changes that move the face —
    unlike a picked (positional) selection. Returns a ShapeList (fed to a face op
    or a modifier).\"\"\"
    if _shape is None:
        return ShapeList([])
    _faces = _shape.faces() if hasattr(_shape, "faces") else ShapeList([])
    _ax = {"X": Vector(1, 0, 0), "Y": Vector(0, 1, 0), "Z": Vector(0, 0, 1)}.get(_axis, Vector(0, 0, 1))
    _out = []
    for _f in _faces:
        try:
            _d = _f.normal_at().dot(_ax)
        except Exception:
            continue
        if (_sign == "+" and _d > 1 - _tol) or \
           (_sign == "-" and _d < -(1 - _tol)) or \
           (_sign == "both" and abs(_d) > 1 - _tol):
            _out.append(_f)
    return ShapeList(_out)


def _subs(_shape, _kind):
    \"\"\"The edge/face/vertex sub-shapes of a shape as a ShapeList (empty if none).\"\"\"
    if _shape is None:
        return ShapeList([])
    _g = {"edge": getattr(_shape, "edges", None),
          "face": getattr(_shape, "faces", None),
          "vertex": getattr(_shape, "vertices", None)}.get(_kind)
    try:
        return _g() if _g else ShapeList([])
    except Exception:
        return ShapeList([])


def _edges_by_type(_shape, _type="circle"):
    \"\"\"PREDICATE: edges of a given geometry type — 'circle' picks every hole/round.\"\"\"
    _gt = {"circle": GeomType.CIRCLE, "line": GeomType.LINE,
           "ellipse": GeomType.ELLIPSE, "spline": GeomType.BSPLINE}.get(_type, GeomType.CIRCLE)
    try:
        return _subs(_shape, "edge").filter_by(_gt)
    except Exception:
        return ShapeList([])


def _faces_by_type(_shape, _type="plane"):
    \"\"\"PREDICATE: faces of a given surface type (plane/cylinder/sphere/cone/torus).\"\"\"
    _gt = {"plane": GeomType.PLANE, "cylinder": GeomType.CYLINDER,
           "sphere": GeomType.SPHERE, "cone": GeomType.CONE,
           "torus": GeomType.TORUS}.get(_type, GeomType.PLANE)
    try:
        return _subs(_shape, "face").filter_by(_gt)
    except Exception:
        return ShapeList([])


def _by_size(_shape, _kind="face", _metric="area", _pick="largest", _n=1):
    \"\"\"PREDICATE: the N biggest/smallest sub-shapes by a metric (area/length/radius).\"\"\"
    _s = _subs(_shape, _kind)
    if not _s:
        return ShapeList([])
    _sb = {"area": SortBy.AREA, "length": SortBy.LENGTH,
           "radius": SortBy.RADIUS, "volume": SortBy.VOLUME}.get(_metric, SortBy.AREA)
    try:
        _sorted = _s.sort_by(_sb)
    except Exception:
        return ShapeList([])
    _n = max(1, int(_n))
    _low = _pick in ("smallest", "shortest", "min")
    return ShapeList(list(_sorted[:_n] if _low else _sorted[-_n:]))


def _by_position(_shape, _kind="face", _axis="Z", _pick="max", _n=1):
    \"\"\"PREDICATE: the N extreme sub-shapes along an axis — 'the topmost face',
    'the leftmost edges'. Re-derived from position, so stable under param tweaks.\"\"\"
    _s = _subs(_shape, _kind)
    if not _s:
        return ShapeList([])
    _ax = {"X": Axis.X, "Y": Axis.Y, "Z": Axis.Z}.get(_axis, Axis.Z)
    try:
        _sorted = _s.sort_by(_ax)
    except Exception:
        return ShapeList([])
    _n = max(1, int(_n))
    _low = _pick in ("min", "smallest", "first")
    return ShapeList(list(_sorted[:_n] if _low else _sorted[-_n:]))


def _combine_sel(_a, _b, _mode="or"):
    \"\"\"Boolean-combine two selections: or (union), and (intersection),
    subtract (in A, not in B). Sub-shapes are deduped by identity hash.\"\"\"
    _a = list(_a or [])
    _b = list(_b or [])
    if _mode == "or":
        _seen, _out = set(), []
        for _x in _a + _b:
            _h = hash(_x)
            if _h not in _seen:
                _seen.add(_h)
                _out.append(_x)
        return ShapeList(_out)
    _bs = {hash(_x) for _x in _b}
    if _mode == "and":
        return ShapeList([_x for _x in _a if hash(_x) in _bs])
    return ShapeList([_x for _x in _a if hash(_x) not in _bs])


def _origin_points(_o):
    \"\"\"Normalise a vector / vertex / tuple / list / ShapeList into [Vector, ...].\"\"\"
    if _o is None:
        return []
    items = list(_o) if isinstance(_o, (list, tuple)) else [_o]
    out = []
    for it in items:
        if it is None:
            continue
        if hasattr(it, "X") and hasattr(it, "Y") and hasattr(it, "Z"):
            out.append(Vector(it.X, it.Y, it.Z))
        elif isinstance(it, (list, tuple)) and len(it) >= 3:
            out.append(Vector(it[0], it[1], it[2]))
        elif hasattr(it, "center"):
            c = it.center()
            out.append(Vector(c.X, c.Y, c.Z))
    return out


def _deconstruct(_s):
    \"\"\"Explode anything into a flat list of points (Vectors) — the one coherent
    point extractor: a solid/surface/curve -> ALL its vertices; a plane/frame ->
    its origin; a selection / list -> each item's points; a vertex/point/tuple ->
    itself. Output is a list, so downstream fans out.\"\"\"
    if _s is None:
        return []
    out = []
    for it in (_s if _is_seq(_s) else [_s]):
        if it is None:
            continue
        if hasattr(it, "X") and hasattr(it, "Y") and hasattr(it, "Z"):
            out.append(Vector(it.X, it.Y, it.Z))           # already a point / vertex
            continue
        if isinstance(it, (list, tuple)) and len(it) >= 3 and not hasattr(it, "vertices"):
            out.append(Vector(it[0], it[1], it[2]))        # a raw (x, y, z)
            continue
        if hasattr(it, "origin") and not hasattr(it, "vertices"):
            o = it.origin                                  # a plane / frame -> origin
            out.append(Vector(o.X, o.Y, o.Z))
            continue
        verts = None
        try:
            verts = list(it.vertices())                    # a shape -> its vertices
        except Exception:
            verts = None
        if verts:
            for v in verts:
                c = v.center() if hasattr(v, "center") else v
                out.append(Vector(c.X, c.Y, c.Z))
        elif hasattr(it, "center"):
            c = it.center()
            out.append(Vector(c.X, c.Y, c.Z))
    return out


def _explode(_s, _kind):
    \"\"\"Explode shape(s) into their sub-shapes of a given kind: 'edge' -> the
    constituent Edges (curves), 'face' -> the constituent Faces (surfaces). The
    companion to _deconstruct (points). Accepts a single shape or a list /
    selection; returns a flat list, so downstream fans out (one run per edge /
    face). A bare edge/face is passed through unchanged.\"\"\"
    if _s is None:
        return []
    out = []
    for it in (_s if _is_seq(_s) else [_s]):
        if it is None:
            continue
        subs = None
        try:
            subs = list(getattr(it, _kind + "s")())        # .edges() / .faces()
        except Exception:
            subs = None
        if subs:
            out.extend(subs)
    return out


def _at(_shape, _origin):
    \"\"\"Place _shape at _origin. One point -> a moved copy; many points -> a
    Compound with a copy at each (so a Select Vertex can seed N primitives).\"\"\"
    if _shape is None or _origin is None:
        return _shape
    pts = _origin_points(_origin)
    if not pts:
        return _shape
    if _is_mesh(_shape):
        # A mesh has no .moved()/Location and cannot go in a Compound — it is a
        # matrix on the vertex array, exactly as in _mesh_matrix. Same contract:
        # one point moves it, many give a copy at each (concatenated into one).
        copies = [_shape.transformed(_mesh_matrix("move", x=p.X, y=p.Y, z=p.Z))
                  for p in pts]
        return copies[0] if len(copies) == 1 else _mesh_concat(copies)
    if len(pts) == 1:
        return _shape.moved(Pos(pts[0].X, pts[0].Y, pts[0].Z))
    return Compound(children=[_shape.moved(Pos(p.X, p.Y, p.Z)) for p in pts])


def _pushpull(_part, _faces, _amount):
    \"\"\"Push/pull selected faces along their normal: positive grows a boss,
    negative carves a pocket.\"\"\"
    if _part is None or not _faces or not _amount:
        return _part
    prism = extrude(_faces, amount=_amount)
    return (_part + prism) if _amount > 0 else (_part - prism)


def _shell(_part, _thickness):
    \"\"\"Give a part a wall of thickness _thickness.
    - Solid / Compound-of-solids: hollow it out, leaving the top (+Z) face open.
    - Shell / Face (an open surface, e.g. a non-solid Loft): thicken the surface
      into a solid wall — there is no enclosed volume to hollow, so 'openings'
      does not apply (offset() rejects a bare Shell, which used to raise
      'Unsupported type ... Shell').\"\"\"
    if _part is None or not _thickness:
        return _part
    solids = list(_part.solids()) if isinstance(_part, Compound) else \\
             ([_part] if isinstance(_part, Solid) else [])
    if solids:
        top = _part.faces().sort_by(Axis.Z)[-1]
        return offset(_part, amount=-_thickness, openings=top)
    # open surface: thicken it into a solid wall
    surf = _part if isinstance(_part, (Shell, Face)) else _face(_part)
    return _thicken(surf, _thickness)


def _thicken(_surf, _thickness):
    \"\"\"`Solid.thicken` with the two ways it fails made legible.

    build123d ends its thicken with a blind `TopoDS.Solid(...)` cast, but OCCT's
    BRepOffset hands back a SHELL whenever it could not close the wall — so the
    user sees `Standard_TypeMismatch: TopoDS::Solid`, which says nothing. And the
    shell it returns is not salvageable in general: measured on an icosahedron
    minus one face, sewing it back gives volume 483.49 that neither BRepCheck nor
    a tessellation accepts (not watertight, faces missing from the triangulation).

    Sharp dihedral angles between many facets are BRepOffset's weak spot — of the
    platonic solids minus a face, the tetra/cube/dodeca thicken fine and the
    octa/icosa do not, at any tolerance, join mode or thickness (all swept). The
    broken wall is deliberately NOT returned: it renders like a part and is not
    one. Say what happened and what to do instead.

    TRAP, paid for: it thickens a COPY. BRepOffset registers its modifications on
    the input faces' TShapes, so a FAILED thicken poisons them for whatever else
    still holds them — measured: Polyhedron -> Join(all but one face) -> Shell,
    and the sibling Shell By Faces that hollowed the same polyhedron through the
    left-out face then returned volume 4728 on a part of 2536, invalid, instead
    of 432. Same family as the `_reanchor` trap: OCCT hands out shared topology
    and a node must not scribble on what it did not build.\"\"\"
    try:
        _out = Solid.thicken(_copy.deepcopy(_surf), _thickness)
    except Exception as _exc:
        raise ValueError(
            "Shell could not thicken this open surface into a wall — OCCT's "
            "offset choked on it (%s), as it does on sharp angles between many "
            "facets (a polyhedron with a face removed is the classic case). "
            "Hollow the CLOSED solid instead and choose the openings there: "
            "part -> a face selector -> Shell By Faces. That is a hollowing "
            "rather than an offset of a loose surface, and it is exact."
            % type(_exc).__name__)
    if not _out.is_valid:
        raise ValueError(
            "Shell thickened this open surface into an INVALID wall (%d faces, "
            "volume %.2f) — it would render like a part without being one. Use "
            "Shell By Faces on the closed solid instead."
            % (len(_out.faces()), _out.volume))
    return _out


def _shell_faces(_part, _faces, _thickness):
    \"\"\"Hollow a solid to a wall of _thickness, leaving the SELECTED faces open.
    Like _shell but the openings come from a face selector instead of the +Z
    face — pair with FacesByNormal / FacesByType / CombineSelection. An empty
    selection makes a fully closed hollow shell.

    It hollows a CLOSED SOLID — that is the whole operation. Fed an open surface
    (a Join of faces, a Section, a non-solid Loft) `offset()` refuses, and this
    used to swallow the exception and hand BACK THE INPUT: no error, no hollow,
    a node that quietly did nothing. Both cases now say so.\"\"\"
    if _part is None or not _thickness:
        return _part
    _solid = bool(list(_part.solids())) if hasattr(_part, "solids") else False
    if not _solid:
        raise ValueError(
            "Shell By Faces hollows a closed solid, and it got an open surface "
            "(%s). Remove the faces AFTER hollowing, not before: hollow the "
            "closed part here and pick the openings with the `faces` selector. "
            "To give a loose surface a wall thickness instead, use Shell."
            % type(_part).__name__)
    _op = list(_faces) if _faces else []
    try:
        return offset(_part, amount=-_thickness, openings=_op)
    except Exception as _exc:
        raise ValueError(
            "Shell By Faces could not hollow this part to %g (OCCT: %s). A wall "
            "thicker than the part's thinnest feature is the usual cause — try "
            "a smaller thickness." % (_thickness, type(_exc).__name__))


def _bbox(_s, exact=True):
    \"\"\"THE bounding box of a B-Rep shape, from its GEOMETRY — never from a
    tessellation. Use it instead of Shape.bounding_box() everywhere.

    build123d's bounding_box() (optimal=True and False alike) lets OCCT read the
    triangulation / PolygonOnTriangulation stored on the edges. Once ANY face
    sharing a curve's edges has been tessellated off the XY plane (the preview
    does it, Populate does it), that data is wrong for the curve: a profile
    0 x 180 x 90 lying in x = 220 measures 90 x 270 x 180 after `Face(w)
    .tessellate(...)`. Measured on ikeaLack #99 -> Bounding Box -> Voronoi.

    exact=True  -> BRepBndLib.AddOptimal (useTriangulation=False): the tight box,
                   what build123d's optimal=True means to give.
    exact=False -> BRepBndLib.Add (useTriangulation=False): from curve/surface
                   poles, fast, never smaller than the shape (it can be larger —
                   a spline's control polygon overshoots). For sizing heuristics
                   only (a tessellation deflection), never placement.
    Anything without a B-Rep (no .wrapped) falls back to its own
    bounding_box().\"\"\"
    _w = getattr(_s, "wrapped", None)
    if _w is None:
        return _s.bounding_box()
    from OCP.Bnd import Bnd_Box
    from OCP.BRepBndLib import BRepBndLib
    _b = Bnd_Box()
    if exact:
        BRepBndLib.AddOptimal_s(_w, _b, False, False)
    else:
        BRepBndLib.Add_s(_w, _b, False)
    return BoundBox(_b)


def _bbox_solid(_shape):
    \"\"\"The axis-aligned bounding box of _shape as an actual solid Box (not the
    raw BoundBox data object), seated at the box centre. A flat input (a 2D
    sketch / face — e.g. Text) has a zero-thickness side; that side is given a
    tiny proportional thickness so the result is still a valid, renderable solid
    (a thin slab) instead of failing on a degenerate dimension.\"\"\"
    if _shape is None:
        return None
    bb = _bbox(_shape)
    sz, c = bb.size, bb.center()
    eps = max(sz.X, sz.Y, sz.Z, 1.0) * 1e-3
    return Box(max(sz.X, eps), max(sz.Y, eps), max(sz.Z, eps)).moved(Pos(c.X, c.Y, c.Z))


def _bbox_plane(_shape, _plane, _t=0.5):
    \"\"\"A reusable Plane, parallel to the chosen base plane (XY/XZ/YZ), centred
    on _shape's bounding box and slid along its own normal to the _t position
    in [0,1] (0 = min side, 0.5 = centre, 1 = max side). This is a first-class
    Plane on the wire — feed it to Section, BuildSketch, or anything that takes
    a plane. Works for any geometry, since the position comes from its box.\"\"\"
    pl = _plane if isinstance(_plane, Plane) else Plane(_plane)
    if _shape is None:
        return pl
    try:
        bb = _bbox(_shape)
        n = pl.z_dir
        lo, hi = Vector(bb.min), Vector(bb.max)
        c = (lo + hi) * 0.5
        target = lo.dot(n) + (hi.dot(n) - lo.dot(n)) * float(_t)
        pl = Plane(origin=(c.X, c.Y, c.Z), x_dir=pl.x_dir, z_dir=pl.z_dir)
        pl = pl.offset(target - pl.origin.dot(n))
    except Exception:
        pass  # degenerate / empty shape: fall back to the base plane
    return pl


def _section(_shape, _plane=None):
    \"\"\"Planar cross-section of _shape, cut by the Plane wired into _plane
    (e.g. from a Bounding Plane node, which carries both orientation and
    position). Defaults to Plane.XY through the global origin when nothing is
    wired.\"\"\"
    if _shape is None:
        return None
    pl = _plane if isinstance(_plane, Plane) else Plane.XY
    return section(_shape, section_by=pl)


# ===========================================================================
# The mesh lane (PLAN_MESH_LANE.md)
#
# build123d/OCCT cannot model meshes — `import_stl` yields a Face with only a
# triangulation and no surface (booleans on it are refused outright), and
# `Mesher.read` sews every triangle into a planar B-Rep face: 300s to open a
# 147k-triangle part, 81s per boolean. So triangles get their own lane, with
# trimesh as the engine (MIT — noodle stays MIT; see THIRD_PARTY_NOTICES.md).
# ===========================================================================
_TRIMESH = None


def _tm():
    \"\"\"Import trimesh lazily — a graph with no mesh node must not pay for it.\"\"\"
    global _TRIMESH
    if _TRIMESH is None:
        import trimesh as _t
        _TRIMESH = _t
    return _TRIMESH


class Mesh:
    \"\"\"A triangle mesh flowing on a `mesh` wire.

    Wraps a trimesh.Trimesh so the engine stays an implementation detail (it is
    swappable) and so the transforms and the preview extractor can dispatch on a
    named type instead of duck-typing a third-party class.\"\"\"

    # Duck-type marker. mesh_extractor runs as an imported module and cannot see
    # this class (it is defined in the generated script's globals), so it sniffs
    # for this attribute rather than using isinstance.
    _noodle_mesh = True
    # `_noodle_anim` is the Drop timeline riding on a result. It has to be a slot:
    # a build123d Shape takes any attribute, so the B-Rep lane carried the plan for
    # free and nobody noticed that on the mesh lane the assignment was hitting the
    # __slots__ wall and being swallowed by _drop's try/except — a mesh dropped or
    # collided simply never replayed in the browser, silently.
    # `_noodle_extra` rides the same way: the moving `container` bodies, which are
    # NOT outputs of the node but must still be drawn (and animated) in its preview.
    __slots__ = ("tm", "_noodle_anim", "_noodle_extra", "_noodle_owner")

    def __init__(self, tm):
        self.tm = tm

    @property
    def volume(self):
        try:
            return float(self.tm.volume)
        except Exception:
            return 0.0

    @property
    def area(self):
        try:
            return float(self.tm.area)
        except Exception:
            return 0.0

    @property
    def n_tris(self):
        return int(len(self.tm.faces))

    @property
    def watertight(self):
        try:
            return bool(self.tm.is_watertight)
        except Exception:
            return False

    def arrays(self):
        \"\"\"(vertices, triangles) as plain nested lists — what the viewer wants.\"\"\"
        return self.tm.vertices.tolist(), self.tm.faces.tolist()

    def transformed(self, _m):
        \"\"\"Apply a 4x4 matrix to the vertices — this is what a transform IS on a
        mesh, and it is why Move/Rotate/Scale stay ONE node across both lanes.\"\"\"
        t = self.tm.copy()
        t.apply_transform(_m)
        return Mesh(t)

    def __repr__(self):
        return "Mesh(%d tris, watertight=%s)" % (self.n_tris, self.watertight)


def _is_mesh(_x):
    return getattr(_x, "_noodle_mesh", False)


def _mesh_concat(_items):
    ms = [m for m in _items if m is not None]
    if not ms:
        return None
    if len(ms) == 1:
        return ms[0]
    return Mesh(_tm().util.concatenate([m.tm for m in ms]))


def _to_mesh(_x, _tol=None):
    \"\"\"Cast a B-Rep shape onto the mesh lane (the solid->mesh / surface->mesh cast
    in casts.py — applied automatically at the wire boundary). Tessellates with
    build123d, then hands the triangles to trimesh.\"\"\"
    if _x is None or _is_mesh(_x):
        return _x
    if isinstance(_x, (list, tuple)):
        return _mesh_concat([_to_mesh(i, _tol) for i in _x])
    if _tol is None:                       # scale the deflection to the part
        try:
            bb = _bbox(_x, exact=False)
            diag = (bb.size.X ** 2 + bb.size.Y ** 2 + bb.size.Z ** 2) ** 0.5
            _tol = max(diag * 0.005, 0.01)
        except Exception:
            _tol = 0.1
    verts, tris = _x.tessellate(float(_tol), 0.3)
    return Mesh(_tm().Trimesh(vertices=[[v.X, v.Y, v.Z] for v in verts],
                              faces=[list(t) for t in tris], process=True))


def _as_mesh(_x):
    \"\"\"Coerce whatever landed on a mesh input to a Mesh: a Mesh passes through, a
    B-Rep shape tessellates, a path loads.\"\"\"
    if _x is None or _is_mesh(_x):
        return _x
    if isinstance(_x, str):
        return _mesh_load(_x)
    return _to_mesh(_x)


def _mesh_load(_path):
    \"\"\"Load an STL/OBJ/PLY/3MF as a Mesh — 0.16s on a 147k-triangle part, where
    build123d's Mesher takes 300s for the same file.\"\"\"
    if not _path:
        return None
    return Mesh(_tm().load(str(_path), force="mesh"))


def _mesh_fix(_mesh, _min_body=16, _fill_holes=True):
    \"\"\"Repair a mesh into something a boolean engine will accept: merge duplicate
    vertices, drop duplicate and degenerate faces, drop stray shards (bodies under
    `_min_body` triangles), fill holes, fix normals.

    This is the node that finds what OCCT cannot even see. The raccordo STL's only
    real defect was ONE stray triangle plus a duplicate face — no holes at all —
    and OCCT reported it `is_valid=True` (PLAN_MESH_LANE.md §0).\"\"\"
    _mesh = _as_mesh(_mesh)
    if _mesh is None:
        return None
    tm = _mesh.tm.copy()
    tm.merge_vertices()
    tm.update_faces(tm.unique_faces())
    tm.update_faces(tm.nondegenerate_faces())
    try:
        bodies = list(tm.split(only_watertight=False))
    except Exception:
        bodies = []
    if len(bodies) > 1:
        keep = [b for b in bodies if len(b.faces) >= int(_min_body)]
        if keep:
            tm = keep[0] if len(keep) == 1 else _tm().util.concatenate(keep)
    if _fill_holes and not tm.is_watertight:
        try:
            _tm().repair.fill_holes(tm)
        except Exception:
            pass
    try:
        _tm().repair.fix_normals(tm)
    except Exception:
        pass
    return Mesh(tm)


def _mesh_inspect(_mesh):
    \"\"\"A text report of a mesh's health — the mesh lane's perception tool (the
    sibling of slice_summary for the retroeng flow). Wire it into a Panel.\"\"\"
    _mesh = _as_mesh(_mesh)
    if _mesh is None:
        return "no mesh"
    tm = _mesh.tm
    try:
        bodies = len(tm.split(only_watertight=False))
    except Exception:
        bodies = 1
    try:
        import numpy as _np
        e = tm.edges_sorted
        _u, _c = _np.unique(e, axis=0, return_counts=True)
        boundary = int((_c == 1).sum())
        nonmanifold = int((_c > 2).sum())
    except Exception:
        boundary = nonmanifold = -1
    lines = [
        "triangles   : %d" % len(tm.faces),
        "vertices    : %d" % len(tm.vertices),
        "watertight  : %s" % bool(tm.is_watertight),
        "bodies      : %d" % bodies,
        "boundary edges     : %d" % boundary,
        "non-manifold edges : %d" % nonmanifold,
        "euler       : %s" % tm.euler_number,
        "volume      : %.3f" % _mesh.volume,
        "area        : %.3f" % _mesh.area,
    ]
    return "\\n".join(lines)


def _mesh_export(_mesh, _path):
    \"\"\"Write a Mesh to STL/OBJ/PLY/3MF (the extension picks the format).\"\"\"
    _mesh = _as_mesh(_mesh)
    if _mesh is None or not _path:
        return None
    _mesh.tm.export(str(_path))
    return _mesh


_MANIFOLD = None


def _mf():
    \"\"\"Import manifold3d lazily (Apache-2.0) — the boolean/simplify engine.\"\"\"
    global _MANIFOLD
    if _MANIFOLD is None:
        import manifold3d as _m
        _MANIFOLD = _m
    return _MANIFOLD


def _to_manifold(_x, _who="this operation"):
    \"\"\"Mesh -> manifold3d.Manifold, with the one error message that matters.

    manifold3d only operates on a closed volume: hand it an open or non-manifold
    mesh and it returns an EMPTY manifold whose status() says why. trimesh's own
    wrapper surfaces that as "Not all meshes are volumes!", which tells the user
    nothing actionable — so we translate it into what to actually do.\"\"\"
    import numpy as _np
    m = _as_mesh(_x)
    if m is None:
        return None
    mf = _mf()
    man = mf.Manifold(mf.Mesh(
        vert_properties=_np.asarray(m.tm.vertices, dtype=_np.float32),
        tri_verts=_np.asarray(m.tm.faces, dtype=_np.uint32)))
    if man.is_empty() and m.n_tris:
        raise ValueError(
            "%s needs a closed (watertight) mesh — manifold3d reports %s. "
            "Put a Mesh Fix node in front of it." % (_who, man.status()))
    return man


def _from_manifold(_man):
    \"\"\"manifold3d.Manifold -> Mesh.

    process=False is load-bearing: manifold3d already returns a welded, valid
    manifold, and trimesh's default processing re-merges its vertices — which
    silently BREAKS it. (Measured: simplify at 1.5mm came back non-watertight
    with process=True and watertight with process=False. Same triangles.)\"\"\"
    if _man is None or _man.is_empty():
        return None
    msh = _man.to_mesh()
    return Mesh(_tm().Trimesh(vertices=msh.vert_properties[:, :3].astype(float),
                              faces=msh.tri_verts, process=False))


def _mesh_bool(_mode, *_items):
    \"\"\"Boolean on the mesh lane (manifold3d): 0.107s on the 147k-triangle raccordo,
    where the same cut through OCCT's B-Rep takes 81s.\"\"\"
    ms = [_as_mesh(i) for i in _flatten(list(_items))]
    ms = [m for m in ms if m is not None]
    if not ms:
        return None
    who = "Mesh " + _mode
    mans = [_to_manifold(m, who) for m in ms]
    if len(mans) == 1:
        return _from_manifold(mans[0])
    mf = _mf()
    op = {"union": mf.OpType.Add, "subtract": mf.OpType.Subtract,
          "intersect": mf.OpType.Intersect}[_mode]
    return _from_manifold(mf.Manifold.batch_boolean(mans, op))


# --- threads (§12d) --------------------------------------------------------
# build123d 0.11 ships NO thread primitive (they live in bd_warehouse, which is
# not a dependency), so the geometry is ours — and it belongs on the MESH lane.
# Measured on a real ISO 68-1 profile: the helical sweep is fast on either lane
# (~0.03s), but fusing the rib to its core through OCCT costs 2-8s and gets it
# WRONG WITHOUT RAISING — M6x1 came back as the bare core (the thread silently
# dropped, volume 227.9 = the cylinder alone) and M20x2.5 came back with volume
# ZERO. Letting the section abut the core instead of overlapping it does not
# even build: StdFail_NotDone, "BRep_API: command not done". manifold3d does the
# same union in 0.01s, watertight, major diameter exact to 4 decimals. Same
# family of trap as the rest of PLAN_MESH_LANE.md. See PLAN_THREADS.md.
_IN_MM = 25.4


def _unified_sizes(_rows):
    \"\"\"Inch families tabulated the way they are actually quoted — nominal
    diameter in inches, threads per inch — and converted ONCE, here, instead of
    by hand into a table nobody can proofread.\"\"\"
    return {n: (d * _IN_MM, _IN_MM / t) for n, (d, t) in _rows.items()}


_THREAD_SIZES = {
    "ISO metric": {                                  # coarse pitch; fine via `pitch`
        "M1.6": (1.6, 0.35), "M2": (2.0, 0.4), "M2.5": (2.5, 0.45),
        "M3": (3.0, 0.5), "M3.5": (3.5, 0.6), "M4": (4.0, 0.7),
        "M5": (5.0, 0.8), "M6": (6.0, 1.0), "M8": (8.0, 1.25),
        "M10": (10.0, 1.5), "M12": (12.0, 1.75), "M14": (14.0, 2.0),
        "M16": (16.0, 2.0), "M18": (18.0, 2.5), "M20": (20.0, 2.5),
        "M22": (22.0, 2.5), "M24": (24.0, 3.0), "M27": (27.0, 3.0),
        "M30": (30.0, 3.5), "M33": (33.0, 3.5), "M36": (36.0, 4.0),
    },
    "Trapezoidal": {                                 # ISO 2904 lead screws
        "Tr8x1.5": (8.0, 1.5), "Tr10x2": (10.0, 2.0), "Tr12x3": (12.0, 3.0),
        "Tr14x3": (14.0, 3.0), "Tr16x4": (16.0, 4.0), "Tr18x4": (18.0, 4.0),
        "Tr20x4": (20.0, 4.0), "Tr22x5": (22.0, 5.0), "Tr24x5": (24.0, 5.0),
        "Tr28x5": (28.0, 5.0), "Tr30x6": (30.0, 6.0), "Tr32x6": (32.0, 6.0),
        "Tr36x6": (36.0, 6.0), "Tr40x7": (40.0, 7.0), "Tr44x7": (44.0, 7.0),
        "Tr48x8": (48.0, 8.0), "Tr50x8": (50.0, 8.0),
    },
    "UNC": _unified_sizes({
        "#4-40 UNC": (0.112, 40), "#6-32 UNC": (0.138, 32),
        "#8-32 UNC": (0.164, 32), "#10-24 UNC": (0.190, 24),
        "1/4-20 UNC": (0.250, 20), "5/16-18 UNC": (0.3125, 18),
        "3/8-16 UNC": (0.375, 16), "7/16-14 UNC": (0.4375, 14),
        "1/2-13 UNC": (0.500, 13), "5/8-11 UNC": (0.625, 11),
        "3/4-10 UNC": (0.750, 10), "1-8 UNC": (1.000, 8),
    }),
    "UNF": _unified_sizes({
        "#4-48 UNF": (0.112, 48), "#6-40 UNF": (0.138, 40),
        "#8-36 UNF": (0.164, 36), "#10-32 UNF": (0.190, 32),
        "1/4-28 UNF": (0.250, 28), "5/16-24 UNF": (0.3125, 24),
        "3/8-24 UNF": (0.375, 24), "7/16-20 UNF": (0.4375, 20),
        "1/2-20 UNF": (0.500, 20), "5/8-18 UNF": (0.625, 18),
        "3/4-16 UNF": (0.750, 16), "1-12 UNF": (1.000, 12),
    }),
    "ACME": _unified_sizes({
        "1/4-16 ACME": (0.250, 16), "5/16-14 ACME": (0.3125, 14),
        "3/8-12 ACME": (0.375, 12), "1/2-10 ACME": (0.500, 10),
        "5/8-8 ACME": (0.625, 8), "3/4-6 ACME": (0.750, 6),
        "1-5 ACME": (1.000, 5), "1.1/4-5 ACME": (1.250, 5),
        "1.1/2-4 ACME": (1.500, 4),
    }),
    "NPT": _unified_sizes({                          # pipe OD at the gauge plane
        "1/8 NPT": (0.405, 27), "1/4 NPT": (0.540, 18), "3/8 NPT": (0.675, 18),
        "1/2 NPT": (0.840, 14), "3/4 NPT": (1.050, 14), "1 NPT": (1.315, 11.5),
        "1.1/4 NPT": (1.660, 11.5), "1.1/2 NPT": (1.900, 11.5),
        "2 NPT": (2.375, 11.5),
    }),
}

# family -> (half of the included flank angle, crest flat / pitch, radial taper).
# Every family is the SAME trapezoid with different numbers, which is why one
# section builder covers all of them.
_THREAD_FAMILY = {
    "ISO metric": (30.0, 0.125, 0.0),
    "UNC": (30.0, 0.125, 0.0),
    "UNF": (30.0, 0.125, 0.0),
    "Trapezoidal": (15.0, 0.366, 0.0),
    "ACME": (14.5, 0.3707, 0.0),
    "NPT": (30.0, 0.0381, 1.0 / 32.0),     # 1:16 on the diameter = 1:32 on radius
}


def _thread_spec(_size, _profile="ISO metric", _diameter=0.0, _pitch=0.0):
    \"\"\"Resolve a size name to (major diameter mm, pitch mm, family).

    The size list is flat and the family is read OFF the name ("M6", "Tr20x4",
    "1/4-20 UNC") rather than selected separately: a param's options cannot
    depend on another param's value, and one searchable list beats two combos
    that can disagree. `diameter`/`pitch` override whatever the table said —
    that is how a fine pitch is asked for (M8 + pitch 1.0) and how "custom"
    works at all.\"\"\"
    fam, d, p = None, 0.0, 0.0
    for family, table in _THREAD_SIZES.items():
        if _size in table:
            d, p = table[_size]
            fam = family
            break
    if fam is None:                                  # "custom"
        fam = _profile if _profile in _THREAD_FAMILY else "ISO metric"
    if _diameter:
        d = float(_diameter)
    if _pitch:
        p = float(_pitch)
    if d <= 0 or p <= 0:
        raise ValueError(
            "Thread: size 'custom' needs both `diameter` and `pitch` set — pick "
            "a standard size instead, or say how big the custom thread is.")
    return d, p, fam


def _thread_section(_fam, _p, _internal):
    \"\"\"One pitch of the axial profile: (thread depth, crest flat, half width at
    the root). Male and female are NOT two generators — on the 60 degree
    families they are the same trapezoid truncated at a different depth
    (17H/24 external, giving the ISO minor d3 = d - 1.2269p; 15H/24 internal,
    giving D1 = d - 1.0825p). That difference IS male vs female.\"\"\"
    half, crest_f, _taper = _THREAD_FAMILY[_fam]
    if _fam in ("ISO metric", "UNC", "UNF"):
        h = (15.0 if _internal else 17.0) / 24.0 * (math.sqrt(3) / 2 * _p)
    elif _fam == "Trapezoidal":                      # ISO 2904 clearance ac
        h = 0.5 * _p + (0.15 if _p <= 5 else (0.25 if _p <= 12 else 0.5))
    elif _fam == "ACME":
        h = 0.5 * _p + 0.254                         # 0.010" general purpose
    else:                                            # NPT
        h = 0.8 * _p
    c = crest_f * _p
    hw = c / 2.0 + h * math.tan(math.radians(half))
    if 2.0 * hw >= _p:
        raise ValueError(
            "Thread: a %s profile of pitch %.3fmm has no room left between "
            "turns — the flanks meet before the root does. Use a coarser pitch."
            % (_fam, _p))
    return h, c, hw


def _thread(_size="M6", _length=10.0, _internal=False, _clearance=0.3,
            _starts=1, _lefthand=False, _lead_in=True, _segments=64,
            _profile="ISO metric", _diameter=0.0, _pitch=0.0, _shape=None,
            _at_pt=None):
    \"\"\"A threaded rod (external) or the tap that cuts a nut (internal), as a Mesh.

    The female thread is not modelled directly: the tool IS the male thread
    grown by the clearance, and subtracting it from a body drills the hole and
    cuts the thread in one go — exactly what a tap does. Verified by measuring
    the boolean interference of a mating pair (M6x1): the profiles are tangent
    by construction at clearance 0 and free from 0.1mm up (residual ~0.01mm^3,
    which is manifold3d's numerical noise, not contact).

    The placement socket is `at`, NOT `origin`, and that is deliberate. The
    emitter wraps an `origin` socket around the node's WHOLE result (_at is
    applied outside the template), which with `shape` wired would displace the
    finished assembly — so a tapped hole could never be put anywhere but the
    axis. Taking the point here instead places the THREAD inside the part,
    before the boolean, which is the only useful reading. It also means a LIST
    of points drills a whole pattern of tapped holes in one node.\"\"\"
    import numpy as np
    d, p, fam = _thread_spec(_size, _profile, _diameter, _pitch)
    h, c, hw = _thread_section(fam, p, _internal)
    taper = _THREAD_FAMILY[fam][2]
    L = float(_length)
    if L <= 0:
        raise ValueError("Thread: `length` must be positive.")
    n_st = max(1, int(_starts))
    lead = p * n_st                                  # axial advance per turn
    # `clearance` loosens THIS thread: the male shrinks, the female tool grows.
    # Set it on ONE half of a mating pair — applying it to both doubles the gap.
    crest = d / 2.0 + (0.5 if _internal else -0.5) * float(_clearance)
    root = crest - h
    if root <= 0.0:
        raise ValueError(
            "Thread: %s of pitch %.3fmm cuts deeper (%.3fmm) than the %.3fmm "
            "radius — the thread would swallow its own axis." % (fam, p, h, crest))
    base = root - 0.15 * p          # reach INTO the core: the union needs real
                                    # overlap, never a tangency (OCCT's failure)

    # The section, one pitch tall. Consecutive turns of a rib abut exactly at
    # +-p/2, which is what lets them fuse into a continuous helical ridge.
    S = np.array([(base, -p / 2), (root, -p / 2), (root, -hw), (crest, -c / 2),
                  (crest, c / 2), (root, hw), (root, p / 2), (base, p / 2)])
    n = len(S)
    turns = L / lead + 1.0
    K = max(8, int(_segments * turns)) + 1
    t = np.linspace(0.0, turns, K)
    Z = (lead * t - p / 2.0)[:, None] + S[:, 1][None, :]
    R = S[:, 0][None, :] + taper * Z                 # NPT opens away from the axis

    # Connectivity is the same for every start, so build it once.
    kk = np.arange(K - 1)[:, None]
    jj = np.arange(n)[None, :]
    a0 = (kk * n + jj).ravel()
    b0 = (kk * n + (jj + 1) % n).ravel()
    side = np.concatenate([np.stack([a0, b0, b0 + n], 1),
                           np.stack([a0, b0 + n, a0 + n], 1)])
    last = (K - 1) * n
    caps = []
    for j in range(1, n - 1):                        # the section is convex: fan
        caps.append([0, j + 1, j])
        caps.append([last, last + j, last + j + 1])
    # Reversed: built inward-facing, and manifold3d reads an inverted winding as
    # NEGATIVE volume and SUBTRACTS the rib — silently, and still watertight.
    F = np.concatenate([side, np.array(caps, dtype=side.dtype)])[:, ::-1]

    mf = _mf()
    seg = max(24, int(_segments))
    # n starts = n identical ribs rotated by 2pi/n. No axial offset: rotating a
    # helix of lead n*p by 2pi/n already shifts it by exactly one pitch.
    mans = []
    for s in range(n_st):
        a = (2 * math.pi * t * (-1.0 if _lefthand else 1.0))[:, None] \
            + 2 * math.pi * s / n_st
        V = np.stack([R * np.cos(a), R * np.sin(a), Z], -1).reshape(-1, 3)
        mans.append(mf.Manifold(mf.Mesh(V.astype(np.float32),
                                        F.astype(np.uint32))))
    core = mf.Manifold.cylinder(L + 2 * p, max(root - taper * p, 1e-3),
                                max(root + taper * (L + p), 1e-3), seg,
                                False).translate([0, 0, -p])
    body = mf.Manifold.batch_boolean([core] + mans, mf.OpType.Add)
    span = 4 * (crest + taper * L) + 4
    body = body ^ mf.Manifold.cube([span, span, L], True).translate([0, 0, L / 2])

    if _lead_in and L > 3 * h:
        # A thread that starts as a knife edge is unprintable and will not
        # catch. The male gets its ends chamfered away, the female tool gets
        # them FLARED so the mouth of the hole guides the bolt in.
        def _rc(z):
            return crest + taper * z + 0.001
        if _internal:
            body = mf.Manifold.batch_boolean([
                body,
                mf.Manifold.cylinder(h, _rc(0) + h, _rc(h), seg, False),
                mf.Manifold.cylinder(h, _rc(L - h), _rc(L) + h, seg,
                                     False).translate([0, 0, L - h]),
            ], mf.OpType.Add)
        else:
            body = body ^ mf.Manifold.batch_boolean([
                mf.Manifold.cylinder(h, max(_rc(0) - h, 1e-3), _rc(h), seg, False),
                mf.Manifold.cylinder(L - 2 * h, _rc(h), _rc(L - h), seg,
                                     False).translate([0, 0, h]),
                mf.Manifold.cylinder(h, _rc(L - h), max(_rc(L) - h, 1e-3), seg,
                                     False).translate([0, 0, L - h]),
            ], mf.OpType.Add)

    out = _from_manifold(body)
    if _at_pt is not None:
        out = _at(out, _at_pt)              # place the thread, THEN cut with it
    if _shape is None:
        return out
    # The boolean nobody should have to get right by hand: a male thread ADDS to
    # the part, a female tool CUTS from it.
    return _mesh_bool("subtract" if _internal else "union", _shape, out)


def _voronoi3d(_points, _body=None, _scale=0.9):
    \"\"\"3D Voronoi cells as closed convex Mesh bodies, clipped to `body`.

    Sites are mirrored across the SIX planes of the domain box (the body's bbox
    if wired, else the points' extent) so every kept cell is finite — the 3D
    analog of _voronoi2d's trick. Each finite cell is its Voronoi vertices,
    shrunk toward the centroid by `scale`, hulled straight into a manifold
    (Manifold.hull_points — a Voronoi cell is convex by construction, the hull
    IS the cell), then intersected with the body. Mesh Subtract the shrunk
    cells from the body for a voronoi lattice. Measured: 60 sites clipped to a
    5k-triangle sphere in under 0.1s.\"\"\"
    import numpy as np
    from scipy.spatial import Voronoi
    pts = _origin_points(_points)
    if len(pts) < 2:
        return []
    if len(pts) > 2000:
        raise ValueError("Voronoi 3D: %d points — cap is 2000 (each one is a "
                         "solid cell and a boolean)." % len(pts))
    P = np.array([(p.X, p.Y, p.Z) for p in pts], dtype=float)
    body = _as_mesh(_body)
    if body is not None:
        lo, hi = body.tm.bounds
    else:
        lo, hi = P.min(axis=0), P.max(axis=0)
    pad = []
    for (x, y, z) in P:
        pad += [(2 * lo[0] - x, y, z), (2 * hi[0] - x, y, z),
                (x, 2 * lo[1] - y, z), (x, 2 * hi[1] - y, z),
                (x, y, 2 * lo[2] - z), (x, y, 2 * hi[2] - z)]
    try:
        vor = Voronoi(np.vstack([P, pad]))
    except Exception:
        raise ValueError("Voronoi 3D needs points spread in a VOLUME (>= 2, not "
                         "all coplanar) — wire a solid into Populate's region to "
                         "scatter them inside a body.")
    mf = _mf()
    s = float(_scale)
    man_body = _to_manifold(body, "Voronoi 3D") if body is not None else None
    out = []
    for i in range(len(P)):                        # original sites only
        reg = vor.regions[vor.point_region[i]]
        if not reg or -1 in reg:
            continue
        v = vor.vertices[reg]
        c = v.mean(axis=0)
        cell = mf.Manifold.hull_points((c + s * (v - c)).astype(np.float32))
        if man_body is not None:
            cell = cell ^ man_body
        m = _from_manifold(cell)
        if m is not None:
            out.append(m)
    return out


_PLATONIC_FACES = (4, 6, 8, 12, 20)


def _poly_snap(_kind, _n):
    \"\"\"Round a requested face count to one this family can actually build, and
    return (faces, k) — k being the base polygon's side count where there is one.

    There is no polyhedron for every (family, face count) pair, so the slider
    SNAPS rather than failing: a prism has k+2 faces, an antiprism 2k+2, a
    bipyramid 2k, and a triangulated hull of V vertices has exactly 2V-4.\"\"\"
    n = max(4, int(_n))
    if _kind == "platonic":
        return min(_PLATONIC_FACES, key=lambda f: (abs(f - n), f)), 0
    if _kind == "prism":
        k = max(3, n - 2)
        return k + 2, k
    if _kind == "antiprism":
        k = max(3, (n - 2) // 2)
        return 2 * k + 2, k
    if _kind == "bipyramid":
        k = max(3, n // 2)
        return 2 * k, k
    return max(4, n - n % 2), 0            # sphere: F = 2V - 4, so F is even


def _poly_ring(_k, _z, _twist=0.0):
    \"\"\"A regular _k-gon lying ON the unit sphere at height _z (hence radius
    sqrt(1-z^2)), turned by _twist of one edge.\"\"\"
    import numpy as np
    r = max(0.0, 1.0 - _z * _z) ** 0.5
    a = 2 * np.pi * (np.arange(_k) + _twist) / _k
    return np.stack([r * np.cos(a), r * np.sin(a), np.full(_k, float(_z))], axis=1)


def _poly_verts(_kind, _faces):
    \"\"\"Vertices of the requested polyhedron, ALL ON THE UNIT SPHERE.

    That constraint is what makes "the most volume for N faces" a well-posed
    question here. Unconstrained it is unbounded, and the classical isoperimetric
    version — most volume per unit SURFACE — is an OPEN problem past a handful of
    face counts, whose answers are not the shapes anyone guesses: the best
    5-faced solid is a triangular prism, not a square pyramid, and the best
    8-faced one is not the regular octahedron. So this node answers the question
    it can answer exactly: the largest member of the chosen family inscribed in a
    sphere of radius `size`. Prism and antiprism have one free proportion, found
    by scanning the hull volume; the platonics, the bipyramid and the hull of
    Fibonacci points leave nothing to choose.\"\"\"
    import numpy as np
    from scipy.spatial import ConvexHull
    n, k = _poly_snap(_kind, _faces)
    if _kind == "platonic":
        phi = (1 + 5 ** 0.5) / 2
        if n == 4:
            V = [(1, 1, 1), (1, -1, -1), (-1, 1, -1), (-1, -1, 1)]
        elif n == 8:
            V = [(1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1)]
        elif n == 20:
            V = []
            for s in (-1, 1):
                for t in (-1, 1):
                    V += [(0, s, t * phi), (s, t * phi, 0), (t * phi, 0, s)]
        else:                                  # cube, and the dodecahedron on it
            V = [(x, y, z) for x in (-1, 1) for y in (-1, 1) for z in (-1, 1)]
            if n == 12:
                for s in (-1, 1):
                    for t in (-1, 1):
                        V += [(0, s / phi, t * phi), (s / phi, t * phi, 0),
                              (t * phi, 0, s / phi)]
        P = np.array(V, dtype=float)
        return P / np.linalg.norm(P, axis=1)[:, None]
    if _kind == "bipyramid":       # every vertex on the sphere leaves no freedom
        return np.vstack([_poly_ring(k, 0.0), [(0, 0, 1.0), (0, 0, -1.0)]])
    if _kind in ("prism", "antiprism"):
        tw = 0.5 if _kind == "antiprism" else 0.0

        def vol_at(z):
            P = np.vstack([_poly_ring(k, z), _poly_ring(k, -z, tw)])
            return float(ConvexHull(P).volume), P

        # Coarse sweep, then refine around the winner: the grid alone leaves ~0.02%
        # on the table (it stops at z=0.57 where the hexagonal prism's optimum is
        # 1/sqrt(3)=0.5774, and makes the triangular antiprism miss being exactly a
        # regular octahedron). Two passes cost nothing and land on the real optimum.
        lo, hi = 0.05, 0.95
        best = None
        for _ in range(3):
            zs = np.linspace(lo, hi, 46)
            vals = [vol_at(z) for z in zs]
            i = max(range(len(zs)), key=lambda j: vals[j][0])
            best = vals[i][1]
            step = zs[1] - zs[0]
            lo, hi = max(0.01, zs[i] - step), min(0.99, zs[i] + step)
        return best
    nv = (n + 4) // 2                          # triangulated hull: F = 2V - 4
    i = np.arange(nv) + 0.5                    # Fibonacci sphere: near-uniform
    z = 1 - 2 * i / nv
    th = np.pi * (1 + 5 ** 0.5) * i
    r = np.sqrt(np.maximum(0.0, 1 - z * z))
    return np.stack([r * np.cos(th), r * np.sin(th), z], axis=1)


def _poly_solid(_V):
    \"\"\"Sew a convex point cloud into a real B-Rep solid: hull it, MERGE the
    coplanar triangles scipy returns into one polygonal face each, order that
    face's vertices around its own normal, then Shell -> Solid. The merge is what
    makes a cube six faces instead of twelve triangles — and what makes the face
    count the node advertises the face count you actually get.\"\"\"
    import numpy as np
    from scipy.spatial import ConvexHull
    h = ConvexHull(_V)
    facets = {}
    for i, eq in enumerate(h.equations):
        facets.setdefault(tuple(np.round(eq, 6)), []).append(i)
    faces = []
    for eq, tris in facets.items():
        P = _V[sorted({int(v) for t in tris for v in h.simplices[t]})]
        c = P.mean(axis=0)
        u = P[0] - c
        u = u / np.linalg.norm(u)
        w = np.cross(np.array(eq[:3], dtype=float), u)
        P = P[np.argsort(np.arctan2((P - c) @ w, (P - c) @ u))]
        faces.append(Face(Wire.make_polygon([Vector(*p) for p in P], close=True)))
    return Solid(Shell(faces))


def _polyhedron(_kind="platonic", _faces=6, _size=10.0, _as_mesh=False):
    \"\"\"The Polyhedron node. ONE vertex set feeds both lanes — a hull is a hull, so
    the B-Rep lane sews it (the default, exact planar faces you can Fillet) and the
    `mesh output` toggle hands the same points to manifold3d instead. Positioning
    is NOT done here: the emitter wraps any node with an `origin` socket in _at()
    on its own, and doing it twice would double the translation.\"\"\"
    import numpy as np
    V = _poly_verts(_kind, _faces) * float(_size)
    if _as_mesh:
        return _from_manifold(_mf().Manifold.hull_points(V.astype(np.float32)))
    return _poly_solid(V)


def _mesh_simplify(_mesh, _tolerance=0.05, _max_error=5.0):
    \"\"\"Simplify to a BOUNDED geometric deviation (manifold3d): no surface moves
    further than `tolerance`. On the raccordo: 0.07s, 147k -> 35k triangles, volume
    off by -0.10%, still watertight.

    Tolerance-driven rather than count-driven on purpose — in CAD you know how much
    error you can accept, not how many triangles you want. (The MIT count-driven
    decimators were measured and rejected: they break the part. PLAN_MESH_LANE.md §5.)

    The sharp edge, and why this node checks its own work: a tolerance at or above
    the part's feature size doesn't simplify it, it DESTROYS it — and quietly. The
    raccordo is a thin-walled shell whose mean wall (volume/area) is 1.11mm, and
    simplify tracks that exactly: 1 body and -0.2% volume at 0.5mm, still 1 body at
    1.0mm, then it TEARS — 2 bodies at 1.2mm, 3 at 1.5mm, -22% volume at 3mm. You
    cannot move a surface further than the wall is thick and still have a wall.

    So we verify the outcome rather than trust the setting: if simplify moved the
    volume more than `_max_error` percent, or broke the part into more pieces than it
    started with, that is a failure and it is reported as one. `decompose()` makes the
    piece count essentially free (~0.02s).\"\"\"
    src = _as_mesh(_mesh)
    man = _to_manifold(src, "Mesh Simplify")
    if man is None:
        return None
    simple = man.simplify(float(_tolerance))
    out = _from_manifold(simple)
    if out is None:
        return None
    v0, v1 = man.volume(), simple.volume()
    err = abs(v1 - v0) / abs(v0) * 100.0 if v0 else 0.0
    bodies0, bodies1 = len(man.decompose()), len(simple.decompose())
    if err > float(_max_error) or bodies1 > bodies0:
        wall = abs(v0) / src.area if src.area else 0.0
        raise ValueError(
            "Mesh Simplify: tolerance %gmm is too coarse for this part — %s. Its mean "
            "wall is %.2fmm (volume/area), and a tolerance near or above that collapses "
            "it. Lower the tolerance%s."
            % (float(_tolerance),
               ("it tore the part into %d pieces" % bodies1) if bodies1 > bodies0
               else ("it moved the volume by %.1f%% (limit %.1f%%)" % (err, float(_max_error))),
               wall,
               "" if bodies1 > bodies0 else " or raise `max error`"))
    return out


def _mesh_to_solid(_mesh, _max_tris=20000):
    \"\"\"The ONE bridge back to the B-Rep lane: sew every triangle into a planar face,
    then fix the shell into a solid.

    It is a node and not a cast because it is brutally expensive — ~300s on a
    147k-triangle part, and every downstream B-Rep boolean then costs ~80s on the
    147k-FACE solid it produces. The guard refuses loudly instead of hanging the app
    for five minutes; simplify first.\"\"\"
    m = _as_mesh(_mesh)
    if m is None:
        return None
    if m.n_tris > int(_max_tris):
        raise ValueError(
            "MeshToSolid refuses %d triangles (limit %d): sewing that many into a "
            "B-Rep takes minutes, and every boolean after it tens of seconds. Put a "
            "Mesh Simplify in front of it." % (m.n_tris, int(_max_tris)))
    from OCP.BRepBuilderAPI import (BRepBuilderAPI_Sewing, BRepBuilderAPI_MakePolygon,
                                    BRepBuilderAPI_MakeFace)
    from OCP.ShapeFix import ShapeFix_Shape, ShapeFix_Solid
    from OCP.TopoDS import TopoDS
    from OCP.gp import gp_Pnt
    verts = m.tm.vertices
    sew = BRepBuilderAPI_Sewing(1e-6)
    for tri in m.tm.faces:
        pts = [gp_Pnt(float(verts[i][0]), float(verts[i][1]), float(verts[i][2]))
               for i in tri]
        poly = BRepBuilderAPI_MakePolygon(pts[0], pts[1], pts[2], True)
        if not poly.IsDone():
            continue
        face = BRepBuilderAPI_MakeFace(poly.Wire())
        if face.IsDone():
            sew.Add(face.Face())
    sew.Perform()
    fixer = ShapeFix_Shape(ShapeFix_Solid().SolidFromShell(
        TopoDS.Shell_s(sew.SewedShape())))
    fixer.Perform()
    return Solid(fixer.Shape())


# --- print physics (PLAN_PRINT_PHYSICS.md) ---------------------------------
# An FDM part is ANISOTROPIC: the bond between layers is roughly a third to two
# thirds of the strength within a layer, depending on material and temperature. So
# orientation is not a convenience — it decides where the part breaks. Everything
# below measures a mesh SITTING ON THE BED (z=0), and it is a heuristic, not an FEA:
# it captures the dominant failure mode (the part splits at the glued interface with
# the least area) and says nothing about stress concentration around a hole.


def _sections(_mesh, _n=48):
    \"\"\"Cross-section area up Z. manifold3d slices in ~0.01s for 80 sections, so
    scoring a hundred candidate orientations is free.\"\"\"
    import numpy as _np
    tm = _mesh.tm
    z0, z1 = float(tm.bounds[0][2]), float(tm.bounds[1][2])
    if z1 - z0 < 1e-6:
        return _np.array([]), _np.array([])
    try:
        man = _to_manifold(_mesh, "the print check")
    except Exception:
        return _np.array([]), _np.array([])   # not watertight: no honest section area
    zs = _np.linspace(z0 + (z1 - z0) * 0.02, z1 - (z1 - z0) * 0.02, int(_n))
    return _np.array([man.slice(float(z)).area() for z in zs]), zs


def _print_metrics(_mesh, _angle=45.0, _layer=0.2, _nsec=48):
    \"\"\"Measure one orientation. The mesh must already sit on the bed.

    The faces ON THE BED are excluded from the overhang: a flat base points straight
    down too, and counting it as an overhang — the classic way to get this wrong —
    makes a part that needs no support at all look like the worst option there is.\"\"\"
    import numpy as _np
    tm = _mesh.tm
    n, a = tm.face_normals, tm.area_faces
    zc = tm.triangles[:, :, 2].mean(axis=1)
    z0 = float(tm.bounds[0][2])
    crit = math.cos(math.radians(float(_angle)))
    down = n[:, 2] < -crit                      # steeper than the printer can bridge
    bed = down & (zc < z0 + max(float(_layer), 0.05) * 2.0)
    over = down & ~bed
    areas, zs = _sections(_mesh, _nsec)
    i = int(_np.argmin(areas)) if len(areas) else -1
    return {
        "support_area": float(a[over].sum()),
        # what the support COSTS is not its footprint but how far it must reach down
        "support_vol": float((a[over] * (zc[over] - z0)).sum()),
        "bed_area": float(a[bed].sum()),
        "height": float(tm.bounds[1][2] - z0),
        "weak_area": float(areas[i]) if i >= 0 else 0.0,
        "weak_z": float(zs[i]) if i >= 0 else 0.0,
        "sectioned": i >= 0,
        "over_mask": over,
        "n_over": int(over.sum()),
    }


def _support_body(_mesh, _angle=45.0, _layer=0.2, _clearance=0.2):
    \"\"\"The support material itself, as a body you can look at — not an estimate of it.

    Under every overhanging triangle, drop a prism to the bed. Union the lot, subtract the
    part (and the part shifted down by `clearance`, which is what carves the gap the
    support must leave under the face, or it welds itself on). What is left IS the support:
    its volume is grams, and you can preview it.

    `area x height above the bed` — the cheap proxy the search falls back on — is not this
    number and cannot be: it counts the column under an overhang even where the part
    itself is already sitting in the way. On a sphere of r=20 on the bed this returns
    1.63 cm3 against 1.73 cm3 worked out with a pencil (the rest is tessellation and the
    clearance gap). It costs 0.58s on a 20k-triangle mesh, so it is affordable per node
    and NOT free inside a search over every pose — hence the guard in _orient_plan.\"\"\"
    import numpy as _np
    m = _as_mesh(_mesh)
    if m is None:
        return None
    tm = m.tm
    met = _print_metrics(m, _angle, _layer, _nsec=2)
    over = _np.where(met["over_mask"])[0]
    z0 = float(tm.bounds[0][2])
    if not len(over):
        return None
    mf = _mf()
    prisms = []
    for fi in over:
        tri = tm.triangles[fi]
        if float(tm.area_faces[fi]) < 1e-9 or float(tri[:, 2].max()) - z0 < 0.01:
            continue                     # a degenerate face, or one already on the bed
        v = _np.array([[p[0], p[1], p[2]] for p in tri]
                      + [[p[0], p[1], z0] for p in tri], dtype=_np.float32)
        # the face's own normal points DOWN (it is an overhang), so the prism's outward
        # normal there points UP: the top triangle is the face, wound the other way.
        f = _np.array([[0, 2, 1], [3, 4, 5],
                       [0, 1, 4], [0, 4, 3],
                       [1, 2, 5], [1, 5, 4],
                       [2, 0, 3], [2, 3, 5]], dtype=_np.uint32)
        prisms.append(mf.Manifold(mf.Mesh(v, f)))
    if not prisms:
        return None
    col = mf.Manifold.batch_boolean(prisms, mf.OpType.Add)
    part = _to_manifold(m, "the support volume")
    blocker = part + part.translate((0.0, 0.0, -float(_clearance)))
    return _from_manifold(col - blocker)


def _support_report(_mesh, _angle=45.0, _layer=0.2, _clearance=0.2, _density=1.24):
    \"\"\"The support body, in the units that hurt — and NOT pretending they are grams on the
    spool. This is the ENVELOPE: a slicer fills it with a 10-20% lattice, so the plastic
    that actually goes through the nozzle is a fraction of it. Quoting the solid mass as
    the print cost would overstate it five-fold, and a number that flatters itself is
    worse than no number.\"\"\"
    s = _support_body(_mesh, _angle, _layer, _clearance)
    if s is None:
        return None, "support     : none at all — it prints as it stands"
    cm3 = s.volume / 1000.0
    return s, ("support     : %.2f cm3 of envelope  (%.1f g of PLA if it were solid; a "
               "slicer fills it\\n              sparse, so scale by your support density — "
               "and none of that touches\\n              the hour you will spend picking "
               "it off)" % (cm3, cm3 * float(_density)))


def _bed_drop(_shape, _center=True, _clearance=0.0):
    \"\"\"Sit a shape on the bed: its lowest point goes to z=0. Works on both lanes —
    it measures on the mesh and moves the original, so a solid stays a solid.

    It measures on the TESSELLATION rather than Shape.bounding_box() on purpose: the
    fast OCCT box is oversized (which is why the live view tags its bbox `approx`),
    and a part dropped by an oversized box hovers above the bed by up to 1% of its
    size — invisible on screen, and a failed first layer.\"\"\"
    if _shape is None:
        return None
    m = _as_mesh(_shape)
    if m is None:
        return _shape
    b = m.tm.bounds
    dz = -float(b[0][2]) + float(_clearance)
    dx = dy = 0.0
    if _center:
        dx = -float(b[0][0] + b[1][0]) / 2.0
        dy = -float(b[0][1] + b[1][1]) / 2.0
    return _move(_shape, None, dx, dy, dz)


# Coefficient of restitution on a hard bed, per material. Fixed values, and
# honest about being a caricature: real restitution depends on both bodies,
# the impact speed and the geometry. What matters here is the CONTRAST —
# rubber keeps bouncing, lead lands with one dead thud.
_DROP_E = {"plastic": 0.55, "rubber": 0.85, "steel": 0.65, "wood": 0.45,
           "lead": 0.08, "clay": 0.0}

# The fluid the scene is IMMERSED in (Drop's `medium` param): density kg/m^3,
# dynamic viscosity Pa*s, and whether it is a LIQUID. That last flag is not
# bookkeeping: a liquid has a surface and fills the scene only up to `level`,
# while a gas surrounds everything there is. Conflate them and a wind in air
# pushes on nothing at all, because every body sits "above the waterline".
_MEDIUM = {"vacuum": (0.0, 0.0, False), "air": (1.2, 1.8e-5, False),
           "water": (1000.0, 1.0e-3, True), "oil": (900.0, 0.08, True),
           "honey": (1420.0, 10.0, True)}

# Density of the PART, kg/m^3, keyed by the same `material` that picks the
# restitution above. Until now `material` only chose how bouncy the landing was;
# with a medium in the room it also decides whether the thing floats.
_MATERIAL_RHO = {"plastic": 1240.0, "rubber": 1100.0, "steel": 7850.0,
                 "wood": 600.0, "lead": 11340.0, "clay": 1900.0}


def _medium_units(_medium, _material):
    \"\"\"(rho_rel, mu_sim, is_liquid) — the medium expressed in the SOLVER's units,
    and this conversion is the whole reason buoyancy comes out right.

    _dyn_sim works in millimetres with g = 9810 mm/s^2 and baseMass = the hull
    VOLUME in mm^3, i.e. every part has density 1 mass-unit/mm^3 BY CONSTRUCTION.
    Gravity and contact never notice (both are invariant under a global mass
    scaling), but buoyancy and drag depend on the ABSOLUTE ratio between the
    fluid's density and the part's — get the units wrong and wood sinks in water
    while every test still passes.

    So nothing here touches baseMass. Everything is expressed RELATIVE to the
    part: rho_rel = rho_fluid / rho_material makes the fluid's density come out
    as rho_rel mass-units/mm^3, buoyancy is then rho_rel * m * g, and the drag
    density is rho_rel directly. Viscosity carries a factor for the mm/kg mix:
    mu [kg/(m s)] -> mass-unit/(mm s) is mu * 1e6 / rho_material.

    A vacuum gives (0, 0), so every force added for a medium vanishes EXACTLY
    and a scene with no medium behaves bit-for-bit as it did before.\"\"\"
    rho_f, mu_f, liq = _MEDIUM.get(str(_medium), (0.0, 0.0, False))
    rho_p = _MATERIAL_RHO.get(str(_material), 1240.0)
    if rho_f <= 0.0:
        return 0.0, 0.0, False
    return rho_f / rho_p, mu_f * 1e6 / rho_p, liq


def _drop_segs(_e):
    \"\"\"Normalised bounce segments (duration, up-speed): the first fall lasts 1
    time unit and lands at speed 2 (g=2, h0=1), then a geometric series of
    parabolas, each keeping _e of the impact speed, until the apex sinks below
    0.1% of the drop. Everything scales: real seconds are these times t0.\"\"\"
    e = max(0.0, min(float(_e), 0.95))
    segs = [(1.0, None)]
    v, apex = 2.0, 1.0
    for _ in range(60):
        v *= e
        apex *= e * e
        if apex < 1e-3:
            break
        segs.append((v, v))            # duration 2v/g = v when g=2
    return segs


def _drop_height(_segs, _tnorm):
    \"\"\"Height (in h0=1 units) at normalised time _tnorm along the bounce.\"\"\"
    tau = _tnorm
    for d, up in _segs:
        if tau <= d:
            if up is None:
                return max(1.0 - tau * tau, 0.0)
            return max(up * tau - tau * tau, 0.0)
        tau -= d
    return 0.0


def _rodrigues(_e, _ang):
    import numpy as _np
    K = _np.array([[0.0, -_e[2], _e[1]], [_e[2], 0.0, -_e[0]], [-_e[1], _e[0], 0.0]])
    return _np.eye(3) + math.sin(_ang) * K + (1.0 - math.cos(_ang)) * (K @ K)


def _support_pick(_C2, _com2, _eps):
    \"\"\"The stability geometry shared by the bed cascade and the pile tips:
    given the 2D shadow of the contact points and the com's shadow, return
    (None, None) when the com is INSIDE the support (at rest), else the
    closest boundary point q and, when q lies in an edge's interior, that
    edge — the pivot the part will tip about.\"\"\"
    import numpy as _np
    C2 = _C2
    if len(C2) >= 3:
        try:
            from scipy.spatial import ConvexHull as _CH2
            poly = C2[_CH2(C2).vertices]               # ccw
        except Exception:
            poly = None                                # collinear contacts
        if poly is not None:
            if all((poly[(i + 1) % len(poly)][0] - poly[i][0]) * (_com2[1] - poly[i][1])
                   - (poly[(i + 1) % len(poly)][1] - poly[i][1]) * (_com2[0] - poly[i][0])
                   >= -_eps for i in range(len(poly))):
                return None, None                      # com inside: at rest
            C2 = poly
    if len(C2) == 1:
        return C2[0], None
    n2, best = len(C2), None
    for i in range(n2 if n2 > 2 else 1):
        a, b = C2[i], C2[(i + 1) % n2]
        ed = b - a
        L2 = float(ed @ ed)
        tp = 0.0 if L2 < 1e-18 else max(0.0, min(1.0, float((_com2 - a) @ ed) / L2))
        cp = a + tp * ed
        d2 = float((_com2 - cp) @ (_com2 - cp))
        if best is None or d2 < best[0]:
            best = (d2, cp, a, b, tp)
    _, q, a, b, tp = best
    return q, ((a, b) if 1e-7 < tp < 1.0 - 1e-7 else None)


def _pivot_axes(_q, _seg, _com, _p3, _eps):
    \"\"\"Candidate tip axes (horizontal, through _p3), sense chosen so gravity
    does the tipping. Balanced ties return both senses (edge) or the compass
    (point) — the caller's energy guard decides which, if any, is a real
    descent.\"\"\"
    import numpy as _np
    u = _com[:2] - _q
    if _seg is not None:
        e3 = _np.array([_seg[1][0] - _seg[0][0], _seg[1][1] - _seg[0][1], 0.0])
        e3 /= _np.linalg.norm(e3)
        if float(u @ u) > _eps * _eps:
            return [e3] if _np.cross(e3, _com - _p3)[2] < 0.0 else [-e3]
        return [e3, -e3]
    if float(u @ u) > _eps * _eps:
        d3 = _np.array([u[0], u[1], 0.0]) / math.sqrt(float(u @ u))
        return [_np.cross(_np.array([0.0, 0.0, 1.0]), d3)]
    return [_np.array([1.0, 0.0, 0.0]), _np.array([-1.0, 0.0, 0.0]),
            _np.array([0.0, 1.0, 0.0]), _np.array([0.0, -1.0, 0.0])]


def _settle_plan(_pts, _com, _max_steps=40):
    \"\"\"The topple cascade: quasi-static rigid settling on the bed (z=0), played
    out on the convex hull. Returns (steps, settled) — each step is (pivot,
    axis, angle_deg, seconds) in bed coordinates, replayed in order (a partial
    last step is a scrub position).

    The mechanics: a resting body is stable iff its centre of mass projects
    inside the support polygon — the same test OrientForPrint uses to ENUMERATE
    the stable poses; this walks the PATH between them. If the com is outside,
    gravity tips the body about the nearest support edge (or corner), it rolls
    onto the next hull facet, and the loop repeats. Two rules carry all the
    honesty: every step must strictly LOWER the centre of mass (the energy
    guard — a tessellated sphere \"toppling\" facet to facet releases nothing
    and is declared at rest, where a cube balanced on an edge drops its centre
    by 20% and goes over), and perfectly balanced ties pick a deterministic
    side (a real part would be tipped by the first draught; a graph must give
    the same answer twice).\"\"\"
    import numpy as _np
    g = 9810.0
    pts = _np.asarray(_pts, dtype=float).copy()
    com = _np.asarray(_com, dtype=float).copy()
    scale = float(_np.linalg.norm(pts.max(0) - pts.min(0))) or 1.0
    eps_c = 1e-5 * scale               # this close to the bed = touching
    eps_t = 1e-6 * scale               # com-over-support tie tolerance

    def _first_touch(p, e):
        # smallest positive rotation about the horizontal axis (p, e) at which
        # some hull vertex reaches the bed: z(phi) = A cos(phi) + B sin(phi)
        r = pts - p
        A = r[:, 2]
        Bz = _np.cross(_np.broadcast_to(e, r.shape), r)[:, 2]
        best = None
        for a, b in zip(A, Bz):
            if a * a + b * b < (1e-9 * scale) ** 2:
                continue               # on the axis: it IS the contact
            phi = math.atan2(-a, b) % math.pi
            if phi < 1e-6:
                phi += math.pi
            if best is None or phi < best:
                best = phi
        return best

    steps = []
    for _ in range(int(_max_steps)):
        pts[:, 2] -= pts[:, 2].min()
        com2 = com[:2]
        C2 = pts[pts[:, 2] < eps_c][:, :2]
        if len(C2) == 0:
            return steps, False
        q, seg = _support_pick(C2, com2, eps_t)
        if q is None:
            return steps, True                         # com inside: at rest
        p3 = _np.array([q[0], q[1], 0.0])
        took = False
        for e3 in _pivot_axes(q, seg, com, p3, eps_t):
            th = _first_touch(p3, e3)
            if th is None or th > math.pi - 1e-6:
                continue
            R = _rodrigues(e3, th)
            ncom = R @ (com - p3) + p3
            npts = (R @ (pts - p3).T).T + p3
            if com[2] - (ncom[2] - npts[:, 2].min()) <= max(1e-4 * scale, 1e-7):
                continue                               # energy guard: no release, no
            rc = com - p3                              # topple (rolling, or uphill)
            rperp = rc - float(rc @ e3) * e3
            tau = 2.0 * math.sqrt(max(float(_np.linalg.norm(rperp)), 1e-3) * th / g)
            steps.append((tuple(p3), tuple(e3), math.degrees(th), tau))
            pts, com = npts, ncom
            took = True
            break
        if not took:
            return steps, True                         # balanced / rolling: at rest
    return steps, False                                # cap hit: report, don't loop


def _bed_frame(_plane):
    # (origin, basis) of the bed: columns of B are its x/y/z dirs, world frame
    import numpy as _np
    if isinstance(_plane, Plane):
        o = _np.array(tuple(_plane.origin), dtype=float)
        B = _np.column_stack([_np.array(tuple(d), dtype=float)
                              for d in (_plane.x_dir, _plane.y_dir, _plane.z_dir)])
        return o, B
    return _np.zeros(3), _np.eye(3)


def _drop_apply(_shape, _B, _o, _ops):
    \"\"\"Seat _shape at one moment of its journey: _ops is the ordered event
    prefix — ("t", dz) translations along the bed normal and ("r", p, ax, deg)
    rotations in bed coordinates — applied in sequence on either lane.\"\"\"
    import numpy as _np
    n = _B[:, 2]
    if _is_mesh(_shape):
        M = _np.eye(4)
        for op in _ops:
            if op[0] == "t":
                Tm = _np.eye(4)
                Tm[:3, 3] = op[1] * n
                M = Tm @ M
            elif op[0] == "t3":
                Tm = _np.eye(4)
                Tm[:3, 3] = _B @ _np.asarray(op[1])
                M = Tm @ M
            else:
                M = _tm().transformations.rotation_matrix(
                    math.radians(op[3]), _B @ _np.asarray(op[2]),
                    _B @ _np.asarray(op[1]) + _o) @ M
        return _shape.transformed(M)
    s = _shape
    moved = False
    for op in _ops:
        if op[0] == "t":
            s = _move(s, None, float(op[1] * n[0]), float(op[1] * n[1]), float(op[1] * n[2]))
        elif op[0] == "t3":
            v = _B @ _np.asarray(op[1])
            s = _move(s, None, float(v[0]), float(v[1]), float(v[2]))
        else:
            pw = _B @ _np.asarray(op[1]) + _o
            aw = _B @ _np.asarray(op[2])
            s = s.rotate(Axis((pw[0], pw[1], pw[2]), (aw[0], aw[1], aw[2])), op[3])
        moved = True
    if not moved:
        s = _move(s, None, 0.0, 0.0, 0.0)              # a COPY even at rest (tags ride results)
    return s


def _drop(_shape, _plane=None, _t=1.0, _material="plastic", _settle=True,
          _collide=False, _container=None, _grip=1.0, _motion=None, _owner_ids=None,
          _shape_ids=None, _wind=None, _medium="vacuum", _drag=1.0, _level=100.0):
    \"\"\"A real fall onto the plane, scrubbed by _t: 0 = where the part is now,
    1 = at rest. The part falls, BOUNCES (each impact keeps _DROP_E of its
    speed), and — with `settle` — TOPPLES: once the bounces die, the quasi-
    static cascade of _settle_plan tips it about its support edges until its
    centre of mass sits over the contact polygon. With `collide` and several
    shapes wired into the SAME node they fall as ONE SCENE instead of a fan
    (_drop_collide): sequentially, each onto the bed or onto the parts already
    down. A `container` is an immovable collider they land IN — a bowl, a tray —
    kept concave rather than hulled, and it turns scene mode on by itself (there
    is no other way to honour it, and one part falling into a bowl is the point).
    With a `motion` plan wired in, that container stops being furniture: it tilts,
    shakes or spins on the same timeline, and the parts answer to it through
    contact alone (_container_motion / _motion_driver).
    A `wind` plan, or any `medium` other than vacuum, puts the whole scene in a
    fluid: drag, buoyancy and a gust that can blow the pile over. Like a
    container, either of them turns scene mode on by itself — the analytic path
    below has nowhere to apply a force, so a wind reaching it would be ignored in
    silence, which is the worst outcome available.
    Works on both lanes: it measures on the mesh and transforms the ORIGINAL, so
    a solid stays a solid. A part starting under the plane surfaces linearly —
    it cannot fall.\"\"\"
    _fluid = _wind is not None or str(_medium) not in ("vacuum", "None")
    if (_container is not None or _fluid
            or (_collide and isinstance(_shape, (list, tuple)))):
        shapes = list(_shape) if isinstance(_shape, (list, tuple)) else [_shape]
        out = _drop_collide(shapes, _plane, _t, _material, _settle, _container,
                            _grip, _motion, _owner_ids, _shape_ids,
                            _wind, _medium, _drag, _level)
        return out if isinstance(_shape, (list, tuple)) else (out[0] if out else None)
    if _shape is None:
        return None
    m = _as_mesh(_shape)
    if m is None:
        return _shape
    import numpy as _np
    o, B = _bed_frame(_plane)
    V = (m.tm.vertices - o) @ B                        # bed coordinates
    h0 = float(V[:, 2].min())
    t = max(0.0, min(float(_t), 1.0))
    g = 9810.0
    steps = []
    if _settle:
        tm_ = m.tm
        try:
            cw = _np.asarray(tm_.center_mass, dtype=float)
            if not (tm_.is_watertight and float(tm_.volume) > 1e-9):
                raise ValueError                       # open patch: mass centre is a lie
        except Exception:
            cw = _np.asarray(tm_.bounds, dtype=float).mean(axis=0)
        com = (cw - o) @ B
        com[2] -= h0
        try:
            from scipy.spatial import ConvexHull as _CH
            hp = V[_CH(V, qhull_options="QJ").vertices].copy()
        except Exception:
            hp = V.copy()
        hp[:, 2] -= h0
        steps, _ok = _settle_plan(hp, com)
    segs = _drop_segs(_DROP_E.get(str(_material), 0.55))
    tot_n = sum(d for d, _ in segs)
    t0 = math.sqrt(2.0 * abs(h0) / g)
    Tb = t0 * (tot_n if h0 > 0.0 else 1.0)             # bounce (or surfacing) seconds
    Ts = sum(s[3] for s in steps)                      # topple seconds
    T = Tb + Ts
    if T <= 1e-12:
        return _shape                                  # already at rest, already stable
    n = B[:, 2]
    # The whole journey, as plain data riding on the result (mesh_extractor lifts
    # it into the preview entry as `anim`): the editor replays it in the browser
    # at 60fps while the slider drags — same math, world coordinates, plus the t
    # THIS preview was baked at, so the browser can move relative to it.
    plan = {"t": float(t), "T": float(T), "Tb": float(Tb), "h0": float(h0),
            "tot_n": float(tot_n),
            "n": [float(n[0]), float(n[1]), float(n[2])],
            "segs": [[float(d), None if up is None else float(up)]
                     for d, up in segs],
            "steps": [{"p": [float(x) for x in (B @ _np.asarray(p) + o)],
                       "ax": [float(x) for x in (B @ _np.asarray(ax))],
                       "deg": float(deg), "du": float(du)}
                      for (p, ax, deg, du) in steps]}

    def _tag(_res):
        try:
            _res._noodle_anim = plan
        except Exception:
            pass
        return _res

    tau = t * T
    if tau < Tb or not steps:                          # still in the air
        f = tau / Tb if Tb > 0.0 else 1.0
        h = h0 * (1.0 - f) if h0 <= 0.0 else h0 * _drop_height(segs, f * tot_n)
        return _tag(_drop_apply(_shape, B, o, [("t", float(h - h0))]))
    ops = [("t", float(-h0))]
    left = tau - Tb                                    # landed: replay the topples
    for (p, ax, deg, du) in steps:
        if left >= du - 1e-12:
            ops.append(("r", p, ax, deg))
            left -= du
        else:
            fr = max(0.0, left / du)
            ops.append(("r", p, ax, deg * fr * fr))    # ease-in: a topple starts slow
            break
    return _tag(_drop_apply(_shape, B, o, ops))


def _quat_mat(_q):
    # 3x3 from a pybullet quaternion (x, y, z, w)
    import numpy as _np
    x, y, z, w = float(_q[0]), float(_q[1]), float(_q[2]), float(_q[3])
    return _np.array([
        [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
        [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
        [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]])


def _quat_slerp(_qa, _qb, _f):
    import numpy as _np
    qa = _np.asarray(_qa, dtype=float)
    qb = _np.asarray(_qb, dtype=float)
    d = float(qa @ qb)
    if d < 0.0:
        qb, d = -qb, -d
    if d > 0.9995:
        q = qa + _f * (qb - qa)
        return q / _np.linalg.norm(q)
    th = math.acos(max(-1.0, min(1.0, d)))
    return (math.sin((1 - _f) * th) * qa + math.sin(_f * th) * qb) / math.sin(th)


def _mat_quat(_R):
    \"\"\"3x3 rotation -> pybullet quaternion (x, y, z, w). Shepperd's branch: pick
    the largest diagonal term so the divisor is never near zero.\"\"\"
    import numpy as _np
    R = _np.asarray(_R, dtype=float)
    tr = R[0, 0] + R[1, 1] + R[2, 2]
    if tr > 0.0:
        s = math.sqrt(tr + 1.0) * 2.0
        return [(R[2, 1] - R[1, 2]) / s, (R[0, 2] - R[2, 0]) / s,
                (R[1, 0] - R[0, 1]) / s, 0.25 * s]
    i = int(_np.argmax([R[0, 0], R[1, 1], R[2, 2]]))
    j, k = (i + 1) % 3, (i + 2) % 3
    s = math.sqrt(max(1.0 + R[i, i] - R[j, j] - R[k, k], 1e-30)) * 2.0
    q = [0.0, 0.0, 0.0, (R[k, j] - R[j, k]) / s]
    q[i], q[j], q[k] = 0.25 * s, (R[j, i] + R[i, j]) / s, (R[k, i] + R[i, k]) / s
    return q


def _container_motion(_offset=None, _x=0.0, _y=0.0, _z=0.0,
                      _rx=0.0, _ry=0.0, _rz=0.0, _pivot=None,
                      _cycles=0.0, _duration=1.0, _delay=0.0, _easing="smooth"):
    \"\"\"A prescribed motion for a Drop `container`: the bowl/tray/crate stops being
    furniture and becomes the thing that DOES something — tilt it and it pours,
    shake it and the pile packs, spin it and the contents lag behind.

    It is deliberately generic rather than a menu of presets: one translation, one
    rotation, and `cycles`, which chooses between the two shapes of motion anyone
    actually wants. cycles = 0 is a RAMP — go there once and stay (tilt, pour,
    tip a crate over). cycles > 0 is an OSCILLATION about the start pose (shake,
    stir, vibrate, tap). Every preset falls out of that: pour = rotate 110 deg,
    cycles 0; shake = move 10mm, cycles 8; centrifuge = rotate z 720.

    This is NOT gravity and NOT a fall — it is a motion you dictate, and the parts
    inside respond to it through contact and friction alone. Returns a plain plan
    dict; `_motion_driver` turns it into the pose(t) the solver drives.\"\"\"
    def _v3(v, fb):
        if v is None:
            return [float(fb[0]), float(fb[1]), float(fb[2])]
        if hasattr(v, "X"):
            return [float(v.X), float(v.Y), float(v.Z)]
        try:
            s = list(v)[:3]
            return [float(s[0]), float(s[1]), float(s[2])]
        except Exception:
            return [float(fb[0]), float(fb[1]), float(fb[2])]
    return {"move": _v3(_offset, (_x, _y, _z)),
            "rot": [float(_rx), float(_ry), float(_rz)],
            "pivot": None if _pivot is None else _v3(_pivot, (0.0, 0.0, 0.0)),
            "cycles": max(0.0, float(_cycles)),
            "duration": max(1e-3, float(_duration)),
            "delay": max(0.0, float(_delay)),
            "easing": str(_easing)}


def _motion_driver(_plan, _B, _o, _pivot_bed):
    \"\"\"Turn a motion plan into `pose(tau) -> (position, quaternion)` for the static
    rig, in BED coordinates (where the colliders live).

    The user dictates the motion in WORLD xyz — that is how they think about a
    tray — so both the displacement and the rotation axes are carried into the bed
    frame here: R_bed = B^T R_world B, and a rotation about pivot p becomes the
    base position p - R p (bullet poses a body as x -> R x + pos, so that is the
    only way to make it turn about anything other than the bed origin).\"\"\"
    import numpy as _np
    if _plan is None:
        return None, 0.0
    mv = _np.asarray(_plan["move"], dtype=float)
    rot = _np.asarray(_plan["rot"], dtype=float)
    dur, dly = float(_plan["duration"]), float(_plan["delay"])
    cyc, ease = float(_plan["cycles"]), str(_plan.get("easing", "smooth"))
    p_b = (_np.asarray(_plan["pivot"], dtype=float) - _o) @ _B \
        if _plan.get("pivot") is not None else _np.asarray(_pivot_bed, dtype=float)
    d_b = mv @ _B                                      # world displacement -> bed
    end = dly + dur

    def _phase(tau):
        u = (float(tau) - dly) / dur
        if u <= 0.0:
            return 0.0
        if cyc > 0.0:
            # An oscillation ABOUT the start pose, and it must return to it: past
            # the end the rig is parked where it began, not frozen mid-swing.
            return math.sin(2.0 * math.pi * cyc * min(u, 1.0)) if u <= 1.0 else 0.0
        u = min(u, 1.0)
        return u * u * (3.0 - 2.0 * u) if ease == "smooth" else u

    def pose(tau):
        s = _phase(tau)
        a = _np.radians(rot * s)
        ca, sa = _np.cos(a), _np.sin(a)
        Rx = _np.array([[1, 0, 0], [0, ca[0], -sa[0]], [0, sa[0], ca[0]]])
        Ry = _np.array([[ca[1], 0, sa[1]], [0, 1, 0], [-sa[1], 0, ca[1]]])
        Rz = _np.array([[ca[2], -sa[2], 0], [sa[2], ca[2], 0], [0, 0, 1]])
        R_b = _B.T @ (Rz @ Ry @ Rx) @ _B               # world euler -> bed frame
        return p_b - R_b @ p_b + s * d_b, _mat_quat(R_b)

    return pose, end


def _wind(_direction=None, _origin=None, _dx=1.0, _dy=0.0, _dz=0.0,
          _speed=2000.0, _kind="uniform", _spread=25.0, _radius=50.0,
          _turbulence=0.0, _duration=3.0, _delay=0.0, _ramp="smooth"):
    \"\"\"A moving fluid, as a plan. Pure data — no geometry, no engine, no side
    effect — exactly like `_container_motion`, which is the node this one copies.
    `_wind_driver` turns it into the velocity field the solver reads, and
    `_wind_tunnel` reads the same plan to set its inlet.

    Three shapes of flow, because they cover what anyone actually asks for:
      uniform  a steady stream, the same everywhere (weather, a duct, a tunnel)
      jet      a cone from a point, 1/r^2 (a fan, a nozzle, a leaf blower)
      vortex   swirl about an axis, Rankine (a whirlwind, a stirred tank)

    Speeds are mm/s, to match the rest of the solver: 2000 mm/s = 2 m/s is a
    stiff breeze. The wind is ON for `duration` seconds after `delay`, ramps in
    and out over a tenth of that, and is gone afterwards so the scene can settle.\"\"\"
    def _v3(v, fb):
        if v is None:
            return [float(fb[0]), float(fb[1]), float(fb[2])]
        if hasattr(v, "X"):
            return [float(v.X), float(v.Y), float(v.Z)]
        try:
            s = list(v)[:3]
            return [float(s[0]), float(s[1]), float(s[2])]
        except Exception:
            return [float(fb[0]), float(fb[1]), float(fb[2])]
    return {"kind": str(_kind),
            "dir": _v3(_direction, (_dx, _dy, _dz)),
            "origin": None if _origin is None else _v3(_origin, (0.0, 0.0, 0.0)),
            "speed": float(_speed),
            "spread": max(1.0, min(float(_spread), 89.0)),
            "radius": max(1e-3, float(_radius)),
            "turbulence": max(0.0, min(float(_turbulence), 1.0)),
            "duration": max(1e-3, float(_duration)),
            "delay": max(0.0, float(_delay)),
            "ramp": str(_ramp)}


def _wind_driver(_plan, _B, _o):
    \"\"\"Turn a wind plan into `u(pos_bed, tau) -> velocity_bed`, plus the time the
    wind stops blowing.

    Same frame problem as `_motion_driver`, same answer: the user dictates the
    wind in WORLD xyz because that is how a wind is thought about, while the
    colliders live in BED coordinates — so the direction is carried over as
    `d @ B` and the source point as `(origin - o) @ B`. Get this wrong and the
    fan blows sideways on a tilted bed, which looks plausible and is not.

    Turbulence is a handful of random Fourier modes with a FIXED seed drawn
    inside this function. That is deliberate: `_MEMO_NONDET` matches the emitted
    line, so a seed living here keeps the node memo-cacheable, exactly as
    PopulateGeometry's does. It also keeps a run reproducible, which a physics
    result has to be.\"\"\"
    import numpy as _np
    if _plan is None:
        return None, 0.0
    kind = str(_plan.get("kind", "uniform"))
    d = _np.asarray(_plan["dir"], dtype=float)
    n = float(_np.linalg.norm(d))
    d_b = (d / n) @ _B if n > 1e-12 else _np.array([1.0, 0.0, 0.0]) @ _B
    org_b = ((_np.asarray(_plan["origin"], dtype=float) - _o) @ _B
             if _plan.get("origin") is not None else _np.zeros(3))
    spd = float(_plan["speed"])
    cos_lim = math.cos(math.radians(float(_plan["spread"])))
    rad = float(_plan["radius"])
    turb = float(_plan["turbulence"])
    dur, dly = float(_plan["duration"]), float(_plan["delay"])
    ramp = str(_plan.get("ramp", "smooth"))
    end = dly + dur

    # Fixed-seed Fourier modes: smooth in space AND time, and reproducible.
    rs = _np.random.RandomState(20260728)
    modes = rs.normal(size=(4, 3)) / max(rad, 1e-3)
    phase = rs.uniform(0.0, 2.0 * math.pi, size=(4, 3))
    omega = rs.uniform(1.0, 4.0, size=4)
    amps = rs.normal(size=(4, 3))

    def _gust(tau):
        \"\"\"0 -> 1 -> 0: in over a tenth of the run, out over the last tenth.\"\"\"
        u = (float(tau) - dly) / dur
        if u <= 0.0 or u >= 1.0:
            return 0.0
        if ramp != "smooth":
            return 1.0
        edge = 0.1
        s = min(u / edge, (1.0 - u) / edge, 1.0)
        return s * s * (3.0 - 2.0 * s)

    def u(pos, tau):
        g = _gust(tau)
        if g <= 0.0:
            return _np.zeros(3)
        p = _np.asarray(pos, dtype=float)
        if kind == "jet":
            r = p - org_b
            dist = float(_np.linalg.norm(r))
            if dist < 1e-9:
                return _np.zeros(3)
            rh = r / dist
            c = float(_np.dot(rh, d_b))
            if c <= cos_lim:                       # outside the cone: still air
                return _np.zeros(3)
            # Cosine taper to the cone edge, 1/r^2 past the reference radius.
            taper = (c - cos_lim) / max(1.0 - cos_lim, 1e-9)
            fall = 1.0 / max(dist / rad, 1.0) ** 2
            v = rh * (spd * taper * fall)
        elif kind == "vortex":
            r = p - org_b
            axial = float(_np.dot(r, d_b))
            perp = r - axial * d_b
            rp = float(_np.linalg.norm(perp))
            if rp < 1e-9:
                return _np.zeros(3)
            tang = _np.cross(d_b, perp / rp)
            # Rankine: solid body inside the core, 1/r outside.
            v = tang * (spd * (rp / rad if rp < rad else rad / rp))
        else:
            v = d_b * spd
        if turb > 0.0:
            k = modes @ p
            f = _np.sin(k[:, None] + phase + omega[:, None] * float(tau))
            v = v + (amps * f).sum(axis=0) * (spd * turb * 0.35)
        return v * g

    return u, end


_D3Q19_C = ((0, 0, 0),
            (1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1),
            (1, 1, 0), (-1, -1, 0), (1, -1, 0), (-1, 1, 0),
            (1, 0, 1), (-1, 0, -1), (1, 0, -1), (-1, 0, 1),
            (0, 1, 1), (0, -1, -1), (0, 1, -1), (0, -1, 1))
_D3Q19_W = ((1.0 / 3.0,)
            + (1.0 / 18.0,) * 6 + (1.0 / 36.0,) * 12)
_D3Q19_OPP = (0, 2, 1, 4, 3, 6, 5, 8, 7, 10, 9, 12, 11, 14, 13, 16, 15, 18, 17)

# quality -> (cells along the flow, solve steps). The domain is 6L x 4L x 4L
# with CUBIC cells (D3Q19 assumes dx = dy = dz — anisotropic cells quietly break
# the lattice), so ny and nz follow from nx. Measured in this container:
# ~8 / ~22 / ~70 ms per step, i.e. ~3s / ~20s / ~105s.
# The cost is SUPERLINEAR past ~100k cells (measured 3.4x the cells -> 3.7x the
# time, then 2.4x -> 3.2x), so "fine" is genuinely the last rung, not a hint to
# go bigger.
_LBM_QUALITY = {"draft": (48, 400), "normal": (64, 900), "fine": (84, 1300)}


def _voxelize(_mesh, _nx, _ny, _nz, _lo, _hi):
    \"\"\"Solid mask of a mesh on a grid: rasterise the SHELL, then flood-fill the
    outside and keep everything the flood could not reach.

    The obvious route — asking the winding number for every cell — is the wrong
    one by two orders of magnitude. Measured on the same grids: 8.65s against
    0.017s at 64x32x32, 62.45s against 0.079s at 128x64x64. The solver itself
    costs less than that bridge would. The two agree on 100% of cells; the
    flood-fill result is a superset by about one voxel, which is exactly what
    bounce-back wants, because the wall sits ON the solid cells.

    `_winding_inside` stays what it was written for — the point-in-mesh oracle
    of PopulateGeometry, a few thousand scattered points. It is not a
    voxeliser.\"\"\"
    import numpy as _np
    from scipy import ndimage as _ndi
    lo = _np.asarray(_lo, dtype=float)
    d = (_np.asarray(_hi, dtype=float) - lo) / _np.array([_nx, _ny, _nz], dtype=float)
    tm = _mesh.tm if hasattr(_mesh, "tm") else _mesh
    # Subdivide until no triangle can straddle a cell without touching it.
    try:
        sub = tm.subdivide_to_size(max_edge=0.7 * float(d.min()))
        V = _np.asarray(sub.vertices, dtype=float)
    except Exception:
        V = _np.asarray(tm.vertices, dtype=float)
    idx = _np.floor((V - lo) / d).astype(int)
    keep = (idx >= 0).all(axis=1) & (idx < _np.array([_nx, _ny, _nz])).all(axis=1)
    idx = idx[keep]
    shell = _np.zeros((_nx, _ny, _nz), dtype=bool)
    if len(idx):
        shell[idx[:, 0], idx[:, 1], idx[:, 2]] = True
    free = ~shell
    lab, _n = _ndi.label(free)
    outside = set()
    for face in (lab[0], lab[-1], lab[:, 0], lab[:, -1], lab[:, :, 0], lab[:, :, -1]):
        outside.update(_np.unique(face).tolist())
    outside.discard(0)
    if not outside:
        return shell
    return shell | (free & ~_np.isin(lab, list(outside)))


def _lbm(_solid, _u0, _tau, _steps, _report_every=100):
    \"\"\"D3Q19 BGK Lattice-Boltzmann, float32, pure numpy. Inlet held at
    equilibrium, outlet copied from its neighbour, HALFWAY bounce-back on the
    solid (the scheme the momentum-exchange force below assumes — full-way
    bounce-back stores populations inside the body and the force comes out
    meaningless).

    Returns (u, rho, force, steps_run, converged). `force` is the momentum the
    fluid hands to the body per step, by momentum exchange over the boundary
    links: for halfway bounce-back the transfer along a link is 2*c_q*f_q, read
    on the FLUID side. Averaged over the tail of the run, not sampled once.\"\"\"
    import numpy as _np
    nx, ny, nz = _solid.shape
    Q = 19
    c = _np.array(_D3Q19_C, dtype=_np.int32)
    cf = c.astype(_np.float32)
    w = _np.array(_D3Q19_W, dtype=_np.float32)
    opp = _np.array(_D3Q19_OPP)
    om = _np.float32(1.0 / _tau)
    u0 = _np.float32(_u0)

    def eq(rho, u):
        usq = (u * u).sum(0)
        cu = _np.einsum("qd,dxyz->qxyz", cf, u)
        return w[:, None, None, None] * rho * (1.0 + 3.0 * cu + 4.5 * cu * cu - 1.5 * usq)

    fluid = ~_solid
    # Boundary links, precomputed once: fluid cells whose neighbour at x + c[q]
    # is solid. The SIGN is the whole thing — np.roll(A, s)[x] is A[x - s], so
    # the neighbour at x + c[q] is roll(solid, -c[q]). With +c[q] the link set
    # is mirrored, the reflected populations are written to the wrong cells and
    # mass is destroyed instead of bounced: density drained from step one and
    # went negative by step six, and the drag came back nan.
    links = [(q, fluid & _np.roll(_solid, tuple(-c[q]), axis=(0, 1, 2)))
             for q in range(1, Q)]
    rho = _np.ones((nx, ny, nz), dtype=_np.float32)
    u = _np.zeros((3, nx, ny, nz), dtype=_np.float32)
    u[0] = u0
    f = eq(rho, u)
    inlet = eq(_np.ones((1, ny, nz), dtype=_np.float32),
               _np.concatenate([_np.full((1, 1, ny, nz), u0, dtype=_np.float32),
                                _np.zeros((2, 1, ny, nz), dtype=_np.float32)]))[:, 0]
    hist, tail, converged, ran = [], [], False, _steps
    for s in range(_steps):
        rho = f.sum(0)
        rsafe = _np.where(rho > 1e-6, rho, _np.float32(1.0))
        u = _np.einsum("qxyz,qd->dxyz", f, cf) / rsafe
        f += om * (eq(rho, u) - f)
        post = f.copy()
        if s >= _steps - 200 or (s % _report_every == 0 and s > 0):
            F = _np.zeros(3)
            for q, lk in links:
                F += 2.0 * cf[q] * float(post[q][lk].sum())
            (tail if s >= _steps - 200 else hist).append(F)
            if len(hist) >= 3 and s < _steps - 200:
                a, b = _np.linalg.norm(hist[-2]), _np.linalg.norm(hist[-1])
                if a > 0 and abs(b - a) / a < 0.005:
                    converged, ran = True, s + 1
                    tail = [hist[-1]]
                    break
        for q in range(Q):
            f[q] = _np.roll(f[q], tuple(c[q]), axis=(0, 1, 2))
        for q, lk in links:
            f[opp[q]][lk] = post[q][lk]            # halfway bounce-back
        f[:, _solid] = 0.0
        f[:, 0] = inlet
        f[:, -1] = f[:, -2]
    rho = f.sum(0)
    rsafe = _np.where(rho > 1e-6, rho, _np.float32(1.0))
    u = _np.einsum("qxyz,qd->dxyz", f, cf) / rsafe
    u[:, _solid] = 0.0
    force = _np.mean(tail, axis=0) if tail else _np.zeros(3)
    return u, rho, force, ran, converged


def _streamlines(_u, _solid, _lo, _d, _n_seeds, _u0, _smooth=1.0, _max_pts=32):
    \"\"\"Trace the flow from a grid of seeds on the inlet plane, RK2 at a fixed
    step, and hand back polylines in WORLD millimetres.

    They come back decimated to at most `_max_pts` points by arc length because
    of how the viewer draws curves: `_polylines_of` samples EVERY EDGE at 33
    points, so a Polyline of 120 points is 119 edges and 3927 points on the wire
    — 236k for sixty streamlines. One Spline per line is one edge, 33 samples,
    about 2k points for the lot.\"\"\"
    import numpy as _np
    nx, ny, nz = _solid.shape
    lo = _np.asarray(_lo, dtype=float)
    d = _np.asarray(_d, dtype=float)
    # Seeded near the axis, not across the whole inlet: the domain is 4 body
    # widths across, so a grid spanning it puts most lines where nothing
    # happens and the picture comes out as a page of straight rules.
    k = max(1, int(round(_n_seeds ** 0.5)))
    ys = _np.linspace(0.30, 0.70, k) * ny
    zs = _np.linspace(0.30, 0.70, k) * nz

    def sample(p):
        i = _np.clip(p.astype(int), [0, 0, 0], [nx - 1, ny - 1, nz - 1])
        return _u[:, i[0], i[1], i[2]].astype(float)

    step = 0.6
    lines = []
    for yy in ys:
        for zz in zs:
            p = _np.array([1.5, yy, zz], dtype=float)
            pts = [p.copy()]
            for _ in range(int(nx / step) + 40):
                v = sample(p)
                sp = float(_np.linalg.norm(v))
                if sp < 1e-4 * _u0:
                    break                          # stalled: a wake or the wall
                mid = p + v / sp * (step * 0.5)
                v2 = sample(mid)
                s2 = float(_np.linalg.norm(v2))
                if s2 < 1e-9:
                    break
                p = p + v2 / s2 * step
                if not (0 <= p[0] < nx and 0 <= p[1] < ny and 0 <= p[2] < nz):
                    break
                ip = p.astype(int)
                if _solid[ip[0], ip[1], ip[2]]:
                    break
                pts.append(p.copy())
            if len(pts) < 8:
                continue
            P = _np.asarray(pts) * d + lo          # lattice -> world mm
            if _smooth > 0 and len(P) > 6:
                n = max(1, int(round(2 * _smooth)))
                for _ in range(n):                 # a light box blur, ends pinned
                    P[1:-1] = (P[:-2] + 2.0 * P[1:-1] + P[2:]) / 4.0
            seg = _np.linalg.norm(_np.diff(P, axis=0), axis=1)
            arc = _np.concatenate([[0.0], _np.cumsum(seg)])
            if arc[-1] <= 0:
                continue
            want = _np.linspace(0.0, arc[-1], min(_max_pts, len(P)))
            dec = _np.column_stack([_np.interp(want, arc, P[:, j]) for j in range(3)])
            lines.append(dec)
    return lines


def _wind_tunnel(_shape, _wind=None, _quality="normal", _medium="air",
                 _seeds=48, _smooth=1.0):
    \"\"\"Solve the flow around a part and give back streamlines plus the numbers.

    The units are where this is won or lost, and they do NOT couple to the
    physical speed — they couple to the REYNOLDS NUMBER. Fix Re = U L / nu from
    the medium and the part, pick a lattice velocity safely below the
    compressibility limit (this is a weakly compressible method, not an
    incompressible one: above u ~ 0.1 the error swamps the answer), and the
    relaxation time follows. A tau too close to 0.5 diverges, so it is clamped —
    and the clamp is REPORTED as an effective Reynolds number rather than
    hidden, because a solver quietly running a different flow from the one asked
    for is worse than one that refuses.\"\"\"
    import numpy as _np
    import time as _time
    t0 = _time.perf_counter()
    m = _as_mesh(_shape)
    if m is None:
        raise ValueError("Wind Tunnel needs a solid or a mesh to put in the flow")
    V = _np.asarray(m.tm.vertices, dtype=float)
    lo_b, hi_b = V.min(axis=0), V.max(axis=0)
    L = float((hi_b - lo_b).max())
    if L <= 0:
        raise ValueError("Wind Tunnel: the shape has no extent")
    ctr = 0.5 * (lo_b + hi_b)
    # Domain: 1.5L of run-up, 3.5L of wake, 1.75L to each side. The lateral size
    # is what sets the BLOCKAGE ratio, and blockage is the honest limit on any
    # drag number this node reports.
    lo = _np.array([lo_b[0] - 1.5 * L, ctr[1] - 2.0 * L, ctr[2] - 2.0 * L])
    hi = _np.array([hi_b[0] + 3.5 * L, ctr[1] + 2.0 * L, ctr[2] + 2.0 * L])
    nx, steps = _LBM_QUALITY.get(str(_quality), _LBM_QUALITY["normal"])
    dx = (hi[0] - lo[0]) / nx
    ny = max(8, int(round((hi[1] - lo[1]) / dx)))
    nz = max(8, int(round((hi[2] - lo[2]) / dx)))
    hi = lo + _np.array([nx, ny, nz], dtype=float) * dx      # exactly cubic cells
    solid = _voxelize(m, nx, ny, nz, lo, hi)
    n_solid = int(solid.sum())
    if n_solid == 0:
        raise ValueError("Wind Tunnel: the shape vanished at this resolution — "
                         "try a finer quality, or a part that is not paper-thin")
    rho_f, mu_f, _liq = _MEDIUM.get(str(_medium), _MEDIUM["air"])
    nu_phys = (mu_f / rho_f) * 1e6                 # m^2/s -> mm^2/s
    speed = float(_wind["speed"]) if _wind else 2000.0
    speed = max(abs(speed), 1e-6)
    frontal = float(solid.any(axis=0).sum()) * dx * dx
    L_ref = float(_np.sqrt(4.0 * frontal / math.pi))          # equivalent diameter
    re_want = speed * L_ref / nu_phys
    u_lat = 0.06
    L_lat = L_ref / dx
    nu_lat = u_lat * L_lat / max(re_want, 1e-9)
    tau = 3.0 * nu_lat + 0.5
    clamped = tau < 0.51
    if clamped:
        tau = 0.51
    re_eff = u_lat * L_lat / ((tau - 0.5) / 3.0)
    u, _rho, force, ran, converged = _lbm(solid, u_lat, tau, steps)
    lines = _streamlines(u, solid, lo, _np.array([dx, dx, dx]), int(_seeds),
                         u_lat, float(_smooth))
    curves = []
    for P in lines:
        try:
            curves.append(Spline(*[(float(a), float(b), float(cc)) for a, b, cc in P]))
        except Exception:
            continue
    blockage = frontal / ((ny * dx) * (nz * dx))
    cd = 2.0 * float(force[0]) / max(u_lat * u_lat * frontal / (dx * dx), 1e-12)
    dt = _time.perf_counter() - t0
    rep = [
        "WIND TUNNEL  (Lattice-Boltzmann D3Q19, %s)" % _quality,
        "  medium            %s   speed %.0f mm/s" % (_medium, speed),
        "  grid              %d x %d x %d  (%.0fk cells, %.3f mm each)"
        % (nx, ny, nz, nx * ny * nz / 1000.0, dx),
        "  part              %d solid cells, frontal area %.1f mm2" % (n_solid, frontal),
        "  steps             %d%s   %.1fs" % (ran, "  (converged)" if converged else "", dt),
        "  lattice           u=%.3f  tau=%.4f" % (u_lat, tau),
        "  Reynolds          %.0f asked" % re_want,
    ]
    if clamped:
        rep.append("                    %.0f ACTUALLY SOLVED — tau hit its floor."
                   % re_eff)
        rep.append("                    Read the wake, not the number: this is a"
                   " lower-Re flow")
        rep.append("                    than you asked for. It is what a BGK"
                   " lattice can hold.")
    rep.append("  blockage          %.1f%%%s" % (blockage * 100.0,
               "" if blockage < 0.05 else "  — above 5%, the walls are squeezing"
               " the flow"))
    rep.append("  drag coefficient  %.2f  at Re %.0f" % (cd, re_eff))
    rep.append("    Cd IS ONLY COMPARABLE AT THE SAME REYNOLDS. At these Re it")
    rep.append("    runs roughly as 24/Re, so a body that ends up at a different")
    rep.append("    Re scores differently for that reason alone and not because")
    rep.append("    of its shape. To rank two shapes, give them the same overall")
    rep.append("    length and frontal size so both land on the same Re — turning")
    rep.append("    ONE body around is the cleanest comparison there is.")
    if not converged:
        rep.append("  NOTE the force had not settled when the run ended; a finer"
                   " quality")
        rep.append("       runs longer and is the first thing to try.")
    return {"curves": curves, "report": "\\n".join(rep),
            "cd": cd, "re": re_eff, "blockage": blockage}


def _animate(_shape, _motion=None, _t=1.0, _hold=0.0):
    \"\"\"A prescribed motion with NO physics: the shape simply GOES where the plan
    says, on a timeline you scrub. A lid unscrewing off a jar, a drawer sliding
    out, a hinge swinging, a lathe chuck spinning, a part lifted clear of an
    assembly to show how it comes apart.

    It is the SAME motion vocabulary that drives a Drop's container
    (`_container_motion` / `_motion_driver`), so one Motion node can tilt a jar
    and unscrew its cap on one clock. The difference is that nothing here is
    simulated and nothing answers back: no solver, no contact, no friction, no
    cost — and equally, no falling, no collision. Screw motions fall straight
    out of the shared plan because translation and rotation run on ONE phase:
    move z 12 + rotate z 720, cycles 0, and the cap rises as it turns.

    Baked to keyframes rather than left analytic on purpose: the browser already
    replays a "keys" plan at 60fps (sceneBodyPose — the collide-scene machinery),
    so scrubbing costs no engine run and no frontend format was invented.\"\"\"
    if _shape is None or _motion is None:
        return _shape
    import numpy as _np
    t = max(0.0, min(float(_t), 1.0))
    B, o = _np.eye(3), _np.zeros(3)
    # Rotation is about the part's OWN centre unless the plan names a pivot, and
    # that centre is measured on the tessellation for the same reason PlaceOnBed
    # is: the fast OCCT bounding box is oversized, and an off-centre axis is
    # exactly what an unscrewing lid cannot afford.
    m = _as_mesh(_shape)
    if m is None:
        return _shape
    bb = _np.asarray(m.tm.bounds, dtype=float)
    pose, end = _motion_driver(_motion, B, o, 0.5 * (bb[0] + bb[1]))
    if pose is None or end <= 1e-9:
        return _shape
    # `hold` pads the timeline AFTER the motion is over, and its only job is to
    # let one slider drive this node and something else — a Drop, another
    # Animate — on ONE clock. The wire from a slider must go STRAIGHT into `t`
    # for the live 60fps replay to see it (applyDropTargets follows direct links
    # only), so rescaling t through a Remap in between costs you the scrub.
    # Padding the shorter timeline instead keeps the wire direct. Past `end` the
    # phase already parks — at the destination for a ramp, at the start for an
    # oscillation — so holding is free and exact.
    T = float(end) + max(0.0, float(_hold))
    cyc = float(_motion.get("cycles", 0.0) or 0.0)
    n = int(max(T * 60.0, cyc * 24.0, 2.0))            # >=24 samples per cycle
    n = min(n, 2000)
    times = [T * i / n for i in range(n + 1)]
    poss, quats = [], []
    for tau in times:
        p_i, q_i = pose(tau)
        poss.append([float(x) for x in p_i])
        quats.append([float(x) for x in q_i])
    plan = {"kind": "keys", "t": float(t), "T": T,
            "c0": [0.0, 0.0, 0.0], "times": times, "pos": poss, "quat": quats}
    p_t, q_t = pose(t * T)
    ax, ang = _axis_angle(q_t)
    ops = []
    if ang > 1e-9:
        ops.append(("r", (0.0, 0.0, 0.0), tuple(ax), math.degrees(ang)))
    ops.append(("t3", tuple(float(x) for x in p_t)))
    res = _drop_apply(_shape, B, o, ops)
    try:
        res._noodle_anim = plan
    except Exception:
        pass
    return res


def _gear_profile(_z, _m, _pa_deg=20.0, _backlash=0.1, _n_flank=8, _n_arc=3,
                  _add=1.0, _ded=1.25, _count=None):
    \"\"\"Closed 2D involute outline of a spur gear, tooth 0 centred on +X.
    `_backlash` = mm of circumferential play taken off each tooth at the pitch
    circle. Below the base circle the flank runs radially down to the root.
    `_z` may be fractional (a bevel's virtual gear) with `_count` = how many
    teeth to emit, each followed by its root.\"\"\"
    def inv(a):
        return math.tan(a) - a
    pa = math.radians(_pa_deg)
    rp = _m * _z / 2.0
    rb = rp * math.cos(pa)
    ra = rp + _add * _m
    rf = rp - _ded * _m
    half = math.pi / (2 * _z) - (_backlash / 2.0) / rp

    def flank(r):                  # angle from the tooth centre to its flank at r
        r = max(r, rb)
        return half + inv(pa) - inv(math.acos(min(1.0, rb / r)))
    r0 = max(rb, rf)
    rs = [r0 + (ra - r0) * (i / _n_flank) for i in range(_n_flank + 1)]
    pitch = 2 * math.pi / _z
    pts = []
    for k in range(int(round(_z)) if _count is None else int(_count)):
        c = k * pitch
        right = [(r, c - flank(r)) for r in rs]
        left = [(r, c + flank(r)) for r in reversed(rs)]
        if rf < r0:
            right.insert(0, (rf, c - flank(r0)))
            left.append((rf, c + flank(r0)))
        tip = [(ra, right[-1][1] + (left[0][1] - right[-1][1]) * i / (_n_arc + 1))
               for i in range(1, _n_arc + 1)]
        a_end, a_next = left[-1][1], c + pitch - flank(r0)
        root = [(rf, a_end + (a_next - a_end) * i / (_n_arc + 1))
                for i in range(1, _n_arc + 1)]
        for r, a in right + tip + left + root:
            pts.append((r * math.cos(a), r * math.sin(a)))
    return pts


def _loc_mat(_shape):
    \"\"\"The 4x4 of a shape's build123d Location (identity for anything else).\"\"\"
    import numpy as _np
    M = _np.eye(4)
    try:
        tr = _shape.location.wrapped.Transformation()
        for i in range(3):
            for j in range(4):
                M[i, j] = tr.Value(i + 1, j + 1)
    except Exception:
        pass
    return M


def _helix_of(_m, _pa, _helix, _backlash):
    \"\"\"(beta rad, transverse module, transverse pressure angle °, transverse
    backlash) of a helical gear whose `_m` is the NORMAL module — the one a
    hob is sold by, and the one two meshing helicals share.\"\"\"
    b = math.radians(float(_helix or 0.0))
    if abs(b) > math.radians(45.0) + 1e-9:
        raise ValueError("helix angle %.1f° is past ±45°" % float(_helix))
    cb = math.cos(b)
    return (b, float(_m) / cb,
            math.degrees(math.atan(math.tan(math.radians(float(_pa))) / cb)),
            float(_backlash) / cb)


def _twisted_prism(pts, w, twist_deg):
    \"\"\"The outline `pts` (XY) extruded over z in [-w/2, w/2], turning by
    `twist_deg` from bottom to top about +Z — a helical gear's teeth. The
    section at z=0 is `pts` itself, so the phase is read at the middle.\"\"\"
    if abs(twist_deg) < 1e-9:
        g = extrude(make_face(Polyline(*pts, close=True)), amount=w)
        return g.moved(Pos(0, 0, -w / 2.0))
    wire = Wire.make_polygon([Vector(x, y, 0) for x, y in pts], close=True)
    wire = Rot(0, 0, -twist_deg / 2.0) * wire
    g = Solid.extrude_linear_with_rotation(wire, (0, 0, 0), (0, 0, w), twist_deg)
    return g.moved(Pos(0, 0, -w / 2.0))


def _spur_gear(_teeth, _module, _width, _bore=0.0, _axis="z", _pa=20.0,
               _backlash=0.1, _phase=0.0, _at=None, _helix=0.0):
    \"\"\"A real involute spur gear (B-Rep), centred on `_at`, face width centred
    there too, turning about `_axis`. It carries its tooth data on the shape
    (`_noodle_gear`), in WORLD terms plus the Location it had when built: a
    Mechanism recovers the current placement as L_now · L_built⁻¹, so Move and
    Rotate (both Location algebra, both keep python attributes) carry it along,
    while a boolean — a NEW shape, attribute gone — honestly loses it.\"\"\"
    import numpy as _np
    z = int(round(float(_teeth)))
    m, w = float(_module), float(_width)
    if z < 6:
        raise ValueError("a spur gear needs at least 6 teeth (got %d)" % z)
    if m <= 0 or w <= 0:
        raise ValueError("module and face width must be positive")
    b, mt, pat, blt = _helix_of(m, _pa, _helix, _backlash)
    rf = mt * z / 2.0 - 1.25 * m
    if _bore and float(_bore) / 2.0 >= rf - 0.5 * m:
        raise ValueError("bore Ø %.2f does not fit inside the root circle Ø %.2f "
                         "of a %d-tooth module-%g gear" % (float(_bore), 2 * rf, z, m))
    pts = _gear_profile(z, mt, pat, blt, _add=math.cos(b), _ded=1.25 * math.cos(b))
    g = _twisted_prism(pts, w, math.degrees(w * math.tan(b) / (mt * z / 2.0)))
    if _bore and float(_bore) > 0:
        g = g - Cylinder(float(_bore) / 2.0, w)
    return _gear_place(g, z, m, w, _pa, _axis, _phase, _at, helix=b, mt=mt)


def _ring_gear(_teeth, _module, _width, _rim=3.0, _axis="z", _pa=20.0,
               _backlash=0.1, _phase=0.0, _at=None, _helix=0.0):
    \"\"\"An INTERNAL involute gear (a ring): teeth pointing inward, the gear a
    planetary set or a ring drive turns in. Its tooth SPACES are the teeth of an
    external gear of the same module and count with addendum and dedendum
    swapped (1.25m out, 1m in), so it is a cylinder minus that cutter; backlash
    widens the spaces. Tooth 0 points to +X (before `_phase`), like _spur_gear,
    and it carries the same `_noodle_gear` data plus `internal`.\"\"\"
    import numpy as _np
    z = int(round(float(_teeth)))
    m, w = float(_module), float(_width)
    if z < 12:
        raise ValueError("a ring gear needs at least 12 teeth (got %d)" % z)
    if m <= 0 or w <= 0:
        raise ValueError("module and face width must be positive")
    rim = float(_rim)
    if rim <= 0:
        raise ValueError("the rim (wall outside the tooth roots) must be positive")
    b, mt, pat, blt = _helix_of(m, _pa, _helix, _backlash)
    ro = mt * z / 2.0 + 1.25 * m + rim
    cb = math.cos(b)
    pts = _gear_profile(z, mt, pat, -blt, _add=1.25 * cb, _ded=1.0 * cb)
    if abs(b) < 1e-12:
        cut = _twisted_prism(pts, w + 2, 0.0)
        g = Cylinder(ro, w) - Rot(0, 0, 180.0 / z) * cut
    else:
        # helical: SEW the ring from the twisted tooth surface, the outer
        # cylinder and two annular caps. Cylinder minus a twisted cutter that
        # overshoots the faces costs 25 s (every swept face cut by the caps);
        # this is the same solid, exact volume, in the time of the sweep.
        cut = _twisted_prism(pts, w, math.degrees(w * math.tan(b) / (mt * z / 2.0)))
        flat = [f for f in cut.faces() if f.geom_type == GeomType.PLANE
                and abs(abs(f.normal_at().Z) - 1.0) < 1e-9]
        side = [f for f in cut.faces() if f not in flat]
        outer = [f for f in Cylinder(ro, w).faces() if f.geom_type != GeomType.PLANE]
        caps = [Face(Wire([Edge.make_circle(ro, Plane.XY.offset(f.center().Z))]),
                     [f.outer_wire()]) for f in flat]
        g = Rot(0, 0, 180.0 / z) * Solid(Shell(side + outer + caps))
        if not g.is_valid:
            raise ValueError("the helical ring did not close into a valid solid")
    return _gear_place(g, z, m, w, _pa, _axis, _phase, _at, internal=True,
                       helix=b, mt=mt)


def _gear_place(g, z, m, w, _pa, _axis, _phase, _at, internal=False,
                helix=0.0, mt=None, lift=0.0, **extra):
    \"\"\"Phase, axis and `at` for a gear built about +Z at the origin, and the
    `_noodle_gear` data a Mechanism reads. `_axis` is x/y/z or -x/-y/-z (which
    way +Z of the build goes: on a bevel gear, from the apex to the teeth).
    `lift` = where the gear's reference centre sits on its axis (a bevel's
    pitch circle is above its apex).\"\"\"
    import numpy as _np
    if float(_phase):
        g = Rot(0, 0, float(_phase)) * g
    ax = str(_axis).lower().strip()
    rots = {"x": ((0, 90, 0), [[0, 0, 1], [0, 1, 0], [-1, 0, 0]]),
            "y": ((-90, 0, 0), [[1, 0, 0], [0, 0, 1], [0, -1, 0]]),
            "-x": ((0, -90, 0), [[0, 0, -1], [0, 1, 0], [1, 0, 0]]),
            "-y": ((90, 0, 0), [[1, 0, 0], [0, 0, -1], [0, 1, 0]]),
            "-z": ((180, 0, 0), [[1, 0, 0], [0, -1, 0], [0, 0, -1]])}
    if ax in rots:
        g = Rot(*rots[ax][0]) * g
        R = _np.array(rots[ax][1], dtype=float)
    else:
        R = _np.eye(3)
    p = _pt(_at)
    if p is not None:
        g = Pos(p.X, p.Y, p.Z) * g
    ph = math.radians(float(_phase))
    xref = R @ _np.array([math.cos(ph), math.sin(ph), 0.0])
    c = _np.zeros(3) if p is None else _np.array([p.X, p.Y, p.Z], dtype=float)
    c = c + R @ _np.array([0.0, 0.0, float(lift)])
    g._noodle_gear = {"z": z, "m": m, "width": w, "pa": float(_pa),
                      "center": [float(v) for v in c],
                      "axis": [float(v) for v in R @ _np.array([0, 0, 1.0])],
                      "xref": [float(v) for v in xref],
                      "loc": _loc_mat(g).tolist()}
    if internal:
        g._noodle_gear["internal"] = True
    if helix:
        g._noodle_gear["helix"] = float(helix)
    if mt is not None and abs(mt - m) > 1e-12:
        g._noodle_gear["mt"] = float(mt)
    g._noodle_gear.update(extra)
    return g


def _bevel_gear(_teeth, _mate, _module, _width, _shaft=90.0, _bore=0.0, _axis="z",
                _pa=20.0, _backlash=0.1, _phase=0.0, _at=None):
    \"\"\"A straight BEVEL gear (B-Rep) that meshes with a `_mate`-tooth bevel
    gear whose axis meets its own at `_shaft` degrees. `_at` is the APEX — the
    point where the two axes cross — and the teeth sit along +`_axis` from it,
    so two bevel gears built with the same `at` (and teeth/mate swapped) mesh
    where their axes meet. `_module` and `_width` are the module at the OUTER
    end and the face width along the cone.

    Tredgold: the tooth profile is the involute of the VIRTUAL spur gear
    (z/cos δ teeth) developed on the back cone, wrapped onto it, and every
    flank is a straight line through the apex — the section at any plane
    across the axis is the same outline scaled, so the teeth are one ruled
    loft between two similar sections, trimmed by the blank (back cone, front
    cone, flat back and front faces).\"\"\"
    import numpy as _np
    z, zm = int(round(float(_teeth))), int(round(float(_mate)))
    m, b = float(_module), float(_width)
    S = math.radians(float(_shaft))
    if z < 6 or zm < 6:
        raise ValueError("a bevel pair needs at least 6 teeth on each gear (got %d, %d)"
                         % (z, zm))
    if m <= 0 or b <= 0:
        raise ValueError("module and face width must be positive")
    if not math.radians(10.0) <= S <= math.radians(170.0):
        raise ValueError("shaft angle %.1f° is outside 10–170°" % float(_shaft))
    d = math.atan2(math.sin(S), zm / float(z) + math.cos(S))     # pitch angle
    if math.cos(d) < 0.17:
        raise ValueError("pitch angle %.1f° — that is a crown gear (a flat disc); use "
                         "fewer teeth on this gear or more on the mate" % math.degrees(d))
    rp = m * z / 2.0
    Re = rp / math.sin(d)
    if b > Re / 2.5:
        raise ValueError("face width %.2f is more than cone distance / 2.5 (%.2f): the "
                         "inner teeth would be too small to mesh" % (b, Re / 2.5))
    h = Re * math.cos(d)
    zB = Re / math.cos(d)
    cd, sd = math.cos(d), math.sin(d)
    prof = _gear_profile(z / cd, m, float(_pa), float(_backlash), _count=1)
    sec = []
    for k in range(z):
        for x, y in prof:
            rho, psi = math.hypot(x, y), math.atan2(y, x)
            th = psi / cd + 2 * math.pi * k / z
            qz = zB - rho * sd
            f = h / qz
            sec.append((rho * cd * math.cos(th) * f, rho * cd * math.sin(th) * f))
    Ri = Re - b
    g_ = _np.array([sd, cd])
    t_ = _np.array([cd, -sd])
    Broot, B1 = Re * g_ - 1.25 * m * t_, Re * g_ + 2.0 * m * t_
    F1, Froot = (Ri / Re) * B1, Ri * g_ - 1.25 * m * (Ri / Re) * t_
    poly = [(0.0, Froot[1]), tuple(Froot), tuple(F1), tuple(B1), tuple(Broot),
            (0.0, Broot[1])]
    blank = Solid.revolve(Face(Wire.make_polygon([Vector(r, 0, zz) for r, zz in poly],
                                                 close=True)), 360, Axis.Z)
    zs = [q[1] for q in poly]
    k0, k1 = min(zs) / h * 0.97, max(zs) / h * 1.03
    secs = [Wire.make_polygon([Vector(x * k, y * k, h * k) for x, y in sec], close=True)
            for k in (k0, k1)]
    g = Solid.make_loft(secs, ruled=True) & blank
    if _bore and float(_bore) > 0:
        if float(_bore) / 2.0 >= (Ri / Re) * (rp - 1.25 * m) - 0.5 * m:
            raise ValueError("bore Ø %.2f does not fit inside the inner root circle"
                             % float(_bore))
        g = g - Pos(0, 0, h) * Cylinder(float(_bore) / 2.0, 4 * (zB - h) + 4 * b)
    return _gear_place(g, z, m, b, _pa, _axis, _phase, _at, lift=h,
                       bevel=True, cone=d)


def _rack(_teeth, _module, _width, _height=5.0, _pa=20.0, _backlash=0.1, _at=None,
          _helix=0.0):
    \"\"\"A straight rack: `_teeth` teeth along +X, pointing +Y, face width along
    Z centred on `_at` — the start of the rack ON THE PITCH LINE. A pinion with
    its axis on Z meshes on top of it with its centre m·z/2 above that line.
    Straight flanks at the pressure angle (the involute of an infinite gear),
    tooth thickness πm/2 − backlash on the pitch line. Place it elsewhere with
    Move / Rotate: the data rides on the location, as on a spur gear.\"\"\"
    import numpy as _np
    n = int(round(float(_teeth)))
    m, w, H = float(_module), float(_width), float(_height)
    if n < 1:
        raise ValueError("a rack needs at least one tooth")
    if m <= 0 or w <= 0 or H <= 0:
        raise ValueError("module, face width and height must be positive")
    hb, mt, pat, blt = _helix_of(m, _pa, _helix, _backlash)
    p_ = math.pi * mt
    ta = math.tan(math.radians(pat))
    half = (p_ / 2.0 - blt) / 2.0
    if half - m * ta <= 0.02 * m:
        raise ValueError("backlash %.2f leaves no tooth tip at module %g"
                         % (float(_backlash), m))
    yr, yt = -1.25 * m, m
    pts = [(0.0, yr - H), (0.0, yr)]
    for k in range(n):
        c = (k + 0.5) * p_
        pts += [(c - half - 1.25 * m * ta, yr), (c - half + m * ta, yt),
                (c + half - m * ta, yt), (c + half + 1.25 * m * ta, yr)]
    pts += [(n * p_, yr), (n * p_, yr - H)]
    if abs(hb) < 1e-12:
        g = extrude(make_face(Polyline(*pts, close=True)), amount=w)
        g = g.moved(Pos(0, 0, -w / 2.0))
    else:
        # a helical rack: tooth k at height s sits s·tan(beta) further along X
        sh = w / 2.0 * math.tan(hb)
        g = Solid.make_loft([Wire.make_polygon([Vector(x + sg * sh, y, sg * w / 2.0)
                                                for x, y in pts], close=True)
                             for sg in (-1.0, 1.0)], ruled=True)
    q = _pt(_at)
    o = _np.zeros(3) if q is None else _np.array([q.X, q.Y, q.Z], dtype=float)
    if q is not None:
        g = Pos(q.X, q.Y, q.Z) * g
    g._noodle_gear = {"rack": True, "z": n, "m": m, "width": w, "pa": float(_pa),
                      "center": (o + [p_ / 2.0, 0, 0]).tolist(),
                      "dir": [1.0, 0.0, 0.0], "normal": [0.0, 1.0, 0.0],
                      "axis": [0.0, 0.0, 1.0], "length": n * p_,
                      "loc": _loc_mat(g).tolist()}
    if hb:
        g._noodle_gear.update({"helix": float(hb), "mt": float(mt)})
    return g


def _gear_now(_shape):
    \"\"\"A shape's gear data in WORLD coordinates as it is now, or None. On a
    rack `center` is the centre of tooth 0 ON THE PITCH LINE, `dir` runs along
    the rack, `normal` is where the teeth point and `axis` the face width.\"\"\"
    import numpy as _np
    meta = getattr(_shape, "_noodle_gear", None)
    if not meta:
        return None
    D = _loc_mat(_shape) @ _np.linalg.inv(_np.asarray(meta["loc"], dtype=float))
    out = {k: v for k, v in meta.items() if k != "loc"}
    out["center"] = D[:3, :3] @ _np.asarray(meta["center"]) + D[:3, 3]
    for key in ("axis", "xref", "dir", "normal"):
        if key in meta:
            v = D[:3, :3] @ _np.asarray(meta[key])
            out[key] = v / _np.linalg.norm(v)
    return out


def _keyframes(_keys="0:0, 1:360", _times=None, _values=None, _interp="linear"):
    \"\"\"One number over time, as a plan: `t:value` pairs (seconds), or two
    wired lists. Plain data, like a Motion — the consumer decides what the
    number means (degrees into a Joint's turn, mm into its slide).\"\"\"
    if _times is not None and _values is not None:
        ts = [float(v) for v in (_times if isinstance(_times, (list, tuple)) else [_times])]
        vs = [float(v) for v in (_values if isinstance(_values, (list, tuple)) else [_values])]
        if len(ts) != len(vs):
            raise ValueError("times and values must be the same length (%d vs %d)"
                             % (len(ts), len(vs)))
        pairs = list(zip(ts, vs))
    else:
        pairs = []
        for tok in str(_keys or "").replace(";", ",").replace("\\n", ",").split(","):
            tok = tok.strip()
            if not tok:
                continue
            if ":" not in tok:
                raise ValueError("keyframe %r is not `time:value`" % tok)
            a, b = tok.split(":", 1)
            pairs.append((float(a), float(b)))
    if not pairs:
        raise ValueError("no keyframes — write them as `0:0, 1:360`")
    pairs.sort(key=lambda p: p[0])
    return {"kind": "keyframes", "times": [p[0] for p in pairs],
            "values": [p[1] for p in pairs], "interp": str(_interp)}


def _scalar_track(_plan, _axis, _which):
    \"\"\"A plan -> (f(tau) -> value, end seconds). Keyframes give their number;
    a Motion gives its rotation (degrees) / translation (mm) ALONG `_axis`,
    on its own phase; a bare number is a constant.\"\"\"
    import numpy as _np
    if _plan is None:
        return None, 0.0
    if isinstance(_plan, (int, float)):
        v = float(_plan)
        return (lambda tau: v), 0.0
    if isinstance(_plan, dict) and _plan.get("kind") == "coupling":
        if _plan.get("source") is not None:
            raise ValueError("a Coupling with a source is solved by the Mechanism, "
                             "not on a clock")
        fn = _coupling_fn(_plan)
        tab = _plan.get("table")
        return (lambda tau: fn(tau, tau)), (float(tab[0][-1]) if tab else 0.0)
    if isinstance(_plan, dict) and _plan.get("kind") == "keyframes":
        ts, vs, mode = _plan["times"], _plan["values"], _plan.get("interp", "linear")

        def f(tau):
            if tau <= ts[0]:
                return vs[0]
            for k in range(1, len(ts)):
                if tau <= ts[k]:
                    t0, t1 = ts[k - 1], ts[k]
                    if mode == "step" or t1 <= t0:
                        return vs[k - 1] if tau < t1 else vs[k]
                    u = (tau - t0) / (t1 - t0)
                    if mode == "smooth":
                        u = u * u * (3.0 - 2.0 * u)
                    return vs[k - 1] + (vs[k] - vs[k - 1]) * u
            return vs[-1]
        return f, float(ts[-1])
    if isinstance(_plan, dict) and "rot" in _plan and "move" in _plan:
        a = _np.asarray(_axis, dtype=float)
        amp = float(_np.dot(_plan["rot"] if _which == "turn" else _plan["move"], a))
        dur, dly = float(_plan["duration"]), float(_plan["delay"])
        cyc, ease = float(_plan["cycles"]), str(_plan.get("easing", "smooth"))

        def f(tau):
            u = (float(tau) - dly) / dur
            if u <= 0.0:
                return 0.0
            if cyc > 0.0:
                return amp * (math.sin(2.0 * math.pi * cyc * min(u, 1.0)) if u <= 1.0 else 0.0)
            u = min(u, 1.0)
            return amp * (u * u * (3.0 - 2.0 * u) if ease == "smooth" else u)
        return f, dly + dur
    raise ValueError("`%s` needs a Keyframes or a Motion node (got %s)"
                     % (_which, type(_plan).__name__))


def _joint(_shapes, _pivot=None, _turn=None, _slide=None, _follows=None,
           _axis="auto", _kind="free", _rpm=0.0, _ratio=1.0, _shape_ids=None,
           _id=None, _name=None, _parent=None, _direction=None, _pitch=0.0,
           _turn_limits="", _slide_limits=""):
    \"\"\"One rigid body of a Mechanism: what it is made of, the axis it turns
    about (and slides along), and what drives it. Pivot and axis are given in
    the REST pose, in world coordinates; with a `_parent` they ride on that
    body (a knuckle on a finger, a planet on its carrier). Plain data —
    nothing moves until a Mechanism solves the lot.

    `_kind` says which degrees of freedom the joint HAS, and is checked here so
    a wrong wiring fails at assembly with a message, not as a wrong motion:
    free (turn and/or slide on the axis — the cylindrical joint, and the legacy
    default), revolute (turn only), prismatic (slide only — a gear cannot turn
    it), screw (turn, and slides `_pitch` mm per revolution), fixed (the frame).
    `_direction` (a vector) is the axis when it is not x/y/z.\"\"\"
    import numpy as _np

    def flat(x):
        if x is None:
            return []
        if isinstance(x, (list, tuple)):
            return [y for v in x for y in flat(v)]
        return [x]
    shapes = flat(_shapes)
    if not shapes:
        raise ValueError("a Joint needs at least one shape")
    ids = list(_shape_ids or [])
    owners = (ids if len(ids) == len(shapes)
              else [ids[0]] * len(shapes) if len(ids) == 1 else [None] * len(shapes))
    gears = [(k, g) for k, g in ((k, _gear_now(s)) for k, s in enumerate(shapes)) if g]
    ax = str(_axis).lower()
    dv = _pt(_direction)
    if dv is not None:
        n = _np.array([dv.X, dv.Y, dv.Z], dtype=float)
        if _np.linalg.norm(n) < 1e-12:
            raise ValueError("%s: `direction` is the zero vector — it has no axis"
                             % str(_name or _id or "joint"))
    elif ax in ("x", "y", "z"):
        n = _np.eye(3)[{"x": 0, "y": 1, "z": 2}[ax]]
    elif gears:
        g0 = gears[0][1]
        n = g0["dir"] if g0.get("rack") else g0["axis"]
    else:
        n = _np.array([0.0, 0.0, 1.0])
    p = _pt(_pivot)
    if p is not None:
        piv = _np.array([p.X, p.Y, p.Z], dtype=float)
    elif gears:
        piv = _np.asarray(gears[0][1]["center"], dtype=float)
    else:
        lo, hi = None, None
        for s in shapes:
            b = _as_mesh(s).tm.bounds
            lo = b[0] if lo is None else _np.minimum(lo, b[0])
            hi = b[1] if hi is None else _np.maximum(hi, b[1])
        piv = 0.5 * (lo + hi)
    n = _np.asarray(n, dtype=float) / _np.linalg.norm(n)
    name = str(_name or _id or "joint")
    kind_ = str(_kind or "free").lower()
    for k, g in gears:
        if g.get("rack"):
            # a rack moves by SLIDING along its teeth: on a fixed joint it is the
            # track a pinion rolls on, on a slide it must slide along itself
            if kind_ in ("revolute", "screw"):
                raise ValueError("%s: rack %d is on a %s joint — a rack slides. Use "
                                 "kind prismatic (axis along the rack) or fixed"
                                 % (str(_name or _id or "joint"), k + 1, kind_))
            if kind_ != "fixed" and abs(float(_np.dot(g["dir"], n))) < 1 - 1e-3:
                raise ValueError("%s: rack %d runs along %s but the joint slides along "
                                 "%s — set the joint's axis/direction along the rack"
                                 % (str(_name or _id or "joint"), k + 1,
                                    _np.round(g["dir"], 3).tolist(), _np.round(n, 3).tolist()))
            continue
        off = g["center"] - piv
        if (_np.linalg.norm(_np.cross(g["axis"], n)) > 1e-3
                or _np.linalg.norm(off - _np.dot(off, n) * n) > 1e-3):
            raise ValueError(
                "%s: gear %d is not on the joint's axis — a gear turns WITH its "
                "body only about its own axis. Give it its own Joint (with this "
                "one as its `parent` if it rides on it, like a planet on its "
                "carrier)." % (name, k + 1))
    if _parent is not None and not (isinstance(_parent, dict) and _parent.get("_noodle_joint")):
        raise ValueError("%s: `parent` takes a Joint" % name)
    kind = str(_kind or "free").lower()
    if kind not in ("free", "revolute", "prismatic", "screw", "fixed"):
        raise ValueError("%s: kind %r — use free, revolute, prismatic, screw or fixed"
                         % (name, kind))
    pitch = float(_pitch or 0.0)
    if kind == "revolute" and _slide is not None:
        raise ValueError("%s: a revolute joint only turns — `slide` is wired. Use "
                         "kind free (turns and slides) or a child prismatic Joint "
                         "with this one as its parent" % name)
    if kind == "prismatic" and (_turn is not None or float(_rpm or 0.0)
                                or _follows is not None):
        raise ValueError("%s: a prismatic joint only slides — `turn`, `rpm` or "
                         "`follows` is set. Use kind free, or a parent revolute "
                         "Joint for the turn" % name)
    if kind == "screw":
        if abs(pitch) < 1e-12:
            raise ValueError("%s: a screw needs its `pitch` (mm per revolution, "
                             "negative = left-handed)" % name)
        if _slide is not None:
            raise ValueError("%s: a screw's slide comes from its turn (pitch) — "
                             "unwire `slide`" % name)
    elif abs(pitch) > 1e-12:
        raise ValueError("%s: `pitch` is only used by kind screw" % name)
    return {"_noodle_joint": True, "id": _id, "name": name, "shapes": shapes,
            "owners": owners, "axis": n.tolist(), "pivot": piv.tolist(),
            "turn": _turn, "slide": _slide, "kind": kind,
            "rpm": float(_rpm or 0.0), "ratio": float(_ratio),
            "follows": _follows, "parent": _parent, "pitch": pitch,
            "limits": {"turn": _limits(_turn_limits, name, "turn"),
                       "slide": _limits(_slide_limits, name, "slide")},
            "gears": [g for _k, g in gears]}


def _limits(_spec, _name="joint", _which="turn"):
    \"\"\"`lo:hi` -> (lo, hi) with None for an open end; '' -> None (no limit).
    Degrees for a turn, mm for a slide.\"\"\"
    s = (str(_spec or "").strip().replace("..", ":").replace("…", ":")
         .replace("−", "-"))
    if not s:
        return None
    if ":" not in s:
        raise ValueError("%s: %s limits %r — write them as `lo:hi` (e.g. `-30:120`, "
                         "`:90` for a maximum only)" % (_name, _which, _spec))
    a, b = (p.strip() for p in s.split(":", 1))
    lo = float(a) if a else None
    hi = float(b) if b else None
    if lo is not None and hi is not None and lo > hi:
        raise ValueError("%s: %s limits %r — the minimum is above the maximum"
                         % (_name, _which, _spec))
    return (lo, hi)


def _pin(_a, _b=None, _at=None, _id=None):
    \"\"\"A point two bodies SHARE: a pin through both, a ball joint. Given in the
    rest pose (world); unwired `_b` = the ground. It is what closes a loop — a
    four-bar, a slider-crank, a finger driven through a link — and a Mechanism
    solves the free bodies (angles, and undriven prismatic slides) so that
    every pin stays shut.\"\"\"
    p = _pt(_at)
    if p is None:
        raise ValueError("a Pin needs `at`: the point the two bodies share")
    for j, w in ((_a, "a"), (_b, "b")):
        if j is not None and not (isinstance(j, dict) and j.get("_noodle_joint")):
            raise ValueError("Pin `%s` takes a Joint" % w)
    if _a is None:
        raise ValueError("a Pin needs at least the joint `a`")
    return {"_noodle_pin": True, "id": _id, "a": _a, "b": _b,
            "at": [float(p.X), float(p.Y), float(p.Z)]}


def _plan_matrix(_plan, _tau):
    \"\"\"4x4 world pose of a `keys` plan at `_tau` s — the same lerp + slerp as
    viewer.js keyInterp (_keys_pose), so what is swept is what the viewport
    shows. It maps the part as MODELLED: x -> R(x - c0) + p.\"\"\"
    import numpy as _np
    p, q = _keys_pose(_plan["times"], _plan["pos"], _plan["quat"], _tau)
    R = _quat_mat(q)
    M = _np.eye(4)
    M[:3, :3] = R
    M[:3, 3] = p - R @ _np.asarray(_plan.get("c0") or [0, 0, 0], float)
    return M


def _export_pose(_x):
    \"\"\"What leaves the program for a FILE: a Mechanism body goes back to where it
    was MODELLED (its `export pose`, default) — the slider moves the picture,
    not the part you print. Everything else, Animate and Drop included, passes
    through unchanged (they export posed at their t, as documented).\"\"\"
    import numpy as _np
    if isinstance(_x, (list, tuple)):
        return type(_x)(_export_pose(i) for i in _x) if isinstance(_x, list) else \
            tuple(_export_pose(i) for i in _x)
    pl = getattr(_x, "_noodle_anim", None)
    if not (isinstance(pl, dict) and pl.get("export") == "model" and pl.get("at")):
        return _x
    at = pl["at"]
    tt, ax, deg = [float(v) for v in at["t"]], [float(v) for v in at["axis"]], float(at["deg"])
    if _is_mesh(_x):
        R = _quat_mat([*(_np.asarray(ax) * math.sin(math.radians(deg) / 2.0)),
                       math.cos(math.radians(deg) / 2.0)])
        M = _np.eye(4)
        M[:3, :3] = R.T
        M[:3, 3] = -R.T @ _np.asarray(tt)
        return _x.transformed(M)
    ops = []
    if any(abs(v) > 1e-12 for v in tt):
        ops.append(("t3", tuple(-v for v in tt)))
    if abs(deg) > 1e-12:
        ops.append(("r", (0.0, 0.0, 0.0), tuple(ax), -deg))
    return _drop_apply(_x, _np.eye(3), _np.zeros(3), ops) if ops else _x.moved(Location())


def _export_glb_anim(_shapes, _path, _precision=0.05):
    \"\"\"An ANIMATED glTF (.glb) of moving bodies — the file to send a client.

    One glTF node per body: its mesh is the part AS MODELLED and its animation
    is the body's own `keys` plan (Mechanism, Animate, Drop scene) as linear
    translation + rotation channels — the same lerp + slerp the viewer plays,
    so the file moves exactly like /view. A body with no keys plan is static,
    where it is drawn. glTF is metres and Y-up: a root node scales mm → m and
    turns Z-up into Y-up, so the parts keep their size and their up.\"\"\"
    import json as _json
    import struct as _struct
    import numpy as _np
    items = []
    for v in (_shapes if isinstance(_shapes, (list, tuple)) else [_shapes]):
        if isinstance(v, (list, tuple)):
            items.extend(v)
        elif v is not None:
            items.append(v)
    if not items:
        raise ValueError("Export Animation: nothing wired")
    blob, views, accs, meshes, nodes, chans, samps = bytearray(), [], [], [], [], [], []
    mats = []

    def add(arr, comp, kind, target=None, minmax=False):
        a = _np.ascontiguousarray(arr)
        while len(blob) % 4:
            blob.append(0)
        off = len(blob)
        blob.extend(a.tobytes())
        bv = {"buffer": 0, "byteOffset": off, "byteLength": a.nbytes}
        if target:
            bv["target"] = target
        views.append(bv)
        acc = {"bufferView": len(views) - 1, "componentType": comp,
               "count": int(a.shape[0]), "type": kind}
        if minmax:
            acc["min"] = [float(x) for x in a.min(axis=0)] if a.ndim > 1 else [float(a.min())]
            acc["max"] = [float(x) for x in a.max(axis=0)] if a.ndim > 1 else [float(a.max())]
        accs.append(acc)
        return len(accs) - 1
    T_end = 0.0
    for i, v in enumerate(items):
        pl = getattr(v, "_noodle_anim", None)
        keys = isinstance(pl, dict) and pl.get("kind") == "keys" and pl.get("times")
        if keys:                              # posed geometry -> as modelled
            if pl.get("at"):
                at = pl["at"]
                h = math.radians(float(at["deg"])) / 2.0
                R = _quat_mat([*(_np.asarray(at["axis"], float) * math.sin(h)), math.cos(h)])
                Mb = _np.eye(4)
                Mb[:3, :3] = R
                Mb[:3, 3] = _np.asarray(at["t"], float)
            else:
                Mb = _plan_matrix(pl, float(pl["t"]) * float(pl.get("T") or pl["times"][-1] or 1.0))
            Minv = _np.linalg.inv(Mb)
        m = v if _is_mesh(v) else _tess_abs(v, _precision)
        P = _np.asarray(m.tm.vertices, float)
        if keys:
            P = P @ Minv[:3, :3].T + Minv[:3, 3]
        F = _np.asarray(m.tm.faces, _np.uint32)
        # flat-ish shading without seams: per-vertex normals of the welded mesh
        N = _np.asarray(_tm().Trimesh(vertices=P, faces=F, process=False).vertex_normals, float)
        ip = add(P.astype(_np.float32), 5126, "VEC3", 34962, True)
        inn = add(N.astype(_np.float32), 5126, "VEC3", 34962)
        ii = add(F.reshape(-1), 5125, "SCALAR", 34963)
        mats.append({"pbrMetallicRoughness": {     # a hue per body (golden angle)
            "baseColorFactor": list(_hsv_rgb((i * 0.618034) % 1.0, 0.55, 0.85)) + [1.0],
            "metallicFactor": 0.1, "roughnessFactor": 0.6}})
        meshes.append({"name": "body%d" % i, "primitives": [{
            "attributes": {"POSITION": ip, "NORMAL": inn}, "indices": ii, "material": i}]})
        name = str(getattr(v, "_noodle_owner", None) or "body%d" % i)
        node = {"name": "%s_%d" % (name, i), "mesh": i}
        if keys:
            ts = _np.asarray(pl["times"], _np.float32)
            c0 = _np.asarray(pl.get("c0") or [0, 0, 0], float)
            trs, rots = [], []
            for p_, q_ in zip(pl["pos"], pl["quat"]):
                Rq = _quat_mat(q_)
                trs.append(_np.asarray(p_, float) - Rq @ c0)
                q = _np.asarray(q_, float)
                rots.append(q / _np.linalg.norm(q))
            for k in range(1, len(rots)):          # shortest path, as slerp takes it
                if float(rots[k] @ rots[k - 1]) < 0:
                    rots[k] = -rots[k]
            it = add(ts, 5126, "SCALAR", None, True)
            ot = add(_np.asarray(trs, _np.float32), 5126, "VEC3")
            orr = add(_np.asarray(rots, _np.float32), 5126, "VEC4")
            samps += [{"input": it, "output": ot, "interpolation": "LINEAR"},
                      {"input": it, "output": orr, "interpolation": "LINEAR"}]
            ni = len(nodes) + 1                       # +1: the root comes first
            chans += [{"sampler": len(samps) - 2, "target": {"node": ni, "path": "translation"}},
                      {"sampler": len(samps) - 1, "target": {"node": ni, "path": "rotation"}}]
            node["translation"] = [float(x) for x in trs[0]]
            node["rotation"] = [float(x) for x in rots[0]]
            T_end = max(T_end, float(ts[-1]))
        nodes.append(node)
    s2 = math.sqrt(0.5)
    root = {"name": "noodle (mm, Z up)", "scale": [0.001, 0.001, 0.001],
            "rotation": [-s2, 0.0, 0.0, s2], "children": list(range(1, len(nodes) + 1))}
    while len(blob) % 4:
        blob.append(0)
    doc = {"asset": {"version": "2.0", "generator": "noodle Export Animation"},
           "scene": 0, "scenes": [{"nodes": [0]}], "nodes": [root] + nodes,
           "meshes": meshes, "materials": mats, "accessors": accs,
           "bufferViews": views, "buffers": [{"byteLength": len(blob)}]}
    if chans:
        doc["animations"] = [{"name": "motion", "channels": chans, "samplers": samps}]
    js = _json.dumps(doc, separators=(",", ":")).encode()
    js += b" " * ((4 - len(js) % 4) % 4)
    out = (_struct.pack("<III", 0x46546C67, 2, 12 + 8 + len(js) + 8 + len(blob))
           + _struct.pack("<II", len(js), 0x4E4F534A) + js
           + _struct.pack("<II", len(blob), 0x004E4942) + bytes(blob))
    with open(_path, "wb") as fh:
        fh.write(out)
    return _path


def _hsv_rgb(_h, _s, _v):
    import colorsys
    return colorsys.hsv_to_rgb(_h, _s, _v)


def _keys_plan_of(_x, _who, _what):
    pl = getattr(_x, "_noodle_anim", None)
    if isinstance(pl, dict) and pl.get("kind") == "keys" and pl.get("times"):
        return pl
    if isinstance(pl, dict):
        raise ValueError("%s: %s moves on an analytic Drop plan — only Mechanism, "
                         "Animate and collide-scene bodies carry keyframes" % (_who, _what))
    raise ValueError("%s: %s does not move — wire a body that comes out of a "
                     "Mechanism (List Item picks one), an Animate or a Drop scene"
                     % (_who, _what))


def _swept_volume(_shape, _frame=None, _step=0.5, _span="", _coords="model",
                  _precision=0.02, _max_poses=1500):
    \"\"\"The SPACE a moving body sweeps: the union of its poses, sampled so that no
    point of it moves more than `_step` mm between two of them (adaptive — a
    slow stretch costs few poses, a fast swing many). With `_frame` wired the
    sweep is taken RELATIVE to that body (what A sweeps as seen by B — the pocket
    to carve in B) and, with coords "model", returned in B's coordinates as
    modelled: subtract it from the part you wired into B's Joint. "at t" puts it
    where B is drawn at the baked t. Returns a mesh (manifold3d union).\"\"\"
    import numpy as _np
    who = "Swept Volume"
    if _shape is None:
        raise ValueError("%s: wire a moving body into `shape`" % who)
    pa = _keys_plan_of(_shape, who, "shape")
    pf = _keys_plan_of(_frame, who, "frame") if _frame is not None else None
    coords = str(_coords or "model").lower()
    if coords not in ("model", "at t"):
        raise ValueError("%s: coords is `model` or `at t`" % who)
    T = float(pa.get("T") or pa["times"][-1] or 1.0)
    sp = _limits(_span, who, "span") if str(_span or "").strip() else None
    a0 = 0.0 if sp is None or sp[0] is None else sp[0]
    a1 = 1.0 if sp is None or sp[1] is None else sp[1]
    if not (0.0 <= a0 < a1 <= 1.0):
        raise ValueError("%s: span is `t0:t1` with 0 <= t0 < t1 <= 1" % who)
    step = float(_step or 0.5)
    if step <= 0:
        raise ValueError("%s: step must be > 0 mm" % who)
    tb = float(pa["t"]) * T
    Mab_inv = _np.linalg.inv(_plan_matrix(pa, tb))        # posed geometry -> as modelled
    if pf is not None:
        Mfb = _plan_matrix(pf, float(pf["t"]) * float(pf.get("T") or T))
    else:
        Mfb = _np.eye(4)
    place = Mfb if coords == "at t" else _np.eye(4)

    def X(tau):          # posed A -> its pose at tau, in the output coordinates
        M = _plan_matrix(pa, tau) @ Mab_inv
        if pf is not None:
            M = _np.linalg.inv(_plan_matrix(pf, tau)) @ M
        return place @ M
    base = _to_manifold(_shape if _is_mesh(_shape) else _tess_abs(_shape, _precision), who)
    vp = _np.asarray(base.to_mesh().vert_properties, float)[:, :3]
    lo_, hi_ = vp.min(axis=0), vp.max(axis=0)
    corners = _np.array([[x, y, z, 1.0] for x in (lo_[0], hi_[0])
                         for y in (lo_[1], hi_[1]) for z in (lo_[2], hi_[2])])
    # the displacement of a rigid motion is affine in x: over the body it is
    # largest at a corner of its box, so 8 corners bound every vertex
    knots = sorted({a0 * T, a1 * T} | {t_ for t_ in pa["times"] if a0 * T < t_ < a1 * T}
                   | ({t_ for t_ in pf["times"] if a0 * T < t_ < a1 * T} if pf else set()))
    taus, worst = [knots[0]], 0.0
    for u, v in zip(knots, knots[1:]):
        cu, cv = corners @ X(u).T, corners @ X(v).T
        d = float(_np.linalg.norm((cv - cu)[:, :3], axis=1).max())
        n = max(1, int(math.ceil(d / step)))
        taus += [u + (v - u) * i / n for i in range(1, n + 1)]
    if len(taus) > int(_max_poses):
        raise ValueError("%s: %d poses at a %g mm step (cap %d) — raise the step or "
                         "narrow the span" % (who, len(taus), step, int(_max_poses)))
    for u, v in zip(taus, taus[1:]):
        cu, cv = corners @ X(u).T, corners @ X(v).T
        worst = max(worst, float(_np.linalg.norm((cv - cu)[:, :3], axis=1).max()))
    mf = _mf()
    parts = [base.transform(X(tau)[:3, :]) for tau in taus]
    env = parts[0] if len(parts) == 1 else mf.Manifold.batch_boolean(parts, mf.OpType.Add)
    out = _from_manifold(env)
    if out is None:
        raise ValueError("%s: the union came out empty" % who)
    return out


def _follower(_against, _toward="min", _range="", _tol=0.001, _id=None, _name=None):
    \"\"\"A value decided by CONTACT: a spring pushes the joint toward `_toward`
    (min or max of `_range`), and it stops where its body touches `_against`'s.
    Wired into a Joint's `turn` (degrees) or `slide` (mm) like a Keyframes —
    a cam follower, a latch riding a ramp, a free half held against a rib; with
    no spring at all it is the TRAVEL to contact ("how far can it open").
    Solved per frame on the real geometry (manifold3d), by bisection.\"\"\"
    name = str(_name or _id or "follower")
    if not (isinstance(_against, dict) and _against.get("_noodle_joint")):
        raise ValueError("%s: `against` takes the Joint whose body stops it" % name)
    toward = str(_toward or "min").lower()
    if toward not in ("min", "max"):
        raise ValueError("%s: toward is min or max" % name)
    rng = _limits(_range, name, "range") if str(_range or "").strip() else None
    if rng is not None and (rng[0] is None or rng[1] is None):
        raise ValueError("%s: the range needs both ends (`lo:hi`)" % name)
    tol = float(_tol or 0.001)
    if tol <= 0:
        raise ValueError("%s: tol must be > 0" % name)
    return {"kind": "follower", "id": _id, "name": name, "against": _against,
            "toward": toward, "range": rng, "tol": tol}


def _contact(_a, _b, _mode="expected", _gap=0.3, _id=None, _name=None):
    \"\"\"A RULE for one pair of bodies in a Mechanism's collision check, wired in
    like a Pin. `expected`: they are MEANT to touch (a pin in its bush, a TPU
    detent that presses on purpose) — their overlap is listed, never counted.
    `ignore`: not checked at all. `clearance`: they must stay at least `_gap` mm
    apart over the whole motion — any overlap AND any gap under it fails, rest
    pose included (a declared clearance is a requirement, not a baseline).\"\"\"
    name = str(_name or _id or "contact")
    for j, w in ((_a, "a"), (_b, "b")):
        if not (isinstance(j, dict) and j.get("_noodle_joint")):
            raise ValueError("%s: `%s` takes a Joint" % (name, w))
    if (_a.get("id") or id(_a)) == (_b.get("id") or id(_b)):
        raise ValueError("%s: a and b are the same Joint" % name)
    mode = str(_mode or "expected").lower()
    if mode not in ("expected", "ignore", "clearance"):
        raise ValueError("%s: mode %r — use expected, ignore or clearance" % (name, mode))
    gap = float(_gap or 0.0)
    if mode == "clearance" and gap <= 0:
        raise ValueError("%s: a clearance needs a gap > 0 mm" % name)
    return {"_noodle_contact": True, "id": _id, "name": name, "a": _a, "b": _b,
            "mode": mode, "gap": gap}


def _tess_abs(_x, _tol):
    \"\"\"Tessellate a B-Rep to an ABSOLUTE chordal deviation of `_tol` mm.

    build123d's tessellate() meshes with BRepMesh in RELATIVE mode (deflection
    scaled by each edge's size): asked for 0.02 on a Ø20 cylinder it gave a
    0.028 mm sagitta, and asked for 0.005 still 0.024. Measured contact and
    clearance need millimetres, so mesh a COPY absolutely first — tessellate()
    then reuses that triangulation. The copy matters: the input may be the memo
    cache's own shape, and its triangulation is shared with every preview.\"\"\"
    import copy as _copy
    from OCP.BRepMesh import BRepMesh_IncrementalMesh
    sc = _copy.deepcopy(_x)
    BRepMesh_IncrementalMesh(sc.wrapped, float(_tol), False, 0.5, True)
    verts, tris = sc.tessellate(float(_tol), 0.5)
    return Mesh(_tm().Trimesh(vertices=[[v.X, v.Y, v.Z] for v in verts],
                              faces=[list(t) for t in tris], process=True))


def _man_stats(_x):
    \"\"\"(volume, area, centroid) of a manifold, in numpy — the overlap of two
    bodies. Its mean thickness 2V/A is the penetration DEPTH of a thin overlap
    (a slab of area S and depth d has V = S·d and A ≈ 2S).\"\"\"
    import numpy as _np
    msh = _x.to_mesh()
    V = _np.asarray(msh.vert_properties[:, :3], dtype=float)
    F = _np.asarray(msh.tri_verts, dtype=int)
    a, b, c = V[F[:, 0]], V[F[:, 1]], V[F[:, 2]]
    cr = _np.cross(b - a, c - a)
    area = 0.5 * float(_np.linalg.norm(cr, axis=1).sum())
    vol6 = _np.einsum("ij,ij->i", a, _np.cross(b, c))
    vol = float(vol6.sum()) / 6.0
    if abs(vol) < 1e-15:
        cen = V.mean(axis=0) if len(V) else _np.zeros(3)
    else:
        cen = ((a + b + c) * vol6[:, None]).sum(axis=0) / (4.0 * vol6.sum())
    return abs(vol), area, cen


def _law_env():
    \"\"\"The closed vocabulary of a Coupling law. `sin…` take RADIANS like
    Python; `sind…` take DEGREES — a joint's turn arrives in degrees, and
    `sin(x)` on it is wrong without saying so.\"\"\"
    r, d = math.radians, math.degrees
    return {"pi": math.pi, "e": math.e,
            "sin": math.sin, "cos": math.cos, "tan": math.tan,
            "asin": math.asin, "acos": math.acos, "atan": math.atan,
            "atan2": math.atan2, "sind": lambda a: math.sin(r(a)),
            "cosd": lambda a: math.cos(r(a)), "tand": lambda a: math.tan(r(a)),
            "asind": lambda v: d(math.asin(v)), "acosd": lambda v: d(math.acos(v)),
            "atand": lambda v: d(math.atan(v)), "atan2d": lambda y, x: d(math.atan2(y, x)),
            "radians": r, "degrees": d, "sqrt": math.sqrt, "exp": math.exp,
            "log": math.log, "hypot": math.hypot, "abs": abs, "min": min,
            "max": max, "floor": math.floor, "ceil": math.ceil, "pow": pow,
            "sign": lambda v: (v > 0) - (v < 0),
            "clamp": lambda v, lo, hi: max(lo, min(hi, v))}


def _law(_expr, _name="coupling"):
    \"\"\"Compile a law `f(x, t)` once: x = the source's value (degrees for a
    turn, mm for a slide; seconds when there is no source), t = seconds.
    Arithmetic, comparisons, `a if c else b` and the functions of _law_env —
    nothing else, so a typo is an error naming what IS available instead of a
    NameError halfway through a solve.\"\"\"
    import ast as _ast
    src = str(_expr or "").strip().replace("^", "**").replace("−", "-")
    if not src:
        raise ValueError("%s: the law is empty — write it in x, e.g. `4.7*sind(x)`"
                         % _name)
    try:
        tree = _ast.parse(src, mode="eval")
    except SyntaxError as exc:
        raise ValueError("%s: the law %r does not parse (%s)" % (_name, src, exc.msg))
    env = _law_env()
    ok = (_ast.Expression, _ast.BinOp, _ast.UnaryOp, _ast.BoolOp, _ast.Compare,
          _ast.IfExp, _ast.Call, _ast.Name, _ast.Load, _ast.Constant,
          _ast.operator, _ast.unaryop, _ast.boolop, _ast.cmpop)
    for nd in _ast.walk(tree):
        if not isinstance(nd, ok):
            raise ValueError("%s: %r — a law is one expression in x and t "
                             "(no %s)" % (_name, src, type(nd).__name__))
        if isinstance(nd, _ast.Name) and nd.id not in env and nd.id not in ("x", "t"):
            raise ValueError("%s: unknown name %r in %r — use x (the source's value), "
                             "t (seconds) and %s" % (_name, nd.id, src,
                                                    ", ".join(sorted(env))))
        if isinstance(nd, _ast.Call) and not (isinstance(nd.func, _ast.Name)
                                              and nd.func.id in env):
            raise ValueError("%s: %r calls something that is not a law function"
                             % (_name, src))
        if isinstance(nd, _ast.Constant) and not isinstance(nd.value, (int, float)):
            raise ValueError("%s: %r — only numbers in a law" % (_name, src))
    code = compile(tree, "<law>", "eval")
    g = dict(env)
    g["__builtins__"] = {}

    def f(x, t=0.0):
        return float(eval(code, g, {"x": float(x), "t": float(t)}))
    try:
        f(0.0, 0.0)
    except (ValueError, ZeroDivisionError, OverflowError):
        pass                               # a law may be undefined at 0 — fine
    except Exception as exc:
        raise ValueError("%s: %r fails (%s)" % (_name, src, exc))
    return f


def _cam_table(_table="", _xs=None, _ys=None, _name="coupling"):
    \"\"\"`x:y, …` (or two wired lists) -> sorted (xs, ys), or None.\"\"\"
    if _xs is not None and _ys is not None:
        xs = [float(v) for v in (_xs if isinstance(_xs, (list, tuple)) else [_xs])]
        ys = [float(v) for v in (_ys if isinstance(_ys, (list, tuple)) else [_ys])]
        if len(xs) != len(ys):
            raise ValueError("%s: xs and ys must be the same length (%d vs %d)"
                             % (_name, len(xs), len(ys)))
        pairs = list(zip(xs, ys))
    else:
        pairs = []
        for tok in str(_table or "").replace(";", ",").replace("\\n", ",").split(","):
            tok = tok.strip().replace("−", "-")
            if not tok:
                continue
            if ":" not in tok:
                raise ValueError("%s: table entry %r is not `x:y`" % (_name, tok))
            a, b = tok.split(":", 1)
            pairs.append((float(a), float(b)))
    if not pairs:
        return None
    if len(pairs) < 2:
        raise ValueError("%s: a table needs at least two points" % _name)
    pairs.sort(key=lambda p: p[0])
    return [p[0] for p in pairs], [p[1] for p in pairs]


def _coupling(_source=None, _of="turn", _law_src="x", _table="", _xs=None,
              _ys=None, _id=None, _name=None):
    \"\"\"One joint value as a FUNCTION of another's — a plan, wired where a
    Keyframes goes (a Joint's `turn` or `slide`). A cam, a slide that follows a
    hinge non-linearly, a variable ratio. With no source it is a function of
    time. Compiled here so a bad law fails on this node, not in the Mechanism.\"\"\"
    name = str(_name or _id or "coupling")
    if _source is not None and not (isinstance(_source, dict)
                                    and _source.get("_noodle_joint")):
        raise ValueError("%s: `source` takes a Joint (or nothing, for time)" % name)
    of = str(_of or "turn").lower()
    if of not in ("turn", "slide"):
        raise ValueError("%s: `of` is turn or slide" % name)
    tab = _cam_table(_table, _xs, _ys, name)
    if tab is None:
        _law(_law_src, name)               # validate now
    return {"kind": "coupling", "id": _id, "name": name, "source": _source,
            "of": of, "law": None if tab else str(_law_src), "table": tab}


def _coupling_fn(_plan):
    \"\"\"A Coupling plan -> f(x, t).\"\"\"
    import numpy as _np
    if _plan.get("table"):
        xs, ys = _plan["table"]
        return lambda x, t=0.0: float(_np.interp(float(x), xs, ys))
    return _law(_plan["law"], _plan.get("name") or "coupling")


def _mechanism(_joints, _t=1.0, _duration=0.0, _hold=0.0, _engage="clash",
               _check=120, _precision=0.02, _export="model"):
    \"\"\"Solve a mechanism on a clock and bake it.

    Every body turns (and slides) about an axis given in the rest pose; a body
    with a parent turns relative to it, so the world pose of a body is its
    parent's composed with its own. Per frame, sequentially from tau=0 (an
    engagement's phase recovery and a loop's warm start both need a history):
      1. drivers dictate their turn/slide;
      2. a breadth-first pass carries them through the couplings live at that
         frame — gears in mesh, found from the geometry every frame, and
         `follows`;
      3. the bodies still free and tied to a Pin are solved together so every
         pin stays shut (damped Gauss-Newton, warm-started from the frame
         before — which is what keeps a linkage on its assembly branch);
      4. a second pass carries the solved bodies through their gears.
    A body nothing reaches keeps its angle. Collisions are then a CHECK over
    sampled frames, never a force.
    Returns {"bodies", "report", "clash", "trace"}.\"\"\"
    import numpy as _np
    import time as _time
    t_start = _time.perf_counter()

    def flat(x):
        if x is None:
            return []
        if isinstance(x, (list, tuple)):
            return [y for v in x for y in flat(v)]
        return [x]
    J, PINS, RULES, seen = [], [], [], set()
    stack = flat(_joints)
    while stack:              # followed joints, parents and pinned bodies join
        j = stack.pop(0)
        if isinstance(j, dict) and j.get("_noodle_pin"):
            if id(j) not in seen:
                seen.add(id(j))
                PINS.append(j)
                stack += [x for x in (j["a"], j["b"]) if x is not None]
            continue
        if isinstance(j, dict) and j.get("_noodle_contact"):
            if id(j) not in seen:
                seen.add(id(j))
                RULES.append(j)
                stack += [j["a"], j["b"]]
            continue
        if not (isinstance(j, dict) and j.get("_noodle_joint")):
            raise ValueError("Mechanism takes Joint, Pin and Contact nodes (got %s)"
                             % type(j).__name__)
        key = j.get("id") or id(j)
        if key in seen:
            continue
        seen.add(key)
        J.append(j)
        stack += [x for x in (j.get("follows"), j.get("parent")) if x is not None]
        for w_ in ("turn", "slide"):          # a Coupling's source joins too
            pl_ = j.get(w_)
            if (isinstance(pl_, dict) and pl_.get("kind") == "coupling"
                    and pl_.get("source") is not None):
                stack.append(pl_["source"])
            if isinstance(pl_, dict) and pl_.get("kind") == "follower":
                stack.append(pl_["against"])
    if not J:
        return {"bodies": [], "report": "Mechanism: no joints wired.", "clash": None,
                "trace": {}}
    nb = len(J)
    idx = {(j.get("id") or id(j)): k for k, j in enumerate(J)}

    def ix(j):
        return idx[j.get("id") or id(j)]
    N = [_np.asarray(j["axis"], dtype=float) for j in J]
    P = [_np.asarray(j["pivot"], dtype=float) for j in J]
    PAR = [ix(j["parent"]) if j.get("parent") is not None else -1 for j in J]
    order, state = [], [0] * nb          # parents before children; no cycles

    def visit(k):
        if state[k] == 2:
            return
        if state[k] == 1:
            raise ValueError("%s: its parents form a loop — a body cannot ride on "
                             "itself (close a loop with a Pin instead)" % J[k]["name"])
        state[k] = 1
        if PAR[k] >= 0:
            visit(PAR[k])
        state[k] = 2
        order.append(k)
    for k in range(nb):
        visit(k)

    # tracks ------------------------------------------------------------------
    turn_f, slide_f, ends = [None] * nb, [None] * nb, [0.0]
    # LAWS: one joint value as a function of another's, solved inside the frame
    # (a Coupling with a source, and the pitch of a screw). (target k, target
    # dof, source k or None, source dof, f(x, t), label)
    LAWS = []
    FOL = []          # (k, dof, against k, toward, lo, hi, tol, name)
    for k, j in enumerate(J):
        for w_ in ("turn", "slide"):
            pl_ = j.get(w_)
            if isinstance(pl_, dict) and pl_.get("kind") == "follower":
                rng = pl_["range"] or j.get("limits", {}).get(w_)
                if not rng or rng[0] is None or rng[1] is None:
                    raise ValueError("%s: a Follower needs a range — set it on the "
                                     "Follower or as the joint's %s limits"
                                     % (j["name"], w_))
                FOL.append((k, w_, ix(pl_["against"]), pl_["toward"],
                            float(rng[0]), float(rng[1]), pl_["tol"], pl_["name"]))
                j = dict(j)
                j[w_] = None
                continue
            if (isinstance(pl_, dict) and pl_.get("kind") == "coupling"
                    and pl_.get("source") is not None):
                sk_ = ix(pl_["source"])
                LAWS.append((k, w_, sk_, pl_["of"], _coupling_fn(pl_),
                             "%s.%s = %s of %s.%s" % (
                                 j["name"], w_, ("table(x)" if pl_.get("table")
                                                 else pl_["law"]),
                                 J[sk_]["name"], pl_["of"])))
                j = dict(j)
                j[w_] = None                # not on a clock
        if j["kind"] == "screw":
            pt_ = j["pitch"]
            LAWS.append((k, "slide", k, "turn", (lambda x, t=0.0, p=pt_: p * x / 360.0),
                         "%s.slide = %g mm/rev × turn (screw)" % (j["name"], pt_)))
        f, e = _scalar_track(j.get("turn"), N[k], "turn")
        if f is not None:
            turn_f[k] = f
            ends.append(e)
        elif j["kind"] != "fixed" and j["rpm"]:
            w = j["rpm"] * 6.0                         # rpm -> degrees per second
            turn_f[k] = (lambda tau, w=w: w * tau)
        f, e = _scalar_track(j.get("slide"), N[k], "slide")
        if f is not None:
            slide_f[k] = f
            ends.append(e)
    T = float(_duration) if float(_duration) > 0 else (max(ends) or 4.0)
    Ttot = T + max(0.0, float(_hold))
    t = max(0.0, min(float(_t), 1.0))
    # A prismatic joint is LOCKED in turn: it starts the frame decided at 0, so a
    # gear or a follow that tries to turn it is a CONFLICT, not a rotation.
    drivers = [k for k in range(nb) if turn_f[k] is not None
               or J[k]["kind"] in ("fixed", "prismatic")]
    LIM = [J[k].get("limits") or {"turn": None, "slide": None} for k in range(nb)]
    lim_hold, lim_past = {}, {}          # (k, dof) -> [(tau, asked/value)]

    def clamp(k, which, v, tau):
        \"\"\"Stop a DECIDED value at its limit, and remember that it was asked
        for more. v in degrees (turn) or mm (slide).\"\"\"
        lim = LIM[k].get(which)
        if not lim:
            return v
        lo, hi = lim
        c = v
        if lo is not None and c < lo:
            c = lo
        if hi is not None and c > hi:
            c = hi
        if abs(c - v) > 1e-9:
            lim_hold.setdefault((k, which), []).append((tau, v))
        return c

    # the laws as a graph between degrees of freedom: a cycle is an assembly
    # error (x = f(y), y = g(x) has no order to solve it in), found here once.
    LAW_ORDER, lstate = [], {}
    tgt_of = {}
    for li, L in enumerate(LAWS):
        if (L[0], L[1]) in tgt_of:
            raise ValueError("%s: its %s is set by two laws" % (J[L[0]]["name"], L[1]))
        tgt_of[(L[0], L[1])] = li

    def lvisit(li):
        if lstate.get(li) == 2:
            return
        if lstate.get(li) == 1:
            raise ValueError("couplings form a loop through %s — a value cannot "
                             "depend on itself" % LAWS[li][5])
        lstate[li] = 1
        dep = tgt_of.get((LAWS[li][2], LAWS[li][3]))
        if dep is not None:
            lvisit(dep)
        lstate[li] = 2
        LAW_ORDER.append(li)
    for li in range(len(LAWS)):
        lvisit(li)
    LAWT = {L[0] for L in LAWS if L[1] == "turn"}     # turns a law will decide
    LAWT |= {F[0] for F in FOL if F[1] == "turn"}     # ... or a contact will
    # Bodies as manifolds for contact and collisions, tessellated to an ABSOLUTE
    # chordal tolerance (`_precision` mm). The mesh lane's default is 0.5% of the
    # part's diagonal — 0.75 mm on a 150 mm phone, which would swallow a 0.3 mm
    # print-in-place gap whole.
    PREC = max(float(_precision or 0.02), 1e-4)
    _man_cache = {}

    def body_man(k_, who):
        if k_ not in _man_cache:
            parts_ = [_to_manifold(s_ if _is_mesh(s_) else _tess_abs(s_, PREC), who)
                      for s_ in J[k_]["shapes"]]
            _man_cache[k_] = (parts_[0] if len(parts_) == 1 else
                              _mf().Manifold.batch_boolean(parts_, _mf().OpType.Add))
        return _man_cache[k_]
    FMAN = {}
    for F in FOL:
        for k_ in (F[0], F[2]):
            FMAN[k_] = body_man(k_, "a Follower")
    fol_prev = {}
    fol_state = {}            # (k, dof) -> [(tau, value, "contact"|"free"|"jammed")]

    def follow(F, tau):
        \"\"\"Where the spring leaves it: start from the value of the frame before
        (the far end of the range on the first frame), then either MOVE toward
        `toward` until the body first touches the other one, or — if the other
        body has come into it (a cam rising) — be PUSHED BACK until clear. Steps
        are at most 1/100 of the range, so the path is followed and an obstacle
        is not jumped over; the contact itself is bisected to `tol`, always on
        the clear side.\"\"\"
        k, which, a, toward, lo, hi, tol, _nm = F

        def clear(v):
            if which == "turn":
                TH[k] = math.radians(v)
            else:
                S[k] = v
            PO = poses(TH, S)
            mk = FMAN[k].transform(_np.hstack([PO[k][0], PO[k][1][:, None]]))
            ma = FMAN[a].transform(_np.hstack([PO[a][0], PO[a][1][:, None]]))
            return (mk ^ ma).volume() <= 1e-6
        sgn = -1.0 if toward == "min" else 1.0           # direction of the spring
        goal, back = (lo, hi) if toward == "min" else (hi, lo)
        v0 = fol_prev.get((k, which), back)
        cap = (hi - lo) / 100.0

        def march(v_from, v_to, want_clear):
            # first v from v_from toward v_to where clear(v) == want_clear, or None
            d = 1.0 if v_to > v_from else -1.0
            step_, v = min(max(tol * 4.0, cap / 64.0), cap), v_from
            while (v_to - v) * d > 0:
                nv = v + d * step_
                if (v_to - nv) * d < 0:
                    nv = v_to
                if clear(nv) == want_clear:
                    lo_, hi_ = v, nv                       # bracket, then bisect
                    while abs(hi_ - lo_) > tol:
                        mid = 0.5 * (lo_ + hi_)
                        if clear(mid) == want_clear:
                            hi_ = mid
                        else:
                            lo_ = mid
                    return lo_ if not want_clear else hi_
                v = nv
                step_ = min(step_ * 2.0, cap)
            return None
        if clear(v0):
            hit = march(v0, goal, False)                   # free: go until it touches
            v, st = (goal, "free") if hit is None else (hit, "contact")
        else:
            out_ = march(v0, back, True)                   # inside: pushed back out
            v, st = (back, "jammed") if out_ is None else (out_, "contact")
        if which == "turn":
            TH[k] = math.radians(v)
        else:
            S[k] = v
        fol_prev[(k, which)] = v
        fol_state.setdefault((k, which), []).append((tau, v, st))
        return k if which == "turn" else None

    follow_edges = []
    for k, j in enumerate(J):
        if j.get("follows") is not None:
            if abs(j["ratio"]) < 1e-12:
                raise ValueError("%s: follow ratio 0 would freeze it — use kind fixed"
                                 % j["name"])
            follow_edges.append((ix(j["follows"]), k, j["ratio"]))

    def rot(n, th):
        K = _np.array([[0, -n[2], n[1]], [n[2], 0, -n[0]], [-n[1], n[0], 0]])
        return _np.eye(3) + math.sin(th) * K + (1 - math.cos(th)) * (K @ K)

    def poses(TH, S):
        \"\"\"World (R, t) of every body: x_world = R x_rest + t.\"\"\"
        out = [None] * nb
        for k in order:
            Rr = rot(N[k], TH[k])
            tr = P[k] - Rr @ P[k] + S[k] * N[k]
            if PAR[k] >= 0:
                Rp, tp = out[PAR[k]]
                out[k] = (Rp @ Rr, Rp @ tr + tp)
            else:
                out[k] = (Rr, tr)
        return out

    def basis(n):
        e1 = _np.cross(n, [1.0, 0, 0])
        if _np.linalg.norm(e1) < 1e-6:
            e1 = _np.cross(n, [0, 1.0, 0])
        e1 /= _np.linalg.norm(e1)
        return e1, _np.cross(n, e1)

    def ang(v, e1, e2):
        return math.atan2(float(_np.dot(v, e2)), float(_np.dot(v, e1)))

    # gear pairs that could ever mesh: same module, different bodies ------------
    gears = [(k, g) for k in range(nb) for g in J[k]["gears"]]
    def _meshable(ga, gb):
        \"\"\"Which pairs of teeth can ever work together: a pinion with a pinion,
        a ring or a rack — never two rings, two racks, nor a ring and a rack.\"\"\"
        odd = [g for g in (ga, gb) if g.get("internal") or g.get("rack")]
        return len(odd) < 2 and bool(ga.get("bevel")) == bool(gb.get("bevel"))

    def rp_of(g):
        \"\"\"Pitch radius: transverse module x z / 2 (a bevel's at its outer end).\"\"\"
        return g.get("mt", g["m"]) * g["z"] / 2.0

    def tanb(g):
        return math.tan(g.get("helix", 0.0))
    cand = [(gears[a], gears[b]) for a in range(len(gears))
            for b in range(a + 1, len(gears))
            if gears[a][0] != gears[b][0]
            and abs(gears[a][1]["m"] - gears[b][1]["m"]) < 1e-9
            and _meshable(gears[a][1], gears[b][1])]

    def gstate(k, g, PO):
        \"\"\"World (centre, axis, tooth direction) — on a rack: (tooth-0 centre on
        the pitch line, face axis, direction along the rack).\"\"\"
        R, tt = PO[k]
        return (R @ g["center"] + tt, R @ g["axis"],
                R @ (g["dir"] if g.get("rack") else g["xref"]))

    def rack_pair(pa_, pb_, PO):
        \"\"\"(pinion, rack) for a pinion–rack pair, else None.\"\"\"
        if pb_[1].get("rack"):
            return pa_, pb_
        if pa_[1].get("rack"):
            return pb_, pa_
        return None

    def rack_geom(pin, rk, PO):
        (kp, gp), (kr, gr) = pin, rk
        cp, n, xp = gstate(kp, gp, PO)
        o, ar, dr = gstate(kr, gr, PO)
        nr = PO[kr][0] @ _np.asarray(gr["normal"])
        return cp, n, xp, o, ar, dr, nr

    def apex(k, g, PO):
        c, n, _x = gstate(k, g, PO)
        return c - n * rp_of(g) / math.tan(g["cone"])

    def pitch_point(A, B, PO):
        \"\"\"Where the pitch surfaces of a pair touch (world): the point whose
        tooth phases decide the mesh.\"\"\"
        (ka, ga), (kb, gb) = A, B
        rk = rack_pair(A, B, PO)
        if rk is not None:
            cp, n, xp, o, ar, dr, nr = rack_geom(*rk, PO)
            return cp - float(_np.dot(cp - o, nr)) * nr
        ca, na, _xa = gstate(ka, ga, PO)
        cb, nbx, _xb = gstate(kb, gb, PO)
        if ga.get("bevel"):
            e = nbx - float(_np.dot(na, nbx)) * na
            e /= _np.linalg.norm(e)
            d = ga["cone"]
            Re = rp_of(ga) / math.sin(d)
            return apex(ka, ga, PO) + Re * (math.cos(d) * na + math.sin(d) * e)
        if ga.get("internal") or gb.get("internal"):
            (cr, nr_), (cq, gq) = ((ca, na), (cb, gb)) if ga.get("internal") else ((cb, nbx), (ca, ga))
            v = cq - cr
            v = v - float(_np.dot(v, nr_)) * nr_
            return cq + rp_of(gq) * v / _np.linalg.norm(v)
        v = cb - ca
        v = v - float(_np.dot(v, na)) * na
        return ca + rp_of(ga) * v / _np.linalg.norm(v)

    def phase(k, g, PO, P):
        \"\"\"(u, w): the tooth phase at P in pitches (0 = a tooth centred on P;
        it falls as the part moves forward) and the way its pitch surface runs
        there when it does. A helix shifts the phase with the height along the
        face; a bevel is read at its outer pitch circle.\"\"\"
        c, n, x = gstate(k, g, PO)
        v = P - c
        if g.get("rack"):              # (c, n, x) = (tooth-0 centre, face axis, along)
            return ((float(_np.dot(v, x)) - tanb(g) * float(_np.dot(v, n)))
                    / (math.pi * g.get("mt", g["m"])), x)
        sh = float(_np.dot(v, n))
        r = v - sh * n
        r /= _np.linalg.norm(r)
        e1, e2 = basis(n)
        u = (ang(r, e1, e2) - ang(x, e1, e2) - sh * tanb(g) / rp_of(g)) * g["z"] / (2 * math.pi)
        return u, _np.cross(n, r)

    def helix_check(A, B, PO, P):
        \"\"\"Two helicals mesh only with matching helices - the phase must not
        drift along the face. Raises, naming the angle that would fit.\"\"\"
        (ka, ga), (kb, gb) = A, B
        if not (ga.get("helix") or gb.get("helix")):
            return
        _ua, wa = phase(ka, ga, PO, P)
        _ub, wb = phase(kb, gb, PO, P)
        sig = -1.0 if float(_np.dot(wa, wb)) > 0 else 1.0
        fa, fb = gstate(ka, ga, PO)[1], gstate(kb, gb, PO)[1]
        ref = fb if ga.get("rack") else fa
        ka_ = tanb(ga) * float(_np.dot(fa, ref))
        kb_ = tanb(gb) * float(_np.dot(fb, ref))
        if abs(ka_ + sig * kb_) > 1e-6:
            want = -ka_ / (sig * float(_np.dot(fb, ref)))
            raise ValueError("%s and %s sit in mesh but their helices do not match "
                             "(%+.2f° and %+.2f°): set %s's helix to %+.2f°"
                             % (J[ka]["name"], J[kb]["name"],
                                math.degrees(ga.get("helix", 0.0)),
                                math.degrees(gb.get("helix", 0.0)),
                                J[kb]["name"], math.degrees(math.atan(want))))

    def rack_reach(gp, gr):
        \"\"\"How far from tooth 0's centre (along the rack, mm) the pinion's
        centre can be and still touch a rack tooth: the pinion's tip circle
        against the first tooth's flank, at every depth the tip reaches. The
        same beyond the last tooth. A pinion standing on the rack's very edge
        is IN mesh with its first tooth - its teeth reach it.\"\"\"
        rp, m = rp_of(gp), gp["m"]
        ra = rp + m
        cb = math.cos(gr.get("helix", 0.0))
        ta = math.tan(math.radians(gr["pa"])) / cb          # transverse flank slope
        half = math.pi * gr.get("mt", gr["m"]) / 4.0
        best = 0.0
        for i in range(41):
            y = -m + 2 * m * i / 40.0                       # depth below the tip line
            best = max(best, math.sqrt(max(0.0, ra * ra - (rp - y) ** 2)) - y * ta)
        # a helical rack's tooth leans across the face: at the face edge it
        # sits (w/2)·tan(beta) further along
        return best + half + gr["width"] / 2.0 * abs(math.tan(gr.get("helix", 0.0)))

    def live_pairs(PO):
        out = []
        for (ka, ga), (kb, gb) in cand:
            tol = max(0.05, 0.02 * ga["m"])
            if ga.get("bevel"):
                if _np.linalg.norm(apex(ka, ga, PO) - apex(kb, gb, PO)) > tol:
                    continue
                na, nbx = gstate(ka, ga, PO)[1], gstate(kb, gb, PO)[1]
                th = math.acos(max(-1.0, min(1.0, float(_np.dot(na, nbx)))))
                if abs(th - ga["cone"] - gb["cone"]) > 1e-3:
                    continue
                if abs(rp_of(ga) / math.sin(ga["cone"]) - rp_of(gb) / math.sin(gb["cone"])) > tol:
                    continue
                out.append(((ka, ga), (kb, gb), 1.0))
                continue
            rp_ = rack_pair((ka, ga), (kb, gb), PO)
            if rp_ is not None:
                (kp, gp), (kr, gr) = rp_
                cp, n, _xp, o, ar, dr, nr = rack_geom(*rp_, PO)
                if _np.linalg.norm(_np.cross(n, ar)) > 1e-3:
                    continue
                v = cp - o
                if abs(float(_np.dot(v, nr)) - rp_of(gp)) > tol:
                    continue                    # not on the pitch line (or behind it)
                x = float(_np.dot(v, dr))
                pit = math.pi * gr.get("mt", gr["m"])
                reach = rack_reach(gp, gr)
                if x < -reach or x > gr["length"] - pit + reach:
                    continue                    # its teeth cannot reach a rack tooth
                along = float(_np.dot(v, ar))
                lo = max(-gr["width"] / 2, along - gp["width"] / 2)
                hi = min(gr["width"] / 2, along + gp["width"] / 2)
                if hi - lo > 1e-6:
                    helix_check((ka, ga), (kb, gb), PO, pitch_point((ka, ga), (kb, gb), PO))
                    out.append(((ka, ga), (kb, gb), min(1.0, (hi - lo) / min(gr["width"], gp["width"]))))
                continue
            ca, na, _xa = gstate(ka, ga, PO)
            cb, nbx, _xb = gstate(kb, gb, PO)
            if _np.linalg.norm(_np.cross(na, nbx)) > 1e-3:
                continue
            v = cb - ca
            along = float(_np.dot(v, na))
            perp = v - along * na
            if ga.get("internal") or gb.get("internal"):
                if ga["z"] == gb["z"]:
                    continue
                dist = abs(rp_of(ga) - rp_of(gb))   # the pinion runs INSIDE
            else:
                dist = rp_of(ga) + rp_of(gb)
            if abs(_np.linalg.norm(perp) - dist) > tol:
                continue
            lo = max(-ga["width"] / 2, along - gb["width"] / 2)
            hi = min(ga["width"] / 2, along + gb["width"] / 2)
            if hi - lo > 1e-6:
                helix_check((ka, ga), (kb, gb), PO, pitch_point((ka, ga), (kb, gb), PO))
                full = min(ga["width"], gb["width"])
                out.append(((ka, ga), (kb, gb), min(1.0, (hi - lo) / full)))
        return out

    def gear_delta_straight(src, dst, TH, S):
        \"\"\"How much body dst must turn (rad, its own joint angle) so that its
        gear meshes with src's gear in the CURRENT poses, as (delta, pitch).
        On the line of centres a tooth of one faces a space of the other; the
        angles are measured on the actual tooth directions, so it holds for a
        gear on a moving body too (a planet).\"\"\"
        (ks, gs), (kd, gd) = src, dst
        PO = poses(TH, S)
        rp_ = rack_pair(src, dst, PO)
        if rp_ is not None:
            # phases AT THE PITCH POINT, in fractions of a pitch: the pinion's
            # (0 = a tooth centred there, counted the way it turns), the rack's
            # (0 = tooth 0's centre, counted along the rack). Interleaved teeth
            # = u_r ± u_p = 1/2, the sign set by which way the pinion's pitch
            # surface runs along the rack (sg_r).
            (kp, gp), (kr, gr) = rp_
            cp, n, xp, o, _ar, dr, nr = rack_geom(*rp_, PO)
            e1, e2 = basis(n)
            zp, mp = gp["z"], gr["m"]
            u_p = (ang(-nr, e1, e2) - ang(xp, e1, e2)) * zp / (2 * math.pi)
            P = cp - float(_np.dot(cp - o, nr)) * nr
            u_r = float(_np.dot(P - o, dr)) / (math.pi * mp)
            sg_r = 1.0 if float(_np.dot(_np.cross(n, nr), dr)) > 0 else -1.0
            if kd == kr and gd is gr:
                # the rack moves: +D mm along dr lowers u_r by D/(pi m)
                err = u_r - (0.5 - sg_r * u_p)
                err -= round(err)
                return err * math.pi * mp, math.pi * mp
            # the pinion turns: +delta about n lowers u_p by delta z/(2 pi)
            err = u_p - sg_r * (0.5 - u_r)
            err -= round(err)
            Rp = PO[PAR[kd]][0] if PAR[kd] >= 0 else _np.eye(3)
            sg = 1.0 if _np.dot(Rp @ N[kd], n) > 0 else -1.0
            return err * 2 * math.pi / zp * sg, 2 * math.pi / zp
        cs, ns, xs = gstate(ks, gs, PO)
        cd, _nd, xd = gstate(kd, gd, PO)
        e1, e2 = basis(ns)
        v = cd - cs
        perp = v - _np.dot(v, ns) * ns
        phi = ang(perp, e1, e2)
        ps, pd = ang(xs, e1, e2), ang(xd, e1, e2)
        if gd.get("internal"):        # pinion -> its ring: same sense, pitch point beyond the pinion
            tgt = phi + math.pi - (gs["z"] / gd["z"]) * (phi + math.pi - ps) - math.pi / gd["z"]
        elif gs.get("internal"):      # ring -> a pinion inside it
            tgt = phi - (gs["z"] / gd["z"]) * (phi - ps) - math.pi / gd["z"]
        else:
            tgt = phi + math.pi + math.pi / gd["z"] - (gs["z"] / gd["z"]) * (ps - phi)
        Rp = PO[PAR[kd]][0] if PAR[kd] >= 0 else _np.eye(3)
        sg = 1.0 if _np.dot(Rp @ N[kd], ns) > 0 else -1.0
        pitch = 2 * math.pi / gd["z"]
        d = (tgt - pd) * sg
        return d - round(d / pitch) * pitch, pitch

    def gear_delta(src, dst, TH, S):
        \"\"\"How much body dst must move - rad of its joint angle, or mm along a
        rack - so that its teeth mesh with src's in the CURRENT poses, as
        (delta, pitch). At the pitch point a tooth of one faces a space of the
        other: u_src + sig*u_dst = 1/2 (mod 1), sig set by whether the two
        pitch surfaces run the same way there. One rule for every pair -
        spur, ring, rack, helical, bevel - on the actual tooth directions, so
        it holds for a gear on a moving body too (a planet).\"\"\"
        (ks, gs), (kd, gd) = src, dst
        if not any(g.get(k) for g in (gs, gd) for k in ("helix", "bevel")):
            # straight teeth keep their own formulas: the same physics, but a
            # pair modelled tooth ON tooth (half a pitch off either way) breaks
            # the tie as it always did, so saved projects keep their numbers
            return gear_delta_straight(src, dst, TH, S)
        PO = poses(TH, S)
        P = pitch_point(src, dst, PO)
        us, ws = phase(ks, gs, PO, P)
        ud, wd = phase(kd, gd, PO, P)
        sig = -1.0 if float(_np.dot(ws, wd)) > 0 else 1.0
        E = us + sig * ud - 0.5
        E -= round(E)
        if gd.get("rack"):
            pit = math.pi * gd.get("mt", gd["m"])
            return sig * E * pit, pit
        n = gstate(kd, gd, PO)[1]
        Rp = PO[PAR[kd]][0] if PAR[kd] >= 0 else _np.eye(3)
        sg = 1.0 if _np.dot(Rp @ N[kd], n) > 0 else -1.0
        pitch = 2 * math.pi / gd["z"]
        return sig * sg * E * pitch, pitch

    TH = [0.0] * nb
    S = [0.0] * nb
    engaging = {}               # pair key -> phase error (rad) still to recover
    prev_keys = set()
    prev_racks = {}                       # rack pair key -> (pinion, rack) names
    ran_off = []                          # (tau, pinion, rack): left mesh mid-motion
    events, conflicts, misses = [], {}, []

    def pkey(pr):
        return (id(pr[0][1]), id(pr[1][1]))

    def propagate(roots, pairs, done, new, first, tau):
        adj = {k: [] for k in range(nb)}
        for pr in pairs:
            (ka, ga), (kb, gb), fr = pr
            adj[ka].append(("g", (ka, ga), (kb, gb), fr, pkey(pr)))
            adj[kb].append(("g", (kb, gb), (ka, ga), fr, pkey(pr)))
        for (l, k, r) in follow_edges:
            adj[l].append(("f", k, r))
            adj[k].append(("f", l, 1.0 / r))
        queue = list(roots)
        while queue:
            i = queue.pop(0)
            for e in adj[i]:
                if e[0] == "f":
                    j, val = e[1], TH[i] * e[2]
                    if j in LAWT and j not in done:
                        continue                   # its law decides it
                    if j in done:
                        if abs(TH[j] - val) > 1e-6:
                            conflicts.setdefault((J[i]["name"], J[j]["name"]), tau)
                        continue
                    TH[j] = val
                else:
                    src, dst, fr, key = e[1], e[2], e[3], e[4]
                    j = dst[0]
                    if src[1].get("rack") and i in rack_free and i not in gslide:
                        continue                   # its slide is not decided yet
                    if dst[1].get("rack"):
                        # a rack answers with its SLIDE (mm along it -> along its joint)
                        d, pitch = gear_delta(src, dst, TH, S)
                        if j not in rack_free or j in gslide:
                            if key not in engaging and abs(d) > MESH_TOL:
                                conflicts.setdefault((J[i]["name"], J[j]["name"]), tau)
                            continue
                        PO_ = poses(TH, S)
                        Rp = PO_[PAR[j]][0] if PAR[j] >= 0 else _np.eye(3)
                        dr = PO_[j][0] @ _np.asarray(dst[1]["dir"])
                        c = float(_np.dot(Rp @ N[j], dr))
                        if abs(c) < 1e-6:
                            continue
                        if key in new and abs(d) > 1e-6 and not first:
                            events.append((tau, J[i]["name"], J[j]["name"],
                                           math.degrees(d / rp_of(src[1]))))
                            if str(_engage) == "clash":
                                engaging[key] = -d
                        if key in engaging:
                            err = engaging[key]
                            S[j] = S[j] + (d + err * (1.0 - fr)) / c
                            if fr >= 1.0:
                                engaging.pop(key)
                        else:
                            S[j] = S[j] + d / c
                        gslide.add(j)
                        queue.append(j)
                        continue
                    d, pitch = gear_delta(src, dst, TH, S)
                    if j in done:
                        # a disagreement is measured AT THE TEETH: a micron on the
                        # pitch circle, not 1e-6 rad — planets placed by rounded
                        # coordinates are off by that much and are not a locked train
                        if key not in engaging and abs(d) * rp_of(dst[1]) > MESH_TOL:
                            conflicts.setdefault((J[i]["name"], J[j]["name"]), tau)
                        continue
                    if key in new and abs(d) > 1e-6 and not first:
                        events.append((tau, J[i]["name"], J[j]["name"], math.degrees(d)))
                        if str(_engage) == "clash":
                            engaging[key] = -d          # j is BEHIND by d
                    if key in engaging:
                        err = engaging[key]
                        TH[j] = TH[j] + d + err * (1.0 - fr)
                        if fr >= 1.0:
                            engaging.pop(key)
                    else:
                        TH[j] = TH[j] + d
                done.add(j)
                queue.append(j)

    MESH_TOL = 1e-3                       # mm at the pitch circle
    loop_slide = {}                       # k -> the slide a loop solved last frame
    FOLD = {(F[0], F[1]) for F in FOL}
    # a rack whose slide nothing else decides takes it from the pinion it meshes
    # with; it keeps it from frame to frame (left alone, a rack stays put)
    rack_free = {k for k in range(nb)
                 if any(g.get("rack") for g in J[k]["gears"])
                 and J[k]["kind"] in ("prismatic", "free") and slide_f[k] is None
                 and (k, "slide") not in tgt_of and (k, "slide") not in FOLD}
    gslide, rack_keep = set(), {}

    def close_loops(done, tau):
        \"\"\"Solve the free bodies tied to pins so every pin stays shut.\"\"\"
        if not PINS:
            return set()
        U, US = set(), set()
        for pn in PINS:
            for j in (pn["a"], pn["b"]):
                k = ix(j) if j is not None else -1
                while k >= 0:
                    if k not in done and k not in LAWT:
                        U.add(k)
                    # a slide nobody decides is an unknown too: the slider of a
                    # slider-crank, a pin running in a slot
                    if (J[k]["kind"] in ("prismatic", "free") and slide_f[k] is None
                            and (k, "slide") not in tgt_of and (k, "slide") not in FOLD
                            and k not in gslide):
                        US.add(k)
                    k = PAR[k]
        U, US = sorted(U), sorted(US)
        if not U and not US:
            return set()
        for k in US:                     # warm start: where it was a frame ago
            S[k] = loop_slide.get(k, 0.0)
        nU = len(U)
        at = [_np.asarray(pn["at"], dtype=float) for pn in PINS]
        ka = [ix(pn["a"]) for pn in PINS]
        kb = [ix(pn["b"]) if pn["b"] is not None else -1 for pn in PINS]

        def resid(x):
            th, sl = list(TH), list(S)
            for u, v in zip(U, x[:nU]):
                th[u] = v
            for u, v in zip(US, x[nU:]):
                sl[u] = v
            PO = poses(th, sl)
            r = []
            for p, a, b in zip(at, ka, kb):
                pa = PO[a][0] @ p + PO[a][1]
                pb = (PO[b][0] @ p + PO[b][1]) if b >= 0 else p
                r.extend(pa - pb)
            return _np.asarray(r)
        x = _np.asarray([TH[u] for u in U] + [S[u] for u in US], dtype=float)
        # never jump branches: at most 0.5 rad or 5 mm per iteration
        cap = _np.asarray([0.5] * nU + [5.0] * len(US))
        lam = 1e-6
        r = resid(x)
        for _it in range(60):
            if float(_np.abs(r).max()) < 1e-10:
                break
            Jm = _np.empty((len(r), len(x)))
            for c in range(len(x)):
                dx = _np.zeros_like(x)
                dx[c] = 1e-7
                Jm[:, c] = (resid(x + dx) - r) / 1e-7
            A = Jm.T @ Jm
            step = _np.linalg.solve(A + lam * (_np.diag(_np.diag(A)) + 1e-12 * _np.eye(len(x))),
                                    -Jm.T @ r)
            step = _np.clip(step, -cap, cap)
            r2 = resid(x + step)
            if float(r2 @ r2) < float(r @ r):
                x, r, lam = x + step, r2, max(lam / 10, 1e-12)
            else:
                lam *= 10
                if lam > 1e8:
                    break
        for u, v in zip(U, x[:nU]):
            TH[u] = float(v)
        for u, v in zip(US, x[nU:]):
            S[u] = float(v)
            loop_slide[u] = float(v)
        gap = float(_np.abs(r).max()) if len(r) else 0.0
        if gap > 1e-3:
            misses.append((tau, gap))
        return set(U)

    def step(tau, first):
        nonlocal prev_keys, prev_racks
        tc = min(tau, T)
        gslide.clear()
        for k in range(nb):
            S[k] = (clamp(k, "slide", float(slide_f[k](tc)), tau) if slide_f[k]
                    else rack_keep.get(k, 0.0))
        for k in drivers:
            TH[k] = (math.radians(clamp(k, "turn", float(turn_f[k](tc)), tau))
                     if turn_f[k] else 0.0)
        done = set(drivers)
        applied = set()

        def laws(final=False):
            \"\"\"Apply every law whose source is decided (all that remain when
            final). Returns (how many applied, bodies whose TURN they decided).\"\"\"
            n_ap, roots = 0, []
            for li in LAW_ORDER:
                if li in applied:
                    continue
                k, which, sk, of, fn, label = LAWS[li]
                if not final:
                    if of == "turn" and sk not in done:
                        continue
                    if of == "slide" and tgt_of.get((sk, "slide")) not in (None, *applied):
                        continue
                x = math.degrees(TH[sk]) if of == "turn" else S[sk]
                v = clamp(k, which, fn(x, tc), tau)
                applied.add(li)
                n_ap += 1
                if which == "slide":
                    S[k] = v
                else:
                    val = math.radians(v)
                    if k in done:
                        if abs(TH[k] - val) > 1e-6:
                            conflicts.setdefault((J[sk]["name"], J[k]["name"]), tau)
                        continue
                    TH[k] = val
                    done.add(k)
                    roots.append(k)
            return n_ap, roots

        # laws fed by drivers alone go first: a slide they decide can take a
        # gear in or out of mesh, which is read next
        _n0, roots0 = laws()
        pairs = live_pairs(poses(TH, S))
        keys = {pkey(pr) for pr in pairs}
        for gone in set(engaging) - keys:
            engaging.pop(gone)
        new = keys - prev_keys

        def settle(roots):
            propagate(roots, pairs, done, new, first, tau)
            while True:
                n_ap, more = laws()
                if not n_ap:
                    break
                propagate(more, pairs, done, new, first, tau)
        settle(list(drivers) + roots0)
        solved = close_loops(done, tau)
        if solved:
            done |= solved
            settle(sorted(solved))
        _n, rest_ = laws(final=True)      # sources nothing decided keep their value
        if rest_:
            propagate(rest_, pairs, done, new, first, tau)
        for k in gslide:
            rack_keep[k] = S[k]
        for F in FOL:                     # last: they read everyone's pose
            kk = follow(F, tau)
            if kk is not None and kk not in done:
                done.add(kk)
                propagate([kk], pairs, done, new, first, tau)
        for k in range(nb):               # a TRANSMITTED value cannot be stopped
            for which, val in (("turn", math.degrees(TH[k])), ("slide", S[k])):
                lim = LIM[k].get(which)
                if lim and ((lim[0] is not None and val < lim[0] - 1e-6)
                            or (lim[1] is not None and val > lim[1] + 1e-6)):
                    lim_past.setdefault((k, which), []).append((tau, val))
        prev_keys = keys
        racks_now = {}
        for pr in pairs:
            rk_ = rack_pair(pr[0], pr[1], None)
            if rk_ is not None:
                racks_now[pkey(pr)] = (J[rk_[0][0]]["name"], J[rk_[1][0]]["name"])
        for key_, names in prev_racks.items():
            if key_ not in racks_now:
                ran_off.append((tau,) + names)
        prev_racks = racks_now
        return pairs

    def _v(x):
        return "(%s)" % ", ".join("%.2f" % (0.0 if abs(c) < 5e-3 else c) for c in x)

    def near_misses(PO, ever):
        \"\"\"Pairs of the same module that NEVER meshed but sit close to where
        they would: say what is off and by how much, in the pose they were
        modelled in. A rack placed with its `at` on the pinion's centre used to
        report only "no gear pairs" and a collision.\"\"\"
        out = []
        meshed = {(k1, k2) for (k1, g1), (k2, g2) in cand
                  if (id(g1), id(g2)) in ever}
        meshed |= {(b_, a_) for a_, b_ in meshed}
        for A, B in cand:
            (ka, ga), (kb, gb) = A, B
            if (id(ga), id(gb)) in ever or (ka, kb) in meshed:
                continue                    # these two bodies mesh anyway
            why, m = [], ga["m"]
            tol = max(0.05, 0.02 * m)
            if ga.get("bevel"):
                pa_, pb_ = apex(ka, ga, PO), apex(kb, gb, PO)
                na, nbx = gstate(ka, ga, PO)[1], gstate(kb, gb, PO)[1]
                th = math.degrees(math.acos(max(-1.0, min(1.0, float(_np.dot(na, nbx))))))
                want = math.degrees(ga["cone"] + gb["cone"])
                Ra = rp_of(ga) / math.sin(ga["cone"])
                Rb = rp_of(gb) / math.sin(gb["cone"])
                gap = float(_np.linalg.norm(pa_ - pb_))
                if gap > Ra or abs(th - want) > 30:
                    continue                    # not meant to go together
                if gap > tol:
                    why.append("their apexes are %.2f mm apart: give both the same "
                               "`at` (%s is at %s, %s at %s)"
                               % (gap, nm(ka), _v(pa_), nm(kb), _v(pb_)))
                if abs(th - want) > 0.06:
                    why.append("their axes are %.1f° apart, the pair is cut for %.1f° "
                               "(shaft_angle)" % (th, want))
                if abs(Ra - Rb) > tol:
                    why.append("their cone distances differ (%.2f vs %.2f): make "
                               "them as one pair — teeth and mate_teeth swapped, "
                               "same module and shaft angle" % (Ra, Rb))
            elif rack_pair(A, B, PO) is not None:
                (kp, gp), (kr, gr) = rack_pair(A, B, PO)
                cp, n, _xp, o, ar, dr, nr = rack_geom((kp, gp), (kr, gr), PO)
                v = cp - o
                h, x, al = (float(_np.dot(v, nr)), float(_np.dot(v, dr)),
                            float(_np.dot(v, ar)))
                rp, pit = rp_of(gp), math.pi * gr.get("mt", gr["m"])
                lo = max(-gr["width"] / 2, al - gp["width"] / 2)
                hi = min(gr["width"] / 2, al + gp["width"] / 2)
                h_ok, x_ok, f_ok = abs(h - rp) <= tol, -rack_reach(gp, gr) <= x <= gr["length"] - pit + rack_reach(gp, gr), hi - lo > 1e-6
                # tell only what is a slip: in reach of the teeth, at most one
                # thing off by a lot (the rack whose `at` is on the pinion)
                if not (-rp <= h <= rp + 2 * m) or x < -rp - pit or x > gr["length"] + rp:
                    continue
                if not f_ok and (not h_ok or lo - hi > m):
                    continue
                if _np.linalg.norm(_np.cross(n, ar)) > 1e-3:
                    why.append("the pinion's axis is not along the rack's face width "
                               "(the rack's teeth run along %s, its faces along %s)"
                               % (_v(dr), _v(ar)))
                if not h_ok:
                    why.append("the pinion's centre is %.2f mm from the rack's pitch "
                               "line and must be %.2f: move the rack by %s (its `at` "
                               "is where it STARTS on the pitch line, %.2f mm from the "
                               "pinion's centre toward the rack)"
                               % (h, rp, _v((h - rp) * nr), rp))
                if not x_ok:
                    tgt = 0.0 if x < 0 else gr["length"] - pit     # the nearest end tooth
                    why.append("the pinion is off the end of the rack (%.2f mm along "
                               "it, the teeth run 0–%.2f): move the rack by %s to put "
                               "its %s tooth under the pinion"
                               % (x + pit / 2.0, gr["length"], _v((x - tgt) * dr),
                                  "first" if x < 0 else "last"))
                if not f_ok:
                    why.append("their faces miss each other by %.2f mm across the "
                               "face width" % (lo - hi))
            else:
                ca, na, _x = gstate(ka, ga, PO)
                cb, nbx, _x = gstate(kb, gb, PO)
                if _np.linalg.norm(_np.cross(na, nbx)) > 1e-3:
                    continue
                v = cb - ca
                al = float(_np.dot(v, na))
                perp = v - al * na
                d = float(_np.linalg.norm(perp))
                inner = ga.get("internal") or gb.get("internal")
                need = abs(rp_of(ga) - rp_of(gb)) if inner else rp_of(ga) + rp_of(gb)
                lo = max(-ga["width"] / 2, al - gb["width"] / 2)
                hi = min(ga["width"] / 2, al + gb["width"] / 2)
                d_ok, f_ok = abs(d - need) <= tol, hi - lo > 1e-6
                # a slip, not two gears that were never meant to meet: the
                # faces overlap and the tips touch (or nearly), or the centre
                # distance is right and the faces just miss
                reach = (abs(d - need) <= 3 * m) if inner else (d <= need + 2.5 * m)
                if not ((f_ok and reach) or (d_ok and lo - hi <= m)):
                    continue
                if not d_ok:
                    u = perp / d if d > 1e-9 else _np.zeros(3)
                    why.append("their centres are %.2f mm apart across the axes and "
                               "must be %.2f (%s): move %s by %s"
                               % (d, need, "inside: (ring − pinion) pitch radii" if inner
                                  else "the sum of the pitch radii", nm(kb),
                                  _v((need - d) * u)))
                if not f_ok:
                    why.append("their faces miss each other by %.2f mm along the axis"
                               % (lo - hi))
            if why:
                out.append("NOT IN MESH %s – %s: %s" % (nm(ka), nm(kb), "; ".join(why)))
        return out

    n_fr = int(min(2000, max(2, round(Ttot * 60.0))))
    times = [Ttot * i / n_fr for i in range(n_fr + 1)]
    tau_b = t * Ttot
    run = sorted(set(times) | {tau_b})
    rec, baked, pairs_b = {}, None, []
    ever = set()                          # every pair that meshed at some frame
    for q, tau in enumerate(run):
        pairs = step(tau, q == 0)
        ever |= {pkey(pr) for pr in pairs}
        snap = (list(TH), list(S))
        rec[tau] = snap
        if tau == tau_b:
            baked, pairs_b = snap, pairs
    POS = {tau: poses(*rec[tau]) for tau in times}
    PO_b = poses(*baked)

    # bake ----------------------------------------------------------------------
    bodies = []
    for k, j in enumerate(J):
        plan = {"kind": "keys", "t": float(t), "T": float(Ttot),
                "c0": [0.0, 0.0, 0.0], "times": times,
                "pos": [[float(v) for v in POS[tau][k][1]] for tau in times],
                "quat": [[float(v) for v in _mat_quat(POS[tau][k][0])] for tau in times]}
        R, tt = PO_b[k]
        ax_, an_ = _axis_angle(_mat_quat(R))
        # what an export takes away again (_export_pose): the EXACT baked pose,
        # as the very ops below, so the part comes back as modelled to the bit
        plan["export"] = "t" if str(_export or "model").lower() in ("t", "at t") else "model"
        plan["at"] = {"axis": [float(v) for v in ax_], "deg": float(math.degrees(an_)),
                      "t": [float(v) for v in tt]}
        ops = []
        if an_ > 1e-12:
            ops.append(("r", (0.0, 0.0, 0.0), tuple(ax_), math.degrees(an_)))
        if float(_np.abs(tt).max()) > 1e-12:
            ops.append(("t3", tuple(float(v) for v in tt)))
        for shp, own in zip(j["shapes"], j["owners"]):
            # Always a COPY: the input may be the memo cache's own object, and the
            # plan + owner set below must not land on it.
            if ops:
                res = _drop_apply(shp, _np.eye(3), _np.zeros(3), ops)
            elif _is_mesh(shp):
                res = shp.transformed(_np.eye(4))
            else:
                res = shp.moved(Location())
            try:
                res._noodle_anim = plan
                res._noodle_owner = own
            except Exception:
                pass
            bodies.append(res)

    # collision check -----------------------------------------------------------
    lines = []
    clash_mesh = None
    n_chk = int(_check or 0)
    hits, skipped, sample, rest = {}, [], [], {}
    gaps, peaks, first, gap_min, touch, hdep = {}, {}, None, {}, {}, {}
    clr = None
    WIN = 1.0                      # mm: an undeclared pair's "closest approach"
    RULE = {}                      # (a, b) sorted -> the Contact declared on it
    for r_ in RULES:
        a_, b_ = sorted((ix(r_["a"]), ix(r_["b"])))
        RULE[(a_, b_)] = r_
    for F in FOL:            # touching is the POINT of a follower: expected
        a_, b_ = sorted((F[0], F[2]))
        RULE.setdefault((a_, b_), {"mode": "expected", "gap": 0.0,
                                   "name": F[7] + " (follower)"})
    counted, cl_fail = {}, {}
    if n_chk > 0 and nb > 1:
        mf = _mf()
        MAN = [None] * nb
        for k, j in enumerate(J):
            try:
                MAN[k] = body_man(k, "the collision check")
            except Exception:
                skipped.append(j["name"])
        m = min(n_chk, n_fr)
        sample = sorted({times[round(i * n_fr / max(1, m))] for i in range(m + 1)})

        def M34(PO, k):
            return _np.hstack([PO[k][0], PO[k][1][:, None]])

        def vals_at(tau):
            # joint values BETWEEN baked frames, linearly: they are continuous,
            # and a frame step is small — enough to bisect a contact to 1e-6 s
            import bisect as _bs
            i = min(max(_bs.bisect_right(times, tau) - 1, 0), len(times) - 2)
            u = (tau - times[i]) / max(times[i + 1] - times[i], 1e-15)
            (t0_, s0_), (t1_, s1_) = rec[times[i]], rec[times[i + 1]]
            return ([x0 + (x1 - x0) * u for x0, x1 in zip(t0_, t1_)],
                    [x0 + (x1 - x0) * u for x0, x1 in zip(s0_, s1_)])

        def pair_at(a, b, tau):
            PO = poses(*vals_at(tau))
            return MAN[a].transform(M34(PO, a)), MAN[b].transform(M34(PO, b))

        def touching(a, b, tau):
            ma, mb = pair_at(a, b, tau)
            return (ma ^ mb).volume() > 1e-6

        def gap_at(a, b, tau, win):
            ma, mb = pair_at(a, b, tau)
            return float(ma.min_gap(mb, win))
        pairs_chk = []
        for a in range(nb):
            for b in range(a + 1, nb):
                if MAN[a] is None or MAN[b] is None:
                    continue
                rule = RULE.get((a, b))
                if rule is not None and rule["mode"] == "ignore":
                    continue
                if rule is not None and rule["mode"] == "clearance":
                    pairs_chk.append((a, b))      # a requirement: even if static
                    continue
                if J[a]["kind"] == "fixed" and J[b]["kind"] == "fixed":
                    continue
                # relative pose constant over the whole run -> designed contact
                rel0, moving = None, False
                for tau in sample:
                    (Ra, pa), (Rb, pb) = POS[tau][a], POS[tau][b]
                    rel = _np.hstack([Ra.T @ Rb, (Ra.T @ (pb - pa))[:, None]])
                    if rel0 is None:
                        rel0 = rel
                    elif _np.abs(rel - rel0).max() > 1e-7:
                        moving = True
                        break
                if moving:
                    pairs_chk.append((a, b))
        # The REST pose (every angle 0 — the assembly as modelled) is the
        # baseline: what already overlaps there is a designed contact (a horn on
        # its spline, a hub in its bearing) or a CAD clash to fix, but it is not
        # something the MOTION does. Measured on creepyfinger: 138 mm³ of horn in
        # the servo envelope at every angle, which drowned the report. A pair
        # with a declared Contact rule does not need the guess.
        # The baseline is the FIRST FRAME, not "every angle 0": frame 0 is the
        # assembly as it starts, gears already turned into phase. At all-zero
        # angles the gearbox's wheels interpenetrate by 149 mm³ (they are
        # modelled tooth-on-tooth), which filed the real clash of the 2nd-gear
        # engagement (14.6 mm³) under "already overlapping" — hidden.
        PO0 = POS[times[0]]
        rest = {}
        for a, b in pairs_chk:
            if (a, b) in RULE:
                continue
            x = MAN[a].transform(M34(PO0, a)) ^ MAN[b].transform(M34(PO0, b))
            rest[(a, b)] = 0.0 if x.is_empty() else float(x.volume())
        for tau in sample:
            PO = POS[tau]
            for a, b in pairs_chk:
                rule = RULE.get((a, b))
                win = max(WIN, 3.0 * rule["gap"]) if rule and rule["mode"] == "clearance" else WIN
                ma = MAN[a].transform(M34(PO, a))
                mb = MAN[b].transform(M34(PO, b))
                ba, bb = ma.bounding_box(), mb.bounding_box()
                sep = max(max(ba[i] - bb[i + 3], bb[i] - ba[i + 3]) for i in range(3))
                if sep > win:
                    continue                       # farther apart than we care
                v, x_ = 0.0, None
                if sep <= 0.0:
                    x_ = ma ^ mb
                    v = x_.volume()
                if v > 1e-3:
                    hits.setdefault((a, b), []).append((tau, v))
                    ar_ = x_.surface_area()
                    hdep[(a, b, tau)] = (2.0 * v / ar_) if ar_ > 1e-12 else 0.0
                    continue
                g = float(ma.min_gap(mb, win))
                if rule is not None and rule["mode"] == "expected":
                    # touching without overlapping IS contact — a Follower
                    # stops on the clear side of it by design
                    if g <= PREC:
                        touch.setdefault((a, b), []).append((tau, g))
                    continue
                if g < win - 1e-9:
                    gaps.setdefault((a, b), []).append((tau, g))
        # what counts: undeclared pairs that collide only because of the motion,
        # and every overlap of a declared clearance; expected contacts never
        for ab, hs in hits.items():
            rule = RULE.get(ab)
            if rule is None and rest.get(ab, 0.0) <= 1e-3:
                counted[ab] = hs
            elif rule is not None and rule["mode"] == "clearance":
                counted[ab] = hs
        for ab, rule in RULE.items():
            if rule["mode"] != "clearance" or ab not in pairs_chk:
                continue
            under = [h for h in gaps.get(ab, []) if h[1] < rule["gap"] - 1e-9]
            if under or ab in hits:
                cl_fail[ab] = under
        # the minimum of each gap curve, refined between its neighbouring
        # samples (golden section on interpolated poses) and kept in the curve
        gap_min = {}
        for ab, gs in gaps.items():
            rule = RULE.get(ab)
            win = max(WIN, 3.0 * rule["gap"]) if rule and rule["mode"] == "clearance" else WIN
            tau_m, g_m = min(gs, key=lambda h: h[1])
            k_ = sample.index(tau_m)
            lo_, hi_ = sample[max(k_ - 1, 0)], sample[min(k_ + 1, len(sample) - 1)]
            gr = 0.5 * (5 ** 0.5 - 1)
            c_ = hi_ - gr * (hi_ - lo_)
            d_ = lo_ + gr * (hi_ - lo_)
            fc, fd = gap_at(ab[0], ab[1], c_, win), gap_at(ab[0], ab[1], d_, win)
            for _ in range(30):
                if fc < fd:
                    hi_, d_, fd = d_, c_, fc
                    c_ = hi_ - gr * (hi_ - lo_)
                    fc = gap_at(ab[0], ab[1], c_, win)
                else:
                    lo_, c_, fc = c_, d_, fd
                    d_ = lo_ + gr * (hi_ - lo_)
                    fd = gap_at(ab[0], ab[1], d_, win)
            tb, gb = (c_, fc) if fc < fd else (d_, fd)
            gap_min[ab] = (tb, gb) if gb < g_m else (tau_m, g_m)
        for ab, rule in RULE.items():       # a refined minimum can fail a rule
            if (rule["mode"] == "clearance" and ab in gap_min
                    and gap_min[ab][1] < rule["gap"] - 1e-9 and ab not in cl_fail):
                cl_fail[ab] = [gap_min[ab]]
        # the worst frame of every colliding pair: how deep, and WHERE
        for ab, hs in hits.items():
            a, b = ab
            pk = max(hs, key=lambda h: h[1])
            PO = POS[pk[0]]
            x = MAN[a].transform(M34(PO, a)) ^ MAN[b].transform(M34(PO, b))
            if x.is_empty():
                continue
            vol, area, cen = _man_stats(x)
            peaks[ab] = {"t": pk[0] / Ttot, "seconds": pk[0], "volume": vol,
                         "depth": (2.0 * vol / area) if area > 1e-12 else 0.0,
                         "point": [float(c_) for c_ in cen]}
        if counted:
            ab0 = min(counted, key=lambda ab: (counted[ab][0][0], ab))
            tau0, v0 = counted[ab0][0]
            PO = POS[tau0]
            x = MAN[ab0[0]].transform(M34(PO, ab0[0])) ^ MAN[ab0[1]].transform(M34(PO, ab0[1]))
            vol, area, cen = _man_stats(x)
            th0, s0 = rec[tau0]
            # where it REALLY begins: bisect between the last clear sampled frame
            # and the first colliding one (a frame step is 2° at 60 fps of a
            # 120°/s turn — too coarse for "how far can it open")
            k0 = sample.index(tau0)
            tc = tau0
            if k0 > 0:
                lo_, hi_ = sample[k0 - 1], tau0
                for _ in range(40):
                    mid_ = 0.5 * (lo_ + hi_)
                    if touching(ab0[0], ab0[1], mid_):
                        hi_ = mid_
                    else:
                        lo_ = mid_
                tc = hi_
            thc, sc = vals_at(tc)
            first = {"pair": [J[ab0[0]]["name"], J[ab0[1]]["name"]], "t": tau0 / Ttot,
                     "contact_t": tc / Ttot, "contact_seconds": tc,
                     "contact_joints": {J[k]["name"]: {"turn": math.degrees(thc[k]),
                                                      "slide": sc[k]}
                                        for k in range(nb) if J[k]["kind"] != "fixed"},
                     "seconds": tau0, "volume": vol,
                     "depth": (2.0 * vol / area) if area > 1e-12 else 0.0,
                     "point": [float(c_) for c_ in cen],
                     "joints": {J[k]["name"]: {"turn": math.degrees(th0[k]), "slide": s0[k]}
                                for k in range(nb) if J[k]["kind"] != "fixed"}}
        acc = []
        for a, b in pairs_chk:
            if RULE.get((a, b), {}).get("mode") == "expected":
                continue
            x = MAN[a].transform(M34(PO_b, a)) ^ MAN[b].transform(M34(PO_b, b))
            if not x.is_empty() and x.volume() > 1e-3:
                acc.append(x)
        if acc:
            clash_mesh = _from_manifold(acc[0] if len(acc) == 1 else
                                        mf.Manifold.batch_boolean(acc, mf.OpType.Add))

    # the clearance chart (/view draws it under the timeline): per pair, one value
    # per checked frame — the gap in mm, MINUS the depth while they overlap, 0
    # for an expected contact touching, None when farther apart than the window
    if n_chk > 0 and sample:
        ser = []
        for a, b in pairs_chk:
            rule = RULE.get((a, b))
            mode = rule["mode"] if rule else "none"
            if mode == "ignore":
                continue
            hs, gd, tc = (dict(hits.get((a, b), [])), dict(gaps.get((a, b), [])),
                          dict(touch.get((a, b), [])))
            if not (hs or gd or tc or rule):
                continue
            d_ = []
            for tau in sample:
                if tau in hs:
                    d_.append(round(-hdep.get((a, b, tau), 0.0), 4))
                elif tau in gd:
                    d_.append(round(gd[tau], 4))
                elif tau in tc:
                    d_.append(0.0)
                else:
                    d_.append(None)
            gm = gap_min.get((a, b))
            pk = peaks.get((a, b))
            ser.append({"a": J[a]["name"], "b": J[b]["name"], "mode": mode,
                        "gap": float(rule["gap"]) if rule else 0.0,
                        "win": (max(WIN, 3.0 * rule["gap"])
                                if rule and mode == "clearance" else WIN),
                        "counted": (a, b) in counted, "fail": (a, b) in cl_fail,
                        "rest": rest.get((a, b), 0.0) > 1e-3,
                        "min": [gm[0] / Ttot, gm[1]] if gm else None,
                        "peak": ([pk["t"], -pk["depth"], pk["volume"]] if pk else None),
                        "d": d_})
        clr = {"times": [tau / Ttot for tau in sample], "pairs": ser,
               "first": ({"pair": first["pair"], "t": first["contact_t"]}
                         if first else None),
               "precision": PREC}
        if bodies:
            pl0 = getattr(bodies[0], "_noodle_anim", None)
            if isinstance(pl0, dict):
                pl0["clearance"] = clr

    # report --------------------------------------------------------------------
    def nm(k):
        return J[k]["name"]
    lines.append("Mechanism — %d bodies, %d pins, %.2f s%s, %d keyframes, t=%.3f (%.2f s)"
                 % (nb, len(PINS), T,
                    (" + %.2f s hold" % float(_hold)) if float(_hold) > 0 else "",
                    len(times), t, tau_b))
    drv = []
    for k in range(nb):
        if J[k]["kind"] == "fixed":
            drv.append("%s fixed" % nm(k))
        elif turn_f[k] is not None:
            drv.append("%s turns" % nm(k))
        if slide_f[k] is not None:
            drv.append("%s slides" % nm(k))
    lines.append("drivers: " + (", ".join(drv) if drv else "none — nothing will move"))
    for li in LAW_ORDER:
        lines.append("coupling: " + LAWS[li][5])
    for F in FOL:
        k, which, a, toward, lo, hi, tol, fnm = F
        tset = set(times)
        hs = [h for h in fol_state.get((k, which), []) if h[0] in tset]
        unit = "°" if which == "turn" else " mm"
        vs = [h[1] for h in hs] or [0.0]
        nc = sum(1 for h in hs if h[2] == "contact")
        nf = sum(1 for h in hs if h[2] == "free")
        jam = [h for h in hs if h[2] == "jammed"]
        lines.append("follower %s.%s pushed toward %s against %s: %.3f–%.3f%s "
                     "(in contact %d frames, free at its stop %d)"
                     % (J[k]["name"], which, toward, J[a]["name"], min(vs), max(vs),
                        unit, nc, nf))
        if jam:
            lines.append("JAMMED %s.%s t %.3f–%.3f, %d frames — it overlaps %s even "
                         "at the far end of its range (%g:%g): widen the range or "
                         "the geometry is wrong" % (J[k]["name"], which,
                                                    jam[0][0] / Ttot, jam[-1][0] / Ttot,
                                                    len(jam), J[a]["name"], lo, hi))

    def _span(hs):
        return "t %.3f–%.3f" % (hs[0][0] / Ttot, hs[-1][0] / Ttot)
    for (k, which), hs in sorted(lim_hold.items()):
        unit = "°" if which == "turn" else " mm"
        far = max(hs, key=lambda h: abs(h[1]))
        lines.append("LIMIT %s %s held at its stop %s, %d frames (asked up to %.2f%s)"
                     % (nm(k), which, _span(hs), len(hs), far[1], unit))
    for (k, which), hs in sorted(lim_past.items()):
        unit = "°" if which == "turn" else " mm"
        far = max(hs, key=lambda h: abs(h[1]))
        lines.append("PAST LIMIT %s %s %s, %d frames, reaches %.2f%s — it is driven "
                     "through gears/follows/pins, and a kinematic limit is not a force: "
                     "limit the driver instead" % (nm(k), which, _span(hs), len(hs),
                                                   far[1], unit))
    if pairs_b:
        lines.append("in mesh at t:")
        PO = PO_b
        for (ka, ga), (kb, gb), fr in pairs_b:
            na = gstate(ka, ga, PO)[1]
            sa = 1.0 if _np.dot((PO[PAR[ka]][0] if PAR[ka] >= 0 else _np.eye(3)) @ N[ka], na) > 0 else -1.0
            sb = 1.0 if _np.dot((PO[PAR[kb]][0] if PAR[kb] >= 0 else _np.eye(3)) @ N[kb], na) > 0 else -1.0
            tail = "" if fr >= 1.0 else "  (entering, %d%%)" % round(100 * fr)
            if ga.get("rack") or gb.get("rack"):
                gp_, gr_ = (gb, ga) if ga.get("rack") else (ga, gb)
                lines.append("  %s (%dt) – %s (rack)  %.3f mm per turn%s"
                             % (nm(ka if gp_ is ga else kb), gp_["z"],
                                nm(kb if gp_ is ga else ka), 2 * math.pi * rp_of(gp_), tail))
                continue
            if ga.get("bevel"):
                lines.append("  %s (%dt) – %s (%dt) bevel, shafts at %.1f°  ratio %.4f%s"
                             % (nm(ka), ga["z"], nm(kb), gb["z"],
                                math.degrees(ga["cone"] + gb["cone"]), ga["z"] / gb["z"], tail))
                continue
            sgn = 1.0 if (ga.get("internal") or gb.get("internal")) else -1.0
            lines.append("  %s (%dt%s) – %s (%dt%s)  ratio %+.4f%s"
                         % (nm(ka), ga["z"], " ring" if ga.get("internal") else "",
                            nm(kb), gb["z"], " ring" if gb.get("internal") else "",
                            sgn * ga["z"] / gb["z"] * sa * sb, tail))
    elif cand:
        lines.append("in mesh at t: no gear pairs")
    for msg in near_misses(POS[times[0]], ever):
        lines.append(msg)
    lines.append("angles at t: " + ", ".join(
        "%s %.1f°" % (nm(k), math.degrees(baked[0][k])) for k in range(nb)))
    slid = [k for k in range(nb) if slide_f[k] is not None
            or (k, "slide") in tgt_of or abs(baked[1][k]) > 1e-9]
    if slid:
        lines.append("slides at t: " + ", ".join(
            "%s %.2f mm" % (nm(k), baked[1][k]) for k in slid))
    for tau, a, b, d in events:
        lines.append("engage t=%.3f (%.2f s): %s → %s, phase error %.2f° (%s)"
                     % (tau / Ttot, tau, a, b, d, _engage))
    for tau, a, b in ran_off:
        lines.append("OUT OF MESH t=%.3f (%.2f s): %s left %s — past the end of "
                     "its teeth, or moved away; from here the rack stays put and "
                     "the pinion turns alone"
                     % (tau / Ttot, tau, a, b))
    for (a, b), tau in conflicts.items():
        lines.append("CONFLICT from t=%.3f: %s and %s are both driven and disagree — "
                     "a locked loop, or two drivers on one train" % (tau / Ttot, a, b))
    if misses:
        worst = max(misses, key=lambda m_: m_[1])
        lines.append("LOOP OPEN at %d frames (t %.3f–%.3f), worst gap %.3f mm at t=%.3f — "
                     "the pins cannot all close there: a dead point, a link too short, "
                     "or a driver past the linkage's range"
                     % (len(misses), misses[0][0] / Ttot, misses[-1][0] / Ttot,
                        worst[1], worst[0] / Ttot))
    if n_chk > 0:
        moving_hits = counted
        at_rest = {ab: v for ab, v in rest.items() if v > 1e-3}

        def pt(p):
            return "(%.2f, %.2f, %.2f)" % tuple(p)

        def where(ab):
            pk = peaks.get(ab)
            if not pk:
                return ""
            return ", ~%.3f mm deep at %s" % (pk["depth"], pt(pk["point"]))
        if first:
            js = ", ".join("%s %s" % (n_, ("%.1f°" % v_["turn"]) +
                                      ("" if abs(v_["slide"]) < 1e-9 else " / %.2f mm" % v_["slide"]))
                           for n_, v_ in first["joints"].items())
            jc = ", ".join("%s %s" % (n_, ("%.2f°" % v_["turn"]) +
                                      ("" if abs(v_["slide"]) < 1e-9 else " / %.3f mm" % v_["slide"]))
                           for n_, v_ in first["contact_joints"].items())
            lines.append("FIRST contact at t=%.4f (%.3f s): %s × %s — %s"
                         % (first["contact_t"], first["contact_seconds"], first["pair"][0],
                            first["pair"][1], jc))
            lines.append("  first checked frame inside: t=%.3f, %.3f mm³, ~%.3f mm deep "
                         "at %s — %s" % (first["t"], first["volume"], first["depth"],
                                         pt(first["point"]), js))
        if moving_hits:
            lines.append("collisions while moving (%d frames checked):" % len(sample))
            for (a, b), hs in sorted(moving_hits.items()):
                pk = max(hs, key=lambda h: h[1])
                lines.append("  %s × %s  t %.3f–%.3f, %d frames, peak %.2f mm³ at t=%.3f%s"
                             % (nm(a), nm(b), hs[0][0] / Ttot, hs[-1][0] / Ttot,
                                len(hs), pk[1], pk[0] / Ttot, where((a, b))))
        elif nb > 1:
            lines.append("collisions while moving: none in %d frames" % len(sample))
        for ab, rule in sorted(RULE.items()):
            a, b = ab
            if rule["mode"] == "ignore":
                lines.append("ignored: %s × %s (%s)" % (nm(a), nm(b), rule["name"]))
            elif rule["mode"] == "expected":
                hs = hits.get(ab, [])
                ts = touch.get(ab, [])
                if hs or ts:
                    lines.append("expected contact %s × %s: touching %d of %d frames%s"
                                 % (nm(a), nm(b), len(hs) + len(ts), len(sample),
                                    (", overlap up to %.2f mm³%s" % (max(h[1] for h in hs),
                                                                    where(ab))) if hs
                                    else " (surface to surface, within %.3f mm)" % PREC))
                else:
                    lines.append("expected contact %s × %s: NEVER touches — check the "
                                 "declaration or the geometry" % (nm(a), nm(b)))
            else:
                g_min = gap_min.get(ab)
                if ab in hits:
                    hs = hits[ab]
                    lines.append("CLEARANCE %s × %s ≥ %.2f mm: FAIL — they OVERLAP %d frames "
                                 "(t %.3f–%.3f), peak %.2f mm³%s"
                                 % (nm(a), nm(b), rule["gap"], len(hs), hs[0][0] / Ttot,
                                    hs[-1][0] / Ttot, max(h[1] for h in hs), where(ab)))
                elif ab in cl_fail:
                    un = cl_fail[ab]
                    lines.append("CLEARANCE %s × %s ≥ %.2f mm: FAIL — min %.3f mm at t=%.3f, "
                                 "under it %d of %d frames (t %.3f–%.3f)"
                                 % (nm(a), nm(b), rule["gap"], g_min[1], g_min[0] / Ttot,
                                    len(un), len(sample), un[0][0] / Ttot, un[-1][0] / Ttot))
                elif g_min:
                    lines.append("clearance %s × %s ≥ %.2f mm: ok, min %.3f mm at t=%.3f"
                                 % (nm(a), nm(b), rule["gap"], g_min[1], g_min[0] / Ttot))
                else:
                    lines.append("clearance %s × %s ≥ %.2f mm: ok, never closer than %.2f mm"
                                 % (nm(a), nm(b), rule["gap"], max(WIN, 3.0 * rule["gap"])))
        close = [(ab, gap_min[ab]) for ab in gaps
                 if ab not in RULE and ab not in hits and ab in gap_min]
        if close:
            lines.append("closest approach (within %.1f mm, not touching):" % WIN)
            for (a, b), (tau, g) in sorted(close, key=lambda c_: c_[1][1]):
                lines.append("  %s × %s  %.3f mm at t=%.3f" % (nm(a), nm(b), g, tau / Ttot))
        if at_rest:
            lines.append("already overlapping at the START (t=0: designed contact, or a "
                         "CAD clash to fix — not caused by the motion; declare it with a "
                         "Contact):")
            for (a, b), v in sorted(at_rest.items()):
                hs = hits.get((a, b), [])
                vs = [h[1] for h in hs] or [0.0]
                pk = max(hs, key=lambda h: h[1]) if hs else (0.0, 0.0)
                lines.append("  %s × %s  %.2f mm³ at rest; while moving %.2f–%.2f mm³"
                             "%s" % (nm(a), nm(b), v, min(vs) if len(hs) == len(sample)
                                     else 0.0, max(vs),
                                     (", most at t=%.3f" % (pk[0] / Ttot)) if hs else ""))
        if skipped:
            lines.append("not checked (not a closed volume): " + ", ".join(skipped))
    lines.append("solved in %.2f s" % (_time.perf_counter() - t_start))
    # The kinematic table itself (seconds, degrees, mm per body): what an agent
    # or a test reads instead of decoding quaternions out of the keys plans.
    trace = {"names": [j["name"] for j in J], "times": times,
             "couplings": [LAWS[li][5] for li in LAW_ORDER],
             "followers": {"%s|%s" % (J[F[0]]["name"], F[1]): fol_state.get((F[0], F[1]), [])
                           for F in FOL},
             "limit_hold": {"%s|%s" % (nm(k), w): hs for (k, w), hs in lim_hold.items()},
             "limit_past": {"%s|%s" % (nm(k), w): hs for (k, w), hs in lim_past.items()},
             "turn": [[math.degrees(rec[tau][0][k]) for tau in times] for k in range(nb)],
             "slide": [[rec[tau][1][k] for tau in times] for k in range(nb)],
             "events": events, "conflicts": sorted(conflicts), "open": misses,
             "collisions": {"%s|%s" % (nm(a), nm(b)): hs for (a, b), hs in hits.items()},
             "first": first,
             "gaps": {"%s|%s" % (nm(a), nm(b)): gs for (a, b), gs in gaps.items()},
             "gap_min": {"%s|%s" % (nm(a), nm(b)): g for (a, b), g in gap_min.items()},
             "peaks": {"%s|%s" % (nm(a), nm(b)): pk for (a, b), pk in peaks.items()},
             "counted": sorted("%s|%s" % (nm(a), nm(b)) for (a, b) in counted),
             "clearance_fail": sorted("%s|%s" % (nm(a), nm(b)) for (a, b) in cl_fail),
             "contacts": [{"pair": [nm(a), nm(b)], "mode": r["mode"], "gap": r["gap"]}
                          for (a, b), r in sorted(RULE.items())],
             "clearance": clr,
             "rest_overlap": {"%s|%s" % (nm(a), nm(b)): v
                              for (a, b), v in rest.items()
                              if v > 1e-3}}
    return {"bodies": bodies, "report": "\\n".join(lines), "clash": clash_mesh,
            "trace": trace}


def _aero_dirs():
    \"\"\"42 directions, evenly spread: an icosahedron's 12 vertices plus its 30
    edge midpoints, all pushed out to the unit sphere — the vertex set of a
    once-subdivided icosphere, built here from the golden ratio rather than
    fetched from trimesh so this stays pure numpy. ~36 degrees apart, which is
    enough to follow a silhouette as a part tumbles, and few enough that the
    whole table costs a few milliseconds per body.\"\"\"
    import numpy as _np
    p = (1.0 + 5.0 ** 0.5) / 2.0
    v = _np.array([[0, s1, s2 * p] for s1 in (-1, 1) for s2 in (-1, 1)]
                  + [[s1, s2 * p, 0] for s1 in (-1, 1) for s2 in (-1, 1)]
                  + [[s2 * p, 0, s1] for s1 in (-1, 1) for s2 in (-1, 1)], dtype=float)
    v /= _np.linalg.norm(v, axis=1)[:, None]
    # An icosahedron's edges are exactly the vertex pairs at the minimum
    # separation, so they need no connectivity table.
    d2 = ((v[:, None, :] - v[None, :, :]) ** 2).sum(-1)
    lo = d2[d2 > 1e-12].min()
    mids = [0.5 * (v[i] + v[j]) for i in range(12) for j in range(i + 1, 12)
            if d2[i, j] < lo * 1.1]
    m = _np.asarray(mids, dtype=float)
    m /= _np.linalg.norm(m, axis=1)[:, None]
    return _np.vstack([v, m])


def _body_aero(_hull_local):
    \"\"\"Per-body drag table: for each of the 42 directions, WHAT the flow pushes
    on, WHICH WAY it pushes, and WHERE it pushes.

    Two things had to be right here, and the obvious model only gets the first.

    The area first. It changes while a part tumbles, and taking it constant is
    not a small error: measured on the hulls themselves, the ratio between the
    largest and smallest silhouette is 1.00 for a sphere but 20.0 for a plate and
    20.7 for a rod. A constant area makes a sheet of plastic fly like a marble.

    But a silhouette CANNOT make anything turn. Its centroid is the projected
    centre of mass for any centrally symmetric body — measured, exactly zero
    offset for a sphere, a plate and a rod alike — so a table built from
    outlines produces no torque at all and the plate never flips. The outline
    does not know how the surfaces are tilted, and that is the whole of it.

    So the table is integrated over the hull's FACES instead (Newtonian panel
    drag: each windward face catches a pressure proportional to how squarely it
    faces the flow, and is pushed along its own NORMAL). That single change buys
    all three columns at once:
      - `areas`  sum of the windward projections, which for a convex body is
                 exactly the silhouette area — so nothing is lost;
      - `fvecs`  the force DIRECTION, which is no longer parallel to the wind.
                 An inclined surface gets shoved sideways, and that is what makes
                 a card fly and a leaf skid rather than sliding downwind;
      - `cops`   the area-weighted centroid of the windward faces, off the centre
                 of mass exactly when the body is not symmetric about the flow.
    Normalised so a flat plate square to the flow gives |fvec| = its area; a
    sphere comes out near half that, which is the textbook ratio between the two.

    Honest about what it is: a pressure model with no wake and no viscosity, so
    it will not shed vortices and a perfectly symmetric plate held square to the
    flow sits in (unstable) equilibrium instead of fluttering. It gets the
    tumbling, the weathervaning and the sideways push, which is what a falling
    part in a gust actually does.

    `_hull_local` is centred on the centre of mass, so the offsets are relative
    to it. Cost: ~8 ms per body, once.\"\"\"
    import numpy as _np
    from scipy.spatial import ConvexHull as _CH
    V = _np.asarray(_hull_local, dtype=float)
    dirs = _aero_dirs()
    areas = _np.zeros(len(dirs))
    fvecs = _np.zeros((len(dirs), 3))
    cops = _np.zeros((len(dirs), 3))
    try:
        h = _CH(V)
        tri = V[h.simplices]                       # (F, 3, 3)
        n = _np.asarray(h.equations)[:, :3]        # outward unit normals
        cr = _np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
        fa = 0.5 * _np.linalg.norm(cr, axis=1)     # face areas
        fc = tri.mean(axis=1)                      # face centroids
    except Exception:                              # degenerate hull: fall back flat
        ext = _np.prod(V.max(0) - V.min(0)) ** (2.0 / 3.0) if len(V) else 1.0
        areas[:] = float(ext)
        fvecs[:] = dirs * float(ext)
        return dirs, areas, fvecs, cops
    for i, d in enumerate(dirs):
        w = _np.clip(-(n @ d), 0.0, None) * fa     # windward projected area
        tot = float(w.sum())
        areas[i] = tot
        if tot <= 1e-12:
            continue
        fvecs[i] = -(w[:, None] * n).sum(axis=0)   # each face pushed along its normal
        cops[i] = (w[:, None] * fc).sum(axis=0) / tot
    return dirs, areas, fvecs, cops


def _aero_at(_table, _dhat):
    \"\"\"(force vector, centre-of-pressure offset) for a flow arriving along _dhat,
    in body coordinates. The force already carries the area, so the caller only
    multiplies by the dynamic pressure.

    Smooth cosine weighting over the facing hemisphere — no search, 42 dot
    products, and continuous as the body turns. A nearest-neighbour lookup would
    make the drag jump every time the silhouette changed bucket, which reads as
    the part twitching for no reason.\"\"\"
    import numpy as _np
    dirs, areas, fvecs, cops = _table
    w = dirs @ _np.asarray(_dhat, dtype=float)
    w = _np.clip(w, 0.0, None) ** 8
    s = float(w.sum())
    if s <= 1e-12:
        return _np.asarray(_dhat, dtype=float) * float(areas.mean()), _np.zeros(3)
    w = w / s
    return w @ fvecs, w @ cops


def _dyn_sim(_hulls, _coms, _e, _t_max=8.0, _statics=(), _grip=1.0,
             _pose=None, _drive_until=0.0, _wind=None, _medium=None, _cd=1.0,
             _level=0.0):
    \"\"\"The rigid-body simulation behind collide: pybullet, DIRECT mode, fixed
    timestep (deterministic for a given scene on a given build), every part a
    CONVEX HULL of its mesh. All parts fall TOGETHER — they hit each other in
    the air, push each other over, tumble, stack — and the run is recorded as
    60Hz keyframes per body until everything sleeps.

    _statics are the immovable colliders (the `container` socket): mass 0, and
    — the whole point — NOT hulled. A static body may be a concave triangle
    soup (GEOM_FORCE_CONCAVE_TRIMESH), so a bowl keeps its cavity and actually
    cradles what falls in instead of being a dome that sheds it. Bullet only
    allows that for static bodies, which is exactly the trade this socket makes:
    the thing that holds is exact, the things that fall are hulls.

    `_pose(tau) -> (position, quaternion)` MOVES that rig (the ContainerMotion
    node): tilt, shake, spin. Two things are load-bearing and both were measured.
    resetBasePositionAndOrientation alone does NOT carry the contents — it
    teleports the body, so the contact exists with zero relative velocity, the
    friction solver has nothing to transmit and the tray slides out from under
    the part (a box on a tray translated 50mm rode along 1.2% of the way, i.e.
    not at all). Pairing it with resetBaseVelocity every step is what makes the
    contact real: 99.3% carried. And the obvious alternative — a real mass with a
    JOINT_FIXED constraint driven by changeConstraint — carries just as well
    (99.9%) and is still WRONG here, because mass > 0 forbids
    GEOM_FORCE_CONCAVE_TRIMESH: it would hull the bowl and throw away the cavity,
    which is the only reason the container socket exists.

    Units are millimetres DIRECTLY (no down-scaling): pybullet's collision
    margin is a fixed absolute value, so working in mm makes it a sub-micron
    gap instead of the ~1mm it becomes when a 20mm cube is shrunk to 0.02m.
    Tunnelling risk is scale-invariant (speed x dt / thickness), so nothing is
    lost — and continuous collision (a swept sphere per body) covers the fast,
    thin cases anyway. Mass is the hull VOLUME (so ratios are physical: a heavy
    part settles a light one, not the reverse). Returns (times, [pos per body],
    [quat per body]).

    `_medium` (Drop's medium param) puts the scene INSIDE a fluid and `_wind` —
    `u(pos, tau)` from `_wind_driver` — makes that fluid move. Three forces come
    with them, all of which vanish exactly in a vacuum so an existing scene is
    untouched: buoyancy, quadratic pressure drag from `_body_aero`'s panel table,
    and Stokes drag, which is what makes honey honey. See `_medium_units` for why
    everything is expressed relative to the PART's density rather than in SI —
    the solver's mass unit is one cubic millimetre of part, and buoyancy is the
    one force that notices.\"\"\"
    import numpy as _np
    import pybullet as _pb
    from scipy.spatial import ConvexHull as _CH
    cl = _pb.connect(_pb.DIRECT)
    try:
        # restitutionVelocityThreshold in mm/s: BELOW it a contact is inelastic.
        # Bullet's default is 0.2 m/s = 200mm/s; the 1mm/s I first used makes
        # every real contact elastic, so the pile jitters forever instead of
        # settling. With this + rolling/spinning friction + angular damping a
        # three-box scene sleeps in ~0.6s where before it ran the full 8s.
        _pb.setPhysicsEngineParameter(fixedTimeStep=1.0 / 240.0,
                                      numSolverIterations=80,
                                      restitutionVelocityThreshold=100.0,
                                      deterministicOverlappingPairs=1,
                                      physicsClientId=cl)
        _pb.setGravity(0.0, 0.0, -9810.0, physicsClientId=cl)
        plane = _pb.createCollisionShape(_pb.GEOM_PLANE, physicsClientId=cl)
        pbody = _pb.createMultiBody(0.0, plane, physicsClientId=cl)
        _pb.changeDynamics(pbody, -1, restitution=1.0, lateralFriction=0.8 * _grip,
                           physicsClientId=cl)
        sids = []
        for (sv, sf, _src, _own) in _statics:
            scs = _pb.createCollisionShape(
                _pb.GEOM_MESH, vertices=_np.asarray(sv, dtype=float).tolist(),
                indices=[int(i) for i in _np.asarray(sf).reshape(-1)],
                flags=_pb.GEOM_FORCE_CONCAVE_TRIMESH, physicsClientId=cl)
            sid = _pb.createMultiBody(0.0, scs, basePosition=[0.0, 0.0, 0.0],
                                      physicsClientId=cl)
            # A little grippier and deader than the bed: a part that lands in a
            # bowl should stop there, not skate around the cavity for 8 seconds.
            # Scaled by grip, and that scaling is load-bearing: at 0.9 a sloped
            # static face GRABS a ball and throws it sideways instead of letting
            # it slide off. Measured on the Galton board — 0.9 gives two lumps
            # against the walls, 0.3 gives the bell.
            _pb.changeDynamics(sid, -1, restitution=0.2, lateralFriction=0.9 * _grip,
                               rollingFriction=0.05 * _grip, spinningFriction=0.05 * _grip,
                               physicsClientId=cl)
            sids.append(sid)
        if _pose is not None and sids:
            p0, q0 = _pose(0.0)
            for sid in sids:
                _pb.resetBasePositionAndOrientation(
                    sid, [float(x) for x in p0], [float(x) for x in q0],
                    physicsClientId=cl)
        rho_rel, mu_sim, liquid = (_medium if _medium is not None
                                   else (0.0, 0.0, False))
        fluid = rho_rel > 0.0 or _wind is not None
        ids, aero = [], []
        for hv, c0 in zip(_hulls, _coms):
            local = _np.asarray(hv, dtype=float) - c0
            cs = _pb.createCollisionShape(_pb.GEOM_MESH, vertices=local.tolist(),
                                          physicsClientId=cl)
            try:
                vol = float(_CH(local).volume)
            except Exception:
                vol = float(_np.prod(local.max(0) - local.min(0)))
            r = float(_np.linalg.norm(local, axis=1).min())    # inscribed-ish radius
            # useMaximalCoordinates makes this a btRigidBody instead of a
            # btMultiBody, and that is NOT a detail: btMultiBody carries a
            # hard-wired m_maxCoordinateVelocity of 100 units/s, which in
            # millimetres is 100 mm/s. Everything fell at a tenth of a metre per
            # second — measured, a body released in vacuum held exactly -100.0
            # mm/s for the whole drop instead of accelerating, so gravity was
            # effectively switched off and every fall was a constant-speed
            # glide. It reads as plausible because the timeline is normalised
            # and the whole journey is shown either way. With this flag the
            # same body gives -3270 / -6540 / -9810 mm/s at t = 1/3, 2/3, 1,
            # i.e. free fall to the digit. Drag needs it more than anything:
            # it goes as v^2, and under the clamp it could never reach a
            # thousandth of the part's weight.
            bid = _pb.createMultiBody(baseMass=max(vol, 1.0),
                                      baseCollisionShapeIndex=cs,
                                      basePosition=[float(x) for x in c0],
                                      useMaximalCoordinates=True,
                                      physicsClientId=cl)
            _pb.changeDynamics(bid, -1, restitution=float(_e), lateralFriction=0.6 * _grip,
                               rollingFriction=0.06 * _grip, spinningFriction=0.06 * _grip,
                               linearDamping=0.02, angularDamping=0.25,
                               ccdSweptSphereRadius=max(r * 0.4, 0.1),
                               physicsClientId=cl)
            ids.append(bid)
            # The drag table is built ONCE per body (~8ms) and read every step.
            # `req` is the equivalent-sphere radius Stokes needs.
            aero.append((_body_aero(local) if fluid else None,
                         max(vol, 1.0), (3.0 * max(vol, 1.0) / (4.0 * math.pi)) ** (1.0 / 3.0)))
        times, poss, quats = [], [[] for _ in ids], [[] for _ in ids]
        spos, squat = [], []
        still = 0
        dt = 1.0 / 240.0
        steps = int(240 * _t_max)
        for k in range(steps):
            tau = k * dt
            if _pose is not None and sids:
                p_a, q_a = _pose(tau)
                p_b2, q_b2 = _pose(tau + dt)           # forward difference = the
                lin = [(float(b) - float(a)) / dt      # velocity the solver needs
                       for a, b in zip(p_a, p_b2)]
                ang = _ang_vel(q_a, q_b2, dt)
                for sid in sids:
                    _pb.resetBasePositionAndOrientation(
                        sid, [float(x) for x in p_a], [float(x) for x in q_a],
                        physicsClientId=cl)
                    _pb.resetBaseVelocity(sid, linearVelocity=lin,
                                          angularVelocity=ang, physicsClientId=cl)
            if fluid:
                # EVERY step, not every fourth: pybullet clears external forces
                # after each stepSimulation, so a force applied on the recording
                # stride would be three quarters absent.
                for j, bid in enumerate(ids):
                    table, vol, req = aero[j]
                    pos, q = _pb.getBasePositionAndOrientation(bid, physicsClientId=cl)
                    v, _w = _pb.getBaseVelocity(bid, physicsClientId=cl)
                    p = _np.asarray(pos, dtype=float)
                    # How much of the body is under the surface. A LIQUID with no
                    # free surface is not a pool, it is an ocean with no top: the
                    # buoyancy never stops and a floating part accelerates out of
                    # the scene (measured, a wooden cube reached z=858). The
                    # fraction is linear over the body's equivalent sphere —
                    # rotation-invariant and free — which puts the equilibrium at
                    # exactly rho_part/rho_fluid submerged, i.e. wood floats 60%
                    # under (measured 63%, the sphere approximating a box).
                    # A GAS has no surface and fills the scene, which is why this
                    # asks: scaling drag by a waterline that air does not have
                    # made a 12 m/s wind push a plate sideways by one millimetre.
                    if liquid:
                        sub = (_level - (p[2] - req)) / (2.0 * req)
                        sub = 0.0 if sub < 0.0 else (1.0 if sub > 1.0 else sub)
                    else:
                        sub = 1.0
                    if sub <= 0.0 and _wind is None:
                        continue                               # in the open air
                    # Buoyancy: rho_rel * m * g, and m IS the volume here.
                    f = _np.array([0.0, 0.0, rho_rel * vol * 9810.0 * sub])
                    uw = _wind(p, tau) if _wind is not None else _np.zeros(3)
                    vr = uw - _np.asarray(v, dtype=float)      # flow RELATIVE to body
                    sp = float(_np.linalg.norm(vr))
                    rho_rel_eff = rho_rel * sub
                    if sp > 1e-9 and rho_rel_eff > 0.0:
                        R = _quat_mat(q)
                        dh = vr / sp
                        # The table is in body coordinates, the flow is in world.
                        fv, cop = _aero_at(table, R.T @ dh)
                        f = f + 0.5 * rho_rel_eff * float(_cd) * sp * sp * (R @ fv)
                        # Stokes, the term that makes honey honey. Negligible in
                        # air (7e-6 of weight), dominant at high viscosity.
                        if mu_sim > 0.0:
                            f = f + 6.0 * math.pi * mu_sim * sub * req * vr
                        # Applied at the centre of pressure, NOT the centre of
                        # mass — that offset is the entire reason a part tumbles
                        # in the wind instead of sliding along with it.
                        _pb.applyExternalForce(bid, -1, [float(x) for x in f],
                                               [float(x) for x in (p + R @ cop)],
                                               _pb.WORLD_FRAME, physicsClientId=cl)
                        continue
                    if mu_sim > 0.0 and sp > 1e-9:
                        f = f + 6.0 * math.pi * mu_sim * sub * req * vr
                    _pb.applyExternalForce(bid, -1, [float(x) for x in f],
                                           [float(x) for x in p],
                                           _pb.WORLD_FRAME, physicsClientId=cl)
            _pb.stepSimulation(physicsClientId=cl)
            if k % 4:
                continue                               # record at 60Hz (scrub lerps)
            times.append((k + 1) / 240.0)
            if _pose is not None:
                p_r, q_r = _pose(tau + dt)
                spos.append([float(x) for x in p_r])
                squat.append([float(x) for x in q_r])
            calm = True
            # Anything DRIVEN must never let the scene "settle": a tray that
            # tilts slowly would otherwise put everything to sleep BEFORE the
            # tilt even begins, and the pile would ride along frozen. A wind
            # that starts late, or blows on an already-resting pile, is the
            # same story — which is why this no longer asks whether there is a
            # _pose. With the default _drive_until of 0.0 it is true only at
            # k=0, where `still` is 0 anyway, so nothing else changes.
            if tau <= _drive_until:
                calm = False
            for j, bid in enumerate(ids):
                pos, q = _pb.getBasePositionAndOrientation(bid, physicsClientId=cl)
                poss[j].append([float(p) for p in pos])
                quats[j].append([float(x) for x in q])
                v, w = _pb.getBaseVelocity(bid, physicsClientId=cl)
                if (sum(x * x for x in v) > 4.0 or sum(x * x for x in w) > 0.01):
                    calm = False
            still = still + 1 if calm else 0
            if still >= 30:
                break                                  # half a second of stillness (60Hz)
        return times, poss, quats, spos, squat
    finally:
        _pb.disconnect(physicsClientId=cl)


def _ang_vel(_qa, _qb, _dt):
    \"\"\"Angular velocity carrying quaternion _qa to _qb in _dt: the axis-angle of
    the relative rotation dq = qb * qa^-1 (shortest arc), divided by dt. Taken
    EXACTLY rather than as the usual 2*dq.xyz/dt small-angle reading — that one
    drifts 1% by 30 degrees a step, and a spin node is entitled to ask for a
    whole turn in a fraction of a second.\"\"\"
    ax, ay, az, aw = [float(v) for v in _qa]
    bx, by, bz, bw = [float(v) for v in _qb]
    # qb * conj(qa)
    dx = bw * -ax + bx * aw + by * -az - bz * -ay
    dy = bw * -ay - bx * -az + by * aw + bz * -ax
    dz = bw * -az + bx * -ay - by * -ax + bz * aw
    dw = bw * aw - bx * -ax - by * -ay - bz * -az
    if dw < 0.0:                                       # shortest arc
        dx, dy, dz, dw = -dx, -dy, -dz, -dw
    s = math.sqrt(dx * dx + dy * dy + dz * dz)
    if s < 1e-12:
        return [0.0, 0.0, 0.0]
    k = 2.0 * math.atan2(s, dw) / (s * _dt)            # angle / dt, along the axis
    return [dx * k, dy * k, dz * k]


def _keys_pose(_times, _pos, _quat, _tau):
    \"\"\"Interpolated (position, quaternion) at _tau seconds: lerp + slerp between
    the two bracketing keyframes.\"\"\"
    import numpy as _np
    if not _times:
        return None, None
    if _tau <= _times[0]:
        return _np.asarray(_pos[0], dtype=float), _np.asarray(_quat[0], dtype=float)
    if _tau >= _times[-1]:
        return _np.asarray(_pos[-1], dtype=float), _np.asarray(_quat[-1], dtype=float)
    import bisect
    i = bisect.bisect_right(_times, _tau)
    t0, t1 = _times[i - 1], _times[i]
    f = (_tau - t0) / (t1 - t0) if t1 > t0 else 0.0
    p = (1 - f) * _np.asarray(_pos[i - 1], dtype=float) \
        + f * _np.asarray(_pos[i], dtype=float)
    return p, _quat_slerp(_quat[i - 1], _quat[i], f)


def _static_colliders(_container, _o, _B, _owner_ids=None):
    \"\"\"The `container` input as pybullet-ready triangle soups in bed coordinates:
    (vertices, faces, source shape, owner node id) per body, NOT hulled — that is
    the whole point
    of the socket. Accepts one shape or several wired into it. The source shape
    rides along because a MOVING container has to be drawn as well as simulated,
    and the preview wants the original (either lane), not the soup.\"\"\"
    import numpy as _np
    out = []
    if _container is None:
        return out
    # Flatten as deep as it goes: wiring an ArrayLinear (or an array of arrays —
    # a peg grid is exactly that) into `container` hands us nested lists, and the
    # alternative is making the user thread ListFlatten through every branch.
    def _flat(v, out):
        if isinstance(v, (list, tuple)):
            for it in v:
                _flat(it, out)
        elif v is not None:
            out.append(v)
        return out

    # Owner ids are per TOP-LEVEL container input, so flatten each separately and
    # carry its id down: it is what lets the viewer give the bowl its own finish
    # instead of the falling parts' (CLAUDE.md §5d-bis).
    tops = list(_container) if isinstance(_container, (list, tuple)) else [_container]
    ids = list(_owner_ids or [])
    for k, top in enumerate(tops):
        owner = ids[k] if k < len(ids) else (ids[0] if len(ids) == 1 else None)
        for c in _flat(top, []):
            if c is None:
                continue
            m = _as_mesh(c)
            if m is None or len(m.tm.faces) == 0:
                continue
            V = (_np.asarray(m.tm.vertices, dtype=float) - _o) @ _B
            out.append((V, _np.asarray(m.tm.faces, dtype=int), c, owner))
    return out


def _drop_collide(_shapes, _plane=None, _t=1.0, _material="plastic", _settle=True,
                  _container=None, _grip=1.0, _motion=None, _owner_ids=None,
                  _shape_ids=None, _wind=None, _medium="vacuum", _drag=1.0, _level=100.0):
    \"\"\"The multi-body drop, done with real dynamics: every shape wired into the
    node becomes a rigid body (its convex hull) in ONE pybullet scene, and they
    all fall TOGETHER — colliding in the air, pushing each other, tumbling,
    stacking — until everything sleeps. The run is recorded as keyframes; the
    timeline scrubs them, and each returned shape carries its own keyframe plan
    (`_noodle_anim` kind "keys") so the editor can replay the whole scene in
    the browser. Declared limits: hulls, not the true meshes (a bowl will not
    cradle a ball); rest poses carry the solver's contact margin (a fraction of
    a mm), not CAD exactness; deterministic for a given scene on a given build,
    but chaotic in the physical sense — move a part a hair and the pile lands
    differently. That is not a bug, that is what falling IS.\"\"\"
    import numpy as _np
    o, B = _bed_frame(_plane)
    e = _DROP_E.get(str(_material), 0.55)
    t = max(0.0, min(float(_t), 1.0))
    bodies = []
    for i, s in enumerate(_shapes):
        m = _as_mesh(s) if s is not None else None
        if m is None:
            bodies.append({"i": i, "shape": s, "hull": None})
            continue
        Vl = (m.tm.vertices - o) @ B
        try:
            from scipy.spatial import ConvexHull as _CH
            hv = Vl[_CH(Vl, qhull_options="QJ").vertices]
        except Exception:
            hv = Vl
        bodies.append({"i": i, "shape": s, "hull": hv,
                       "c0": hv.mean(axis=0)})
    live = [b for b in bodies if b["hull"] is not None]
    results = [bb["shape"] for bb in bodies]           # non-meshables pass through
    if not live:
        return results
    statics = _static_colliders(_container, o, B, _owner_ids)
    pose, drive_until = None, 0.0
    if _motion is not None and statics:
        allV = _np.vstack([sv for (sv, _sf, _s, _o2) in statics])
        pose, drive_until = _motion_driver(
            _motion, B, o, 0.5 * (allV.min(axis=0) + allV.max(axis=0)))
    # The wind keeps the scene awake for as long as it blows, exactly as a moving
    # container does — and _t_max follows from the same expression, so a long
    # gust lengthens the run without anything else being told about it.
    wind_u, wind_end = _wind_driver(_wind, B, o)
    drive_until = max(drive_until, wind_end)
    # Wiring a Wind into a scene whose medium is still the default vacuum would
    # blow precisely nothing — there is nothing to push WITH. Nobody means that,
    # so a wind implies air unless a denser medium was chosen on purpose.
    med = "air" if (_wind is not None and str(_medium) in ("vacuum", "None")) \
        else _medium
    times, poss, quats, spos, squat = _dyn_sim(
        [b["hull"] for b in live], [b["c0"] for b in live], e,
        _t_max=max(8.0, drive_until + 2.0), _statics=statics,
        _grip=float(_grip), _pose=pose, _drive_until=drive_until,
        _wind=wind_u, _medium=_medium_units(med, _material),
        _cd=1.05 * float(_drag), _level=float(_level))
    if not times:
        return results
    T = times[-1]
    tau = t * T
    for j, b in enumerate(live):
        p_t, q_t = _keys_pose(times, poss[j], quats[j], tau)
        if p_t is None:
            continue
        R = _quat_mat(q_t)                             # bed-frame pose of the body
        ax, ang = _axis_angle(q_t)
        c0 = b["c0"]
        ops = []
        if ang > 1e-9:
            ops.append(("r", tuple(c0), tuple(ax), math.degrees(ang)))
        ops.append(("t3", tuple(p_t - c0)))
        res = _drop_apply(b["shape"], B, o, ops)
        plan = {"kind": "keys", "t": float(t), "T": float(T),
                "c0": [float(x) for x in (B @ c0 + o)],
                "times": [float(x) for x in times],
                "pos": [[float(x) for x in (B @ _np.asarray(pp) + o)]
                        for pp in poss[j]],
                "quat": [[float(x) for x in qq] for qq in quats[j]]}
        try:
            res._noodle_anim = plan
            # Which node drew THIS falling body. Several shapes wired into one
            # Drop usually come from several nodes (five bolts, five Moves), so
            # they can be styled apart exactly like the container. Only a single
            # node fanning out into many pieces genuinely shares an owner.
            if _shape_ids:
                _k = b["i"]
                res._noodle_owner = _shape_ids[_k] if _k < len(_shape_ids) else None
        except Exception:
            pass
        results[b["i"]] = res
    if pose is not None and statics and live:
        # A moving container has to be SEEN moving, or the pile looks haunted. It
        # is not an output of this node and must not become one, so it rides the
        # result as `_noodle_extra`: mesh_extractor turns those into extra bodies
        # of the same Scene preview, each with its own keyframe track, and the
        # browser replays them with the machinery the parts already use.
        p_s, q_s = pose(tau)
        ax_s, ang_s = _axis_angle(q_s)
        ops_s = []
        if ang_s > 1e-9:
            ops_s.append(("r", (0.0, 0.0, 0.0), tuple(ax_s), math.degrees(ang_s)))
        ops_s.append(("t3", tuple(p_s)))
        plan_s = {"kind": "keys", "t": float(t), "T": float(T),
                  "c0": [float(x) for x in o],
                  "times": [float(x) for x in times],
                  "pos": [[float(x) for x in (B @ _np.asarray(pp) + o)]
                          for pp in spos],
                  "quat": [[float(x) for x in qq] for qq in squat]}
        extras = []
        for (_sv, _sf, src, owner) in statics:
            try:
                g = _drop_apply(src, B, o, ops_s)
                g._noodle_anim = plan_s
                # Whose node drew this? The viewer resolves colour AND finish per
                # body from it, so a glass jar can pour steel bolts (§5d-bis).
                g._noodle_owner = owner
                extras.append(g)
            except Exception:
                pass
        if extras:
            try:
                results[live[0]["i"]]._noodle_extra = extras
            except Exception:
                pass
    return results


def _axis_angle(_q):
    # (unit axis, angle rad) from a pybullet quaternion (x, y, z, w)
    import numpy as _np
    v = _np.asarray(_q[:3], dtype=float)
    n = float(_np.linalg.norm(v))
    if n < 1e-12:
        return _np.array([0.0, 0.0, 1.0]), 0.0
    return v / n, 2.0 * math.atan2(n, float(_q[3]))


def _overhang_faces(_mesh, _angle=45.0, _layer=0.2):
    \"\"\"Just the faces that will need support, as a mesh of their own — so the viewer
    gives them their own colour and you SEE them on the part. Open by construction:
    it is a patch, not a body, and MeshInspect will say so.\"\"\"
    m = _as_mesh(_mesh)
    if m is None:
        return None
    met = _print_metrics(m, _angle, _layer, _nsec=2)
    if met["n_over"] == 0:
        return None                              # nothing overhangs: an empty preview
    return Mesh(m.tm.submesh([met["over_mask"]], append=True, repair=False))


def _print_check(_mesh, _angle=45.0, _layer=0.2, _clearance=0.2):
    \"\"\"The print report: how tall, how much support, how well it sticks — and WHERE
    IT WILL BREAK. Wire it into a Panel.\"\"\"
    m = _as_mesh(_mesh)
    if m is None:
        return "no mesh"
    met = _print_metrics(m, _angle, _layer)
    layers = int(met["height"] / max(float(_layer), 0.01)) + 1
    out = [
        "height      : %.1f mm  (%d layers at %.2f mm)" % (met["height"], layers, _layer),
        "bed contact : %.1f mm2" % met["bed_area"],
    ]
    try:                                 # the real thing: prisms to the bed, minus the part
        _, line = _support_report(m, _angle, _layer, _clearance)
        out.append(line)
    except Exception as _e:              # not watertight -> no boolean -> the proxy, said so
        out.append("support     : %.0f mm2 of face overhangs past %.0f deg (area only — "
                   "the true volume\\n              needs a closed mesh: %s)"
                   % (met["support_area"], _angle, _e))
    if met["sectioned"]:
        out += [
            "",
            "WEAK PLANE  : %.1f mm2 at z = %.1f mm" % (met["weak_area"], met["weak_z"]),
            "              That is the smallest glued area in the part, and a printed",
            "              part comes apart at a layer line before it breaks anywhere",
            "              else: across that plane the load is carried by layer",
            "              adhesion alone (roughly a third to two thirds of the",
            "              strength the same material has within a layer). Turn the",
            "              part so the load runs ALONG the layers, not through them.",
        ]
    else:
        out += ["", "WEAK PLANE  : not watertight — no honest cross-section to measure.",
                "              Put a Mesh Fix in front of this."]
    return "\\n".join(out)


def _rest_planes(_mesh):
    \"\"\"The faces the part could actually rest on: every face of its convex hull whose
    polygon contains the centre of mass, projected down. That is what "stable" means —
    let go of it and it stays. (trimesh has compute_stable_poses, but it wants networkx
    and shapely, which are not in the image; the convex hull is scipy, which is.)\"\"\"
    import numpy as _np
    tm = _mesh.tm
    hull = tm.convex_hull
    com = _np.asarray(tm.center_mass, dtype=float)
    # Cluster the hull's faces by normal with a TOLERANCE, not by a rounded key: one
    # flat side of the part is many triangles whose normals agree to 6 decimals and
    # not to 3, and a rounded key splits them into two identical "poses".
    groups = []                                  # [(normal, [face indices])]
    for fi, nrm in enumerate(hull.face_normals):
        for g in groups:
            if float(_np.dot(g[0], nrm)) > 0.999:
                g[1].append(fi)
                break
        else:
            groups.append((_np.asarray(nrm, dtype=float), [fi]))
    seen = {tuple(g[0]): g[1] for g in groups}
    planes = []
    for key, faces in seen.items():
        nrm = _np.asarray(key, dtype=float)
        nrm /= (_np.linalg.norm(nrm) or 1.0)
        pts = hull.vertices[_np.unique(hull.faces[faces].ravel())]
        # is the centre of mass over the footprint? Build a 2D frame on the plane and
        # ask whether the projected COM is inside the convex hull of the projected face.
        u = _np.cross(nrm, [0.0, 0.0, 1.0])
        if _np.linalg.norm(u) < 1e-6:
            u = _np.cross(nrm, [0.0, 1.0, 0.0])
        u /= (_np.linalg.norm(u) or 1.0)
        v = _np.cross(nrm, u)
        p2 = _np.column_stack([pts @ u, pts @ v])
        c2 = _np.array([com @ u, com @ v])
        try:
            from scipy.spatial import ConvexHull as _CH
            eq = _CH(p2).equations                # A x + b <= 0 inside
            inside = bool(_np.all(eq[:, :2] @ c2 + eq[:, 2] <= 1e-6))
        except Exception:
            inside = True                         # degenerate footprint: keep it, and let
        if inside:                                # the score decide
            planes.append(nrm)
    return planes


def _orient_plan(_mesh, _load=None, _w_strength=1.0, _w_support=1.0, _w_speed=0.3,
                 _angle=45.0, _layer=0.2, _exact_below=25000, _max_cand=60):
    \"\"\"Try every stable resting pose, score it, keep the best.

    STRENGTH is the term worth reading twice. With a `load` wired in (the direction the
    part will be pulled), the score is |load . Z| after the rotation: you want the load
    lying IN the layer plane, not crossing it, because crossing it is the printer's
    weakest direction by a factor of two or three. With no load declared, the proxy is
    the largest weak plane — maximise the smallest glued cross-section.\"\"\"
    import numpy as _np
    m = _as_mesh(_mesh)
    if m is None:
        return {"mesh": None, "report": "no mesh"}
    tmesh = _tm()
    planes = _rest_planes(m)[: int(_max_cand)]
    load = None
    if _load is not None:
        v = _np.array([_load.X, _load.Y, _load.Z] if hasattr(_load, "X")
                      else list(_load)[:3], dtype=float)
        nv = _np.linalg.norm(v)
        load = v / nv if nv > 1e-9 else None
    # The real support volume is a boolean per pose (~0.6s on a 20k-triangle part): fine
    # for a handful of poses on a modest part, not for a big mesh. Above the budget the
    # search falls back to the `area x height` proxy — and the report says which it used,
    # because a number whose provenance is a secret is worse than no number.
    #
    # It is all-or-nothing on purpose. Scoring one pose by real volume and the next by a
    # proxy would rank two different quantities against each other and call it a decision.
    def _score_all(exact):
        out = []
        for nrm in planes:
            R = tmesh.geometry.align_vectors(nrm, [0.0, 0.0, -1.0])  # that face -> the bed
            dropped = _bed_drop(m.transformed(R), True, 0.0)
            met = _print_metrics(dropped, _angle, _layer)
            if exact:
                body = _support_body(dropped, _angle, _layer)        # may raise: not closed
                met["support_vol"] = float(body.volume) if body is not None else 0.0
            met["mesh"] = dropped
            met["load_z"] = abs(float(R[:3, :3] @ load @ _np.array([0, 0, 1.0]))) \
                if load is not None else None
            out.append(met)
        return out

    exact = m.n_tris <= int(_exact_below)
    try:
        cands = _score_all(exact)
    except Exception:
        exact = False
        cands = _score_all(False)
    if not cands:
        return {"mesh": m, "report": "no stable resting pose found"}
    mx = lambda k: max(max(c[k] for c in cands), 1e-9)            # noqa: E731
    hi_w, hi_s, hi_h, hi_b = mx("weak_area"), mx("support_vol"), mx("height"), mx("bed_area")
    for c in cands:
        strength = (c["load_z"] if c["load_z"] is not None
                    else 1.0 - c["weak_area"] / hi_w)             # 0 = strong
        c["score"] = (float(_w_strength) * strength
                      + float(_w_support) * (c["support_vol"] / hi_s
                                             + 0.4 * (1.0 - c["bed_area"] / hi_b))
                      + float(_w_speed) * (c["height"] / hi_h))
        c["strength"] = strength
    cands.sort(key=lambda c: c["score"])
    best = cands[0]
    head = ("load declared: strength = how much of it crosses the layers (0 is best)"
            if load is not None else
            "no load declared: strength = the smallest glued cross-section (bigger is better)")
    sup_unit = "cm3" if exact else "mm2xmm"
    rows = ["%-4s %-8s %-9s %-10s %-8s %s" % ("", "score", "strength",
                                              "support " + sup_unit, "height", "weak plane")]
    for i, c in enumerate(cands[:5]):
        sup = ("%.2f" % (c["support_vol"] / 1000.0)) if exact else ("%.0f" % c["support_vol"])
        rows.append("%-4s %-8.3f %-9s %-10s %-8.1f %.0f mm2 @ z=%.1f%s" % (
            "->" if i == 0 else " %d" % (i + 1), c["score"],
            ("%.2f" % c["load_z"]) if c["load_z"] is not None else "%.0f mm2" % c["weak_area"],
            sup, c["height"], c["weak_area"], c["weak_z"],
            "   <- chosen" if i == 0 else ""))
    prov = ("support is the REAL volume: prisms under every overhang, down to the bed, "
            "minus the part" if exact else
            "support is the area x height PROXY — the part is over `exact below` triangles, "
            "and\\na boolean per pose would cost more than the answer is worth. Wire a "
            "Support Volume\\nnode onto the winner for the true number.")
    report = "\\n".join(
        ["%d stable poses tried, %s" % (len(cands), head), ""] + rows
        + ["", prov, "",
           "Weights: strength %.1f, support %.1f, speed %.1f — they are a taste, not"
           % (_w_strength, _w_support, _w_speed),
           "a law. The measurements above are the part; the ranking is your priorities."])
    return {"mesh": best["mesh"], "report": report}


def _mesh_matrix(_kind, **_kw):
    \"\"\"Build the 4x4 for a transform on the mesh lane. A Move/Rotate/Scale/Mirror
    on triangles is exactly a matrix on the vertex array — the SAME operation the
    B-Rep lane expresses as a Location, which is why one node serves both.\"\"\"
    import numpy as _np
    m = _np.eye(4)
    if _kind == "move":
        m[:3, 3] = [_kw["x"], _kw["y"], _kw["z"]]
    elif _kind == "rotate":
        d = _kw["axis"].direction
        p = _kw.get("point")
        m = _tm().transformations.rotation_matrix(
            math.radians(float(_kw["angle"])), [d.X, d.Y, d.Z],
            [p.X, p.Y, p.Z] if p is not None else [0, 0, 0])
    elif _kind == "scale":
        m[0, 0], m[1, 1], m[2, 2] = _kw["x"], _kw["y"], _kw["z"]
    elif _kind == "mirror":
        p = _kw["plane"]
        o, n = p.origin, p.z_dir
        m = _tm().transformations.reflection_matrix([o.X, o.Y, o.Z], [n.X, n.Y, n.Z])
    return m


def _pivot_of(_x):
    \"\"\"The point a shape turns about when no explicit pivot is wired: the bbox
    CENTRE, measured on the tessellation (the fast OCCT box is oversized, same
    reason _bed_drop measures on triangles), aggregated over a list — the union
    box of everything, so a group turns rigidly about one shared point. Planes
    pivot on their origin; point-likes are their own pivot.\"\"\"
    los, his = [], []
    for it in _flatten([_x]):
        if it is None:
            continue
        if isinstance(it, Plane):
            q = it.origin
            los.append((q.X, q.Y, q.Z)); his.append((q.X, q.Y, q.Z))
            continue
        q = _as_point(it)
        if q is not None:
            los.append((q.X, q.Y, q.Z)); his.append((q.X, q.Y, q.Z))
            continue
        try:
            b = _as_mesh(it).tm.bounds
            los.append(tuple(b[0])); his.append(tuple(b[1]))
        except Exception:
            continue
    if not los:
        return None
    lo = [min(v[i] for v in los) for i in range(3)]
    hi = [max(v[i] for v in his) for i in range(3)]
    return Vector((lo[0] + hi[0]) / 2.0, (lo[1] + hi[1]) / 2.0, (lo[2] + hi[2]) / 2.0)


def _rotate(_obj, _axis, _angle, _pivot=None, _about="world"):
    \"\"\"Rotate any spatial object — Shape, Plane OR Mesh — by _angle degrees.
    About what: the wired _pivot point when present; else _about picks it —
    "world" is the global axis (the old behaviour), "part"/"group" the bbox
    centre of what came in (for a fanned list, "group" receives the collective
    centre hoisted by the emitter, so the ensemble turns as one rigid body).
    Uses Location algebra (Pos * Rot * Pos⁻¹ * obj) so it is polymorphic: a
    plane rotates just like a solid; a mesh takes the equivalent 4x4.\"\"\"
    if _obj is None:
        return None
    p = _as_point(_pivot) if _pivot is not None else None
    if p is None and _about in ("part", "group"):
        p = _pivot_of(_obj)
    if _is_mesh(_obj):
        return _obj.transformed(_mesh_matrix("rotate", axis=_axis, angle=_angle, point=p))
    d = _axis.direction
    r = Rot(d.X * _angle, d.Y * _angle, d.Z * _angle)
    if p is None:
        return r * _obj
    return Pos(p.X, p.Y, p.Z) * (r * (Pos(-p.X, -p.Y, -p.Z) * _obj))


def _scale(_shape, _factor=1.0, _x=1.0, _y=1.0, _z=1.0):
    \"\"\"Scale a shape. `factor` is the uniform multiplier; `x/y/z` add per-axis
    factors on top (all 1.0 -> uniform). by=(factor*x, factor*y, factor*z).\"\"\"
    if _shape is None:
        return None
    f = float(_factor)
    if _is_mesh(_shape):
        return _shape.transformed(_mesh_matrix(
            "scale", x=f * float(_x), y=f * float(_y), z=f * float(_z)))
    return scale(_shape, by=(f * float(_x), f * float(_y), f * float(_z)))


def _mirror(_shape, _plane, _copy=False):
    \"\"\"Mirror a shape across a plane. With `copy`, keep the original too so the
    result is symmetric (original + reflection).\"\"\"
    if _shape is None:
        return None
    if _is_mesh(_shape):
        m = _shape.transformed(_mesh_matrix("mirror", plane=_plane))
        return _mesh_concat([_shape, m]) if _copy else m
    m = mirror(_shape, about=_plane)
    if not _copy:
        return m
    try:
        return _shape + m
    except Exception:
        return Compound(children=[_shape, m])


def _al(_centered, _n=3):
    \"\"\"An align tuple for a primitive: CENTER on every axis when centred, else MIN
    (corner / base at the origin).\"\"\"
    a = Align.CENTER if _centered else Align.MIN
    return tuple([a] * int(_n))


_FANOUT_MAX = 2000  # guard: an absurd list (e.g. a runaway Range count) must
                    # surface as a per-node error, not freeze/crash the worker.


def _is_seq(_v):
    \"\"\"A value the engine should iterate over for fan-out. Lists/tuples and
    build123d ShapeLists count; a single Vector/Shape/Plane does NOT (a Vector
    is itself iterable, so test for the list-like containers explicitly).\"\"\"
    return isinstance(_v, (list, tuple, ShapeList))


class _CbOuts(dict):
    \"\"\"What a CodeBlock with `#@out` declarations returns: {socket: value}.
    A distinct type so _cb_pick can tell it from a plain dict the user built.\"\"\"


def _cb_pack(_loc, _names):
    \"\"\"Collect a CodeBlock's named outputs from its locals: a variable of that
    name wins, else a key of a `result` dict, else None.\"\"\"
    _r = _loc.get('result')
    _d = _CbOuts(result=_r)
    for _n in _names:
        if _n in _loc:
            _d[_n] = _loc[_n]
        elif isinstance(_r, dict) and _n in _r:
            _d[_n] = _r[_n]
        else:
            _d[_n] = None
    return _d


def _cb_pick(_v, _n):
    \"\"\"One named output of a CodeBlock's return value (a list when fanned).\"\"\"
    if isinstance(_v, dict):
        return _v.get(_n)
    if isinstance(_v, list):
        return [_cb_pick(_x, _n) for _x in _v]
    return _v if _n == 'result' else None


def _cbm_copy(_v, _d=0):
    \"\"\"A copy of a CodeBlock section's value safe to hand out or keep: lists,
    tuples, dicts and sets are rebuilt, a build123d shape gets its own wrapper
    over the same geometry (so .move()/.locate()/label on it touch only the
    copy). Anything else (numbers, strings, functions, meshes) as is.\"\"\"
    if _d > 4:
        return _v
    if isinstance(_v, list):
        return [_cbm_copy(_x, _d + 1) for _x in _v]
    if isinstance(_v, tuple) and type(_v) is tuple:
        return tuple(_cbm_copy(_x, _d + 1) for _x in _v)
    if isinstance(_v, dict) and type(_v) is dict:
        return {_k: _cbm_copy(_x, _d + 1) for _k, _x in _v.items()}
    if isinstance(_v, set):
        return set(_v)
    from build123d import Shape as _B3Shape
    if isinstance(_v, _B3Shape):
        try:
            return _copy.copy(_v)
        except Exception:
            return _v
    return _v


def _cbm_save(_loc, _names):
    return {_n: _cbm_copy(_loc[_n]) for _n in _names if _n in _loc}


def _cbm_load(_v):
    return _cbm_copy(_v)


__cbmemo__ = {"hit": 0, "miss": 0}


def _cbm_stat(_hit):
    __cbmemo__["hit" if _hit else "miss"] += 1


def _cb_where(_e, _fn, _dropped=(), _nbody=0, _lmap=None):
    \"\"\"' (CodeBlock line N)' for an exception raised inside CodeBlock function
    `_fn`: the deepest traceback frame inside the block's body, mapped back to
    the line the user wrote (undoing the dropped param-declaration lines). ''
    when the error did not come from inside the block.\"\"\"
    try:
        _co = globals()[_fn].__code__
    except Exception:
        return ''
    _first = _co.co_firstlineno
    _k = None
    _tb = _e.__traceback__
    while _tb is not None:
        _f = _tb.tb_frame.f_code
        if (_f.co_filename == _co.co_filename
                and _first < _tb.tb_lineno <= _first + _nbody):
            _k = _tb.tb_lineno - _first
        _tb = _tb.tb_next
    if _k is None:
        return ''
    if _lmap:
        _o = None
        while _o is None and _k >= 1:
            _o = _lmap[min(_k, len(_lmap)) - 1]
            _k -= 1
        return f' (CodeBlock line {_o})' if _o else ''
    for _d in _dropped:
        if _d <= _k:
            _k += 1
    return f' (CodeBlock line {_k})'


def _fanout(_fn, _kw):
    \"\"\"Grasshopper-style data matching. _kw maps each item-access input name to
    its value. Any value that is a sequence makes the node run once per item;
    scalars are broadcast to every run; shorter lists reuse their last item
    (longest-list match). Returns a single value when nothing was a list, else a
    list of results.\"\"\"
    cols = {k: list(v) for k, v in _kw.items() if _is_seq(v)}
    if not cols:
        return _fn(**_kw)
    n = max((len(v) for v in cols.values()), default=0)
    if n > _FANOUT_MAX:
        raise ValueError(
            f"fan-out of {n} copies exceeds the {_FANOUT_MAX} limit "
            f"(check the list feeding this node, e.g. a Range count)")
    out = []
    for i in range(n):
        call = {}
        for k, v in _kw.items():
            if k in cols:
                seq = cols[k]
                call[k] = seq[i] if i < len(seq) else (seq[-1] if seq else None)
            else:
                call[k] = v
        out.append(_fn(**call))
    return out


def _flatten(_x):
    # a single item is a list of one (a lone Wire is not iterable, a lone
    # Vector would iterate its coordinates): what List Flatten of one wire means
    if not _is_seq(_x):
        return [] if _x is None else [_x]
    out = []
    for it in _x:
        out.extend(_flatten(it)) if _is_seq(it) else out.append(it)
    return out


def _union_atoms(_s):
    \"\"\"The atomic pieces of a shape to feed a union: its solids (3D), else its
    faces (2D), else the shape itself. Decomposing a Compound this way lets a
    single multi-piece input actually FUSE internally — e.g. a Text whose glyphs
    a variable font split into overlapping fragments (a bar + an arc) merge back
    into one letter, while genuinely separate letters stay separate.\"\"\"
    for _attr in ("solids", "faces"):
        try:
            _lst = list(getattr(_s, _attr)())
            if _lst:
                return _lst
        except Exception:
            pass
    return [_s]


def _coplanar_check(_faces):
    \"\"\"(ok, why) — are these faces all planar and on the SAME plane?

    A union of faces is a REGION MERGE and OCCT only does it in a common plane.
    Hand it faces on different planes (or a curved one) and '+' returns them
    side by side in a Compound: no error, no sewing, just a loose bag that looks
    fused in the viewport. `_union` uses this to refuse instead — that is Join's
    job, not Union's.\"\"\"
    ref = None
    for f in _faces:
        try:
            if f.geom_type != GeomType.PLANE:
                return False, "one of them is curved (%s)" % (f.geom_type,)
            n = Vector(f.normal_at()); c = Vector(f.center())
        except Exception:
            return True, ""                      # can't tell — don't block
        if ref is None:
            ref = (n, n.dot(c))
            continue
        rn, rd = ref
        if abs(abs(n.dot(rn)) - 1.0) > 1e-6:
            return False, "they face different directions"
        if abs(rn.dot(c) - rd) > 1e-4:
            return False, "they lie on parallel but distinct planes"
    return True, ""


def _union(*_items):
    \"\"\"Fuse any number of shapes into ONE, dimension-agnostic (build123d '+').
    Flattens nested lists, drops None; decomposes each shape into its atomic
    pieces (solids/faces) so overlapping fragments inside a single Compound fuse
    too — nothing -> None. Works for 2D faces/sketches (-> a merged region) and
    3D solids (-> one part). Union feeds its whole `shapes` collector in as one
    arg (a list or single value); BooleanMulti spreads several — both flatten.

    Union is a BOOLEAN: it fuses overlapping material in a common space. It does
    NOT sew — faces that merely touch along an edge are Join's business, and
    asking Union for that used to return a loose Compound that never said so.\"\"\"
    parts = [p for p in _flatten(list(_items)) if p is not None]
    if not parts:
        return None
    atoms = [a for p in parts for a in _union_atoms(p)]
    if not atoms:
        return None
    if len(atoms) > 1 and not any(isinstance(a, Solid) for a in atoms):
        faces = [a for a in atoms if isinstance(a, Face)]
        if len(faces) == len(atoms):
            ok, why = _coplanar_check(faces)
            if not ok:
                raise ValueError(
                    "Union fuses coplanar regions and closed solids — these %d "
                    "faces cannot be fused (%s). Union is a boolean, not a sew: "
                    "use the Join node to sew touching surfaces into a shell "
                    "(and a closed shell into a solid)." % (len(faces), why))
    out = atoms[0]
    for p in atoms[1:]:
        out = out + p
    return out


def _join(_items, _tol=1e-6, _solid=True):
    \"\"\"Sew touching surfaces into ONE shell / chain touching curves into ONE wire.

    The complement of `_union`: a boolean fuses OVERLAPPING material, this stitches
    pieces that merely SHARE A BORDER — which OCCT does with a different operation
    entirely (BRepBuilderAPI_Sewing, reached via Face.sew_faces/Shell, and
    Wire.combine for edges). Six box faces become a closed shell and then a real
    Solid; five stay a shell (an open surface — Solid() would happily build an
    invalid one out of it, measured volume 800 on a 1000 box, so the closed check
    is load-bearing).

    Faces win over edges when both are present: an input that has faces is a
    surface, and its edges are that surface's border, not a separate curve.
    Pieces that do NOT touch are an ERROR, not a silent Compound — that is the
    whole point of the node.\"\"\"
    parts = [p for p in _flatten([_items]) if p is not None]
    if not parts:
        return None
    if any(_is_mesh(p) for p in parts):
        raise ValueError(
            "Join works on B-Rep curves and surfaces; a mesh reached it. "
            "Use Mesh Union (mesh lane) or Mesh To Solid first.")
    faces, edges = [], []
    for p in parts:
        try:
            fl = list(p.faces())
        except Exception:
            fl = []
        if fl:
            faces.extend(fl)
            continue
        try:
            el = list(p.edges())
        except Exception:
            el = []
        if not el:
            raise ValueError(
                "Join got something with no faces and no edges (%s)."
                % type(p).__name__)
        edges.extend(el)

    if faces:
        if len(faces) == 1:
            return faces[0]
        groups = Face.sew_faces(faces)
        if len(groups) > 1:
            raise ValueError(
                "Join: these surfaces do not touch — they sew into %d separate "
                "pieces (%s faces). Joined surfaces must SHARE their border "
                "edges; check the pieces really meet (a Split/Section leaves "
                "matching edges, two independent primitives usually do not)."
                % (len(groups), "+".join(str(len(g)) for g in groups)))
        shell = Shell(list(groups[0]))
        if _solid and shell.wrapped is not None and shell.wrapped.Closed():
            try:
                solid = Solid(shell)
                if solid.is_valid:
                    return solid
            except Exception:
                pass
        return shell

    wires = Wire.combine(edges, tol=_tol)
    if len(wires) > 1:
        raise ValueError(
            "Join: these curves do not touch — they chain into %d separate "
            "wires. Raise `tolerance` if the endpoints are close but not "
            "coincident." % (len(wires),))
    return wires[0] if wires else None


def _reanchor(_target, _items, _verify=True):
    \"\"\"Point picked sub-shapes at the shape they must actually operate on.

    build123d's algebra-mode fillet()/chamfer() take NO target argument: with no
    builder context they read `_items[0].topo_parent`. That back-link survives
    booleans still naming the PRE-boolean operand — so filleting a corner of a
    Union ran on that operand alone and silently returned it, dropping
    everything the Union added (measured: a 24000mm3 fused pair came back as
    15940, and a 6402mm2 fused sketch as 3512). The node knows the real target:
    it is the shape wired into `part`. Anchor the picks to it.

    Mutating topo_parent in place is deliberate — chamfer()'s 2D branch matches
    `v in object_list` by TShape identity, so handing it copies would match
    nothing. `_verify` checks the picks really belong to the target (O(1) per
    pick, hash/eq are TShape-based) so a mismatched wire keeps its old
    behaviour instead of failing deep inside OCCT; callers that took the items
    off the target themselves pass _verify=False and skip the set build.\"\"\"
    if _target is None:
        return _items
    _own, _kinds = {}, {"Vertex": "vertices", "Edge": "edges", "Face": "faces"}
    for _it in _items:
        _attr = _kinds.get(type(_it).__name__)
        if _attr is None:
            continue
        if _verify:
            if _attr not in _own:
                try:
                    _own[_attr] = set(getattr(_target, _attr)())
                except Exception:
                    _own[_attr] = set()
            if _it not in _own[_attr]:
                continue
        try:
            _it.topo_parent = _target
        except Exception:
            pass
    return _items


def _round(_part, _items, _mode="fillet", _size=1.0):
    \"\"\"Round (fillet) or bevel (chamfer) a set of sub-shapes — edges (3D) or
    vertices (2D corners). One node, `_mode` picks the operation: build123d uses
    radius= for fillet and length= for chamfer. `_part` is the shape the picks
    belong to; without it build123d guesses (see _reanchor) and a part built by
    a boolean comes back truncated.\"\"\"
    _sel = [_s for _s in _flatten([_items]) if _s is not None]
    if not _sel:
        raise ValueError(
            "nothing selected to fillet/chamfer — the picks no longer match the "
            "geometry, re-pick them in the Select node")
    _reanchor(_part, _sel)
    if _mode == "chamfer":
        return chamfer(_sel, length=_size)
    return fillet(_sel, radius=_size)


def _round_corners(_shape, _mode="fillet", _size=1.0):
    \"\"\"The 2D corner round/bevel: fill the input to a face ONCE and work on that
    face's own vertices. One _face() call, not two — the picks must belong to
    the very face being modified for _reanchor (and build123d's 2D branch) to
    match them.\"\"\"
    _f = _face(_shape)
    if _f is None:
        return None
    return _round(_f, list(_f.vertices()), _mode, _size)


def _round_all(_part, _mode="fillet", _size=1.0):
    \"\"\"Fillet/chamfer ALL edges of a part in one operation, but RESILIENT: if the
    requested size is too large for the geometry (very common with extruded text —
    thin letter strokes, and letters like 'i'/'do' are several disjoint solids),
    the size is shrunk until it fits so the operation SUCCEEDS instead of failing
    wholesale on the thinnest part. The common case (size fits) runs at full size
    on the FIRST try with no extra cost. A geometric shrink-retry is used rather
    than build123d's max_fillet(), which is an expensive iterative search (seconds
    on text) — a few cheap fillet attempts converge close to the max far faster.\"\"\"
    if _part is None:
        return None
    try:
        _edges = _part.edges()
        _reanchor(_part, _edges, _verify=False)   # they came off _part: no check
    except Exception:
        _edges = _part                       # already a sub-shape list
    _op = ((lambda _z: chamfer(_edges, length=_z)) if _mode == "chamfer"
           else (lambda _z: fillet(_edges, radius=_z)))
    _z = float(_size)
    for _ in range(7):                       # requested size first, then shrink to fit
        if _z <= 1e-4:
            break
        try:
            return _op(_z)
        except Exception:
            _z *= 0.6                        # ~converges toward the geometric max
    return _part                             # give up: leave the part unrounded


def _as_point(_p):
    # a Vector for a point-like value (Vector, Vertex, (x,y,z) tuple), else None
    if isinstance(_p, Vector):
        return _p
    if isinstance(_p, (tuple, list)) and 2 <= len(_p) and all(
            isinstance(_v, (int, float)) for _v in _p[:3]):
        return Vector(float(_p[0]), float(_p[1]), float(_p[2]) if len(_p) > 2 else 0.0)
    if type(_p).__name__ == "Vertex":
        try:
            return Vector(_p.X, _p.Y, _p.Z)
        except Exception:
            return None
    return None


def _shape_center_weight(_s):
    # (centre Vector, weight) for one shape; weight = volume else area else length
    # else 1. build123d .center(MASS): a straight edge's mass centre is its midpoint,
    # a circle edge's is the circle centre, a face's is its area centroid.
    try:
        _c = _s.center(CenterOf.MASS)
    except Exception:
        try:
            _bb = _bbox(_s)
            _c = (_bb.min + _bb.max) * 0.5
        except Exception:
            return (None, 0.0)
    _w = 0.0
    for _a in ("volume", "area", "length"):
        try:
            _v = float(getattr(_s, _a))
            if _v:
                _w = _v
                break
        except Exception:
            pass
    return (_c, _w or 1.0)


def _center_of(_x):
    # Universal centre, aggregating whatever is wired in:
    #   closed solids -> mass-weighted centre of mass (volume via _volume_of)
    #   faces -> area-weighted centroid; curves -> length-weighted centroid
    #   (a straight line -> its midpoint, a circle -> its centre)
    #   a point cloud (points / vertices) -> the mean point
    # Mixed sets: measure-weighted mean of each piece's own centre. Returns a Vector.
    _items = [p for p in _flatten([_x]) if p is not None]
    if not _items:
        return Vector(0, 0, 0)
    _pts = [_as_point(p) for p in _items]
    _shapes = [p for p, q in zip(_items, _pts) if q is None]
    _points = [q for q in _pts if q is not None]
    if not _shapes:                       # pure point cloud -> mean point
        _acc = Vector(0, 0, 0)
        for q in _points:
            _acc = _acc + q
        return _acc / (len(_points) or 1)
    _tot = 0.0
    _acc = Vector(0, 0, 0)
    for _sh in _shapes:
        _c, _w = _shape_center_weight(_sh)
        if _c is None:
            continue
        _acc = _acc + _c * _w
        _tot += _w
    for q in _points:                     # loose points join as unit-weight samples
        _acc = _acc + q
        _tot += 1.0
    return _acc / _tot if _tot else Vector(0, 0, 0)


def _volume_of(_x):
    # total volume of everything closed wired in (0 for open curves / faces / points)
    _tot = 0.0
    for p in _flatten([_x]):
        if p is None:
            continue
        try:
            _tot += float(p.volume)
        except Exception:
            pass
    return _tot


def _slice(_lst, _start, _stop, _step):
    _lst = list(_lst or [])
    stop = None if _stop == 0 else _stop
    return _lst[_start:stop:(_step or 1)]


def _sort(_items, _by="X"):
    \"\"\"Sort a list. build123d shapes use ShapeList ordering (by position along
    an axis, or by a metric); points sort by component; anything else by value.\"\"\"
    items = list(_items or [])
    if not items:
        return items
    head = items[0]
    if hasattr(head, "wrapped") or hasattr(head, "volume") or hasattr(head, "center"):
        axis = {"X": Axis.X, "Y": Axis.Y, "Z": Axis.Z}.get(_by)
        metric = {"length": SortBy.LENGTH, "area": SortBy.AREA,
                  "volume": SortBy.VOLUME, "radius": SortBy.RADIUS}.get(_by)
        try:
            if axis is not None:
                return ShapeList(items).sort_by(axis)
            if metric is not None:
                return ShapeList(items).sort_by(metric)
        except Exception:
            pass
    if hasattr(head, "X") and hasattr(head, "Y") and hasattr(head, "Z"):
        comp = {"X": "X", "Y": "Y", "Z": "Z"}.get(_by, "X")
        return sorted(items, key=lambda v: getattr(v, comp))
    try:
        return sorted(items)
    except Exception:
        return items


def _move(_shape, _offset, _x, _y, _z):
    \"\"\"Translate a shape/plane/mesh. By the wired `offset` vector when present
    (item-access: a list of vectors scatters the shape to each), else by the
    x/y/z widgets.\"\"\"
    if _shape is None:
        return None
    if _offset is None:
        v = Vector(_x, _y, _z)
    elif hasattr(_offset, "X"):
        v = _offset
    else:
        v = Vector(*list(_offset)[:3])
    if _is_mesh(_shape):
        return _shape.transformed(_mesh_matrix("move", x=v.X, y=v.Y, z=v.Z))
    if isinstance(_shape, Vector):           # a point moves as a point
        return _shape + v
    return Pos(v.X, v.Y, v.Z) * _shape


def _pt(_v):
    \"\"\"Coerce one vector/vertex/tuple to a Vector (first item if given many);
    None passes through. Lets curve nodes accept any point-like input.\"\"\"
    pts = _origin_points(_v)
    return pts[0] if pts else None


def _curve_points(_items):
    \"\"\"Flatten curve point inputs into [Vector, ...]. Accepts several wired
    points AND/OR list(s) of points, so Polyline/Spline take either shape.\"\"\"
    return _origin_points(_flatten(_items))


def _curve_draw(_points, _mode="polyline", _closed=False, _plane=None):
    \"\"\"Build a curve from local (u, v) points authored with the on-canvas
    ✎ Draw tool (Curve on Plane node), then re-seat it onto `_plane` (Plane.XY/
    XZ/YZ by default, or any wired Plane — dynamic frames included). Mirrors
    _to_plane: the curve is built flat in local XY, then `plane * curve`.\"\"\"
    pts = [(float(p[0]), float(p[1]), 0.0)
           for p in (_points or []) if p and len(p) >= 2]
    if len(pts) < 2:
        return None
    if _mode == "spline":
        crv = Spline(*pts, periodic=bool(_closed))
    else:
        crv = Polyline(*pts, close=bool(_closed))
    pl = _plane if isinstance(_plane, Plane) else Plane.XY
    return pl * crv


def _trace_curves(_contours, _scale=1.0, _imgh=None):
    \"\"\"Rebuild wires from a TraceImage node's FROZEN artifact (baked in by its
    ✎ edit-mode: rembg + magic-wand + pen + 2-point scale). Each contour is
    {pts:[[x,y],...] in PIXELS, closed, hole}. Pixels are scaled by _scale
    (mm/pixel) and Y is flipped (image Y grows downward, CAD Y upward) so the
    part comes out upright, not mirrored. The flip uses the IMAGE height _imgh
    when known — a stable origin (image bottom-left → mm (0,0)) so a RefImage of
    the same picture aligns 1:1 with the traced curves; it falls back to the
    contours' own max Y for older artifacts. Closed contours become closed Wires
    — they fill into faces via _face like any 2D primitive (hole-flagged loops
    are inner boundaries, nested downstream by Make Face). Deterministic: reads
    no image at run time. Returns a Wire (single) or a ShapeList of Wires.\"\"\"
    _cs = [c for c in (_contours or [])
           if c and len(c.get("pts") or []) >= 2]
    if not _cs:
        return None
    _all_y = [p[1] for c in _cs for p in c["pts"] if p and len(p) >= 2]
    _h = float(_imgh) if _imgh else (max(_all_y) if _all_y else 0.0)
    _wires = []
    for c in _cs:
        pts = [(float(p[0]) * _scale, (_h - float(p[1])) * _scale, 0.0)
               for p in c["pts"] if p and len(p) >= 2]
        # a trailing point equal to the first would zero-length the closing seg
        if len(pts) >= 2 and pts[0] == pts[-1]:
            pts = pts[:-1]
        if len(pts) < 2:
            continue
        try:
            _wires.append(Polyline(*pts, close=bool(c.get("closed", True))))
        except Exception:
            continue
    if not _wires:
        return None
    return _wires[0] if len(_wires) == 1 else ShapeList(_wires)


def _outline(_s):
    \"\"\"The boundary of a 2D primitive as a closed curve (Wire). A filled
    sketch/face is reduced to its outer wire(s) so primitives read as curves;
    feed a Surface (Make Face) node to fill it back into a face. Anything that is
    not face-like (already a curve) passes straight through.\"\"\"
    if _s is None:
        return None
    try:
        ws = list(_s.wires()) if hasattr(_s, "wires") else []
    except Exception:
        ws = []
    if len(ws) == 1:
        return ws[0]
    if ws:
        return ShapeList(ws)
    return _s


def _face(_s):
    \"\"\"Coerce a shape to a face/sketch. A closed curve (Wire/Edge) is filled with
    make_face; anything already face-like passes through. Used where an op needs a
    face but may receive a curve primitive.\"\"\"
    if _s is None:
        return None
    try:
        if hasattr(_s, "faces") and len(_s.faces()) > 0:
            return _s
    except Exception:
        pass
    try:
        return make_face(_s)
    except Exception:
        return _s


def _classify(_it):
    \"\"\"Coarse geometric kind of a runtime value: 'solid' | 'surface' | 'curve' |
    'point' | 'other'. Drives the container filter/transform gate (_gate).\"\"\"
    if _it is None:
        return "other"
    if hasattr(_it, "X") and hasattr(_it, "Y") and hasattr(_it, "Z"):
        return "point"
    if isinstance(_it, (list, tuple)) and len(_it) >= 3 and not hasattr(_it, "vertices"):
        return "point"
    if hasattr(_it, "origin") and hasattr(_it, "z_dir"):
        return "plane"                       # a Plane / frame (no faces/edges)
    def _cnt(name):
        try:
            return len(getattr(_it, name)())
        except Exception:
            return 0
    if _cnt("solids") > 0:
        return "solid"
    if _cnt("faces") > 0:
        return "surface"
    if _cnt("edges") > 0 or _cnt("wires") > 0:
        return "curve"
    if _cnt("vertices") > 0:
        return "point"
    return "other"


def _is_planar(_f):
    \"\"\"True if a face is planar (the Surface transform keeps only these).\"\"\"
    try:
        return "PLANE" in str(_f.geom_type).upper()
    except Exception:
        return True


def _polyline_through(_pts):
    \"\"\"Join >=2 points into one open polyline (the curve transform of points).\"\"\"
    vs = _deconstruct(_pts)
    if len(vs) < 2:
        return None
    try:
        return Polyline(*[(v.X, v.Y, v.Z) for v in vs])
    except Exception:
        return None


def _gate(_id, _v, _kind, _mode):
    \"\"\"Container filter/transform gate — the typed transformer. `_kind` is the
    container's OWN type ('surface' | 'curve'); `_mode` is 'filter' | 'transform'.
      - filter:    keep only inputs already of that kind.
      - transform: also coerce/extract everything compatible into it —
          surface: fill closed curves (_face); a solid's PLANAR faces.
          curve:   a surface's outer outline; a solid's edges (wireframe);
                   >=2 points joined into one polyline.
    Always returns a flat LIST (so downstream fans out) and records it for the
    Panels tab (_probe). Single source of truth for the container transformer.\"\"\"
    items = [it for it in _flatten([_v]) if it is not None]
    out = []
    if _kind == "surface":
        for it in items:
            k = _classify(it)
            if k == "surface":
                try:
                    out.extend(it.faces())
                except Exception:
                    out.append(it)
            elif _mode == "transform" and k == "curve":
                f = _face(it)
                if f is not None:
                    out.append(f)
            elif _mode == "transform" and k == "solid":
                try:
                    out.extend([f for f in it.faces() if _is_planar(f)])
                except Exception:
                    pass
    elif _kind == "curve":
        pts = [it for it in items if _classify(it) == "point"]
        if _mode == "transform" and len(pts) >= 2:
            pl = _polyline_through(pts)
            if pl is not None:
                out.append(pl)
        for it in items:
            k = _classify(it)
            if k == "curve":
                try:
                    ws = list(it.wires())
                    out.extend(ws if ws else [it])
                except Exception:
                    out.append(it)
            elif _mode == "transform" and k == "surface":
                try:
                    for f in it.faces():
                        w = f.outer_wire() if hasattr(f, "outer_wire") else None
                        out.append(w if w is not None else f)
                except Exception:
                    out.append(it)
            elif _mode == "transform" and k == "solid":
                try:
                    out.extend(it.edges())
                except Exception:
                    pass
    elif _kind == "point":
        # filter: keep only points; transform: explode anything into its points
        # (vertices of shapes, a plane's origin, …) — same rule as Deconstruct.
        for it in items:
            if _mode == "transform" or _classify(it) == "point":
                out.extend(_deconstruct(it))
    elif _kind == "solid":
        # filter: keep solids (a compound stays whole); transform: explode a
        # compound into its individual solids.
        for it in items:
            if _classify(it) != "solid":
                continue
            if _mode == "transform":
                try:
                    out.extend(it.solids())
                except Exception:
                    out.append(it)
            else:
                out.append(it)
    elif _kind == "plane":
        # filter: keep planes/frames; transform: read the Plane of each PLANAR
        # face of a surface or solid.
        for it in items:
            k = _classify(it)
            if k == "plane":
                out.append(it)
            elif _mode == "transform" and k in ("surface", "solid"):
                try:
                    out.extend([Plane(f) for f in it.faces() if _is_planar(f)])
                except Exception:
                    pass
    elif _kind == "selection":
        # A selection is ONE ShapeList consumed whole (Fillet/Chamfer/…), so this
        # returns a single ShapeList, not a fan-out list. filter: keep loose
        # sub-shapes (edges/faces/vertices); transform: also pull a solid's
        # faces/edges/vertices in. Assemble a pickable selection programmatically.
        sel = []
        for it in items:
            k = _classify(it)
            if k in ("curve", "surface", "point"):
                sel.append(it)
            elif _mode == "transform" and k == "solid":
                try:
                    sel.extend(it.faces()); sel.extend(it.edges()); sel.extend(it.vertices())
                except Exception:
                    pass
        res = ShapeList(sel)
        _probe(_id, res)
        return res
    _probe(_id, out)
    return out


def _as_curve(_c):
    \"\"\"Coerce an input to a 1D curve (Edge/Wire) exposing location_at. Passes a
    curve through; otherwise takes the first edge of a shape.\"\"\"
    if _c is None:
        return None
    if hasattr(_c, "location_at"):
        return _c
    try:
        es = list(_c.edges())
        return es[0] if es else None
    except Exception:
        return None


def _curve_frames(_curve, _count=8):
    \"\"\"N evenly spaced frames (Planes) along a curve; each frame's local Z axis
    is the curve tangent, so a 2D profile seated on it (ToPlane) sits perpendicular
    to the curve — ready to Loft. Returns a list of Planes.\"\"\"
    c = _as_curve(_curve)
    if c is None:
        return []
    n = max(int(_count), 1)
    out = []
    for i in range(n):
        t = i / (n - 1) if n > 1 else 0.5
        try:
            out.append(Plane(c.location_at(t)))
        except Exception:
            pass
    return out


def _eval_frame(_curve, _t=0.0):
    \"\"\"The frame (Plane) at parameter t in [0,1] on a curve (Z = tangent).\"\"\"
    c = _as_curve(_curve)
    if c is None:
        return None
    try:
        return Plane(c.location_at(min(max(float(_t), 0.0), 1.0)))
    except Exception:
        return None


def _plane_origin(_p):
    \"\"\"The origin point (Vector) of a Plane/Location; a point passes through.\"\"\"
    if _p is None:
        return None
    if hasattr(_p, "origin"):
        o = _p.origin
        return Vector(o.X, o.Y, o.Z)
    return _pt(_p)


def _curve_endpoints(_curve):
    \"\"\"[start, end] points of a curve as a 2-item list of Vectors.\"\"\"
    c = _as_curve(_curve)
    if c is None:
        return []
    try:
        return [Vector(c @ 0.0), Vector(c @ 1.0)]
    except Exception:
        return []


def _curve_length(_curve):
    c = _as_curve(_curve)
    try:
        return float(c.length) if c is not None else 0.0
    except Exception:
        return 0.0


def _divide_domain(_dom, _count=10):
    \"\"\"N values evenly spanning a domain [min, max], endpoints inclusive.\"\"\"
    d = list(_dom) if _is_seq(_dom) else [0.0, 1.0]
    a = float(d[0]) if d else 0.0
    b = float(d[-1]) if len(d) > 1 else a + 1.0
    n = max(int(_count), 1)
    if n == 1:
        return [(a + b) / 2.0]
    return [a + (b - a) * i / (n - 1) for i in range(n)]


def _bounds(_lst):
    \"\"\"The [min, max] domain spanning a flat list of numbers.\"\"\"
    nums = [float(x) for x in _flatten(_lst) if isinstance(x, (int, float))]
    return [min(nums), max(nums)] if nums else [0.0, 1.0]


def _remap(_v, _src, _tgt, _smin, _smax, _tmin, _tmax):
    \"\"\"Linearly remap _v from a source range to a target range. A [min,max]
    domain wired into _src/_tgt overrides the scalar fallbacks.\"\"\"
    a, b = (_src[0], _src[1]) if _is_seq(_src) and len(_src) >= 2 else (_smin, _smax)
    c, d = (_tgt[0], _tgt[1]) if _is_seq(_tgt) and len(_tgt) >= 2 else (_tmin, _tmax)
    a, b, c, d = float(a), float(b), float(c), float(d)
    if b == a:
        return c
    return c + (float(_v) - a) / (b - a) * (d - c)


def _section_wire(_s):
    \"\"\"The outline Wire of a loft/extrude section (a face/sketch -> its outer wire;
    a curve passes through). Used for open-surface (un-capped) lofts.\"\"\"
    if _s is None:
        return None
    if isinstance(_s, Wire):
        return _s
    try:
        ws = list(_s.wires())
        if ws:
            return ws[0]
    except Exception:
        pass
    try:
        es = list(_s.edges())
        if es:
            return Wire(es)
    except Exception:
        pass
    return None


def _wrap_shape(_s):
    \"\"\"Wrap a raw OCP TopoDS_Shape into the matching build123d class.\"\"\"
    if _s is None:
        return None
    from OCP.TopAbs import TopAbs_ShapeEnum as _T
    cls = {_T.TopAbs_SOLID: Solid, _T.TopAbs_SHELL: Shell, _T.TopAbs_FACE: Face,
           _T.TopAbs_COMPOUND: Compound, _T.TopAbs_COMPSOLID: Compound,
           _T.TopAbs_WIRE: Wire, _T.TopAbs_EDGE: Edge}.get(_s.ShapeType())
    return cls(_s) if cls else None


def _wire_normal(_w):
    \"\"\"Unit normal of a planar wire (via its filled face); falls back to +Z.\"\"\"
    try:
        n = make_face(_w).faces()[0].normal_at()
        return Vector(n.X, n.Y, n.Z)
    except Exception:
        return Vector(0, 0, 1)


def _loft(_sections, _ruled=False, _solid=True, _smoothing=False,
          _continuity="C2", _parametrization="chord", _max_degree=8,
          _start=None, _end=None):
    \"\"\"Loft (skin) through an ordered list of sections, exposing the full OCC
    ThruSections control set. Sections may be several wired sketches/faces/curves
    AND/OR a single list (e.g. ToPlane over Divide Curve). Settings:
      ruled           - straight skin between sections (vs a smooth surface).
      solid           - cap the ends into a solid (vs an open shell of the outlines).
      smoothing       - use the approximating algorithm instead of exact
                        interpolation (smooth path); pair with continuity/max_degree.
      continuity      - C0|C1|C2|G1|G2 of the lofted surface (smoothing).
      parametrization - uniform|chord|centripetal: how sections are spaced in the
                        smooth interpolation (changes the bulge between sections).
      max_degree      - cap on the result surface's B-spline U-degree.
      _start / _end   - optional points: the loft starts/ends at a tip (a cone cap).
    Falls back to build123d's high-level loft if the builder fails.\"\"\"
    secs = [s for s in _flatten([_sections]) if s is not None]
    n_caps = (1 if _start is not None else 0) + (1 if _end is not None else 0)
    if len(secs) < 1 or len(secs) + n_caps < 2:
        return None
    from OCP.BRepOffsetAPI import BRepOffsetAPI_ThruSections
    from OCP.GeomAbs import GeomAbs_Shape as _G
    from OCP.Approx import Approx_ParametrizationType as _P
    _cont = {"C0": _G.GeomAbs_C0, "C1": _G.GeomAbs_C1, "C2": _G.GeomAbs_C2,
             "G1": _G.GeomAbs_G1, "G2": _G.GeomAbs_G2}.get(_continuity, _G.GeomAbs_C2)
    _par = {"uniform": _P.Approx_IsoParametric, "chord": _P.Approx_ChordLength,
            "centripetal": _P.Approx_Centripetal}.get(_parametrization, _P.Approx_ChordLength)
    def _vtx(_v):
        return Vertex(_v.X, _v.Y, _v.Z) if hasattr(_v, "X") else Vertex(*_v)
    try:
        b = BRepOffsetAPI_ThruSections(bool(_solid), bool(_ruled), 1e-6)
        b.SetSmoothing(bool(_smoothing))
        b.SetContinuity(_cont)
        b.SetParType(_par)
        if _max_degree:
            b.SetMaxDegree(int(_max_degree))
        b.CheckCompatibility(True)          # reparametrize wires -> no smooth-loft twist
        if _start is not None:
            b.AddVertex(_vtx(_start).wrapped)
        n = 0
        for s in secs:
            w = _section_wire(s)
            if w is not None:
                b.AddWire(w.wrapped)
                n += 1
        if _end is not None:
            b.AddVertex(_vtx(_end).wrapped)
        if n < 1:
            return None
        b.Build()
        out = _wrap_shape(b.Shape())
        if out is not None:
            return out
    except Exception:
        pass
    if _solid:                              # fallback: high-level loft of the faces
        faces = [f for f in (_face(s) for s in secs) if f is not None]
        if len(faces) >= 2:
            return loft(faces, ruled=bool(_ruled))
    return None


def _extrude(_profile, _amount, _taper=0.0, _both=False, _solid=True):
    \"\"\"Extrude a 2D profile along its normal. With `solid` (default) the profile is
    filled into a face and the result is a solid; with `solid` off the profile's
    outline is extruded into an open surface (a wall / ribbon; `taper` ignored).\"\"\"
    if _profile is None:
        return None
    if _solid:
        prof = _face(_profile)
        return extrude(prof, amount=_amount, taper=_taper, both=_both) if prof is not None else None
    w = _section_wire(_profile)
    if w is None:
        return None
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
    from OCP.gp import gp_Vec
    nrm = _wire_normal(w)
    a = float(_amount)
    src = w
    if _both:
        src = w.moved(Pos(-nrm.X * a, -nrm.Y * a, -nrm.Z * a))
        a *= 2.0
    return _wrap_shape(BRepPrimAPI_MakePrism(src.wrapped, gp_Vec(nrm.X * a, nrm.Y * a, nrm.Z * a)).Shape())


def _revolve(_profile, _axis, _angle=360, _solid=True):
    \"\"\"Revolve a 2D profile around an in-plane axis. With `solid` (default) the
    profile is filled into a face for a solid of revolution; with `solid` off the
    outline is revolved into an open surface.\"\"\"
    if _profile is None:
        return None
    if _solid:
        prof = _face(_profile)
        return revolve(prof, axis=_axis, revolution_arc=_angle) if prof is not None else None
    w = _section_wire(_profile)
    if w is None:
        return None
    import math
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeRevol
    ax = _axis.wrapped if hasattr(_axis, "wrapped") else _axis
    return _wrap_shape(BRepPrimAPI_MakeRevol(w.wrapped, ax, math.radians(float(_angle))).Shape())


def _sweep(_section, _path, _frenet=False, _solid=True):
    \"\"\"Sweep a profile along a path curve. The profile is seated on the path's
    start frame (perpendicular to the curve) so a flat XY sketch sweeps cleanly.
    With `solid` (default) the profile is a face and the sweep is a solid; with
    `solid` off the outline is swept into an open surface (a tube wall).\"\"\"
    if _section is None or _path is None:
        return None
    p = _as_curve(_path)
    if _solid:
        sec = _to_plane(_face(_section), _eval_frame(p, 0.0))
        return sweep(sec, path=p, is_frenet=bool(_frenet))
    sec = _to_plane(_section_wire(_section), _eval_frame(p, 0.0))
    if sec is None:
        return None
    from OCP.BRepOffsetAPI import BRepOffsetAPI_MakePipe
    spine = p if isinstance(p, Wire) else Wire([p])
    return _wrap_shape(BRepOffsetAPI_MakePipe(spine.wrapped, sec.wrapped).Shape())


def _to_plane(_shape, _plane):
    \"\"\"Re-seat a 2D profile onto a plane/frame: its local XY comes to lie in the
    plane (Plane * shape). Used to place loft/sweep sections on curve frames.\"\"\"
    if _shape is None or _plane is None:
        return _shape
    pl = _plane if isinstance(_plane, Plane) else Plane(_plane)
    return pl * _shape


def _as_plane(_s):
    \"\"\"Coerce a planar surface (Face / Sketch) into the Plane it lies in — origin
    at the face centre, z along its normal — so a picked flat face can drive any
    plane input (Section, Text-on-plane, …). Passes a Plane / frame through.\"\"\"
    if _s is None or isinstance(_s, Plane):
        return _s
    try:
        _f = _s if isinstance(_s, Face) else _s.faces()[0]
        return Plane(_f)
    except Exception:
        return _s


def _font(_name):
    \"\"\"Text() font kwargs for a chosen font name. A custom uploaded font (in the
    shared _fonts library) resolves to font_path=<file> so it renders WITHOUT
    being installed system-wide; any other name stays a font= family (fontconfig).\"\"\"
    try:
        from cad_nodes.fonts import resolve_font
        return resolve_font(_name)
    except Exception:
        return {"font": _name} if _name else {"font": "Arial"}


def _domain2d(_region, _w, _h, _pts=None):
    \"\"\"(x0, y0, x1, y1) of a 2D domain: a region face's bounding box if given,
    else the points' extent, else a 0..w x 0..h box.\"\"\"
    if _region is not None:
        try:
            bb = _bbox(_region)
            return bb.min.X, bb.min.Y, bb.max.X, bb.max.Y
        except Exception:
            pass
    if _pts is not None and len(_pts):
        import numpy as np
        P = np.asarray(_pts, dtype=float)
        return P[:, 0].min(), P[:, 1].min(), P[:, 0].max(), P[:, 1].max()
    return 0.0, 0.0, float(_w), float(_h)


def _winding_inside(_V, _F, _P, _chunk=128):
    \"\"\"Point-in-mesh by the generalized winding number (van Oosterom-Strackee),
    pure numpy — trimesh.contains needs rtree, which is not in the image. For a
    closed mesh the winding of an inside point is ~1, outside ~0; the 0.25
    threshold is tolerant of near-surface points. Chunked over points to bound
    memory (chunk x tris temporaries).\"\"\"
    import numpy as np
    V = np.asarray(_V, dtype=float)
    F = np.asarray(_F)
    P = np.asarray(_P, dtype=float)
    T = V[F]                                       # (tris, 3 corners, xyz)
    out = np.zeros(len(P), dtype=bool)
    for s in range(0, len(P), int(_chunk)):
        p = P[s:s + int(_chunk)]
        a = T[None, :, 0, :] - p[:, None, :]
        b = T[None, :, 1, :] - p[:, None, :]
        c = T[None, :, 2, :] - p[:, None, :]
        la = np.linalg.norm(a, axis=2)
        lb = np.linalg.norm(b, axis=2)
        lc = np.linalg.norm(c, axis=2)
        det = np.einsum("kmi,kmi->km", a, np.cross(b, c))
        den = (la * lb * lc + np.einsum("kmi,kmi->km", a, b) * lc
               + np.einsum("kmi,kmi->km", b, c) * la
               + np.einsum("kmi,kmi->km", a, c) * lb)
        w = np.arctan2(det, den).sum(axis=1) / (2.0 * np.pi)
        out[s:s + int(_chunk)] = np.abs(w) > 0.25
    return out


def _populate_volume(_m, _n, _rng):
    \"\"\"Rejection-sample _n points INSIDE a watertight mesh: uniform candidates in
    the bbox, kept by winding number. The inside test runs on a simplified proxy
    when the mesh is heavy — it is only an oracle, so a plain manifold simplify
    with no verification is fine (unlike MeshSimplify, whose result is the part).\"\"\"
    import numpy as np
    tm0 = _as_mesh(_m).tm
    proxy = tm0
    if len(tm0.faces) > 4000:
        try:
            diag = float(np.linalg.norm(tm0.bounds[1] - tm0.bounds[0]))
            proxy = _from_manifold(
                _to_manifold(Mesh(tm0), "Populate").simplify(diag * 0.005)).tm
        except Exception:
            pass
    lo, hi = tm0.bounds
    V, F = np.asarray(proxy.vertices, dtype=float), np.asarray(proxy.faces)
    got, have = [], 0
    for _round in range(24):
        cand = _rng.uniform(lo, hi, (max(2 * int(_n), 64), 3))
        keep = cand[_winding_inside(V, F, cand)]
        got.append(keep)
        have += len(keep)
        if have >= _n:
            break
    P = np.vstack(got) if got else np.zeros((0, 3))
    if len(P) < _n:
        raise ValueError(
            "Populate filled only %d of %d points — the body occupies too little "
            "of its bounding box, or the mesh is not closed (run Mesh Fix)."
            % (len(P), int(_n)))
    return [Vector(float(x), float(y), float(z)) for x, y, z in P[:int(_n)]]


def _populate_on_surface(_m, _n, _seed):
    \"\"\"Area-uniform random points ON a surface (curved faces, shells, meshes):
    trimesh sample_surface over the tessellation. Uniform BY AREA — random UV
    through position_at would crowd points where the parametrization compresses.\"\"\"
    pts, _fi = _tm().sample.sample_surface(_as_mesh(_m).tm, int(_n),
                                           seed=int(_seed))
    return [Vector(float(x), float(y), float(z)) for x, y, z in pts]


def _populate(_count=40, _seed=1, _width=100.0, _height=100.0, _region=None):
    \"\"\"Universal scatter, deterministic per `seed` — dispatches on what `region`
    IS (the socket is raw, so the value arrives untouched):
      nothing        -> the legacy 0..width x 0..height box at z=0
      curve          -> ALONG it, uniform by arc length (1D)
      planar XY face -> INSIDE the region — really inside, not its bbox (2D)
      curved face    -> ON the surface, uniform by area (2.5D)
      solid / watertight mesh -> INSIDE the volume (3D)
    Dispatch is on topology (solids/faces/edges), not duck-typing position_at —
    Edge and Face both have one.\"\"\"
    import numpy as np
    rng = np.random.RandomState(int(_seed))
    n = max(1, int(_count))
    r = _region
    if r is None:                                  # legacy path — UNCHANGED
        xs = rng.uniform(0.0, float(_width), n)
        ys = rng.uniform(0.0, float(_height), n)
        return [Vector(float(x), float(y), 0.0) for x, y in zip(xs, ys)]
    if _is_mesh(r):
        return (_populate_volume(r, n, rng) if r.watertight
                else _populate_on_surface(r, n, _seed))
    solids = list(r.solids()) if hasattr(r, "solids") else []
    faces = list(r.faces()) if hasattr(r, "faces") else []
    edges = list(r.edges()) if hasattr(r, "edges") else []
    if solids:                                     # 3D: inside the volume
        return _populate_volume(_to_mesh(r), n, rng)
    if not faces and edges:
        # A CLOSED curve is a region BOUNDARY — the legacy idiom: Rectangle /
        # Circle wired as `region` used to arrive filled via the _face cast,
        # which the raw socket now skips. Fill it and treat it as the face it
        # meant. An OPEN curve scatters ALONG itself (the 1D branch below).
        filled = _face(r)
        ff = list(filled.faces()) if hasattr(filled, "faces") else []
        if ff:
            r, faces = filled, ff
    if faces:
        f = faces[0]
        flat_xy = False
        if len(faces) == 1:
            try:
                flat_xy = f.is_planar and abs(f.normal_at(f.center()).Z) > 0.99
            except Exception:
                flat_xy = False
        if flat_xy:
            # 2D: draw in the bbox with the SAME two rng.uniform calls as the
            # old node (a Rectangle rejects nothing -> byte-identical points,
            # e.g. the voronoi vase), then keep only what is really inside.
            bb = _bbox(r)
            z = (bb.min.Z + bb.max.Z) / 2.0
            out = []
            for _round in range(24):
                xs = rng.uniform(bb.min.X, bb.max.X, n)
                ys = rng.uniform(bb.min.Y, bb.max.Y, n)
                out += [Vector(float(x), float(y), z) for x, y in zip(xs, ys)
                        if f.is_inside((float(x), float(y), z))]
                if len(out) >= n:
                    break
            if not out:
                raise ValueError("Populate: no point landed inside the region "
                                 "face — is it degenerate?")
            return out[:n]
        return _populate_on_surface(_to_mesh(r), n, _seed)   # 2.5D: ON it
    if edges:                                      # 1D: uniform by arc length
        L = [float(e.length) for e in edges]
        tot = sum(L)
        cum = np.cumsum([0.0] + L)
        u = rng.uniform(0.0, tot, n)
        idx = np.minimum(np.searchsorted(cum, u, side="right") - 1,
                         len(edges) - 1)
        out = []
        for ui, i in zip(u, idx):
            t = (ui - cum[int(i)]) / (L[int(i)] or 1.0)
            p = edges[int(i)].position_at(min(max(float(t), 0.0), 1.0))
            out.append(Vector(p.X, p.Y, p.Z))
        return out
    x0, y0, x1, y1 = _domain2d(r, _width, _height)  # fallback: old bbox path
    xs = rng.uniform(x0, x1, n)
    ys = rng.uniform(y0, y1, n)
    return [Vector(float(x), float(y), 0.0) for x, y in zip(xs, ys)]


def _voronoi2d(_points, _boundary=None, _scale=0.9):
    \"\"\"Polygonal Voronoi cells from a point set, clipped to the `boundary`
    rectangle (its bounding box). `scale` shrinks each cell toward its centre to
    leave a frame between cells (1.0 = cells touch / share edges). Sites are
    mirrored across the boundary so the kept cells are finite and clipped.\"\"\"
    import numpy as np
    from scipy.spatial import Voronoi
    pts = _origin_points(_points)
    if len(pts) < 2:
        return ShapeList([])
    P = np.array([(p.X, p.Y) for p in pts], dtype=float)
    x0, y0, x1, y1 = _domain2d(_boundary, 100.0, 100.0, P)
    pad = []
    for (x, y) in P:
        pad += [(2 * x0 - x, y), (2 * x1 - x, y), (x, 2 * y0 - y), (x, 2 * y1 - y)]
    vor = Voronoi(np.vstack([P, pad]))
    s = float(_scale)
    faces = []
    for i in range(len(P)):                        # original sites only
        reg = vor.regions[vor.point_region[i]]
        if not reg or -1 in reg:
            continue
        poly = vor.vertices[reg]
        cx, cy = poly[:, 0].mean(), poly[:, 1].mean()
        vs = [Vector(cx + s * (x - cx), cy + s * (y - cy), 0) for x, y in poly]
        try:
            faces.append(make_face(Polyline(*vs, close=True)))
        except Exception:
            pass
    return ShapeList(faces)


def _map_to_surface(_shapes, _surface, _boundary=None, _width=100.0, _height=100.0):
    \"\"\"Lay flat shapes onto a surface: each shape's centroid maps from the 2D
    domain (the `boundary` rectangle, or 0..width x 0..height) to the surface's
    UV, and the shape is re-seated on the tangent plane there. Extrude the result
    (along the normal) to cut/boss radially.\"\"\"
    if _surface is None or not _shapes:
        return ShapeList([])
    faces = list(_surface.faces()) if hasattr(_surface, "faces") else [_surface]
    if not faces:
        return ShapeList([])
    face = max(faces, key=lambda f: getattr(f, "area", 0.0))
    x0, y0, x1, y1 = _domain2d(_boundary, _width, _height)
    dx = (x1 - x0) or 1.0; dy = (y1 - y0) or 1.0
    items = _shapes if isinstance(_shapes, (list, tuple, ShapeList)) else [_shapes]
    out = []
    for sh in items:
        if sh is None:
            continue
        try:
            c = sh.center()
            u = min(max((c.X - x0) / dx, 0.0), 1.0)
            v = min(max((c.Y - y0) / dy, 0.0), 1.0)
            P = face.position_at(u, v)
            tpl = Plane(origin=P, z_dir=face.normal_at(P))
            out.append(tpl.location * (Pos(-c.X, -c.Y, 0) * sh))
        except Exception:
            pass
    return ShapeList(out)


def _divide_surface(_shape, _u=6, _v=6):
    \"\"\"Sample a u x v grid of points on a surface. Uses the largest face of the
    input shape and build123d's parametric position_at(u, v) (u, v in 0..1).\"\"\"
    if _shape is None:
        return []
    faces = list(_shape.faces()) if hasattr(_shape, "faces") else [_shape]
    if not faces:
        return []
    face = max(faces, key=lambda f: getattr(f, "area", 0.0))
    nu, nv = max(int(_u), 1), max(int(_v), 1)
    out = []
    for i in range(nu):
        for j in range(nv):
            u = i / (nu - 1) if nu > 1 else 0.5
            v = j / (nv - 1) if nv > 1 else 0.5
            try:
                out.append(face.position_at(u, v))
            except Exception:
                pass
    return out


def _gm_pts(_pts):
    \"\"\"Normalise GraphMapper control points to [(x, y, hi, ho), ...] where hi/ho
    are absolute in-/out-handle coords (or None). Accepts plain [x, y] pairs or
    {p, hi, ho} anchor dicts; sorts by x (a function curve is single-valued).\"\"\"
    _out = []
    for _a in (_pts or []):
        if isinstance(_a, dict):
            _p, _hi, _ho = _a.get("p"), _a.get("hi"), _a.get("ho")
        else:
            _p, _hi, _ho = _a, None, None
        if not _p:
            continue
        _out.append((float(_p[0]), float(_p[1]),
                     tuple(_hi) if _hi else None, tuple(_ho) if _ho else None))
    _out.sort(key=lambda _r: _r[0])
    return _out


def _gm_bezier(_x, _pts):
    \"\"\"y at x along a chained cubic Bezier (anchors _pts = (x, y, hi, ho)). Finds
    the segment bracketing x, then solves X(s)=x by bisection (the curve is
    x-monotonic for a function) and returns Y(s). Missing handles fall back to the
    1/3 and 2/3 chord points (a straight segment).\"\"\"
    for _i in range(len(_pts) - 1):
        _x0, _y0, _, _ho = _pts[_i]
        _x1, _y1, _hi, _ = _pts[_i + 1]
        if not (_x0 <= _x <= _x1):
            continue
        _c0 = _ho if _ho else (_x0 + (_x1 - _x0) / 3.0, _y0 + (_y1 - _y0) / 3.0)
        _c1 = _hi if _hi else (_x0 + 2 * (_x1 - _x0) / 3.0, _y0 + 2 * (_y1 - _y0) / 3.0)
        _lo, _hs = 0.0, 1.0
        for _ in range(48):
            _s = (_lo + _hs) / 2.0
            _mt = 1 - _s
            _xs = (_mt**3 * _x0 + 3 * _mt**2 * _s * _c0[0]
                   + 3 * _mt * _s**2 * _c1[0] + _s**3 * _x1)
            if _xs < _x:
                _lo = _s
            else:
                _hs = _s
        _s = (_lo + _hs) / 2.0
        _mt = 1 - _s
        return (_mt**3 * _y0 + 3 * _mt**2 * _s * _c0[1]
                + 3 * _mt * _s**2 * _c1[1] + _s**3 * _y1)
    return _pts[-1][1] if _x >= _pts[-1][0] else _pts[0][1]


def _graphmap(_t, _pts, _mode="smooth"):
    \"\"\"Evaluate an editable function curve f(x)->y at parameter(s) _t along x.
    _pts are control points ([x, y] or {p, hi, ho}); modes: linear | smooth
    (monotone cubic, no overshoot) | bezier (per-segment cubic with tangent
    handles). Scalar in -> scalar out, list in -> list out (so it fans out).\"\"\"
    import numpy as _np
    _p = _gm_pts(_pts)
    _scalar = not isinstance(_t, (list, tuple))
    _ts = _np.atleast_1d(_np.asarray(_t, dtype=float))
    if len(_p) < 2:
        _ys = _np.full_like(_ts, _p[0][1] if _p else 0.0)
        return float(_ys[0]) if _scalar else _ys.tolist()
    _xs = _np.array([_q[0] for _q in _p])
    _ys = _np.array([_q[1] for _q in _p])
    _tc = _np.clip(_ts, _xs[0], _xs[-1])
    if _mode == "linear":
        _o = _np.interp(_tc, _xs, _ys)
    elif _mode == "bezier":
        _o = _np.array([_gm_bezier(float(_v), _p) for _v in _tc])
    else:  # smooth: monotone cubic interpolation (no overshoot)
        try:
            from scipy.interpolate import PchipInterpolator as _P
            _o = _P(_xs, _ys)(_tc)
        except Exception:
            _o = _np.interp(_tc, _xs, _ys)
    return float(_o[0]) if _scalar else _o.tolist()


def _array_polar(_shape, _count=6, _angle=360.0, _axis=None):
    \"\"\"Repeat a shape around a global axis -> list. A full 360 spaces `count`
    items evenly (no overlap at the seam); a partial angle includes both
    endpoints. Rotation is about the axis through the origin — Move the shape
    off-axis first for the classic bolt-circle.\"\"\"
    if _shape is None:
        return None
    _n = max(1, int(_count))
    _a = float(_angle)
    _ax = _axis if _axis is not None else Axis.Z
    if abs(_a) >= 360.0:
        _step = _a / _n
    else:
        _step = _a / (_n - 1) if _n > 1 else 0.0
    _d = _ax.direction
    return [Rot(_d.X * _step * _i, _d.Y * _step * _i, _d.Z * _step * _i) * _shape
            for _i in range(_n)]


def _align(_shape, _ref=None, _target=None):
    \"\"\"Translate a shape so `ref` (default: its bounding-box centre) lands on
    `target` (default: the global origin). Unwired = centre at origin.\"\"\"
    if _shape is None:
        return None
    _r = _pt(_ref)
    if _r is None:
        _bb = _bbox(_shape)
        _r = (_bb.min + _bb.max) / 2
    _t = _pt(_target)
    if _t is None:
        _t = Vector(0, 0, 0)
    _v = _t - _r
    return Pos(_v.X, _v.Y, _v.Z) * _shape


def _split_tool(_t):
    \"\"\"Coerce whatever is wired into Split's `plane` socket into a cutting tool
    build123d's split() accepts: a Plane, a Face, or a Shell. A SOLID cuts by its
    skin (the shell of its faces) — so a sphere trims a box along the sphere.\"\"\"
    if _t is None:
        return Plane.XY
    if isinstance(_t, Plane):
        return _t
    if isinstance(_t, Location):
        return Plane(_t)
    if isinstance(_t, Shell):
        return _t
    _fs = list(_t.faces()) if hasattr(_t, "faces") else []
    if not _fs:
        return Plane.XY
    if len(_fs) == 1 and not (hasattr(_t, "solids") and _t.solids()):
        return _fs[0]
    return Shell(_fs)


def _on_tool(_p, _tool, _tol=1e-6):
    \"\"\"True when point _p lies ON the cutting tool — i.e. the face it came from
    is one the cut CREATED, not a face of the original shape.\"\"\"
    try:
        if isinstance(_tool, Plane):
            return abs(_tool.to_local_coords(Vector(_p)).Z) <= _tol
        return Vertex(_p.X, _p.Y, _p.Z).distance_to(_tool) <= _tol
    except Exception:
        return False


def _open_cut(_r, _tool):
    \"\"\"Drop the faces the cut created, leaving the shape OPEN where it was cut.
    Everything else survives, sewn back into a Shell (one per piece).\"\"\"
    if _r is None:
        return None
    _pieces = list(_r.solids()) or [_r]
    _out = []
    for _p in _pieces:
        _keep = [_f for _f in _p.faces() if not _on_tool(_f.center(), _tool)]
        if not _keep:
            continue
        try:
            _out.append(Shell(_keep))
        except Exception:
            _out.append(Compound(_keep))
    if not _out:
        return None
    return _out[0] if len(_out) == 1 else Compound(_out)


def _split(_shape, _plane=None, _keep=None, _solid=True):
    \"\"\"Split a shape by a plane, a surface or another solid, keeping the
    requested side(s). Defaults to the XY plane / Keep.TOP. With _solid False the
    cut is left OPEN — the faces the tool created are dropped and what comes back
    is a shell, not a capped solid.\"\"\"
    if _shape is None:
        return None
    _tool = _split_tool(_plane)
    _r = split(_shape, bisect_by=_tool,
               keep=_keep if _keep is not None else Keep.TOP)
    return _r if _solid else _open_cut(_r, _tool)


def _plane_normal(_origin=None, _normal=None):
    \"\"\"A Plane from an origin point and a normal (z) direction.\"\"\"
    _o = _pt(_origin)
    _n = _pt(_normal)
    return Plane(origin=(_o if _o is not None else Vector(0, 0, 0)),
                 z_dir=(_n if _n is not None else Vector(0, 0, 1)))


def _plane_offset(_plane, _dist=0.0):
    \"\"\"Slide a plane along its own normal by `dist`.\"\"\"
    _pl = _plane if isinstance(_plane, Plane) else Plane.XY
    return _pl.offset(float(_dist))


def _star(_outer=10.0, _inner=5.0, _points=5):
    \"\"\"A star outline: 2*points vertices alternating between the outer and
    inner radius, first spike pointing +Y.\"\"\"
    _n = max(2, int(_points))
    _pts = []
    for _i in range(2 * _n):
        _r = float(_outer) if _i % 2 == 0 else float(_inner)
        _a = math.pi * _i / _n + math.pi / 2
        _pts.append((_r * math.cos(_a), _r * math.sin(_a)))
    return _outline(Polygon(*_pts))


def _repeat(_v, _n=2):
    \"\"\"Repeat a value (or a whole list, concatenated) n times -> list.\"\"\"
    _items = list(_v) if _is_seq(_v) else [_v]
    return _items * max(0, int(_n))


def _shift(_lst, _offset=1, _wrap=True):
    \"\"\"Cyclically shift a list by `offset` (wrap), or drop from one end.\"\"\"
    _items = list(_lst) if _is_seq(_lst) else [_lst]
    if not _items:
        return _items
    _o = int(_offset)
    if _wrap:
        _o %= len(_items)
        return _items[_o:] + _items[:_o]
    return _items[_o:] if _o >= 0 else _items[:_o]


def _dispatch(_lst, _pattern=True, _invert=False):
    \"\"\"Keep the items where the (cycled) boolean pattern is True — the GH
    Dispatch/Cull idiom. `invert` keeps the False side instead.\"\"\"
    _items = list(_lst) if _is_seq(_lst) else [_lst]
    _pat = [bool(_p) for _p in (_pattern if _is_seq(_pattern) else [_pattern])]
    if not _pat:
        _pat = [True]
    return [_x for _i, _x in enumerate(_items)
            if _pat[_i % len(_pat)] != bool(_invert)]


def _unique(_lst):
    \"\"\"Drop duplicate items, keeping first occurrence (hashables by value,
    shapes by identity).\"\"\"
    _seen, _out = set(), []
    for _x in (list(_lst) if _is_seq(_lst) else [_lst]):
        _k = _x if isinstance(_x, (int, float, str, bool, tuple)) else id(_x)
        if _k not in _seen:
            _seen.add(_k)
            _out.append(_x)
    return _out


def _randlist(_count=10, _lo=0.0, _hi=1.0, _seed=1):
    \"\"\"`count` uniform random numbers in [lo, hi], deterministic per seed.\"\"\"
    _rng = random.Random(int(_seed))
    return [_rng.uniform(float(_lo), float(_hi)) for _ in range(max(0, int(_count)))]


def _export_3mf(_shape, _path):
    \"\"\"Write the shape to a 3MF file (via build123d's Mesher).\"\"\"
    _m = Mesher()
    _m.add_shape(_shape)
    _m.write(_path)
    return _shape


def _export_2d(_shape, _path, _fmt="svg"):
    \"\"\"Write a 2D shape (sketch/curve, or a Section of a solid) to SVG or DXF.
    The drawing is the XY projection — seat the geometry with ToPlane/Section
    first.\"\"\"
    _exp = ExportSVG() if _fmt == "svg" else ExportDXF()
    _exp.add_shape(_shape)
    _exp.write(_path)
    return _shape
"""

# Grasshopper components (category `grasshopper`): runtime kept in its own module.
from .gh.runtime import GH_PREAMBLE  # noqa: E402
PREAMBLE += GH_PREAMBLE

# Output wire types that yield a drawable preview (mesh for solids/sketches,
# polylines for curves, dots for points). Mirrors the mesh_extractor render paths.
_PREVIEWABLE = {catalog.WIRE_SOLID, catalog.WIRE_SURFACE, catalog.WIRE_CURVE,
                catalog.WIRE_VECTOR, catalog.WIRE_MESH}

# Pick-based selectors. Their output wire is `selection`/`data`, but at run time
# they hold sub-shapes the viewer can draw, so the eye works on them (opt-in
# only — see _previewed). Same list the emit dispatcher routes to _emit_select.
_SELECT_TYPES = ("SelectEdge", "SelectFace", "SelectVertex", "SelectShape")

# Node types whose output is always a Python list at runtime. Feeding one of
# these into an item-access input makes the consumer fan out. (A fanned node is
# added to this set dynamically as the graph is walked, so lists propagate.)
_LIST_PRODUCERS = {
    "ArrayLinear", "ArrayPolar", "ListCreate", "ListRange", "ListSeries", "ListRepeat",
    "ListSlice", "ListReverse", "ListSort", "ListFlatten", "Concat",
    "ListShift", "ListFilter", "ListUnique", "Random",
    "Voronoi2D", "Voronoi3D", "DivideSurface", "PopulateGeometry", "MapToSurface",
    "DivideCurve", "CurveEndpoints", "Deconstruct",
    "DeconstructEdges", "DeconstructFaces",
    "Surface", "Curve", "Point",   # gated containers always emit a list (filter/transform)
    "Geometry", "Plane",
    # Selectors: their `selection` output is consumed whole (list_access inputs),
    # while their geometry output (edges/faces/points) fans out — so they produce
    # a list. Pick-based Select* are marked in _emit_select; these run _emit_simple.
    "FacesByNormal", "FacesByType", "FacesByArea",
    "EdgesByType", "EdgesByLength", "SubshapesByPosition", "CombineSelection",
    "Series", "DivideDomain",
    "Input",    # source-mode multi-line text -> a list
    "Display",  # pass-through preserves list-ness
}
_LIST_PRODUCERS |= catalog.catalog_gh.LIST_PRODUCERS   # Grasshopper nodes


def format_param(pdef: catalog.Param, value) -> str:
    """Render a parameter value as a Python source literal/expression."""
    if value is None:
        value = pdef.default
    if pdef.type == "select":
        return pdef.code_map.get(value, repr(value))
    if pdef.raw:
        return str(value)
    if pdef.type == "bool":
        return "True" if value else "False"
    if pdef.type == "str":
        return repr(value)
    if isinstance(value, (list, tuple)) and pdef.type in ("int", "float"):
        # a domain/vector stored in a numeric param (a .gh's persistent [a, b]):
        # every item goes through int()/float(), so nothing but numbers is emitted
        conv = int if pdef.type == "int" else float
        return repr([conv(v) for v in value])
    if pdef.type == "int":
        return str(int(value))
    return repr(float(value))


def _substitute(template: str, values: dict) -> str:
    """Replace {name} / {name!r} placeholders using `values`. Unknown -> None."""
    def repl(m: re.Match) -> str:
        key, conv = m.group(1), m.group(2)
        val = values.get(key, "None")
        if conv == "!r":
            return repr(val)
        return str(val)

    return _PLACEHOLDER.sub(repl, template)


# --- memo cache (transpile(memo=True) — the execute path only) ---------------
# A node's memo KEY is a content hash of its generated statement(s) with every
# variable name replaced by the KEY of the node that produced it, so keys are
# stable under var renumbering (adding an unrelated node never invalidates the
# cache) and change exactly when the node's own params/code or ANY upstream
# node changes. Keys address a store that the warm worker keeps alive across
# runs (__MEMO__), so a param edit re-executes only the dirty subtree.
_MEMO_VAR = re.compile(r"__(?:out|codeblock|ctx)_\d+(?:_vol)?\b")
# Deterministic but with a display/export/warning side effect: keyable (lineage
# stays cacheable downstream) yet re-executed every run so the side effect
# happens (_select_subshapes records "selection stale" re-pick warnings).
_MEMO_SIDEFX = ("_panel(", "_probe(", "_gate(", "_out(", "export_", "_export",
                "_select_subshapes(", "_gh_bake_objects(")
# Non-deterministic / reads external state: no key, poisons downstream too.
# Nodes whose output is plain data that CARRIES the geometry wired into them on
# to a node that draws it (see _previewed's auto rule). A Pin's point is in the
# rest pose: drawn by itself it stays behind while the joint it marks moves on.
_GEOMETRY_CARRIERS = {"Joint", "Pin"}
_MEMO_NONDET = ("import_", "open(", "random.")
# Of those, the ones that only READ FILES: keyable after all, by the content of
# the files they can reach (see _file_sig). A CodeBlock reading its SVGs with
# open(_ASSET + nome) used to make all 52 nodes of porta-doccino-barca
# uncacheable (every run ~100 s); now its key carries the files' sha.
_MEMO_FILE_READ = ("import_", "open(")
_MEMO_REASON = {"random.": "usa random. (non deterministico)",
                "import_": "legge un file (import_*) che non si riesce a firmare",
                "open(": "legge un file (open) che non si riesce a firmare"}
_STR_LIT = re.compile(r"""(?:'([^'\n]{1,300})'|"([^"\n]{1,300})")""")
_SIG_FILE_MAX = 400            # files hashed per directory (a folder of scans: enough)
_SIG_CACHE: dict = {}          # (path, size, mtime_ns) -> sha1 of the content


def _sha_file(f) -> str:
    st = f.stat()
    k = (str(f), st.st_size, st.st_mtime_ns)
    h = _SIG_CACHE.get(k)
    if h is None:
        h = hashlib.sha1(f.read_bytes()).hexdigest()[:16]
        if len(_SIG_CACHE) > 4096:
            _SIG_CACHE.clear()
        _SIG_CACHE[k] = h
    return h


def _file_sig(text: str, project: str | None) -> str | None:
    """A content signature of every file a node can read: the project's
    `assets/` folder, plus each string literal in its code that names an
    existing file or folder (absolute, or relative to the project dir — the
    worker's cwd). sha1 of the CONTENTS (cached by size+mtime), so a copied or
    re-saved identical file keeps the cache and an edited one invalidates it.
    None when nothing can be signed (then the node stays uncacheable)."""
    from pathlib import Path
    try:
        from .store import DEFAULT_ROOT
        root = Path(DEFAULT_ROOT)
    except Exception:  # noqa: BLE001
        return None
    proj = None
    if project:
        try:
            from .store import validate_graph_id
            proj = root / validate_graph_id(project)
        except Exception:  # noqa: BLE001
            proj = None
    targets = []
    if proj is not None:
        targets.append(proj / "assets")
    for m in _STR_LIT.finditer(text):
        lit = m.group(1) or m.group(2)
        if not lit or "{" in lit or lit.startswith(("http:", "https:")):
            continue
        try:
            cand = Path(lit) if lit.startswith("/") else (proj / lit if proj else None)
            if cand is not None and cand.exists():
                targets.append(cand)
        except (OSError, ValueError):
            continue
    parts = []
    try:
        for t in dict.fromkeys(targets):
            if t.is_dir():
                files = sorted(f for f in t.iterdir() if f.is_file())[:_SIG_FILE_MAX]
                # names + contents, not paths: a fork with the same assets
                # (copied, or a temp project with a symlink) shares the cache
                parts += [f"{f.name}={_sha_file(f)}" for f in files]
                parts.append("/")
            elif t.is_file():
                parts.append(f"{t.name}={_sha_file(t)}")
        parts = list(dict.fromkeys(parts))
    except OSError:
        return None
    if not parts:
        # nothing found to sign: fine for a real project (its assets/ is just
        # empty), not for a graph with no project dir to look in
        return "nofiles" if proj is not None and proj.is_dir() else None
    return hashlib.sha1("\n".join(parts).encode()).hexdigest()[:16]


class Transpiler:
    def __init__(self, graph: Graph, memo: bool = False):
        self.graph = graph
        self._memo = memo
        # var name -> memo key of the node output it carries (memo mode).
        self._var_key: dict[str, str] = {}
        # node id -> memo key (memo mode) — emitted as __hashes__ for the
        # persistent preview-mesh / view cache in mesh_extractor.
        self.key_of: dict[str, str] = {}
        self.var_of: dict[str, str] = {}
        # (node_id, output-socket name) -> var, for the rare node that emits
        # DISTINCT expressions per output (e.g. CenterOfMass: center + volume).
        self.out_var_of: dict[tuple, str] = {}
        # node id -> why it has no memo key (memo mode): surfaced by execute as
        # `uncacheable`, so a slow graph says WHICH node keeps it from caching.
        self.uncacheable: dict[str, str] = {}
        self._var_node: dict[str, str] = {}
        self._uncache_root: dict[str, str] = {}
        self._counter = 0
        # Source-map instrumentation (off unless run(emit_map=True)).
        self._emit_map = False
        self._span_meta: dict[int, dict] = {}
        # node ids whose output is a list at runtime (static producers + any node
        # that gets fanned out). Filled as nodes are emitted in topological order.
        self._produces_list: set[str] = set()
        # A node is an "extremity" unless its geometry is passed onward to a node
        # that *continues* the geometry (feeds a geometry-class input AND itself
        # produces geometry). Feeding a Panel/inspector (data input) or an Export
        # (no output) doesn't count — those nodes stay visible by default.
        by_id = {n.id: n for n in graph.nodes}
        self._consumed: set[str] = set()
        for c in graph.connections:
            dst = by_id.get(c.to_node)
            if dst is None:
                continue
            ddef = catalog.get(dst.type)
            inp = ddef.input(c.to_socket)
            if inp is None or inp.wire_type not in _PREVIEWABLE:
                continue  # fed into a data/inspector input
            if ddef.outputs and ddef.outputs[0].wire_type in _PREVIEWABLE:
                self._consumed.add(c.from_node)  # geometry genuinely continues
            elif dst.type in _GEOMETRY_CARRIERS:
                # Its output is a `data` wire but the shapes ride on inside it, to
                # be drawn POSED downstream (a Joint into a Mechanism). Auto-drawing
                # them here too leaves a ghost of every body at its rest pose.
                self._consumed.add(c.from_node)

    def _previewed(self, node, ndef: catalog.NodeDef) -> bool:
        """Whether this node draws in the viewport. Per-node eye:
        True/False force it; None (auto) shows only terminal geometry nodes
        (those whose output isn't consumed downstream)."""
        eye = getattr(node, "preview", None)
        previewable = (node.type == "CodeBlock" or
                       (ndef.outputs and ndef.outputs[0].wire_type in _PREVIEWABLE))
        if not previewable:
            # A selector's runtime value IS drawable — a ShapeList of picked
            # edges/faces/vertices — its declared first output just happens to be
            # a `selection` (or `data`) wire, which says how it may be WIRED, not
            # what it holds. Honour an explicit eye on it, but never auto-draw:
            # a real graph is full of wired selectors and highlighting them all
            # unasked would bury the part under its own picks.
            return eye is True and node.type in _SELECT_TYPES
        if eye is True:
            return True
        if eye is False:
            return False
        return node.id not in self._consumed  # auto: terminal only

    def _new_var(self, node_id: str, prefix: str = "__out_") -> str:
        self._counter += 1
        var = f"{prefix}{self._counter}"
        self.var_of[node_id] = var
        self._var_node[var] = node_id
        return var

    def _src_expr(self, fn: str, fs: str) -> str:
        """Expression for an upstream node's OUTPUT SOCKET. Defaults to the node's
        single var; a node that emits per-socket vars (e.g. CenterOfMass: center /
        volume) registers them in out_var_of so each output wire resolves distinctly."""
        return self.out_var_of.get((fn, fs), self.var_of.get(fn, "None"))

    def _input_values(self, node_id: str, ndef: catalog.NodeDef) -> dict[str, str]:
        """Map each input socket -> the source variable expression."""
        feeds = self.graph.inputs_of(node_id)
        out: dict[str, str] = {}
        for sock in ndef.inputs:
            srcs = feeds.get(sock.name, [])
            vars_ = [self._src_expr(fn, fs) for (fn, fs) in srcs]
            if sock.multiple:
                out[sock.name] = ", ".join(vars_)
            else:
                out[sock.name] = vars_[0] if vars_ else "None"
        return out

    def _merge_inputs(self, node_id: str, ndef: catalog.NodeDef,
                      values: dict[str, str]) -> dict[str, str]:
        """Overlay wired inputs onto param values, honouring params-as-inputs.

        An input socket that shares a param's name overrides the widget when
        WIRED and falls back to it when not (§5b). `_input_values` cannot say
        that — it reports "None" for every unwired socket — so merging it blindly
        wipes the widget's value. `_emit_simple` has always had the rule inline;
        the group path did not, and so emitted `Box(None, None, None)` for every
        CHILD of a BuildPart: a group child silently lost all of its parameters
        and the group failed with a constructor TypeError. Both paths merge here
        now, so the rule lives in exactly one place.
        """
        for name, expr in self._input_values(node_id, ndef).items():
            if expr == "None" and ndef.param(name) is not None:
                continue                    # nothing wired: keep the widget value
            values[name] = expr
        return values

    def _param_values(self, node, ndef: catalog.NodeDef) -> dict[str, str]:
        out: dict[str, str] = {}
        for p in ndef.params:
            formatted = format_param(p, node.params.get(p.name, p.default))
            out[p.name] = self._wrap_param(node, p, formatted)
        return out

    def _register_span(self, meta: dict, literal: str) -> str:
        """Wrap a literal in source-map sentinels and remember its metadata."""
        sid = len(self._span_meta)
        self._span_meta[sid] = meta
        return f"{_SP_A}{sid}{_SP_SEP}{literal}{_SP_B}"

    def _wrap_param(self, node, pdef: catalog.Param, formatted: str) -> str:
        """Tag a built-in param's emitted literal so it becomes an editable span.
        Skipped for raw/code params (whole-expression, not a single literal) and
        when not building a map. A wired params-as-input overwrites this value
        before substitution, so its sentinel never reaches the final text — which
        is exactly why wired params get no editable span (the literal isn't there)."""
        if not self._emit_map or pdef.raw or pdef.type not in (
                "float", "int", "bool", "str", "select"):
            return formatted
        return self._register_span({
            "node_id": node.id, "node_type": node.type, "param": pdef.name,
            "kind": pdef.type, "label": pdef.label or pdef.name,
            "value": node.params.get(pdef.name, pdef.default),
            "min": pdef.min, "max": pdef.max, "step": pdef.step,
            "options": list(pdef.options) if pdef.options else None,
        }, formatted)

    @staticmethod
    def _body_outputs(body: list[str]) -> list[str]:
        """Ordered unique top-level assignment targets in a node's body."""
        outs: list[str] = []
        for bl in body:
            m = re.match(r"(__\w+) = ", bl)
            if m and m.group(1) not in outs:
                outs.append(m.group(1))
        return outs

    def _memo_plan(self, node, body: list[str], key_src: str):
        """(key, wrapped) for this node. key=None -> not cacheable (poisons
        downstream); wrapped=False with a key -> lineage stays cacheable but the
        body re-runs every time (display/export side effects)."""
        outs = self._body_outputs(body)
        # Hash the body WITHOUT preview lines, so toggling a node's eye reuses
        # the cached shape (and the mesh cache keeps its key).
        core = [bl for bl in body if not bl.startswith("__previews__[")]
        text = "\n".join(core) + "\n" + key_src
        bad = [m for m in _MEMO_NONDET if m in text]
        if bad and all(m in _MEMO_FILE_READ for m in bad):
            sig = _file_sig(text, getattr(self.graph, "name", None))
            if sig is not None:
                text += f"\n#files:{sig}"      # the files' content is in the key
                bad = []
        if bad:
            self.uncacheable[node.id] = _MEMO_REASON[bad[0]]
            return None, False
        own = {v: f"@o{i}" for i, v in enumerate(outs)}
        poisoned = False
        culprit = []

        def sub(m: re.Match) -> str:
            nonlocal poisoned
            v = m.group(0)
            if v in own:
                return own[v]
            # Node-LOCAL tokens that are not assignment targets: a CodeBlock's
            # function name (its body is hashed via key_src) and a group's
            # builder ctx. Never carry upstream values -> stable placeholders.
            if v.startswith("__codeblock_"):
                return "@fn"
            if v.startswith("__ctx_"):
                return "@ctx"
            k = self._var_key.get(v)
            if k is None:           # upstream not cacheable -> neither are we
                poisoned = True
                culprit.append(self._var_node.get(v) or next(
                    (n for (n, _s), vv in self.out_var_of.items() if vv == v), v))
                return "@x"
            return k

        norm = _MEMO_VAR.sub(sub, text)
        if poisoned:
            root = self._uncache_root.get(culprit[0], culprit[0])
            self._uncache_root[node.id] = root
            why = self.uncacheable.get(root, "")
            self.uncacheable[node.id] = (f"a monte non cacheabile: {root}"
                                         + (f" ({why})" if why and not why.startswith("a monte") else ""))
            return None, False
        key = hashlib.sha1(norm.encode()).hexdigest()[:16]
        for i, v in enumerate(outs):
            self._var_key[v] = f"{key}#{i}"
        self.key_of[node.id] = key
        wrapped = bool(outs) and not any(m in text for m in _MEMO_SIDEFX)
        return key, wrapped

    def _guard(self, lines: list[str], body: list[str], node,
               key_src: str = "", sub_ids: list[str] | None = None,
               err_suffix: str = "") -> None:
        """Wrap a node's statement(s) in try/except so one node's runtime error
        is recorded in __errors__ and doesn't abort the rest of the workflow.
        In memo mode, also wrap the body in a cache lookup: on a hit the node's
        output vars are restored from the persistent store and the body is
        skipped entirely (preview assignments still run), and the node brackets
        itself in _ev() progress events so the editor can light it up live."""
        key = wrapped = None
        if self._memo:
            key, wrapped = self._memo_plan(node, body, key_src)
        lines.append("try:")
        lines.append("    _t0 = _perf()")
        if self._memo:
            lines.append(f"    _ev('s', {node.id!r})")
        if wrapped:
            outs = self._body_outputs(body)
            tail = [bl for bl in body if bl.startswith("__previews__[")]
            core = [bl for bl in body if not bl.startswith("__previews__[")]
            tup = ", ".join(outs) + ("," if len(outs) == 1 else "")
            lines.append(f"    _m = _memo_get({key!r})")
            lines.append("    if _m is None:")
            for bl in core:
                if bl:
                    lines.append("        " + bl)
            lines.append(f"        _memo_put({key!r}, ({tup}))")
            lines.append("    else:")
            lines.append(f"        ({tup}) = _m")
            lines.append(f"        __cached__[{node.id!r}] = True")
            # The body was skipped, so anything nested in it (a group's children)
            # never got to speak for itself. Report it as what it is: cached.
            for sid in (sub_ids or []):
                lines.append(f"        __cached__[{sid!r}] = True")
                lines.append(f"        __timings__[{sid!r}] = 0.0")
                lines.append(f"        _ev('s', {sid!r})")
                lines.append(f"        _ev('e', {sid!r}, 0.0, True)")
            for bl in tail:
                lines.append("    " + bl)
        else:
            for bl in body:
                if bl:
                    lines.append("    " + bl)
        lines.append(f"    __timings__[{node.id!r}] = _perf() - _t0")
        if self._memo:
            lines.append(
                f"    _ev('e', {node.id!r}, __timings__[{node.id!r}], "
                f"__cached__.get({node.id!r}, False))"
            )
        lines.append("except Exception as _e:")
        lines.append(f"    __timings__[{node.id!r}] = _perf() - _t0")
        if self._memo:
            lines.append(
                f"    _ev('e', {node.id!r}, __timings__[{node.id!r}], False, True)"
            )
        var = self.var_of.get(node.id)
        if var:
            lines.append(f"    {var} = None")
        # err_suffix: an expression appended to the message (a CodeBlock's
        # _cb_where(...) -> " (CodeBlock line N)").
        lines.append(f"    __errors__[{node.id!r}] = f\"{{type(_e).__name__}}: {{_e}}\""
                     + (f" + {err_suffix}" if err_suffix else ""))

    def _emit_bypass(self, node, lines: list[str]) -> None:
        """Bypassed node: skip its operation and pass an upstream value straight
        through to its output (Grasshopper/ComfyUI semantics). Prefer an input
        whose wire type matches the first output; else the first connected input.
        A node with no output simply disappears from the program."""
        ndef = catalog.get(node.type)
        if not ndef.outputs:
            return
        var = self._new_var(node.id)
        out_wt = ndef.outputs[0].wire_type
        inputs = self._input_values(node.id, ndef)
        chosen = None
        for sock in ndef.inputs:
            v = inputs.get(sock.name, "None")
            if not v or v == "None":
                continue
            v = v.split(",")[0].strip()  # passthrough takes the first feed
            if sock.wire_type == out_wt:
                chosen = v
                break
            if chosen is None:
                chosen = v
        lines.append(f"{var} = {chosen or 'None'}{_annot(node)}  # bypassed")
        # A bypass is a pure alias: it carries the SAME value as its source, so
        # in memo mode its var inherits the upstream key (lineage continues).
        if self._memo and chosen in self._var_key:
            self._var_key[var] = self._var_key[chosen]
        # Bypassing a node must not silently un-draw it: it still carries a value
        # (its upstream's), so it still answers to the eye. Unguarded, like the
        # alias itself — there is no operation here that could throw.
        if self._previewed(node, ndef):
            lines.append(f"__previews__[{node.id!r}] = {var}")

    def _emit_select(self, node, lines: list[str]) -> None:
        """Sub-shape selector (SelectEdge/Face/Vertex): resolve the picked set
        against the upstream shape at run time via the injected helper."""
        ndef = catalog.get(node.type)
        var = self._new_var(node.id)
        in_name = ndef.inputs[0].name if ndef.inputs else "geometry"
        src = self._input_values(node.id, ndef).get(in_name, "None")
        sel = node.params.get("selection") or {}
        default_kind = {"SelectFace": "face", "SelectVertex": "vertex",
                        "SelectShape": "shape"}.get(node.type, "edge")
        kind = sel.get("kind", default_kind)
        indices = sel.get("indices", []) or []
        sigs = sel.get("sigs", []) or []
        body = [f"{var} = _select_subshapes({src}, {kind!r}, {indices!r}, {sigs!r}, {node.id!r}){_annot(node)}"]
        # The resolved var is a ShapeList of sub-shapes. Its `selection` output is
        # consumed WHOLE (Fillet/… inputs are list_access); its geometry output
        # (edges/faces/points) fans out downstream, so mark it a list-producer.
        self._produces_list.add(node.id)
        # With the eye on, DRAW the picked set — edges as polylines, faces as a
        # mesh, vertices as dots. Seeing what you picked is the whole point of a
        # picker, and until this hook existed the eye on a selector did nothing.
        if self._previewed(node, ndef):
            body.append(f"__previews__[{node.id!r}] = {var}")
        self._guard(lines, body, node)

    def _emit_vectorize(self, node, lines: list[str]) -> None:
        """TraceImage: rebuild wires from the contour artifact FROZEN into the
        node by its ✎ edit-mode. Mirrors _emit_select — the contours + mm/pixel
        scale are inlined as literals and resolved by the injected helper, so no
        image is read at run time and the graph re-runs from fixed data."""
        var = self._new_var(node.id)
        trace = node.params.get("trace") or {}
        contours = trace.get("contours", []) or []
        scale = trace.get("scale", 1.0) or 1.0
        imgh = trace.get("imgH")
        body = [f"{var} = _trace_curves({contours!r}, {scale!r}, {imgh!r}){_annot(node)}"]
        if self._previewed(node, catalog.get(node.type)):
            body.append(f"__previews__[{node.id!r}] = {var}")
        self._guard(lines, body, node)

    def _emit_center(self, node, lines: list[str]) -> None:
        """CenterOfMass: a universal centre + a volume from one shape input, via the
        injected helpers. Special-cased because a node's two outputs otherwise share
        one var — here `center` (a vector) and `volume` (a number) need distinct
        expressions, registered per output socket in out_var_of."""
        ndef = catalog.get(node.type)
        var = self._new_var(node.id)                 # var_of[node] = center (the default)
        src = self._input_values(node.id, ndef).get("shape", "None")
        volvar = var + "_vol"
        lines.append(f"{volvar} = None")             # defined even if the guarded body throws
        body = [f"{var} = _center_of({src}){_annot(node)}",
                f"{volvar} = _volume_of({src})"]
        self.out_var_of[(node.id, "center")] = var
        self.out_var_of[(node.id, "volume")] = volvar
        if self._previewed(node, ndef):          # the centre, drawn as a dot
            body.append(f"__previews__[{node.id!r}] = {var}")
        self._guard(lines, body, node)

    def _emit_orient(self, node, lines: list[str]) -> None:
        """OrientForPrint: one search, two outputs — the oriented mesh and the table
        that says why it won. Same shape as _emit_center: the node's two output
        sockets need distinct expressions, so they are registered in out_var_of. The
        plan is computed ONCE and both outputs read it (scoring 60 poses means 60
        slicings; doing it twice because a Panel is wired in would be daft)."""
        ndef = catalog.get(node.type)
        var = self._new_var(node.id)                 # var_of[node] = the mesh
        vals = self._input_values(node.id, ndef)
        p = self._param_values(node, ndef)          # keeps the editable-literal spans
        args = ", ".join([vals.get("mesh", "None"), vals.get("load", "None"),
                          p["strength"], p["supports"], p["speed"],
                          p["angle"], p["layer"], p["exact_below"]])
        plan, rep = var + "_plan", var + "_rep"
        lines.append(f"{rep} = None")                # defined even if the body throws
        body = [f"{plan} = _orient_plan({args}){_annot(node)}",
                f"{var} = {plan}['mesh']",
                f"{rep} = {plan}['report']"]
        self.out_var_of[(node.id, "result")] = var
        self.out_var_of[(node.id, "report")] = rep
        if self._previewed(node, ndef):          # the ORIENTED mesh, not the input
            body.append(f"__previews__[{node.id!r}] = {var}")
        self._guard(lines, body, node)

    def _emit_windtunnel(self, node, lines: list[str]) -> None:
        """WindTunnel: one solve, two outputs — the streamlines you can see and
        the report that says how far to trust them. Same shape as _emit_orient,
        and for the same reason: solving the flow twice because a Panel happens
        to be wired in would cost twenty seconds for nothing."""
        ndef = catalog.get(node.type)
        var = self._new_var(node.id)                 # var_of[node] = the curves
        vals = self._input_values(node.id, ndef)
        p = self._param_values(node, ndef)
        args = ", ".join([vals.get("shape", "None"), vals.get("wind", "None"),
                          p["quality"], p["medium"], p["seeds"], p["smooth"]])
        plan, rep = var + "_plan", var + "_rep"
        lines.append(f"{rep} = None")                # defined even if the body throws
        body = [f"{plan} = _wind_tunnel({args}){_annot(node)}",
                f"{var} = {plan}['curves']",
                f"{rep} = {plan}['report']"]
        self.out_var_of[(node.id, "streamlines")] = var
        self.out_var_of[(node.id, "report")] = rep
        # A list of curves: downstream fans over them like any other list.
        self._produces_list.add(node.id)
        if self._previewed(node, ndef):
            body.append(f"__previews__[{node.id!r}] = {var}")
        self._guard(lines, body, node)

    def _emit_mechanism(self, node, lines: list[str]) -> None:
        """Mechanism: one solve, three outputs — the posed bodies, the report and
        the overlap at the current t. Same shape as _emit_orient: the kinematics
        and the collision sweep run ONCE however many of the outputs are wired."""
        ndef = catalog.get(node.type)
        var = self._new_var(node.id)                 # var_of[node] = the bodies
        vals = self._merge_inputs(node.id, ndef, self._param_values(node, ndef))
        args = ", ".join([f"[{vals.get('joints', '')}]", vals["t"],
                          vals["duration"], vals["hold"], vals["engage"],
                          vals["check"], vals.get("precision", "0.02"),
                          vals.get("export_pose", "'model'")])
        plan, rep, clash = var + "_plan", var + "_rep", var + "_clash"
        lines.append(f"{rep} = None")                # defined even if the body throws
        lines.append(f"{clash} = None")
        body = [f"{plan} = _mechanism({args}){_annot(node)}",
                f"{var} = {plan}['bodies']",
                f"{rep} = {plan}['report']",
                f"{clash} = {plan}['clash']"]
        self.out_var_of[(node.id, "result")] = var
        self.out_var_of[(node.id, "report")] = rep
        self.out_var_of[(node.id, "clash")] = clash
        # A list of posed bodies: downstream fans over them like any other list,
        # and the preview of a list whose items carry `keys` plans is a Scene.
        self._produces_list.add(node.id)
        if self._previewed(node, ndef):
            body.append(f"__previews__[{node.id!r}] = {var}")
        self._guard(lines, body, node)

    def _emit_codeblock(self, node, lines: list[str]) -> None:
        """A CodeBlock transpiles like TWO connected nodes: a params node and a
        code node. Declared `#@param`s become the function's named ARGUMENTS — so
        the body stays pure user code (the `#@param` declaration lines are dropped
        from it) and every param value appears exactly once, at the call site, as
        an editable literal. The code body itself is exposed as an editable `code`
        input (a span on the function name)."""
        ndef = catalog.get(node.type)
        var = self._new_var(node.id)
        feeds = self.graph.inputs_of(node.id)
        inputs = self._input_values(node.id, ndef)        # the static in_0..in_5
        user_code = node.params.get("code", "result = None")
        overrides = node.params.get("_cb") or {}
        declared = parse_codeblock_params(user_code)
        names = [d["name"] for d in declared]
        fn = f"__codeblock_{self._counter}"

        # Resolve each param's call-site argument. A same-named wired socket drives
        # it (params-as-inputs) and fans the whole block out if it carries a list
        # (Range -> CodeBlock.teeth => one result per value); otherwise it is the
        # effective value (override, else the in-code default) as an editable span.
        fan: dict[str, str] = {}          # name -> list expr fed to _fanout
        call_arg: dict[str, str] = {}     # name -> expr passed as <name>=... at the call
        for d in declared:
            name = d["name"]
            srcs = feeds.get(name, [])
            vars_ = [self._src_expr(fid, fs) for (fid, fs) in srcs]
            if vars_:
                maybe_list = len(vars_) >= 2 or any(
                    fid in self._produces_list for (fid, _fs) in srcs)
                if maybe_list:
                    fan[name] = f"[{', '.join(vars_)}]" if len(vars_) >= 2 else vars_[0]
                    call_arg[name] = name        # bound by the _fanout lambda
                else:
                    call_arg[name] = vars_[0]
            else:
                value = overrides.get(name, d["default"])
                literal = _cb_literal(value, d["type"])
                if self._emit_map:
                    literal = self._register_span({
                        "node_id": node.id, "node_type": node.type,
                        "param": "_cb." + name, "kind": d["type"], "label": name,
                        "value": value, "min": d["min"], "max": d["max"],
                        "step": d["step"], "options": d["options"],
                    }, literal)
                call_arg[name] = literal

        # def <fn>(in_0..in_5, <params...>):  — the function name doubles as the
        # editable `code` span (click it in the code view to edit the whole body).
        fn_tok = fn
        if self._emit_map:
            fn_tok = self._register_span({
                "node_id": node.id, "node_type": node.type, "param": "code",
                "kind": "code", "label": "code", "value": user_code,
                "min": None, "max": None, "step": None, "options": None,
            }, fn)
        sig = [s.name for s in ndef.inputs] + names
        outs = parse_codeblock_outputs(user_code)
        out_names = tuple(o["name"] for o in outs)
        ret = f"_cb_pack(locals(), {out_names!r})" if outs else "result"
        # #@param declaration lines are dropped (they are now arguments);
        # `orig` remembers where every emitted line came from.
        body_lines, orig = _codeblock_body(user_code)
        lines.append(f"def {fn_tok}({', '.join(sig)}):")
        bad = check_codeblock(user_code)
        if bad is not None:
            # A SyntaxError in ONE block must not take the whole program down
            # (it used to: the def sits outside every guard, so compiling _run.py
            # failed, node_errors came back {} and the traceback said "_run.py
            # line 4939"). The block becomes a stub that raises at call time,
            # inside its guard, so it lands in __errors__[node] carrying the
            # line/col the user wrote — and every other node still runs.
            where = f"line {bad['line']}" + (f", col {bad['col']}" if bad["col"] else "")
            msg = f"{bad['message']} (CodeBlock {where})"
            lines.append(f"    raise SyntaxError({msg!r})")
            body_lines, orig = [], []
        lmap = None
        if bad is None and self._memo and not fan and not self._emit_map:
            body_lines, lmap = self._cb_section_memo(node, user_code, body_lines, orig,
                                                     names, call_arg, ndef, inputs)
        if bad is None:
            for raw in body_lines:
                lines.append("    " + raw)
            if not body_lines:
                lines.append("    pass")
            lines.append(f"    return {ret}")

        in_kw = ", ".join(f"{s.name}={inputs.get(s.name, 'None')}" for s in ndef.inputs)
        param_kw = "".join(f", {n}={call_arg[n]}" for n in names)
        if fan:
            lam = f"lambda {', '.join(fan)}: {fn}({in_kw}{param_kw})"
            kw = "{" + ", ".join(f"{n!r}: {v}" for n, v in fan.items()) + "}"
            call = f"_fanout({lam}, {kw})"
            self._produces_list.add(node.id)   # fanned -> output is a list
        else:
            call = f"{fn}({in_kw}{param_kw})"

        body = [f"{var} = {call}{_annot(node)}"]
        preview = var
        if outs:
            # Named outputs: each socket gets its own var, picked from the
            # returned {socket: value} (a list of them when fanned). `result`
            # stays socket 0. Pre-bound to None so a failing block leaves None
            # downstream, never an unbound name.
            geo = []
            types = {o["name"]: o["type"] for o in outs}
            for sock in ("result",) + out_names:
                self._counter += 1
                ov = f"__out_{self._counter}"
                lines.append(f"{ov} = None")
                body.append(f"{ov} = _cb_pick({var}, {sock!r})")
                self.out_var_of[(node.id, sock)] = ov
                if types.get(sock) in _PREVIEWABLE:
                    geo.append(ov)
            if geo:                     # draw the geometry sockets, not the dict
                preview = f"[{', '.join(geo)}]"
        if self._previewed(node, ndef):
            body.append(f"__previews__[{node.id!r}] = {preview}")
        # The def lines live outside the guarded body: hash the user code too,
        # so editing the block's code invalidates its cache entry.
        if lmap is not None:
            where = f"_cb_where(_e, {fn!r}, (), {len(body_lines)}, {tuple(lmap)!r})"
        else:
            where = f"_cb_where(_e, {fn!r}, {_dropped_lines(orig)!r}, {len(body_lines)})"
        self._guard(lines, body, node, key_src=user_code, err_suffix=where)

    def _cb_token(self, expr: str):
        """A stable identity for a CodeBlock argument's value: the literal
        itself, or — for a wired value — the memo keys of the vars it reads
        (None when one of them has no key)."""
        bad = False

        def sub(m):
            nonlocal bad
            k = self._var_key.get(m.group(0))
            if k is None:
                bad = True
                return "@x"
            return k
        out = _MEMO_VAR.sub(sub, expr)
        return None if bad else out

    def _cb_section_memo(self, node, user_code, body_lines, orig, names, call_arg,
                         ndef, inputs):
        """(body, line map | None): the block's body with each section range
        behind its own memo entry (cad_nodes/cbmemo.py) — or unchanged."""
        from . import cbmemo
        if not cbmemo.enabled(user_code):
            return body_lines, None
        extra = ""
        if any(m in user_code for m in _MEMO_FILE_READ):
            sig = _file_sig(user_code, getattr(self.graph, "name", None))
            if sig is None:
                return body_lines, None
            extra = "files:" + sig
        tokens = {s.name: self._cb_token(inputs.get(s.name, "None")) for s in ndef.inputs}
        tokens.update({n: self._cb_token(call_arg[n]) for n in names})
        try:
            chunks = cbmemo.plan(body_lines, user_code, tokens, extra)
        except Exception:  # noqa: BLE001 — an analysis bug must never break a run
            return body_lines, None
        if not chunks or not any(c["wrap"] for c in chunks):
            return body_lines, None
        return cbmemo.rewrite(body_lines, orig, chunks)

    def _cast(self, src, sock, var: str) -> str:
        """Auto-apply a boundary cast when the effective upstream type needs one to
        match this input's type (e.g. a curve into a sketch input -> _face(var)).
        Skipped for `raw` sockets (the node coerces by itself) and identity edges.
        The registry of casts lives in cad_nodes/casts.py."""
        if getattr(sock, "raw", False):
            return var
        eff = self.graph.effective_output_type(src[0], src[1])
        helper = catalog.cast_helper(eff, sock.wire_type)
        return f"{helper}({var})" if helper else var

    def _emit_simple(self, node, lines: list[str]) -> None:
        ndef = catalog.get(node.type)
        feeds = self.graph.inputs_of(node.id)

        # Classify each input. Item-access inputs that may carry a list at run
        # time (>=2 connections, or fed by a list-producing node) FAN OUT: they
        # become lambda parameters and _fanout maps the node over the items.
        subs = self._param_values(node, ndef)
        subs["node_id"] = node.id
        fan: dict[str, str] = {}  # input name -> value expr passed to _fanout
        for sock in ndef.inputs:
            srcs = feeds.get(sock.name, [])
            vars_ = [self._src_expr(fn, fs) for (fn, fs) in srcs]
            if sock.multiple:                       # collector: whole list
                subs[sock.name] = ", ".join(vars_)
            elif sock.list_access:                  # consumes the list as-is
                if vars_:
                    subs[sock.name] = vars_[0]
                elif ndef.param(sock.name) is None:  # else: the same-named param
                    subs[sock.name] = "None"
            elif not vars_:
                # Unconnected: fall back to a same-named param (params-as-inputs —
                # wire the socket to override/drive the widget), else None.
                if ndef.param(sock.name) is None:
                    subs[sock.name] = "None"
            else:
                maybe_list = len(vars_) >= 2 or any(
                    fn in self._produces_list for (fn, _fs) in srcs)
                if maybe_list:
                    fan[sock.name] = f"[{', '.join(vars_)}]" if len(vars_) >= 2 else vars_[0]
                    subs[sock.name] = sock.name     # bound by the lambda
                else:
                    subs[sock.name] = self._cast(srcs[0], sock, vars_[0])

        # Drop with `collide`: the shapes wired into the node are ONE scene, not
        # a fan — hand the whole list to the runtime (which stacks them against
        # each other) and mark the output a list so downstream still fans.
        # A wired `container` (the immovable bowl/tray) means the same thing: the
        # parts fall INTO one thing, so they are one scene whatever the toggle says.
        if node.type == "Drop":
            if "container" in fan:                  # several statics = one rig
                subs["container"] = fan.pop("container")
            # Which node DREW the container. Only the emitter knows — the runtime
            # sees a shape, not a graph — and the viewer needs it to give the bowl
            # its own colour and finish instead of the falling parts' (§5d-bis).
            subs["container_ids"] = repr([fn for (fn, _fs)
                                          in feeds.get("container", [])])
            subs["shape_ids"] = repr([fn for (fn, _fs) in feeds.get("shape", [])])
            # A wind or a non-vacuum medium means a solver run, exactly as a
            # container does: the analytic path cannot apply a force, so the
            # shapes have to become one scene rather than a fan.
            scene = (subs.get("collide") == "True"
                     or subs.get("container") not in (None, "None")
                     or subs.get("wind") not in (None, "None")
                     or subs.get("medium") not in (None, "None", "'vacuum'"))
            if scene and "shape" in fan:
                subs["shape"] = fan.pop("shape")
                self._produces_list.add(node.id)

        # Joint: which node DREW each shape of the body, for the same reason as a
        # Drop's container — the viewer gives each piece of the Mechanism's scene
        # its own colour and finish from it (body.owner).
        if node.type in ("Coupling", "Contact", "Follower"):
            subs["joint_name"] = repr(getattr(node, "title", None) or node.id)
        if node.type == "Joint":
            subs["shape_ids"] = repr([fn for (fn, _fs) in feeds.get("shape", [])])
            subs["joint_name"] = repr(getattr(node, "title", None) or node.id)

        # `about="group"` while the shape input fans out: every item must pivot
        # about the ONE collective centre, or each piece spins about itself —
        # hoist the centre out of the per-item lambda. Unfanned there is nothing
        # to do: _rotate sees the whole value and its bbox IS the group box.
        hoist = None
        if (subs.get("about") == "'group'" and "shape" in fan
                and subs.get("pivot") in (None, "None")):
            self._counter += 1
            pv = f"__pivot_{self._counter}"
            hoist = f"{pv} = _pivot_of({fan['shape']})"
            subs["pivot"] = pv

        # Grasshopper nodes match data BRANCH by branch: a list of lists is a
        # tree (one branch per sub-list — what a fanned upstream produces), and a
        # list-access input then runs once per branch, as GH does with a grafted
        # input (Average of each Voronoi cell's corners, not of all of them).
        # Their wired list-access inputs become lambda parameters too and the
        # whole call goes through _gh_fanout (cad_nodes/gh/runtime.py).
        gh_lists: dict[str, str] = {}
        # Every node an import brought in from a .gh (stamped params._gh) follows
        # these rules too, core nodes included: in a GH graph a list of lists IS
        # a tree, and a noodle Move fanning over a tree's branches would hand a
        # whole branch to a single move. Native graphs never carry _gh.
        gh_rules = ndef.category == "grasshopper" or "_gh" in (node.params or {})
        if gh_rules:
            # ...and every wired item input may carry a list decided only at RUN
            # time (a CodeBlock returning several curves is not a static list
            # producer): route them all through the fan-out, which fans only
            # what really is a list and calls once otherwise.
            for sock in ndef.inputs:
                if (not sock.multiple and not sock.list_access and feeds.get(sock.name)
                        and sock.name not in fan and len(feeds[sock.name]) == 1):
                    fan[sock.name] = subs[sock.name]
                    subs[sock.name] = sock.name
            for sock in ndef.inputs:
                if sock.list_access and not sock.multiple and feeds.get(sock.name):
                    gh_lists[sock.name] = subs[sock.name]
                    subs[sock.name] = sock.name

        template = ndef.code_template.get("algebra")
        if template is None:
            raise ValueError(f"Node {node.type} has no algebra template")
        expr = _substitute(template, subs)

        # Optional `origin` input positions the result; it is item-access too, so
        # it may be a lambda-bound name (fanned) or a direct value.
        origin = subs.get("origin")
        if origin and origin != "None":
            expr = f"_at({expr}, {origin})"

        if gh_lists:
            lam = f"lambda {', '.join(list(fan) + list(gh_lists))}: {expr}"
            kw = "{" + ", ".join(f"{n!r}: {v}" for n, v in fan.items()) + "}"
            lk = "{" + ", ".join(f"{n!r}: {v}" for n, v in gh_lists.items()) + "}"
            expr = f"_gh_fanout({lam}, {kw}, {lk})"
            self._produces_list.add(node.id)
        elif fan and gh_rules:
            lam = f"lambda {', '.join(fan)}: {expr}"
            kw = "{" + ", ".join(f"{n!r}: {v}" for n, v in fan.items()) + "}"
            expr = f"_gh_fanout({lam}, {kw}, {{}})"
            self._produces_list.add(node.id)
        elif fan:
            lam = f"lambda {', '.join(fan)}: {expr}"
            kw = "{" + ", ".join(f"{n!r}: {v}" for n, v in fan.items()) + "}"
            expr = f"_fanout({lam}, {kw})"
            self._produces_list.add(node.id)        # fanned -> output is a list
        elif node.type in _LIST_PRODUCERS:
            self._produces_list.add(node.id)

        if ndef.outputs:
            var = self._new_var(node.id)
            body = ([hoist] if hoist else []) + [f"{var} = {expr}{_annot(node)}"]
            preview = var
            if ndef.multi_out:
                # The helper returns {socket: value} (a list of them when fanned):
                # each output socket gets its own var, as a CodeBlock's #@out do.
                # Pre-bound to None so a failing node leaves None downstream.
                geo = []
                for sock in ndef.outputs:
                    self._counter += 1
                    ov = f"__out_{self._counter}"
                    lines.append(f"{ov} = None")
                    body.append(f"{ov} = _cb_pick({var}, {sock.name!r})")
                    self.out_var_of[(node.id, sock.name)] = ov
                    if sock.wire_type in _PREVIEWABLE:
                        geo.append(ov)
                preview = geo[0] if len(geo) == 1 else f"[{', '.join(geo)}]" if geo else "None"
            if gh_rules and preview != "None":
                preview = f"_flatten({preview})"     # a GH tree draws as its items
            if self._previewed(node, ndef):
                body.append(f"__previews__[{node.id!r}] = {preview}")
            self._guard(lines, body, node)
        else:  # export / sink statement
            self._guard(lines, [f"{expr}{_annot(node)}"], node)

    def _emit_group(self, node, lines: list[str], indent: str = "") -> None:
        ndef = catalog.get(node.type)
        self._counter += 1
        ctx = f"__ctx_{self._counter}"
        var = f"__out_{self._counter}"
        self.var_of[node.id] = var
        values = self._merge_inputs(node.id, ndef, self._param_values(node, ndef))
        values["ctx"] = ctx
        header = _substitute(ndef.code_template["builder"], values)

        # Build the block at relative indent; _guard shifts it under try/except.
        body = [header + _annot(node)]
        children = self.graph.children_of(node.id)
        child_order = toposort([c.id for c in children],
                               [(c.from_node, c.to_node) for c in self.graph.connections
                                if c.from_node in {x.id for x in children}
                                and c.to_node in {x.id for x in children}])
        for cid in child_order:
            child = self.graph.node(cid)
            cdef = catalog.get(child.type)
            cvals = self._merge_inputs(child.id, cdef, self._param_values(child, cdef))
            cvals.setdefault("node_id", child.id)
            tmpl = cdef.code_template.get("builder") or cdef.code_template.get("algebra", "")
            stmt = _substitute(tmpl, cvals) + _annot(child)
            if not self._memo:
                body.append("    " + stmt)
                continue
            # A child is substituted INLINE into the parent's `with` block, so it
            # cannot be _guard()ed on its own — and for a long time that meant it
            # reported nothing at all: a BuildPart of twenty nodes lit ONE glow and
            # the twenty stayed dark for the whole run, however long they took.
            # They bracket themselves instead.
            #
            # The inner try/except only REPORTS: it re-raises, so a failing child
            # still fails its group exactly as before. Without it the exception
            # would unwind straight past the child's 's' event to the group's
            # handler, leaving that node breathing amber to the end of the run —
            # the same lie that an un-closed span always tells.
            body.append(f"    _ev('s', {cid!r})")
            body.append("    _tc = _perf()")
            body.append("    try:")
            body.append("        " + stmt)
            body.append("    except Exception:")
            body.append(f"        __timings__[{cid!r}] = _perf() - _tc")
            body.append(f"        _ev('e', {cid!r}, __timings__[{cid!r}], False, True)")
            body.append("        raise")
            body.append(f"    __timings__[{cid!r}] = _perf() - _tc")
            body.append(f"    _ev('e', {cid!r}, __timings__[{cid!r}], False)")
        if not children:
            body.append("    pass")

        attr = {"part": "part", "sketch": "sketch", "line": "line"}.get(ndef.group_kind, "part")
        body.append(f"{var} = {ctx}.{attr}{_annot(node)}")
        if self._previewed(node, ndef):
            body.append(f"__previews__[{node.id!r}] = {var}")
        # On a cache hit the whole block is skipped, children included — so tell
        # _guard who they are and it reports them cached too. Otherwise a group's
        # children would light up on a cold run and go dark on every warm one,
        # which looks exactly like the glow failing at random.
        self._guard(lines, body, node, sub_ids=list(child_order))

    def _pick_result(self, order: list[str]) -> str | None:
        # A connection into a pure sink (a node with no outputs — every Export
        # node) does NOT "consume" the shape: the upstream node is still the
        # meaningful end of the chain. Otherwise wiring geometry into an Export
        # node hides it from the preview/quick-export, which then falls back to
        # some dangling node (e.g. an unconnected Import). See feedback
        # 20260707-231423 ("export step non va piu").
        def _has_outputs(nid: str) -> bool:
            try:
                return bool(catalog.get(self.graph.node(nid).type).outputs)
            except Exception:
                return True
        used_as_source = {c.from_node for c in self.graph.connections
                          if _has_outputs(c.to_node)}
        geometry_like = {catalog.WIRE_SOLID, catalog.WIRE_SURFACE, catalog.WIRE_MESH}
        candidates = []
        for nid in order:
            if nid not in self.var_of:
                continue
            ndef = catalog.get(self.graph.node(nid).type)
            if ndef.outputs and ndef.outputs[0].wire_type in geometry_like:
                candidates.append(nid)
        sinks = [n for n in candidates if n not in used_as_source]
        chosen = (sinks or candidates)
        if chosen:
            return self.var_of[chosen[-1]]
        # fallback: the last variable actually produced (skip nodes that emit no
        # var — Note annotations, export sinks — which can sit last in topo order)
        for nid in reversed(order):
            if nid in self.var_of:
                return self.var_of[nid]
        return None

    def _extract_spans(self, text: str) -> tuple[str, list[dict]]:
        """Strip the source-map sentinels from `text`, returning the clean source
        and a list of param spans with their (row, col0, col1) in that clean text.
        Rows/cols are 0-based to match Ace editor coordinates."""
        clean: list[str] = []
        spans: list[dict] = []
        row = col = i = 0
        n = len(text)
        while i < n:
            ch = text[i]
            if ch == _SP_A:
                m = _SP_RE.match(text, i)
                if m:
                    sid, literal = int(m.group(1)), m.group(2)
                    clean.append(literal)
                    meta = dict(self._span_meta.get(sid, {}))
                    meta.update(row=row, col0=col, col1=col + len(literal))
                    spans.append(meta)
                    col += len(literal)
                    i = m.end()
                    continue
            clean.append(ch)
            if ch == "\n":
                row += 1
                col = 0
            else:
                col += 1
            i += 1
        return "".join(clean), spans

    def run(self, emit_map: bool = False):
        """Transpile the graph. With emit_map, return (source, param_spans) where
        each span maps a code location back to a node param for inline editing."""
        self._emit_map = emit_map
        warnings = self.graph.validate()
        order = toposort([n.id for n in self.graph.nodes], self.graph.edges())

        body: list[str] = []
        for nid in order:
            node = self.graph.node(nid)
            if node.parent is not None:
                continue  # emitted inside its group
            if node.type in ("Note", "RefImage"):
                continue  # editor-only (annotation / viewport reference) — never emitted
            if getattr(node, "bypassed", False):
                self._emit_bypass(node, body)
                continue
            ndef = catalog.get(node.type)
            if ndef.is_group:
                self._emit_group(node, body)
            elif node.type == "CodeBlock":
                self._emit_codeblock(node, body)
            elif node.type in _SELECT_TYPES:
                self._emit_select(node, body)
            elif node.type == "TraceImage":
                self._emit_vectorize(node, body)
            elif node.type == "CenterOfMass":
                self._emit_center(node, body)
            elif node.type == "OrientForPrint":
                self._emit_orient(node, body)
            elif node.type == "WindTunnel":
                self._emit_windtunnel(node, body)
            elif node.type == "Mechanism":
                self._emit_mechanism(node, body)
            else:
                self._emit_simple(node, body)

        result_var = self._pick_result(order)

        out = [PREAMBLE, "", "# --- nodes ---"]
        if warnings:
            out.append("# warnings: " + "; ".join(warnings))
        out.extend(body)
        out.append("")
        out.append("# --- result for preview ---")
        out.append(f"__result__ = {result_var}" if result_var else "__result__ = None")
        if self._memo and self.key_of:
            hashes = dict(self.key_of)
            result_nid = next((nid for nid, v in self.var_of.items()
                               if v == result_var), None)
            if result_nid in hashes:
                hashes["__result__"] = hashes[result_nid]
            out.append("# node content keys -> persistent mesh/view cache")
            out.append(f"__hashes__.update({hashes!r})")
        text = "\n".join(out) + "\n"
        if emit_map:
            return self._extract_spans(text)
        return text


def transpile(graph: Graph, memo: bool = False) -> str:
    """Convenience: transpile a Graph to build123d source. memo=True (the
    execute path) wraps each cacheable node in a persistent-store lookup so a
    warm worker re-runs only what changed; the default output stays clean for
    the /ui code view."""
    return Transpiler(graph, memo=memo).run()


def transpile_with_map(graph: Graph) -> tuple[str, list[dict]]:
    """Transpile + a param<->code source map (see Transpiler._extract_spans)."""
    return Transpiler(graph).run(emit_map=True)
