// ── Speech engines and their voices ─────────────────────────────
//
// Pure data and helpers (no DOM), shared by the Settings page and its tests.
// Keep the voice names in step with scraper/tts.py (PHONON_VOICES and
// DEFAULT_VOICES): the scraper falls back to the engine default for a name that
// does not suit the active engine, so a mismatch only costs the chosen voice.

export const DEFAULT_ENGINE = 'phonon';

export const ENGINES = [
  { value: 'phonon', label: 'Phonon (local, recommended)' },
  { value: 'edge', label: 'Microsoft Edge (online)' },
];

// British voices from the gradium/phonon-voices set, Freya first (the default).
export const PHONON_VOICES = [
  { value: 'Freya', label: '🇬🇧 Freya (Female)' },
  { value: 'Maeve', label: '🇬🇧 Maeve (Female)' },
  { value: 'Pippa', label: '🇬🇧 Pippa (Female)' },
  { value: 'Imogen', label: '🇬🇧 Imogen (Female)' },
  { value: 'Lottie', label: '🇬🇧 Lottie (Female)' },
  { value: 'Bryony', label: '🇬🇧 Bryony (Female)' },
  { value: 'Elodie-Rose', label: '🇬🇧 Elodie-Rose (Female)' },
  { value: 'Alfie', label: '🇬🇧 Alfie (Male)' },
  { value: 'Hugh', label: '🇬🇧 Hugh (Male)' },
  { value: 'Edwin', label: '🇬🇧 Edwin (Male)' },
  { value: 'Spencer', label: '🇬🇧 Spencer (Male)' },
  { value: 'Toby', label: '🇬🇧 Toby (Male)' },
  { value: 'Teddy', label: '🇬🇧 Teddy (Male)' },
];

export const EDGE_VOICES = [
  { value: 'en-GB-SoniaNeural', label: '🇬🇧 Sonia (Female)' },
  { value: 'en-GB-RyanNeural', label: '🇬🇧 Ryan (Male)' },
  { value: 'en-GB-LibbyNeural', label: '🇬🇧 Libby (Female)' },
  { value: 'en-US-AriaNeural', label: '🇺🇸 Aria (Female)' },
  { value: 'en-US-JennyNeural', label: '🇺🇸 Jenny (Female)' },
  { value: 'en-US-GuyNeural', label: '🇺🇸 Guy (Male)' },
  { value: 'en-US-BrianNeural', label: '🇺🇸 Brian (Male)' },
  { value: 'en-AU-NatashaNeural', label: '🇦🇺 Natasha (Female)' },
  { value: 'en-AU-WilliamNeural', label: '🇦🇺 William (Male)' },
];

const EDGE_DEFAULTS = {
  radio: 'en-GB-SoniaNeural', podcast: 'en-US-GuyNeural',
  bulletin: 'en-GB-RyanNeural', ingest: 'en-GB-SoniaNeural',
};

export function normaliseEngine(engine) {
  return ENGINES.some(e => e.value === engine) ? engine : DEFAULT_ENGINE;
}

export function voicesFor(engine) {
  return normaliseEngine(engine) === 'edge' ? EDGE_VOICES : PHONON_VOICES;
}

/** Phonon: Freya for every track. Edge: the per-track defaults. */
export function defaultVoice(engine, track) {
  return normaliseEngine(engine) === 'edge' ? (EDGE_DEFAULTS[track] || EDGE_DEFAULTS.radio) : 'Freya';
}

/** The listed voice matching `voice` (case-insensitive) for the engine, else null. */
export function listedVoice(engine, voice) {
  if (typeof voice !== 'string') return null;
  const want = voice.trim().toLowerCase();
  const hit = voicesFor(engine).find(v => v.value.toLowerCase() === want);
  return hit ? hit.value : null;
}

/** A stored voice if it suits the engine, otherwise the engine's default for the track. */
export function voiceForEngine(engine, stored, track) {
  return listedVoice(engine, stored) || defaultVoice(engine, track);
}

/** Friendly name for toasts: "Freya", "Elodie-Rose", or "Sonia" from en-GB-SoniaNeural. */
export function voiceDisplayName(engine, voice) {
  if (normaliseEngine(engine) === 'edge') return voice.split('-').pop().replace('Neural', '');
  return voice;
}

/** URL of the server's voice preview for an engine and voice. */
export function previewUrl(engine, voice) {
  return `/api/tts/preview?voice=${encodeURIComponent(voice)}&engine=${encodeURIComponent(normaliseEngine(engine))}`;
}
