"""Export PIECES with checks — runs INSIDE the execution worker (like bake.py).

`api.export_pieces` (POST /api/graph/{g}/export/pieces, MCP cad_export_pieces,
and cad_export / cad_export_all through it) hands the worker a list of
`(node, output, title, value)` and gets back one file per BODY:

- a CodeBlock's named outputs are separate pieces (`codeblock_1.vite_testa`);
- a value with several disconnected bodies (a Compound of solids, a mesh made
  of islands, a list) is split into `<name>_1`, `<name>_2`…; past
  `split_max` bodies (a logo, a line of text) it stays ONE file and the
  manifest says how many bodies it holds;
- every body is checked (`body_checks`): is_valid / solids for a B-Rep; for the
  triangles actually written: watertight, open (boundary) edges, non-manifold
  edges, degenerate triangles, volume, bbox. Then the pairs whose bboxes
  overlap are intersected (`interference`).

The same checks run without writing files (`outdir=None`) for a snapshot.
Checks of an unchanged node are kept in the memo store (keyed by the node's
content key), so a second export or snapshot does not redo them.
"""
from __future__ import annotations

import json
import math
import re
import time
from pathlib import Path

from .mesh_extractor import _is_mesh, _is_point

INTERFERENCE_PAIRS_MAX = 60
INTERFERENCE_BUDGET_S = 40.0
INTERFERENCE_MIN_VOL = 1e-3          # mm³: below this two bodies only touch


def _slug(text, fallback: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", str(text or "")).strip("-._")
    return (s or fallback)[:48]


def _r(v, nd=3):
    if isinstance(v, float):
        if math.isnan(v) or math.isinf(v):
            return None
        v = round(v, nd)
        return 0.0 if v == 0 else v
    if isinstance(v, (list, tuple)):
        return [_r(x, nd) for x in v]
    if isinstance(v, dict):
        return {k: _r(x, nd) for k, x in v.items()}
    return v


def _flatten(value, out):
    if isinstance(value, (list, tuple)):
        for v in value:
            _flatten(v, out)
    elif value is not None:
        out.append(value)
    return out


# --- bodies ------------------------------------------------------------------
def bodies_of(value) -> list[tuple[str, object]]:
    """[(kind, body)]: kind 'brep' (a build123d Solid, or a non-solid shape as
    is) or 'mesh' (a trimesh.Trimesh island). Points are dropped."""
    out = []
    for v in _flatten(value, []):
        if _is_point(v):
            continue
        if _is_mesh(v):
            tm = v.tm
            try:
                parts = tm.split(only_watertight=False)
            except Exception:
                parts = [tm]
            parts = [p for p in parts if len(p.faces)] or [tm]
            out += [("mesh", p) for p in parts]
            continue
        try:
            solids = list(v.solids())
        except Exception:
            solids = []
        if solids:
            out += [("brep", s) for s in solids]
        else:
            out.append(("brep", v))
    return out


CONTACT_TOL = 0.05     # mm: bodies closer than this are ONE piece (not fused, still one print)


def _bb(kind, body):
    try:
        if kind == "mesh":
            b = body.bounds
            return [list(map(float, b[0])), list(map(float, b[1]))]
        bb = body.bounding_box()
        return [[bb.min.X, bb.min.Y, bb.min.Z], [bb.max.X, bb.max.Y, bb.max.Z]]
    except Exception:
        return None


def pieces_of(bodies: list) -> list[list]:
    """Group bodies that touch or overlap: a thread modelled as several solids
    that are not fused is ONE piece; detached bodies are separate pieces.
    B-Rep pairs whose (padded) bboxes overlap are confirmed with distance_to;
    mesh islands whose bboxes overlap are taken as touching."""
    n = len(bodies)
    if n <= 1:
        return [bodies]
    boxes = [_bb(*b) for b in bodies]
    parent = list(range(n))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    t0 = time.time()
    for i in range(n):
        for j in range(i + 1, n):
            if find(i) == find(j):
                continue
            a, b = boxes[i], boxes[j]
            if a is None or b is None:
                continue
            if not all(a[0][k] <= b[1][k] + CONTACT_TOL and b[0][k] <= a[1][k] + CONTACT_TOL
                       for k in range(3)):
                continue
            touch = True
            if bodies[i][0] == "brep" and bodies[j][0] == "brep" and time.time() - t0 < 20:
                try:
                    touch = bodies[i][1].distance_to(bodies[j][1]) <= CONTACT_TOL
                except Exception:
                    touch = True
            if touch:
                parent[find(i)] = find(j)
    groups: dict = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(bodies[i])
    return list(groups.values())


def _mesh_of(kind, body):
    """The triangles of one body as a trimesh (vertices welded)."""
    import trimesh
    if kind == "mesh":
        return body
    try:                 # fine enough to judge closure, not a print-quality mesh
        bb = body.bounding_box()
        tol = max(0.01, 0.0005 * (bb.size.X ** 2 + bb.size.Y ** 2 + bb.size.Z ** 2) ** 0.5)
    except Exception:
        tol = 0.05
    verts, tris = body.tessellate(tol, 0.2)
    return trimesh.Trimesh(vertices=[[p.X, p.Y, p.Z] for p in verts],
                           faces=[list(t) for t in tris], process=True)


def mesh_health(tm) -> dict:
    """The mesh checks (the same numbers _mesh_inspect prints): watertight,
    open (boundary) edges, non-manifold edges, degenerate triangles, bodies."""
    import numpy as np
    out = {"triangles": int(len(tm.faces)), "watertight": bool(tm.is_watertight)}
    try:
        e = tm.edges_sorted
        _u, c = np.unique(e, axis=0, return_counts=True)
        out["open_edges"] = int((c == 1).sum())
        out["nonmanifold_edges"] = int((c > 2).sum())
    except Exception:
        out["open_edges"] = out["nonmanifold_edges"] = -1
    try:
        out["degenerate_triangles"] = int((tm.area_faces < 1e-10).sum())
    except Exception:
        out["degenerate_triangles"] = -1
    try:
        out["mesh_bodies"] = len(tm.split(only_watertight=False))
    except Exception:
        out["mesh_bodies"] = 1
    try:
        out["mesh_volume"] = float(tm.volume) if tm.is_watertight else None
    except Exception:
        out["mesh_volume"] = None
    return out


def body_checks(kind, body, tm=None) -> tuple[dict, list, float | None]:
    """(checks, bbox [[x0,y0,z0],[x1,y1,z1]], volume) of one body."""
    chk: dict = {}
    bbox = vol = None
    if kind == "brep":
        try:
            chk["is_valid"] = bool(body.is_valid)
        except Exception as e:
            chk["is_valid"] = False
            chk["error"] = f"{type(e).__name__}: {e}"[:200]
        try:
            chk["solids"] = len(body.solids())
        except Exception:
            chk["solids"] = 0
        try:
            vol = float(body.volume)
        except Exception:
            vol = None
        try:
            bb = body.bounding_box()
            bbox = [[bb.min.X, bb.min.Y, bb.min.Z], [bb.max.X, bb.max.Y, bb.max.Z]]
        except Exception:
            bbox = None
    if tm is None:
        try:
            tm = _mesh_of(kind, body)
        except Exception as e:
            chk["mesh_error"] = f"{type(e).__name__}: {e}"[:200]
    if tm is not None and len(tm.faces):
        chk.update(mesh_health(tm))
        if bbox is None:
            b = tm.bounds
            bbox = [list(map(float, b[0])), list(map(float, b[1]))]
        if vol is None:
            vol = chk.get("mesh_volume")
    return chk, bbox, vol


def problems(chk: dict) -> list[str]:
    """Human words for what is wrong with a body's checks ([] = fine)."""
    p = []
    if chk.get("is_valid") is False:
        p.append("B-Rep non valido")
    if chk.get("watertight") is False:
        p.append("mesh non chiusa")
    if chk.get("open_edges", 0) > 0:
        p.append(f"{chk['open_edges']} bordi aperti")
    if chk.get("nonmanifold_edges", 0) > 0:
        p.append(f"{chk['nonmanifold_edges']} spigoli non-manifold")
    if chk.get("degenerate_triangles", 0) > 0:
        p.append(f"{chk['degenerate_triangles']} triangoli degeneri")
    if chk.get("mesh_error"):
        p.append("tassellazione fallita")
    return p


# --- interference ------------------------------------------------------------
def _overlap(a, b, eps=1e-6) -> bool:
    return all(a[0][i] < b[1][i] - eps and b[0][i] < a[1][i] - eps for i in range(3))


def _inter_volume(x, y) -> float | None:
    """Intersection volume of two bodies: exact when both are B-Rep, else on the
    meshes with manifold3d (both must be closed)."""
    (ka, a, ta), (kb, b, tb) = x, y
    import numpy as np
    try:
        import manifold3d as mf
    except Exception:
        mf = None
    if mf is None or ta is None or tb is None or not (ta.is_watertight and tb.is_watertight):
        if ka == "brep" and kb == "brep":   # exact but slow: only when the meshes can't say
            try:
                inter = a & b
                if isinstance(inter, list):
                    inter = inter[0] if inter else None
                return float(inter.volume) if inter is not None else 0.0
            except Exception:
                return None
        return None

    def man(t):
        return mf.Manifold(mf.Mesh(vert_properties=np.asarray(t.vertices, dtype=np.float32),
                                   tri_verts=np.asarray(t.faces, dtype=np.uint32)))
    try:
        return float((man(ta) ^ man(tb)).volume())
    except Exception:
        return None


def interference(items: list[dict], budget: float = INTERFERENCE_BUDGET_S,
                 memo=None) -> tuple[list, dict]:
    """[{a, b, volume}] for the pairs of bodies that overlap, + stats. Only the
    pairs whose bboxes overlap are intersected, within a time budget; a pair of
    unchanged bodies is answered from the memo store."""
    t0 = time.time()
    pairs = [(i, j) for i in range(len(items)) for j in range(i + 1, len(items))
             if items[i].get("bbox") and items[j].get("bbox")
             and _overlap(items[i]["bbox"], items[j]["bbox"])]
    out, done, skipped = [], 0, 0
    for i, j in pairs:
        pk = None
        if memo is not None and items[i].get("ck") and items[j].get("ck"):
            pk = "pint:" + "|".join(sorted([items[i]["ck"], items[j]["ck"]]))
        if pk is not None and pk in memo:
            v = memo[pk]
        elif done >= INTERFERENCE_PAIRS_MAX or time.time() - t0 > budget:
            skipped += 1
            continue
        else:
            v = _inter_volume(items[i]["_b"], items[j]["_b"])
            done += 1
            if pk is not None:
                memo[pk] = v
        if v is None:
            out.append({"a": items[i]["name"], "b": items[j]["name"], "volume": None,
                        "note": "non misurabile (mesh non chiusa)"})
        elif v > INTERFERENCE_MIN_VOL:
            out.append({"a": items[i]["name"], "b": items[j]["name"], "volume": _r(v)})
    return out, {"bbox_pairs": len(pairs), "checked": done, "skipped": skipped,
                 "s": round(time.time() - t0, 2)}


# --- files -------------------------------------------------------------------
_3MF_TYPES = ('<?xml version="1.0" encoding="UTF-8"?>\n'
              '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
              '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
              '<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>'
              '</Types>')
_3MF_RELS = ('<?xml version="1.0" encoding="UTF-8"?>\n'
             '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
             '<Relationship Target="/3D/3dmodel.model" Id="rel0" '
             'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>'
             '</Relationships>')


def write_3mf(tm, path, name: str = "piece") -> None:
    """A minimal 3MF (one object, millimetres) without lxml — the image has no
    lxml, which trimesh's 3MF exporter needs."""
    import zipfile
    from xml.sax.saxutils import quoteattr
    v = "".join(f'<vertex x="{x:.6g}" y="{y:.6g}" z="{z:.6g}"/>' for x, y, z in tm.vertices)
    t = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in tm.faces)
    model = ('<?xml version="1.0" encoding="UTF-8"?>\n'
             '<model unit="millimeter" xml:lang="en-US" '
             'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
             f'<resources><object id="1" type="model" name={quoteattr(name)}>'
             f'<mesh><vertices>{v}</vertices><triangles>{t}</triangles></mesh>'
             '</object></resources><build><item objectid="1"/></build></model>')
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", _3MF_TYPES)
        z.writestr("_rels/.rels", _3MF_RELS)
        z.writestr("3D/3dmodel.model", model)

def _write(kind, body, tm, base: Path, fmt: str) -> tuple[str | None, str | None, object]:
    """(file name, skipped reason, trimesh of what was written)."""
    if fmt == "step":
        if kind != "brep":
            return None, "mesh — niente B-Rep per lo STEP (usa stl o 3mf)", tm
        from build123d import Compound, export_step
        p = base.with_suffix(".step")
        shp = body if getattr(body, "parent", None) is None else Compound([body])
        export_step(shp, str(p))
        return p.name, None, tm
    if fmt == "stl":
        p = base.with_suffix(".stl")
        if kind == "brep":
            from build123d import export_stl
            export_stl(body, str(p))
            try:
                import trimesh
                tm = trimesh.load(str(p), force="mesh")   # the triangles really written
            except Exception:
                pass
        else:
            tm.export(str(p))
        return p.name, None, tm
    if fmt == "3mf":
        p = base.with_suffix(".3mf")
        if tm is None:
            tm = _mesh_of(kind, body)
        write_3mf(tm, str(p), base.name)
        return p.name, None, tm
    raise ValueError(f"formato {fmt!r}: stl | step | 3mf")


def export_pieces(specs: list, outdir: str | None, fmt: str = "stl",
                  split_max: int = 12, memo=None, hashes=None, errors=None,
                  inter_budget: float = INTERFERENCE_BUDGET_S) -> dict:
    """specs = [(node, output|None, title, value)]. Writes the files (unless
    outdir is None) and manifest.json; returns the manifest (pieces + checks)."""
    t0 = time.time()
    out = Path(outdir) if outdir else None
    if out is not None:
        out.mkdir(parents=True, exist_ok=True)
    pieces, skipped, used, items = [], [], set(), []
    for node, output, title, value in specs:
        if value is None:
            why = (errors or {}).get(node)
            skipped.append({"node": node, "output": output,
                            "reason": f"nessun valore ({why})" if why else "nessun valore"})
            continue
        bodies = bodies_of(value)
        if not bodies:
            skipped.append({"node": node, "output": output, "reason": "solo punti/curve, niente da esportare"})
            continue
        stem = _slug(title, node) + (f"_{_slug(output, 'o')}" if output else "")
        while stem in used:
            stem += "_"
        used.add(stem)
        hk0 = (hashes or {}).get(node)
        gk = f"pgrp:{hk0}:{output}" if (memo is not None and hk0) else None
        if split_max <= 1:
            comps = [bodies]
        elif gk and gk in memo and sum(len(g) for g in memo[gk]) == len(bodies):
            comps = [[bodies[i] for i in g] for g in memo[gk]]       # same node, same bodies
        else:
            comps = pieces_of(bodies)
            if gk:
                ids = {id(b): i for i, b in enumerate(bodies)}
                memo[gk] = [[ids[id(b)] for b in g] for g in comps]
        split = 1 < len(comps) <= split_max
        groups = comps if split else [bodies]
        for k, grp in enumerate(groups, 1):
            name = f"{stem}_{k}" if split else stem
            ck = None
            hk = (hashes or {}).get(node)
            if memo is not None and hk:
                ck = f"pcs:{hk}:{output}:{k}:{int(split)}:{len(groups)}"
            entry = {"node": node, "output": output, "body": k if split else None,
                     "title": title}
            if len(grp) == 1:
                kind, body = grp[0]
            else:                       # many bodies, one file (a logo, text)
                entry["bodies"] = len(grp)
                kinds = {g[0] for g in grp}
                if kinds == {"mesh"}:
                    import trimesh
                    kind, body = "mesh", trimesh.util.concatenate([g[1] for g in grp])
                elif kinds == {"brep"}:
                    from build123d import Compound
                    kind, body = "brep", Compound([g[1] for g in grp])
                else:
                    import trimesh
                    kind, body = "mesh", trimesh.util.concatenate([_mesh_of(*g) for g in grp])
            tm = None
            tp = time.time()
            try:
                if out is not None:
                    fname, why, tm = _write(kind, body, None if kind == "brep" else body,
                                            out / name, fmt)
                    if why:
                        skipped.append({"node": node, "output": output, "body": entry["body"],
                                        "reason": why})
                        continue
                    entry["file"] = fname
                cached = memo.get(ck) if (memo is not None and ck) else None
                if cached is not None:
                    chk, bbox, vol = cached
                else:
                    if tm is None and kind == "mesh":
                        tm = body
                    chk, bbox, vol = body_checks(kind, body, tm)
                    if memo is not None and ck:
                        memo[ck] = (chk, bbox, vol)
            except Exception as e:
                skipped.append({"node": node, "output": output, "body": entry["body"],
                                "reason": f"{type(e).__name__}: {e}"[:300]})
                continue
            entry.update({"checks": _r(chk), "bbox": _r(bbox), "volume": _r(vol),
                          "s": round(time.time() - tp, 2)})
            bad = problems(chk)
            if bad:
                entry["problems"] = bad
            pieces.append(entry)
            if tm is None:
                tm = memo.get(ck + ":tm") if (memo is not None and ck) else None
            if tm is None:
                try:
                    tm = _mesh_of(kind, body) if kind == "brep" else body
                except Exception:
                    tm = None
                if memo is not None and ck and kind == "brep" and tm is not None:
                    memo[ck + ":tm"] = tm
            items.append({"name": entry.get("file") or name, "bbox": bbox, "ck": ck,
                          "_b": (kind, body, tm)})
    inter, istats = interference(items, inter_budget, memo)
    manifest = {"fmt": fmt if out is not None else None, "pieces": pieces,
                "interference": inter, "interference_stats": istats,
                "skipped": skipped, "s": round(time.time() - t0, 2)}
    warnings = [f"{p.get('file') or p['node']}: {', '.join(p['problems'])}"
                for p in pieces if p.get("problems")]
    warnings += [f"interferenza {i['a']} ↔ {i['b']}: "
                 + (f"{i['volume']} mm³" if i.get("volume") is not None else i.get("note", ""))
                 for i in inter]
    if warnings:
        manifest["warnings"] = warnings
    if out is not None:
        (out / "manifest.json").write_text(json.dumps(manifest, indent=2))
    return manifest


def export_result(value, path: str, fmt: str) -> None:
    """The ⬇ export of `__result__` when it holds a MESH (mesh lane, or a list
    mixing meshes and solids): build123d's exporters only take B-Rep
    ('Mesh' object has no attribute 'wrapped'). STL/glTF: every triangle in
    one file (trimesh); STEP: the B-Rep part only, else a clear error."""
    import trimesh
    items = [v for v in _flatten(value, []) if not _is_point(v)]
    meshes = [v.tm for v in items if _is_mesh(v)]
    breps = [v for v in items if not _is_mesh(v)]
    if fmt == "step":
        if not breps:
            raise RuntimeError("the result is a mesh: STEP needs a B-Rep "
                               "(export stl/3mf, or Mesh To Solid first)")
        from build123d import Compound, export_step
        export_step(breps[0] if len(breps) == 1 and getattr(breps[0], "parent", None) is None
                    else Compound(breps), path)
        return
    parts = meshes + [_mesh_of("brep", b) for b in breps]
    tm = parts[0] if len(parts) == 1 else trimesh.util.concatenate(parts)
    tm.export(path, file_type="glb" if fmt == "gltf" else fmt)
