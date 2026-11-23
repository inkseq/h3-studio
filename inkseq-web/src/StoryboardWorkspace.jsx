import { WorkbenchBulk } from './StoryboardWorkbench.jsx';
import { EnhanceAllButton } from './EnhanceTake.jsx';
import { chosenTake, liveTake, shotState } from './shot-status.js';
import { Button } from './ui/Button.jsx';
import { Segmented } from './ui/Segmented.jsx';
import { sceneBeats } from './script-beats.js';
import { STAGES, chapterFrom, stageFrom, withStage } from './story-stage.js';
import { storyFlow } from './story-flow.js';
import { DEFAULT_CHAPTER_NAMES, sceneHeading } from './story-headings.js';
import { StoryScript, showScriptScene } from './StoryScript.jsx';
import { useQueries } from '@tanstack/react-query';
import { CARD_SIZES, readCardSize, rememberCardSize } from './shot-mention.js';
import { FloatingMessage } from './floating-notice.js';
import './v2/story-view.css';
import './film-editor.css';
import { selectShot, emptySelection } from './storyboard-selection.js';
import { useCardGrid } from './card-grid.js';
import { assetLabel, dragAnnouncements, dragItemName } from './storyboard-a11y.js';
import { useI18n } from './i18n/I18nProvider.jsx';
import React, {
  Activity,
  useEffect,
  useEffectEvent,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { createPortal } from 'react-dom';
import {
  ArrowRight,
  Plus,
  PanelLeftClose,
  PanelLeftOpen,
  Trash2,
  Maximize2,
  Minimize2,
  Scissors,
  ChevronDown,
  ChevronRight,
  ChevronUp,
  ChevronsDownUp,
  ChevronsUpDown,
  CheckCheck,
  Clapperboard,
} from 'lucide-react';
import { RenameDialog, useTrash } from './UniversalTrash.jsx';
import ItemMenu from './ItemMenu.jsx';
import { MenuItem } from './ui/Menu.jsx';
import { usePageActive, useAppLocation } from './AppRouteCache.jsx';
import { navigateApp } from './app-navigation.js';
import { guideField, highlightGuideField } from './guide.js';
import { readAgentLink } from './agent-navigation.js';
import './guide.css';
import { InkyForStory } from './inky/InkyForStory.jsx';
import { store } from './store.js';
import {
  DndContext,
  DragOverlay,
  PointerSensor,
  KeyboardSensor,
  closestCenter,
  pointerWithin,
  useSensor,
  useSensors,
  useDroppable,
} from '@dnd-kit/core';
import {
  SortableContext,
  rectSortingStrategy,
  sortableKeyboardCoordinates,
} from '@dnd-kit/sortable';
import { StoryboardUIProvider, useStoryboardUI } from './storyboard-ui-context.jsx';
import {
  AssetLibrary,
  AssetThumb,
  ProfileEditor,
  ShotCard,
  ShotEditor,
  Screen,
  Timeline,
  Transport,
  usePlayer,
} from './StoryboardComponents.jsx';
import { StoryboardSplitter, useStoryboardPanelSize } from './StoryboardPanels.jsx';
import {
  coverOf,
  fmt,
  planDrop,
  totalDuration,
  variantOf,
  storyboardDockLayout,
  DOCK_MIN,
} from './storyboard-ui-model.js';

const EMPTY_SET = new Set();
// Fields where Escape means "leave this field", not "close the panel".
const TEXT_FIELD =
  'input:not([type="checkbox"]):not([type="radio"]):not([type="button"]):not([type="range"]), textarea, select, [contenteditable="true"]';

// An empty scene is a drop target for shot cards, highlighted while a card is over it.
function EmptySceneDrop({ sceneId, label }) {
  const drop = useDroppable({ id: 'sceneto:' + sceneId });
  return (
    <p ref={drop.setNodeRef} className={'scene-empty muted' + (drop.isOver ? ' drop-hot' : '')}>
      {label}
    </p>
  );
}

function collision(args) {
  const id = String(args.active.id);
  if (id.startsWith('asset:') || id.startsWith('profile:')) {
    const hits = pointerWithin(args).filter(
      (hit) => !(id.startsWith('profile:') && /^(pdrop|vdrop|voicedrop):/.test(String(hit.id))),
    );
    const best = hits.find((hit) => /^(slot|vdrop|voicedrop):/.test(String(hit.id)));
    return best ? [best] : hits;
  }
  // Timeline segments reorder among themselves: drop on the segment under the pointer.
  if (id.startsWith('seg:')) {
    const segs = args.droppableContainers.filter((c) => String(c.id).startsWith('segto:'));
    const hits = pointerWithin({ ...args, droppableContainers: segs });
    return hits.length ? hits : closestCenter({ ...args, droppableContainers: segs });
  }
  return closestCenter({
    ...args,
    droppableContainers: args.droppableContainers.filter((container) =>
      String(container.id).startsWith('shot:'),
    ),
  });
}
function QueueSummary() {
  const { t } = useI18n();
  const { state } = useStoryboardUI(),
    queues = state.queue;
  const rows = ['FL', 'REF']
    .map((mode) => {
      const row = Array.isArray(queues)
        ? queues.find((item) => String(item.mode).toUpperCase() === mode)
        : queues?.[mode];
      const versions = state.shots
        .filter((shot) => shot.mode === mode)
        .flatMap((shot) => shot.versions);
      const waiting = versions.filter((version) =>
        ['queued', 'waiting_capacity', 'claimed', 'submitting', 'submission_unknown'].includes(
          version.status,
        ),
      ).length;
      const running = versions.filter((version) =>
        ['generating', 'running', 'collecting', 'checking', 'cancel_requested'].includes(
          version.status,
        ),
      ).length;
      const observed = row?.waiting ?? row?.waiting_jobs ?? row?.queued;
      return {
        mode,
        row,
        waiting: Math.max(Number.isFinite(observed) ? observed : 0, waiting),
        running,
      };
    })
    .filter((row) => row.waiting > 0 || row.running > 0);
  if (!rows.length) return null;
  // One quiet line under the story title; which pipeline a shot uses is not the user's concern.
  const waiting = rows.reduce((sum, row) => sum + row.waiting, 0),
    running = rows.reduce((sum, row) => sum + row.running, 0),
    seconds = Math.max(
      0,
      ...rows
        .filter((row) => row.waiting > 0)
        .map((row) => (Number.isFinite(row.row?.roughWaitSeconds) ? row.row.roughWaitSeconds : 0)),
    );
  return (
    <span className="sb-queue" aria-label={t('storyboard.copy14')}>
      {waiting > 0 && ' · ' + t('storyboard.copy34', { count: waiting })}
      {running > 0 && t('storyboard.copy32', { count: running })}
      {seconds > 0 && t('storyboard.copy33', { minutes: Math.ceil(seconds / 60) })}
    </span>
  );
}
const FilmEditor = React.lazy(() => import('./FilmEditor.jsx'));
// Remotion loads only when the editor opens, keeping it out of the storyboard bundle.
// Chapter divider on the continuous storyboard: title, totals, fold, edit film and a menu.
function ChapterHeader({ chapter, index, count, shots, folded, onFold, onNewScene, onEdit }) {
  const { t } = useI18n();
  const { state, dispatch } = useStoryboardUI();
  const trash = useTrash();
  const [renaming, setRenaming] = useState(false);
  const locked = state.busy || !!state.workbenchPending;
  const busyShots = shots.some((shot) =>
    shot.versions.some((v) => !['done', 'failed', 'cancelled'].includes(v.status)),
  );
  const canDelete =
    count > 1 &&
    !busyShots &&
    state.workspaceMode === 'cloud' &&
    !!trash?.account &&
    !trash.busy &&
    !trash.pending;
  return (
    <header className="sb-chapter-head">
      <Button
        variant="ghost"
        size="sm"
        className="sb-chapter-fold"
        aria-expanded={!folded}
        aria-label={t(folded ? 'chapter.unfold' : 'chapter.fold')}
        onClick={onFold}
      >
        {folded ? <ChevronRight size={16} /> : <ChevronDown size={16} />}
      </Button>
      <h2>
        <small>{t('chapter.number', { n: index + 1 })}</small>
        {chapter.title}
      </h2>
      <span className="muted sb-chapter-meta">
        {t('chapter.meta', { count: shots.length, duration: fmt(totalDuration(shots)) })}
      </span>
      <div className="spacer" />
      <Button onClick={onEdit}>
        <Scissors size={14} />
        {t('editor.open')}
      </Button>
      <ItemMenu label={t('chapter.menu')} disabled={locked}>
        <MenuItem onSelect={() => setRenaming(true)}>{t('chapter.rename')}</MenuItem>
        {onNewScene && (
          <MenuItem
            onSelect={() => {
              store.setScope(chapter.id);
              onNewScene();
            }}
          >
            {t('chapter.addScene')}
          </MenuItem>
        )}
        <MenuItem
          disabled={index === 0}
          onSelect={() => dispatch({ type: 'moveChapter', id: chapter.id, dir: -1 })}
        >
          {t('chapter.moveUp')}
        </MenuItem>
        <MenuItem
          disabled={index === count - 1}
          onSelect={() => dispatch({ type: 'moveChapter', id: chapter.id, dir: 1 })}
        >
          {t('chapter.moveDown')}
        </MenuItem>
        <MenuItem
          danger
          disabled={!canDelete}
          title={
            count <= 1
              ? t('chapter.lastChapter')
              : busyShots
                ? t('chapter.busy')
                : state.workspaceMode !== 'cloud'
                  ? t('chapter.cloudOnly')
                  : undefined
          }
          onSelect={() =>
            trash.request('trash', [
              { kind: 'entity', project_id: state.project.id, id: chapter.id },
            ])
          }
        >
          {t('chapter.delete')}
        </MenuItem>
      </ItemMenu>
      {renaming && (
        <RenameDialog
          title={chapter.title}
          onClose={() => setRenaming(false)}
          onSave={async (title) => {
            if (title.trim() === chapter.title) return;
            const result = await dispatch({ type: 'renameChapter', id: chapter.id, title });
            if (result === false || result?.ok === false) throw Error('chapter.renameFailed');
          }}
        />
      )}
    </header>
  );
}

function AddChapter({ count }) {
  const { t } = useI18n();
  const { state, dispatch } = useStoryboardUI();
  return (
    <Button
      variant="ghost"
      className="sb-add-chapter"
      disabled={state.busy || !!state.workbenchPending}
      onClick={() =>
        dispatch({
          type: 'addChapter',
          title: t('chapter.newTitle', { n: count + 1 }),
          sceneTitle: t('storyboard.newScene'),
        })
      }
    >
      <Plus size={14} />
      {t('chapter.add')}
    </Button>
  );
}

// A remembered on/off switch for collapsible chrome (per browser; storage may be unavailable).
function usePersistentFlag(key) {
  const [value, setValue] = useState(() => {
    try {
      return globalThis.localStorage?.getItem(key) === '1';
    } catch {
      return false;
    }
  });
  const set = (next) =>
    setValue((old) => {
      const v = typeof next === 'function' ? next(old) : next;
      try {
        globalThis.localStorage?.setItem(key, v ? '1' : '0');
      } catch {
        // Private windows may refuse storage; the choice just won't be remembered.
      }
      return v;
    });
  return [value, set];
}

// Script, world, storyboard, library and edit as steps of one project (h3-studio#995, #1062).
// Switching only changes what shows.
// Inky stays in the top bar on every step of the story (owner, 2026-11-05: always there, silent
// with nothing to say).
function InkyInTopBar({ selectedShot, next, onNext }) {
  const [slot, setSlot] = useState(null),
    place = useRef(null);
  useLayoutEffect(() => {
    setSlot(place.current?.closest('.workspace')?.querySelector('.wbar-inky') || null);
  }, []);
  // The flow's next step sits beside Inky, in the bar's normal flow, so it can never
  // run under the controls on the right (owner, 2026-11-09).
  return (
    <span ref={place} hidden>
      {slot &&
        createPortal(
          <>
            {next && <NextStep next={next} onNext={onNext} />}
            <InkyForStory selectedShot={selectedShot} />
          </>,
          slot,
        )}
    </span>
  );
}

function NextStep({ next, onNext }) {
  const { t } = useI18n();
  const text = t('flow.next.' + next.key, { title: next.title || '' });
  // The steps sit centred in the bar and the controls around them change with the window,
  // so measure: the full sentence when it fits, else "Next", else only the arrow.
  const [fit, setFit] = useState({ mode: 'full', pass: 0 }),
    mode = fit.mode,
    box = useRef(null);
  useEffect(() => {
    // Start from the full sentence again whenever the bar may have changed size.
    const remeasure = () => setFit((old) => ({ mode: 'full', pass: old.pass + 1 }));
    const frame = requestAnimationFrame(remeasure);
    globalThis.addEventListener?.('resize', remeasure);
    return () => {
      cancelAnimationFrame(frame);
      globalThis.removeEventListener?.('resize', remeasure);
    };
  }, []);
  useLayoutEffect(() => {
    const own = box.current?.getBoundingClientRect(),
      steps = document.querySelector('.wbar-stages .sb-stages')?.getBoundingClientRect();
    if (!own || !steps || fit.mode === 'icon') return;
    const sameRow = Math.abs(own.top - steps.top) < steps.height;
    if (sameRow && own.left < steps.right + 8)
      setFit((old) => ({ ...old, mode: old.mode === 'full' ? 'short' : 'icon' }));
  }, [fit, text]);
  return (
    <span ref={box} className={'sb-next-box ' + mode}>
      <Button
        size="sm"
        variant="ghost"
        className="sb-next-step"
        title={text}
        aria-label={t('flow.nextHint') + ': ' + text}
        onClick={() => onNext(next)}
      >
        {mode === 'full' && <span className="sb-next-text">{text}</span>}
        {mode === 'short' && <span>{t('flow.nextShort')}</span>}
        <ArrowRight size={14} aria-hidden="true" />
      </Button>
    </span>
  );
}

// How far a step is: a thin bar under its name, the counts in its tooltip.
function stageOption(t, value, row) {
  if (!row?.total) return { value, label: t('stage.' + value) };
  const share = row.done / row.total;
  return {
    value,
    title: t('flow.progress.' + value, { done: row.done, total: row.total }),
    label: (
      <span className="sb-stage-label">
        {t('stage.' + value)}
        <span
          className={'sb-stage-meter' + (share >= 1 ? ' done' : '')}
          style={{ '--share': share }}
          aria-hidden="true"
        />
      </span>
    ),
  };
}

function StageNav({ stage, stages, onChange, flow }) {
  const { t } = useI18n();
  // Shown in the middle of the top bar, which SeriesApp draws above this page.
  const [slot, setSlot] = useState(null),
    place = useRef(null);
  useLayoutEffect(() => {
    setSlot(place.current?.closest('.workspace')?.querySelector('.wbar-stages') || null);
  }, []);
  const nav = (
    <nav className="sb-stages" aria-label={t('stage.title')}>
      <Segmented
        tabs
        label={t('stage.title')}
        options={stages.map((value) => stageOption(t, value, flow?.stages[value]))}
        value={stage}
        onChange={onChange}
      />
    </nav>
  );
  return (
    <span ref={place} hidden>
      {slot && createPortal(nav, slot)}
    </span>
  );
}

// The Edit step. A story of several chapters cuts one at a time, chosen here; the steps above never
// change between stories. The waiting page has the same header and preview as the real one.
function StoryFilmEditor({ chapterId, chapters, onChapter, opening, onClose }) {
  const { t } = useI18n();
  const { state, dispatch, adapter } = useStoryboardUI();
  // Voice-over needs the server's voices, its quote and its line maker (h3-studio#997).
  const speech =
    adapter?.readVoices && adapter?.quoteSpeech && adapter?.speakLine
      ? { read: adapter.readVoices, quote: adapter.quoteSpeech, speak: adapter.speakLine }
      : null;
  const cast = state.profiles.filter((p) => p.type === 'character' && p.voiceId);
  // Each chapter gets a fresh editor, so the picker is rebuilt too: keep the keyboard on it.
  const refocus = useRef(false),
    pickerNode = useRef(null);
  useEffect(() => {
    if (!refocus.current) return;
    refocus.current = false;
    pickerNode.current?.focus();
  }, [chapterId]);
  const picker =
    chapters.length > 1 ? (
      <select
        className="film-chapter-pick"
        aria-label={t('editor.chapter')}
        value={chapterId}
        ref={pickerNode}
        onChange={(event) => {
          refocus.current = true;
          onChapter(event.target.value);
        }}
      >
        {chapters.map((chapter, index) => {
          const number = t('chapter.number', { n: index + 1 });
          return (
            <option key={chapter.id} value={chapter.id}>
              {DEFAULT_CHAPTER_NAMES.has(chapter.title) ? number : number + ' · ' + chapter.title}
            </option>
          );
        })}
      </select>
    ) : null;
  const waiting = (
    <section className="film-editor" aria-busy="true" aria-label={t('editor.open')}>
      <header className="film-editor-head">
        <div>
          <div className="film-editor-title">
            <h2>{t('editor.open')}</h2>
            {picker}
          </div>
          <small className="muted">{'\u00a0'}</small>
        </div>
      </header>
      <div className="film-editor-stage ui-wait" />
    </section>
  );
  if (opening) return waiting;
  return (
    <React.Suspense fallback={waiting}>
      <FilmEditor
        key={chapterId}
        chapterId={chapterId}
        chapterPicker={picker}
        onClose={onClose}
        onUploadAudio={(files) => dispatch({ type: 'uploadFiles', files })}
        speech={speech}
        cast={cast}
      />
    </React.Suspense>
  );
}

function StoryboardLayoutA({ selected, setSelected, pickAsset, onNewScene, filmControl }) {
  const { t } = useI18n();
  const [stage, setStageValue] = useState(() => stageFrom(globalThis.location?.search)),
    [editChapter, setEditChapter] = useState(() => chapterFrom(globalThis.location?.search));
  const setStage = (value, chapter = editChapter) => {
    setStageValue(value);
    setEditChapter(chapter);
    globalThis.history?.replaceState(
      globalThis.history.state,
      '',
      withStage(globalThis.location.href, value, chapter),
    );
  };
  // A link can change the step too: Inky's "go fix it" opens a shot on the storyboard from any step.
  const { search } = useAppLocation();
  useEffect(() => {
    setStageValue(stageFrom(search));
    setEditChapter(chapterFrom(search));
  }, [search]);
  const [cardSize, setCardSize] = useState(() => readCardSize(globalThis.localStorage));
  const chooseCardSize = (value) => {
    setCardSize(value);
    rememberCardSize(globalThis.localStorage, value);
  };
  const { state, dispatch, adapter } = useStoryboardUI(),
    trash = useTrash();
  // The flow's progress and next step (story-flow.js), shown on the stage tabs.
  const { scenes: flowScenes, profiles: flowProfiles, shots: flowShots } = state;
  // What review said about each chosen take, from the summaries the shot editor already read
  // (never read here), so the next step can say "reshoot" or "cut the film".
  const chosenShots = flowShots.filter((shot) => shot.chosen);
  const summaries = useQueries({
    queries: chosenShots.map((shot) => ({
      queryKey: ['take-review-summaries', state.contextId, shot.id],
      queryFn: () => adapter.readTakeReviewSummaries(shot.id),
      enabled: false,
    })),
  });
  const reviewKey = chosenShots
    .map((shot, index) => {
      const rows = summaries[index]?.data;
      if (!Array.isArray(rows)) return '';
      const take = shot.versions.find((v) => v.id === shot.chosen);
      const row = rows.find((r) => r.artifact_id === (take?.artifactId || shot.chosen));
      return shot.id + '=' + (row?.verdict || '');
    })
    .filter(Boolean)
    .join('|');
  const flow = useMemo(() => {
    const reviews = reviewKey
      ? new Map(
          reviewKey.split('|').map((pair) => {
            const [id, verdict] = pair.split('=');
            return [id, { verdict: verdict || null }];
          }),
        )
      : null;
    return storyFlow({ scenes: flowScenes, profiles: flowProfiles, shots: flowShots }, { reviews });
  }, [flowScenes, flowProfiles, flowShots, reviewKey]);
  const gone = trash?.hidden || EMPTY_SET,
    goneScenes = new Set(
      (state.scenes || [])
        .filter((scene) => gone.has(scene.id) || gone.has(scene.parentId))
        .map((scene) => scene.id),
    ),
    shots = state.shots.filter(
      (shot) =>
        !gone.has(shot.id) && !gone.has(shot.entity?.id) && !goneScenes.has(shot.entity?.parentId),
    );
  const player = usePlayer(shots),
    [selection, setSelection] = useState(emptySelection),
    [expanded, setExpanded] = useState(false),
    [libraryCollapsed, setLibraryCollapsed] = useState(
      () => globalThis.matchMedia?.('(max-width:760px)').matches ?? false,
    );
  const pageActive = usePageActive(),
    column = useRef(null),
    main = useRef(null),
    [room, setRoom] = useState({ height: 0, content: 0 }),
    [theater, setTheater] = useState(false);
  const [folded, setFolded] = useState(() => new Set());
  // The shot cards are one Tab stop; arrow keys move between them (card-grid.js).
  const boardGrid = useCardGrid('[data-shot-card]');
  const { setPlaying } = player;
  useEffect(() => {
    const measure = () => {
      const col = column.current,
        body = main.current;
      if (!col || !body) return;
      const last = body.lastElementChild,
        height = col.clientHeight,
        content = last
          ? last.getBoundingClientRect().bottom -
            body.getBoundingClientRect().top +
            body.scrollTop +
            16
          : 0;
      setRoom((old) =>
        Math.abs(old.height - height) < 2 && Math.abs(old.content - content) < 2
          ? old
          : { height, content },
      );
    };
    measure();
    if (!globalThis.ResizeObserver) return;
    const observer = new ResizeObserver(measure);
    if (column.current) observer.observe(column.current);
    if (main.current) {
      observer.observe(main.current);
      [...main.current.children].forEach((child) => observer.observe(child));
    }
    return () => observer.disconnect();
  });
  useEffect(() => {
    if (!pageActive) setTheater(false);
  }, [pageActive]);
  // The storyboard's sound stops when it goes out of view: full screen, or another step.
  const storyboardOut = theater || stage !== 'storyboard';
  useEffect(() => {
    if (!storyboardOut) return;
    if (stage !== 'storyboard') setPlaying(false);
    column.current?.parentElement
      ?.querySelectorAll('.drawer video,.drawer audio')
      .forEach((media) => media.pause());
  }, [storyboardOut, stage, setPlaying]);
  useEffect(() => {
    if (!theater) return;
    const token = crypto.randomUUID(),
      key = 'inkseqStoryTheater';
    history.pushState({ ...history.state, [key]: token }, '', window.location.href);
    const pop = () => {
      if (history.state?.[key] !== token) setTheater(false);
    };
    window.addEventListener('popstate', pop);
    return () => {
      window.removeEventListener('popstate', pop);
      if (history.state?.[key] === token) history.back();
    };
  }, [theater]);
  useEffect(() => {
    const media = globalThis.matchMedia?.('(max-width:760px)');
    if (!media) return;
    const change = () => setLibraryCollapsed(media.matches);
    media.addEventListener('change', change);
    return () => media.removeEventListener('change', change);
  }, []);
  useEffect(() => {
    setExpanded(false);
  }, [selected]);
  // Escape closes one layer at a time (story tabs audit, 2026-11-09). Fields, menus, pickers,
  // dialogs and a keyboard drag handle the key first; Escape in a field only leaves the field.
  // Then full screen, the wide editor, the shot editor, the picked shots, and on a phone the
  // library drawer. With nothing open it does nothing, so the library never folds away.
  // One listener for the page's life: it reads the latest state through an effect event, so a
  // re-render while a key is being handled (another handler setting state) never drops it.
  const pickedCount = selection.ids.length;
  const onEscape = useEffectEvent((event) => {
    if (event.key !== 'Escape' || event.defaultPrevented || document.querySelector('dialog[open]'))
      return;
    const target = event.target instanceof Element ? event.target : null;
    if (target?.closest('[role="listbox"], [role="menu"], .picker')) return;
    if (target?.matches(TEXT_FIELD)) {
      event.preventDefault();
      const home = target.closest('[data-shot-editor], [data-grid-card]');
      target.blur();
      home?.focus({ preventScroll: true });
      return;
    }
    const done = () => event.preventDefault();
    if (theater) {
      done();
      setTheater(false);
    } else if (expanded) {
      done();
      setExpanded(false);
    } else if (selected) {
      done();
      setSelected(null);
    } else if (pickedCount) {
      done();
      setSelection(emptySelection());
    } else if (!libraryCollapsed && globalThis.matchMedia?.('(max-width:760px)').matches) {
      done();
      setLibraryCollapsed(true);
    }
  });
  useEffect(() => {
    if (!pageActive) return undefined;
    const listen = (event) => onEscape(event);
    window.addEventListener('keydown', listen);
    return () => window.removeEventListener('keydown', listen);
  }, [pageActive]);
  // Opening a shot moves focus into its editor; closing it puts focus back on the shot's card.
  const lastSelected = useRef(null);
  useEffect(() => {
    const was = lastSelected.current;
    lastSelected.current = selected;
    if (!pageActive || selected === was) return undefined;
    const frame = requestAnimationFrame(() => {
      const active = document.activeElement;
      if (selected) {
        const editor = document.querySelector(`[data-shot-editor="${CSS.escape(selected)}"]`);
        if (editor && !editor.contains(active)) editor.focus({ preventScroll: true });
      } else if (was && (!active || active === document.body || active.closest('.drawer'))) {
        document.querySelector(`[data-shot-card="${CSS.escape(was)}"]`)?.focus();
      }
    });
    return () => cancelAnimationFrame(frame);
  }, [selected, pageActive]);
  useEffect(() => {
    setSelection(emptySelection());
  }, [state.contextId]);
  // Keyed on the shot ids, not the array: a re-render with the same shots changes nothing.
  const liveShotIds = state.shots.map((s) => s.id).join('|');
  useEffect(() => {
    const live = new Set(liveShotIds.split('|'));
    setSelection((old) => ({ ...old, ids: old.ids.filter((id) => live.has(id)) }));
  }, [liveShotIds]);
  const library = useStoryboardPanelSize('library', 260, 140, 560),
    dock = useStoryboardPanelSize('dock', DOCK_MIN, DOCK_MIN, 900),
    drawer = useStoryboardPanelSize('drawer', 440, 340, 820),
    dockLayout = storyboardDockLayout({ ...room, manual: dock.custom ? dock.size : null });
  const [headCompact, setHeadCompact] = usePersistentFlag('inkseq.sbHeadCompact'),
    [dockMini, setDockMini] = usePersistentFlag('inkseq.sbDockMini');
  const toggleDock = () =>
    dock.set(
      dockLayout.size > (dockLayout.compact + dockLayout.large) / 2
        ? dockLayout.compact
        : dockLayout.large,
    );
  // One continuous storyboard: every chapter's scenes in reading order (owner, 2026-10-21).
  const chapters = (state.project.chapters || []).filter((chapter) => !gone.has(chapter.id)),
    multi = chapters.length > 1,
    chapterIndex = new Map(chapters.map((chapter, index) => [chapter.id, index]));
  const groups = (state.scenes || [])
    .filter((scene) => chapterIndex.has(scene.parentId) && !gone.has(scene.id))
    .sort(
      (a, b) => chapterIndex.get(a.parentId) - chapterIndex.get(b.parentId) || a.order - b.order,
    )
    .map((scene) => ({
      id: scene.id,
      title: scene.title,
      script: scene.data?.script || '',
      beats: sceneBeats(scene),
      intent: typeof scene.data?.intent === 'string' ? scene.data.intent : '',
      chapterId: scene.parentId,
      shots: shots.filter((shot) => shot.entity?.parentId === scene.id),
    }));
  for (const shot of shots) {
    if (!groups.some((group) => group.id === shot.entity?.parentId)) {
      const id = shot.entity?.parentId || null;
      let group = groups.find((row) => row.id === id);
      if (!group) {
        group = { id, title: state.project.chapter, shots: [] };
        groups.push(group);
      }
      group.shots.push(shot);
    }
  }
  // From the one shared shot status (h3-studio#892): trashed takes never count.
  const count = state.shots.filter((shot) => chosenTake(shot)).length,
    pending = state.shots.filter((shot) => shotState(shot).id === 'empty'),
    // Finished takes nobody has chosen yet (e.g. stories moved from old Quick Create).
    unpicked = state.shots.filter((shot) => !chosenTake(shot) && shot.versions.some(liveTake));
  // First shot of each chapter, so the dock timeline can mark chapter boundaries.
  const chapterStarts = new Set();
  if (multi)
    for (const chapter of chapters) {
      const first = groups.find((g) => g.chapterId === chapter.id && g.shots.length)?.shots[0];
      if (first) chapterStarts.add(first.id);
    }
  // #232 (#6): dragged to its narrowest, the library is the same icon rail as collapsed.
  // World and Library are the same panel as a whole page: its people and places, or its files.
  const libraryPage = stage === 'world' ? 'world' : stage === 'library' ? 'files' : null,
    wholePage = stage !== 'storyboard',
    // The shot panel belongs to the storyboard. Other steps keep the choice, so going back to
    // the storyboard opens the same shot again.
    shotPanel = selected && stage === 'storyboard';
  // The chapter Edit opens on: the one chosen, or else the one this story is on.
  const liveChapter = (id) => (chapters.some((chapter) => chapter.id === id) ? id : null),
    editChapterId =
      liveChapter(editChapter) ||
      liveChapter(state.project.chapterId) ||
      chapters[0]?.id ||
      state.project.chapterId;
  const railed = !wholePage && (libraryCollapsed || library.size <= 150),
    toggleLibrary = () => {
      if (!railed) return setLibraryCollapsed(true);
      setLibraryCollapsed(false);
      if (library.size <= 150) library.set(260);
    };
  const behindScript = (
    <>
      {!railed && !wholePage && (
        <Button
          className="sb-library-scrim"
          aria-label={t('storyboard.detail15')}
          onClick={() => setLibraryCollapsed(true)}
        />
      )}
      <AssetLibrary
        onPick={pickAsset}
        // On its own page no shot is in view, so nothing here may quietly change one.
        selectedShot={libraryPage ? undefined : state.shots.find((shot) => shot.id === selected)}
        collapsed={railed}
        onToggle={libraryPage ? undefined : toggleLibrary}
        page={libraryPage}
      />
      {!railed && !wholePage && (
        <StoryboardSplitter panel={library} label={t('storyboard.copy17')} />
      )}
      <div
        className={'col' + (shotPanel && !expanded ? ' with-drawer' : '')}
        ref={column}
        style={shotPanel && !expanded ? { '--drawer-w': drawer.size + 'px' } : undefined}
      >
        <main
          className="main"
          ref={main}
          onClick={(event) => {
            // A click on empty storyboard space closes the shot panel, like most editors.
            if (
              selected &&
              !event.target.closest(
                'button, a, input, textarea, select, label, [role="button"], [role="menu"], .card, .chapter-head, .sb-chapter-head',
              )
            )
              setSelected(null);
          }}
        >
          <div className={'chapter-head sb-topbar' + (headCompact ? ' compact' : '')}>
            <div className="row tight chapter-summary">
              <Button
                variant="ghost"
                size="sm"
                title={t(libraryCollapsed ? 'storyboard.detail14' : 'storyboard.detail15')}
                onClick={() => setLibraryCollapsed((v) => !v)}
              >
                {libraryCollapsed ? (
                  <>
                    <PanelLeftOpen size={16} />
                    {t('library.title')}
                  </>
                ) : (
                  <PanelLeftClose size={16} />
                )}
              </Button>
              <h1>
                {state.placeholder ? state.project.title || '\u00a0' : chapterHeading(state, multi)}
              </h1>
              <small className="muted">
                {state.placeholder
                  ? ' '
                  : t('storyboard.summary', {
                      shots: state.shots.length,
                      duration: fmt(totalDuration(state.shots)),
                      chosen: count,
                    })}
                <QueueSummary />
              </small>
            </div>
            <div className="row tight chapter-actions" data-icon-only={headCompact || undefined}>
              <Segmented
                className="card-size"
                label={t('shotCard.size')}
                options={CARD_SIZES.map((value) => ({
                  value,
                  label: t('shotCard.size.' + value),
                }))}
                value={cardSize}
                onChange={chooseCardSize}
              />
              {!groups.length && !state.placeholder && (
                <Button
                  disabled={state.busy || !!state.workbenchPending}
                  onClick={() =>
                    dispatch({
                      type: 'add',
                      title: t('storyboard.newShot'),
                      sceneTitle: t('storyboard.newScene'),
                    })
                  }
                >
                  <Plus size={14} />
                  {t('storyboard.addShot')}
                </Button>
              )}
              {onNewScene && (
                <Button onClick={onNewScene} title={t('v2.newScene')}>
                  <Plus size={14} />
                  <span className="label">{t('v2.newScene')}</span>
                </Button>
              )}
              {/* Making the missing shots is the next step, not a warning; it leads until the
                  first video exists, then Export film takes over (owner, 2026-10-28). */}
              {pending.length > 0 && (
                <Button
                  variant={count === 0 ? 'primary' : undefined}
                  disabled={state.busy || !state.copiesMax}
                  title={t('storyboard.pendingHint')}
                  onClick={() =>
                    dispatch({
                      type: 'workbenchGenerate',
                      ids: pending.map((shot) => shot.id),
                      copies: 1,
                    })
                  }
                >
                  <Clapperboard size={14} />
                  <span className="label">
                    {t(
                      pending.length === 1
                        ? 'storyboard.makePending.one'
                        : 'storyboard.makePending',
                      {
                        count: pending.length,
                      },
                    )}
                  </span>
                </Button>
              )}
              {unpicked.length > 0 && (
                <Button
                  disabled={state.busy || !!state.workbenchPending}
                  title={t('storyboard.useLatestHelp')}
                  onClick={() =>
                    dispatch({ type: 'workbenchUseLatest', ids: unpicked.map((shot) => shot.id) })
                  }
                >
                  <CheckCheck size={14} />
                  <span className="label">
                    {t('storyboard.useLatest', { count: unpicked.length })}
                  </span>
                </Button>
              )}
              <EnhanceAllButton shots={state.shots} />
              <span className="sb-film-primary">
                {filmControl && React.cloneElement(filmControl, { primary: count > 0 })}
              </span>
              <Button
                variant="ghost"
                className="sb-head-toggle"
                aria-label={t(headCompact ? 'storyboard.headExpand' : 'storyboard.headCollapse')}
                title={t(headCompact ? 'storyboard.headExpand' : 'storyboard.headCollapse')}
                onClick={() => setHeadCompact((v) => !v)}
              >
                {headCompact ? <ChevronsUpDown size={15} /> : <ChevronsDownUp size={15} />}
              </Button>
            </div>
            {/* #232 (#54): the actions for selected shots are a second row of the sticky title bar. */}
            <WorkbenchBulk
              ids={selection.ids}
              pendingCount={pending.length}
              onClear={() => setSelection(emptySelection())}
              onSelectAll={() =>
                setSelection({ ids: state.shots.map((s) => s.id), anchor: state.shots[0]?.id })
              }
              onSelectPending={() =>
                setSelection({ ids: pending.map((s) => s.id), anchor: pending[0]?.id })
              }
            />
          </div>
          <SortableContext
            items={state.shots.map((shot) => 'shot:' + shot.id)}
            strategy={rectSortingStrategy}
          >
            <div className="sb-scene-groups" data-card-size={cardSize} ref={boardGrid}>
              {state.placeholder ? (
                <div className="story-opening-shots">
                  {[0, 1, 2, 3, 4, 5].map((i) => (
                    <i key={i} className="ui-wait" />
                  ))}
                </div>
              ) : (
                (() => {
                  const renderGroup = (group) => {
                    const processing = group.shots.some((shot) =>
                        shot.versions.some((v) =>
                          [
                            'planned',
                            'queued',
                            'waiting_capacity',
                            'claimed',
                            'submitting',
                            'submission_unknown',
                            'generating',
                            'running',
                            'collecting',
                            'checking',
                            'cancel_requested',
                          ].includes(v.status),
                        ),
                      ),
                      lastScene = groups.filter((row) => row.id).length <= 1,
                      locked = state.busy || !!state.workbenchPending;
                    return (
                      <section className="scene" key={group.id || 'unparented'}>
                        <div className="scene-head">
                          <b>{sceneHeading(group.title, t)}</b>
                          <small>
                            {t(
                              group.shots.length === 1
                                ? 'storyboard.sceneOneShot'
                                : 'storyboard.sceneShots',
                              { count: group.shots.length },
                            )}{' '}
                            · {fmt(totalDuration(group.shots))}
                          </small>
                          <div className="spacer" />
                          <Button
                            variant="ghost"
                            size="sm"
                            disabled={locked || !group.id}
                            onClick={() =>
                              dispatch({
                                type: 'add',
                                sceneId: group.id,
                                title: t('storyboard.newShot'),
                                sceneTitle: t('storyboard.newScene'),
                              })
                            }
                          >
                            <Plus size={14} />
                            {t('storyboard.addShot')}
                          </Button>
                          <Button
                            variant="ghost"
                            size="sm"
                            aria-label={t('storyboard.deleteScene')}
                            title={t(
                              lastScene
                                ? 'storyboard.lastScene'
                                : processing
                                  ? 'storyboard.sceneBusy'
                                  : 'storyboard.deleteScene',
                            )}
                            disabled={
                              locked ||
                              lastScene ||
                              processing ||
                              !group.id ||
                              state.workspaceMode !== 'cloud' ||
                              !trash?.account ||
                              trash.busy ||
                              !!trash.pending
                            }
                            onClick={() =>
                              trash.request('trash', [
                                { kind: 'entity', project_id: state.project.id, id: group.id },
                              ])
                            }
                          >
                            <Trash2 size={14} />
                          </Button>
                        </div>
                        {group.shots.length ? (
                          <div className="wall">
                            {group.shots.map((shot) => (
                              <ShotCard
                                key={shot.id}
                                shot={shot}
                                index={state.shots.indexOf(shot)}
                                selected={selected === shot.id}
                                checked={selection.ids.includes(shot.id)}
                                picking={selection.ids.length > 0}
                                onSelect={(event) =>
                                  setSelection((old) =>
                                    selectShot(
                                      old,
                                      state.shots.map((s) => s.id),
                                      shot.id,
                                      { range: event.shiftKey, toggle: !event.shiftKey },
                                    ),
                                  )
                                }
                                onOpen={(id, event) =>
                                  event?.ctrlKey || event?.metaKey || event?.shiftKey
                                    ? setSelection((old) =>
                                        selectShot(
                                          old,
                                          state.shots.map((s) => s.id),
                                          id,
                                          { range: event.shiftKey, toggle: !event.shiftKey },
                                        ),
                                      )
                                    : setSelected(id)
                                }
                              />
                            ))}
                          </div>
                        ) : (
                          <EmptySceneDrop sceneId={group.id} label={t('storyboard.sceneEmpty')} />
                        )}
                      </section>
                    );
                  };
                  const orphans = groups.filter((group) => !group.chapterId);
                  if (!multi)
                    return (
                      <>
                        {groups.map(renderGroup)}
                        <AddChapter count={chapters.length} />
                      </>
                    );
                  return (
                    <>
                      {chapters.map((chapter, index) => {
                        const own = groups.filter((group) => group.chapterId === chapter.id),
                          shots = own.flatMap((group) => group.shots);
                        return (
                          <div className="sb-chapter" key={chapter.id}>
                            <ChapterHeader
                              chapter={chapter}
                              index={index}
                              count={chapters.length}
                              shots={shots}
                              folded={folded.has(chapter.id)}
                              onFold={() =>
                                setFolded((old) => {
                                  const next = new Set(old);
                                  next.has(chapter.id)
                                    ? next.delete(chapter.id)
                                    : next.add(chapter.id);
                                  return next;
                                })
                              }
                              onNewScene={onNewScene}
                              onEdit={() => setStage('edit', chapter.id)}
                            />
                            {!folded.has(chapter.id) && own.map(renderGroup)}
                          </div>
                        );
                      })}
                      {orphans.map(renderGroup)}
                      <AddChapter count={chapters.length} />
                    </>
                  );
                })()
              )}
            </div>
          </SortableContext>
        </main>
        {theater && (
          <section className="sb-theater" role="dialog" aria-label={t('storyboard.theater')}>
            <div className="sb-theater-stage">
              <Screen player={player} />
            </div>
            <Button size="sm" className="sb-theater-close" onClick={() => setTheater(false)}>
              <Minimize2 size={14} />
              {t('storyboard.exitTheater')}
            </Button>
          </section>
        )}
        {!theater && !dockMini && (
          <StoryboardSplitter
            panel={dock}
            axis="y"
            sign={-1}
            current={dockLayout.size}
            onDouble={toggleDock}
            title={t('storyboard.dockResize')}
            label={t('storyboard.copy20')}
          />
        )}
        <div
          className={
            'dock' +
            (theater ? ' in-theater' : dockMini ? ' mini' : dockLayout.size > 300 ? ' tall' : '')
          }
          style={{ height: theater ? 130 : dockMini ? 64 : dockLayout.size }}
        >
          {!theater && (
            <Button
              className="dock-mini-toggle"
              aria-label={t(dockMini ? 'storyboard.dockExpand' : 'storyboard.dockCollapse')}
              title={t(dockMini ? 'storyboard.dockExpand' : 'storyboard.dockCollapse')}
              onClick={() => setDockMini((v) => !v)}
            >
              {dockMini ? <ChevronUp size={14} /> : <ChevronDown size={14} />}
            </Button>
          )}
          {!theater && !dockMini && (
            <div className="dock-screen">
              <Screen player={player} />
              <Button
                size="sm"
                className="screen-expand"
                aria-label={t('storyboard.theater')}
                title={t('storyboard.theater')}
                onClick={() => setTheater(true)}
              >
                <Maximize2 size={14} />
              </Button>
            </div>
          )}
          <div className="dock-right">
            <div className="dock-transport">
              <Transport player={player} />
              <Button
                variant="ghost"
                size="sm"
                className="dock-theater-toggle"
                aria-label={t(theater ? 'storyboard.exitTheater' : 'storyboard.theater')}
                onClick={() => setTheater((value) => !value)}
              >
                {theater ? <Minimize2 size={14} /> : <Maximize2 size={14} />}
              </Button>
            </div>
            <Timeline
              player={player}
              chapterStarts={chapterStarts}
              selectedId={theater ? player.seg?.shot.id : selected}
              onPick={
                theater
                  ? undefined
                  : (id) => {
                      setSelected(id);
                      // Bring the card into view so a long board shows which shot this is.
                      requestAnimationFrame(() =>
                        document
                          .querySelector('[data-shot-card="' + id + '"]')
                          ?.scrollIntoView({ block: 'nearest', behavior: 'smooth' }),
                      );
                    }
              }
            />
          </div>
        </div>
      </div>
    </>
  );
  return (
    <div
      className={
        'layout A' +
        (state.placeholder ? ' story-placeholder' : '') +
        (railed ? ' library-collapsed' : '') +
        (libraryPage ? ' stage-library' : '') +
        (stage === 'edit' ? ' stage-edit' : '') +
        (stage === 'script' ? ' stage-script' : '') +
        (theater ? ' theater' : '')
      }
      data-testid="storyboard-layout-a"
      style={{
        // Theater (#232 #4): the player and its timeline take the whole window width.
        gridTemplateColumns:
          theater || wholePage
            ? 'minmax(0,1fr)'
            : railed
              ? '52px minmax(0,1fr)'
              : `${library.size}px 8px minmax(0,1fr)`,
        '--libw': (railed ? 52 : library.size) + 'px',
      }}
    >
      <StageNav stage={stage} stages={STAGES} onChange={setStage} flow={flow} />
      <InkyInTopBar
        selectedShot={selected}
        next={flow.next}
        onNext={(next) => {
          setStage(next.stage);
          if (next.stage === 'script' && next.id) showScriptScene(next.id);
          if (next.stage === 'storyboard' && next.id) setSelected(next.id);
        }}
      />
      {stage === 'script' && (
        <StoryScript
          chapters={chapters}
          groups={groups}
          shots={shots}
          onNewScene={onNewScene}
          onOpenShot={(id) => {
            setStage('storyboard');
            setSelected(id);
            requestAnimationFrame(() =>
              document
                .querySelector('[data-shot-card="' + id + '"]')
                ?.scrollIntoView({ block: 'nearest' }),
            );
          }}
        />
      )}
      {stage === 'edit' && (
        <StoryFilmEditor
          chapterId={editChapterId}
          chapters={chapters}
          onChapter={(id) => setStage('edit', id)}
          opening={!!state.placeholder}
          onClose={() => setStage('storyboard')}
        />
      )}
      {/* Saving redraws this page. The script page is for typing, so the storyboard behind it waits
          for idle moments and keeps its place for the way back. */}
      <Activity mode={stage === 'script' ? 'hidden' : 'visible'}>{behindScript}</Activity>
      {shotPanel && (
        <aside
          hidden={theater}
          className={'drawer' + (expanded ? ' wide workbench-expanded' : '')}
          aria-label={t('storyboard.copy22')}
          style={{ width: drawer.size }}
        >
          <StoryboardSplitter
            panel={drawer}
            sign={-1}
            className="edge"
            label={t('storyboard.copy23')}
          />
          <ShotEditor
            shotId={selected}
            wide={expanded}
            onWide={() => setExpanded((v) => !v)}
            onClose={() => (expanded ? setExpanded(false) : setSelected(null))}
          />
        </aside>
      )}
      <ProfileEditor />
    </div>
  );
}
// 小墨's "去修改" link (h3-studio#679): once the shot editor shows, focus and pulse the field,
// then drop it from the address so a refresh does not pulse again.
function useGuideField(pageActive, search, selected) {
  const guide = guideField(search);
  useEffect(() => {
    if (!pageActive || !guide || !selected) return;
    const reducedMotion = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
    let frame = 0,
      tries = 0;
    const attempt = () => {
      if (!highlightGuideField(document, guide, { reducedMotion }) && ++tries < 30) {
        frame = requestAnimationFrame(attempt);
        return;
      }
      const url = new URL(window.location.href);
      url.searchParams.delete('field');
      navigateApp(url.pathname + url.search, { replace: true, restore: false });
    };
    frame = requestAnimationFrame(attempt);
    return () => cancelAnimationFrame(frame);
  }, [pageActive, guide, selected]);
}
// The story chat's "Make video" lands here: open the generate confirmation for the shots
// without video once the story and its limits are loaded, then drop the request from the URL
// so a reload never asks again. Nothing is charged until the user confirms.
// Default chapter and scene names come from whoever made the story (assistant, server or an
// older build), often in the other language. Show the story title for a lone default chapter
// and "Scene N" in the reader's language; names the user typed stay as they are.
const chapterHeading = (state, multi) =>
  multi || DEFAULT_CHAPTER_NAMES.has(state.project.chapter)
    ? state.project.title || state.project.chapter
    : state.project.chapter;
function useGenerateLink(pageActive, search, state, dispatch) {
  const link = readAgentLink(search),
    asked = link?.generate ? link.projectId : null;
  // Remember the request: opening the story rewrites the URL before the story has loaded.
  const [wanted, setWanted] = useState(null),
    [pricing, setPricing] = useState(false);
  useEffect(() => {
    if (asked) setWanted(asked);
  }, [asked]);
  const ready =
    pageActive && wanted && wanted === state.project.id && !state.busy && !!state.copiesMax;
  useEffect(() => {
    if (!ready) return;
    setWanted(null);
    const url = new URL(window.location.href);
    if (url.searchParams.get('panel') === 'generate') {
      url.searchParams.delete('panel');
      navigateApp(url.pathname + url.search, { replace: true, restore: false });
    }
    const ids = state.shots.filter((shot) => !shot.versions.length).map((shot) => shot.id);
    if (!ids.length) return;
    setPricing(true);
    dispatch({ type: 'workbenchGenerate', ids, copies: 1 }).finally(() => setPricing(false));
  }, [ready, state.shots, dispatch]);
  // Loading the story and pricing every shot takes several seconds; say what is happening.
  return !!wanted || pricing;
}
function StoryboardShell({ onNewScene, filmControl }) {
  const { t } = useI18n();
  const { state, dispatch, db, clearError } = useStoryboardUI(),
    [selected, setSelected] = useState(null),
    [dragging, setDragging] = useState(null),
    [toast, setToast] = useState('');
  const pageActive = usePageActive(),
    location = useAppLocation();
  const showSelected = (id) => {
    setSelected(id);
    if (!pageActive) return;
    const url = new URL(window.location.href);
    url.searchParams.set('view', 'workspace');
    if (state.workspaceMode === 'cloud' && state.project.id)
      url.searchParams.set('project', state.project.id);
    else url.searchParams.delete('project');
    if (id) url.searchParams.set('entity', id);
    else url.searchParams.delete('entity');
    navigateApp(url.pathname + url.search, { restore: false });
  };
  const shotIdsKey = state.shots.map((s) => s.id).join('|');
  useEffect(() => {
    if (!pageActive || location.path !== '/') return;
    const params = new URLSearchParams(location.search),
      id = params.get('entity');
    if (id && shotIdsKey.split('|').includes(id)) setSelected(id);
    else if (!id) setSelected(null);
  }, [pageActive, location.path, location.search, state.project.id, shotIdsKey]);
  useGuideField(pageActive, location.search, selected);
  const pricing = useGenerateLink(pageActive, location.search, state, dispatch);
  const container = useRef(),
    sensors = useSensors(
      useSensor(PointerSensor, { activationConstraint: { distance: 6 } }),
      useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }),
    );
  useEffect(() => {
    if (state.lastAdded) setSelected(state.lastAdded);
  }, [state.lastAdded]);
  useEffect(() => {
    if (selected && !state.shots.some((shot) => shot.id === selected)) setSelected(null);
  }, [state.shots, selected]);
  useEffect(() => {
    if (!toast) return;
    const timer = setTimeout(() => setToast(''), 4000);
    return () => clearTimeout(timer);
  }, [toast]);
  const dropOnShot = async (item, shotId, slot = 'smart') => {
    const shot = state.shots.find((s) => s.id === shotId),
      object = item.profile
        ? { profile: db.profile(item.profile) }
        : { asset: db.asset(item.asset) };
    if (!shot || !(object.profile || object.asset)) return;
    const plan = planDrop(shot, object, slot, db);
    if (!plan.patch) {
      setToast(plan.msg);
      return;
    }
    const receipt = await dispatch({ type: 'drop', ...item, shot: shotId, slot });
    if (receipt?.ok !== false) setToast(plan.msg || t('storyboard.copy24'));
  };
  const pick = (item) => {
    if (!selected) {
      if (item.profile) return dispatch({ type: 'openProfile', id: item.profile });
      setToast(t('storyboard.copy25'));
      return;
    }
    return dropOnShot(item, selected);
  };
  const onDragStart = (event) => {
    const id = String(event.active.id);
    setDragging(
      id.startsWith('asset:')
        ? { asset: id.slice(6) }
        : id.startsWith('profile:')
          ? { profile: id.slice(8) }
          : null,
    );
  };
  // A library file dropped on a profile: a voice or ambient sound, or a picture for a look.
  const dropOnProfile = (assetId, target) => {
    const asset = db.asset(assetId),
      [kind, pid, vid] = target.split(':'),
      profile = db.profile(pid);
    if (!asset || !profile) return;
    if (asset.kind === 'audio') {
      if (profile.type === 'character') return dispatch({ type: 'addVoice', pid, asset: asset.id });
      if (profile.type === 'location')
        return dispatch({ type: 'profile', id: pid, patch: { ambient: asset.id } });
      setToast(t('storyboard.copy26'));
      return;
    }
    if (asset.kind !== 'image') {
      setToast(t('storyboard.copy27'));
      return;
    }
    if (kind === 'voicedrop') {
      setToast(t('storyboard.copy28'));
      return;
    }
    const variant = variantOf(profile, vid || profile.def);
    if (!variant) {
      setToast(t('storyboard.copy29'));
      return;
    }
    return dispatch({ type: 'fileImage', asset: assetId, pid, vid: variant.id });
  };
  const onDragEnd = async ({ active, over }) => {
    setDragging(null);
    if (!over) return;
    const a = String(active.id),
      o = String(over.id);
    if (a.startsWith('shot:') && o.startsWith('shot:'))
      return dispatch({ type: 'reorder', from: a.slice(5), to: o.slice(5) });
    // #232 (#11): a card dropped on an empty scene (any chapter) moves into it.
    if (a.startsWith('shot:') && o.startsWith('sceneto:'))
      return dispatch({ type: 'moveToScene', from: a.slice(5), scene: o.slice(8) });
    if (a.startsWith('seg:') && o.startsWith('segto:'))
      return a.slice(4) === o.slice(6)
        ? undefined
        : dispatch({ type: 'reorder', from: a.slice(4), to: o.slice(6) });
    const item = a.startsWith('asset:')
      ? { asset: a.slice(6) }
      : a.startsWith('profile:')
        ? { profile: a.slice(8) }
        : null;
    if (!item) return;
    if (o.startsWith('shot:')) return dropOnShot(item, o.slice(5));
    if (o.startsWith('slot:')) {
      const [, slot, shot] = o.split(':');
      return dropOnShot(item, shot, slot === 'cast' ? 'smart' : slot);
    }
    if (item.asset && /^(pdrop|vdrop|voicedrop):/.test(o)) return dropOnProfile(item.asset, o);
  };
  const dragged =
      dragging && (dragging.asset ? db.asset(dragging.asset) : db.profile(dragging.profile)),
    thumb = dragging?.profile ? coverOf(db, dragged, dragged?.def) : dragged;
  // What a screen reader hears while dragging, in the reader's language, naming shots by number
  // and title and files by what they are, never by internal id (audit 2026-11-09).
  const {
    shots: dragShots,
    assets: dragAssets,
    profiles: dragProfiles,
    scenes: dragScenes,
  } = state;
  const accessibility = useMemo(
    () => ({
      announcements: dragAnnouncements(t, (id) =>
        dragItemName(
          id,
          {
            shots: dragShots,
            assets: dragAssets,
            profiles: dragProfiles,
            scenes: dragScenes,
            sceneName: (scene) => sceneHeading(scene.title, t),
          },
          t,
        ),
      ),
      screenReaderInstructions: { draggable: t('dnd.instructions') },
    }),
    [t, dragShots, dragAssets, dragProfiles, dragScenes],
  );
  return (
    <DndContext
      accessibility={accessibility}
      sensors={sensors}
      collisionDetection={collision}
      onDragStart={onDragStart}
      onDragEnd={onDragEnd}
      onDragCancel={() => setDragging(null)}
    >
      <section
        ref={container}
        className="sb-workspace density-compact"
        aria-label={t('storyboard.copy30')}
      >
        <FloatingMessage
          tone="error"
          // The pending warning below already says this, with its recover action.
          text={
            state.error &&
            !(
              state.workbenchPending &&
              [t('workbench.pending'), 'workbench.pending'].includes(state.error)
            )
              ? state.error
              : null
          }
          onDismiss={clearError}
        />
        <FloatingMessage tone="info" text={pricing ? t('storyboard.pricing') : null} />
        <FloatingMessage
          tone="warn"
          text={state.workbenchPending ? t('workbench.pending') : null}
          action={{
            label: t('workbench.recover'),
            disabled: state.busy,
            onClick: () => dispatch({ type: 'workbenchRecover' }),
          }}
        />
        <StoryboardLayoutA
          filmControl={filmControl}
          onNewScene={onNewScene}
          selected={selected}
          setSelected={showSelected}
          pickAsset={pick}
        />
        <DragOverlay dropAnimation={null}>
          {dragged ? (
            <div className="sb-portal achip drag-ghost">
              <AssetThumb asset={thumb} />
              <b>{dragging.asset ? assetLabel(dragged, t) : dragged.name}</b>
            </div>
          ) : null}
        </DragOverlay>
        {toast && (
          <div className="sb-toast" role="status" aria-live="polite">
            {toast}
          </div>
        )}
      </section>
    </DndContext>
  );
}
export function StoryboardWorkspace({ adapter, onLegacyGuide, onCanvas, onNewScene, filmControl }) {
  return (
    <StoryboardUIProvider adapter={adapter}>
      <StoryboardShell
        onNewScene={onNewScene}
        onLegacyGuide={onLegacyGuide}
        onCanvas={onCanvas}
        filmControl={filmControl}
      />
    </StoryboardUIProvider>
  );
}
export default StoryboardWorkspace;
