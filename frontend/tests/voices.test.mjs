import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import * as V from '../js/voices.js';

const TRACKS = ['radio', 'podcast', 'bulletin', 'ingest'];

test('phonon is the default engine and Freya the default voice for every track', () => {
  assert.equal(V.DEFAULT_ENGINE, 'phonon');
  assert.equal(V.ENGINES[0].value, 'phonon');
  for (const t of TRACKS) assert.equal(V.defaultVoice('phonon', t), 'Freya');
  assert.equal(V.defaultVoice(undefined, 'radio'), 'Freya');
});

test('the phonon list is the 13 British voices, Freya first', () => {
  assert.deepEqual(V.PHONON_VOICES.map(v => v.value), [
    'Freya', 'Maeve', 'Pippa', 'Imogen', 'Lottie', 'Bryony', 'Elodie-Rose',
    'Alfie', 'Hugh', 'Edwin', 'Spencer', 'Toby', 'Teddy']);
});

test('the voice lists follow the engine', () => {
  assert.equal(V.voicesFor('phonon')[0].value, 'Freya');
  assert.equal(V.voicesFor('edge')[0].value, 'en-GB-SoniaNeural');
  assert.equal(V.voicesFor('nonsense'), V.PHONON_VOICES);
});

test('edge defaults per track are kept', () => {
  assert.deepEqual(TRACKS.map(t => V.defaultVoice('edge', t)),
    ['en-GB-SoniaNeural', 'en-US-GuyNeural', 'en-GB-RyanNeural', 'en-GB-SoniaNeural']);
});

test('a stored voice for the wrong engine falls back to that engine default', () => {
  assert.equal(V.voiceForEngine('phonon', 'en-GB-SoniaNeural', 'radio'), 'Freya');
  assert.equal(V.voiceForEngine('phonon', 'toby', 'radio'), 'Toby');
  assert.equal(V.voiceForEngine('phonon', null, 'podcast'), 'Freya');
  assert.equal(V.voiceForEngine('edge', 'Freya', 'podcast'), 'en-US-GuyNeural');
  assert.equal(V.voiceForEngine('edge', 'en-AU-WilliamNeural', 'podcast'), 'en-AU-WilliamNeural');
});

test('preview URL carries the engine and encodes the voice', () => {
  assert.equal(V.previewUrl('phonon', 'Elodie-Rose'), '/api/tts/preview?voice=Elodie-Rose&engine=phonon');
  assert.equal(V.previewUrl('edge', 'en-GB-RyanNeural'), '/api/tts/preview?voice=en-GB-RyanNeural&engine=edge');
  assert.match(V.previewUrl('phonon', 'Lucía'), /voice=Luc%C3%ADa&engine=phonon/);
});

test('display names', () => {
  assert.equal(V.voiceDisplayName('phonon', 'Elodie-Rose'), 'Elodie-Rose');
  assert.equal(V.voiceDisplayName('edge', 'en-GB-SoniaNeural'), 'Sonia');
});

test('the page has an engine select and no hard-coded voice options left', () => {
  const html = readFileSync(new URL('../index.html', import.meta.url), 'utf8');
  assert.match(html, /id="ttsEngineSelect"/);
  assert.doesNotMatch(html, /<option value="en-[A-Z]{2}-\w+Neural"/);
});
