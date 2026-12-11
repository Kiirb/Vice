"""Adaptive streaming copies of clips, for watching away from this PC.

Clips are recorded at 35 to 150 Mbit/s, which no home upload can stream. For
remote viewers each clip is cut into 2-second HLS segments at four sizes
(1080p, 720p, 480p, 360p) by the GPU, and the player (hls.js) picks the size the
connection can carry, switching as it goes.

The playlists are written by Vice, not by ffmpeg, and list every segment from
the start: the clip's length is known, and keyframes are forced every 2
seconds, so the segment count is too. The player therefore sees an ordinary
finished video with its full length and a working seek bar while the encode
is still running. A segment that is not encoded yet is held back until it is
(encoding runs 6 to 10 times faster than playback), which is why playback can
start about a second after the first request, whatever the clip's length.

Copies live in the cache under a size cap, least recently watched first out,
and are dropped when their clip is renamed, trimmed or deleted.

Share copies are the other half: one 1080p MP4 per shared clip, which share
links serve instead of the original. Those are only ever built when the owner
shares, never because a stranger opened a link.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .media import communicate_with_timeout, probe_media

log = logging.getLogger(__name__)

SEGMENT_SECONDS = 2

# name, target height, video bitrate, peak bitrate (kbit/s)
RENDITIONS: tuple[tuple[str, int, int, int], ...] = (
    ("1080p", 1080, 8000, 10000),
    ("720p", 720, 4000, 5000),
    ("480p", 480, 1500, 2000),
    # For mobile data and weak Wi-Fi, where even 480p stalls.
    ("360p", 360, 700, 900),
)
AUDIO_KBPS = 128

# Room for a few dozen clips' streams. Watching more just rebuilds the oldest.
CACHE_LIMIT_BYTES = 10 * 1024**3
# Two at once is plenty for a GPU encoder and keeps a CPU fallback bearable.
MAX_ENCODES = 2
# How long a request for a segment waits for the encoder to reach it.
SEGMENT_WAIT = 60.0

_RENDER_NODE = "/dev/dri/renderD128"
_SAFE_NAME = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_.")


def _file_key(path: Path) -> str:
    """Identity of one version of a clip file, as for thumbnails and proxies."""
    try:
        st = path.stat()
        raw = f"{path.resolve()}|{st.st_size}|{st.st_mtime_ns}"
    except OSError:
        raw = str(path)
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def safe_name(name: str) -> bool:
    return bool(name) and set(name) <= _SAFE_NAME and ".." not in name


# ── encoder choice ───────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Encoder:
    name: str
    input_args: tuple[str, ...]
    # Filter from the decoded video to one scaled output, given its height.
    upload: str
    scale: str
    codec: str


VAAPI = Encoder(
    "h264_vaapi", ("-vaapi_device", _RENDER_NODE),
    "format=nv12,hwupload", "scale_vaapi=w=-2:h={h}", "h264_vaapi",
)
NVENC = Encoder("h264_nvenc", (), "format=yuv420p", "scale=-2:{h}", "h264_nvenc")
X264 = Encoder("libx264", (), "format=yuv420p", "scale=-2:{h}", "libx264")

_encoder: Optional[Encoder] = None
_encoder_lock = asyncio.Lock()


async def _try_encoder(enc: Encoder) -> bool:
    if enc is VAAPI and not os.path.exists(_RENDER_NODE):
        return False
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", *enc.input_args,
        "-f", "lavfi", "-i", "testsrc=size=640x360:rate=30:duration=0.5",
        "-vf", f"{enc.upload},{enc.scale.format(h=240)}",
        "-c:v", enc.codec, "-f", "null", "-",
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        await communicate_with_timeout(proc, timeout=20)
        return proc.returncode == 0
    except (OSError, asyncio.TimeoutError):
        return False


async def pick_encoder() -> Encoder:
    """The fastest H.264 encoder that actually works here, found once."""
    global _encoder
    async with _encoder_lock:
        if _encoder is None:
            for candidate in (VAAPI, NVENC):
                if await _try_encoder(candidate):
                    _encoder = candidate
                    break
            else:
                _encoder = X264
            log.info("Streaming copies encode with %s", _encoder.name)
        return _encoder


def _rendition_args(enc: Encoder, kbps: int, peak: int, index: int) -> list[str]:
    args = [f"-b:v:{index}", f"{kbps}k", f"-maxrate:v:{index}", f"{peak}k",
            f"-bufsize:v:{index}", f"{peak * 2}k"]
    if enc is X264:
        args += ["-preset", "veryfast"]
    elif enc is NVENC:
        args += ["-preset", "p4"]
    return args


# ── HLS streams ──────────────────────────────────────────────────────────────

@dataclass
class StreamJob:
    sid: str
    slug: str
    folder: Path
    duration: float
    renditions: list[tuple[str, int, int, int]]
    has_audio: bool
    task: Optional[asyncio.Task] = None
    proc: Optional[asyncio.subprocess.Process] = None
    progress: float = 0.0
    error: Optional[str] = None
    done: bool = False
    changed: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def segment_count(self) -> int:
        return max(1, math.ceil(self.duration / SEGMENT_SECONDS - 1e-6))

    def state(self) -> dict:
        return {
            "url": f"/hls/{self.sid}/master.m3u8",
            "ready": self.error is None,
            "done": self.done,
            "progress": 1.0 if self.done else round(self.progress, 3),
            "error": self.error,
            "renditions": [r[0] for r in self.renditions],
        }


class StreamManager:
    def __init__(self, cache_dir: Path) -> None:
        self.root = cache_dir / "streams"
        self.share_root = cache_dir / "share"
        self._jobs: dict[str, StreamJob] = {}
        self._encodes = asyncio.Semaphore(MAX_ENCODES)
        self._share_tasks: dict[str, asyncio.Task] = {}
        self._stopping = False

    # ── starting and finding streams ────────────────────────────────────────

    async def ensure(self, slug: str, path: Path) -> StreamJob:
        """The stream for this version of the clip, starting it if needed."""
        sid = _file_key(path)
        job = self._jobs.get(sid)
        if job and (job.done or (job.task and not job.task.done())):
            self._touch(job.folder)
            return job
        folder = self.root / sid
        meta = await probe_media(path)
        if not meta or not meta.get("duration"):
            raise RuntimeError("could not read the clip's length")
        height = int(meta.get("height") or 1080)
        renditions = [r for r in RENDITIONS if r[1] <= height] or [RENDITIONS[-1]]
        job = StreamJob(
            sid=sid, slug=slug, folder=folder, duration=float(meta["duration"]),
            renditions=renditions, has_audio=bool(meta.get("audio_streams")),
        )
        self._jobs[sid] = job
        if (folder / "done").exists():
            job.done = True
            self._touch(folder)
            return job
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "meta.json").write_text(json.dumps({"slug": slug, "source": str(path)}))
        self._write_playlists(job)
        self._touch(folder)
        job.task = asyncio.create_task(self._encode(job, path))
        return job

    def job(self, sid: str) -> Optional[StreamJob]:
        job = self._jobs.get(sid)
        if job:
            return job
        folder = self.root / sid
        if safe_name(sid) and (folder / "done").exists():
            # A stream finished before a restart: serve it as it is.
            job = StreamJob(sid=sid, slug="", folder=folder, duration=0.0,
                            renditions=[], has_audio=True, done=True)
            self._jobs[sid] = job
            return job
        return None

    # ── playlists ───────────────────────────────────────────────────────────

    def _write_playlists(self, job: StreamJob) -> None:
        codecs = "avc1.64002a,mp4a.40.2" if job.has_audio else "avc1.64002a"
        lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-INDEPENDENT-SEGMENTS"]
        for i, (name, height, kbps, peak) in enumerate(job.renditions):
            width = int(round(height * 16 / 9 / 2) * 2)
            bandwidth = (peak + (AUDIO_KBPS if job.has_audio else 0)) * 1000
            lines.append(
                f'#EXT-X-STREAM-INF:BANDWIDTH={bandwidth},'
                f'AVERAGE-BANDWIDTH={(kbps + AUDIO_KBPS) * 1000},'
                f'RESOLUTION={width}x{height},CODECS="{codecs}",NAME="{name}"')
            lines.append(f"v{i}/full.m3u8")
        (job.folder / "master.m3u8").write_text("\n".join(lines) + "\n")

        count = job.segment_count
        last = job.duration - SEGMENT_SECONDS * (count - 1)
        body = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{SEGMENT_SECONDS}",
                "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:VOD",
                "#EXT-X-INDEPENDENT-SEGMENTS"]
        for n in range(count):
            seconds = SEGMENT_SECONDS if n < count - 1 else max(last, 0.1)
            body += [f"#EXTINF:{seconds:.6f},", f"seg_{n:05d}.ts"]
        body.append("#EXT-X-ENDLIST")
        for i in range(len(job.renditions)):
            sub = job.folder / f"v{i}"
            sub.mkdir(parents=True, exist_ok=True)
            (sub / "full.m3u8").write_text("\n".join(body) + "\n")

    @staticmethod
    def _finished_segments(folder: Path) -> set[str]:
        """Segments ffmpeg has closed: it lists one only once it is complete."""
        try:
            text = (folder / "index.m3u8").read_text()
        except OSError:
            return set()
        return {line.strip() for line in text.splitlines() if line.strip().endswith(".ts")}

    # ── encoding ────────────────────────────────────────────────────────────

    async def _encode(self, job: StreamJob, path: Path) -> None:
        try:
            async with self._encodes:
                if self._stopping:
                    return
                enc = await pick_encoder()
                await self._run_ffmpeg(job, path, enc)
            # ffmpeg's own playlists are exact, so the final ones come from it:
            # a clip whose last keyframe slipped gets the true segment list.
            for i in range(len(job.renditions)):
                sub = job.folder / f"v{i}"
                if (sub / "index.m3u8").exists():
                    text = (sub / "index.m3u8").read_text()
                    if "#EXT-X-PLAYLIST-TYPE:EVENT" in text:
                        text = text.replace("#EXT-X-PLAYLIST-TYPE:EVENT", "#EXT-X-PLAYLIST-TYPE:VOD")
                    if "#EXT-X-ENDLIST" not in text:
                        text += "#EXT-X-ENDLIST\n"
                    (sub / "full.m3u8").write_text(text)
            (job.folder / "done").write_text(str(time.time()))
            job.done = True
            job.progress = 1.0
            log.info("Streaming copy of %s ready", job.slug)
            self.enforce_cache_limit()
        except asyncio.CancelledError:
            shutil.rmtree(job.folder, ignore_errors=True)
            self._jobs.pop(job.sid, None)
            raise
        except Exception as exc:
            job.error = str(exc) or exc.__class__.__name__
            log.warning("Streaming copy of %s failed: %s", job.slug, job.error)
            shutil.rmtree(job.folder, ignore_errors=True)
            self._jobs.pop(job.sid, None)
        finally:
            job.changed.set()

    async def _run_ffmpeg(self, job: StreamJob, path: Path, enc: Encoder) -> None:
        n = len(job.renditions)
        split = f"split={n}" + "".join(f"[s{i}]" for i in range(n))
        graph = [f"[0:v:0]{enc.upload},{split}"]
        maps: list[str] = []
        rates: list[str] = []
        streams = []
        for i, (_, height, kbps, peak) in enumerate(job.renditions):
            graph.append(f"[s{i}]{enc.scale.format(h=height)}[v{i}]")
            maps += ["-map", f"[v{i}]"]
            if job.has_audio:
                maps += ["-map", "0:a:0"]
            rates += _rendition_args(enc, kbps, peak, i)
            streams.append(f"v:{i},a:{i}" if job.has_audio else f"v:{i}")
        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostats",
            *enc.input_args, "-i", str(path),
            "-filter_complex", ";".join(graph), *maps,
            "-c:v", enc.codec, *rates,
            "-force_key_frames", f"expr:gte(t,n_forced*{SEGMENT_SECONDS})",
        ]
        if job.has_audio:
            cmd += ["-c:a", "aac", "-b:a", f"{AUDIO_KBPS}k", "-ac", "2"]
        cmd += [
            "-f", "hls", "-hls_time", str(SEGMENT_SECONDS),
            "-hls_playlist_type", "event", "-hls_flags", "independent_segments",
            "-hls_segment_type", "mpegts", "-start_number", "0",
            "-hls_segment_filename", str(job.folder / "v%v" / "seg_%05d.ts"),
            "-var_stream_map", " ".join(streams),
            "-progress", "pipe:1",
            str(job.folder / "v%v" / "index.m3u8"),
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        job.proc = proc
        stderr_task = asyncio.create_task(proc.stderr.read())
        try:
            assert proc.stdout
            async for raw in proc.stdout:
                line = raw.decode(errors="replace").strip()
                if line.startswith("out_time_us=") and job.duration > 0:
                    try:
                        job.progress = min(int(line.split("=", 1)[1]) / 1e6 / job.duration, 0.999)
                    except ValueError:
                        pass
                    job.changed.set()
                    job.changed = asyncio.Event()
            rc = await proc.wait()
            stderr = await stderr_task
        except asyncio.CancelledError:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            stderr_task.cancel()
            raise
        finally:
            job.proc = None
        if rc != 0:
            raise RuntimeError(stderr.decode(errors="replace").strip()[-300:] or f"ffmpeg exited {rc}")

    # ── serving ─────────────────────────────────────────────────────────────

    async def file_for(self, sid: str, variant: Optional[str], name: str) -> Optional[Path]:
        """A playlist or segment, waiting for a segment still being encoded."""
        if not safe_name(sid) or not safe_name(name) or (variant and not safe_name(variant)):
            return None
        job = self.job(sid)
        if job is None:
            return None
        folder = job.folder / variant if variant else job.folder
        target = folder / name
        if not name.endswith(".ts"):
            return target if target.is_file() else None
        deadline = time.monotonic() + SEGMENT_WAIT
        while True:
            if job.done or name in self._finished_segments(folder):
                return target if target.is_file() else None
            if job.error or self._jobs.get(sid) is not job:
                return None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            event = job.changed
            try:
                await asyncio.wait_for(event.wait(), timeout=min(remaining, 0.5))
            except asyncio.TimeoutError:
                pass

    # ── share copies ────────────────────────────────────────────────────────

    def share_copy(self, path: Path) -> Optional[Path]:
        target = self.share_root / f"{_file_key(path)}.mp4"
        return target if target.is_file() else None

    def prepare_share_copy(self, slug: str, path: Path) -> None:
        """Start building the share copy in the background, once."""
        key = _file_key(path)
        if (self.share_root / f"{key}.mp4").is_file():
            return
        task = self._share_tasks.get(key)
        if task and not task.done():
            return
        self._share_tasks[key] = asyncio.create_task(self._build_share_copy(slug, path, key))

    async def _build_share_copy(self, slug: str, path: Path, key: str) -> None:
        target = self.share_root / f"{key}.mp4"
        tmp = target.with_suffix(".tmp.mp4")
        try:
            meta = await probe_media(path)
            if not meta:
                return
            # Already small enough to stream: the original serves fine.
            size = path.stat().st_size
            duration = float(meta.get("duration") or 0)
            if duration and size * 8 / duration <= 12_000_000:
                return
            height = min(int(meta.get("height") or 1080), 1080)
            async with self._encodes:
                enc = await pick_encoder()
                self.share_root.mkdir(parents=True, exist_ok=True)
                cmd = [
                    "ffmpeg", "-hide_banner", "-loglevel", "error", *enc.input_args,
                    "-i", str(path), "-map", "0:v:0", "-map", "0:a:0?",
                    "-vf", f"{enc.upload},{enc.scale.format(h=height)}",
                    "-c:v", enc.codec, *_rendition_args(enc, 8000, 10000, 0),
                    "-c:a", "aac", "-b:a", "160k", "-ac", "2",
                    "-movflags", "+faststart", "-y", str(tmp),
                ]
                proc = await asyncio.create_subprocess_exec(
                    *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
                _, stderr = await communicate_with_timeout(proc, timeout=3600)
            if proc.returncode != 0 or not tmp.is_file() or tmp.stat().st_size == 0:
                log.warning("Share copy of %s failed: %s", slug,
                            (stderr or b"").decode(errors="replace").strip()[-300:])
                return
            if _file_key(path) != key:
                return  # the clip changed while encoding
            tmp.replace(target)
            (self.share_root / f"{key}.json").write_text(json.dumps({"slug": slug}))
            log.info("Share copy of %s ready", slug)
            self.enforce_cache_limit()
        except Exception as exc:
            log.warning("Share copy of %s failed: %s", slug, exc)
        finally:
            tmp.unlink(missing_ok=True)

    # ── housekeeping ────────────────────────────────────────────────────────

    @staticmethod
    def _touch(folder: Path) -> None:
        try:
            (folder / "used").write_text(str(time.time()))
        except OSError:
            pass

    def purge_slug(self, slug: str) -> None:
        """Drop every stream and share copy made from this clip name."""
        for job in list(self._jobs.values()):
            if job.slug == slug:
                if job.task and not job.task.done():
                    job.task.cancel()
                self._jobs.pop(job.sid, None)
                shutil.rmtree(job.folder, ignore_errors=True)
        for meta in list(self.root.glob("*/meta.json")) + list(self.share_root.glob("*.json")):
            try:
                if json.loads(meta.read_text()).get("slug") != slug:
                    continue
            except (OSError, ValueError):
                continue
            if meta.parent == self.share_root:
                meta.with_suffix(".mp4").unlink(missing_ok=True)
                meta.unlink(missing_ok=True)
            else:
                shutil.rmtree(meta.parent, ignore_errors=True)

    def enforce_cache_limit(self, limit: int = CACHE_LIMIT_BYTES) -> None:
        """Drop the least recently watched copies until the cache fits."""
        running = {j.folder for j in self._jobs.values() if not j.done}
        entries: list[tuple[float, int, Path]] = []
        for folder in self.root.glob("*"):
            if not folder.is_dir():
                continue
            size = sum(f.stat().st_size for f in folder.rglob("*") if f.is_file())
            try:
                used = (folder / "used").stat().st_mtime
            except OSError:
                used = 0.0
            entries.append((used, size, folder))
        for mp4 in self.share_root.glob("*.mp4"):
            entries.append((mp4.stat().st_mtime, mp4.stat().st_size, mp4))
        total = sum(size for _, size, _ in entries)
        for used, size, item in sorted(entries, key=lambda e: e[0]):
            if total <= limit:
                break
            if item in running:
                continue
            if item.is_dir():
                shutil.rmtree(item, ignore_errors=True)
                for sid, job in list(self._jobs.items()):
                    if job.folder == item:
                        self._jobs.pop(sid, None)
            else:
                item.unlink(missing_ok=True)
                item.with_suffix(".json").unlink(missing_ok=True)
            total -= size

    def clean_unfinished(self) -> None:
        """Remove streams a previous run left half-built."""
        for folder in self.root.glob("*"):
            if folder.is_dir() and not (folder / "done").exists():
                shutil.rmtree(folder, ignore_errors=True)
        for tmp in self.share_root.glob("*.tmp.mp4"):
            tmp.unlink(missing_ok=True)

    async def stop(self) -> None:
        self._stopping = True
        tasks = [j.task for j in self._jobs.values() if j.task and not j.task.done()]
        tasks += [t for t in self._share_tasks.values() if not t.done()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
