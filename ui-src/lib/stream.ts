import {api} from './api';
import type {Clip} from './types';

/**
 * Adaptive streaming for viewers who are not at the PC (vice/streams.py).
 *
 * Clips are recorded at 35 Mbit/s and up, which no upload carries, so remote
 * viewers get HLS at 1080p, 720p, 480p and 360p and hls.js picks what the line can
 * take. `original` is the untouched file, for a fast connection.
 */
export type Quality = 'auto' | '1080p' | '720p' | '480p' | '360p' | 'original';

export const QUALITIES: readonly Quality[] = ['auto', '1080p', '720p', '480p', '360p', 'original'];

const QUALITY_KEY = 'vice-remote-quality';

const HEIGHTS: Record<string, number> = {'1080p': 1080, '720p': 720, '480p': 480, '360p': 360};

export function storedQuality(): Quality {
  try {
    const raw = localStorage.getItem(QUALITY_KEY) as Quality | null;
    if (raw && QUALITIES.includes(raw)) return raw;
  } catch {
    // No storage (private window). Auto is the right default anyway.
  }
  return 'auto';
}

export function storeQuality(quality: Quality): void {
  try {
    localStorage.setItem(QUALITY_KEY, quality);
  } catch {
    // Remembering it is a convenience; playing it is what matters.
  }
}

export interface StreamHandle {
  setQuality(quality: Quality): void;
  destroy(): void;
}

/**
 * Point a video element at the clip's stream. Resolves to null when there is
 * no stream to play (the daemon could not make one, or this browser plays no
 * HLS), and the caller should fall back to the file itself.
 */
export async function attachStream(
  video: HTMLVideoElement,
  clip: Clip,
  quality: Quality,
  onFatal: () => void,
): Promise<StreamHandle | null> {
  let url: string;
  try {
    const result = await api.stream(clip.slug);
    if (!result.ok || !result.url) return null;
    url = result.url;
  } catch (err) {
    console.warn('Could not start a streaming copy', err);
    return null;
  }

  const {default: Hls} = await import('hls.js/light');
  if (Hls.isSupported()) {
    const hls = new Hls({
      startPosition: 0,
      // Start from a low guess: opening too big stalls before the player has
      // measured anything, while opening small only costs a few blurry
      // seconds before it steps up.
      abrEwmaDefaultEstimate: 1_000_000,
      // No separate bandwidth probe before the first segment: on a slow line
      // it downloaded the first segment twice. The estimate above picks the
      // opening size, and real downloads correct it from there.
      testBandwidth: false,
      maxBufferLength: 30,
      // A segment the encoder has not reached yet is held back by the daemon
      // for up to a minute rather than failing.
      fragLoadPolicy: {
        default: {
          maxTimeToFirstByteMs: 70_000,
          maxLoadTimeMs: 120_000,
          timeoutRetry: {maxNumRetry: 4, retryDelayMs: 0, maxRetryDelayMs: 0},
          errorRetry: {maxNumRetry: 6, retryDelayMs: 1000, maxRetryDelayMs: 8000},
        },
      },
    });
    const apply = (q: Quality) => {
      const height = HEIGHTS[q];
      const level = height ? hls.levels.findIndex(l => l.height === height) : -1;
      // -1 is hls.js's automatic choice; a missing size falls back to it.
      hls.currentLevel = level;
      hls.loadLevel = level;
    };
    let wanted = quality;
    hls.on(Hls.Events.MANIFEST_PARSED, () => apply(wanted));
    let recovered = false;
    hls.on(Hls.Events.ERROR, (_event, data) => {
      if (!data.fatal) return;
      if (data.type === Hls.ErrorTypes.NETWORK_ERROR) {
        hls.startLoad();
      } else if (data.type === Hls.ErrorTypes.MEDIA_ERROR && !recovered) {
        recovered = true;
        hls.recoverMediaError();
      } else {
        onFatal();
      }
    });
    hls.loadSource(url);
    hls.attachMedia(video);
    return {
      setQuality: q => {
        wanted = q;
        if (hls.levels.length) apply(q);
      },
      destroy: () => hls.destroy(),
    };
  }

  // Safari on iPhone plays HLS natively and picks the size itself.
  if (video.canPlayType('application/vnd.apple.mpegurl')) {
    video.src = url;
    return {
      setQuality: () => {},
      destroy: () => {
        video.removeAttribute('src');
        video.load();
      },
    };
  }
  return null;
}
