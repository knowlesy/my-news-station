// ── On Air: page UI + playback engine ────────────────────────────
//
// Pure queue / navigation / position maths lives in onairPlayer.js.
// This file owns the DOM, the <audio> element and the Media Session.
//
// Playback modes (one player, two modes):
//   'sections' : each section's own mp3 is loaded in turn; the next file is
//                warmed in a hidden <audio preload="auto">.
//   'full'     : full.mp3 of the briefing plays straight through and the
//                current section is derived from currentTime vs start/duration.
//                Used as the fallback when Chrome on Android refuses to start
//                the next file while the screen is locked (next play() rejects,
//                or the document is hidden when a section ends).
import * as P from './onairPlayer.js';

const $ = id => document.getElementById(id);
const A = $('player');
const W = $('warm');

const ICON = {
  play: '<svg viewBox="0 0 24 24"><path d="M8 5v14l11-7z"/></svg>',
  pause: '<svg viewBox="0 0 24 24"><path d="M7 5h4v14H7zM13 5h4v14h-4z"/></svg>',
  chev: '<svg viewBox="0 0 24 24"><path d="m6 9 6 6 6-6"/></svg>',
};

// ── State ────────────────────────────────────────────────────────
let briefings = [];
let byFolder = new Map();
const S = {
  cur: null,          // {folder, index, single}
  queue: [],          // [{folder, section}]
  mode: 'sections',   // 'sections' | 'full'
  rate: 1,
  playing: false,
  finished: false,
  seeking: false,
  url: '',            // what the <audio> currently has loaded
  pendingSeek: null,  // seconds to jump to once metadata is loaded
  played: new Set(),  // "folder#index" finished this session (for "Replay")
  lastSave: 0,
  lastPos: 0,
};
const refs = { bplay: [], sec: [], hsec: [], hplay: [] };
const expanded = new Set();      // folders whose card is open
const daysOpen = new Set();      // dates open in history

// ── Small helpers ────────────────────────────────────────────────
function h(tag, props = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v == null || v === false) continue;
    if (k === 'class') e.className = v;
    else if (k === 'html') e.innerHTML = v;          // only ever static icon strings
    else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
    else e.setAttribute(k, v === true ? '' : v);
  }
  for (const kid of kids.flat()) {
    if (kid == null || kid === false) continue;
    e.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return e;
}

function toast(msg) {
  const t = h('div', { class: 'toast', role: 'status' }, msg);
  $('toastHost').append(t);
  setTimeout(() => t.remove(), 3500);
}

const fmtLen = sec => {
  const m = Math.round((sec || 0) / 60);
  return m < 1 ? `${Math.round(sec || 0)} s` : `${m} min`;
};
const hhmm = iso => {
  const d = new Date(iso);
  return isNaN(d) ? '' : d.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' });
};
const localDate = (d = new Date()) => d.toLocaleDateString('en-CA');   // YYYY-MM-DD
const dayLabel = ymd => {
  const [y, m, d] = ymd.split('-').map(Number);
  return new Date(y, m - 1, d).toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric', month: 'short' });
};
const joinAnd = arr => arr.length < 2 ? arr.join('') : arr.slice(0, -1).join(', ') + ' and ' + arr[arr.length - 1];
const secs = b => P.sectionsOf(b);
const today = () => localDate();

function curBriefing() { return S.cur ? byFolder.get(S.cur.folder) : null; }
function curSection() { const b = curBriefing(); return b ? secs(b)[S.cur.index] : null; }

function sectionDuration() {
  const s = curSection();
  if (!s) return 0;
  if (s.duration > 0) return s.duration;
  return S.mode === 'full' ? 0 : (Number.isFinite(A.duration) ? A.duration : 0);
}
function elapsed() {
  const s = curSection();
  if (!s) return 0;
  // Until metadata loads, the wanted position is still pending (restore / fresh load).
  const t = S.pendingSeek != null ? S.pendingSeek : (A.currentTime || 0);
  return S.mode === 'full' ? P.elapsedInSection(s, t) : t;
}

// ── Playback engine ──────────────────────────────────────────────
function urlFor(pos, mode) {
  const s = secs(byFolder.get(pos.folder))[pos.index];
  return mode === 'full' ? P.fullUrl(pos.folder) : P.mediaUrl(pos.folder, s.file);
}

// Load `pos` and (optionally) start it. `auto` = triggered by the player
// itself (section ended), as opposed to a tap or a Media Session action.
function startPosition(pos, { offset = 0, autoplay = true, auto = false } = {}) {
  const sec = secs(byFolder.get(pos.folder))[pos.index];
  if (!sec) return;
  if (!auto && !document.hidden) S.mode = 'sections';   // a visible tap gets a clean start
  S.cur = { ...pos };
  S.finished = false;
  const url = urlFor(pos, S.mode);
  const target = (S.mode === 'full' ? sec.start || 0 : 0) + offset;
  if (S.url === url) {
    A.currentTime = target;
  } else {
    S.url = url;
    S.pendingSeek = target > 0 ? target : null;
    A.src = url;
    A.defaultPlaybackRate = S.rate;
    A.playbackRate = S.rate;
  }
  S.lastPos = target;
  if (autoplay) tryPlay(auto);
  else setPlaying(false);
  updateAll();
  preloadNext();
  setMetadata();
  updatePositionState();
  saveState(true);
}

function tryPlay(auto) {
  const p = A.play();
  if (!p || !p.catch) return;
  p.catch(err => {
    if (err && err.name === 'AbortError') return;       // superseded by a newer load
    if (auto && S.mode === 'sections') { fallbackToFull(); return; }
    setPlaying(false);
    if (auto) toast('Playback paused. Tap play to carry on.');
  });
}

// Screen locked / next file refused → continue from full.mp3.
function fallbackToFull() {
  if (!S.cur) return;
  S.mode = 'full';
  showNote('Screen-lock mode: playing the full recording so it keeps going.');
  startPosition(S.cur, { offset: 0, autoplay: true, auto: true });
}

function showNote(text) {
  const n = $('nowNote');
  n.textContent = text || '';
  n.hidden = !text;
}

function advance(auto) {
  const hiddenAtEnd = document.hidden;
  const nxt = P.nextPosition({ cur: S.cur, queue: S.queue }, byFolder);
  if (S.cur) markPlayed(S.cur);
  if (!nxt) { finish(); return false; }
  S.queue = nxt.queue;
  if (auto && hiddenAtEnd && S.mode === 'sections') {
    S.mode = 'full';
    showNote('Screen-lock mode: playing the full recording so it keeps going.');
  }
  startPosition(nxt.cur, { auto });
  return true;
}

function finish() {
  S.finished = true;
  A.pause();
  setPlaying(false);
  try { localStorage.removeItem(P.RESUME_KEY); } catch {}
  updateAll();
  updateProgress();
}

function markPlayed(pos) { S.played.add(`${pos.folder}#${pos.index}`); }

function goNext() {
  if (!S.cur) return playDefault();
  if (!advance(false)) toast('That was the last item.');
}

function goPrev() {
  if (!S.cur) return;
  const r = P.previousPosition({ cur: S.cur, queue: S.queue }, elapsed());
  startPosition(r.cur, { offset: 0 });
}

function skip(delta) {
  if (!S.cur) return;
  const dur = sectionDuration();
  const t = elapsed() + delta;
  if (dur && t >= dur) { goNext(); return; }
  seekTo(Math.max(0, t));
}

function seekTo(e) {
  const s = curSection();
  if (!s) return;
  const dur = sectionDuration();
  const clamped = Math.max(0, dur ? Math.min(e, dur - 0.05) : e);
  const target = S.mode === 'full' ? (s.start || 0) + clamped : clamped;
  S.finished = false;
  if (A.readyState === 0) S.pendingSeek = target; else A.currentTime = target;
  updateProgress();
  updatePositionState();
}

function togglePlay() {
  if (!S.cur) return playDefault();
  if (S.finished) { startPosition(S.cur); return; }
  if (A.paused) tryPlay(false); else A.pause();
}

function playEntries(entries) {
  if (!entries.length) return;
  const [first, ...rest] = entries;
  S.queue = rest;
  startPosition(first.section == null
    ? { folder: first.folder, index: 0, single: false }
    : { folder: first.folder, index: first.section, single: true });
}

function playDefault() {
  let q = P.playAllQueue(briefings, today());
  if (!q.length && briefings.length) q = [{ folder: briefings[0].folder, section: null }];
  playEntries(q);
}

// Play one section and carry on through the rest of its briefing.
function playSection(folder, index) {
  const c = S.cur;
  if (c && c.folder === folder && c.index === index && !S.finished) { togglePlay(); return; }
  startPosition({ folder, index, single: false });
}

function playBriefing(folder) {
  if (S.cur && S.cur.folder === folder && !S.finished) { togglePlay(); return; }
  startPosition({ folder, index: 0, single: false });
}

function setQueue(q) {
  S.queue = q;
  updateAll();
  preloadNext();
  saveState(true);
}

function toggleQueue(folder, section) {
  const i = S.queue.findIndex(e => e.folder === folder && (e.section ?? null) === section);
  if (i >= 0) setQueue(P.queueRemove(S.queue, i));
  else setQueue(P.queueAdd(S.queue, { folder, section }));
}

function setPlaying(v) {
  S.playing = v;
  if ('mediaSession' in navigator) navigator.mediaSession.playbackState = v ? 'playing' : 'paused';
  updateAll();
}

// Warm the next section file (sections mode only).
function preloadNext() {
  if (S.mode !== 'sections') return;
  const nxt = P.nextPosition({ cur: S.cur, queue: S.queue }, byFolder);
  if (!nxt) return;
  const url = urlFor(nxt.cur, 'sections');
  if (W.getAttribute('src') !== url) { W.src = url; W.load(); }
}

// ── Audio events ─────────────────────────────────────────────────
A.addEventListener('playing', () => { S.finished = false; setPlaying(true); updatePositionState(); });
A.addEventListener('play', () => { if (!A.ended) setPlaying(true); });
A.addEventListener('pause', () => {
  if (A.ended) return;                 // 'pause' precedes 'ended'; avoid a flicker
  setPlaying(false);
  saveState(true);
});
A.addEventListener('loadedmetadata', () => {
  if (S.pendingSeek != null) { A.currentTime = S.pendingSeek; S.pendingSeek = null; }
  updateProgress();
});
A.addEventListener('durationchange', updateProgress);
A.addEventListener('seeked', () => { updateProgress(); updatePositionState(); });
A.addEventListener('ratechange', updatePositionState);
A.addEventListener('ended', () => {
  if (S.mode === 'full' && S.cur && !S.cur.single) {
    S.cur.index = Math.max(0, secs(curBriefing()).length - 1);   // end of file = end of last section
  }
  advance(true);
});
A.addEventListener('error', () => {
  if (!S.cur || !A.getAttribute('src')) return;
  if (S.mode === 'sections') { fallbackToFull(); return; }
  setPlaying(false);
  toast('Could not load that audio.');
});
A.addEventListener('timeupdate', () => {
  if (S.mode === 'full' && S.cur) trackFullTime();
  updateProgress();
  const now = Date.now();
  if (now - S.lastSave > 3000 && S.playing) saveState(false);
});

// full.mp3 mode: work out which section we are in from currentTime.
function trackFullTime() {
  const b = curBriefing();
  const list = secs(b);
  const sec = list[S.cur.index];
  if (!sec) return;
  const t = A.currentTime;
  if (S.cur.single) {
    if (t >= (sec.start || 0) + (sec.duration || 0) - 0.1 && !A.paused) advance(true);
    return;
  }
  const idx = P.sectionAtFullTime(list, t);
  if (idx !== S.cur.index) {
    markPlayed(S.cur);
    S.cur.index = idx;
    updateAll();
    setMetadata();
    updatePositionState();
    saveState(true);
  }
}

document.addEventListener('visibilitychange', () => { if (document.hidden) saveState(true); });
window.addEventListener('pagehide', () => saveState(true));

// ── Media Session ────────────────────────────────────────────────
function setMetadata() {
  if (!('mediaSession' in navigator) || typeof MediaMetadata === 'undefined') return;
  const b = curBriefing(), s = curSection();
  if (!b || !s) return;
  navigator.mediaSession.metadata = new MediaMetadata({
    title: s.headline,
    artist: 'My News Station',
    album: `${b.date} · ${b.title}`,
  });
}

function updatePositionState() {
  if (!('mediaSession' in navigator) || !navigator.mediaSession.setPositionState) return;
  const dur = sectionDuration();
  if (!(dur > 0)) return;
  try {
    navigator.mediaSession.setPositionState({
      duration: dur,
      playbackRate: S.rate || 1,
      position: Math.min(Math.max(elapsed(), 0), dur),
    });
  } catch { /* some browsers reject odd values; not worth surfacing */ }
}

function initMediaSession() {
  if (!('mediaSession' in navigator)) return;
  const set = (name, fn) => { try { navigator.mediaSession.setActionHandler(name, fn); } catch {} };
  set('play', () => { if (!S.cur) playDefault(); else if (S.finished) startPosition(S.cur); else tryPlay(false); });
  set('pause', () => A.pause());
  set('nexttrack', goNext);
  set('previoustrack', goPrev);
  set('seekbackward', d => skip(-((d && d.seekOffset) || P.SKIP_SECONDS)));
  set('seekforward', d => skip((d && d.seekOffset) || P.SKIP_SECONDS));
  set('seekto', d => { if (d && Number.isFinite(d.seekTime)) seekTo(d.seekTime); });
}

// ── Resume state ─────────────────────────────────────────────────
function saveState(force) {
  const now = Date.now();
  if (!force && now - S.lastSave < 3000) return;
  S.lastSave = now;
  if (!S.cur || S.finished) return;
  const raw = P.serializeResume({ cur: S.cur, queue: S.queue }, elapsed(), S.rate, now);
  try { if (raw) localStorage.setItem(P.RESUME_KEY, raw); } catch {}
}

function restoreState() {
  let raw = null;
  try { raw = localStorage.getItem(P.RESUME_KEY); } catch {}
  const r = P.parseResume(raw, byFolder);
  if (!r) return;
  S.rate = r.rate;
  S.queue = r.queue;
  startPosition(r.cur, { offset: r.time, autoplay: false });
  $('resumeText').textContent = P.resumeLabel(r, byFolder);
  $('resumeBar').hidden = false;
}

$('resumeGo').addEventListener('click', () => { $('resumeBar').hidden = true; tryPlay(false); });
$('resumeNo').addEventListener('click', () => { $('resumeBar').hidden = true; });

// ── Controls ─────────────────────────────────────────────────────
$('playBtn').addEventListener('click', togglePlay);
$('nextBtn').addEventListener('click', goNext);
$('prevBtn').addEventListener('click', goPrev);
$('speedBtn').addEventListener('click', () => {
  S.rate = P.nextRate(S.rate);
  A.defaultPlaybackRate = S.rate;
  A.playbackRate = S.rate;
  updateNow();
  updatePositionState();
  saveState(true);
});
$('playAll').addEventListener('click', () => {
  const q = P.playAllQueue(briefings, today());
  if (!q.length) { toast('Nothing on air yet today.'); return; }
  playEntries(q);
});
$('clearQueue').addEventListener('click', () => setQueue([]));

const seek = $('seek');
seek.addEventListener('pointerdown', () => { S.seeking = true; });
seek.addEventListener('input', () => {
  S.seeking = true;
  const dur = sectionDuration();
  $('tElapsed').textContent = P.fmtTime((seek.value / 1000) * dur);
  seek.style.setProperty('--pct', `${seek.value / 10}%`);
});
seek.addEventListener('change', () => {
  const dur = sectionDuration();
  S.seeking = false;
  if (dur) seekTo((seek.value / 1000) * dur);
});
['pointerup', 'pointercancel', 'blur'].forEach(ev => seek.addEventListener(ev, () => { S.seeking = false; }));

// ── Views ────────────────────────────────────────────────────────
function updateAll() {
  updateNow();
  updateProgress();
  updateViews();
}

function updateProgress() {
  const dur = sectionDuration();
  const el = S.finished ? dur : Math.min(elapsed(), dur || Infinity);
  $('tTotal').textContent = P.fmtTime(dur);
  if (S.seeking) return;
  $('tElapsed').textContent = P.fmtTime(el);
  const v = dur ? Math.min(1000, Math.round((el / dur) * 1000)) : 0;
  seek.value = v;
  seek.style.setProperty('--pct', `${v / 10}%`);
  seek.disabled = !S.cur;
}

function updateNow() {
  const b = curBriefing(), s = curSection();
  const where = $('nowWhere');
  if (b && s) {
    where.textContent = `${b.title} · ${S.cur.index + 1} of ${secs(b).length}`;
    where.style.color = b.track === 'ingest' ? 'var(--ctp-peach)' : 'var(--ctp-blue)';
    $('nowTitle').textContent = s.headline;
  } else {
    where.textContent = 'Nothing playing';
    where.style.color = '';
    $('nowTitle').textContent = briefings.length ? 'Pick something to play' : 'Nothing on air yet';
  }
  const pb = $('playBtn');
  pb.setAttribute('aria-label', S.playing ? 'Pause' : 'Play');
  $('playIcon').innerHTML = S.playing ? ICON.pause.replace(/^<svg[^>]*>|<\/svg>$/g, '') : ICON.play.replace(/^<svg[^>]*>|<\/svg>$/g, '');
  $('prevBtn').disabled = !S.cur;
  $('nextBtn').disabled = !S.cur;
  $('speedBtn').textContent = P.rateLabel(S.rate);
  $('clearQueue').hidden = !S.queue.length;
  renderUpNext();
}

function renderUpNext() {
  const box = $('upNext');
  box.replaceChildren();
  const items = P.upNext({ cur: S.cur, queue: S.queue }, byFolder);
  if (!items.length) {
    box.append(h('div', { class: 'empty' }, S.cur ? 'Nothing queued after this.' : 'The queue is empty.'));
    return;
  }
  for (const it of items) {
    const main = h('button', {
      class: 'un-main', type: 'button',
      onclick: () => {
        if (it.kind === 'queue') {
          const rest = S.queue.slice(it.queueIndex + 1);
          S.queue = rest;
          startPosition(it.section == null
            ? { folder: it.folder, index: 0, single: false }
            : { folder: it.folder, index: it.section, single: true });
        } else {
          startPosition({ folder: it.folder, index: it.section, single: false });
        }
      },
    }, h('span', { class: 'un-title' }, it.title), h('span', { class: 'un-sub' }, it.sub));
    box.append(h('div', { class: 'un-row' }, main,
      h('span', { class: 'un-dur' }, P.fmtTime(it.duration)),
      it.kind === 'queue' && h('button', {
        class: 'un-rm', type: 'button', 'aria-label': `Remove ${it.title} from queue`,
        onclick: () => setQueue(P.queueRemove(S.queue, it.queueIndex)),
      }, '×')));
  }
}

function setPlayIcon(btn, playing, label) {
  btn.innerHTML = playing ? ICON.pause : ICON.play;
  btn.setAttribute('aria-label', (playing ? 'Pause ' : 'Play ') + label);
}

function updateViews() {
  const c = S.cur;
  const playing = S.playing;
  for (const r of refs.bplay) {
    const active = !!c && c.folder === r.folder;
    setPlayIcon(r.el, active && playing, r.label);
    r.card.classList.toggle('is-current', active);
  }
  for (const r of refs.hplay) {
    const active = !!c && c.folder === r.folder;
    setPlayIcon(r.el, active && playing, r.label);
  }
  for (const r of refs.sec) {
    const isCur = !!c && c.folder === r.folder && c.index === r.index;
    r.el.classList.toggle('playing', isCur);
    r.play.textContent = isCur && playing ? 'Playing'
      : (isCur && S.finished) || (!isCur && S.played.has(`${r.folder}#${r.index}`)) ? 'Replay' : 'Play';
    const q = P.inQueue(S.queue, r.folder, r.index);
    r.q.textContent = q ? 'In queue' : 'Add to queue';
    r.q.classList.toggle('on', q);
  }
  for (const r of refs.hsec) {
    r.el.classList.toggle('playing', !!c && c.folder === r.folder && c.index === r.index);
  }
  for (const r of refs.bq || []) {
    const q = P.inQueue(S.queue, r.folder, null);
    r.el.textContent = q ? 'Whole briefing in queue' : 'Add whole briefing to queue';
    r.el.classList.toggle('on', q);
  }
}

// ── Rendering ────────────────────────────────────────────────────
refs.bq = [];

function sectionCard(b, i, card) {
  const s = secs(b)[i];
  const play = h('button', { class: 'pill primary', type: 'button', onclick: () => playSection(b.folder, i) }, 'Play');
  const q = h('button', { class: 'pill', type: 'button', onclick: () => toggleQueue(b.folder, i) }, 'Add to queue');
  const origin = b.track === 'ingest'
    ? (b.source ? `Source: ${b.source}` : '')
    : (s.outlets && s.outlets.length ? s.outlets.join(', ') : '');
  const el = h('div', { class: 'sec' },
    h('div', { class: 'sec-top' },
      h('span', { class: 'sec-n' }, i + 1),
      h('span', { class: 'sec-h' }, s.headline),
      h('span', { class: 'sec-d' }, P.fmtTime(s.duration))),
    origin && h('div', { class: 'sec-o' }, origin),
    s.text && h('p', { class: 'sec-t' }, s.text),
    h('div', { class: 'sec-btns' }, play, q));
  refs.sec.push({ el, folder: b.folder, index: i, play, q });
  return el;
}

function briefingCard(b) {
  const n = secs(b).length;
  const label = `${b.title}`;
  const play = h('button', { class: 'b-play', type: 'button', onclick: () => playBriefing(b.folder) });
  const body = h('div', { class: 'b-body', hidden: !expanded.has(b.folder) });
  const chev = h('button', { class: 'chev', type: 'button', 'aria-label': 'Show sections', 'aria-expanded': String(expanded.has(b.folder)), html: ICON.chev });
  const toggle = () => {
    const open = body.hidden;
    body.hidden = !open;
    chev.setAttribute('aria-expanded', String(open));
    if (open) expanded.add(b.folder); else expanded.delete(b.folder);
  };
  chev.addEventListener('click', toggle);
  const text = h('button', { class: 'b-text', type: 'button', onclick: toggle },
    h('div', { class: 'b-kind' }, P.kindLabel(b)),
    h('div', { class: 'b-title' }, b.title),
    h('div', { class: 'b-meta' }, [hhmm(b.generated_at), fmtLen(b.duration), `${n} ${P.itemLabel(b)}`].filter(Boolean).join(' · ')));
  const card = h('article', { class: `card b ${b.track === 'ingest' ? 'ingest' : 'bulletin'}` },
    h('div', { class: 'b-head' }, play, text, chev), body);
  refs.bplay.push({ el: play, folder: b.folder, card, label });

  const bq = h('button', { class: 'pill', type: 'button', onclick: () => toggleQueue(b.folder, null) }, 'Add whole briefing to queue');
  refs.bq.push({ el: bq, folder: b.folder });
  body.append(h('div', { class: 'sec-btns' }, bq));
  for (let i = 0; i < n; i++) body.append(sectionCard(b, i, card));
  return card;
}

function renderToday() {
  const box = $('today');
  box.replaceChildren();
  const items = P.sortDay(briefings.filter(b => b.date === today()));
  $('playAll').disabled = !P.playAllQueue(briefings, today()).length;
  if (!items.length) {
    box.append(h('div', { class: 'card empty', style: 'padding:16px' },
      briefings.length ? 'Nothing on air yet today.' : 'Nothing on air yet.'));
    return;
  }
  for (const b of items) box.append(briefingCard(b));
}

function daySummary(items) {
  const bull = items.filter(b => b.track === 'bulletin').map(b => hhmm(b.generated_at)).filter(Boolean);
  const parts = [];
  if (bull.length) parts.push(`${bull.length > 1 ? 'Bulletins' : 'Bulletin'} at ${joinAnd(bull)}`);
  if (items.some(b => b.track === 'ingest')) parts.push('Explainer');
  return parts.join(' · ');
}

function historyBriefing(b) {
  const play = h('button', { class: 'hb-play', type: 'button', onclick: () => playBriefing(b.folder) });
  refs.hplay.push({ el: play, folder: b.folder, label: b.title });
  const box = h('div', { class: `hb ${b.track === 'ingest' ? 'ingest' : 'bulletin'}` },
    h('div', { class: 'hb-head' }, play,
      h('div', { class: 'hb-kind' }, h('b', {}, P.kindLabel(b)),
        ` · ${[hhmm(b.generated_at), fmtLen(b.duration)].filter(Boolean).join(' · ')}`)));
  secs(b).forEach((s, i) => {
    const row = h('button', { class: 'hb-sec', type: 'button', onclick: () => playSection(b.folder, i) },
      h('span', { class: 'n' }, i + 1), h('span', { class: 'h' }, s.headline), h('span', { class: 'd' }, P.fmtTime(s.duration)));
    refs.hsec.push({ el: row, folder: b.folder, index: i });
    box.append(row);
  });
  return box;
}

function renderHistory() {
  const box = $('history');
  box.replaceChildren();
  const days = P.groupByDay(briefings.filter(b => b.date !== today())).slice(0, 10);
  if (!days.length) {
    box.append(h('div', { class: 'card empty', style: 'padding:16px' }, 'No earlier days yet.'));
    return;
  }
  for (const d of days) {
    const open = daysOpen.has(d.date);
    const body = h('div', { class: 'day-body', hidden: !open }, d.items.map(historyBriefing));
    const head = h('button', { class: 'day-head', type: 'button', 'aria-expanded': String(open) },
      h('span', { class: 'd-text' }, h('div', { class: 'd-date' }, dayLabel(d.date)), h('div', { class: 'd-sum' }, daySummary(d.items))));
    head.insertAdjacentHTML('beforeend', ICON.chev);
    head.addEventListener('click', () => {
      const nowOpen = body.hidden;
      body.hidden = !nowOpen;
      head.setAttribute('aria-expanded', String(nowOpen));
      if (nowOpen) daysOpen.add(d.date); else daysOpen.delete(d.date);
    });
    box.append(h('div', { class: 'card day' }, head, body));
  }
}

// ── Boot ─────────────────────────────────────────────────────────
async function init() {
  initMediaSession();
  updateNow();
  try {
    const res = await fetch('/api/briefings', { cache: 'no-store' });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    briefings = (data.briefings || []).filter(b => b && b.folder && secs(b).length);
  } catch (err) {
    $('today').replaceChildren(h('div', { class: 'card error-box' }, `Could not load briefings (${err.message}).`));
    $('history').replaceChildren();
    return;
  }
  byFolder = P.indexBriefings(briefings);
  renderToday();
  renderHistory();
  updateAll();
  restoreState();
}

init();
