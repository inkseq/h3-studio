// Our voice list in the picker (h3-studio#1226): which filters to offer and which voices a
// filter shows. The server tags every voice with a gender and an age band; the name carries
// the manner. A filter with one value only is not offered, and the voice in use always shows.
export const VOICE_GENDERS = ['female', 'male'];
export const VOICE_AGES = ['child', 'teen', 'young', 'adult', 'senior'];

const present = (voices, key, order) =>
  order.filter((value) => voices.some((voice) => voice[key] === value));

export function voiceFilters(voices) {
  const genders = present(voices, 'gender', VOICE_GENDERS),
    ages = present(voices, 'age', VOICE_AGES);
  return { genders: genders.length > 1 ? genders : [], ages: ages.length > 1 ? ages : [] };
}

// `firstId` leads the list: the voice that was in use when the list opened, so it is seen without
// scrolling. It is not the live choice, so choosing another voice moves no row.
export function shownVoices(voices, { gender = '', age = '' } = {}, chosenId = '', firstId = '') {
  const shown = voices.filter(
    (voice) =>
      voice.id === chosenId ||
      ((!gender || voice.gender === gender) && (!age || voice.age === age)),
  );
  const first = shown.find((voice) => voice.id === firstId);
  return first ? [first, ...shown.filter((voice) => voice !== first)] : shown;
}

// A designed voice is a sample only; an older server that does not say can speak them all.
export const voiceSpeaks = (voices, id) =>
  !!id && voices.find((voice) => voice.id === id)?.speaks !== false;

/**
 * The voices to offer: the story's own characters first, then the catalog, each id once. Only
 * voices that can speak a line are offered (a designed voice is a sample only), and a catalog
 * voice shows its name in the page's language.
 */
export function voiceOverChoices(cast = [], catalog = [], language = 'en') {
  const speaking = catalog.filter((voice) => voice.speaks !== false);
  const known = new Set(speaking.map((voice) => voice.id));
  const seen = new Set();
  const people = cast
    .filter((c) => c.voiceId && known.has(c.voiceId) && !seen.has(c.voiceId) && seen.add(c.voiceId))
    .map((c) => ({ id: c.voiceId, label: c.name }));
  const voices = speaking
    .filter((voice) => !seen.has(voice.id))
    .map((voice) => ({ id: voice.id, label: voice.name?.[language] || voice.id }));
  return { people, voices };
}
