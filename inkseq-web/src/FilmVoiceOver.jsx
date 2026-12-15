// Voice-over in Edit (h3-studio#997, step 3): a script and a voice become one sound file on the
// story, placed on the sound lane at the playhead. It uses the same line maker as a character's
// "Say a line" (2 credits per started 100 characters), so a retry after an unknown outcome
// reuses the request id and never speaks or charges twice. People see voice names only.
import React, { useEffect, useRef, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Button } from './ui/Button.jsx';
import { Dialog, DialogActions } from './ui/Dialog.jsx';
import { Segmented } from './ui/Segmented.jsx';
import { CreditUsageBar, creditShortfall, useCredits } from './CreditsUI.jsx';
import { useCloud } from './use-cloud.js';
import { useI18n } from './i18n/I18nProvider.jsx';
import { voiceOverChoices } from './voice-catalog.js';

const DIRECTIONS = ['calm', 'angry', 'sad', 'happy'],
  MAX_SCRIPT = 500,
  QUOTE_DELAY_MS = 400;
const newRequest = () => 'vo-' + crypto.randomUUID().replaceAll('-', '').slice(0, 24);

export default function FilmVoiceOver({ speech, cast, onMade, onClose }) {
  const { t, locale } = useI18n();
  const c = useCloud();
  const balance = useCredits(c.account)?.available;
  const language = locale === 'en' ? 'en' : 'zh';
  const { data } = useQuery({
    queryKey: ['voices'],
    queryFn: () => speech.read(),
    staleTime: 600000,
    retry: false,
  });
  const { people, voices } = voiceOverChoices(cast, data?.voices || [], language);
  const [voiceId, setVoiceId] = useState(''),
    [text, setText] = useState(''),
    [direction, setDirection] = useState('calm'),
    [credits, setCredits] = useState(null),
    [busy, setBusy] = useState(false),
    [failed, setFailed] = useState('');
  const request = useRef(null);
  const chosen = voiceId || people[0]?.id || voices[0]?.id || '';
  const script = text.trim();
  // The bar shows what this script will use; the server's quote is the rule, not a guess here.
  useEffect(() => {
    setCredits(null);
    if (!script || !chosen) return undefined;
    let live = true;
    const timer = setTimeout(() => {
      speech
        .quote({ request_id: 'quote-0000', text: script, voice_id: chosen, direction, language })
        .then((value) => live && setCredits(value?.charging ? value.credits : 0))
        .catch(() => live && setCredits(null));
    }, QUOTE_DELAY_MS);
    return () => {
      live = false;
      clearTimeout(timer);
    };
  }, [speech, script, chosen, direction, language]);
  // A new script or voice is a new line; the same one after a failure retries the same request.
  // The message was about the old line, so it goes too.
  useEffect(() => {
    request.current = null;
    setFailed('');
  }, [script, chosen, direction]);
  const make = async () => {
    setBusy(true);
    setFailed('');
    request.current ||= newRequest();
    try {
      const clip = await speech.speak({
        request_id: request.current,
        text: script,
        voice_id: chosen,
        direction,
        language,
      });
      request.current = null;
      await onMade(clip.entity_id);
      onClose();
    } catch (error) {
      if (error?.detail?.detail?.nothing_charged === true) request.current = null;
      setFailed(error?.message?.startsWith('editor.') ? error.message : 'editor.voiceOverFailed');
      setBusy(false);
    }
  };
  const short = creditShortfall(credits, balance);
  const off = data && (!data.enabled || !(data.voices || []).length);
  return (
    <Dialog title={t('editor.voiceOverTitle')} onClose={onClose} busy={busy}>
      <p className="sb-confirm-note">{t('editor.voiceOverIntro')}</p>
      {off ? (
        <p role="alert">{t('editor.voiceOverOff')}</p>
      ) : (
        <>
          <label className="field">
            <span>{t('editor.voiceOverVoice')}</span>
            <select
              value={chosen}
              disabled={busy || !data}
              onChange={(event) => setVoiceId(event.target.value)}
            >
              {people.length > 0 && (
                <optgroup label={t('editor.voiceOverCast')}>
                  {people.map((voice) => (
                    <option key={voice.id} value={voice.id}>
                      {voice.label}
                    </option>
                  ))}
                </optgroup>
              )}
              <optgroup label={t('editor.voiceOverVoices')}>
                {voices.map((voice) => (
                  <option key={voice.id} value={voice.id}>
                    {voice.label}
                  </option>
                ))}
              </optgroup>
            </select>
          </label>
          <label className="field">
            <span>{t('editor.voiceOverScript')}</span>
            <textarea
              rows={4}
              maxLength={MAX_SCRIPT}
              value={text}
              disabled={busy}
              placeholder={t('editor.voiceOverPlaceholder')}
              onChange={(event) => setText(event.target.value)}
            />
            <small className="muted">
              {t('editor.voiceOverLength', { count: text.length, max: MAX_SCRIPT })}
            </small>
          </label>
          <Segmented
            label={t('voice.direction')}
            options={DIRECTIONS.map((value) => ({ value, label: t('voice.direction.' + value) }))}
            value={direction}
            onChange={setDirection}
          />
          <CreditUsageBar credits={credits} balance={balance} />
        </>
      )}
      {/* Always present, so a message never moves the buttons; empty, it draws nothing
          (ui/dialog.css). */}
      <p className="sb-confirm-note" role="alert">
        {failed ? t(failed) : null}
      </p>
      <DialogActions>
        <Button onClick={onClose} disabled={busy}>
          {t('editor.voiceOverCancel')}
        </Button>
        <Button
          variant="primary"
          disabled={busy || off || !script || !chosen || short}
          onClick={() => void make()}
        >
          {t(busy ? 'voice.speaking' : 'editor.voiceOverMake')}
        </Button>
      </DialogActions>
    </Dialog>
  );
}
