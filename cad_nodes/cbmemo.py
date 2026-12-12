"""cbmemo — memo INSIDE a CodeBlock, one entry per section range.

A CodeBlock is one node, so the graph memo (Transpiler._memo_plan) holds it as a
whole: change one `#@param` and the block re-runs from its first line. On a long
block (porta-doccino-barca: 1100 lines, the two shells ~60 s of it) that is the
whole cost of every edit, even when the change only touches a knob made at the
bottom.

This module rewrites the block's body (pure `ast`, no build123d) so each
contiguous range of a section (`sections.analyze`: header comments, else the
variable a group of statements builds) becomes

    _cbm = _memo_get('cbs:<key>')
    if _cbm is None:
        <the section's statements, unchanged>
        _memo_put('cbs:<key>', _cbm_save(locals(), (<names it writes>)))
    else:
        if 'a' in _cbm: a = _cbm_load(_cbm['a'])
        ...

`<key>` = sha1 of the range's source + for every name it reads, WHO made that
value: the key of the range that last wrote it, or the call-site literal of a
`#@param`, or the memo key of the wire feeding an input. Calling a helper
defined in the block reads the helper's own key (its source) AND its free
variables at the call site (Python binds them when it runs). So editing
`maniglia()` changes only the ranges that call it and what follows from them:
the shells, built before and without it, are restored from the store.

Writes = names bound at top level + names changed in place: `x.append(...)`
(and the other mutators), `x[i] = …`, `x.attr = …`, `x.move(…)`, and the free
names a called helper mutates. Values are stored and restored through
`_cbm_save` / `_cbm_load` (PREAMBLE), which copy lists/dicts and give every
build123d shape its own wrapper — so a later `x.move()` on a restored shape
cannot reach into the store.

A range is NOT wrapped (it runs every time, but stays keyed so what follows can
still be restored) when it has no call at all (dimensions: cheaper to recompute
than to look up), prints / draws panels (side effects), contains a multi-line
string (re-indenting it would change it), or mutates a name the block never
binds. A range gets NO key (runs every time, and what reads its writes runs
too) when it uses `random.`, `global`/`nonlocal`, `return`/`yield`, `del` of a
name, `locals()`/`globals()`/`exec`/`eval`, or reads a value whose maker has no
key. `#@nomemo` anywhere in the block, or NOODLE_CB_MEMO=0, turns it all off.
"""
from __future__ import annotations

import ast
import hashlib
import os

from . import sections as _sec

_MUTATORS = _sec._MUTATORS | {"move", "locate", "relocate", "clean", "fix",
                              "popitem", "rotate_in_place"}
_NOKEY = ("random.", "locals()", "globals()", "exec(", "eval(", "__sec_mark__",
          "__cbt_", "input(", "time.time", "datetime.")
_SIDEFX = ("print(", "_panel(", "_probe(", "_gate(", "_out(", "export_", "_export",
           "show(", "show_object(")


def enabled(code: str) -> bool:
    return (os.environ.get("NOODLE_CB_MEMO", "1") != "0"
            and "#@nomemo" not in (code or ""))


def _walk_no_defs(node: ast.AST):
    """ast.walk that does not enter nested def/class bodies (they run later)."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        yield node
        todo = list(node.decorator_list)
        if not isinstance(node, ast.ClassDef):
            todo += [d for d in node.args.defaults + node.args.kw_defaults if d is not None]
    else:
        todo = [node]
    while todo:
        n = todo.pop()
        yield n
        for c in ast.iter_child_nodes(n):
            if isinstance(c, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and c is not node:
                # its decorators and defaults DO run now
                todo.extend(c.decorator_list)
                if not isinstance(c, ast.ClassDef):
                    todo.extend(d for d in c.args.defaults + c.args.kw_defaults if d is not None)
                continue
            todo.append(c)


def _root_name(n: ast.AST) -> str | None:
    while isinstance(n, (ast.Attribute, ast.Subscript)):
        n = n.value
    return n.id if isinstance(n, ast.Name) else None


def _mutated(node: ast.AST, walker=_walk_no_defs) -> set[str]:
    out: set[str] = set()
    for n in walker(node):
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and n.func.attr in _MUTATORS):
            r = _root_name(n.func.value)
            if r:
                out.add(r)
        elif isinstance(n, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            tgts = n.targets if isinstance(n, ast.Assign) else [n.target]
            for t in tgts:
                for e in ast.walk(t):
                    if isinstance(e, (ast.Attribute, ast.Subscript)) and isinstance(e.ctx, ast.Store):
                        r = _root_name(e)
                        if r:
                            out.add(r)
        elif isinstance(n, ast.Delete):
            for t in n.targets:
                if isinstance(t, (ast.Attribute, ast.Subscript)):
                    r = _root_name(t)
                    if r:
                        out.add(r)
    return out


def _inner_locals(node: ast.AST) -> set[str]:
    """Names local to a lambda or a comprehension inside `node` (their own
    scope: `[s.move(p) for s in parts]` changes no block-level `s`)."""
    out = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Lambda):
            a = n.args
            out |= {x.arg for x in a.args + a.kwonlyargs + a.posonlyargs}
        elif isinstance(n, ast.comprehension):
            out |= {e.id for e in ast.walk(n.target) if isinstance(e, ast.Name)}
    return out


def _multiline_strings(text: str, first_line: int, tree_part: list) -> bool:
    """A string TOKEN spanning lines that is not a docstring: re-indenting the
    range would change its value. (A parenthesised run of one-line f-strings
    is fine: its newlines are outside the literals.)"""
    import io
    import tokenize
    docs = set()
    for st in tree_part:
        for n in ast.walk(st):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                b = n.body
                if b and isinstance(b[0], ast.Expr) and isinstance(b[0].value, ast.Constant):
                    docs.add(b[0].value.lineno - first_line + 1)
        if isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant):
            docs.add(st.value.lineno - first_line + 1)
    try:
        start = None
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            name = tokenize.tok_name.get(tok.type, "")
            if name == "STRING" and tok.start[0] != tok.end[0] and tok.start[0] not in docs:
                return True
            if name == "FSTRING_START":
                start = tok.start[0]
            elif name == "FSTRING_END" and start is not None and tok.end[0] != start:
                return True
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return True
    return False


def _binds(node: ast.stmt) -> set[str]:
    """Names this top-level statement binds in the block's scope."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return {node.name}
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return {(a.asname or a.name).split(".")[0] for a in node.names}
    out = set()
    for n in _walk_no_defs(node):
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
            out.add(n.id)
        elif isinstance(n, ast.NamedExpr) and isinstance(n.target, ast.Name):
            out.add(n.target.id)
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n is not node:
            out.add(n.name)
        elif isinstance(n, ast.ExceptHandler) and n.name:
            out.add(n.name)
    # comprehension targets live in their own scope
    for n in _walk_no_defs(node):
        if isinstance(n, ast.comprehension):
            out -= {e.id for e in ast.walk(n.target) if isinstance(e, ast.Name)} - _plain_binds(node)
    return out


def _plain_binds(node: ast.stmt) -> set[str]:
    out = set()
    for n in _walk_no_defs(node):
        if isinstance(n, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.For, ast.AsyncFor)):
            tgts = (n.targets if isinstance(n, ast.Assign) else [n.target])
            for t in tgts:
                out |= {e.id for e in ast.walk(t) if isinstance(e, ast.Name)}
    return out


def _reads(node: ast.stmt) -> set[str]:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        # the def itself: decorators/defaults now, the body when called
        out = set()
        for d in node.decorator_list:
            out |= {n.id for n in ast.walk(d) if isinstance(n, ast.Name)}
        if not isinstance(node, ast.ClassDef):
            for d in node.args.defaults + node.args.kw_defaults:
                if d is not None:
                    out |= {n.id for n in ast.walk(d) if isinstance(n, ast.Name)}
        return out
    return {n.id for n in _walk_no_defs(node)
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}


def _calls(node: ast.stmt) -> set[str]:
    return {n.func.id for n in _walk_no_defs(node)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}


def _has_call(node: ast.stmt) -> bool:
    return any(isinstance(n, ast.Call) for n in _walk_no_defs(node))


def _fn_free(fn) -> set[str]:
    """Free names of a def or lambda (read when it RUNS, not when defined)."""
    a = fn.args
    params = {x.arg for x in a.args + a.kwonlyargs + a.posonlyargs}
    if a.vararg:
        params.add(a.vararg.arg)
    if a.kwarg:
        params.add(a.kwarg.arg)
    body = fn.body if isinstance(fn.body, list) else [fn.body]
    loads, stores = set(), set(params)
    for b in body:
        for n in ast.walk(b):
            if isinstance(n, ast.Name):
                (loads if isinstance(n.ctx, ast.Load) else stores).add(n.id)
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                stores.add(n.name)
            elif isinstance(n, ast.arg):
                stores.add(n.arg)
    gl = set()
    for b in body:
        for n in ast.walk(b):
            if isinstance(n, (ast.Global, ast.Nonlocal)):
                gl |= set(n.names)
    return (loads - stores) | gl


def _fn_mutates(fn) -> set[str]:
    body = fn.body if isinstance(fn.body, list) else [fn.body]
    out = set()
    for b in body:
        out |= _mutated(b, ast.walk)
    return out


def plan(body_lines: list[str], code: str, arg_tokens: dict, extra: str = "") -> list[dict] | None:
    """The chunks of a CodeBlock body: [{start, end (0-based body line idx,
    inclusive), key|None, wrap, writes}] — or None when the block can't be
    memoized at all (does not parse). `arg_tokens` = {function argument name:
    token str, or None when its value has no stable identity}."""
    src = "\n".join(body_lines)
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return None
    if not tree.body:
        return None
    # sections of the ORIGINAL block (the #@param lines included), by line
    ana = _sec.analyze(code)
    if ana.get("error"):
        return None
    # body line k (1-based) -> original line: the #@param lines were dropped
    from .transpiler import _codeblock_body  # local: transpiler imports us
    _b, orig = _codeblock_body(code)
    if len(orig) != len(body_lines):
        return None
    sec_of_line = {}
    for si, s in enumerate(ana["sections"]):
        for a, b in s["ranges"]:
            for ln in range(a, b + 1):
                sec_of_line[ln] = si

    stmts = tree.body
    first_line = []
    for st in stmts:
        lo = min([st.lineno] + [d.lineno for d in getattr(st, "decorator_list", [])])
        first_line.append(lo)
    # group consecutive statements of one section
    groups: list[list[int]] = []
    prev = object()
    for i, st in enumerate(stmts):
        sec = sec_of_line.get(orig[st.lineno - 1], -1)
        if groups and sec == prev:
            groups[-1].append(i)
        else:
            groups.append([i])
        prev = sec

    funcs: dict[str, ast.AST] = {}
    for st in stmts:
        if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
            funcs[st.name] = st
        elif (isinstance(st, ast.Assign) and isinstance(st.value, ast.Lambda)
              and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name)):
            funcs[st.targets[0].id] = st.value
    free = {n: _fn_free(f) for n, f in funcs.items()}
    fmut = {n: _fn_mutates(f) for n, f in funcs.items()}

    def called_closure(names: set[str]) -> tuple[set[str], set[str], set[str]]:
        """(helpers called, their free names, the free names they mutate)."""
        seen, fr, mu, todo = set(), set(), set(), [n for n in names if n in funcs]
        while todo:
            f = todo.pop()
            if f in seen:
                continue
            seen.add(f)
            for v in free[f]:
                if v in funcs:
                    todo.append(v)
                fr.add(v)
            mu |= fmut[f] & free[f]
        return seen, fr, mu

    block_binds = set()
    for st in stmts:
        block_binds |= _binds(st)
    block_binds |= set(arg_tokens)

    token: dict[str, str | None] = dict(arg_tokens)   # name -> who made its value
    lines_src = src.splitlines()
    chunks = []
    for g in groups:
        sts = [stmts[i] for i in g]
        start = first_line[g[0]] - 1
        end = (sts[-1].end_lineno or sts[-1].lineno) - 1
        text = "\n".join(lines_src[start:end + 1])
        reads, writes, calls = set(), set(), set()
        bad = any(m in text for m in _NOKEY)
        multiline = _multiline_strings(text, start + 1, sts)
        for st in sts:
            r = _reads(st)
            c = _calls(st)
            helpers, hfree, hmut = called_closure(c | (r & set(funcs)))
            reads |= r | hfree | helpers
            calls |= c
            writes |= _binds(st) | (_mutated(st) - (_inner_locals(st) - _plain_binds(st))) | hmut
            for n in ast.walk(st):
                if isinstance(n, (ast.Global, ast.Nonlocal, ast.Return, ast.Yield,
                                  ast.YieldFrom, ast.Await)):
                    if not _inside_def(st, n):
                        bad = True
                elif isinstance(n, ast.Delete) and any(isinstance(t, ast.Name) for t in n.targets):
                    if not _inside_def(st, n):
                        bad = True
            if any("random." in (ast.get_source_segment(src, funcs[h]) or "")
                   for h in helpers):
                bad = True
        key = None
        if not bad:
            parts = [text, extra]
            for n in sorted(reads):
                if n in token:
                    t = token[n]
                    if t is None:
                        parts = None
                        break
                    parts.append(f"{n}={t}")
                # never bound by the block and not an argument: a builtin or a
                # PREAMBLE/build123d name — stable code, its name is enough
            if parts is not None:
                key = hashlib.sha1("\x00".join(parts).encode()).hexdigest()[:16]
        own_writes = sorted(w for w in writes if w in block_binds)
        foreign = writes - block_binds
        wrap = (key is not None and any(_has_call(st) for st in sts)
                and not any(m in text for m in _SIDEFX)
                and not multiline
                and not foreign and bool(own_writes)
                and not all(isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef,
                                            ast.ClassDef, ast.Import, ast.ImportFrom))
                            for st in sts))
        for w in writes:
            token[w] = f"@{key}" if key else None
        chunks.append({"start": start, "end": end, "key": key, "wrap": wrap,
                       "writes": own_writes})
    return chunks


def _inside_def(top: ast.stmt, target: ast.AST) -> bool:
    """Whether `target` sits inside a nested def/lambda of `top`."""
    for n in ast.walk(top):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)) and n is not top:
            if any(x is target for x in ast.walk(n)):
                return True
    if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return True
    return False


def rewrite(body_lines: list[str], orig: list[int], chunks: list[dict],
            prefix: str = "") -> tuple[list[str], list]:
    """The body with every `wrap` chunk inside its memo lookup, and the line
    map (original block line per emitted line, None for the injected ones)."""
    out: list[str] = []
    omap: list = []
    by_start = {c["start"]: c for c in chunks if c["wrap"]}
    i = 0
    n = len(body_lines)
    while i < n:
        c = by_start.get(i)
        if c is None:
            out.append(body_lines[i])
            omap.append(orig[i])
            i += 1
            continue
        k = f"cbs:{prefix}{c['key']}"
        names = tuple(c["writes"])

        def inj(line):
            out.append(line)
            omap.append(None)
        inj(f"_cbm = _memo_get({k!r})")
        inj("if _cbm is None:")
        for j in range(c["start"], c["end"] + 1):
            out.append(("    " + body_lines[j]) if body_lines[j].strip() else body_lines[j])
            omap.append(orig[j])
        inj(f"    _memo_put({k!r}, _cbm_save(locals(), {names!r}))")
        inj("    _cbm_stat(False)")
        inj("else:")
        for nm in names:
            inj(f"    if {nm!r} in _cbm: {nm} = _cbm_load(_cbm[{nm!r}])")
        inj("    _cbm_stat(True)")
        i = c["end"] + 1
    return out, omap
