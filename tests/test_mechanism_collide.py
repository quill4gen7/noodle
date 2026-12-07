"""Mechanism collisions, MEASURED — against geometry whose answer is known.

Needs build123d + manifold3d (the image): skipped on a bare host. Run it in the
container. An arm 50 mm long turns about z through a fixed post; when it first
touches it and how close it passes a second post are solved by hand below, and
the report must agree — a contact found only at the next sampled frame (2° late
here) is exactly the error a print-in-place hinge cannot afford.
"""
import math

import pytest

pytest.importorskip("build123d")
pytest.importorskip("manifold3d")

from cad_nodes.transpiler import PREAMBLE  # noqa: E402

G = {}
exec(PREAMBLE, G)
Box, Pos, V = G["Box"], G["Pos"], G["Vector"]
ARM = Pos(25, 0, 2) * Box(50, 4, 4)            # x 0..50, y -2..2
POST = Pos(0, 33, 2) * Box(6, 6, 4)            # x -3..3, y 30..36
RING = Pos(0, 53.5, 2) * Box(6, 6, 4)          # y 50.5..56.5: the tip passes it


def _joint(shapes, name, **kw):
    return G["_joint"](shapes, _pivot=V(0, 0, 0), _id=name, _name=name, **kw)


def _run(other, rules=(), check=1000):
    arm = _joint([ARM], "arm", _axis="z", _kind="revolute",
                 _turn=G["_keyframes"]("0:0, 1:120"))
    fix = _joint([other], "post", _axis="z", _kind="fixed")
    rs = [G["_contact"](arm, fix, m, g, "r", "rule") for m, g in rules]
    return G["_mechanism"]([arm, fix] + rs, 1.0, 0.0, 0.0, "clash", check)


def _analytic_contact():
    f = lambda th: 30 * math.cos(th) - 3 * math.sin(th) - 2   # corner (3,30) on the +y face
    lo, hi = 0.0, math.pi / 2
    for _ in range(80):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if f(mid) > 0 else (lo, mid)
    return math.degrees(lo)


def test_the_first_contact_is_bisected_not_the_next_frame():
    out = _run(POST)
    fr = out["trace"]["first"]
    assert fr["pair"] == ["arm", "post"]
    assert fr["contact_joints"]["arm"]["turn"] == pytest.approx(_analytic_contact(), abs=0.01)
    assert fr["joints"]["arm"]["turn"] > fr["contact_joints"]["arm"]["turn"]
    assert "FIRST contact" in out["report"]


def test_the_peak_says_how_deep_and_where():
    pk = _run(POST)["trace"]["peaks"]["arm|post"]
    # at 90° the arm lies across the post: a 4×6×4 block, centred on it
    assert pk["volume"] == pytest.approx(96.0, rel=1e-6)
    assert pk["depth"] == pytest.approx(2 * 96 / (2 * (24 + 16 + 24)), rel=1e-6)
    assert pk["point"] == pytest.approx([0.0, 33.0, 2.0], abs=1e-6)


def test_a_clearance_finds_the_true_minimum_gap():
    want = 50.5 - math.hypot(50, 2)                              # the tip corner
    ok = _run(RING, rules=[("clearance", 0.3)])
    assert ok["trace"]["gap_min"]["arm|post"][1] == pytest.approx(want, abs=2e-3)
    assert "clearance arm × post ≥ 0.30 mm: ok" in ok["report"]
    assert not ok["trace"]["clearance_fail"]
    bad = _run(RING, rules=[("clearance", 0.6)])
    assert bad["trace"]["clearance_fail"] == ["arm|post"]
    assert "CLEARANCE arm × post ≥ 0.60 mm: FAIL" in bad["report"]


def test_an_undeclared_near_miss_is_reported_as_closest_approach():
    out = _run(RING)
    assert "closest approach" in out["report"]
    assert not out["trace"]["counted"]


def test_expected_contacts_are_listed_not_counted_and_ignored_pairs_vanish():
    exp = _run(POST, rules=[("expected", 0)])
    assert not exp["trace"]["counted"] and exp["trace"]["first"] is None
    assert "expected contact arm × post: touching" in exp["report"]
    never = _run(RING, rules=[("expected", 0)])
    assert "NEVER touches" in never["report"]
    ign = _run(POST, rules=[("ignore", 0)])
    assert not ign["trace"]["collisions"] and "ignored: arm × post" in ign["report"]


def test_a_clearance_is_a_requirement_even_in_the_rest_pose():
    # the post moved onto the arm at rest: an undeclared pair calls it a rest
    # overlap (not the motion's fault); a declared clearance FAILS on it
    on = Pos(40, 0, 2) * Box(6, 6, 4)
    plain = _run(on)
    assert "already overlapping at the START" in plain["report"]
    assert not plain["trace"]["counted"]
    req = _run(on, rules=[("clearance", 0.2)])
    assert req["trace"]["counted"] == ["arm|post"]
    assert "CLEARANCE arm × post ≥ 0.20 mm: FAIL — they OVERLAP" in req["report"]


# --- Follower: a value decided by contact --------------------------------------
Cyl = G["Cylinder"]
R_, E_ = 10.0, 3.0
CAM = Pos(E_, 0, 2) * Cyl(R_, 4)                       # eccentric about the origin
X0 = R_ + E_ + 1.0
TAPPET = Pos(X0 + 5, 0, 2) * Box(10, 40, 4)            # flat face at x = X0


def _cam(keys="0:0, 1:360", **fol):
    cam = _joint([CAM], "cam", _axis="z", _kind="revolute", _turn=G["_keyframes"](keys))
    tap = G["_joint"]([TAPPET], _pivot=V(0, 0, 0), _axis="x", _kind="prismatic",
                      _id="tappet", _name="tappet",
                      _slide=G["_follower"](cam, fol.get("toward", "min"),
                                            fol.get("range", "-20:0"),
                                            fol.get("tol", 1e-4), "f", "spring"))
    return G["_mechanism"]([cam, tap], 1.0, 0.0, 0.0, "clash", 60)


def test_a_cam_follower_rides_the_cam_exactly():
    out = _cam()
    tr = out["trace"]
    k, c = tr["names"].index("tappet"), tr["names"].index("cam")
    worst = 0.0
    for i in range(0, len(tr["times"]), 3):
        th = math.radians(tr["turn"][c][i])
        want = E_ * (math.cos(th) - 1.0) - 1.0
        worst = max(worst, abs(tr["slide"][k][i] - want))
    # the cam is TESSELLATED: a chord sits inside the circle by at most the
    # sagitta, so the follower may come in a hair further than the true circle.
    # The Mechanism meshes to an ABSOLUTE 0.02 mm (build123d's own tessellate
    # is relative and gave 0.028 here — _tess_abs)
    assert worst <= 0.02, worst
    assert "follower tappet.slide pushed toward min against cam" in out["report"]
    # touching is the point: an expected contact, never a collision
    assert not tr["counted"] and tr["first"] is None
    assert "expected contact cam × tappet: touching 61 of 61 frames (surface to surface" in out["report"]


def test_precision_is_absolute_and_tightens_the_contact():
    cam = _joint([CAM], "cam", _axis="z", _kind="revolute", _turn=G["_keyframes"]("0:0, 1:360"))
    tap = G["_joint"]([TAPPET], _pivot=V(0, 0, 0), _axis="x", _kind="prismatic",
                      _id="tappet", _name="tappet",
                      _slide=G["_follower"](cam, "min", "-20:0", 1e-5, "f", "spring"))
    fine = G["_mechanism"]([cam, tap], 1.0, 0.0, 0.0, "clash", 0, 0.002)["trace"]
    k, c = fine["names"].index("tappet"), fine["names"].index("cam")
    worst = max(abs(fine["slide"][k][i] - (E_ * (math.cos(math.radians(fine["turn"][c][i])) - 1) - 1))
                for i in range(len(fine["times"])))
    assert worst <= 0.002, worst


def test_a_follower_with_no_room_is_jammed_and_says_so():
    out = _cam(range="-15:-8")            # the face is always inside the cam there
    assert "JAMMED tappet.slide" in out["report"]


def test_travel_to_contact_is_a_follower_toward_max():
    post = _joint([POST], "post", _axis="z", _kind="fixed")
    arm = _joint([ARM], "arm", _axis="z", _kind="revolute",
                 _turn=G["_follower"](post, "max", "0:180", 1e-5, "f", "open"))
    out = G["_mechanism"]([arm, post], 1.0, 0.0, 0.0, "clash", 10)
    got = out["trace"]["turn"][out["trace"]["names"].index("arm")][-1]
    assert got == pytest.approx(_analytic_contact(), abs=1e-3)


# --- Swept Volume: the space a moving body sweeps -----------------------------
SV = G["_swept_volume"]


def _bodies(*joints, t=0.5):
    out = G["_mechanism"](list(joints), t, 0.0, 0.0, "clash", 0)
    return {n: b for n, b in zip(out["trace"]["names"], out["bodies"])}


def _vol(m):
    return float(m.tm.volume)


def test_a_sliding_sphere_sweeps_a_capsule():
    r, L = 5.0, 40.0
    ball = G["_joint"]([G["Sphere"](r)], _pivot=V(0, 0, 0), _axis="x", _kind="prismatic",
                       _id="b", _name="ball", _slide=G["_keyframes"]("0:0, 1:%g" % L))
    env = SV(_bodies(ball)["ball"], _step=0.5, _precision=0.005)
    want = math.pi * r * r * L + 4 / 3 * math.pi * r ** 3
    assert _vol(env) == pytest.approx(want, rel=0.005)
    lo, hi = env.tm.bounds
    assert lo[0] == pytest.approx(-r, abs=0.02) and hi[0] == pytest.approx(L + r, abs=0.02)


def test_an_eccentric_disc_turning_sweeps_an_annulus():
    e, r, h = 6.0, 4.0, 4.0
    disc = Pos(e, 0, h / 2) * G["Cylinder"](r, h)
    j = _joint([disc], "disc", _axis="z", _kind="revolute", _turn=G["_keyframes"]("0:0, 1:360"))
    env = SV(_bodies(j, t=0.3)["disc"], _step=0.25, _precision=0.005)
    want = math.pi * ((e + r) ** 2 - (e - r) ** 2) * h
    assert _vol(env) == pytest.approx(want, rel=0.01)


def test_relative_to_a_body_that_moves_with_it_the_sweep_is_the_body_itself():
    arm = _joint([ARM], "arm", _axis="z", _kind="revolute", _turn=G["_keyframes"]("0:0, 1:120"))
    rider = G["_joint"]([POST], _pivot=V(0, 0, 0), _parent=arm, _axis="z", _kind="fixed",
                        _id="rider", _name="rider")
    b = _bodies(arm, rider, t=0.7)
    env = SV(b["rider"], b["arm"], _step=0.2)
    assert _vol(env) == pytest.approx(6 * 6 * 4, rel=1e-3)
    lo, hi = env.tm.bounds                      # where the post was MODELLED
    assert list(lo) == pytest.approx([-3, 30, 0], abs=1e-3)
    assert list(hi) == pytest.approx([3, 36, 4], abs=1e-3)


def test_the_pocket_is_in_the_frames_model_coordinates_or_at_t():
    # the frame turns 90°, the post stands still: seen from the frame, the post
    # swings -90° about z — an arc from +y to +x
    frame = _joint([ARM], "frame", _axis="z", _kind="revolute",
                   _turn=G["_keyframes"]("0:0, 1:90"))
    post = _joint([POST], "post", _axis="z", _kind="fixed")
    b = _bodies(frame, post, t=1.0)
    env = SV(b["post"], b["frame"], _step=0.2)
    lo, hi = env.tm.bounds
    assert hi[1] == pytest.approx(math.hypot(3, 36), abs=0.05)     # at 0°: the far corner
    assert hi[0] == pytest.approx(math.hypot(3, 36), abs=0.05)     # at -90°: on +x
    at = SV(b["post"], b["frame"], _step=0.2, _coords="at t")      # frame drawn at 90°
    assert _vol(at) == pytest.approx(_vol(env), rel=1e-4)
    alo, ahi = at.tm.bounds
    assert ahi[1] == pytest.approx(math.hypot(3, 36), abs=0.05) and alo[0] < -30


def test_span_and_errors():
    ball = G["_joint"]([G["Sphere"](5)], _pivot=V(0, 0, 0), _axis="x", _kind="prismatic",
                       _id="b", _name="ball", _slide=G["_keyframes"]("0:0, 1:40"))
    half = SV(_bodies(ball)["ball"], _span="0:0.5")
    assert half.tm.bounds[1][0] == pytest.approx(25, abs=0.05)
    with pytest.raises(ValueError, match="does not move"):
        SV(Box(1, 1, 1))
    with pytest.raises(ValueError, match="poses at"):
        SV(_bodies(ball)["ball"], _step=0.01, _max_poses=100)


def test_the_carved_pocket_lets_the_part_through():
    base_s = Pos(30, 0, -10) * Box(60, 30, 20)
    lever = Pos(25, 0, 5) * Box(50, 8, 10)
    arm = _joint([lever], "lever", _axis="y", _kind="revolute",
                 _turn=G["_keyframes"]("0:0, 1:70"))
    base = _joint([base_s], "base", _axis="y", _kind="fixed")
    b = _bodies(arm, base, t=0.4)
    env = SV(b["lever"], b["base"], _step=0.5)
    carved = G["_mesh_bool"]("subtract", base_s, [env])
    j2 = _joint([carved], "carved", _axis="y", _kind="fixed")
    arm2 = _joint([lever], "lever", _axis="y", _kind="revolute",
                  _turn=G["_keyframes"]("0:0, 1:70"))
    out = G["_mechanism"]([arm2, j2], 1.0, 0.0, 0.0, "clash", 200)
    assert "collisions while moving: none in" in out["report"], out["report"]
    full = G["_mechanism"]([arm, base], 1.0, 0.0, 0.0, "clash", 50)
    assert "collisions while moving (" in full["report"]       # without it, it digs in


# --- the clearance chart's data (drawn by /view under the timeline) ------------
def test_the_clearance_series_is_signed_and_rides_the_first_body():
    out = _run(POST, check=120)
    c = out["trace"]["clearance"]
    assert out["bodies"][0]._noodle_anim["clearance"] is c
    (p,) = [x for x in c["pairs"] if {x["a"], x["b"]} == {"arm", "post"}]
    assert p["counted"] and p["mode"] == "none"
    assert len(p["d"]) == len(c["times"])
    neg = [v for v in p["d"] if v is not None and v < 0]
    pos = [v for v in p["d"] if v is not None and v > 0]
    assert neg and pos                          # it closes in, then digs in
    assert min(neg) <= p["peak"][1] + 1e-9      # the deepest frame is at least the peak's
    assert c["first"]["t"] == pytest.approx(_analytic_contact() / 120, abs=1e-4)
    ring = _run(RING, rules=[("clearance", 0.3)], check=120)["trace"]["clearance"]
    (r,) = ring["pairs"]
    assert r["mode"] == "clearance" and not r["fail"]
    assert r["min"][1] == pytest.approx(0.460, abs=2e-3)
    assert all(v is None or v > 0 for v in r["d"])


# --- export pose: the slider moves the picture, not the part you print ---------
EP = G["_export_pose"]


def _bb(x):
    b = x.bounding_box()
    return [b.min.X, b.min.Y, b.min.Z, b.max.X, b.max.Y, b.max.Z]


def test_a_mechanism_body_exports_as_modelled_whatever_t_shows():
    arm = _joint([ARM], "arm", _axis="z", _kind="revolute", _turn=G["_keyframes"]("0:0, 1:120"))
    slide = G["_joint"]([POST], _pivot=V(0, 0, 0), _parent=arm, _axis="x", _kind="prismatic",
                        _slide=G["_keyframes"]("0:0, 1:7"), _id="s", _name="s")
    out = G["_mechanism"]([arm, slide], 0.6, 0.0, 0.0, "clash", 0)
    posed = out["bodies"]
    assert _bb(posed[0]) != pytest.approx(_bb(ARM), abs=1e-3)        # it IS turned on screen
    back = EP(posed)
    assert isinstance(back, list) and len(back) == 2
    assert _bb(back[0]) == pytest.approx(_bb(ARM), abs=1e-6)
    assert _bb(back[1]) == pytest.approx(_bb(POST), abs=1e-6)        # child: turned AND slid
    assert back[0].volume == pytest.approx(ARM.volume, rel=1e-9)


def test_at_t_exports_the_pose_on_screen_and_other_plans_pass_through():
    arm = _joint([ARM], "arm", _axis="z", _kind="revolute", _turn=G["_keyframes"]("0:0, 1:120"))
    out = G["_mechanism"]([arm], 0.6, 0.0, 0.0, "clash", 0, 0.02, "at t")
    assert EP(out["bodies"][0]) is out["bodies"][0]
    plain = Box(1, 1, 1)
    assert EP(plain) is plain
    plain._noodle_anim = {"kind": "keys", "times": [0, 1]}             # an Animate: posed
    assert EP(plain) is plain


def test_a_mesh_body_exports_as_modelled_too():
    m = G["_to_mesh"](ARM)
    arm = _joint([m], "arm", _axis="z", _kind="revolute", _turn=G["_keyframes"]("0:0, 1:120"))
    out = G["_mechanism"]([arm], 0.5, 0.0, 0.0, "clash", 0)
    back = EP(out["bodies"][0])
    assert back.tm.bounds.ravel().tolist() == pytest.approx(m.tm.bounds.ravel().tolist(), abs=1e-6)


# --- Export Animation: one animated .glb, decoded here by hand -------------------
import json as _json  # noqa: E402
import struct as _struct  # noqa: E402

import numpy as _np  # noqa: E402


def _read_glb(path):
    b = open(path, "rb").read()
    magic, ver, total = _struct.unpack_from("<III", b, 0)
    assert (magic, ver, total) == (0x46546C67, 2, len(b))
    jl, jt = _struct.unpack_from("<II", b, 12)
    assert jt == 0x4E4F534A and jl % 4 == 0
    doc = _json.loads(b[20:20 + jl])
    bl, bt = _struct.unpack_from("<II", b, 20 + jl)
    assert bt == 0x004E4942 and bl == doc["buffers"][0]["byteLength"]
    bin_ = b[28 + jl:28 + jl + bl]

    def acc(i):
        a = doc["accessors"][i]
        v = doc["bufferViews"][a["bufferView"]]
        n = {"SCALAR": 1, "VEC3": 3, "VEC4": 4}[a["type"]]
        dt = {5126: _np.float32, 5125: _np.uint32}[a["componentType"]]
        x = _np.frombuffer(bin_, dt, a["count"] * n, v["byteOffset"])
        assert v["byteOffset"] % 4 == 0
        return x.reshape(-1, n) if n > 1 else x
    return doc, acc


def _q2m(q):
    x, y, z, w = q
    return _np.array([[1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
                      [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
                      [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]])


def test_the_animated_glb_moves_exactly_like_the_mechanism(tmp_path):
    def mech(t):
        arm = _joint([ARM], "arm", _axis="z", _kind="revolute",
                     _turn=G["_keyframes"]("0:0, 1:90"))
        sl = G["_joint"]([POST], _pivot=V(0, 0, 0), _parent=arm, _axis="x",
                         _kind="prismatic", _slide=G["_keyframes"]("0:0, 1:10"),
                         _id="s", _name="s")
        return G["_mechanism"]([arm, sl], t, 0.0, 0.0, "clash", 0)
    out = mech(0.3)                                   # baked at some t: must not matter
    p = str(tmp_path / "m.glb")
    G["_export_glb_anim"](out["bodies"], p)
    doc, acc = _read_glb(p)
    root = doc["nodes"][0]
    assert root["scale"] == [0.001] * 3 and root["children"] == [1, 2]
    up = _q2m(root["rotation"]) @ _np.array([0.0, 0.0, 1.0])
    assert list(up) == pytest.approx([0, 1, 0], abs=1e-9)   # noodle's Z up is glTF's Y up
    an = doc["animations"][0]
    T = float(acc(an["samplers"][0]["input"])[-1])
    for frac in (0.0, 0.5, 1.0):
        ref = mech(frac)["bodies"]                    # the engine's own pose at frac
        for k, body in enumerate(ref):
            ni = k + 1
            tr = [c for c in an["channels"] if c["target"]["node"] == ni]
            vals = {c["target"]["path"]: acc(an["samplers"][c["sampler"]]["output"]) for c in tr}
            times = acc(an["samplers"][tr[0]["sampler"]]["input"])
            j = int(_np.argmin(abs(times - frac * T)))
            assert abs(times[j] - frac * T) < 1e-6        # a key at 0, ½, 1
            R, tt = _q2m(vals["rotation"][j]), vals["translation"][j]
            P = acc(doc["meshes"][doc["nodes"][ni]["mesh"]]["primitives"][0]["attributes"]["POSITION"])
            W = P @ R.T + tt                               # mm, Z up (root undone)
            want = body.bounding_box()
            assert list(W.min(0)) == pytest.approx([want.min.X, want.min.Y, want.min.Z], abs=0.02)
            assert list(W.max(0)) == pytest.approx([want.max.X, want.max.Y, want.max.Z], abs=0.02)
    import trimesh
    sc = trimesh.load(p)
    assert len(sc.geometry) == 2


def test_a_still_body_is_a_static_node():
    import tempfile
    import os
    p = os.path.join(tempfile.mkdtemp(), "s.glb")
    G["_export_glb_anim"]([Box(2, 2, 2)], p)
    doc, _ = _read_glb(p)
    assert "animations" not in doc and len(doc["nodes"]) == 2


# --- point 7d: the real teeth of a rack and of a ring --------------------------
def test_the_rack_profile_has_the_area_its_teeth_say():
    n, m, w, H = 6, 2.0, 5.0, 4.0
    r = G["_rack"](n, m, w, H, 20.0, 0.1, None)
    half = (math.pi * m / 2 - 0.1) / 2
    area = n * math.pi * m * H + n * 2.25 * m * (2 * half + 0.25 * m * math.tan(math.radians(20)))
    assert r.volume == pytest.approx(area * w, rel=1e-6)
    assert r._noodle_gear["length"] == pytest.approx(n * math.pi * m)


def test_the_ring_has_a_tooth_on_x_and_a_space_half_a_pitch_on():
    z, m = 40, 2.0
    rg = G["_ring_gear"](z, m, 6.0, 3.0, "z", 20.0, 0.1, 0.0, None)
    r = m * z / 2 - 0.5 * m                       # between the tip and the pitch circle
    a = math.pi / z
    assert rg.is_inside(V(r, 0, 0))
    assert not rg.is_inside(V(r * math.cos(a), r * math.sin(a), 0))
    assert rg._noodle_gear["internal"]


def _no_clash(out):
    tr = out["trace"]
    assert not tr["counted"], out["report"]
    assert not tr["collisions"], out["report"]


def test_a_real_pinion_runs_along_a_real_rack_without_touching():
    m, zp = 2.0, 14
    pin = G["_spur_gear"](zp, m, 6.0, 4.0, "z", 20.0, 0.1, 7.0, V(40, m * zp / 2, 0))
    rk = G["_rack"](30, m, 6.0, 4.0, 20.0, 0.1, V(0, 0, 0))
    jp = G["_joint"]([pin], _kind="revolute", _turn=G["_keyframes"]("0:0, 1:-300"),
                     _id="p", _name="pinion")
    jr = G["_joint"]([rk], _kind="prismatic", _id="r", _name="rack")
    out = G["_mechanism"]([jp, jr], 1.0, 0.0, 0.0, "clash", 90)
    _no_clash(out)
    s = out["trace"]["slide"][1]
    assert s[-1] - s[0] == pytest.approx(-m * zp / 2 * math.radians(300), abs=1e-6)
    assert "mm per turn" in out["report"]


def test_a_real_planetary_set_runs_without_touching():
    m, zs, zp = 1.5, 15, 12
    zr = zs + 2 * zp
    a = m * (zs + zp) / 2
    ring = G["_ring_gear"](zr, m, 6.0, 3.0, "z", 20.0, 0.1, 0.0, None)
    sun = G["_spur_gear"](zs, m, 6.0, 3.0, "z", 20.0, 0.1, 0.0, None)
    planets = [G["_spur_gear"](zp, m, 6.0, 2.0, "z", 20.0, 0.1, 0.0,
                               V(a * math.cos(t), a * math.sin(t), 0))
               for t in (0, 2 * math.pi / 3, 4 * math.pi / 3)]
    jr = G["_joint"]([ring], _kind="fixed", _id="ring", _name="ring")
    car = Pos(0, 0, 5) * Cyl(3, 1)
    jc = G["_joint"]([car], _kind="revolute", _axis="z", _pivot=V(0, 0, 0),
                     _turn=G["_keyframes"]("0:0, 1:120"), _id="c", _name="carrier")
    jps = [G["_joint"]([p], _kind="revolute", _parent=jc, _id="p%d" % i, _name="planet%d" % i)
           for i, p in enumerate(planets)]
    js = G["_joint"]([sun], _kind="revolute", _id="s", _name="sun")
    out = G["_mechanism"]([jr, jc, *jps, js], 1.0, 0.0, 0.0, "clash", 60)
    _no_clash(out)
    tr = out["trace"]
    k = tr["names"].index("sun")
    assert tr["turn"][k][-1] - tr["turn"][k][0] == pytest.approx(120 * (1 + zr / zs), abs=1e-6)
    assert not tr["conflicts"], out["report"]


# --- helical and bevel gears, real teeth -------------------------------------
def _pair_runs_clean(a, b, keys="0:0, 1:200", frames=60, **jb):
    ja = G["_joint"]([a], _kind="revolute", _turn=G["_keyframes"](keys), _id="a", _name="a")
    jb_ = G["_joint"]([b], _kind=jb.pop("kind", "revolute"), _id="b", _name="b", **jb)
    out = G["_mechanism"]([ja, jb_], 1.0, 0.0, 0.0, "clash", frames)
    _no_clash(out)
    assert not out["trace"]["conflicts"], out["report"]
    return out


def test_the_helix_turns_tooth_zero_by_s_tan_beta_over_r():
    z, m, w, b = 20, 2.0, 10.0, 20.0
    g = G["_spur_gear"](z, m, w, 6.0, "z", 20.0, 0.1, 0.0, None, b)
    mt = m / math.cos(math.radians(b))
    tw = math.degrees(w / 2 * math.tan(math.radians(b)) / (mt * z / 2))
    for zz, sgn in ((-w / 2, -1), (w / 2, 1)):
        tips = [math.degrees(math.atan2(v.Y, v.X)) for v in g.vertices()
                if abs(v.Z - zz) < 1e-6 and math.hypot(v.X, v.Y) > mt * z / 2 + 0.9 * m]
        near = [a for a in tips if abs(a - sgn * tw) < 3.0]
        assert sum(near) / len(near) == pytest.approx(sgn * tw, abs=1e-6)
    assert g._noodle_gear["mt"] == pytest.approx(mt)


def test_real_helical_gears_run_without_touching():
    m, b = 2.0, 20.0
    mt = m / math.cos(math.radians(b))
    a = G["_spur_gear"](14, m, 8.0, 4.0, "z", 20.0, 0.1, 0.0, None, b)
    bb = G["_spur_gear"](21, m, 8.0, 4.0, "z", 20.0, 0.1, 0.0, V(mt * 35 / 2, 0, 0), -b)
    _pair_runs_clean(a, bb)


def test_a_real_helical_ring_and_rack_run_without_touching():
    m, b = 1.5, 15.0
    mt = m / math.cos(math.radians(b))
    ring = G["_ring_gear"](42, m, 6.0, 3.0, "z", 20.0, 0.1, 0.0, None, b)
    assert ring.is_valid
    pin = G["_spur_gear"](15, m, 6.0, 3.0, "z", 20.0, 0.1, 0.0, V(mt * 27 / 2, 0, 0), b)
    _pair_runs_clean(ring, pin, keys="0:0, 1:60")
    pin = G["_spur_gear"](14, m, 6.0, 4.0, "z", 20.0, 0.1, 7.0, V(40, mt * 7, 0), b)
    rk = G["_rack"](30, m, 6.0, 4.0, 20.0, 0.1, V(0, 0, 0), b)
    assert rk._noodle_gear["length"] == pytest.approx(30 * math.pi * mt)
    _pair_runs_clean(pin, rk, keys="0:0, 1:-250", kind="prismatic")


def test_signed_axes_put_tooth_zero_where_the_data_says():
    for ax in ("x", "-x", "y", "-y", "-z"):
        g = G["_spur_gear"](20, 2.0, 6.0, 4.0, ax, 20.0, 0.1, 30.0, V(5, 6, 7))
        d = g._noodle_gear
        c, x = d["center"], d["xref"]
        r = 20 + 0.5                                  # between pitch and tip
        assert g.is_inside(V(*(c[i] + r * x[i] for i in range(3)))), ax
        n = d["axis"]
        assert g.is_inside(V(*(c[i] + 16 * x[i] + 2.5 * n[i] for i in range(3)))), ax


@pytest.mark.parametrize("za,zb,shaft", [(20, 20, 90.0), (15, 30, 90.0), (16, 24, 60.0)])
def test_real_bevel_gears_run_without_touching(za, zb, shaft):
    S = math.radians(shaft)
    axb = {90.0: "x"}.get(shaft)
    a = G["_bevel_gear"](za, zb, 2.0, 6.0, shaft, 4.0, "z", 20.0, 0.1, 0.0, V(0, 0, 0))
    if axb:
        b = G["_bevel_gear"](zb, za, 2.0, 6.0, shaft, 4.0, axb, 20.0, 0.1, 0.0, V(0, 0, 0))
    else:
        b = G["Rot"](0, shaft, 0) * G["_bevel_gear"](zb, za, 2.0, 6.0, shaft, 4.0, "z",
                                                     20.0, 0.1, 0.0, V(0, 0, 0))
    assert a.is_valid and b.is_valid
    out = _pair_runs_clean(a, b, keys="0:0, 1:%g" % (360.0 / za * 3))
    tr = out["trace"]
    assert abs(tr["turn"][1][-1] - tr["turn"][1][0]) == pytest.approx(360.0 / zb * 3, abs=1e-6)
    assert "bevel" in out["report"]


def test_the_bevel_pitch_point_is_on_both_pitch_cones():
    a = G["_bevel_gear"](15, 30, 2.0, 6.0, 90.0, 0.0, "z", 20.0, 0.1, 0.0, V(0, 0, 0))
    d = a._noodle_gear
    assert d["cone"] == pytest.approx(math.atan(15 / 30))
    assert d["center"][2] == pytest.approx(15 / math.tan(d["cone"]))
    # the outer pitch circle (r=15, z=30) cuts through the middle of tooth 0
    assert a.is_inside(V(15.0, 0, 30.0 - 0.01))
    bb = a.bounding_box()
    assert bb.max.X == pytest.approx(15 + 2 * math.cos(d["cone"]), abs=0.05)


def test_a_real_helical_pinion_on_the_racks_edge_pushes_it_off_without_touching():
    """A tester's case: a 16-tooth helical pinion standing right over the start
    of a 20-tooth helical rack. Its teeth touch the first tooth, so the pair
    is in mesh until they can no longer reach — the reach counts the lean of
    a helical tooth across the face — and nothing goes through anything."""
    m, b = 2.0, 20.0
    mt = m / math.cos(math.radians(b))
    pin = G["_spur_gear"](16, m, 10.0, 3.0, "z", 20.0, 0.1, 0.0, V(150, 0, 0), b)
    rk = G["_rack"](20, m, 10.0, 6.0, 20.0, 0.1, V(150, -mt * 8, 0), b)
    jp = G["_joint"]([pin], _kind="revolute", _turn=G["_keyframes"]("0:0, 1:180"),
                     _id="p", _name="pinion")
    jr = G["_joint"]([rk], _kind="prismatic", _id="r", _name="rack")
    out = G["_mechanism"]([jp, jr], 1.0, 0.0, 0.0, "clash", 120)
    _no_clash(out)
    assert "OUT OF MESH" in out["report"]
