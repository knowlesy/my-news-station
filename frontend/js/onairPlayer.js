// ── On Air: pure queue / navigation / position logic ─────────────
//
// No DOM, no audio here, so it can be tested with `node --test`.
//
// Vocabulary
//   briefing  : one item of GET /api/briefings ({...sidecar, sidecar, folder})
//   position  : {folder, index, single}  index = section number (0-based);
//               single = true plays only that section, then moves on.
//   queue     : [{folder, section}]  section = null → the whole briefing
//               from its first section; a number → just that section.
//   state     : {cur: position|null, queue: [...]}

export const RATES = [0.8, 1, 1.25, 1.5];
export const RESTART_THRESHOLD = 3;   // seconds into a section before "previous" restarts it
export const SKIP_SECONDS = 10;
export const RESUME_KEY = 'onair-state';
export const RESUME_VERSION = 1;

// ── Formatting ───────────────────────────────────────────────────
export function fmtTime(sec) {
  if (!Number.isFinite(sec) || sec < 0) sec = 0;
  const s = Math.floor(sec);
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = s % 60;
  const pad = n => String(n).padStart(2, '0');
  return h ? `${h}:${pad(m)}:${pad(r)}` : `${m}:${pad(r)}`;
}

export function kindLabel(b) {
  return b.track === 'ingest' ? 'Explainer · Labs' : 'News Bulletin';
}

export function itemLabel(b) {
  return b.track === 'ingest' ? 'topics' : 'stories';
}

export function mediaUrl(folder, file) {
  return `/media/${encodeURIComponent(folder)}/${encodeURIComponent(file)}`;
}

export function fullUrl(folder) {
  return mediaUrl(folder, 'full.mp3');
}

// ── Lookup ───────────────────────────────────────────────────────
export function indexBriefings(briefings) {
  const map = new Map();
  for (const b of briefings || []) map.set(b.folder, b);
  return map;
}

export function sectionsOf(b) {
  return (b && Array.isArray(b.sections)) ? b.sections : [];
}

// Section number playing at time `t` in full.mp3: the last section whose
// start is at or before t (0.05 s of slack for float error). The 0.7 s gap
// between sections therefore belongs to the section before it.
export function sectionAtFullTime(sections, t) {
  if (!sections.length) return 0;
  let idx = 0;
  for (let i = 0; i < sections.length; i++) {
    if ((sections[i].start || 0) <= t + 0.05) idx = i; else break;
  }
  return idx;
}

// Seconds into the current section for a full.mp3 time, clamped to its length.
export function elapsedInSection(section, fullTime) {
  const e = fullTime - (section.start || 0);
  const d = section.duration || Infinity;
  return Math.min(Math.max(e, 0), d);
}

// ── Ordering ─────────────────────────────────────────────────────
function rank(b) {
  if (b.track === 'bulletin' && b.slot === 'am') return 0;
  if (b.track === 'ingest') return 1;
  if (b.track === 'bulletin' && b.slot === 'pm') return 2;
  return 3;
}

// Chronological order for one day (morning bulletin, explainer, 12:30 bulletin).
export function sortDay(list) {
  return [...list].sort((a, b) =>
    rank(a) - rank(b) || String(a.generated_at).localeCompare(String(b.generated_at)));
}

// "Play all" queue for a day: AM bulletin, Explainer, PM bulletin — whatever exists.
// `briefings` is newest first, so the first match of each kind is the latest.
export function playAllQueue(briefings, date) {
  const day = (briefings || []).filter(b => b.date === date && sectionsOf(b).length);
  const pick = fn => day.find(fn);
  const picked = [
    pick(b => b.track === 'bulletin' && b.slot === 'am'),
    pick(b => b.track === 'ingest'),
    pick(b => b.track === 'bulletin' && b.slot === 'pm'),
  ].filter(Boolean);
  return picked.map(b => ({ folder: b.folder, section: null }));
}

// Briefings grouped by date, newest day first, each day in sortDay order.
export function groupByDay(briefings) {
  const days = new Map();
  for (const b of briefings || []) {
    if (!days.has(b.date)) days.set(b.date, []);
    days.get(b.date).push(b);
  }
  return [...days.keys()].sort().reverse().map(date => ({ date, items: sortDay(days.get(date)) }));
}

// ── Navigation ───────────────────────────────────────────────────
function entryToPosition(e) {
  return e.section == null
    ? { folder: e.folder, index: 0, single: false }
    : { folder: e.folder, index: e.section, single: true };
}

// Drop queue entries whose briefing is gone or whose section does not exist.
function playable(e, byFolder) {
  const b = byFolder.get(e.folder);
  const n = sectionsOf(b).length;
  return n > 0 && (e.section == null || (e.section >= 0 && e.section < n));
}

// Where "next" leads. Returns {cur, queue} or null at the very end.
export function nextPosition(state, byFolder) {
  const { cur } = state;
  let queue = [...state.queue];
  if (cur && !cur.single) {
    const n = sectionsOf(byFolder.get(cur.folder)).length;
    if (cur.index + 1 < n) return { cur: { ...cur, index: cur.index + 1 }, queue };
  }
  while (queue.length) {
    const e = queue.shift();
    if (playable(e, byFolder)) return { cur: entryToPosition(e), queue };
  }
  return null;
}

// "Previous": more than 3 s into the section → restart it; otherwise step to
// the section before (inside the same briefing); at the first section restart.
// Returns {cur, restart}.
export function previousPosition(state, elapsed) {
  const { cur } = state;
  if (!cur) return { cur: null, restart: false };
  if (elapsed > RESTART_THRESHOLD || cur.single || cur.index <= 0) {
    return { cur: { ...cur }, restart: true };
  }
  return { cur: { ...cur, index: cur.index - 1 }, restart: false };
}

// Items shown under "Up next": the queue if non-empty, else the remaining
// sections of the current briefing.
export function upNext(state, byFolder, limit = 6) {
  const { cur, queue } = state;
  if (queue.length) {
    return queue.slice(0, 50).map((e, qi) => {
      const b = byFolder.get(e.folder);
      const secs = sectionsOf(b);
      const sec = e.section == null ? null : secs[e.section];
      return {
        kind: 'queue', queueIndex: qi, folder: e.folder, section: e.section,
        title: sec ? sec.headline : (b ? b.title : e.folder),
        sub: sec ? (b ? b.title : '') : (b ? `${kindLabel(b)} · ${secs.length} ${itemLabel(b)}` : ''),
        duration: sec ? sec.duration : (b ? b.duration : 0),
      };
    });
  }
  if (cur && !cur.single) {
    const b = byFolder.get(cur.folder);
    return sectionsOf(b).slice(cur.index + 1, cur.index + 1 + limit).map((s, i) => ({
      kind: 'section', folder: cur.folder, section: cur.index + 1 + i,
      title: s.headline, sub: `${cur.index + 2 + i} of ${sectionsOf(b).length}`, duration: s.duration,
    }));
  }
  return [];
}

// ── Queue editing (all return new arrays) ────────────────────────
export function queueAdd(queue, entry) {
  return [...queue, { folder: entry.folder, section: entry.section ?? null }];
}

export function queueRemove(queue, queueIndex) {
  return queue.filter((_, i) => i !== queueIndex);
}

export function inQueue(queue, folder, section = null) {
  return queue.some(e => e.folder === folder && (e.section ?? null) === section);
}

// ── Speed ────────────────────────────────────────────────────────
export function nextRate(rate) {
  const i = RATES.findIndex(r => Math.abs(r - rate) < 1e-6);
  return RATES[(i + 1) % RATES.length];   // unknown rate (-1) → RATES[0]
}

export function rateLabel(rate) {
  return `${Number(rate.toFixed(2))}×`;
}

// ── Resume state ─────────────────────────────────────────────────
export function serializeResume(state, time, rate, now = Date.now()) {
  if (!state.cur) return null;
  return JSON.stringify({
    v: RESUME_VERSION,
    cur: state.cur,
    time: Math.max(0, Number(time) || 0),
    queue: state.queue,
    rate,
    savedAt: now,
  });
}

// Returns {cur, time, queue, rate, savedAt} or null for missing/corrupt/stale data.
// When `byFolder` is given, unknown briefings are dropped from the queue and a
// missing current briefing / section makes the whole state unusable.
export function parseResume(raw, byFolder = null) {
  if (!raw) return null;
  let o;
  try { o = JSON.parse(raw); } catch { return null; }
  if (!o || o.v !== RESUME_VERSION || !o.cur || typeof o.cur.folder !== 'string') return null;
  const idx = Number(o.cur.index);
  if (!Number.isInteger(idx) || idx < 0) return null;
  const rate = RATES.includes(o.rate) ? o.rate : 1;
  const out = {
    cur: { folder: o.cur.folder, index: idx, single: !!o.cur.single },
    time: Math.max(0, Number(o.time) || 0),
    queue: Array.isArray(o.queue)
      ? o.queue.filter(e => e && typeof e.folder === 'string')
          .map(e => ({ folder: e.folder, section: Number.isInteger(e.section) ? e.section : null }))
      : [],
    rate,
    savedAt: Number(o.savedAt) || 0,
  };
  if (byFolder) {
    if (idx >= sectionsOf(byFolder.get(out.cur.folder)).length) return null;
    out.queue = out.queue.filter(e => playable(e, byFolder));
  }
  return out;
}

export function resumeLabel(resume, byFolder) {
  const b = byFolder.get(resume.cur.folder);
  if (!b) return '';
  return `Resume ${b.title} · section ${resume.cur.index + 1} at ${fmtTime(resume.time)}?`;
}
