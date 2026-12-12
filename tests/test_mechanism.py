"""Mechanism — gears that find each other, a gearbox that shifts, and the wiring.

Pure-Python: no build123d, no manifold3d. The kinematics (`_keyframes`,
`_scalar_track`, `_joint`, `_mechanism`) are lifted out of the PREAMBLE and run
on stand-in shapes that carry the same `_noodle_gear` data a SpurGear attaches,
with the collision check off (it is manifold3d's, and was measured in the
worker — PLAN_MECHANISM.md). What is pinned here is what goes wrong SILENTLY:
a wrong ratio or a sign flip still animates smoothly, and an animation that is
wrong is worse than none when it is used to look for interferences.
"""

import json
import math
from pathlib import Path

from types import SimpleNamespace

import pytest

np = pytest.importorskip("numpy")

from cad_nodes import catalog
from cad_nodes.casts import WIRE_DATA, WIRE_MESH, WIRE_SOLID
from cad_nodes.graph import Graph
from cad_nodes.transpiler import PREAMBLE, transpile

EXAMPLE = Path(__file__).resolve().parents[1] / "cad_nodes/examples/gearbox-2-speed.json"


class _Shape:
    """Stands in for a build123d shape: takes attributes, copies on moved()."""
    def __init__(self, gear=None):
        if gear:
            self._noodle_gear = gear

    def moved(self, _loc):
        return _Shape()


def _ns():
    def cut(a, b):
        return PREAMBLE[PREAMBLE.index(a):PREAMBLE.index(b)]
    src = cut("def _mat_quat(", "def _container_motion(") + \
        cut("def _gear_profile(", "def _aero_dirs(") + \
        cut("def _axis_angle(", "def " + PREAMBLE.split("def _axis_angle(")[1]
            .split("\ndef ")[1].split("(")[0] + "(")
    ns = {"math": math,
          "_drop_apply": lambda s, B, o, ops: _Shape(),
          "_is_mesh": lambda s: False,
          "Location": lambda *a: None,
          "_pt": lambda v: None if v is None else SimpleNamespace(X=v[0], Y=v[1], Z=v[2])}
    exec(compile(src, "<preamble:mechanism>", "exec"), ns)
    return ns


NS = _ns()


def gear(z, m=2.0, width=8.0, center=(0, 0, 0), axis=(0, 0, 1), xref=(1, 0, 0)):
    return _Shape({"z": z, "m": m, "width": width, "pa": 20.0,
                   "center": list(center), "axis": list(axis), "xref": list(xref),
                   "loc": np.eye(4).tolist()})


def joint(shapes, name, **kw):
    return NS["_joint"](shapes, _id=name, _name=name, **kw)


def turns(keys):
    return NS["_keyframes"](keys)


def solve(joints, t=1.0, engage="clash", **kw):
    return NS["_mechanism"](joints, t, 0.0, 0.0, engage, 0, **kw)


def at(trace, name, tau):
    """A body's turn (degrees) at the frame nearest tau seconds."""
    k = trace["names"].index(name)
    i = min(range(len(trace["times"])), key=lambda i: abs(trace["times"][i] - tau))
    return trace["turn"][k][i]


# --- catalog contract ------------------------------------------------------
def test_registered_in_the_mechanism_category():
    for t in ("SpurGear", "Joint", "KeyframeMotion", "Mechanism"):
        assert catalog.get(t).category == "mechanism"


def test_mechanism_has_three_outputs_and_a_timeline():
    d = catalog.get("Mechanism")
    assert [(s.name, s.wire_type) for s in d.outputs] == [
        ("result", WIRE_SOLID), ("report", WIRE_DATA), ("clash", WIRE_MESH)]
    assert d.input("joints").multiple
    assert d.gizmo["kind"] == "timeline"


def test_spur_gear_places_itself_with_at_not_origin():
    """Like Thread: the gear's data rides on its Location, so the node must
    place the gear itself — an emitter-wrapped `origin` would not be recorded."""
    names = [s.name for s in catalog.get("SpurGear").inputs]
    assert "at" in names and "origin" not in names


def test_the_editor_scrubs_a_mechanism_live():
    html = (Path(__file__).resolve().parents[1] / "webui/nodes.html").read_text()
    line = next(l for l in html.splitlines() if "const TIMELINE_NODES" in l)
    assert "'Mechanism'" in line


# --- emission --------------------------------------------------------------
def test_example_transpiles_with_owners_and_one_solve():
    g = Graph.from_dict(json.loads(EXAMPLE.read_text()))
    g.validate()
    src = transpile(g)
    j_in = next(l for l in src.splitlines() if "@node:j_in " in l)
    # every shape of the body names the node that drew it, in wiring order
    assert "['in20', 'in30', 'sh_in'], 'j_in', 'Primario', None," in j_in
    calls = [l for l in src.splitlines() if "_mechanism(" in l and "def " not in l]
    assert len(calls) == 1                     # report and clash read the same plan
    assert "'clash'" in calls[0]


# --- the gear --------------------------------------------------------------
def test_gear_profile_spans_root_to_tip():
    z, m = 20, 2.0
    pts = NS["_gear_profile"](z, m)
    r = [math.hypot(x, y) for x, y in pts]
    assert max(r) == pytest.approx(m * z / 2 + m)
    assert min(r) == pytest.approx(m * z / 2 - 1.25 * m)
    # rotationally periodic: as many points per tooth for every tooth
    assert len(pts) % z == 0


def test_backlash_thins_the_tooth_by_the_right_angle():
    """Backlash comes off the tooth, not out of thin air: tooth 0's angular
    width at the tip shrinks by backlash / pitch radius (half per flank)."""
    z, m = 20, 2.0
    ra = m * z / 2 + m

    def tip_width(b):
        pts = NS["_gear_profile"](z, m, _backlash=b)
        tooth0 = pts[:len(pts) // z]
        tip = [math.atan2(y, x) for x, y in tooth0
               if abs(math.hypot(x, y) - ra) < 1e-9]
        return max(tip) - min(tip)
    assert tip_width(0.0) - tip_width(0.2) == pytest.approx(0.2 / (m * z / 2))


# --- keyframes -------------------------------------------------------------
def test_keyframes_parse_sort_and_interpolate():
    plan = NS["_keyframes"]("2:10; 0:0\n1:4")
    assert plan["times"] == [0.0, 1.0, 2.0]
    f, end = NS["_scalar_track"](plan, [0, 0, 1], "turn")
    assert end == 2.0
    assert f(-1) == 0 and f(0.5) == pytest.approx(2.0) and f(1.5) == pytest.approx(7.0)
    assert f(99) == 10
    step, _ = NS["_scalar_track"](NS["_keyframes"]("0:0, 1:5", _interp="step"),
                                  [0, 0, 1], "turn")
    assert step(0.99) == 0 and step(1.0) == 5


def test_keyframes_from_wired_lists_and_their_errors():
    plan = NS["_keyframes"]("ignored", [0, 1], [3, 4])
    assert plan["values"] == [3.0, 4.0]
    with pytest.raises(ValueError, match="same length"):
        NS["_keyframes"]("", [0, 1], [3])
    with pytest.raises(ValueError, match="time:value"):
        NS["_keyframes"]("0:0, 7")


def test_a_motion_drives_a_joint_along_its_own_axis():
    """A Motion node's rotation is read ABOUT the joint's axis: rotate z 90 is
    90° for a z joint and nothing at all for an x joint."""
    plan = {"move": [0, 0, 5], "rot": [0, 0, 90], "pivot": None, "cycles": 0.0,
            "duration": 1.0, "delay": 0.0, "easing": "linear"}
    f, end = NS["_scalar_track"](plan, [0, 0, 1], "turn")
    assert end == 1.0 and f(1.0) == pytest.approx(90) and f(0.5) == pytest.approx(45)
    fx, _ = NS["_scalar_track"](plan, [1, 0, 0], "turn")
    assert fx(1.0) == 0
    fs, _ = NS["_scalar_track"](plan, [0, 0, 1], "slide")
    assert fs(1.0) == pytest.approx(5)


# --- the train -------------------------------------------------------------
def _train(third_angle_deg=60.0):
    m = 2.0
    a3 = math.radians(third_angle_deg)
    c2 = (m * (20 + 30) / 2, 0, 0)
    d = m * (30 + 15) / 2
    c3 = (c2[0] + d * math.cos(a3), d * math.sin(a3), 0)
    js = [joint([gear(20)], "A", _turn=turns("0:0, 1:360")),
          joint([gear(30, center=c2)], "B"),
          joint([gear(15, center=c3)], "C")]
    return js, {"A": (20, (0, 0)), "B": (30, c2), "C": (15, c3)}


def test_a_gear_train_turns_at_the_tooth_ratio():
    out = solve(_train()[0])
    tr = out["trace"]
    for name, ratio in (("B", -20 / 30), ("C", 20 / 15)):
        moved = at(tr, name, 1.0) - at(tr, name, 0.0)
        assert moved == pytest.approx(360 * ratio, abs=1e-6), name
    assert not tr["conflicts"]
    assert "ratio -0.6667" in out["report"]


def test_teeth_interleave_whatever_the_angle_of_the_line_of_centres():
    """The meshing condition, stated physically rather than in the solver's
    algebra: measure where the pitch point falls within a pitch of each gear
    (u = 0 on a tooth's centre line). A tooth of one must face a SPACE of the
    other, and rolling keeps it so: u_a + u_b = 1/2 (mod 1) at every frame."""
    for ang in (0.0, 37.0, 60.0, 135.0):
        js, geo = _train(ang)
        tr = solve(js)["trace"]
        for na, nb in (("A", "B"), ("B", "C")):
            (za, ca), (zb, cb) = geo[na], geo[nb]
            phi = math.atan2(cb[1] - ca[1], cb[0] - ca[0])
            for i in (0, 7, 33, 60):
                tha = math.radians(tr["turn"][tr["names"].index(na)][i])
                thb = math.radians(tr["turn"][tr["names"].index(nb)][i])
                ua = ((phi - tha) / (2 * math.pi / za)) % 1.0
                ub = ((phi + math.pi - thb) / (2 * math.pi / zb)) % 1.0
                r = (ua + ub - 0.5) % 1.0
                assert min(r, 1.0 - r) == pytest.approx(0.0, abs=1e-6), (ang, na, nb, i)


def test_antiparallel_axes_flip_the_sign_of_the_body_angle():
    """B's gear (and joint) points along −z: the same physical rotation reads as
    the opposite body angle. Getting this wrong mirrors the motion silently."""
    js = [joint([gear(20)], "A", _turn=turns("0:0, 1:360")),
          joint([gear(30, center=(50, 0, 0), axis=(0, 0, -1))], "B")]
    tr = solve(js)["trace"]
    assert at(tr, "B", 1.0) - at(tr, "B", 0.0) == pytest.approx(+240.0, abs=1e-6)


def test_follows_ties_two_bodies_with_a_ratio():
    js = [joint([gear(20)], "A", _turn=turns("0:0, 1:90"))]
    js.append(joint([_Shape()], "belt", _axis="z", _pivot=(0, 0, 0), _follows=js[0],
                    _ratio=-0.5))
    tr = solve(js)["trace"]
    assert at(tr, "belt", 1.0) == pytest.approx(-45.0)


def test_rpm_drives_with_no_plan_and_defaults_to_four_seconds():
    tr = solve([joint([gear(20)], "A", _rpm=60.0)])["trace"]
    assert tr["times"][-1] == pytest.approx(4.0)
    assert at(tr, "A", 1.0) == pytest.approx(360.0)


def test_a_locked_loop_is_reported_not_hidden():
    """Three equal gears whose centres form an equilateral triangle all mesh
    with each other — an odd loop, which cannot turn. Say so."""
    m, z = 2.0, 20
    d = m * z
    cs = [(0, 0, 0), (d, 0, 0), (d / 2, d * math.sqrt(3) / 2, 0)]
    js = [joint([gear(z, center=cs[0])], "A", _turn=turns("0:0, 1:90")),
          joint([gear(z, center=cs[1])], "B"),
          joint([gear(z, center=cs[2])], "C")]
    out = solve(js)
    assert out["trace"]["conflicts"]
    assert "CONFLICT" in out["report"]


def test_a_gear_off_its_joint_axis_is_an_error():
    with pytest.raises(ValueError, match="not on the joint's axis"):
        joint([gear(20), gear(20, center=(5, 0, 0))], "bad")


# --- the gearbox -----------------------------------------------------------
def _gearbox():
    """The example's geometry: input 20t (z 0) + 30t (z 30), sliding cluster
    40t (z 0) + 30t (z 12) on the output, centre distance 60 for both pairs."""
    k_in = turns("0:0, 8:720")
    fork = NS["_keyframes"]("0:0, 2.8:0, 3.6:9, 4.4:9, 5.2:18, 8:18", _interp="smooth")
    j_in = joint([gear(20), gear(30, center=(0, 0, 30))], "in", _turn=k_in)
    j_out = joint([_Shape()], "out", _axis="z", _pivot=(60, 0, 15))
    j_clu = joint([gear(40, center=(60, 0, 0)), gear(30, center=(60, 0, 12))],
                  "cluster", _slide=fork, _follows=j_out)
    return [j_in, j_clu, j_out]


@pytest.mark.parametrize("engage", ["clash", "snap"])
def test_the_gearbox_shifts_first_neutral_second(engage):
    tr = solve(_gearbox(), engage=engage)["trace"]
    rate = lambda a, b: -(at(tr, "out", b) - at(tr, "out", a)) / (90.0 * (b - a))
    assert rate(0.5, 2.5) == pytest.approx(0.5, abs=1e-6)        # 1st, 2:1
    assert at(tr, "out", 4.3) == pytest.approx(at(tr, "out", 3.7), abs=1e-9)  # N
    assert rate(5.5, 7.5) == pytest.approx(1.0, abs=1e-6)        # 2nd, 1:1
    # the cluster rides its splined shaft through all of it
    assert tr["turn"][tr["names"].index("cluster")] == tr["turn"][tr["names"].index("out")]


def test_clash_engages_continuously_and_snap_jumps():
    """The same shift, two answers, read on the frame where 2nd comes into
    mesh. snap: the output jumps by the whole phase error there. clash: it does
    not — the error is recovered over the entry stroke instead."""
    clash = solve(_gearbox(), engage="clash")["trace"]
    snap = solve(_gearbox(), engage="snap")["trace"]
    assert len(clash["events"]) == 1 and len(snap["events"]) == 1
    tau, _a, _b, err = snap["events"][0]
    assert 0.0 < abs(err) <= 360.0 / 30 / 2 + 1e-9          # at most half a pitch
    i = snap["times"].index(tau)
    k = snap["names"].index("out")
    assert snap["turn"][k][i] - snap["turn"][k][i - 1] == pytest.approx(err, abs=1e-6)
    assert abs(clash["turn"][k][i] - clash["turn"][k][i - 1]) < abs(err) / 2
    # and once fully engaged the two agree to the tooth: same mesh, same phase
    end_c, end_s = clash["turn"][k][-1], snap["turn"][k][-1]
    r = ((end_c - end_s) / 12.0) % 1.0
    assert min(r, 1.0 - r) == pytest.approx(0.0, abs=1e-6)


def test_the_baked_pose_is_the_trace_at_t():
    out = solve(_gearbox(), t=0.25)
    assert "t=0.250 (2.00 s)" in out["report"]
    assert all(getattr(b, "_noodle_anim", {}).get("kind") == "keys" for b in out["bodies"])
    assert len(out["bodies"]) == 5      # 2 + 2 gears + the output shaft


def test_shapes_wired_into_a_joint_are_not_auto_drawn_at_rest():
    """A Joint's output is a data wire, so by the plain auto rule every gear
    feeding it looked terminal and was drawn at its REST pose, under the posed
    copy the Mechanism draws — a ghost of each sliding body (seen at t=0.9 on
    gearbox-2-speed: the cluster twice). Only the Mechanism draws them."""
    src = transpile(Graph.from_dict(json.loads(EXAMPLE.read_text())))
    drawn = {l.split("[")[1].split("]")[0].strip("'")
             for l in src.splitlines() if l.strip().startswith("__previews__[")}
    assert drawn == {"mech"}


# --- closed loops (PLAN_MECHANISM.md point 4) ------------------------------
# creepyfinger-v4's four-bar, from its cinematica.json: the middle phalanx turns
# about J1, the distal one rides on it at J2 (parent), the rod is pinned to the
# shell at A and to the distal phalanx at B.
L1, ZJ, AX, AZ, BX, BZ = 55.0, 12.0, 2.0, 3.0, -12.0, 4.5


def _finger(keys):
    media = joint([_Shape()], "media", _axis="y", _pivot=(0, 0, ZJ),
                  _turn=turns(keys))
    dist = joint([_Shape()], "dist", _axis="y", _pivot=(L1, 0, ZJ), _parent=media)
    rod = joint([_Shape()], "rod", _axis="y", _pivot=(AX, 0, AZ))
    pin = NS["_pin"](rod, dist, (L1 + BX, 0, ZJ + BZ))
    return [media, dist, rod, pin]


def _closure(f):
    """The distal angle that closes the loop at flex f, found by bisection on
    the rod's length — an oracle that shares nothing with the solver."""
    def b_of(g):
        tt = -math.radians(f + g)
        jx, jz = L1 * math.cos(math.radians(f)), ZJ - L1 * math.sin(math.radians(f))
        return jx + BX * math.cos(tt) - BZ * math.sin(tt), jz + BX * math.sin(tt) + BZ * math.cos(tt)
    rod = math.hypot(L1 + BX - AX, ZJ + BZ - AZ)
    err = lambda g: math.hypot(b_of(g)[0] - AX, b_of(g)[1] - AZ) - rod
    lo, hi = -10.0, 80.0           # the assembly branch brackets the root here
    for _ in range(80):
        mid = (lo + hi) / 2
        if (err(lo) > 0) == (err(mid) > 0):
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def test_a_pinned_loop_closes_like_the_real_four_bar():
    tr = solve(_finger("0:0, 1:140"))["trace"]
    f, d = tr["turn"][0], tr["turn"][tr["names"].index("dist")]
    for i in range(0, len(f), 7):
        assert d[i] == pytest.approx(_closure(f[i]), abs=1e-4), f[i]
    # the numbers creepyfinger's own table gives (cinematica.json fl2)
    assert at(tr, "dist", 1.0) == pytest.approx(32.887, abs=1e-3)       # f=140


def test_the_loop_stays_on_its_branch_coming_back():
    tr = solve(_finger("0:0, 1:140, 2:0"))["trace"]
    k = tr["names"].index("dist")
    assert at(tr, "dist", 2.0) == pytest.approx(0.0, abs=1e-6)
    assert max(tr["turn"][k]) == pytest.approx(51.2, abs=0.3)            # peak ~f=90
    assert not tr["open"]


def test_past_the_dead_point_the_report_says_the_loop_is_open():
    """Below about -13.9 deg of flex no distal angle brings the rod back to
    its length: the four-bar is past its dead point. Say so — never draw a
    rod that has silently come off its pin."""
    out = solve(_finger("0:0, 1:-15"))
    assert out["trace"]["open"]
    assert "LOOP OPEN" in out["report"]
    first_open = out["trace"]["open"][0][0]
    assert -15 * first_open == pytest.approx(-13.9, abs=0.3)


def test_parents_that_form_a_loop_are_an_error():
    a = joint([_Shape()], "a", _axis="z", _pivot=(0, 0, 0))
    b = joint([_Shape()], "b", _axis="z", _pivot=(1, 0, 0), _parent=a)
    a["parent"] = b
    with pytest.raises(ValueError, match="parents form a loop"):
        solve([a, b])


def test_a_pin_needs_its_point():
    with pytest.raises(ValueError, match="needs `at`"):
        NS["_pin"](joint([_Shape()], "a", _axis="z", _pivot=(0, 0, 0)), None, None)


def test_a_planet_rides_its_carrier_and_rolls_on_a_fixed_sun():
    """A gear on a MOVING body: the phase is measured on the real tooth
    directions, so a planet on its carrier meshes with a fixed sun. Relative
    to the carrier it turns by +zs/zp of the carrier's angle."""
    zs, zp, m = 30, 15, 2.0
    sun = joint([gear(zs)], "sun", _kind="fixed")
    carrier = joint([_Shape()], "carrier", _axis="z", _pivot=(0, 0, 0),
                    _turn=turns("0:0, 1:90"))
    planet = joint([gear(zp, center=(m * (zs + zp) / 2, 0, 0))], "planet",
                   _parent=carrier)
    tr = solve([sun, carrier, planet])["trace"]
    moved = at(tr, "planet", 1.0) - at(tr, "planet", 0.0)
    assert moved == pytest.approx(90.0 * zs / zp, abs=1e-6)
    assert not tr["conflicts"]


def test_pins_join_the_ghost_rule_like_joints():
    from cad_nodes.transpiler import _GEOMETRY_CARRIERS
    assert {"Joint", "Pin"} <= _GEOMETRY_CARRIERS


# --- phase 2: typed joints, limits, couplings (PLAN_MECHANISM.md, Fase 2) ---
def couple(source, law="x", of="turn", table="", name="cpl"):
    return NS["_coupling"](source, of, law, table, None, None, name, name)


def _q2m(q):
    x, y, z, w = q
    return np.array([[1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
                     [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
                     [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]])


def _hinge(keys="0:0, 1:180", law="4.7*sind(x)", **kw):
    """The iPhone-Duo hinge (3dmodel4client, 2026-12-06): a half turns about
    the pin and, at the same time, slides 4.7·sin θ along its OWN long axis."""
    hinge = joint([_Shape()], "hinge", _axis="z", _pivot=(0, 0, 0),
                  _kind="revolute", _turn=turns(keys))
    half = joint([_Shape()], "half", _pivot=(0, 0, 0), _direction=(1, 0, 0),
                  _kind="prismatic", _parent=hinge, _slide=couple(hinge, law), **kw)
    return hinge, half


def test_a_half_slides_out_as_its_hinge_opens_exactly():
    hinge, half = _hinge()
    out = solve([half])                      # the parent joins by itself
    tr = out["trace"]
    k, h = tr["names"].index("half"), tr["names"].index("hinge")
    for i in range(0, len(tr["times"]), 9):
        th = tr["turn"][h][i]
        assert tr["slide"][k][i] == pytest.approx(4.7 * math.sin(math.radians(th)), abs=1e-9)
    # and the composed WORLD pose is R(θ)·(p + s·x̂): the slide rides the turn
    plan = out["bodies"][k]._noodle_anim          # one shape per body
    p0 = np.array([30.0, 5.0, 0.0])
    for i in range(0, len(plan["times"]), 11):
        th = math.radians(tr["turn"][h][i])
        s = 4.7 * math.sin(th)
        Rz = np.array([[math.cos(th), -math.sin(th), 0], [math.sin(th), math.cos(th), 0], [0, 0, 1]])
        want = Rz @ (p0 + [s, 0, 0])
        got = _q2m(plan["quat"][i]) @ p0 + np.asarray(plan["pos"][i])
        assert got == pytest.approx(want, abs=1e-9)
    assert "coupling: half.slide = 4.7*sind(x) of hinge.turn" in out["report"]


def test_a_cam_table_interpolates_and_holds_its_ends():
    hinge, half = _hinge(keys="0:0, 1:120")
    half["slide"] = couple(hinge, table="0:0, 30:1, 90:4, 100:4")
    tr = solve([half])["trace"]
    k, h = tr["names"].index("half"), tr["names"].index("hinge")
    for i, th in enumerate(tr["turn"][h]):
        want = float(np.interp(th, [0, 30, 90, 100], [0, 1, 4, 4]))
        assert tr["slide"][k][i] == pytest.approx(want, abs=1e-9)


def test_a_coupling_with_no_source_is_a_function_of_time():
    j = joint([_Shape()], "osc", _axis="z", _pivot=(0, 0, 0),
              _turn=couple(None, law="30*sind(360*x/2)"))
    tr = solve([j], **{})["trace"]
    assert at(tr, "osc", 0.5) == pytest.approx(30.0)
    assert at(tr, "osc", 1.5) == pytest.approx(-30.0)


def test_chained_couplings_solve_in_order_whatever_the_wiring_order():
    a = joint([_Shape()], "a", _axis="z", _pivot=(0, 0, 0), _turn=turns("0:0, 1:90"))
    b = joint([_Shape()], "b", _axis="z", _pivot=(50, 0, 0), _turn=couple(a, "2*x"))
    c = joint([_Shape()], "c", _axis="x", _pivot=(0, 50, 0), _slide=couple(b, "x/10"))
    tr = solve([c, b, a])["trace"]
    k = tr["names"].index("c")
    assert at(tr, "b", 1.0) == pytest.approx(180.0)
    assert tr["slide"][k][-1] == pytest.approx(18.0)


def test_couplings_that_depend_on_themselves_are_an_error():
    a = joint([_Shape()], "a", _axis="z", _pivot=(0, 0, 0))
    b = joint([_Shape()], "b", _axis="z", _pivot=(5, 0, 0), _turn=couple(a, "x"))
    a["turn"] = couple(b, "x")
    with pytest.raises(ValueError, match="couplings form a loop"):
        solve([a, b])


@pytest.mark.parametrize("law,msg", [
    ("4.7*sin(theta)", "unknown name 'theta'"),
    ("__import__('os')", "not a law function"),
    ("x.real", "no Attribute"),
    ("4.7*", "does not parse"),
    ("", "empty"),
])
def test_a_bad_law_fails_on_its_own_node_and_says_what_is_allowed(law, msg):
    with pytest.raises(ValueError, match=msg):
        couple(None, law=law)


def test_a_screw_advances_its_pitch_per_revolution():
    nut = joint([_Shape()], "nut", _axis="z", _pivot=(0, 0, 0), _kind="screw",
                _pitch=-1.25, _turn=turns("0:0, 1:720"))
    tr = solve([nut])["trace"]
    assert tr["slide"][0][-1] == pytest.approx(-2.5)
    assert "screw" in solve([nut])["report"]


@pytest.mark.parametrize("kw,msg", [
    (dict(_kind="revolute", _slide=1.0), "revolute joint only turns"),
    (dict(_kind="prismatic", _turn=1.0), "prismatic joint only slides"),
    (dict(_kind="prismatic", _rpm=10.0), "prismatic joint only slides"),
    (dict(_kind="screw"), "needs its `pitch`"),
    (dict(_kind="screw", _pitch=1.0, _slide=1.0), "unwire `slide`"),
    (dict(_pitch=1.0), "only used by kind screw"),
    (dict(_kind="hinge"), "use free, revolute"),
    (dict(_turn_limits="120"), "lo:hi"),
    (dict(_turn_limits="90:10"), "minimum is above"),
])
def test_joint_kinds_and_limits_are_checked_when_built(kw, msg):
    with pytest.raises(ValueError, match=msg):
        joint([_Shape()], "j", _axis="z", _pivot=(0, 0, 0), **kw)


def test_limits_parse_open_ends_and_unicode_minus():
    lim = NS["_limits"]
    assert lim("") is None
    assert lim("−30:120") == (-30.0, 120.0)
    assert lim(":90") == (None, 90.0)
    assert lim("-5..") == (-5.0, None)


def test_a_prismatic_joint_cannot_be_turned_by_a_gear():
    a = joint([gear(20)], "A", _turn=turns("0:0, 1:90"))
    b = joint([gear(20, center=(40, 0, 0))], "B", _kind="prismatic")
    out = solve([a, b])
    assert at(out["trace"], "B", 1.0) == 0.0
    assert "CONFLICT" in out["report"]


def test_a_decided_value_stops_at_its_limit_and_says_so():
    hinge = joint([_Shape()], "hinge", _axis="z", _pivot=(0, 0, 0),
                  _turn=turns("0:0, 1:150"), _turn_limits="0:120")
    out = solve([hinge])
    assert max(out["trace"]["turn"][0]) == pytest.approx(120.0)
    assert "LIMIT hinge turn held at its stop" in out["report"]
    assert "asked up to 150.00°" in out["report"]
    # and a coupled slide is stopped where IT is decided
    hinge, half = _hinge(_slide_limits=":3")
    tr = solve([half])["trace"]
    assert max(tr["slide"][tr["names"].index("half")]) == pytest.approx(3.0)


def test_a_transmitted_value_past_its_limit_is_reported_not_cut():
    a = joint([_Shape()], "a", _axis="z", _pivot=(0, 0, 0), _turn=turns("0:0, 1:90"))
    b = joint([_Shape()], "b", _axis="z", _pivot=(9, 0, 0), _follows=a, _ratio=2.0,
              _turn_limits=":100")
    out = solve([a, b])
    assert at(out["trace"], "b", 1.0) == pytest.approx(180.0)     # the chain holds
    assert "PAST LIMIT b turn" in out["report"]


def test_a_coupled_body_drives_the_gears_it_carries():
    a = joint([_Shape()], "a", _axis="z", _pivot=(0, 0, 0), _turn=turns("0:0, 1:60"))
    b = joint([gear(20)], "B", _turn=couple(a, "-x"))
    c = joint([gear(30, center=(50, 0, 0))], "C")
    tr = solve([a, b, c])["trace"]
    assert at(tr, "B", 1.0) == pytest.approx(-60.0)
    assert at(tr, "C", 1.0) - at(tr, "C", 0.0) == pytest.approx(40.0, abs=1e-6)


def test_a_coupling_can_read_a_body_the_pins_solve():
    media, dist, rod, pin = _finger("0:0, 1:90")
    e = joint([_Shape()], "echo", _axis="z", _pivot=(200, 0, 0), _turn=couple(dist, "x"))
    tr = solve([media, dist, rod, pin, e])["trace"]
    assert tr["turn"][tr["names"].index("echo")] == pytest.approx(
        tr["turn"][tr["names"].index("dist")], abs=1e-9)


def test_the_coupling_node_is_registered_and_wires_into_a_joint():
    d = catalog.get("Coupling")
    assert d.category == "mechanism"
    assert [s.name for s in d.outputs] == ["motion"]
    j = catalog.get("Joint")
    assert "direction" in [s.name for s in j.inputs]
    kinds = next(p for p in j.params if p.name == "kind").options
    assert kinds == ["free", "revolute", "prismatic", "screw", "fixed"]


# --- phase 3: contact rules (pure part; the measuring is test_mechanism_collide)
def test_contact_rules_are_checked_when_built():
    a = joint([_Shape()], "a", _axis="z", _pivot=(0, 0, 0))
    b = joint([_Shape()], "b", _axis="z", _pivot=(5, 0, 0))
    c = NS["_contact"]
    assert c(a, b, "clearance", 0.3)["gap"] == 0.3
    with pytest.raises(ValueError, match="same Joint"):
        c(a, a, "expected", 0)
    with pytest.raises(ValueError, match="gap > 0"):
        c(a, b, "clearance", 0)
    with pytest.raises(ValueError, match="use expected, ignore or clearance"):
        c(a, b, "touch", 0)
    with pytest.raises(ValueError, match="takes a Joint"):
        c(a, None, "ignore", 0)


def test_a_contact_wired_in_brings_its_joints_and_is_listed():
    a = joint([_Shape()], "a", _axis="z", _pivot=(0, 0, 0), _turn=turns("0:0, 1:90"))
    b = joint([_Shape()], "b", _axis="z", _pivot=(5, 0, 0))
    out = solve([NS["_contact"](a, b, "expected", 0)])
    assert out["trace"]["names"] == ["a", "b"]


def test_man_stats_volume_area_centroid_and_thin_slab_depth():
    import numpy as _np
    # a 10 x 10 x 0.5 slab: depth 2V/A must come out near its thickness
    xs, ys, zs = (2, 12), (-5, 5), (1, 1.5)
    V = _np.array([[x, y, z] for x in xs for y in ys for z in zs], dtype=float)
    F = [(0, 2, 6), (0, 6, 4), (1, 5, 7), (1, 7, 3), (0, 1, 3), (0, 3, 2),
         (4, 6, 7), (4, 7, 5), (0, 4, 5), (0, 5, 1), (2, 3, 7), (2, 7, 6)]
    m = SimpleNamespace(to_mesh=lambda: SimpleNamespace(vert_properties=V,
                                                       tri_verts=_np.array(F)))
    vol, area, cen = NS["_man_stats"](m)
    assert vol == pytest.approx(50.0)
    assert area == pytest.approx(2 * 100 + 4 * 5)
    assert list(cen) == pytest.approx([7.0, 0.0, 1.25])
    assert 2 * vol / area == pytest.approx(0.5, rel=0.1)


# --- phase 4: Follower (the solving is in test_mechanism_collide, it needs geometry)
def test_follower_plans_are_checked_when_built():
    cam = joint([_Shape()], "cam", _axis="z", _pivot=(0, 0, 0))
    f = NS["_follower"]
    p = f(cam, "max", "0:90", 0.01)
    assert p["kind"] == "follower" and p["range"] == (0.0, 90.0) and p["toward"] == "max"
    assert f(cam)["range"] is None                    # the joint's limits, later
    with pytest.raises(ValueError, match="takes the Joint"):
        f(None)
    with pytest.raises(ValueError, match="min or max"):
        f(cam, "up")
    with pytest.raises(ValueError, match="both ends"):
        f(cam, "min", ":5")


def test_a_follower_needs_a_range_from_itself_or_the_joint():
    cam = joint([_Shape()], "cam", _axis="z", _pivot=(0, 0, 0))
    tap = joint([_Shape()], "tap", _axis="x", _pivot=(0, 0, 0), _kind="prismatic",
                _slide=NS["_follower"](cam))
    with pytest.raises(ValueError, match="needs a range"):
        solve([tap])


# --- export pose (the geometry is checked in test_mechanism_collide) ------------
def test_every_file_writer_goes_through_export_pose():
    from cad_nodes import catalog
    from cad_nodes import executor
    for t in ("ExportSTEP", "ExportSTL", "Export3MF", "ExportGLTF", "ExportMesh"):
        assert "_export_pose(" in catalog.get(t).code_template["algebra"], t
    assert "_export_pose(__result__)" in executor._BAKE_EPILOGUE
    assert "_export_pose(_v)" in executor._BAKE_EPILOGUE
    src = open(executor.__file__).read()
    assert '_xr = _export_pose(__result__)' in src           # export_graph
    assert "_export_pose(globals().get(" in src              # run_pieces
    mech = catalog.get("Mechanism")
    assert [p.default for p in mech.params if p.name == "export_pose"] == ["model"]


def test_export_animation_takes_the_whole_list_and_writes_through_out():
    from cad_nodes import catalog
    nd = catalog.get("ExportAnimation")
    assert nd.inputs[0].list_access                 # one file, not one per body
    assert "_export_glb_anim({shape}, _out({path}" in nd.code_template["algebra"]


# --- point 7c: a prismatic joint inside a closed loop (slider-crank) -------------
R_C, L_C = 10.0, 40.0


def _slider_crank(keys="0:0, 1:360"):
    crank = joint([_Shape()], "crank", _axis="z", _pivot=(0, 0, 0), _kind="revolute",
                  _turn=turns(keys))
    rod = joint([_Shape()], "rod", _axis="z", _pivot=(R_C, 0, 0), _parent=crank)
    slider = joint([_Shape()], "slider", _axis="x", _pivot=(0, 0, 0), _kind="prismatic")
    pin = NS["_pin"](rod, slider, (R_C + L_C, 0, 0))
    return [crank, rod, slider, pin]


def _stroke(th_deg):
    th = math.radians(th_deg)
    return R_C * math.cos(th) + math.sqrt(L_C ** 2 - (R_C * math.sin(th)) ** 2) - (R_C + L_C)


def test_a_slider_in_a_pinned_loop_is_solved_like_a_slider_crank():
    tr = solve(_slider_crank())["trace"]
    k, c = tr["names"].index("slider"), tr["names"].index("crank")
    for i in range(len(tr["times"])):
        assert tr["slide"][k][i] == pytest.approx(_stroke(tr["turn"][c][i]), abs=1e-6), i
    assert min(tr["slide"][k]) == pytest.approx(-2 * R_C, abs=1e-6)      # bottom dead centre
    assert not tr["open"]


def test_the_slider_keeps_its_branch_both_ways():
    tr = solve(_slider_crank("0:0, 1:200, 2:-30"))["trace"]
    k, c = tr["names"].index("slider"), tr["names"].index("crank")
    worst = max(abs(tr["slide"][k][i] - _stroke(tr["turn"][c][i])) for i in range(len(tr["times"])))
    assert worst < 1e-6


def test_a_driven_slide_is_not_an_unknown():
    """Drive the SLIDER and the crank follows: the slide is a driver, the
    crank's turn is the unknown (an engine run backwards — a pump). Modelled
    with the crank at 90°: at the dead point a slider cannot turn a crank (the
    Jacobian is singular — that is the physics, not the solver)."""
    x0 = math.sqrt(L_C ** 2 - R_C ** 2)
    crank = joint([_Shape()], "crank", _axis="z", _pivot=(0, 0, 0), _kind="revolute")
    rod = joint([_Shape()], "rod", _axis="z", _pivot=(0, R_C, 0), _parent=crank)
    slider = joint([_Shape()], "slider", _axis="x", _pivot=(0, 0, 0), _kind="prismatic",
                   _slide=turns("0:0, 1:10"))
    pin = NS["_pin"](rod, slider, (x0, 0, 0))
    tr = solve([crank, rod, slider, pin])["trace"]
    k, c = tr["names"].index("slider"), tr["names"].index("crank")
    for i in range(0, len(tr["times"]), 5):
        th = math.radians(tr["turn"][c][i])
        x = -R_C * math.sin(th) + math.sqrt(L_C ** 2 - (R_C * math.cos(th)) ** 2)
        assert x - x0 == pytest.approx(tr["slide"][k][i], abs=1e-6)
    assert tr["turn"][c][-1] < -10                    # it really turned
    assert not tr["open"]


# --- point 7d: rack and pinion, internal (ring) gears ------------------------------
def rack(n, m=2.0, width=8.0, start=(0, 0, 0)):
    """Stand-in for _rack's data: along +X, teeth +Y, face width on Z,
    `center` = tooth 0's centre on the pitch line."""
    return _Shape({"rack": True, "z": n, "m": m, "width": width, "pa": 20.0,
                   "center": [start[0] + math.pi * m / 2, start[1], start[2]],
                   "dir": [1.0, 0, 0], "normal": [0, 1.0, 0], "axis": [0, 0, 1.0],
                   "length": n * math.pi * m, "loc": np.eye(4).tolist()})


def ring(z, m=2.0, width=8.0, center=(0, 0, 0)):
    g = gear(z, m, width, center)
    g._noodle_gear["internal"] = True
    return g


def test_a_pinion_drives_a_rack_by_its_pitch_circle():
    zp, m = 16, 2.0
    pin = joint([gear(zp, m, center=(30, m * zp / 2, 0))], "pinion",
                _kind="revolute", _turn=turns("0:0, 1:90, 2:-45"))
    rk = joint([rack(30, m)], "rack", _kind="prismatic")
    tr = solve([pin, rk], t=1.0)["trace"]
    k, p = tr["names"].index("rack"), tr["names"].index("pinion")
    s0 = tr["slide"][k][0]
    assert abs(s0) <= math.pi * m / 2 + 1e-9          # only a phase fix at rest
    for i in range(len(tr["times"])):                 # ccw about +Z on top = rack runs +X
        th = math.radians(tr["turn"][p][i])
        assert tr["slide"][k][i] - s0 == pytest.approx(m * zp / 2 * th, abs=1e-9)


def test_rack_and_pinion_teeth_interleave():
    """At every frame the pitch point sits on a pinion tooth's centre exactly
    when it sits on a rack SPACE's centre: phases add to a half pitch."""
    zp, m = 12, 1.5
    pin = joint([gear(zp, m, center=(100, m * zp / 2, 0), xref=(0, -1, 0))], "pinion",
                _kind="revolute", _turn=turns("0:0, 1:-250"))
    rk = joint([rack(40, m)], "rack", _kind="prismatic")
    tr = solve([pin, rk])["trace"]
    k, p = tr["names"].index("rack"), tr["names"].index("pinion")
    assert tr["slide"][k][-1] == pytest.approx(tr["slide"][k][0] - 9 * math.radians(250))
    for i in range(0, len(tr["times"]), 6):
        th = math.radians(tr["turn"][p][i])
        u_p = (-math.pi / 2 - (-math.pi / 2 + th)) * zp / (2 * math.pi)
        u_r = (100 - tr["slide"][k][i] - math.pi * m / 2) / (math.pi * m)
        frac = (u_r - u_p) % 1.0          # sg_r = -1 here: cross(z, y)·x = -1
        assert frac == pytest.approx(0.5, abs=1e-9)


def test_a_rack_drives_its_pinion_and_a_carriage_rolls_on_a_fixed_rack():
    zp, m = 20, 2.0
    r = m * zp / 2
    rk = joint([rack(30, m)], "rack", _kind="prismatic", _slide=turns("0:0, 1:40"))
    pin = joint([gear(zp, m, center=(40, r, 0))], "pinion", _kind="revolute")
    tr = solve([rk, pin])["trace"]
    p = tr["names"].index("pinion")
    assert at(tr, "pinion", 1.0) - at(tr, "pinion", 0.0) == pytest.approx(
        math.degrees(40 / r), abs=1e-6)
    # the other way round: the rack is the track, the pinion rides a carriage
    track = joint([rack(30, m)], "track", _kind="fixed", _axis="x", _pivot=(0, 0, 0))
    cart = joint([_Shape()], "cart", _kind="prismatic", _axis="x", _pivot=(40, r, 0),
                 _slide=turns("0:0, 1:-25"))
    wheel = joint([gear(zp, m, center=(40, r, 0))], "wheel", _kind="revolute",
                  _parent=cart)
    tr = solve([track, cart, wheel])["trace"]
    assert at(tr, "wheel", 1.0) - at(tr, "wheel", 0.0) == pytest.approx(
        math.degrees(-25 / r) * -1, abs=1e-6)          # rolling left = turning ccw
    assert not tr["conflicts"]


def test_a_rack_on_a_turning_joint_or_off_its_slide_is_an_error():
    with pytest.raises(ValueError, match="a rack slides"):
        joint([rack(10)], "r", _kind="revolute", _axis="z", _pivot=(0, 0, 0))
    with pytest.raises(ValueError, match="along the rack"):
        joint([rack(10)], "r", _kind="prismatic", _axis="y", _pivot=(0, 0, 0))


def test_a_pinion_inside_a_ring_turns_the_same_way():
    zr, zp, m = 48, 16, 1.5
    ringj = joint([ring(zr, m)], "ring", _kind="revolute", _turn=turns("0:0, 1:60"))
    pin = joint([gear(zp, m, center=(m * (zr - zp) / 2, 0, 0))], "pinion", _kind="revolute")
    tr = solve([ringj, pin])["trace"]
    assert at(tr, "pinion", 1.0) - at(tr, "pinion", 0.0) == pytest.approx(60 * zr / zp, abs=1e-6)


def test_a_planetary_set_has_the_textbook_ratio():
    """Ring fixed, carrier driven, planets on it, the sun free: the sun runs at
    (1 + Zr/Zs) times the carrier — Willis, the whole of planetary gearing."""
    zs, zp, m = 18, 15, 2.0
    zr = zs + 2 * zp
    a = m * (zs + zp) / 2
    ringj = joint([ring(zr, m)], "ring", _kind="fixed", _axis="z", _pivot=(0, 0, 0))
    carrier = joint([_Shape()], "carrier", _kind="revolute", _axis="z", _pivot=(0, 0, 0),
                    _turn=turns("0:0, 1:40"))
    planet = joint([gear(zp, m, center=(a, 0, 0))], "planet", _kind="revolute",
                   _parent=carrier)
    sun = joint([gear(zs, m)], "sun", _kind="revolute")
    tr = solve([ringj, carrier, planet, sun])["trace"]
    k = tr["names"].index("sun")
    for i in range(1, len(tr["times"]), 9):
        c = tr["turn"][tr["names"].index("carrier")][i]
        assert tr["turn"][k][i] - tr["turn"][k][0] == pytest.approx(c * (1 + zr / zs), abs=1e-6)
    assert "ring" in solve([ringj, carrier, planet, sun])["report"]


# --- helical and bevel gears -------------------------------------------------
def helical(z, beta_deg, m=2.0, width=8.0, center=(0, 0, 0), axis=(0, 0, 1),
            xref=(1, 0, 0), internal=False):
    g = gear(z, m, width, center, axis, xref)
    b = math.radians(beta_deg)
    g._noodle_gear.update({"helix": b, "mt": m / math.cos(b)})
    if internal:
        g._noodle_gear["internal"] = True
    return g


def _helical_pair(ba, bb, m=2.0, za=20, zb=30, dist=None):
    mt = m / math.cos(math.radians(abs(ba)))
    a = mt * (za + zb) / 2 if dist is None else dist
    return [joint([helical(za, ba, m)], "A", _turn=turns("0:0, 1:360")),
            joint([helical(zb, bb, m, center=(a, 0, 0))], "B")], a


def test_opposite_helices_mesh_at_the_transverse_centre_distance():
    js, _a = _helical_pair(20.0, -20.0)
    out = solve(js)
    tr = out["trace"]
    assert at(tr, "B", 1.0) - at(tr, "B", 0.0) == pytest.approx(-240.0, abs=1e-6)
    assert "ratio -0.6667" in out["report"] and not tr["conflicts"]
    # at the SPUR centre distance m·(z1+z2)/2 they are not in mesh at all
    js, _a = _helical_pair(20.0, -20.0, dist=2.0 * 25)
    assert "no gear pairs" in solve(js)["report"]


def test_helical_teeth_interleave_on_every_plane_along_the_face():
    """Phase measured physically at three heights: the helix shifts each
    gear's tooth by s·tan(beta)/r, and with opposite hands the shifts keep a
    tooth facing a space on every plane, not just the middle one."""
    b = math.radians(20.0)
    js, a = _helical_pair(20.0, -20.0)
    tr = solve(js)["trace"]
    rpa, rpb = a * 20 / 50, a * 30 / 50
    for i in (0, 9, 31, 60):
        tha = math.radians(tr["turn"][0][i])
        thb = math.radians(tr["turn"][1][i])
        for s in (-3.0, 0.0, 3.0):
            ua = (0.0 - tha - s * math.tan(b) / rpa) * 20 / (2 * math.pi)
            ub = (math.pi - thb - s * math.tan(-b) / rpb) * 30 / (2 * math.pi)
            r = (ua + ub - 0.5) % 1.0
            assert min(r, 1 - r) == pytest.approx(0.0, abs=1e-6), (i, s)


def test_a_same_hand_pair_is_refused_naming_the_angle_that_fits():
    js, _a = _helical_pair(20.0, 20.0)
    with pytest.raises(ValueError, match=r"helices do not match.*helix to -20\.00°"):
        solve(js)


def test_a_helical_pinion_in_a_helical_ring_takes_the_same_hand():
    zr, zp, m, b = 48, 16, 1.5, 15.0
    mt = m / math.cos(math.radians(b))
    def run(bp):
        ringj = joint([helical(zr, b, m, internal=True)], "ring", _kind="revolute",
                      _turn=turns("0:0, 1:60"))
        pin = joint([helical(zp, bp, m, center=(mt * (zr - zp) / 2, 0, 0))], "pinion",
                    _kind="revolute")
        return solve([ringj, pin])["trace"]
    tr = run(b)
    assert at(tr, "pinion", 1.0) - at(tr, "pinion", 0.0) == pytest.approx(60 * zr / zp, abs=1e-6)
    with pytest.raises(ValueError, match="helix to \\+15.00°"):
        run(-b)


def test_a_helical_rack_slides_by_the_transverse_pitch_circle():
    zp, m, b = 16, 2.0, 25.0
    mt = m / math.cos(math.radians(b))
    rk = rack(30, m)
    rk._noodle_gear.update({"helix": math.radians(b), "mt": mt,
                            "center": [math.pi * mt / 2, 0, 0], "length": 30 * math.pi * mt})
    pin = joint([helical(zp, b, m, center=(60, mt * zp / 2, 0))], "pinion",
                _kind="revolute", _turn=turns("0:0, 1:90"))
    tr = solve([pin, joint([rk], "rack", _kind="prismatic")])["trace"]
    s = tr["slide"][1]
    assert s[-1] - s[0] == pytest.approx(mt * zp / 2 * math.radians(90), abs=1e-9)
    assert not tr["conflicts"]


def bevel(z, zm, m=2.0, axis=(0, 0, 1), xref=(1, 0, 0), apex=(0, 0, 0), shaft=90.0):
    S = math.radians(shaft)
    d = math.atan2(math.sin(S), zm / z + math.cos(S))
    h = m * z / 2 / math.tan(d)
    c = [apex[i] + h * axis[i] for i in range(3)]
    g = gear(z, m, 6.0, c, axis, xref)
    g._noodle_gear.update({"bevel": True, "cone": d})
    return g


def test_a_bevel_pair_turns_the_corner_at_the_tooth_ratio():
    """Apex shared, axes z and x: at the pitch point (x>0, z>0) A's surface
    runs +y when it turns +z, B's runs −y when it turns +x — so B turns the
    other way, at 15/30."""
    js = [joint([bevel(15, 30)], "A", _turn=turns("0:0, 1:360")),
          joint([bevel(30, 15, axis=(1, 0, 0), xref=(0, 1, 0))], "B")]
    out = solve(js)
    tr = out["trace"]
    assert at(tr, "B", 1.0) - at(tr, "B", 0.0) == pytest.approx(-180.0, abs=1e-6)
    assert "bevel, shafts at 90.0°" in out["report"] and not tr["conflicts"]
    for i in (0, 13, 40, 60):                     # tooth faces space at the pitch point
        tha, thb = (math.radians(tr["turn"][k][i]) for k in (0, 1))
        ua = (0.0 - tha) * 15 / (2 * math.pi)
        ub = (math.pi / 2 - thb) * 30 / (2 * math.pi)
        r = (ua + ub - 0.5) % 1.0
        assert min(r, 1 - r) == pytest.approx(0.0, abs=1e-6), i


def test_bevels_mesh_only_on_a_shared_apex_and_the_right_shaft_angle():
    off = [joint([bevel(20, 20)], "A", _turn=turns("0:0, 1:90")),
           joint([bevel(20, 20, axis=(1, 0, 0), xref=(0, 1, 0), apex=(0, 0, 1))], "B")]
    assert "no gear pairs" in solve(off)["report"]
    skew = [joint([bevel(20, 20)], "A", _turn=turns("0:0, 1:90")),
            joint([bevel(20, 20, axis=(math.sin(1.2), 0, math.cos(1.2)),
                         xref=(0, 1, 0))], "B")]
    assert "no gear pairs" in solve(skew)["report"]
    # 60° shafts: the pitch angles add up to it, and the pair is found
    S = math.radians(60)
    js = [joint([bevel(18, 24, shaft=60)], "A", _turn=turns("0:0, 1:120")),
          joint([bevel(24, 18, shaft=60, axis=(math.sin(S), 0, math.cos(S)),
                       xref=(0, 1, 0))], "B")]
    tr = solve(js)["trace"]
    assert abs(at(tr, "B", 1.0) - at(tr, "B", 0.0)) == pytest.approx(90.0, abs=1e-6)


# --- NOT IN MESH: say what is off, not just "no gear pairs" -------------------
def _not_in_mesh(report):
    return [l for l in report.splitlines() if l.startswith("NOT IN MESH")]


def test_a_rack_placed_on_the_pinions_centre_says_where_to_move_it():
    """The slip a tester actually made: the rack's `at` on the pinion's centre
    instead of on the pitch line below it."""
    zp, m = 16, 2.0
    pin = joint([gear(zp, m, center=(30, 16, 0))], "pinion", _kind="revolute",
                _turn=turns("0:0, 1:90"))
    rk = joint([rack(30, m, start=(30, 16, 0))], "rack", _kind="prismatic")
    rep = solve([pin, rk])["report"]
    (line,) = _not_in_mesh(rep)
    assert "pinion – rack" in line and "0.00 mm from the rack's pitch line" in line
    assert "must be 16.00" in line and "move the rack by (0.00, -16.00, 0.00)" in line


def test_two_spurs_a_little_too_far_apart_are_told_the_distance():
    js = [joint([gear(20)], "A", _turn=turns("0:0, 1:90")),
          joint([gear(30, center=(52, 0, 0))], "B")]
    (line,) = _not_in_mesh(solve(js)["report"])
    assert "52.00 mm apart" in line and "must be 50.00" in line
    assert "move B by (-2.00, 0.00, 0.00)" in line
    # right distance, faces just missing along the axis
    js = [joint([gear(20, width=8)], "A", _turn=turns("0:0, 1:90")),
          joint([gear(30, width=8, center=(50, 0, 9))], "B")]
    (line,) = _not_in_mesh(solve(js)["report"])
    assert "faces miss each other by 1.00 mm" in line


def test_gears_never_meant_to_meet_are_not_reported():
    """A gearbox: the 20 and the 30 on parallel shafts are 60 apart, 10 more
    than they would need — separate gears, not a slip. And a planet next to
    a pinion on another plane of the sun's shaft."""
    js = [joint([gear(20)], "A", _turn=turns("0:0, 1:90")),
          joint([gear(30, center=(60, 0, 0))], "B")]
    assert not _not_in_mesh(solve(js)["report"])
    js = [joint([gear(20), gear(12, center=(0, 0, 12))], "sun", _turn=turns("0:0, 1:90")),
          joint([gear(20, center=(40, 0, 0)), gear(12, center=(40, 0, 30))], "B")]
    assert not _not_in_mesh(solve(js)["report"])    # the bodies mesh anyway


def test_bevels_off_their_shared_apex_are_told_so():
    js = [joint([bevel(20, 20)], "A", _turn=turns("0:0, 1:90")),
          joint([bevel(20, 20, axis=(1, 0, 0), xref=(0, 1, 0), apex=(0, 0, 1.5))], "B")]
    (line,) = _not_in_mesh(solve(js)["report"])
    assert "apexes are 1.50 mm apart" in line and "same `at`" in line


def test_a_pinion_on_the_racks_first_tooth_drives_it_then_runs_off():
    """The pinion stands over the rack's very start: its teeth reach the first
    tooth, so the pair is in mesh from frame 0 (it used to be ignored and the
    teeth went through each other). Turning ccw pushes the rack +X, i.e. the
    pinion walks off the start; the report says when."""
    zp, m = 16, 2.0
    pin = joint([gear(zp, m, center=(30, 16, 0))], "pinion", _kind="revolute",
                _turn=turns("0:0, 1:180"))
    rk = joint([rack(20, m, start=(30, 0, 0))], "rack", _kind="prismatic")
    out = solve([pin, rk])
    tr = out["trace"]
    s = tr["slide"][1]
    assert s[1] > s[0]                                   # it moved at once
    assert "OUT OF MESH" in out["report"] and "pinion left rack" in out["report"]
    assert s[-1] == pytest.approx(max(s), abs=1e-9)      # then left where it was
    assert not _not_in_mesh(out["report"])
