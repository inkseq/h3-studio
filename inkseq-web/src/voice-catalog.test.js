import test from 'node:test';
import assert from 'node:assert/strict';
import { shownVoices, voiceFilters, voiceOverChoices, voiceSpeaks } from './voice-catalog.js';

const voices = [
  { id: 'a', gender: 'female', age: 'adult', speaks: true },
  { id: 'b', gender: 'female', age: 'child', speaks: false },
  { id: 'c', gender: 'male', age: 'senior', speaks: false },
  { id: 'd', gender: 'male', age: 'adult' },
];

test('filters follow the tags the list has, in a fixed order', () => {
  assert.deepEqual(voiceFilters(voices), {
    genders: ['female', 'male'],
    ages: ['child', 'adult', 'senior'],
  });
  // One value only is no choice, and a list without age tags offers no age filter.
  const old = [
    { id: 'a', gender: 'female' },
    { id: 'b', gender: 'female' },
  ];
  assert.deepEqual(voiceFilters(old), { genders: [], ages: [] });
});

test('a filter narrows the list and the voice in use always shows', () => {
  const ids = (filter, chosen) => shownVoices(voices, filter, chosen).map((voice) => voice.id);
  assert.deepEqual(ids({}), ['a', 'b', 'c', 'd']);
  assert.deepEqual(ids({ gender: 'male' }), ['c', 'd']);
  assert.deepEqual(ids({ gender: 'female', age: 'child' }), ['b']);
  assert.deepEqual(ids({ age: 'teen' }), []);
  assert.deepEqual(ids({ gender: 'male', age: 'senior' }, 'a'), ['a', 'c']);
});

test('the voice in use when the list opened comes first and later choices move nothing', () => {
  const ids = (filter, chosen, first) =>
    shownVoices(voices, filter, chosen, first).map((voice) => voice.id);
  assert.deepEqual(ids({}, 'c', 'c'), ['c', 'a', 'b', 'd']);
  // Another voice is chosen while the list is open: the order stays.
  assert.deepEqual(ids({}, 'd', 'c'), ['c', 'a', 'b', 'd']);
  // A filter hides the opening voice once it is no longer the one in use.
  assert.deepEqual(ids({ gender: 'female' }, 'd', 'c'), ['a', 'b', 'd']);
  assert.deepEqual(ids({}, '', 'gone'), ['a', 'b', 'c', 'd']);
});

test('a designed voice cannot say a line', () => {
  assert.equal(voiceSpeaks(voices, 'a'), true);
  assert.equal(voiceSpeaks(voices, 'b'), false);
  assert.equal(voiceSpeaks(voices, 'd'), true);
  assert.equal(voiceSpeaks(voices, ''), false);
  assert.equal(voiceSpeaks(voices, 'gone'), true);
});

test('voice-over offers the cast first, each voice once, only voices that can speak', () => {
  // The shape /v1/voices answers with: a name per language, and `speaks` false for a sample only.
  const catalog = [
    { id: 'v1', name: { zh: '沉稳', en: 'Steady' }, speaks: true },
    { id: 'v2', name: { zh: '明亮', en: 'Bright' }, speaks: true },
    { id: 'v3', name: { zh: '讲述', en: 'Narrator' } },
    { id: 'v4', name: { zh: '小女孩', en: 'Little girl' }, speaks: false },
  ];
  const cast = [
    { name: 'Old fisherman', voiceId: 'v2' },
    { name: 'His son', voiceId: 'v2' },
    { name: 'Ghost', voiceId: 'gone' },
    { name: 'Narrator', voiceId: '' },
    { name: 'Her daughter', voiceId: 'v4' },
  ];
  const { people, voices } = voiceOverChoices(cast, catalog, 'zh');
  assert.deepEqual(people, [{ id: 'v2', label: 'Old fisherman' }]);
  assert.deepEqual(voices, [
    { id: 'v1', label: '沉稳' },
    { id: 'v3', label: '讲述' },
  ]);
  // Every label is text the page can show: a name object as a child takes the whole page down.
  const english = voiceOverChoices(cast, catalog, 'en').voices;
  assert.deepEqual(
    english.map((v) => v.label),
    ['Steady', 'Narrator'],
  );
  assert.equal(voiceOverChoices([], [{ id: 'v9', name: {} }], 'zh').voices[0].label, 'v9');
  assert.deepEqual(voiceOverChoices(undefined, undefined), { people: [], voices: [] });
});
