# noodle — remote agent guide

You are talking to **noodle**, a node-based parametric CAD engine. A model is a
**graph** of typed nodes; the backend transpiles it to
[build123d](https://build123d.readthedocs.io) Python, executes it in an isolated
worker and returns a mesh preview + per-node errors. Everything you can do in
the web editor you can do through this API.

You fetched this guide from `GET /api/agent/help` (HTTP) or the `cad_help` tool
/ `cad://help` resource (MCP). Same engine, same operations, two transports:

- **MCP** (preferred) — tools named `cad_*`; run
  `docker exec -i noodle python mcp_server.py` (stdio) on the machine that hosts
  the container.
- **HTTP** — base URL `http://<host>:8090`, no auth, JSON in/out. Every MCP
  editing tool has an HTTP twin (table below).

The web editor at `http://<host>:8090/nodes` shows the SAME projects you edit
here — the user is often watching it; they reload to see your changes.

**Never hand-edit `graph.json`** (docker exec + sed, string replace...). The
editing calls below validate every value, keep ids stable, place new nodes and
save once. Hand edits bypass all of that, and an editor tab that is open on the
same project will simply overwrite them on its next save.

More detail on demand — `cad_help(topic=...)` / `GET /api/agent/help?topic=...`:
`screenshots` · `retroeng` · `print` · `threads` · `fluid` · `mechanism`.

## The loop

1. **Discover**: `cad_get_node_catalog(query="fillet")` — one signature line per
   node type: `Type [category] in:(socket:wire, optional:wire?) out:(...)
   params:(name=default, ...)`. `cad_get_node_def("FilletChamfer")` for one type
   in full (ranges, options, description). HTTP: `GET /api/nodes?query=fillet`,
   `GET /api/nodes/{type}`; `GET /api/nodes` is the full JSON catalog.
2. **Read** an existing graph compactly: `cad_get_graph(graph_id)` — ids, types,
   titles, params, connections as `id: from.socket -> to.socket`. Long CodeBlock
   code is elided; `cad_get_graph(graph_id, node="n12")` gives one node in full
   — on a long CodeBlock add `grep="manopola"` (regex) or `lines="120-180"` to
   get only those lines, numbered. `fork_of` / `forks` = lineage.
   (Avoid `cad_get_code` for reading: it is the whole generated script.)
3. **Build / edit**: `cad_apply_ops` for anything more than one change — an
   atomic batch, validated, saved once (see *Editing*). Single changes:
   `cad_set_param`, `cad_edit_code`, `cad_add_node`, `cad_connect`.
4. **Execute**: `cad_execute(graph_id)` → `success`, `node_errors`
   (`node_id → message`), `warnings`, `slowest` nodes and a lean **view
   summary** (bbox / volume / area / counts / Panel values / per-preview
   kind+bbox+volume; floats rounded). No generated code and no meshes unless
   asked (`include_code=True`; `cad_get_view(fmt="mesh")`). HTTP:
   `POST /api/graph/{name}/execute?lean=1`.
   - **Try before committing**: `cad_execute(graph_id, overrides={"Height":
     {"value": 42}})` runs with those values WITHOUT saving them.
   - **Cache**: an unchanged node is served from the memo store (`cached`);
     `uncacheable` = {node: why} lists those that re-run every time (`random.`).
     A CodeBlock reading files (`open(...)`, assets/) is keyed by their content.
     Inside a CodeBlock each section (`# ---- titolo ----`) has its own entry:
     a param used only at the bottom re-runs only the sections that read it
     (`#@nomemo` in the block turns that off).
   - The live `bbox` is approximate (`approx: true` — poles-based, up to ~1%
     oversized, never smaller); treat **volume/area** as the exact figures.
5. **Look at it**: `cad_screenshot` (topic `screenshots`) — whenever you have
   built or changed geometry. A part can have the right volume, a watertight
   mesh and green tests and still be plainly wrong: a boolean that filled the
   feature it was meant to cut, an array pointing the wrong way, a part sunk
   through the bed. One picture settles it.
   **In Claude Code with the `anteprima` plugin** (you have the tool
   `mcp__anteprima__mostra`) you can also put the part, in 3D, in the user's
   terminal: `mostra(tipo="modello3d", file="<repo>/projects/<graph>/view.json")`
   — the last run, one colour per output piece, which the user orbits there
   (topic `screenshots`).
   **To SHOW the user a result, send a link, not pictures**: `cad_snapshot(graph_id,
   label=...)` freezes the current geometry as a generation and returns a `url`
   (`/view/<graph>/g<N>`) to a read-only 3D viewer where the user orbits it,
   hides pieces and inverts the selection. The link stays fixed on THAT result
   while the workflow keeps changing. Append `#hide=n3,n7.2` to open it with
   pieces hidden (a node id = all its pieces, `id.i` = its i-th piece).
   `#look=n3:ghost,n7.2:emissive:#ffcc00,n5:glass` opens it with pieces
   restyled for THIS view only (finish `solid|glass|emissive|ghost` and/or a
   colour) — to show what is INSIDE a part, put the envelope in `ghost` (or
   `glass`) and leave the inner piece opaque or `emissive`. Never glass inside
   glass, nor a ghost inside glass: neither shows. Combine with `&`.
   To HIGHLIGHT a piece use `emissive-100-25` (light % of the piece, halo %
   around it): bare `emissive` = 100-100, whose halo veils the neighbours.
   The same string is a node's `finish` (`cad_set_node`).
   `cad_snapshot(..., vista="clean,light,none")` (or `#vista=` by hand) opens
   it in that 👁 Vista — style/background/floor tokens as in topic
   `screenshots`; the user can switch it back, and the gen is not changed.
   **Label what you show**: `cad_tag_gen(graph, gen, tags=[{text, node,
   at?, color?}])` — or `cad_snapshot(..., tags=[...])` in one go — pins
   plates like «coperchio v2», «foro M8 qui», «parete 2 mm» to the pieces
   (`node` = id or exact title of the gen's pieces; `at` [x,y,z] mm where
   the stem starts, else the viewer anchors it on the piece). They read from
   any side, the user can hide them (`#tags=0`), and tapping one selects its
   piece. HTTP: `POST /api/graph/{name}/gens/{gen}/tags` body `{tags,
   replace?}`, or a `{tags}` body on `POST .../snapshot`.
   **Dimension what matters**: `cad_measure_gen(graph, gen, measures=[...])`
   — or `cad_snapshot(..., measures=[...])` — draws DIMENSIONS on the part:
   two anchors, a line with arrows, the value on a plate, coloured by
   `status` (ok green, check amber, fail red). Never guess the points:
   `{"between": ["n5", "n7"], "expected": 1.6, "tolerance": 0.1,
   "text": "parete", "note": "sotto il minimo per FDM"}` measures the gen's
   frozen graph on the real B-Rep (closest points, exact value) and judges
   the status for you. Or give `a`/`b` [x,y,z] mm yourself — the round trip
   is `cad_measure` (op `distance`, returns `at_a`/`at_b`) → a dimension with
   those points. A hole: `{"kind": "diameter", "circle": {"center", "axis",
   "r"}}`. `offset` [x,y,z] lifts the line off the part. The user hides them
   with «↔ Quote» (`#measures=0`). HTTP: `POST .../gens/{gen}/measures` body
   `{measures, replace?}`.
   **Several alternatives to choose from?** Give each its own snapshot with a
   label that says what differs (`"B — wall 3mm, round lid"`), then send the
   gallery link `/views` (every generation of every project, as cards, newest
   first; `/views?p=<graph>` for one project) as well as the individual links.
   Each generation is called `<graph>/g<N>` everywhere the user sees it — the
   viewer header, the cards — so ask them to quote that. And when they say
   "this one", `cad_recent_gens()` (`GET /api/gens/recent`) tells you which one
   they last opened: the entry with `last_seen: true`.
   **A movement is one link, not several**: to show a lid open AND closed, a
   drawer in and out, an assembly exploding, do not send one link per pose —
   animate it. `Motion` (type `ContainerMotion`: move x/y/z, rotate rx/ry/rz,
   `duration`, `cycles` 0 = go once) → `Animate(shape, motion, t)`; for a hinge
   wire a `pivot` point on the hinge line (lid of a box whose back top edge is
   at y=20, z=15: pivot (0,20,15), rx=-105 lifts it backwards). Set the
   Animate's `t` to the pose you want as the resting one (0 = closed). The
   generation then carries the timeline (`timeline: {seconds}` in the result)
   and the viewer shows a ▶ player: only-Animate scenes default to there-and-
   back (open ⇄ close), anything with a Drop loops. Link params:
   `#play=1` autoplays, `#t=0.5` opens at that point, `#mode=pingpong|loop|once`;
   combine with `&`: `…/g3#hide=n2&play=1`.
   **Do not choreograph a sequence** (lid opens, head folds, lid closes):
   give each moving part ONE Animate with ONE Motion, wired from the part
   itself, `t` = 0 at rest. The player shows a slider and a ▶ per Animate
   (≡ Tracce), so the user plays them in whatever order they like — no
   `delay`/`hold` arithmetic to get right. Never feed an Animate into another
   Animate: the second moves the first's result FROZEN at its `t`, it does not
   play after it (lint `animate_chain`). Link a pose of the tracks with
   `#tt=<id>:0.6,<id>:1` (per-track t) and `#tracks=1` (panel open).
   **Motions that ADD UP, or depend on each other** (an arm that turns while
   its gripper opens, a half that turns AND slides with the angle, gears, a
   linkage) are not Animate's job: build a `Mechanism` of `Joint`s — child on
   parent, typed and limited, one value a `Coupling` (expression or cam table)
   of another — and it also checks collisions over the whole motion. Topic
   `mechanism`.
   **The user can DRAW on a generation for you** (✎ Disegna in the viewer):
   circle a hole in red, mark a fillet, write "questo si può fare meglio".
   When they say "guarda cosa ho segnato / disegnato", call `cad_notes()`
   (`GET /api/notes`): newest open notes first, each with `text`, the
   picture they were looking at with the strokes on it (`cad_note_image`, or
   `image_path`), and `marks`, one per gesture: `color_name`, `shape` (`loop`
   = circled, `line`, `dot`), `centre`/`bbox` in model mm and `on` = the
   node(s) it was drawn on — ids of the gen's FROZEN graph (`ref` `graph/gN#aK`).
   The main picture is only the LAST view: a mark drawn from another angle
   has `view` > 0 and its own `image_path` — `cad_note_image(..., mark=N)`
   shows it. Look at every mark's picture before acting on it. Words the
   user wrote ON the part (the T tool) arrive as `labels`: `text`, `at` /
   `normal` / `up` / `size_mm` in model mm, the `node` it is on, `near_marks` =
   the marks it sits next to («qui 8 mm» beside mark 1 is about mark 1; each
   mark also lists them under its own `labels`). A note may hold labels
   only. DIMENSIONS the user took with the ↔ Metro arrive as `measures`:
   `kind` (distance, edge, face_gap, diameter, radius), `value` in mm
   (`approx` = measured on a tessellated curve: confirm with `cad_measure`
   before acting on a hundredth), the ends `a`/`b` with `at`, the `snap`
   (vertex / circle_center / edge / face / free; two `edge` ends = the closest
   points of two edges) and the node, a one-line
   `summary`, and `near_marks` («Ø ≈ 8,00» on a circled hole is what the
   user measured there; the mark lists it under `measures`). SHAPES the user
   placed on the part (▣ Forme) arrive as `shapes`: `kind` box / cylinder /
   sphere, `size` [x,y,z] mm in its own frame (a cylinder is [Ø, Ø, height]
   along `axis`), `center`, `quat`, the surface `anchor`/`normal` it sits on,
   the node, a `summary` and `near_marks` — read a Ø 6 × 10 cylinder on a face
   as «put a pin / boss / hole of this size HERE», then ask if unsure whether
   it adds or cuts. A shape the user BENT with the cage (▣ Gabbia →
   Deforma) also has `ffd` (8 corner offsets in its own frame, 1 = its size)
   and `corners` — its 8 cage corners in world mm — and its `summary` says
   «deformed»: read the corners as the shape (a tapered block, a wedge, a
   leaning post), the trilinear blend between them is the body. A mark with
   `height_mm` is a HEAP the user built with the pen by circling one spot
   (✎ as a 3D pen: its strokes carry `lifts`, mm above the part per point) —
   read it as «add material here, about this tall», a bump, a boss, a blob.
   A mark with `kind: "plane"` was drawn (at least partly) IN THE VOID, on a
   working plane (⊞ Piano: XY / XZ / YZ / view) — its `plane` {origin, normal}
   and `near_piece` {node, title, distance_mm} = the piece of the gen it is
   nearest to: a stroke that starts on an arm and runs on into the air is
   «extend this up to here», and `on` still names the arm. A label's `style` says how it was drawn: `paint` (the letters are
   pen strokes on the surface — they are NOT in `marks`; with `points=True`
   they show up as strokes with `kind: "text"`), `tag` (a plate on a stem) or
   `decal`. Pictures the user PLACED on the part (a PNG/JPEG — a sketch, a
   photo of the real part, a logo) come as `images`: `file`, the same
   `at`/`normal`/`up`/`size_mm`/`node`/`near_marks` as a label, `image_path`
   / `image_url` to open the picture itself and `view_image_path` for the
   photo of the view it was placed from. The pictures never show a stroke the user took back.
   A note is saved WHILE the user draws (no send button): it may still be
   changing under the same id — `updated` says when it last did, and a note
   you closed that they changed again comes back open with your old reply
   in `reopened`. Aim
   `cad_measure` / a section at the centre to find the feature, fix it,
   snapshot, then `cad_note_done(graph, gen, id, reply="…see g8")` so the
   user sees it closed with your answer.
6. **Tidy and export**: `cad_arrange` lays the whole graph out (dependency
   order, real node sizes, no overlaps, named sliders gathered in a parameter
   panel on the left) — you never compute positions yourself. Then
   **`cad_export_pieces(graph, nodes=["meshsubtract_3", "codeblock_1.vite"],
   overrides={...}, fmt="stl"|"step"|"3mf", label="…")`**: one file per body
   (a CodeBlock's named outputs are separate pieces; 2..12 detached bodies are
   split into `_1, _2…`; `split=False` keeps one file per node), every piece
   CHECKED (is_valid, watertight, open / non-manifold edges, degenerate
   triangles, volume, bbox, interferences between overlapping pieces → read
   `warnings`), and VERSIONED: each export freezes the exact graph it used
   (overrides applied, never saved in the project) in a new gen, files +
   `manifest.json` + zip in `gens/<gN>/exports/<stamp>/` (`cad_gen_exports`).
   `gen="g7"` re-exports a frozen gen. `cad_export` (the result, one file)
   and `cad_export_all` (everything drawn) go through the same path.
   **A variant to try without touching the original**: `cad_fork_graph(graph,
   "graph-v2", from_gen="")` — a copy with its assets and `fork_of`.

`cad_validate(graph_id)` checks a graph without running it (wiring, unconnected
required inputs, unknown / badly typed / out-of-range stored params).

## Editing

- **Node refs**: every editing call takes a node **id or its exact title** (the
  name shown on the node). An ambiguous title is an error listing the ids.
- **Params are validated** against the catalog: an unknown name is an error
  listing the valid ones, a bad type names `node.param`, an out-of-range number
  is clamped to the catalog range and reported in `notes`. A CodeBlock's
  `#@param` knobs are set by their bare name.
- **Positions**: omit them. New nodes are auto-placed — right of whatever they
  are wired to (in a batch), else right of the graph — and `cad_arrange` tidies
  the lot. Pass `position=[x, y]` only to put a node somewhere specific.
- **Ids are stable**: nothing renumbers existing nodes; new ones get
  `<type>_<n>` or the `id` you give.
- **`cad_apply_ops(graph_id, ops)`** — all or nothing; the error names the
  failing op index and nothing is saved:

  ```jsonc
  [ {"op": "add_node", "type": "Box", "params": {"width": 40}, "title": "Body"},
    {"op": "add_node", "type": "FilletChamfer", "params": {"size": 2}},
    {"op": "connect", "from": "$0.result", "to": "$1.part"},  // $N = node made by op N
    {"op": "set_param", "node": "Height", "params": {"value": 12}}, // or "param": "value", "value": 12
    {"op": "edit_code", "node": "n12", "old": "r = 3", "new": "r = 4"},
    {"op": "set_node", "node": "Body", "preview": true},       // title/preview/bypassed/color
    {"op": "disconnect", "from": "n3.result", "to": "n5.shape"}, // or {"op":"disconnect","id":"c7"}
    {"op": "remove", "node": "n9"} ]
  ```
  Also `{"op": "set_code", "node", "code"}`. Returns per-op results, the ids
  created (`"$0": "box_1"`), validation warnings and positions it placed. A key
  an op does not take is an ERROR (nothing saved), never ignored; `comment` is
  free on every op.
- **`cad_edit_code(graph_id, node, old, new)`** — exact string replacement in
  a CodeBlock: `old` must occur exactly once (0 or 2+ matches is an error). Much
  cheaper than resending a whole script with `cad_set_code`.
- **`base_version`** (optional, on the write calls) — pass the `version` from
  your last read to have a write refused (HTTP 409) if the graph changed in the
  meantime. `version` is `null` where the server does not track versions yet.

**Long CodeBlocks.** Writing one big CodeBlock is fine — noodle reads its
structure for you (`cad_codeblock_sections`) and shows it to the user as nodes
(▦ Sezioni on the block). It reads best when each part starts with a header
comment line, `# ---- frontale ----`; without headers statements are grouped
by the variable they build. Use it to find where a part is made, which
section is slow, or where a run fails (`run=True` → `failed_in`).

## HTTP endpoints

| Endpoint | Purpose (MCP twin) |
|---|---|
| `GET /api/nodes?query=&compact=1` · `GET /api/nodes/{type}` | compact catalog · one type (`cad_get_node_catalog`, `cad_get_node_def`) |
| `GET /api/nodes` · `GET /api/wiretypes` | full JSON catalog · wire compatibility table |
| `GET /api/projects` · `DELETE /api/projects/{name}` | list / delete projects |
| `GET /api/graph/{name}/compact?node=&positions=0` | compact graph (`cad_get_graph`) |
| `POST /api/graph/{name}/ops` body=`{ops, base_version?}` | atomic batch (`cad_apply_ops`) |
| `POST /api/graph/{name}/set_param` body=`{node, params, base_version?}` (or `param` + `value`) | validated params by id or title (`cad_set_param`) |
| `POST /api/graph/{name}/edit_code` body=`{node, old, new, base_version?}` | CodeBlock str-replace (`cad_edit_code`) |
| `GET /api/graph/{name}/validate` | check without running (`cad_validate`) |
| `POST /api/graph/{name}/arrange` | tidy layout and save (`cad_arrange`) |
| `POST /api/graph/{name}/execute?lean=1` body=`{overrides?}` | run → lean summary (`cad_execute`); without `lean` the editor's full payload (code + meshes, ~1MB). A body that is a whole graph (`nodes`, `connections`) runs that snapshot instead of the file |
| `GET /api/graph/{name}/progress?run=<id>` · `POST /api/graph/{name}/runs/{id}/cancel` | per-node SSE events of the run you started with `?run=<id>` on execute · cancel it (a queued job never starts, a running one is killed). A run id is used once (409 on reuse) |
| `GET /health` | `{status, version, enabled, alive, busy, queued}`: `busy`/`queued` is the warm worker |
| `GET /api/graph/{name}/codeblock/{node}/sections` · `POST …/sections/run?section=sN` | a long CodeBlock read as the nodes it contains, unchanged (`cad_codeblock_sections`): sections from its `# ---- title ----` headers (else grouped by the variable each statement builds), kind params/quote/funcs/part/chain, line ranges, names flowing between sections, which section makes each output · run = time and numbers per section, `failed_in`, and section sN's shapes; saves nothing |
| `POST /api/graph/{name}/codeblock/{node}/trace` | 🔦 which pieces of the block's result each `#@param` moves (`cad_codeblock_trace`, `param=` for one): runs the saved block from a traced copy, per value the pieces it SHAPES (with the line that builds each) and how many it only MOVES, `silent` = values nothing in the result depends on; saves nothing. The user gets the same by hovering the block's sliders after 🔦 Traccia valori, and with Live on a ⚡ slider rebuilds those pieces live while dragged (`…/trace/replay`, editor-only) |
| `POST /api/graph/{name}` body=`{name,nodes,connections}` | create or overwrite the whole graph → `{warnings, param_issues?}` |
| `GET /api/graph/{name}` | the raw graph JSON |
| `PATCH /api/graph/{name}/param` body=`{node_id,param,value}` | single-param edit (the code view's) |
| `GET /api/graph/{name}/code` · `GET /api/graph/{name}/view` | generated build123d source · last run's full view |
| `POST /api/graph/{name}/export/pieces[?json=1]` body=`{nodes?, overrides?, gen?, fmt?, label?, split?, by?, graph?}` | **pieces**: one file per body, checked, versioned in a gen (`cad_export_pieces`) → the zip (`manifest.json` inside: `{graph, gen, graph_version, overrides, parent_gen, created, pieces: [{file, node, output, body, checks, bbox, volume}], interference, warnings}`), or the JSON with `?json=1`. Overrides never saved; a NEW gen every time unless `gen` is given without overrides |
| `GET /api/graph/{name}/gens/{gen}/exports` · `GET …/exports/{stamp}/{file}` | the exports of a gen (`cad_gen_exports`) · one of their files |
| `POST /api/graph/{name}/fork` body=`{new_name, from_gen?}` | a copy of the graph (or of a gen's frozen graph) + assets as a new project, `fork_of` in its meta (`cad_fork_graph`); `GET /api/projects` lists `fork_of` |
| `GET`/`POST /api/graph/{name}/export/{fmt}` | export the RESULT + download (`step`/`stl`/`gltf`); POST body = optional unsaved graph. Also published as `exports/<name>.<ext>` (the editor's ⬇) |
| `GET`/`POST /api/graph/{name}/export/bundle` | bake every PREVIEWED node to STEP + STL, one pair per node, zipped with `manifest.json`; published as `exports/<name>_<date>.zip` (the editor's 📦) |
| `GET /api/library` | every project's exports/assets; each export carries `source` from `exports/index.jsonl`: which node / button / bundle wrote it, and `fresh` = graph unchanged since |
| `POST /api/graph/{name}/import` (multipart `file`) | upload STEP/STL/SVG/DXF **and** add its Import node |
| `POST /api/graph/{name}/asset` (multipart `file`) · `GET .../assets` | upload into `assets/` without a node · list them |
| `GET /api/graph/{name}/screenshot?view=&node=&vista=&overrides=&…` | **PNG of the viewport** (`cad_screenshot`); `node=codeblock_1.vite` shows one output, `overrides` (JSON) renders with values not saved |
| `GET /api/graph/{name}/lens?axis=&positions=&n=&path=&node=&…` | **lens**: perspective + cut planes + section contours + 2D sections, one PNG (`cad_lens`); `format=json` → {meta, png_base64} |
| `GET /api/graph/{name}/views_sheet?angles=az:el;…&cut_axis=&cut_pos=` | many camera angles on one PNG with camera data + XYZ triad (`cad_views`) |
| `POST /api/graph/{name}/snapshot?label=&run=&vista=` body `{tags?, measures?, overrides?}` · `GET .../gens` | freeze a generation → `{gen, url, warnings?}` for the read-only viewer (`cad_snapshot`, `cad_list_gens`) — send the user the `url`; every drawn piece is checked (problems in `warnings`, all in the gen's meta `checks`) |
| `GET /api/gens/recent?limit=&project=` · page `/views` | generations of every project, newest first, with `ref` (`graph/gN`), `seen` and `last_seen` = the one the user opened last (`cad_recent_gens`) |
| `POST /api/graph/{name}/gens/{gen}/measures` body `{measures, replace?}` · `GET` same | dimensions drawn on a generation, coloured by status (`cad_measure_gen`) |
| `GET /api/notes?project=&gen=&done=&points=` · `GET .../gens/{gen}/notes/{id}.jpg[?view=k]` · `PATCH .../gens/{gen}/notes/{id}` body `{done, reply}` | what the user DREW on a generation in the viewer (`cad_notes`, `cad_note_image`, `cad_note_done`) |
| `GET /api/agent/tags` | ToAgent provenance index (`cad_agent_tags`) |
| `GET /api/graph/{name}/slice_summary?path=&n=` · `.../section_outline?axis=&pos=&path=` | sections (`cad_slice_summary`, `cad_section_outline`) |
| `POST /api/graph/{name}/measure` body=`{queries:[…]}` | geometry facts by node ref `n5`/`n51.body`/`n51[3]` (`cad_measure`): `props`, `interference` (a+b, or every pair of a list node), `distance`, `section` (+svg), `probe`, `summary` — check fits and clashes instead of writing scripts |
| `GET /api/graph/{name}/lint` | soft findings (`cad_lint`): slider vs `#@param`, hidden `_cb` overrides, CodeBlock syntax, unassigned `#@out` |

Errors are `400` with a `detail` message meant to be read (bad param, bad
socket, ambiguous title...), `404` for an unknown project, `409` for a stale
`base_version`. Project names: one path segment,
`[A-Za-z0-9][A-Za-z0-9._ -]{0,63}`.

**Editing while a human has the graph open.** The editor applies your writes
live (it polls `GET /api/graph/{name}/version` and merges; changed nodes glow
amber) — no "reload before saving" is needed. To never overwrite the human's
edits, read `GET /api/graph/{name}/version?graph=1` → `{version, graph}` and
POST with `?base_version=<version>` (or a top-level `"base_version"` key): if
the graph changed since, you get **409** with the current `{version, graph}`
— re-apply your change to that and POST again. The response of a save carries
the new `version`. Without `base_version` a POST overwrites, as always. Node
ids are stable across editor saves.

## Graph JSON

```jsonc
{
  "name": "demo",
  "nodes": [
    { "id": "n1", "type": "Sphere", "params": {"radius": 3},
      "position": [120, 80], "preview": true, "title": "Ball" }
  ],
  "connections": [
    { "id": "l1", "from_node": "n1", "from_socket": "result",
      "to_node": "n2", "to_socket": "shape" }
  ]
}
```

`preview`: the viewport eye — `null` (auto) draws only terminal geometry,
`true`/`false` force it. `title` names a node; on an input node (Number
Slider, Integer, Boolean...) it also makes it a **graph parameter**, gathered
in the panel by `cad_arrange` — name the dimensions you want the user to tune.
`groups` (editor boxes) and the `_ui` / `_cb` param namespaces are editor-side
metadata — preserve them if present, never invent them.

## Wire types

`solid` (3D B-Rep) · `surface` (2D sketch/face) · `curve` · `plane` ·
`vector` (points) · `selection` (picked sub-shapes) · `mesh` (triangles) ·
`data` (universal bus: number/int/bool/str/list/domain — accepts and feeds
anything) · `tree`. Compatibility is enforced on connect with an explicit
error; widening casts (e.g. solid → mesh inputs) are applied automatically
where declared. The catalog tells you each socket's wire type — trust it.

## Lists & fan-out (Grasshopper-style)

- Default inputs are **item-access**: feed them a LIST (several connections
  into one socket, or a list-producing node like `Range`, `Voronoi2D`,
  `DivideSurface`) and the node runs **once per item**, outputting a list that
  keeps fanning out downstream. Scalars broadcast; shorter lists repeat their
  last item.
- `List*` nodes (ListCreate/Sort/Item/Slice/Flatten/…) and collectors like
  `Loft` consume the whole list as ONE value.
- **Params double as inputs**: an input socket with the same name as a param
  overrides the widget when wired (e.g. `Move.offset`, `Vector.x/y/z`). Wire a
  list into one and the node fans out — `Range → ConstructPoint.x → Move.offset`
  scatters copies.

## Booleans & fillet/chamfer

- **`Union`** has ONE collector input `shapes`: wire many shapes into it (or a
  list-producing node) and they all fuse into one. It is dimension-agnostic and
  type-preserving — fusing 2D faces yields a `surface` (feed it straight into
  `Extrude`), fusing solids yields a `solid`. `Subtract` (`a` − `b`, `b` may be
  a list of tools) and `Intersect` stay two-input.
- **Fillet & chamfer are unified** — one node with a `mode` dropdown
  (`fillet`/`chamfer`) and a `size` param:
  - `FilletChamfer` — all edges of a solid.
  - `FilletChamferSelected` — only the sub-shapes from a `Select*` node: edges
    (3D) **or** vertices (2D corners via `SelectVertex`).
  - `FilletChamferCorners` — all corners of a 2D face/sketch; **outputs a curve**
    (the rounded outline). Fill with `MakeFace` or send straight to `Extrude`.
  - The old singles (`Fillet`, `Chamfer`, `Fillet2D`, …) are hidden/deprecated
    but still run for older graphs — prefer the unified nodes.

## Selections (Select* & predicate selectors)

Every selector — pick-based (`SelectEdge/Face/Vertex`) and predicate
(`FacesByNormal`, `EdgesByType`, `FacesByArea`, `EdgesByLength`, `FacesByType`,
`SubshapesByPosition`, `CombineSelection`) — has **two outputs**:

- `selection` (wire type `selection`) — drives a targeted op: `FilletChamferSelected`,
  `ExtrudeSelectedFace`, `ShellByFaces`, `CombineSelection`. Consumed whole.
- a **geometry** output that materialises the picked sub-shapes — `edges`→`curve`,
  `faces`→`surface`, `points`→`vector` (`SubshapesByPosition`/`CombineSelection`
  give `shapes`→`data`). It **fans out**: `SelectFace.faces → Extrude` extrudes
  each picked face.

Prefer **predicate** selectors: a rule ("every circular edge") survives a change
of geometry; a hand-picked list does not. `SelectShape` is different: it picks
WHOLE objects from a LIST (array copies, Voronoi cells…).

## Custom nodes (CodeBlock)

A `CodeBlock` runs build123d Python from its `code` param. Inputs `in_0`…`in_5`
are variables (unconnected ones are `None`); the code must assign `result`.
Declare knobs on a declaration line:

```python
teeth = 12        #@param int min=6 max=40
mode  = "spur"    #@param select=spur,helical
```

Each becomes a live slider, an editable value, and a **same-named input
socket** (wire a `Range` into it and the block fans out). Set it with
`cad_set_param(graph, node, {"teeth": 20})` — overrides live in `_cb`, the
source is never rewritten. Edit the code itself with `cad_edit_code`.

Prefer **named outputs** over returning a list that ListItem nodes unpack by
index: `#@out body: solid` (one per line) adds an OUTPUT socket carrying the
block's variable `body` (or `result["body"]`); `result` stays the first output.
A CodeBlock error reports `node_errors[id].line/col` relative to the block;
`lint` (in the execute result, or `cad_lint`) flags code that will not compile,
hidden `_cb` overrides and sliders that disagree with a `#@param`.

Use catalog nodes first; reach for CodeBlock only when no node fits. **Never
rewrite a CodeBlock the user made** — copy it and edit the copy.

## Retro-engineering, in one paragraph

"Retroeng the STL/STEP I passed" means: `GET /api/agent/tags`
(`cad_agent_tags`) finds the ToAgent-tagged file; `slice_summary` with that
`path` perceives it as symbolic cross-sections, `cad_views` + `cad_lens` show
where those sections are on the part; rebuild it procedurally with
catalog nodes; verify with `slice_summary` without `path` on your own result.
Full loop: `cad_help(topic="retroeng")`.

## Cautions

- The engine executes graph code as **arbitrary Python, unsandboxed**, and the
  API is unauthenticated: it is meant for a trusted LAN. Don't put untrusted
  code in CodeBlocks.
- Execution overwrites `output.stl`/`view.json` per project (an `overrides`
  run too); the graph itself is only changed by your edits.
- Don't delete or overwrite projects you didn't create unless the user asks.

<!-- topics: each "## topic: <name>" section below is served on its own by
     cad_help(topic=<name>) / GET /api/agent/help?topic=<name>, and is not part
     of the default guide. -->

## topic: screenshots

`cad_screenshot` / `GET /api/graph/{name}/screenshot` → `image/png`. It drives
the app's own viewer (headless Chromium over `/nodes`), so the image is exactly
what the user sees — materials, glass, glow and all.

| arg | meaning |
|---|---|
| `view` | `iso` (default, front-right-top) · `front` `back` `left` `right` `top` `bottom` |
| `azim`, `elev` | degrees, instead of a preset. Azimuth in the XY plane from +X, elevation from it. The scene is **Z-up** |
| `zoom` | >1 pulls back, <1 closes in (default 1) |
| `node`, `isolate` | frame ONE node (id or title); `isolate=1` hides the rest. Any geometry node works, including an intermediate step that is not normally drawn — its eye is turned on for the shot and restored after (such a shot always re-runs) |
| `width`, `height`, `scale` | pixels (clamped to 4000) and device pixel ratio. Below ~600px wide the editor switches to its narrow layout — keep the default 900×700 |
| `projection` | `persp` or `ortho` — ortho reads better when checking alignment |
| `hq` | `0` turns off the high-quality path (glass/bloom): use it when a scene with several glass bodies times out |
| `chrome` | `1` keeps the legend/stat overlays (default: geometry only) |
| `run` | `0` reuses what is already rendered — cheap for extra angles (~1s vs ~10s). An edited graph is always re-run, so you never get the picture from before your edit |
| `vista` | how the part is LOOKED AT (👁 Vista), comma-separated tokens in any order — e.g. `clean,light,none` (flat colours + edges, light background, no floor: the picture to send someone). Background `dark` `light` `studio` · floor `grid` `shadow` `none` · `under` (floor at the part's lowest point) / `z0` · `axes` / `noaxes` · `head` / `nohead` (light from the camera) · style `real` `clean` `clay` `xray` `wire` · `edges` / `noedges`. Empty (default) = the editor's own look: grid at Z=0, axes, origin. Any vista starts from the /view look (adaptive grid under the part, no axes) and changes only what you name. Each shot sets its own — the next shot without `vista` is back to the editor look. An unknown token is a `400` listing the valid ones |

Headers: `X-Noodle-Ran` (whether it re-executed) and `X-Noodle-Size-Mm` (the
framed bounds). Failures are never a 200: `400` for a bad argument or a node
with nothing to draw (a slider), `502` when the capture itself failed (with
the reason), `503` when the browser is missing from the deployment.

A shot for YOUR eyes is fine as is; a picture the USER will look at (or that
goes in a doc) reads better with `vista=clean,light,none` — or `clay,shadow`
to judge the form alone. The same tokens on `cad_snapshot(..., vista=…)` put
`#vista=…` on the link, so the user opens it already in that look.

Habits that pay: take **two angles** when a shape is ambiguous from one;
`top`/`front` in `ortho` to check that things line up; isolate the node you
just changed; re-shoot with `run=0` for extra angles. The browser is kept warm
and needs no GPU.

**In the terminal (Claude Code + `anteprima` plugin).** With the tool
`mcp__anteprima__mostra` the user can look without leaving the terminal:
- `tipo="modello3d"`, `file="<repo>/projects/<graph>/view.json"`: a 3D view of
  the last run (every `previews.<node>.mesh`, one colour each) that the user
  rotates and zooms with keys. It reads `view.json` as saved, so run the graph
  after an edit first; an exported `.stl` works the same way.
- `tipo="immagine"`, `file=<a PNG from this endpoint saved to disk>`: the
  screenshot itself. Inside zellij it is drawn in characters (coarse), so for
  details prefer the 3D view or the `/view` link.
The panel shows up on its own only in a terminal ≥ 144 columns; when the tool
answers that it is not on screen, ask the user to type `/anteprima` once.

## topic: retroeng

When the user says "retroeng the STL/STEP I passed": they tagged an
ImportSTL/ImportSTEP node with a **ToAgent** node in the editor.

1. `GET /api/agent/tags` (`cad_agent_tags`) — pick the newest /
   label-matching entry; it gives you the graph and the file's
   project-relative `path`. Don't ask which file.
2. **Perceive**: `slice_summary` with that `path` (`n≈10` per axis) — symbolic
   cross-sections on all 3 axes (`circle r=3 @(x,y)`, `rect 40x30`;
   "z=a…b identical" ⇒ an extrusion and its height). STEP is exact, STL is
   arc-fitted. The `text` field is the format meant for you.
2b. **See where you are cutting** — text sections alone do not say where they
   are, and a 3D view alone does not say what the profile is:
   - `cad_views(graph, cut_axis=…, cut_pos=…, path=…)` — 9 camera angles on
     ONE sheet, each captioned with azim/elev, camera position → target, fov
     and an XYZ triad from the real projection. Do this first: it fixes the
     orientation before you reason about it.
   - `cad_lens(graph, axis="y", n=6 | positions=[…], path=…)` — the LENS: the
     part in perspective with the cutting planes and the REAL section contours
     drawn on it (one colour per cut), beside the 2D sections on a mm grid
     with holes, Ø of circles and the symbolic text. A sweep (`n` up to 12)
     is a contact sheet of the part along one axis. The 3D view is the
     graph's viewport: show the scan there (its Import node) or compare the
     scan's cut on your own model. `node=` sections one node's output — use
     it when the combined result holds a heavy imported mesh.
   Scans: sections weld vertices, survive non-manifold shells, stitch chains
   across small mesh gaps (said in the text: "closed across scan gap(s)
   2.3 mm") and drop specks < 0.5 mm²; what stays open is drawn dashed and
   counted ("+N open chain(s)").
2c. **Find the designer's method, not the surface.** Look for the datums
   (planes and axes many features share — e.g. a bearing axis lying ON the
   rim/parting plane), patch boundaries (sharp crease lines on a freeform
   skin), drafts, symmetries and patterns, then rebuild THAT feature tree. A
   loft through dozens of sampled scan sections copies the shape but is not
   a reconstruction: nobody can edit or machine it.
3. **Microscope** where a line is ambiguous (`poly(…)`, unclear joins):
   `cad_section_outline(graph, axis="z", position=…, path=…)` /
   `GET .../section_outline?axis=z&pos=…&path=…` — ONE exact section, every loop
   edge by edge (LINE/CIRCLE, endpoints, radius + centre for arcs). Mesh
   sections can drop loops near tangent surfaces: confirm with nearby sections
   or per-section areas.
4. **Rebuild procedurally** in one `cad_apply_ops` batch: constant section →
   Extrude; repeated equal features → ArrayLinear/ArrayPolar driven by a count
   param, not copies; small rounds → a downstream FilletChamfer; key dimensions
   → titled Number Sliders. The user's stated parametrization intent wins.
5. **Verify with the same eyes**: execute, `slice_summary` **without** `path`
   (slices your own result), diff the two texts; per-section areas localize
   residuals; volume is the final checksum (the live bbox is approximate —
   compare sizes with ~1% tolerance). Then a screenshot next to the original.

Validated on real parts: a STEP rebuilt at Δvolume 0.05%, a 59k-triangle STL
at +2.2%.

## topic: print

Category `print`: nodes that answer what a slicer never asks — **which way up,
and why**. A printed part is anisotropic (the bond between layers is worth a
third to two thirds of the material), so orientation decides where it breaks.
Most take the `mesh` lane; a solid wired in is tessellated automatically.

- `PlaceOnBed` — lowest point to z=0 (measured on the tessellation, exact).
  A solid stays a solid.
- `PrintCheck` → a text report (wire into a Panel/Display): overhangs,
  supports, the weak plane.
- `OverhangFaces` — the faces that need support, as their own mesh (colour it).
- `SupportVolume` — the support as a BODY: a sweep of every overhanging
  triangle to the bed, minus the part and a clearance gap. It is the envelope
  (a slicer fills it sparse) and does not know about bridges.
- `OrientForPrint` — scores every stable pose; outputs the oriented mesh AND
  a report of why. **Strength needs a load**: wire a `load` vector and the
  score is how much of it crosses the layers; with none it optimises only
  printability and may hand you the weakest possible part.
- `Drop` — PlaceOnBed as a scrubbable fall (`t` 0→1, `material` sets the
  bounce; `settle` lets it topple onto a stable face). `collide=true` puts
  several shapes into ONE real rigid-body scene (costly); a `container` input
  is an immovable concave collider (a bowl, a tray); `motion` moves it;
  `wind` blows on it (topic `fluid`). Preview the Drop, not the bowl.
- `Motion` (type `ContainerMotion`) — a prescribed motion plan: move/rotate,
  `cycles=0` a one-way ramp (tilt, pour, unscrew), `>0` an oscillation (shake).
  `delay` waits, `pivot` sets the rotation centre.
- `Animate(shape, motion, t)` — the same Motion with NO physics: a lid
  unscrewing (`move z 12` + `rotate z 720`), a drawer sliding out. `hold` pads
  the timeline with stillness so one `t` slider can drive a short and a long
  motion together — pad the short clock, never rescale the wire. You rarely
  need it: /view gives every Animate its own slider, so independent parts need
  no common clock. Never chain Animate → Animate (lint `animate_chain`).

Examples in the gallery: `print-orientation`, `container-tilt`,
`jar-cap-unscrew`, `threaded-jar-pour`, `galton-board`.

## topic: threads

One node, `Thread` (category `fastener`): real screw threads — ISO metric,
trapezoidal, UNC/UNF, ACME, tapered NPT — male or female, multi-start, left or
right handed, as a watertight **mesh** (build123d has no thread primitive and
OCCT fuses them wrong; the mesh lane does it exactly in milliseconds).

- `kind=external` is a threaded rod; `kind=internal` is **the TAP**: subtract
  it from a body and it drills the hole and cuts the thread in one go. Wiring
  `shape` is the easy path — the node picks the boolean itself (external adds,
  internal cuts), so you cannot get the direction backwards.
- An external thread **brings its own core**: wire `shape` only for what you
  thread ONTO (a head, a flange). A shank as fat as the nominal diameter fills
  every groove — the thread silently disappears. Look at it (screenshot).
- **Place it with the `at` socket**, not `origin`: `at` positions the thread
  before the boolean. A list of points taps a whole hole pattern in one node.
- `clearance` loosens the thread it is set on — set it on ONE half of a
  mating pair, or you get double the gap. 0.3 mm is the FDM default.
- `size` picks a standard (`M6`, `Tr8x1.5`, `1/4-20 UNC`, …) or `custom` with
  `pitch` + `diameter`.

Example: `bolt-and-nut` (a thread that ADDS to a shank, a nut whose thread CUTS).

## topic: fluid

Category `fluid`. **`Wind`** is a plan, not geometry — it costs nothing and
drives two consumers:

- **`Drop.wind`** — *what happens to my part in this wind*: rigid bodies pushed
  by a fluid they do not disturb. Drag is computed per face of each part's
  hull, so a plate facing the gust tumbles and skids while an edge-on one barely
  moves. `medium` (air/water/oil/honey) adds buoyancy and drag; a liquid fills
  up to `level`. A wired Wind (or a non-vacuum medium) switches the Drop into
  scene mode by itself.
- **`WindTunnel`** — *what the part does to the fluid*: a real Lattice-Boltzmann
  solve around the part (~20 s at `quality=normal`, cached after), drawn as
  streamlines, plus a report for a Panel (drag coefficient, Reynolds, blockage
  ratio — above ~5% blockage the Cd is indicative only). `quality=draft` takes
  seconds and is for aiming. Cd is only comparable **at the same Reynolds**:
  compare two variants of a part in the same tunnel, not against textbook
  values across sizes.
- `Wind` shapes: `uniform` (steady stream), `jet` (a cone from `origin`: a fan,
  a nozzle), `vortex` (a swirl about the direction). `speed` is in mm/s;
  `turbulence`, `duration`, `delay`, `ramp` shape it in time.

Examples: `wind-drop` (the same plate twice, facing vs. edge-on) and
`wind-tunnel` (a blunt shape vs. a faired one).

## topic: mechanism

An ASSEMBLY THAT MOVES: bodies on joints, joints on joints, one value as a
function of another, and collisions checked over the whole motion — pure
kinematics (no forces, no inertia; falling/pouring loose parts is `Drop`).
Nodes, category `mechanism`:

- `Joint` — ONE rigid body (every shape wired into `shape` moves as one piece)
  and how it may move: it turns about an axis through `pivot` and may slide
  along that same axis. Axis: `axis` x/y/z, or wire `direction` (a Vector) for
  any other; `auto` = the first gear's axis. `kind`: `revolute` (turns only),
  `prismatic` (slides only), `screw` (turns, and slides `pitch` mm/rev),
  `free` (both, cylindrical — the default), `fixed` (the frame: never moves,
  still collision-checked). A wrong wiring for the kind is an error at once.
  **`parent`**: put the joint ON another body — pivot and direction are given
  where they are in the rest pose and then ride along with the parent, so
  motions COMPOSE (a slide along a part's own axis while its hinge turns =
  prismatic child of the revolute hinge). `turn limits` / `slide limits`
  (`lo:hi`, `:90`, empty = none) are hard stops.
- What drives a value — wire it into `turn` (degrees) or `slide` (mm):
  `Keyframes` (`0:0, 2:180, 3:180, 5:0` seconds:value, linear/smooth/step), a
  `Motion`, a number, or `rpm`. Nothing wired = DRIVEN by gears/follows/pins.
- `Coupling` — a value as a FUNCTION of another joint's: `source` = the Joint,
  `of` turn|slide, `law` in x (degrees or mm) and t (seconds): `4.7*sind(x)`,
  `-2*x`, `clamp(x-30, 0, 60)`, `a if x > 30 else b`. **`sind cosd tand
  asind… take DEGREES; `sin cos…` are radians.** Or `table` `0:0, 30:1.2, 90:4.7`
  (a cam; or wire `xs`/`ys` lists computed in a CodeBlock). No source = a
  function of time. Use this instead of approximating with a fake pivot.
- `Follower(against)` — a value decided by CONTACT, wired into `turn`/`slide`
  like a Keyframes: a spring pushes it `toward` min|max of `range` (empty =
  the joint's limits) and it stops where its body touches `against`'s — a cam
  follower, a free half held on a rib, a latch on its ramp — solved per frame
  on the real geometry. `toward max` with no spring in mind = "how far can it
  go" (the travel to contact). Report: `follower …: lo–hi (in contact N
  frames, free at its stop M)`, `JAMMED` if it overlaps even at the far end.
- **Files are as MODELLED**: a Mechanism's `export pose` defaults to `model` —
  Export nodes, ⬇ and the 📦 bundle write each body where it was modelled,
  whatever `t` the slider shows; `at t` exports the pose on screen. Never
  reset `t` to export, and never export through a copy of the parts.
- **A file the client can play**: `Export Animation` (wire the Mechanism's
  `result`) writes one animated `.glb` — each body a node, the part as
  modelled, the motion as the same keyframes /view plays; metres and Y-up, so
  Windows 3D Viewer, Blender, `<model-viewer>` and phone AR open it as is.
  It lands in the project's `exports/` like any Export node.
- **Show it, do not paste it**: `cad_snapshot` a graph with a Mechanism and send
  the `/view` link — the player has **⌇ Gioco**, the clearance of every checked
  pair along t (gap above zero, overlap depth below, declared clearances dashed,
  the bisected first contact marked; click = go there), and ✂ Sezione cuts the
  moving parts live. The same numbers are in the report and in
  `view.previews[<mechanism>].bodies[0].anim.clearance`.
- `Swept Volume(shape, frame?)` — the space a moving body sweeps, as a mesh:
  `shape` = one Mechanism body (`List Item` on the Mechanism's `result`, index
  = order of its joints), or an Animate / Drop-scene body. Poses sampled so
  nothing moves more than `step` mm between two. With `frame` = another body,
  the sweep is RELATIVE to it and (coords `model`) lands where that part was
  MODELLED: `Mesh Subtract` it from the shape you wired into the frame's Joint
  = the pocket the moving part needs; re-check with a second Mechanism on the
  carved part (`examples/swing-pocket`). For a printing gap, sweep a part grown
  by the gap. Do NOT union 45 hand-posed copies.
- `follows` + `ratio` on a Joint: linear turn coupling (belt, splined cluster,
  reversal). `SpurGear`s on different Joints find their mesh from geometry.
- `RingGear` (internal teeth) and `Rack` mesh with a SpurGear the same way —
  place them and the Mechanism finds the pair, ratio and tooth phase. Ring:
  centres m·(ring − pinion)/2 apart, same sense of rotation; a planetary set =
  sun + planets (Joints with the CARRIER as `parent`) + ring, sun + 2·planet =
  ring teeth, drive any one member and fix another. Rack: `at` = its start on
  the pitch line, along +X, teeth +Y; pinion on Z, centre m·z/2 above. Put the
  rack on a prismatic Joint (no slide: the pinion decides it, π·m·z per turn;
  a slide: it turns the pinion) or a fixed one (a track a pinion on a sliding
  carriage rolls along). `examples/planetary-rack`.
- HELICAL: `helix` (°, + = right hand) on SpurGear / RingGear / Rack. `module`
  is then the NORMAL module: pitch Ø = m·z/cos(helix), so centre distances
  grow by 1/cos(helix) — place them there. Two external helicals: equal and
  OPPOSITE helices; a ring and its pinion, or a rack and its pinion: the SAME.
  A pair placed in mesh with the wrong hand is an error naming the angle that
  fits.
- `BevelGear(teeth, mate_teeth, shaft_angle)` — turns the motion through an
  angle. `at` = the APEX (where the two axes cross), teeth along `axis` from it
  (`axis` takes -x/-y/-z too). The pair = two BevelGears on the SAME `at`,
  teeth/mate swapped, axes `shaft_angle` apart (z and x for 90°). `module` is
  at the outer end. `examples/bevel-helical` (helical pair + bevel pair on one
  shaft: a right-angle drive).
- `NOT IN MESH A – B: …` in the report = two gears of the same module that
  never meshed but sit within reach of it: it says what is off (centre
  distance, a rack's pitch line, faces missing, a bevel's apex or shaft angle)
  and the move that fixes it. Read it before "no gear pairs". A pinion is in
  mesh with a rack as long as its teeth can reach a rack tooth (so a pinion on
  the rack's very edge drives it); `OUT OF MESH t=…` says when one leaves it.
- `Pin(a, b, at)` — a point two bodies share: closes a loop (four-bar,
  slider-crank); the free bodies are solved every frame — free angles AND the
  slide of an undriven prismatic Joint in the loop (the piston: give it no
  slide, the Pin decides it; `examples/slider-crank`). A slider cannot turn a
  crank through its dead point — model the crank off it if the slide drives.
- `Contact(a, b, mode)` — a RULE for one pair in the collision check, wired
  into the Mechanism like a Pin: `expected` (meant to touch: a pin in its bush,
  a detent pressing on purpose — listed, never counted; "NEVER touches" if it
  does not), `ignore`, `clearance` + `gap` mm (must stay ≥ gap over the WHOLE
  motion, start included: the print-in-place 0.3 mm). Declare these before you
  read the report, or the report is noise.
- `Mechanism(joints…, t)` — wire every Joint, Pin and Contact in; the parents,
  sources and followed joints join by themselves. `result` = the bodies posed
  at `t` (a Scene: the editor scrubs it at 60 fps, /view plays it with ▶);
  `report` → a Panel/Display; `clash` = the overlap at `t` as a mesh.
  `contact precision` (mm, default 0.02): bodies are meshed to this ABSOLUTE
  chordal tolerance for contacts, collisions and gaps — keep it well under the
  smallest gap you check (0.01 for a 0.2 mm print-in-place clearance).

Read the `report`: drivers, `coupling:` lines, angles and slides at t, then
the collision check over `check` sampled frames:
`FIRST contact at t=… — <every joint's angle/slide>` (bisected between frames:
the real angle where it starts, e.g. "how far can the lid open"), then the
first sampled frame inside with its volume, `~depth` (2V/A of the overlap —
the penetration of a thin overlap) and the overlap's centroid `at (x, y, z)`;
`collisions while moving` per pair (interval, frames, peak mm³, depth, where);
`CLEARANCE A × B ≥ g: FAIL — min … at t=…` / `clearance … ok, min …`;
`expected contact …`; `ignored: …`; `closest approach (within 1 mm, not
touching)` for undeclared pairs that come close; pairs already overlapping at
the START (t=0) listed apart (designed contact or a CAD clash — declare it).
`LIMIT` (a driver/coupling held at its stop),
`PAST LIMIT` (a value carried through gears/pins beyond its stop: limit the
driver), `CONFLICT` (two couplings disagree, a locked loop, a gear trying to
turn a prismatic), `LOOP OPEN` (a pin that cannot close: a dead point).

To check a pose numerically: set `t` and `cad_measure` the bodies as
`mech[k]` (one entry per shape, bodies in the order the report lists them). Keep `t` at the pose that
should be exported (the assembled one) — the bodies are posed at `t`.

Examples: `swing-pocket` (a lever's swept volume carved out of the block it
swings into; the second Mechanism proves it passes), `cam-follower` (an eccentric cam and a spring-loaded tappet: the
tappet's motion comes out of the contact, s = e·(cos θ − 1) − 1 to 0.002 mm),
`hinge-slide` (a folding half that turns about the hinge AND slides
4.7·sin θ along its own axis — Coupling + parent), `gearbox-2-speed` (gears
that mesh by geometry, shifting).

