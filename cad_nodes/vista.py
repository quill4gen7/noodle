"""👁 Vista on the server side — the `vista=` grammar, for the agent's surfaces.

The look itself lives in `webui/viewer.js` (`setVista`), and its grammar in
`webui/view-vista.js` (`parseVista` / `formatVista`): comma-separated tokens, any
order, each naming a value. This module mirrors that grammar in pure Python so
`/screenshot`, `cad_screenshot` and `cad_snapshot` can VALIDATE what an agent
passes before a browser is touched (PLAN_VIEW_VISTA §5, F3).

One difference, on purpose: in the browser an unknown token is skipped (a link
written by a later version must still open); here it is an error that lists the
valid tokens — an agent typing `vista=clear` wants to be told, not handed a
picture that silently ignored it.

The style tokens (`real clean clay xray wire`, `edges noedges`) belong to F2;
they are accepted and passed through to `setVista` as `style` / `edges`, which a
viewer that does not draw styles yet simply ignores.
"""

from __future__ import annotations

from typing import Optional

# key -> {token: value}. Keep in step with VISTA_TOKENS in webui/view-vista.js.
TOKENS: dict = {
    "bg": {"dark": "dark", "light": "light", "studio": "studio"},
    "floor": {"grid": "grid", "shadow": "shadow", "none": "none"},
    "under": {"z0": False, "under": True},
    "axes": {"axes": True, "noaxes": False},
    "headlight": {"head": True, "nohead": False},
    "style": {"real": "real", "clean": "clean", "clay": "clay",
              "xray": "xray", "wire": "wire"},
    "edges": {"edges": True, "noedges": False},
}

_KEY_OF = {tok: key for key, m in TOKENS.items() for tok in m}


def valid_tokens() -> list:
    return [tok for m in TOKENS.values() for tok in m]


def _tokens(s) -> list:
    if s is None:
        return []
    if not isinstance(s, str):
        raise ValueError("vista must be a string of comma-separated tokens, "
                         "e.g. 'clean,light,none'")
    return [t.strip().lower() for t in s.split(",") if t.strip()]


def parse_vista(s: Optional[str]) -> Optional[dict]:
    """`'clean,light,none'` → `{'style': 'clean', 'bg': 'light', 'floor': 'none'}`.

    Only the keys the string names: the viewer starts from /view's default
    (`VISTA_VIEW`) and merges these on top. Empty / None → None, which means
    NO vista at all — the editor's own look (fixed grid at Z=0, axes, origin).
    Two tokens for the same key: the last one wins, as in the browser.
    Unknown token → ValueError naming the valid ones."""
    toks = _tokens(s)
    if not toks:
        return None
    out: dict = {}
    bad = [t for t in toks if t not in _KEY_OF]
    if bad:
        raise ValueError(
            "unknown vista token%s %s — valid: %s (comma-separated, any order; "
            "e.g. vista=clean,light,none)"
            % ("s" if len(bad) > 1 else "", ", ".join(repr(t) for t in bad),
               " ".join(valid_tokens())))
    for t in toks:
        k = _KEY_OF[t]
        out[k] = TOKENS[k][t]
    return out


def normalize_vista(s: Optional[str]) -> str:
    """The canonical spelling for a link hash: validated, lower case, one token
    per key (the last one given), in the order given. '' when empty."""
    toks = _tokens(s)
    parse_vista(",".join(toks))            # raises on an unknown token
    last = {}
    for t in toks:
        last[_KEY_OF[t]] = t
    seen, out = set(), []
    for t in toks:
        k = _KEY_OF[t]
        if last[k] == t and k not in seen:
            seen.add(k)
            out.append(t)
    return ",".join(out)
