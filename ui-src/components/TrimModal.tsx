import {useEffect, useRef, useState} from 'react';

import {api} from '../lib/api';
import {useExtraAudio} from '../lib/audioTracks';
import {useEscape} from '../lib/escape';
import {formatDuration} from '../lib/format';
import {
  clipNeedsProxy,
  playQuietly,
  playbackUrl,
  timecode,
  useVideoFailure,
  videoFailureMessage,
} from '../lib/playback';
import {clipTitle, type Clip, type Highlight} from '../lib/types';
import {IconCheck, IconClose} from './Icons';
import {InlineRename} from './InlineRename';
import {t} from '../lib/i18n';

/** The shortest selection a handle can leave behind. */
const MIN_SELECTION = 0.5;

/**
 * Trim a clip down to a selection.
 *
 * Playback goes through the H.264 proxy for codecs this window cannot decode,
 * so the selection can be scrubbed; the cut itself always runs on the original
 * file, so proxying never touches what lands on disk.
 */
export function TrimModal({
  clip,
  highlights,
  busy,
  onBusy,
  onClose,
  onSaved,
  notify,
  onRename,
  onReveal,
  onOpenExternally,
}: {
  clip: Clip | null;
  /** Shown on the timeline when they belong to this clip. */
  highlights: Highlight[];
  /**
   * True while a trim of this clip is running on the daemon. It lives in the
   * parent because this window can be closed and reopened mid-trim, and a
   * local flag would reset and let a second trim start on the same file (#281).
   */
  busy: boolean;
  onBusy: (slug: string, busy: boolean) => void;
  onClose: () => void;
  onSaved: () => Promise<void> | void;
  notify: (title: string, detail?: string, tone?: 'accent' | 'error') => void;
  onRename: (clip: Clip, name: string) => void;
  onReveal: (clip: Clip) => void;
  onOpenExternally: (clip: Clip) => void;
}) {
  const videoRef = useRef<HTMLVideoElement>(null);
  const timelineRef = useRef<HTMLDivElement>(null);
  const [total, setTotal] = useState(0);
  const [selection, setSelection] = useState({start: 0, end: 0});
  const [playhead, setPlayhead] = useState(0);
  const [previewing, setPreviewing] = useState(false);
  const [preparing, setPreparing] = useState(false);
  const [dragging, setDragging] = useState<'start' | 'end' | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [renamingTitle, setRenamingTitle] = useState(false);
  // Held until the dialog closes. Renaming the file straight away swapped the
  // clip under the dialog, which threw the selection away and, for an H.265
  // clip, made the preview transcode all over again (#226).
  const [pendingName, setPendingName] = useState<string | null>(null);
  // Replacing the original asks twice, because it throws away everything
  // outside the selection (#255).
  const [confirmReplace, setConfirmReplace] = useState(false);
  const failed = useVideoFailure(videoRef, clip !== null);

  // Which recorded sources the cut keeps, by stream index. Everything to start
  // with, so saving without touching it gives the same file it always did.
  // Kept apart from the viewer's remembered listening choice on purpose: that
  // one is about what you want to hear, this one is what lands on disk.
  const tracks = clip?.audio_tracks ?? [];
  const multiTrack = tracks.length > 1;
  const [keep, setKeep] = useState<number[]>([]);
  const droppingTracks = multiTrack && keep.length !== tracks.length;
  const firstKept = !multiTrack || keep.includes(0);

  // Stream 0 is the video element's own audio, so leaving it out mutes the
  // element. The user's own mute is held aside meanwhile and handed back when
  // it is kept again, and in the meantime it governs the tracks still playing.
  const heldMuted = useRef(false);
  useEffect(() => {
    const video = videoRef.current;
    if (!video) return;
    if (firstKept) {
      video.muted = heldMuted.current;
      return;
    }
    heldMuted.current = video.muted;
    video.muted = true;
  }, [firstKept]);

  // The preview plays what will be kept, so the choice can be heard before it
  // is made permanent.
  const extra = useExtraAudio(videoRef, clip, {
    active: clip !== null,
    enabled: keep,
    level: () => {
      const video = videoRef.current;
      return {
        volume: video?.volume ?? 1,
        muted: firstKept ? video?.muted ?? false : heldMuted.current,
      };
    },
  });

  // Preview state is read inside a media event handler, so it needs a ref as
  // well: the listener would otherwise close over whatever it was at mount.
  const previewingRef = useRef(false);
  previewingRef.current = previewing;
  const selectionRef = useRef(selection);
  selectionRef.current = selection;
  // The slug on screen now. A trim that ends after this window was closed, or
  // reopened on another clip, must not close or mark that other window.
  const slugRef = useRef<string | null>(null);
  slugRef.current = clip?.slug ?? null;

  const close = () => {
    // While a trim runs, save() applies the name itself when it finishes.
    if (!busy && clip && pendingName && pendingName !== clipTitle(clip)) onRename(clip, pendingName);
    setPendingName(null);
    onClose();
  };

  useEscape(clip !== null, close);

  useEffect(() => {
    const video = videoRef.current;
    if (!video || !clip) return;
    setTotal(0);
    setSelection({start: 0, end: 0});
    setPlayhead(0);
    setPreviewing(false);
    setError(null);
    setPreparing(clipNeedsProxy(clip));
    setPendingName(null);
    setConfirmReplace(false);
    setKeep((clip.audio_tracks ?? []).map(track => track.index));
    video.src = playbackUrl(clip);
    video.load();
    return () => {
      video.pause();
      video.removeAttribute('src');
      video.load();
    };
  }, [clip]);

  if (!clip) return null;

  const stopPreview = () => {
    setPreviewing(false);
    previewingRef.current = false;
    videoRef.current?.pause();
  };

  const togglePreview = () => {
    const video = videoRef.current;
    if (!total || !video) return;
    if (previewing) {
      stopPreview();
      return;
    }
    setPreviewing(true);
    previewingRef.current = true;
    video.currentTime = selection.start;
    playQuietly(video);
  };

  const onTimeUpdate = () => {
    const video = videoRef.current;
    if (!video) return;
    setPlayhead(video.currentTime);
    if (!previewingRef.current || !total) return;
    const {start, end} = selectionRef.current;
    // Loop the selection. The tolerance on the lower bound is deliberate: a
    // scrub lands a little before the in point, and a tight comparison would
    // read every ordinary frame near the start as a scrub and stutter.
    if (video.currentTime >= end - 0.05 || video.currentTime < start - 0.3) {
      video.currentTime = start;
      if (video.paused) playQuietly(video);
    }
  };

  const beginDrag = (handle: 'start' | 'end') => (event: React.PointerEvent) => {
    if (event.button !== 0 || !total) return;
    event.preventDefault();
    setDragging(handle);
    if (previewingRef.current) stopPreview();

    const apply = (clientX: number) => {
      const rect = timelineRef.current?.getBoundingClientRect();
      const video = videoRef.current;
      if (!rect || !video) return;
      const at = (Math.max(0, Math.min(rect.width, clientX - rect.left)) / rect.width) * total;
      setSelection(prev => {
        const next =
          handle === 'start'
            ? {...prev, start: Math.max(0, Math.min(at, prev.end - MIN_SELECTION))}
            : {...prev, end: Math.min(total, Math.max(at, prev.start + MIN_SELECTION))};
        selectionRef.current = next;
        video.currentTime = handle === 'start' ? next.start : next.end;
        return next;
      });
    };

    const move = (e: PointerEvent) => apply(e.clientX);
    const up = () => {
      window.removeEventListener('pointermove', move, true);
      window.removeEventListener('pointerup', up, true);
      window.removeEventListener('pointercancel', up, true);
      setDragging(null);
    };
    apply(event.clientX);
    window.addEventListener('pointermove', move, true);
    window.addEventListener('pointerup', up, true);
    window.addEventListener('pointercancel', up, true);
  };

  const save = async (copy: boolean) => {
    if (busy) return;
    const slug = clip.slug;
    if (previewing) stopPreview();
    onBusy(slug, true);
    setError(null);
    setConfirmReplace(false);
    try {
      // Only sent when something is left out, so an untouched list asks the
      // daemon for exactly what it did before this existed.
      const audio = droppingTracks ? [...keep].sort((a, b) => a - b) : undefined;
      const result = await api.trimClip(slug, selection.start, selection.end, copy, audio);
      const name = pendingName && pendingName !== clipTitle(clip) ? pendingName : null;
      setPendingName(null);
      // A name typed while saving a copy belongs to the copy: the original is
      // the clip being kept as it was.
      if (name) onRename(copy && result.slug ? {...clip, slug: result.slug} : clip, name);
      notify(copy ? t('trim.savedCopy') : t('trim.saved'), name ?? clipTitle(clip), 'accent');
      if (slugRef.current === slug) onClose();
      await onSaved();
    } catch (err) {
      const message = (err as Error).message || t('trim.failed');
      if (slugRef.current === slug) setError(message);
      notify(t('trim.errTrim'), message, 'error');
    } finally {
      onBusy(slug, false);
    }
  };

  const toggleKeep = (index: number) => {
    setConfirmReplace(false);
    setKeep(current =>
      current.includes(index) ? current.filter(i => i !== index) : [...current, index],
    );
  };

  const pct = (seconds: number) => (total ? (seconds / total) * 100 : 0);
  const startPct = pct(selection.start);
  const endPct = pct(selection.end);

  return (
    <div className="scrim" onMouseDown={e => e.target === e.currentTarget && close()}>
      <div
        className="modal trim-modal"
        data-busy={busy || undefined}
        role="dialog"
        aria-modal="true"
        aria-label={t('trim.trimAria', {name: clipTitle(clip)})}>
        <div className="modal-head">
          {/* The name is its own element rather than part of a templated
              sentence, so it can be renamed from here without the field
              swallowing the word "Trim" as well (#170). */}
          <h2 className="trim-head">
            <span className="trim-head-label">{t('trim.heading')}</span>
            {renamingTitle ? (
              <InlineRename
                className="trim-rename"
                label={t('card.nameLabel')}
                initial={pendingName ?? clipTitle(clip)}
                onCancel={() => setRenamingTitle(false)}
                onSubmit={name => {
                  setRenamingTitle(false);
                  setPendingName(name);
                }}
              />
            ) : (
              <span
                className="trim-head-name"
                title={t('viewer.doubleClickRename')}
                onDoubleClick={() => setRenamingTitle(true)}>
                {pendingName ?? clipTitle(clip)}
              </span>
            )}
          </h2>
          <button type="button" className="modal-close" onClick={close} aria-label={t('common.close')}>
            <IconClose size={15} />
          </button>
        </div>

        <div className="modal-body">
          <div className="trim-stage">
            <video
              ref={videoRef}
              className="trim-video"
              controls
              controlsList="nodownload noplaybackrate noremoteplayback"
              disablePictureInPicture
              playsInline
              onLoadedMetadata={e => {
                const seconds = Number.isFinite(e.currentTarget.duration)
                  ? e.currentTarget.duration
                  : 0;
                setTotal(seconds);
                const next = {start: 0, end: seconds};
                setSelection(next);
                selectionRef.current = next;
                setPreparing(false);
              }}
              onTimeUpdate={onTimeUpdate}
              onEnded={() => {
                const video = videoRef.current;
                if (!previewingRef.current || !video) return;
                video.currentTime = selectionRef.current.start;
                playQuietly(video);
              }}
              onCanPlay={() => setPreparing(false)}
              onError={() => setPreparing(false)}
              onVolumeChange={e => {
                const video = e.currentTarget;
                if (firstKept || video.muted) return;
                // Track 1 is being left out, so this element stays silent. A
                // click on its mute button is about the tracks still playing.
                heldMuted.current = !heldMuted.current;
                video.muted = true;
              }}
            />
            {preparing ? (
              <div className="video-overlay">
                <span className="video-spinner" aria-hidden="true" />
                <p>{t('trim.preparingPreview')}</p>
              </div>
            ) : null}
            {failed ? (
              <div className="video-overlay">
                <p>{videoFailureMessage()}</p>
                <div className="video-overlay-actions">
                  <button type="button" className="btn" onClick={() => onOpenExternally(clip)}>
                    {t('trim.openInPlayer')}
                  </button>
                  <button type="button" className="btn btn-quiet" onClick={() => onReveal(clip)}>
                    {t('trim.showInFolder')}
                  </button>
                </div>
              </div>
            ) : null}
          </div>

          <div className="trim-readout">
            <span>
              {t('trim.in')} <b className="mono">{formatDuration(selection.start, true)}</b>
            </span>
            <span>
              {t('trim.duration')}{' '}
              <b className="mono trim-readout-dur">
                {formatDuration(Math.max(0, selection.end - selection.start), true)}
              </b>
            </span>
            <span>
              {t('trim.out')} <b className="mono">{formatDuration(selection.end, true)}</b>
            </span>
          </div>

          <div className="trim-timeline" ref={timelineRef}>
            <div className="trim-track" />
            <div
              className="trim-selection"
              style={{left: `${startPct}%`, width: `${endPct - startPct}%`}}
            />
            {highlights.map(h => (
              <div
                key={h.id}
                className="trim-hl"
                style={{left: `${pct(h.time)}%`, background: h.color || '#f59e0b'}}
                title={h.label}
              />
            ))}
            <div className="trim-playhead" style={{left: `${pct(playhead)}%`}} />
            <button
              type="button"
              className="trim-handle"
              data-dragging={dragging === 'start' || undefined}
              style={{left: `${startPct}%`}}
              aria-label={t('trim.startOfSelection')}
              onPointerDown={beginDrag('start')}
            />
            <button
              type="button"
              className="trim-handle"
              data-dragging={dragging === 'end' || undefined}
              style={{left: `${endPct}%`}}
              aria-label={t('trim.endOfSelection')}
              onPointerDown={beginDrag('end')}
            />
          </div>

          <div className="trim-tc mono">
            <span>start {timecode(selection.start)}</span>
            <span>end {timecode(selection.end)}</span>
          </div>

          {multiTrack ? (
            <div className="trim-audio" role="group" aria-label={t('trim.audioKeep')}>
              <span className="trim-audio-label">{t('trim.audioKeep')}</span>
              <div className="trim-audio-tracks">
                {tracks.map(track => {
                  const kept = keep.includes(track.index);
                  const unavailable = extra.failed.has(track.index);
                  return (
                    <button
                      key={track.index}
                      type="button"
                      className="trim-audio-track"
                      aria-pressed={kept}
                      disabled={busy}
                      title={unavailable ? t('trim.audioUnplayable') : undefined}
                      onClick={() => toggleKeep(track.index)}>
                      <span className="track-check" data-on={kept || undefined}>
                        {kept ? <IconCheck size={12} /> : null}
                      </span>
                      <span className="trim-audio-name">
                        {track.title || t('audioTracks.trackLabel', {n: track.index + 1})}
                      </span>
                    </button>
                  );
                })}
              </div>
              <p className="trim-audio-hint" data-warning={!keep.length || undefined}>
                {keep.length ? t('trim.audioKeepHint') : t('trim.audioNone')}
              </p>
            </div>
          ) : null}
        </div>

        <div className="modal-foot trim-foot">
          <button
            type="button"
            className={previewing ? 'btn btn-sm' : 'btn btn-quiet btn-sm'}
            onClick={togglePreview}
            disabled={!total}>
            {previewing ? t('trim.stop') : t('trim.preview')}
          </button>
          <span
            className="trim-status"
            data-warning={(!error && confirmReplace) || undefined}
            data-busy={busy || undefined}
            aria-live="polite">
            {busy ? (
              <>
                <span className="trim-status-row">
                  <span className="trim-spinner" aria-hidden="true" />
                  {t('trim.working')}
                </span>
                <span className="trim-progress" role="progressbar" aria-label={t('trim.working')} />
              </>
            ) : (
              (error ??
                (confirmReplace
                  ? t(droppingTracks ? 'trim.replaceWarningTracks' : 'trim.replaceWarning')
                  : t('trim.loopHelp')))
            )}
          </span>
          <button type="button" className="btn btn-quiet btn-sm" onClick={close}>
            {t('common.cancel')}
          </button>
          <button
            type="button"
            className={confirmReplace ? 'btn btn-danger-solid btn-sm' : 'btn btn-quiet btn-sm'}
            onClick={() => (confirmReplace ? void save(false) : setConfirmReplace(true))}
            onBlur={() => setConfirmReplace(false)}
            disabled={busy || !total}>
            {busy ? t('trim.saving') : confirmReplace ? t('trim.replaceConfirm') : t('trim.replaceOriginal')}
          </button>
          <button
            type="button"
            className="btn btn-sm"
            onClick={() => void save(true)}
            disabled={busy || !total}>
            {busy ? t('trim.saving') : t('trim.saveCopy')}
          </button>
        </div>
      </div>
    </div>
  );
}
