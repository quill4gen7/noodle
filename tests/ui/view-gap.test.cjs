// webui/view-gap.js — the ⌇ Gioco chart under the /view timeline. The drawing is
// checked in the browser; here the two numbers that decide what it SAYS: the
// value read at the cursor and the vertical range.
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { pathToFileURL } = require('node:url');

const ROOT = path.resolve(__dirname, '..', '..');
const load = () => import(pathToFileURL(path.join(ROOT, 'webui', 'view-gap.js')).href);

test('the value at t is the nearest checked frame, null beyond the window', async () => {
  const { valueAt } = await load();
  const times = [0, 0.25, 0.5, 0.75, 1];
  const d = [0.8, null, 0.2, -0.3, 0.9];
  assert.equal(valueAt(times, d, 0.1), 0.8);
  assert.equal(valueAt(times, d, 0.2), null);
  assert.equal(valueAt(times, d, 0.7), -0.3);
  assert.equal(valueAt(times, d, 1), 0.9);
  assert.equal(valueAt([], [], 0.5), null);
});

test('the range keeps sub-millimetre gaps readable next to a deep clash', async () => {
  const { yRange } = await load();
  // no overlap: up to the window, a thin band under zero so 0 is an axis
  let r = yRange({ pairs: [{ win: 1, d: [0.5, 0.2, null] }] });
  assert.equal(r.top, 1);
  assert.ok(r.bot < 0 && r.bot > -0.2);
  // a 40 mm overlap does not flatten the gaps: capped at twice the top
  r = yRange({ pairs: [{ win: 1, d: [0.5, -40] }] });
  assert.equal(r.bot, -2);
  // a hairline clash still gets half the top's height below zero
  r = yRange({ pairs: [{ win: 1, d: [0.5, -0.05] }] });
  assert.equal(r.bot, -0.5);
  // a declared clearance of 0.5 widens the window to 1.5
  r = yRange({ pairs: [{ win: 1.5, d: [1.2] }] });
  assert.equal(r.top, 1.5);
});
