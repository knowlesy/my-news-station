import test from 'node:test';
import assert from 'node:assert/strict';
import * as P from '../js/onairPlayer.js';

const sec = (n, start, duration = 10) => ({ file: `${String(n).padStart(2, '0')}.mp3`, start, duration, headline: `H${n}`, text: 't' });
const mk = (folder, track, slot, date, n, gen) => ({
  folder, track, slot, date, title: `${folder} title`, generated_at: gen, duration: n * 10.7,
  sections: Array.from({ length: n }, (_, i) => sec(i + 1, i * 10.7)),
});
const am = mk('am', 'bulletin', 'am', '2026-12-14', 3, '2026-12-14T06:05:00Z');
const pm = mk('pm', 'bulletin', 'pm', '2026-12-14', 2, '2026-12-14T12:35:00Z');
const ex = mk('ex', 'ingest', 'am', '2026-12-14', 2, '2026-12-14T07:00:00Z');
const old = mk('old', 'bulletin', 'am', '2026-12-13', 2, '2026-12-13T06:05:00Z');
const list = [pm, ex, am, old];            // newest first-ish
const by = P.indexBriefings(list);

test('next walks sections then the queue, then ends', () => {
  let s = { cur: { folder: 'am', index: 0, single: false }, queue: [{ folder: 'ex', section: null }, { folder: 'pm', section: 1 }] };
  s = P.nextPosition(s, by); assert.equal(s.cur.index, 1);
  s = P.nextPosition(s, by); assert.equal(s.cur.index, 2);
  s = P.nextPosition(s, by); assert.deepEqual(s.cur, { folder: 'ex', index: 0, single: false }); assert.equal(s.queue.length, 1);
  s = P.nextPosition(s, by); s = P.nextPosition(s, by);
  assert.deepEqual(s.cur, { folder: 'pm', index: 1, single: true }); assert.equal(s.queue.length, 0);
  assert.equal(P.nextPosition(s, by), null);
});

test('single-section entries do not continue into following sections', () => {
  const s = { cur: { folder: 'am', index: 0, single: true }, queue: [] };
  assert.equal(P.nextPosition(s, by), null);
});

test('next skips queue entries that no longer exist', () => {
  const s = { cur: { folder: 'pm', index: 1, single: false }, queue: [{ folder: 'gone', section: null }, { folder: 'am', section: 9 }, { folder: 'ex', section: null }] };
  assert.equal(P.nextPosition(s, by).cur.folder, 'ex');
});

test('previous: restarts after 3 s, steps back before', () => {
  const s = { cur: { folder: 'am', index: 2, single: false }, queue: [] };
  assert.deepEqual(P.previousPosition(s, 3.5), { cur: s.cur, restart: true });
  assert.deepEqual(P.previousPosition(s, 3).cur.index, 1);
  assert.equal(P.previousPosition(s, 3).restart, false);
  assert.equal(P.previousPosition(s, 0.5).cur.index, 1);
  const first = { cur: { folder: 'am', index: 0, single: false }, queue: [] };
  assert.equal(P.previousPosition(first, 0.5).restart, true);
  const single = { cur: { folder: 'am', index: 2, single: true }, queue: [] };
  assert.equal(P.previousPosition(single, 0.5).restart, true);
  assert.equal(P.previousPosition({ cur: null, queue: [] }, 0).cur, null);
});

test('queue add / remove / inQueue are immutable', () => {
  const q0 = [];
  const q1 = P.queueAdd(q0, { folder: 'am' });
  const q2 = P.queueAdd(q1, { folder: 'am', section: 1 });
  assert.equal(q0.length, 0); assert.equal(q2.length, 2);
  assert.deepEqual(q1[0], { folder: 'am', section: null });
  assert.ok(P.inQueue(q2, 'am')); assert.ok(P.inQueue(q2, 'am', 1)); assert.ok(!P.inQueue(q2, 'am', 2));
  const q3 = P.queueRemove(q2, 0);
  assert.deepEqual(q3, [{ folder: 'am', section: 1 }]); assert.equal(q2.length, 2);
  assert.deepEqual(P.queueRemove(q3, 5), q3);
});

test('play-all order: morning bulletin, explainer, 12:30 bulletin; only what exists today', () => {
  assert.deepEqual(P.playAllQueue(list, '2026-12-14').map(e => e.folder), ['am', 'ex', 'pm']);
  assert.deepEqual(P.playAllQueue([pm, old], '2026-12-14').map(e => e.folder), ['pm']);
  assert.deepEqual(P.playAllQueue(list, '2026-01-01'), []);
  const am2 = { ...am, folder: 'am2' };
  assert.equal(P.playAllQueue([am2, ...list], '2026-12-14')[0].folder, 'am2');  // newest wins
});

test('groupByDay: newest day first, day ordered am/ingest/pm', () => {
  const g = P.groupByDay(list);
  assert.deepEqual(g.map(d => d.date), ['2026-12-14', '2026-12-13']);
  assert.deepEqual(g[0].items.map(b => b.folder), ['am', 'ex', 'pm']);
});

test('section lookup by full.mp3 time', () => {
  const s = am.sections;      // starts 0, 10.7, 21.4
  assert.equal(P.sectionAtFullTime(s, 0), 0);
  assert.equal(P.sectionAtFullTime(s, 10.69), 0 + 1);   // within 0.05 slack of 10.7
  assert.equal(P.sectionAtFullTime(s, 10.5), 0);
  assert.equal(P.sectionAtFullTime(s, 10.7), 1);
  assert.equal(P.sectionAtFullTime(s, 15), 1);
  assert.equal(P.sectionAtFullTime(s, 9999), 2);
  assert.equal(P.sectionAtFullTime([], 5), 0);
  assert.equal(P.elapsedInSection(s[1], 12.2), 12.2 - 10.7);
  assert.equal(P.elapsedInSection(s[1], 5), 0);
  assert.equal(P.elapsedInSection(s[1], 99), 10);
});

test('resume state round trip', () => {
  const state = { cur: { folder: 'am', index: 2, single: false }, queue: [{ folder: 'ex', section: null }, { folder: 'pm', section: 1 }] };
  const raw = P.serializeResume(state, 72.4, 1.25, 1234);
  const r = P.parseResume(raw, by);
  assert.deepEqual(r, { cur: state.cur, time: 72.4, queue: state.queue, rate: 1.25, savedAt: 1234 });
  assert.equal(P.resumeLabel(r, by), 'Resume am title · section 3 at 1:12?');
});

test('resume parsing rejects bad or stale data', () => {
  assert.equal(P.parseResume(null), null);
  assert.equal(P.parseResume('{nope'), null);
  assert.equal(P.parseResume('{"v":9}'), null);
  assert.equal(P.serializeResume({ cur: null, queue: [] }, 0, 1), null);
  const gone = P.serializeResume({ cur: { folder: 'gone', index: 0 }, queue: [] }, 1, 1);
  assert.equal(P.parseResume(gone, by), null);
  const oob = P.serializeResume({ cur: { folder: 'am', index: 7 }, queue: [{ folder: 'gone', section: null }] }, 1, 1);
  assert.equal(P.parseResume(oob, by), null);
  const q = P.serializeResume({ cur: { folder: 'am', index: 1 }, queue: [{ folder: 'gone', section: null }, { folder: 'pm', section: null }] }, 1, 0.7);
  const r = P.parseResume(q, by);
  assert.deepEqual(r.queue, [{ folder: 'pm', section: null }]); assert.equal(r.rate, 1);
});

test('upNext prefers the queue, else remaining sections', () => {
  const s = { cur: { folder: 'am', index: 0, single: false }, queue: [] };
  assert.deepEqual(P.upNext(s, by).map(x => x.section), [1, 2]);
  const q = { ...s, queue: [{ folder: 'pm', section: 1 }, { folder: 'ex', section: null }] };
  const u = P.upNext(q, by);
  assert.deepEqual(u.map(x => x.kind), ['queue', 'queue']); assert.equal(u[0].title, 'H2');
  assert.deepEqual(P.upNext({ cur: { folder: 'am', index: 0, single: true }, queue: [] }, by), []);
});

test('rates cycle and format', () => {
  assert.equal(P.nextRate(0.8), 1); assert.equal(P.nextRate(1.5), 0.8); assert.equal(P.nextRate(1.1), 0.8);
  assert.equal(P.rateLabel(1.25), '1.25×'); assert.equal(P.rateLabel(1), '1×');
  assert.equal(P.fmtTime(72.9), '1:12'); assert.equal(P.fmtTime(3725), '1:02:05'); assert.equal(P.fmtTime(NaN), '0:00');
});
