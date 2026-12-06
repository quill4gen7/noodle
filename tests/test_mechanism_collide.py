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
