import React, { useRef, useState } from 'react';
import { Button } from './ui/Button.jsx';
import { Menu, MenuCheckboxItem, MenuItem, MenuSeparator } from './ui/Menu.jsx';
import { Mic, Music, Plus, Trash2, Upload, Volume2, VolumeX } from 'lucide-react';
import { useI18n } from './i18n/I18nProvider.jsx';
import { peaksPath, usePeaks } from './audio-peaks.js';

// Seconds ↔ pixels along the clip track, measured from the rendered clip cards so the sound
// lane lines up with clips of any width (cards have a minimum width).
export function timeScale(segments, fallbackPx) {
  const x = (time) => {
    if (!segments.length) return time * fallbackPx;
    for (const seg of segments)
      if (time <= seg.end || seg === segments.at(-1)) {
        const span = seg.end - seg.start || 1;
        if (time >= seg.start && time <= seg.end)
          return seg.left + ((time - seg.start) / span) * seg.width;
        if (time < seg.start) return seg.left;
      }
    const last = segments.at(-1);
    return last.left + last.width + (time - last.end) * fallbackPx;
  };
  return x;
}

// Keyboard steps for a focused sound block (story audit 2026-11-09).
const STEP = 0.1,
  BIG_STEP = 1;
const secs = (value) => (Math.round(value * 10) / 10).toFixed(1);

// The part of the file this block plays, drawn behind its name (#232, items 19–20).
function Waveform({ url, from, to }) {
  const peaks = usePeaks(url),
    path = peaks && peaksPath(peaks.peaks, peaks.duration, from, to);
  if (!path) return null;
  return (
    <svg className="film-audio-wave" viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden>
      <path d={path} vectorEffect="non-scaling-stroke" />
    </svg>
  );
}

function Block({ block, url, x, selected, onSelect, onMove, onTrim, onRemove, pxPerSecond }) {
  const { t } = useI18n();
  const drag = useRef(null),
    [dx, setDx] = useState({ kind: null, value: 0 });
  const { placement, track } = block;
  if (!placement) return null;
  const left = x(placement.start),
    width = Math.max(18, x(placement.end) - left),
    fixed = block.generated;
  const start = (kind) => (event) => {
    if (fixed && kind !== 'select') return;
    event.stopPropagation();
    event.currentTarget.setPointerCapture(event.pointerId);
    drag.current = { kind, x: event.clientX, moved: false };
    onSelect(track.id);
  };
  const move = (event) => {
    if (!drag.current) return;
    const value = event.clientX - drag.current.x;
    if (Math.abs(value) > 3) drag.current.moved = true;
    setDx({ kind: drag.current.kind, value });
  };
  const end = (event) => {
    const current = drag.current;
    drag.current = null;
    setDx({ kind: null, value: 0 });
    if (!current?.moved) return;
    const seconds = (event.clientX - current.x) / pxPerSecond;
    if (current.kind === 'move') onMove(track.id, placement.start + seconds);
    else onTrim(track.id, current.kind, seconds);
  };
  const live =
    dx.kind === 'move'
      ? { left: left + dx.value, width }
      : dx.kind === 'start'
        ? { left: left + dx.value, width: Math.max(18, width - dx.value) }
        : dx.kind === 'end'
          ? { left, width: Math.max(18, width + dx.value) }
          : { left, width };
  // ←/→ move by 0.1 s (Shift: 1 s); [ and ] shorten the start or end (Alt: lengthen);
  // Delete removes. Brackets are read by key position, so Alt and other layouts still work.
  const onKeyDown = (event) => {
    const step = event.shiftKey ? BIG_STEP : STEP;
    if (event.key === 'Enter') onSelect(track.id);
    else if ((event.key === 'ArrowLeft' || event.key === 'ArrowRight') && !event.altKey)
      onMove(track.id, placement.start + (event.key === 'ArrowLeft' ? -step : step));
    else if (event.code === 'BracketLeft') onTrim(track.id, 'start', event.altKey ? -step : step);
    else if (event.code === 'BracketRight') onTrim(track.id, 'end', event.altKey ? step : -step);
    else if (event.key === 'Delete' || event.key === 'Backspace') {
      onRemove(track.id);
      onSelect(null);
    } else return;
    event.preventDefault();
    event.stopPropagation();
  };
  return (
    <div
      className={
        'film-audio' +
        (fixed ? ' generated' : '') +
        (track.muted ? ' muted' : '') +
        (selected ? ' selected' : '')
      }
      style={live}
      role="button"
      tabIndex={0}
      data-timeline-item="sound"
      aria-label={t('editor.audioBlock', {
        name: block.title,
        start: secs(placement.start),
        end: secs(placement.end),
      })}
      aria-pressed={selected}
      title={fixed ? t('editor.followsClip') : t('editor.audioDragHint')}
      onFocus={() => !selected && onSelect(track.id)}
      onKeyDown={onKeyDown}
      onPointerDown={fixed ? () => onSelect(track.id) : start('move')}
      onPointerMove={move}
      onPointerUp={end}
      onPointerCancel={() => {
        drag.current = null;
        setDx({ kind: null, value: 0 });
      }}
    >
      <Waveform url={url} from={Number(track.start)} to={Number(track.end)} />
      {!fixed && (
        <span
          className="film-audio-trim start"
          onPointerDown={start('start')}
          onPointerMove={move}
          onPointerUp={end}
        />
      )}
      <span className="film-audio-label">
        {track.muted ? <VolumeX size={12} /> : fixed ? <Volume2 size={12} /> : <Music size={12} />}
        {block.title}
      </span>
      {!fixed && (
        <span
          className="film-audio-trim end"
          onPointerDown={start('end')}
          onPointerMove={move}
          onPointerUp={end}
        />
      )}
    </div>
  );
}

const FADES = [0, 0.5, 1, 2, 3, 5];

/** The sound lane under the clips, plus add/upload and the selected track's controls. */
export default function FilmAudioLane({
  part,
  blocks,
  x,
  width,
  pxPerSecond,
  audioAssets = [],
  busy,
  selected,
  onSelect,
  onAdd,
  onUpload,
  onMove,
  onTrim,
  onSet,
  onRemove,
  fadeMax = 0,
  onFade,
  sources = {},
  onDropFiles,
  onVoiceOver,
}) {
  const { t } = useI18n();
  const [wholeFilm, setWholeFilm] = useState(false),
    [dropping, setDropping] = useState(false),
    file = useRef(null);
  const current = blocks.find((b) => b.track.id === selected);
  if (part === 'lane') {
    // Stack overlapping blocks onto rows so none hides another.
    const rows = [];
    const placed = blocks
      .filter((b) => b.placement)
      .sort((a, b) => a.placement.start - b.placement.start)
      .map((b) => {
        let row = rows.findIndex((end) => end <= b.placement.start + 1e-6);
        if (row < 0) row = rows.push(0) - 1;
        rows[row] = b.placement.end;
        return { ...b, row };
      });
    // Sound files dropped from the computer land where they are dropped (#232, items 19–20).
    const files = (event) =>
      Array.from(event.dataTransfer?.files || []).filter((f) => f.type.startsWith('audio/'));
    const carriesFiles = (event) => event.dataTransfer?.types?.includes('Files');
    return (
      <div
        className={'film-audio-lane' + (dropping ? ' dropping' : '')}
        style={{ width, height: Math.max(1, rows.length) * 30 + 8 }}
        onPointerDown={(event) => event.target === event.currentTarget && onSelect(null)}
        onDragOver={(event) => {
          if (!onDropFiles || busy || !carriesFiles(event)) return;
          event.preventDefault();
          event.dataTransfer.dropEffect = 'copy';
          setDropping(true);
        }}
        onDragLeave={() => setDropping(false)}
        onDrop={(event) => {
          setDropping(false);
          if (!onDropFiles || busy || !carriesFiles(event)) return;
          event.preventDefault();
          const dropped = files(event);
          if (!dropped.length) return;
          const left = event.currentTarget.getBoundingClientRect().left;
          onDropFiles(dropped, Math.max(0, (event.clientX - left) / pxPerSecond));
        }}
      >
        {!placed.length && <span className="film-audio-empty muted">{t('editor.noAudio')}</span>}
        {placed.map((block) => (
          <div key={block.track.id} className="film-audio-row" style={{ top: 4 + block.row * 30 }}>
            <Block
              block={block}
              url={block.asset ? sources[block.asset.id] : null}
              x={x}
              pxPerSecond={pxPerSecond}
              selected={selected === block.track.id}
              onSelect={onSelect}
              onMove={onMove}
              onTrim={onTrim}
              onRemove={onRemove}
            />
          </div>
        ))}
      </div>
    );
  }
  return (
    <div className="film-audio-bar">
      <div className="film-audio-add">
        <Menu
          trigger={
            <Button size="sm" disabled={busy}>
              <Plus size={13} />
              {t('editor.addAudio')}
            </Button>
          }
          align="start"
        >
          <MenuCheckboxItem checked={wholeFilm} onCheckedChange={setWholeFilm}>
            {t('editor.wholeFilm')}
          </MenuCheckboxItem>
          <MenuSeparator />
          <MenuItem icon={Upload} onSelect={() => file.current?.click()}>
            {t('editor.uploadAudio')}
          </MenuItem>
          {onVoiceOver && (
            <MenuItem icon={Mic} onSelect={onVoiceOver}>
              {t('editor.voiceOver')}
            </MenuItem>
          )}
          {audioAssets.map((asset) => (
            <MenuItem key={asset.id} icon={Music} onSelect={() => onAdd(asset, { wholeFilm })}>
              {asset.title}
            </MenuItem>
          ))}
        </Menu>
        <input
          ref={file}
          type="file"
          accept="audio/*"
          hidden
          onChange={(event) => {
            const files = Array.from(event.target.files || []);
            event.target.value = '';
            if (files.length) onUpload(files, { wholeFilm });
          }}
        />
      </div>
      {/* The row is always there, so picking a sound never pushes the captions down. */}
      {current ? (
        <div className="film-audio-controls">
          <b title={current.title}>{current.title}</b>
          {current.generated && <small className="muted">{t('editor.followsClip')}</small>}
          {current.detached && <small className="muted">{t('editor.detachedTrack')}</small>}
          <label>
            {t('editor.volume')}
            <input
              type="range"
              min="0"
              max="100"
              step="1"
              value={Math.round((current.track.gain ?? 0.7) * 100)}
              onChange={(e) => onSet(current.track.id, { gain: Number(e.target.value) / 100 })}
            />
            <span className="muted">{Math.round((current.track.gain ?? 0.7) * 100)}%</span>
          </label>
          {fadeMax > 0 &&
            ['in', 'out'].map((side) => (
              <label key={side}>
                {t(side === 'in' ? 'editor.fadeIn' : 'editor.fadeOut')}
                <select
                  value={current.track[side === 'in' ? 'fade_in_s' : 'fade_out_s'] || 0}
                  disabled={busy}
                  onChange={(e) => onFade(current.track.id, side, Number(e.target.value))}
                >
                  {FADES.filter((value) => value <= fadeMax).map((value) => (
                    <option key={value} value={value}>
                      {value ? t('editor.seconds', { value }) : t('editor.crossfadeOff')}
                    </option>
                  ))}
                </select>
              </label>
            ))}
          <Button
            size="sm"
            onClick={() => onSet(current.track.id, { muted: !current.track.muted })}
          >
            {current.track.muted ? <Volume2 size={13} /> : <VolumeX size={13} />}
            {t(current.track.muted ? 'editor.unmute' : 'editor.mute')}
          </Button>
          <Button
            variant="ghost"
            size="sm"
            onClick={() => {
              onRemove(current.track.id);
              onSelect(null);
            }}
          >
            <Trash2 size={13} />
            {t('editor.removeAudio')}
          </Button>
        </div>
      ) : (
        <small className="film-audio-controls muted">
          {blocks.some((b) => b.placement) ? t('editor.audioPick') : t('editor.audioHint')}
        </small>
      )}
    </div>
  );
}
