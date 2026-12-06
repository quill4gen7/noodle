"""⌇ Gioco in /view: the Mechanism's clearance curves under the timeline.

The data is pinned in tests/test_mechanism_collide.py (it needs the engine), the
chart's numbers in tests/ui/view-gap.test.cjs; here, that view.html wires it —
a chart nobody calls is the failure this file exists for."""
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "webui"
VIEW = (WEB / "view.html").read_text()
GAP = (WEB / "view-gap.js").read_text()


def test_view_imports_the_chart_and_builds_it_from_the_plan():
    assert "from '/static/view-gap.js'" in VIEW
    assert "p && p.clearance" in VIEW               # read off the bodies' plans
    assert "initGapChart(" in VIEW


def test_the_cursor_follows_every_pose():
    body = VIEW.split("function poseTrack(a, t) {", 1)[1].split("\n}", 1)[0]
    assert "a.gap.draw()" in body


def test_the_link_remembers_it_only_when_it_differs_from_the_default():
    assert "'gap=' + (on ? 1 : 0)" in VIEW
    assert "hashParam('gap')" in VIEW


def test_the_chart_scrubs_and_snaps_to_the_first_contact():
    assert "clr.first.t" in GAP and "pointerdown" in GAP
    assert "seek(null)" in GAP                      # end of a drag writes the hash
