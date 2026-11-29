import {useCallback, useEffect, useRef, useState, type RefObject} from 'react';

import type {ClipAudioTrack, Clip} from './types';

/**
 * Every recorded audio source of a clip, not only the one the engine picks.
 *
 * A clip recorded with `recording.audio_tracks` holds one audio stream per
 * source, but a <video> element only ever plays the file's default track:
 * HTMLMediaElement.audioTracks is unimplemented in the Chromium and WebKit
 * builds Vice runs in, so every other source is simply inaudible no matter
 * what the file contains. The editor already works around this by giving each
 * detached stream its own element pointed at the daemon's per-stream endpoint;
 * this is the same trick, for watching rather than editing.
 *
 * Stream 0 keeps coming out of the <video> itself. It needs no transcode, it
 * cannot drift from the picture, and it is the only stream most clips have, so
 * only streams 1 and up get an element here.
 */

/** Resync an extra stream once it is this far from the picture, in seconds. */
const PLAY_DRIFT = 0.25;
/** Tighter while paused: a scrub should leave the audio where the frame is. */
const IDLE_DRIFT = 0.06;

/**
 * Streams the user has switched off, by index, shared across clips.
 *
 * Per index rather than per clip because the reason to turn one off is the
 * recording setup ("track 2 is my microphone", "track 1 already mixes
 * everything"), which is the same for every clip recorded that way. Kept in
 * localStorage next to the volume, for the same reason: it is a property of
 * the window you are watching in, not a recording setting.
 */
const OFF_KEY = 'vice-audio-tracks-off';

function storedOff(): number[] {
  try {
    const raw: unknown = JSON.parse(localStorage.getItem(OFF_KEY) ?? '[]');
    if (!Array.isArray(raw)) return [];
    return raw.filter((n): n is number => Number.isInteger(n) && n >= 0);
  } catch {
    // Absent, unparseable, or a window that refuses storage. Everything on is
    // the right answer for all three.
    return [];
  }
}

function rememberOff(indices: number[]): void {
  try {
    localStorage.setItem(OFF_KEY, JSON.stringify(indices));
  } catch {
    // The choice still applies to this session, it just does not survive a
    // restart. Same trade as the volume level.
  }
}

/**
 * Where one recorded stream of a clip can be fetched as playable audio.
 *
 * `video_url` already carries a content revision, so passing its query along
 * makes the audio follow a trim instead of serving the stream from before it.
 * A slug is a filename, so it is encoded here like every other path segment
 * carrying one (#138).
 */
export function audioTrackUrl(slug: string, videoUrl: string, index: number): string {
  const revision = new URL(videoUrl, window.location.href).search;
  return `/api/clips/${encodeURIComponent(slug)}/audio/${index}${revision}`;
}


/** What playback of the extra streams is doing, for whoever shows it. */
export interface ExtraAudio {
  /** Streams whose preview the daemon could not prepare. */
  failed: ReadonlySet<number>;
  /** True while an enabled extra stream is still being fetched or built. */
  waiting: boolean;
}

/** How loud the extra streams play, read on every frame of playback. */
export type AudioLevel = () => {volume: number; muted: boolean};

/**
 * Keep the listed extra streams of `clip` playing in step with `videoRef`.
 *
 * `enabled` is the caller's: the viewer derives it from a remembered
 * preference, the trim window from what the cut will keep. Indices of 0 are
 * ignored, because stream 0 is the video element's own and only the caller
 * can decide what silencing it means there.
 *
 * The picture is never held back for audio. The daemon builds each stream's
 * preview on first request, so blocking on it would mean a spinner over the
 * first watch of every multi-source clip; instead a stream joins, seeked to
 * wherever playback has reached, as soon as it is ready. Previews are cached
 * on disk, so this only ever shows up once per clip.
 */
export function useExtraAudio(
  videoRef: RefObject<HTMLVideoElement | null>,
  clip: Clip | null,
  {active, enabled, level}: {active: boolean; enabled: readonly number[]; level: AudioLevel},
): ExtraAudio {
  const [failed, setFailed] = useState<ReadonlySet<number>>(() => new Set<number>());
  const [waiting, setWaiting] = useState(false);
  const pool = useRef(new Map<number, HTMLAudioElement>());
  // Latest level, so the frame loop below never has to restart to see it.
  const levelRef = useRef(level);
  levelRef.current = level;

  const slug = clip?.slug ?? '';
  const videoUrl = clip?.video_url ?? '';
  // A string rather than the array, so the effect below runs on a real change
  // of membership instead of on every render.
  const wantedKey = [...new Set(enabled)]
    .filter(index => index > 0)
    .sort((a, b) => a - b)
    .join(',');

  // A stream that failed for one clip says nothing about the next one.
  useEffect(() => setFailed(new Set<number>()), [slug, videoUrl]);

  useEffect(() => {
    const elements = pool.current;
    const wanted = new Set(
      active && slug && videoUrl
        ? wantedKey.split(',').filter(Boolean).map(Number)
        : [],
    );

    elements.forEach((element, index) => {
      if (wanted.has(index)) return;
      element.pause();
      element.removeAttribute('src');
      element.load();
      elements.delete(index);
    });

    wanted.forEach(index => {
      let element = elements.get(index);
      if (!element) {
        element = new Audio();
        element.preload = 'auto';
        const self = element;
        self.addEventListener('error', () => {
          // Clearing src to release an element also fires error, and that one
          // is not a failure worth reporting.
          if (!self.getAttribute('src')) return;
          setFailed(current => new Set(current).add(index));
        });
        elements.set(index, element);
      }
      const url = audioTrackUrl(slug, videoUrl, index);
      if (element.getAttribute('src') !== url) {
        element.src = url;
        element.load();
      }
    });
  }, [active, slug, videoUrl, wantedKey]);

  // Release the decoders when the surface goes for good.
  useEffect(() => {
    const elements = pool.current;
    return () => {
      elements.forEach(element => {
        element.pause();
        element.removeAttribute('src');
        element.load();
      });
      elements.clear();
    };
  }, []);

  useEffect(() => {
    if (!active) {
      setWaiting(false);
      return;
    }
    let frame = 0;
    const tick = () => {
      frame = requestAnimationFrame(tick);
      const video = videoRef.current;
      const elements = [...pool.current.values()].filter(
        element => !element.error && element.getAttribute('src'),
      );
      if (!video || !elements.length) {
        setWaiting(current => (current ? false : current));
        return;
      }
      const stalled = elements.some(element => element.readyState < 2);
      setWaiting(current => (current === stalled ? current : stalled));

      // Every frame rather than on change: a fresh src resets an element's
      // level, and the trim window's level lives on the video's own controls,
      // which say nothing when they move.
      const {volume, muted} = levelRef.current();
      const rolling = !video.paused && !video.ended;
      const tolerance = rolling ? PLAY_DRIFT : IDLE_DRIFT;
      elements.forEach(element => {
        if (element.volume !== volume) element.volume = volume;
        if (element.muted !== muted) element.muted = muted;
        if (
          element.readyState >= 1 &&
          !element.seeking &&
          Math.abs(element.currentTime - video.currentTime) > tolerance
        ) {
          try {
            element.currentTime = video.currentTime;
          } catch (err) {
            console.debug('Aligning an audio track failed', err);
          }
        }
        if (rolling && element.paused && element.readyState >= 2) {
          // Not swallowed: an autoplay policy refusing this is the one failure
          // that looks exactly like the bug this whole module fixes.
          void element.play().catch(err => console.debug('An audio track would not start', err));
        } else if (!rolling && !element.paused) {
          element.pause();
        }
      });
    };
    frame = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(frame);
  }, [active, videoRef]);

  return {failed, waiting};
}

export interface ClipAudio extends ExtraAudio {
  /** Every recorded stream, in file order. One or none means nothing to pick. */
  tracks: ClipAudioTrack[];
  /** Whether this stream is currently audible. */
  on: (index: number) => boolean;
  toggle: (index: number) => void;
}

/**
 * The viewer's listening choice: every stream on unless switched off, and the
 * switches remembered across clips (see OFF_KEY).
 */
export function useClipAudio(
  videoRef: RefObject<HTMLVideoElement | null>,
  clip: Clip | null,
  {active, volume, muted}: {active: boolean; volume: number; muted: boolean},
): ClipAudio {
  const tracks = clip?.audio_tracks ?? [];
  const [off, setOff] = useState<number[]>(storedOff);

  const on = useCallback((index: number) => !off.includes(index), [off]);

  const toggle = useCallback((index: number) => {
    setOff(current => {
      const next = current.includes(index)
        ? current.filter(n => n !== index)
        : [...current, index];
      rememberOff(next);
      return next;
    });
  }, []);

  const enabled = tracks
    .filter(track => track.index > 0 && !off.includes(track.index))
    .map(track => track.index);
  const extra = useExtraAudio(videoRef, clip, {
    active,
    enabled,
    level: () => ({volume, muted}),
  });

  return {tracks, on, toggle, ...extra};
}
