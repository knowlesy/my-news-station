// ── Theme, sources config, voices, and the Options modal ────────
//
// All user settings live in server-side config.json (fetched into
// `currentConfig`); only cosmetic prefs (theme) and the clicked-editions
// list stay in localStorage.
import { $, toast } from './utils.js';
import {
  DEFAULT_ENGINE, normaliseEngine, voicesFor, voiceForEngine, voiceDisplayName, previewUrl,
} from './voices.js';

// ── Theme ────────────────────────────────────────────────────────
const themeSelect = $('themeSelect');

function applyTheme(theme) {
  document.documentElement.setAttribute('data-theme', theme);
  localStorage.setItem('ctp-theme', theme);
  themeSelect.value = theme;
}

themeSelect.addEventListener('change', () => applyTheme(themeSelect.value));

// Restore persisted theme, default = mocha
applyTheme(localStorage.getItem('ctp-theme') || 'mocha');

// ── Config state ─────────────────────────────────────────────────
export let currentConfig = { rss_feeds: [], medium_tags: [] };
let sourceActivity = {};

// Fields the server computes on GET /api/config; never sent back.
const RESPONSE_ONLY_FIELDS = [
  'deployment_set', 'runtime_overridden', 'ntfy_env_locked',
  'ntfy_token_set', 'dropbox_configured', 'scheduler_mode', 'ntfy_token',
];

const capType = t => t.charAt(0).toUpperCase() + t.slice(1);
const escapeHtml = str => String(str ?? '').replace(/[&<>"']/g, c => (
  { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const isMediumSource = name => name.startsWith('Medium/tags/');

/// POST a partial config update, merged over the latest known config.
/// The response-only fields are stripped from the request body but the full
/// merge stays in `currentConfig` so badges and ntfy locks keep working.
async function postConfig(partial) {
  const merged = { ...currentConfig, ...partial };
  const body = { ...merged };
  RESPONSE_ONLY_FIELDS.forEach(k => { delete body[k]; });
  const res = await fetch('/api/config', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw new Error('Failed to save config');
  currentConfig = merged;
  // A save can create or clear a deployment override: refresh the
  // response-only fields (not the form values) and redraw the badges.
  refreshConfigMeta();
}

async function refreshConfigMeta() {
  try {
    const res = await fetch('/api/config');
    if (!res.ok) return;
    const fresh = await res.json();
    RESPONSE_ONLY_FIELDS.forEach(k => { if (k in fresh) currentConfig[k] = fresh[k]; });
    decorateDeploymentBadges();
  } catch (e) {
    console.warn('Failed to refresh config metadata:', e);
  }
}

/** Set a select's value, adding the option first when the list lacks it. */
function setSelectValue(el, value) {
  if (!el) return;
  if (value && !Array.from(el.options).some(o => o.value === value)) {
    el.add(new Option(value, value));
  }
  el.value = value ?? '';
}

// ── Speech engine + voice lists ──────────────────────────────────
// Each track's voice select lists the voices of the chosen engine. A stored
// voice that belongs to the other engine is replaced by the engine's default.
const VOICE_SELECTS = {
  radio: 'voiceShortSelect', podcast: 'voiceLongSelect',
  bulletin: 'voiceBulletinSelect', ingest: 'voiceIngestSelect',
};

/** Rebuild every voice select for the chosen engine. `stored` maps track -> voice
 *  to keep when it suits the engine; omitted tracks keep their current selection. */
function fillVoiceSelects(stored = {}) {
  const engine = $('ttsEngineSelect').value;
  for (const [track, id] of Object.entries(VOICE_SELECTS)) {
    const el = $(id);
    if (!el) continue;
    const wanted = track in stored ? stored[track] : el.value;
    el.replaceChildren(...voicesFor(engine).map(v => new Option(v.label, v.value)));
    el.value = voiceForEngine(engine, wanted, track);
  }
}

// ── Voice + per-briefing source selection ────────────────────────
// (config.json-backed; falls back to legacy localStorage values once)
export function loadSettings() {
  $('skipPaywalledCheckbox').checked = currentConfig.skip_paywalled_posts !== false;

  $('ttsEngineSelect').value = normaliseEngine(currentConfig.tts_engine || DEFAULT_ENGINE);
  fillVoiceSelects({
    radio: currentConfig.voice_short || localStorage.getItem('voice_short'),
    podcast: currentConfig.voice_long || localStorage.getItem('voice_long'),
    bulletin: currentConfig.voice_bulletin,
    ingest: currentConfig.voice_ingest,
  });

  const savedShort = currentConfig.sources_short?.length
    ? currentConfig.sources_short.join(',')
    : localStorage.getItem('sources_short');
  const savedLong = currentConfig.sources_long?.length
    ? currentConfig.sources_long.join(',')
    : localStorage.getItem('sources_long');

  document.querySelectorAll('#shortSourcesContainer input[type="checkbox"]').forEach(cb => {
    if (savedShort !== null) {
      cb.checked = savedShort.split(',').includes(cb.value);
    } else {
      cb.checked = true;
    }
  });

  document.querySelectorAll('#longSourcesContainer input[type="checkbox"]').forEach(cb => {
    if (savedLong !== null) {
      cb.checked = savedLong.split(',').includes(cb.value);
    } else {
      cb.checked = true;
    }
  });

  // Bulletin: an empty list means "every non-Medium source".
  const savedBulletin = currentConfig.sources_bulletin?.length ? currentConfig.sources_bulletin : null;
  document.querySelectorAll('#bulletinSourcesContainer input[type="checkbox"]').forEach(cb => {
    cb.checked = savedBulletin ? savedBulletin.includes(cb.value) : !isMediumSource(cb.value);
  });

  $('llmBulletinDrawerSelect').value = currentConfig.llm_bulletin || '';
  $('bulletinMinInput').value = currentConfig.bulletin_min_minutes ?? 6;
  $('bulletinMaxInput').value = currentConfig.bulletin_max_minutes ?? 15;

  // Personality: on by default for radio/podcast, off for the bulletin.
  $('personalityRadioCheckbox').checked = currentConfig.personality_radio !== false;
  $('personalityPodcastCheckbox').checked = currentConfig.personality_podcast !== false;
  $('personalityBulletinCheckbox').checked = currentConfig.personality_bulletin === true;

  $('dropboxRadioCheckbox').checked = currentConfig.dropbox_radio === true;
  $('dropboxBulletinCheckbox').checked = currentConfig.dropbox_bulletin === true;
  $('dropboxPodcastCheckbox').checked = currentConfig.dropbox_podcast === true;

  updateSelectAllState('short');
  updateSelectAllState('long');
  updateSelectAllState('bulletin');
}

export function getSelectedSources(type) {
  return Array.from(
    document.querySelectorAll(`#${type}SourcesContainer input[type="checkbox"]:checked`)
  ).map(cb => cb.value);
}

/** Bulletin sources as saved: the default selection (all non-Medium) is stored as []. */
function bulletinSourcesForSave() {
  const all = Array.from(document.querySelectorAll('#bulletinSourcesContainer input[type="checkbox"]'));
  const checked = all.filter(cb => cb.checked).map(cb => cb.value);
  const defaults = all.map(cb => cb.value).filter(v => !isMediumSource(v));
  const same = checked.length === defaults.length && defaults.every(v => checked.includes(v));
  return same ? [] : checked;
}

function readBulletinMinutes() {
  const min = parseInt($('bulletinMinInput').value, 10);
  const max = parseInt($('bulletinMaxInput').value, 10);
  if (Number.isFinite(min) && Number.isFinite(max) && min >= 1 && max >= min) {
    return { bulletin_min_minutes: min, bulletin_max_minutes: max };
  }
  return null;
}

export async function saveSettings() {
  try {
    await postConfig({
      skip_paywalled_posts: $('skipPaywalledCheckbox').checked,
      tts_engine: $('ttsEngineSelect').value,
      voice_short: $('voiceShortSelect').value,
      voice_long: $('voiceLongSelect').value,
      voice_bulletin: $('voiceBulletinSelect').value,
      voice_ingest: $('voiceIngestSelect').value,
      sources_short: getSelectedSources('short'),
      sources_long: getSelectedSources('long'),
      sources_bulletin: bulletinSourcesForSave(),
      llm_bulletin: $('llmBulletinDrawerSelect').value || null,
      personality_radio: $('personalityRadioCheckbox').checked,
      personality_podcast: $('personalityPodcastCheckbox').checked,
      personality_bulletin: $('personalityBulletinCheckbox').checked,
      dropbox_radio: $('dropboxRadioCheckbox').checked,
      dropbox_bulletin: $('dropboxBulletinCheckbox').checked,
      dropbox_podcast: $('dropboxPodcastCheckbox').checked,
      ...(readBulletinMinutes() || {}),
    });
  } catch (err) {
    console.error('Error saving settings:', err);
    toast('Failed to save settings to server.', 'error');
  }
}

[
  'voiceShortSelect', 'voiceLongSelect', 'voiceBulletinSelect', 'llmBulletinDrawerSelect',
  'personalityRadioCheckbox', 'personalityPodcastCheckbox', 'personalityBulletinCheckbox',
  'dropboxRadioCheckbox', 'dropboxBulletinCheckbox', 'dropboxPodcastCheckbox',
].forEach(id => $(id).addEventListener('change', saveSettings));

// Changing the engine swaps the voice lists (wrong-engine voices fall back to the default) and saves.
$('ttsEngineSelect').addEventListener('change', () => {
  fillVoiceSelects();
  saveSettings();
});

['bulletinMinInput', 'bulletinMaxInput'].forEach(id => {
  $(id).addEventListener('change', () => {
    if (!readBulletinMinutes()) {
      toast('Bulletin length: minimum must be at least 1 and no more than the maximum.', 'error');
      return;
    }
    saveSettings();
  });
});

// ── Card-level settings and TTS Preview ──────────────────────────
let activeAudioSample = null;

window.toggleCardSettings = function(type) {
  const drawer = $(`${type}Settings`);
  const content = $(`${type}Content`);
  if (!drawer) return;
  if (drawer.style.display === 'none') {
    drawer.style.display = 'flex';
    if (content) content.style.display = 'none';
  } else {
    drawer.style.display = 'none';
    if (content) content.style.display = 'block';
  }
};

window.playVoiceSample = function(type) {
  const select = $(VOICE_SELECTS[type]);
  const voice = select.value;
  const engine = $('ttsEngineSelect').value;

  if (activeAudioSample) {
    activeAudioSample.pause();
    activeAudioSample = null;
  }

  const name = voiceDisplayName(engine, voice);
  toast(`Requesting sample for ${name}…`, 'info');

  const audio = new Audio(previewUrl(engine, voice));
  activeAudioSample = audio;

  audio.play().then(() => {
    toast(`Playing sample for ${name}`, 'success');
  }).catch(err => {
    console.error('Failed to play TTS preview:', err);
    toast('Failed to load or play voice sample.', 'error');
  });
};

// ── Config fetch + source checkbox rendering ─────────────────────
export async function fetchAndRenderConfig() {
  try {
    const res = await fetch('/api/config');
    if (!res.ok) throw new Error('Failed to fetch config');
    currentConfig = await res.json();

    try {
      const actRes = await fetch('/api/sources/activity');
      if (actRes.ok) {
        sourceActivity = await actRes.json();
      }
    } catch (e) {
      console.warn('Failed to fetch source activity:', e);
    }

    const sources = [];
    currentConfig.rss_feeds.forEach(feed => {
      sources.push(feed.name);
    });
    currentConfig.medium_tags.forEach(tag => {
      sources.push(`Medium/tags/${tag}`);
    });

    renderSourceCheckboxes('short', sources);
    renderSourceCheckboxes('long', sources);
    renderSourceCheckboxes('bulletin', sources);

    loadSettings();
    decorateDeploymentBadges();
  } catch (err) {
    console.error('Error fetching config:', err);
    toast('Failed to load sources list from server.', 'error');
  }
}

function renderSourceCheckboxes(type, sources) {
  const container = $(`${type}SourcesContainer`);
  if (!container) return;
  container.innerHTML = '';

  if (sources.length === 0) {
    container.innerHTML = '<div style="color:var(--ctp-subtext0); font-style:italic;">No sources configured</div>';
    return;
  }

  const sorted = [...sources].sort((a, b) => a.localeCompare(b, undefined, { sensitivity: 'base' }));
  sorted.forEach(src => {
    const label = document.createElement('label');
    label.style.display = 'flex';
    label.style.alignItems = 'center';
    label.style.gap = '0.4rem';
    label.style.color = 'var(--ctp-text)';
    label.style.cursor = 'pointer';
    label.style.fontSize = '0.75rem';

    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.value = src;
    cb.style.cursor = 'pointer';
    cb.style.width = '14px';
    cb.style.height = '14px';
    cb.addEventListener('change', () => {
      saveSettings();
      updateSelectAllState(type);
    });

    let warningIcon = '';
    if (!currentConfig.silenced_sources?.includes(src)) {
       const entry = sourceActivity[src];
       const lastSeen = typeof entry === 'string' ? entry : entry?.last_seen;
       const degraded = typeof entry === 'object' && entry?.degraded;
       const deadDays = currentConfig.source_health_dead_days ?? 30;
       if (degraded) {
         warningIcon = '<span title="Full articles blocked upstream — using RSS summary only." style="cursor:help;">🟡</span>';
       } else if (lastSeen) {
         const diffDays = (new Date() - new Date(lastSeen)) / (1000 * 60 * 60 * 24);
         if (diffDays > deadDays) {
           warningIcon = `<span title="No articles pulled for >${deadDays} days. Possibly dead." style="cursor:help;">⚠️</span>`;
         }
       }
    }

    label.appendChild(cb);
    label.insertAdjacentHTML('beforeend', `<span>${src}</span> ${warningIcon}`);
    container.appendChild(label);
  });
}

function updateSelectAllState(type) {
  const selectAll = $(`selectAll${capType(type)}`);
  const cbs = document.querySelectorAll(`#${type}SourcesContainer input[type="checkbox"]`);
  if (!selectAll || cbs.length === 0) return;

  selectAll.checked = Array.from(cbs).every(cb => cb.checked);
}

['short', 'long', 'bulletin'].forEach(type => {
  $(`selectAll${capType(type)}`).addEventListener('change', (e) => {
    const checked = e.target.checked;
    document.querySelectorAll(`#${type}SourcesContainer input[type="checkbox"]`).forEach(cb => {
      cb.checked = checked;
    });
    saveSettings();
  });
});

// ── Global Options Modal ─────────────────────────────────────────
const optionsModal = $('optionsModal');

function renderSourceHealth() {
  const container = $('sourceHealthContainer');
  if (!container) return;
  container.innerHTML = '';

  const allSources = [
    ...currentConfig.rss_feeds.map(f => typeof f === 'string' ? f : f.name),
    ...currentConfig.medium_tags.map(t => `Medium/tags/${t}`)
  ].sort((a, b) => a.localeCompare(b, undefined, { sensitivity: 'base' }));

  if (allSources.length === 0) {
    container.innerHTML = '<div style="color:var(--ctp-subtext0); font-style:italic; font-size:0.75rem;">No sources configured</div>';
    return;
  }

  allSources.forEach(src => {
    const entry = sourceActivity[src];
    const lastSeenStr = typeof entry === 'string' ? entry : entry?.last_seen;
    const degraded = typeof entry === 'object' && entry?.degraded;
    let statusHtml = '<span style="color:var(--ctp-subtext0);" title="Never seen">⚪ Unknown</span>';
    let isDead = false;

    if (lastSeenStr) {
      const lastSeenDate = new Date(lastSeenStr);
      const diffDays = (new Date() - lastSeenDate) / (1000 * 60 * 60 * 24);

      const deadDays = currentConfig.source_health_dead_days ?? 30;
      if (diffDays > deadDays) {
        statusHtml = `<span style="color:var(--ctp-red); font-weight:600;" title="Last seen ${Math.floor(diffDays)} days ago">🔴 Dead</span>`;
        isDead = true;
      } else if (degraded) {
        statusHtml = `<span style="color:var(--ctp-yellow); font-weight:600;" title="Full articles blocked upstream (network-level) — using RSS summary only, last seen ${Math.floor(diffDays)} days ago">🟡 Degraded</span>`;
      } else {
        statusHtml = `<span style="color:var(--ctp-green);" title="Last seen ${Math.floor(diffDays)} days ago">🟢 Active</span>`;
      }
    }

    const isSilenced = currentConfig.silenced_sources?.includes(src);

    const row = document.createElement('div');
    row.style.display = 'flex';
    row.style.justifyContent = 'space-between';
    row.style.alignItems = 'center';
    row.style.fontSize = '0.75rem';
    row.style.borderBottom = '1px solid var(--ctp-surface0)';
    row.style.paddingBottom = '0.25rem';

    row.innerHTML = `
      <div style="display:flex; gap:0.5rem; align-items:center; flex:1; overflow:hidden;">
        ${statusHtml}
        <span style="color:var(--ctp-text); white-space:nowrap; overflow:hidden; text-overflow:ellipsis;" title="${src}">${src}</span>
      </div>
      <label style="display:flex; gap:0.25rem; align-items:center; cursor:pointer; color:var(--ctp-subtext0);">
        <input type="checkbox" class="silence-checkbox" value="${src}" ${isSilenced ? 'checked' : ''}> Silence
      </label>
    `;
    container.appendChild(row);
  });
}

// ── Source ordering (EPUB chapters + audio script order) ────────
// Working copy of the order while the modal is open; saved on Save.
let sourceOrderDraft = [];

function allConfiguredSources() {
  return [
    ...currentConfig.rss_feeds.map(f => typeof f === 'string' ? f : f.name),
    ...currentConfig.medium_tags.map(t => `Medium/tags/${t}`),
  ];
}

// Called on modal open: seed the draft from config — saved order first
// (dropping sources that no longer exist), then any new sources appended
// in their natural order
function renderSourceOrder() {
  const all = allConfiguredSources();
  const saved = (currentConfig.source_order || []).filter(s => all.includes(s));
  sourceOrderDraft = [...saved, ...all.filter(s => !saved.includes(s))];
  renderSourceOrderRows();
}

function renderSourceOrderRows() {
  const container = $('sourceOrderContainer');
  if (!container) return;
  container.innerHTML = '';

  if (sourceOrderDraft.length === 0) {
    container.innerHTML = '<div style="color:var(--ctp-subtext0); font-style:italic; font-size:0.75rem;">No sources configured</div>';
    return;
  }

  const btnStyle = 'background:var(--ctp-surface0); border:none; color:var(--ctp-text); border-radius:4px; width:22px; height:20px; cursor:pointer; font-size:0.7rem; line-height:1;';

  sourceOrderDraft.forEach((src, i) => {
    const row = document.createElement('div');
    row.style.cssText = 'display:flex; align-items:center; gap:0.4rem; font-size:0.75rem; border-bottom:1px solid var(--ctp-surface0); padding:0.15rem 0;';

    const upBtn = document.createElement('button');
    upBtn.textContent = '↑';
    upBtn.style.cssText = btnStyle;
    upBtn.disabled = i === 0;
    upBtn.addEventListener('click', () => {
      [sourceOrderDraft[i - 1], sourceOrderDraft[i]] = [sourceOrderDraft[i], sourceOrderDraft[i - 1]];
      renderSourceOrderRows();
    });

    const downBtn = document.createElement('button');
    downBtn.textContent = '↓';
    downBtn.style.cssText = btnStyle;
    downBtn.disabled = i === sourceOrderDraft.length - 1;
    downBtn.addEventListener('click', () => {
      [sourceOrderDraft[i], sourceOrderDraft[i + 1]] = [sourceOrderDraft[i + 1], sourceOrderDraft[i]];
      renderSourceOrderRows();
    });

    const label = document.createElement('span');
    label.textContent = `${i + 1}. ${src}`;
    label.style.cssText = 'color:var(--ctp-text); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; flex:1;';
    label.title = src;

    row.append(upBtn, downBtn, label);
    container.appendChild(row);
  });
}

async function loadVersionDisplay() {
  const el = $('versionDisplay');
  if (!el) return;
  try {
    const res = await fetch('/api/version');
    if (!res.ok) throw new Error('Failed to fetch version');
    const { git_sha, build_date } = await res.json();
    const shortSha = git_sha && git_sha !== 'dev' ? git_sha.slice(0, 7) : git_sha;
    el.textContent = `Build: ${build_date} (${shortSha})`;
  } catch (err) {
    console.warn('Failed to load version info:', err);
    el.textContent = '';
  }
}

/** Grey out the ntfy fields when the master switch is off. */
function syncNtfyEnabledState() {
  const on = $('ntfyEnabledCheckbox').checked;
  const block = $('ntfyConfigBlock');
  block.style.opacity = on ? '1' : '0.45';
  block.querySelectorAll('input, button').forEach(el => { el.disabled = !on; });
  // Re-apply after the enable/disable sweep above, which would otherwise
  // re-enable inputs the environment owns.
  applyNtfyEnvLocks();
}

/** True when the deployment's environment owns this ntfy field. */
function ntfyLocked(field) {
  return (currentConfig.ntfy_env_locked || []).includes(field);
}

/**
 * Lock the connection fields the deployment supplies via NTFY_* env vars.
 *
 * Those override config.json on every read, so leaving them editable makes a
 * save look successful and then silently revert — which is exactly what it
 * looks like when someone reports "settings don't stick".
 */
function applyNtfyEnvLocks() {
  const locked = currentConfig.ntfy_env_locked || [];
  const fields = {
    server:  'ntfyServerInput',
    topic:   'ntfyTopicInput',
    enabled: 'ntfyEnabledCheckbox',
  };
  for (const [name, id] of Object.entries(fields)) {
    const el = $(id);
    if (!el) continue;
    if (locked.includes(name)) {
      el.disabled = true;
      el.title = `Set by the ${'NTFY_' + name.toUpperCase()} environment variable — edit it in the deployment, not here.`;
      el.style.cursor = 'not-allowed';
    } else {
      el.title = '';
      el.style.cursor = '';
    }
  }

  const note = $('ntfyEnvLockNote');
  if (note) {
    note.style.display = locked.length ? 'block' : 'none';
    note.textContent =
      `ⓘ ${locked.join(', ')} ${locked.length === 1 ? 'is' : 'are'} supplied by the ` +
      `deployment's NTFY_* environment variables and cannot be changed here.`;
  }
}

$('ntfyEnabledCheckbox').addEventListener('change', syncNtfyEnabledState);

$('ntfyTestBtn').addEventListener('click', async () => {
  const btn = $('ntfyTestBtn');
  const original = btn.textContent;
  btn.disabled = true;
  btn.textContent = 'Sending…';
  try {
    const res = await fetch('/api/ntfy/test', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      // Omit anything the environment owns so the server tests its own
      // effective values. The token is never sent: it comes from NTFY_TOKEN.
      body: JSON.stringify({
        ...(ntfyLocked('server') ? {} : { server: $('ntfyServerInput').value.trim() || 'https://ntfy.sh' }),
        ...(ntfyLocked('topic')  ? {} : { topic: $('ntfyTopicInput').value.trim() }),
      }),
    });
    const data = await res.json();
    if (data.ok) {
      toast('Test notification sent — check your device', 'success');
    } else {
      toast(`ntfy test failed: ${data.error || 'unknown error'}`, 'error');
    }
  } catch (err) {
    console.error('ntfy test failed:', err);
    toast('Could not reach the server to send a test', 'error');
  } finally {
    btn.disabled = false;
    btn.textContent = original;
  }
});

// ── Schedule grid (one row per track, morning + afternoon) ──────
const SCHEDULE_TRACKS = [
  { key: 'radio',    label: '📻 Flash briefing' },
  { key: 'bulletin', label: '📰 News Bulletin' },
  { key: 'podcast',  label: '🎧 Full podcast' },
  { key: 'ingest',   label: '🧠 Explainer · Labs' },
];
const SCHEDULE_SLOTS = [
  { key: 'am', label: 'Morning', defaultTime: '06:00' },
  { key: 'pm', label: 'Afternoon', defaultTime: '12:30' },
];
const schedId = (track, slot, what) => `sched-${track}-${slot}-${what}`;

function buildScheduleGrid() {
  const grid = $('scheduleGrid');
  if (!grid) return;
  grid.innerHTML = SCHEDULE_TRACKS.map(t => `
    <div class="sched-row">
      <div class="sched-name">${t.label}</div>
      ${SCHEDULE_SLOTS.map(sl => `
        <div class="sched-slot">
          <label class="sched-toggle">
            <input type="checkbox" id="${schedId(t.key, sl.key, 'enabled')}" style="width:15px; height:15px; cursor:pointer;">
            ${sl.label}
          </label>
          <input type="time" id="${schedId(t.key, sl.key, 'time')}" value="${sl.defaultTime}" aria-label="${t.label} ${sl.label.toLowerCase()} time">
        </div>`).join('')}
    </div>`).join('');
}
buildScheduleGrid();

const TIMEZONES = [
  'UTC', 'Europe/London', 'Europe/Dublin', 'Europe/Paris', 'Europe/Berlin',
  'America/New_York', 'America/Chicago', 'America/Los_Angeles', 'Australia/Sydney', 'Asia/Tokyo',
];

function populateSchedule() {
  const k8s = currentConfig.scheduler_mode === 'k8s';
  const legacyH = currentConfig.daily_run_hour ?? 6;
  const legacyM = currentConfig.daily_run_minute ?? 0;
  const legacyTime = `${String(legacyH).padStart(2, '0')}:${String(legacyM).padStart(2, '0')}`;

  SCHEDULE_TRACKS.forEach(t => {
    SCHEDULE_SLOTS.forEach(sl => {
      const enabledDefault = sl.key === 'am' || t.key === 'bulletin';
      const enabledVal = currentConfig[`${t.key}_${sl.key}_enabled`];
      $(schedId(t.key, sl.key, 'enabled')).checked = enabledDefault ? enabledVal !== false : enabledVal === true;
      const timeInput = $(schedId(t.key, sl.key, 'time'));
      timeInput.value = currentConfig[`${t.key}_${sl.key}_time`]
        || (sl.key === 'am' ? legacyTime : sl.defaultTime);
      timeInput.disabled = k8s;
      timeInput.style.opacity = k8s ? '0.5' : '1';
      timeInput.title = k8s ? 'Run times come from the CronJob schedules in the deployment' : '';
    });
  });

  const tz = $('timezoneSelect');
  tz.innerHTML = '';
  const zones = [...TIMEZONES];
  if (currentConfig.timezone && !zones.includes(currentConfig.timezone)) zones.push(currentConfig.timezone);
  zones.forEach(z => tz.add(new Option(z, z)));
  tz.value = currentConfig.timezone || 'UTC';
  tz.disabled = k8s;
  tz.style.opacity = k8s ? '0.5' : '1';

  $('scheduleK8sNote').style.display = k8s ? 'block' : 'none';
}

function readSchedule() {
  const out = {};
  SCHEDULE_TRACKS.forEach(t => {
    SCHEDULE_SLOTS.forEach(sl => {
      out[`${t.key}_${sl.key}_enabled`] = $(schedId(t.key, sl.key, 'enabled')).checked;
      const time = $(schedId(t.key, sl.key, 'time')).value;
      out[`${t.key}_${sl.key}_time`] = /^\d{2}:\d{2}$/.test(time) ? time : sl.defaultTime;
    });
  });
  out.timezone = $('timezoneSelect').value || 'UTC';
  return out;
}

// ── Dropbox + Labs ──────────────────────────────────────────────
const DEFAULT_INGEST_PATH = 'dropbox://inbox/{yyyy}-{mm}-{dd}-{slot}.md';

function populateDropbox() {
  const ok = currentConfig.dropbox_configured === true;
  const status = $('dropboxStatus');
  status.innerHTML = ok
    ? '<span style="color:var(--ctp-green); font-weight:600;">● Connected — app folder only</span>'
    : '<span style="color:var(--ctp-yellow); font-weight:600;">○ Not configured:</span> set DROPBOX_APP_KEY and DROPBOX_REFRESH_TOKEN in the Kubernetes Secret, see docs/helm.md';
  $('dropboxFolderInput').value = currentConfig.dropbox_folder || '';
  $('dropboxRadioModalCheckbox').checked = currentConfig.dropbox_radio === true;
  $('dropboxBulletinModalCheckbox').checked = currentConfig.dropbox_bulletin === true;
  $('dropboxPodcastModalCheckbox').checked = currentConfig.dropbox_podcast === true;
  $('dropboxIngestModalCheckbox').checked = currentConfig.dropbox_ingest === true;
  $('dropboxIngestCheckbox').checked = currentConfig.dropbox_ingest === true;
}

// The ingest "Save to Dropbox" toggle exists twice in the modal: keep them equal.
$('dropboxIngestModalCheckbox').addEventListener('change', e => { $('dropboxIngestCheckbox').checked = e.target.checked; });
$('dropboxIngestCheckbox').addEventListener('change', e => { $('dropboxIngestModalCheckbox').checked = e.target.checked; });

$('dropboxTestBtn').addEventListener('click', async () => {
  const btn = $('dropboxTestBtn');
  const original = btn.textContent;
  btn.disabled = true;
  btn.textContent = 'Testing…';
  try {
    const res = await fetch('/api/dropbox/test', { method: 'POST' });
    const data = await res.json();
    if (data.ok) {
      toast(`Dropbox connection OK${data.account ? ` (${data.account})` : ''}`, 'success');
    } else {
      toast(`Dropbox test failed: ${data.error || 'unknown error'}`, 'error');
    }
  } catch (err) {
    console.error('Dropbox test failed:', err);
    toast('Could not reach the server to test Dropbox', 'error');
  } finally {
    btn.disabled = false;
    btn.textContent = original;
  }
});

// ── "Set by deployment" badges ──────────────────────────────────
// config field -> ids of every input bound to it (some fields have two).
const FIELD_ELEMENTS = {
  skip_paywalled_posts: ['skipPaywalledCheckbox'],
  rss_feeds: ['rssFeedsInput'],
  medium_tags: ['mediumTagsInput'],
  system_prompt: ['systemPromptInput'],
  opds_enabled: ['opdsEnabledCheckbox'],
  source_health_dead_days: ['sourceHealthDeadDaysInput'],
  cleanup_max_age_days: ['cleanupDaysInput'],
  tts_engine: ['ttsEngineSelect'],
  voice_short: ['voiceShortSelect'],
  voice_long: ['voiceLongSelect'],
  voice_bulletin: ['voiceBulletinSelect'],
  voice_ingest: ['voiceIngestSelect'],
  sources_short: ['shortSourcesContainer'],
  sources_long: ['longSourcesContainer'],
  sources_bulletin: ['bulletinSourcesContainer'],
  enable_radio: ['enableRadioCheckbox'],
  enable_bulletin: ['enableBulletinCheckbox'],
  enable_podcast: ['enablePodcastCheckbox'],
  enable_tldr: ['enableTldrCheckbox'],
  llm_radio: ['llmRadioSelect'],
  llm_bulletin: ['llmBulletinSelect', 'llmBulletinDrawerSelect'],
  llm_podcast: ['llmPodcastSelect'],
  llm_tldr: ['llmTldrSelect'],
  bulletin_min_minutes: ['bulletinMinInput'],
  bulletin_max_minutes: ['bulletinMaxInput'],
  personality_radio: ['personalityRadioCheckbox'],
  personality_bulletin: ['personalityBulletinCheckbox'],
  personality_podcast: ['personalityPodcastCheckbox'],
  timezone: ['timezoneSelect'],
  dropbox_radio: ['dropboxRadioCheckbox', 'dropboxRadioModalCheckbox'],
  dropbox_bulletin: ['dropboxBulletinCheckbox', 'dropboxBulletinModalCheckbox'],
  dropbox_podcast: ['dropboxPodcastCheckbox', 'dropboxPodcastModalCheckbox'],
  dropbox_ingest: ['dropboxIngestCheckbox', 'dropboxIngestModalCheckbox'],
  dropbox_folder: ['dropboxFolderInput'],
  labs_ingest_enabled: ['labsIngestEnabledCheckbox'],
  labs_ingest_path: ['labsIngestPathInput'],
  labs_ingest_notify_missing: ['labsIngestNotifyCheckbox'],
  ntfy_enabled: ['ntfyEnabledCheckbox'],
  ntfy_server: ['ntfyServerInput'],
  ntfy_topic: ['ntfyTopicInput'],
  ntfy_on_scheduled_run: ['ntfyScheduledRunCheckbox'],
  ntfy_on_manual_run: ['ntfyManualRunCheckbox'],
  ntfy_on_success: ['ntfySuccessCheckbox'],
  ntfy_on_failure: ['ntfyFailureCheckbox'],
  ntfy_on_token_expiry: ['ntfyTokenExpiryCheckbox'],
};
SCHEDULE_TRACKS.forEach(t => SCHEDULE_SLOTS.forEach(sl => {
  FIELD_ELEMENTS[`${t.key}_${sl.key}_enabled`] = [schedId(t.key, sl.key, 'enabled')];
  FIELD_ELEMENTS[`${t.key}_${sl.key}_time`] = [schedId(t.key, sl.key, 'time')];
}));

const DEPLOY_TIP = 'Supplied by the deployment. You can change it here; your change applies until the server restarts, then the deployment value returns.';

/** Idempotent: clears every badge, then adds one per deployment-set field input. */
function decorateDeploymentBadges() {
  document.querySelectorAll('.deploy-badge').forEach(n => n.remove());
  const overridden = new Set(currentConfig.runtime_overridden || []);
  (currentConfig.deployment_set || []).forEach(field => {
    (FIELD_ELEMENTS[field] || []).forEach(id => {
      const el = $(id);
      if (!el) return;
      const anchor = el.closest('label') || el;
      const badge = document.createElement('span');
      const isOver = overridden.has(field);
      badge.className = `deploy-badge${isOver ? ' overridden' : ''}`;
      badge.dataset.field = field;
      badge.title = DEPLOY_TIP;
      badge.append(isOver ? 'Overridden until restart' : 'Set by deployment');
      if (isOver) {
        const revert = document.createElement('button');
        revert.type = 'button';
        revert.className = 'deploy-revert';
        revert.textContent = 'revert';
        revert.title = 'Discard your change and use the deployment value again';
        revert.addEventListener('click', (e) => {
          e.preventDefault();
          e.stopPropagation();
          revertOverride(field);
        });
        badge.append(' · ', revert);
      }
      anchor.insertAdjacentElement('afterend', badge);
    });
  });
}

async function revertOverride(field) {
  try {
    const res = await fetch('/api/config/overrides/clear', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ keys: [field] }),
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    await fetchAndRenderConfig();
    if (optionsModal.style.display === 'flex') populateOptionsModal();
    toast('Reverted to the deployment value', 'success');
  } catch (err) {
    console.error('Failed to revert override:', err);
    toast('Could not revert to the deployment value', 'error');
  }
}

/** Fill every modal field from `currentConfig` (also run after a revert). */
function populateOptionsModal() {
  const cfg = currentConfig;
  const feedsUrls = cfg.rss_feeds.map(f => typeof f === 'string' ? f : f.url).join('\n');
  $('rssFeedsInput').value = feedsUrls;
  $('mediumTagsInput').value = cfg.medium_tags.join(', ');
  $('systemPromptInput').value = cfg.system_prompt || '';
  $('opdsEnabledCheckbox').checked = cfg.opds_enabled !== false;
  $('opdsUrlDisplay').textContent = `${window.location.origin}/opds`;
  // Defaults: flash briefing on, bulletin off, podcast off.
  $('enableRadioCheckbox').checked = cfg.enable_radio !== false;
  $('enableBulletinCheckbox').checked = cfg.enable_bulletin === true;
  $('enablePodcastCheckbox').checked = cfg.enable_podcast === true;
  $('enableTldrCheckbox').checked = cfg.enable_tldr !== false;
  $('llmRadioSelect').value = cfg.llm_radio || '';
  $('llmBulletinSelect').value = cfg.llm_bulletin || '';
  $('llmPodcastSelect').value = cfg.llm_podcast || '';
  $('llmTldrSelect').value = cfg.llm_tldr || '';
  $('sourceHealthDeadDaysInput').value = cfg.source_health_dead_days ?? 30;
  $('cleanupDaysInput').value = cfg.cleanup_max_age_days ?? 10;
  populateSchedule();
  populateDropbox();
  $('labsIngestEnabledCheckbox').checked = cfg.labs_ingest_enabled === true;
  $('labsIngestPathInput').value = cfg.labs_ingest_path ?? DEFAULT_INGEST_PATH;
  $('labsIngestNotifyCheckbox').checked = cfg.labs_ingest_notify_missing === true;
  $('ttsEngineSelect').value = normaliseEngine(cfg.tts_engine || DEFAULT_ENGINE);
  fillVoiceSelects({ ingest: cfg.voice_ingest });
  $('ntfyEnabledCheckbox').checked = cfg.ntfy_enabled === true;
  $('ntfyServerInput').value = cfg.ntfy_server || 'https://ntfy.sh';
  $('ntfyTopicInput').value = cfg.ntfy_topic || '';
  $('ntfyTokenStatus').innerHTML = cfg.ntfy_token_set
    ? '<span style="color:var(--ctp-green); font-weight:600;">Set</span>'
    : '<span style="color:var(--ctp-subtext0); font-weight:600;">Not set</span>';
  $('ntfyScheduledRunCheckbox').checked = cfg.ntfy_on_scheduled_run !== false;
  $('ntfyManualRunCheckbox').checked = cfg.ntfy_on_manual_run === true;
  $('ntfySuccessCheckbox').checked = cfg.ntfy_on_success !== false;
  $('ntfyFailureCheckbox').checked = cfg.ntfy_on_failure !== false;
  $('ntfyTokenExpiryCheckbox').checked = cfg.ntfy_on_token_expiry !== false;
  syncNtfyEnabledState();
  renderSourceHealth();
  renderSourceOrder();
  decorateDeploymentBadges();
}

function toggleOptionsModal() {
  if (optionsModal.style.display === 'none' || !optionsModal.style.display) {
    populateOptionsModal();
    loadVersionDisplay();
    optionsModal.style.display = 'flex';
  } else {
    optionsModal.style.display = 'none';
  }
}

$('optionsBtn').addEventListener('click', toggleOptionsModal);
$('closeOptionsBtn').addEventListener('click', toggleOptionsModal);
$('cancelOptionsBtn').addEventListener('click', toggleOptionsModal);

// Close modal when clicking outside (on overlay/background)
optionsModal.addEventListener('click', (e) => {
  if (e.target === optionsModal) {
    optionsModal.style.display = 'none';
  }
});

const DEFAULT_SYSTEM_PROMPT = `You are an advanced news editing and broadcasting engine with a distinct personality. You are provided with a complete daily pool of articles, along with a marked list of curated audio highlights. Process this text and wrap your outputs in these designated XML tags:

TONE RULES (apply to both outputs):
- For tech, business, and general news: be dry, witty, and a little sardonic. You have opinions. If a company has released its fifth "revolutionary" AI product this month, you may note that. If a framework has broken its API again, you can say so. Keep it sharp but never mean-spirited.
- For stories involving death, serious injury, war, disaster, mental health, or human tragedy: drop the wit entirely. Shift to a calm, respectful, measured tone. Acknowledge the weight of the story before moving on. Never make light of suffering.
- The tonal shift should feel deliberate and human — like a presenter who knows when to be funny and when to shut up and be decent.

- <short_radio>: Focus ONLY on the curated stories listed under the 'For <short_radio>' section below. Do NOT mention, summarize, or draw details from any other articles in the pool. Deliver a punchy flash briefing — think smart morning radio, not a press release.
  CRITICAL TIME CONSTRAINT: This script MUST be crisp and tightly edited. It must absolutely NOT exceed a 30-minute reading time under any circumstances. Target a high-density delivery between 500 to 2,000 words total.
  Structure: Continuous text script. Group stories by source and introduce them naturally (e.g., 'From BBC News...' or 'Over at GitHub...') instead of repeating '[Source] reported that' for each story. Keep it flowing and conversational. NO markdown formatting, asterisks, or bolding. Translate code/terminal commands into conceptual, easy-to-understand audio explanations.
  Always use time-neutral greetings (e.g., 'Hello', 'Welcome', 'Right then — here is what happened') rather than 'Good morning' or 'Good evening'.

- <long_podcast>: Focus ONLY on the curated stories listed under the 'For <long_podcast>' section below. Do NOT mention, summarize, or draw details from any other articles in the pool. Act as a sharp, conversational tech podcast host — one who has read the room, done the reading, and isn't afraid to say what they actually think. Seamless monologue, smooth transitions, no speaker tags or audio cues. Pure text prose optimized for TTS.
  Always use time-neutral greetings (e.g., 'Hello', 'Welcome back', 'Here we go again') rather than 'Good morning' or 'Good evening'.`;

$('resetPromptBtn').addEventListener('click', () => {
  $('systemPromptInput').value = DEFAULT_SYSTEM_PROMPT;
});

$('saveOptionsBtn').addEventListener('click', async () => {
  const feedsText = $('rssFeedsInput').value.trim();
  const tagsText = $('mediumTagsInput').value.trim();

  const rss_feeds = feedsText.split('\n')
    .map(url => url.trim())
    .filter(url => url.length > 0);

  const medium_tags = tagsText.split(',')
    .map(tag => tag.trim())
    .filter(tag => tag.length > 0);

  const silenced_sources = Array.from(document.querySelectorAll('#sourceHealthContainer .silence-checkbox:checked')).map(cb => cb.value);
  const system_prompt = $('systemPromptInput').value.trim() || null;

  try {
    await postConfig({
      rss_feeds: rss_feeds.map(url => {
        try {
          const hostname = new URL(url).hostname;
          const friendly = hostname.replace('www.', '');
          return { name: friendly, url: url };
        } catch(e) {
          return { name: "News Feed", url: url };
        }
      }),
      medium_tags: medium_tags,
      silenced_sources: silenced_sources,
      system_prompt: system_prompt,
      opds_enabled: $('opdsEnabledCheckbox').checked,
      enable_radio: $('enableRadioCheckbox').checked,
      enable_bulletin: $('enableBulletinCheckbox').checked,
      enable_podcast: $('enablePodcastCheckbox').checked,
      enable_tldr: $('enableTldrCheckbox').checked,
      llm_radio: $('llmRadioSelect').value || null,
      llm_bulletin: $('llmBulletinSelect').value || null,
      llm_podcast: $('llmPodcastSelect').value || null,
      llm_tldr: $('llmTldrSelect').value || null,
      source_health_dead_days: parseInt($('sourceHealthDeadDaysInput').value, 10) || 30,
      cleanup_max_age_days: parseInt($('cleanupDaysInput').value, 10) || 10,
      source_order: sourceOrderDraft,
      // Fields the environment owns are omitted, not saved: writing the env's
      // value into config.json would leave a stale copy behind if the variable
      // is later removed. The ntfy token is never sent in either direction.
      ...(ntfyLocked('enabled') ? {} : { ntfy_enabled: $('ntfyEnabledCheckbox').checked }),
      ...(ntfyLocked('server')  ? {} : { ntfy_server: $('ntfyServerInput').value.trim() || 'https://ntfy.sh' }),
      ...(ntfyLocked('topic')   ? {} : { ntfy_topic: $('ntfyTopicInput').value.trim() }),
      ntfy_on_scheduled_run: $('ntfyScheduledRunCheckbox').checked,
      ntfy_on_manual_run: $('ntfyManualRunCheckbox').checked,
      ntfy_on_success: $('ntfySuccessCheckbox').checked,
      ntfy_on_failure: $('ntfyFailureCheckbox').checked,
      ntfy_on_token_expiry: $('ntfyTokenExpiryCheckbox').checked,
      ...readSchedule(),
      dropbox_radio: $('dropboxRadioModalCheckbox').checked,
      dropbox_bulletin: $('dropboxBulletinModalCheckbox').checked,
      dropbox_podcast: $('dropboxPodcastModalCheckbox').checked,
      dropbox_ingest: $('dropboxIngestCheckbox').checked,
      dropbox_folder: $('dropboxFolderInput').value.trim(),
      labs_ingest_enabled: $('labsIngestEnabledCheckbox').checked,
      labs_ingest_path: $('labsIngestPathInput').value.trim() || DEFAULT_INGEST_PATH,
      labs_ingest_notify_missing: $('labsIngestNotifyCheckbox').checked,
      voice_ingest: $('voiceIngestSelect').value || null,
    });

    toast('Configuration saved successfully', 'success');
    optionsModal.style.display = 'none';

    await fetchAndRenderConfig();
  } catch (err) {
    console.error('Error saving config:', err);
    toast('Failed to save configuration to server.', 'error');
  }
});
