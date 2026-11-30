"""
Merge a new replay save into the clip saved just before it.

Two saves taken close together overlap: the second replay still holds the end
of the first clip. Instead of keeping both files, the new footage is appended
to the earlier clip so a run of saves becomes one clip with no repeated part.
Because the earlier clip is extended rather than recut from the buffer, the
merged clip can grow past the length of the replay buffer itself.

gpu-screen-recorder writes a replay by copying the encoded packets out of its
buffer, so the same moment is byte-identical in every save that contains it.
That is what lines the two files up exactly, at the packet:

* the gap between the two save signals says roughly where the earlier clip's
  last frame sits in the new replay,
* matching the checksums of the earlier clip's last video packets pins it to
  the exact frame, with the audio checked the same way so a frozen picture
  cannot settle on the wrong frame,
* the video is joined at the last keyframe before that point (the earlier
  clip drops the few frames after it, which the replay supplies), and each
  audio track is joined right after its own last packet.

Nothing is re-encoded, so the join has no gap, no repeat and no quality loss.
The result is checked against the replay around each join before it is used;
anything unexpected returns None and the save is kept as an ordinary clip.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Optional

from .media import communicate_with_timeout

log = logging.getLogger("vice.clipmerge")

# How far the estimate from the save signals may be from where the frames
# actually match. GSR writes the replay at the signal, so this is mostly
# scheduling jitter; a second is generous.
MATCH_TOLERANCE = 1.0
# How many of the earlier clip's last video packets have to match in order.
MATCH_PACKETS = 90
# Audio packets matched on each track.
AUDIO_CHECK_PACKETS = 25
# How far a track's offset may be from the video's. GSR's per-stream start
# makes them differ by up to one audio packet (20 ms for Opus, 21 for AAC).
AUDIO_SLACK = Fraction(1, 10)
# Seconds of packets read before the expected join. Covers the keyframe
# interval (GSR's default is 2 s, -keyint can raise it) plus the tolerance.
LOOKBACK = 12.0
# Packets compared on each side of every join when checking the result.
VERIFY_PACKETS = 40
# The merge copies the whole clip a couple of times; long clips on slow
# disks need a while.
COMMAND_TIMEOUT = 600.0


@dataclass(frozen=True)
class Packet:
    pts: Fraction       # seconds
    end: Fraction       # pts + duration, seconds
    key: bool
    hash: str


@dataclass(frozen=True)
class Stream:
    index: int
    kind: str           # "video" | "audio"
    params: tuple       # what has to agree for packets to be joinable
    id: str = ""        # container stream id (the MP4 track id)


@dataclass(frozen=True)
class MergePlan:
    offset: Fraction            # video: replay time = clip time + offset
    video_cut: Fraction         # clip time where the replay takes over (a keyframe)
    audio: tuple                # per audio track: (offset, cut) like the two above

    def cuts(self, streams: list[Stream]) -> list[tuple[Stream, Fraction, Fraction]]:
        """(stream, offset, cut) for every stream, in file order."""
        audio = iter(self.audio)
        out = []
        for s in streams:
            offset, cut = (self.offset, self.video_cut) if s.kind == "video" else next(audio)
            out.append((s, offset, cut))
        return out


class MergeError(Exception):
    """The two files cannot be merged; the reason is for the log."""


# ── ffprobe / ffmpeg ─────────────────────────────────────────────────────────

async def _run(cmd: list[str], timeout: float = COMMAND_TIMEOUT) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, err = await communicate_with_timeout(proc, timeout)
    if proc.returncode != 0:
        detail = (err or b"").decode(errors="replace").strip()[-400:]
        raise MergeError(f"{Path(cmd[0]).name} failed: {detail or proc.returncode}")
    return out or b""


async def _streams(path: Path) -> list[Stream]:
    raw = await _run([
        "ffprobe", "-v", "error", "-print_format", "json",
        "-show_entries",
        "stream=index,id,codec_type,codec_name,profile,width,height,pix_fmt,"
        "sample_rate,channels,channel_layout,time_base,has_b_frames,extradata_hash",
        "-show_data_hash", "murmur3",
        str(path),
    ], timeout=30)
    out = []
    for s in json.loads(raw).get("streams", []):
        kind = s.get("codec_type")
        if kind not in ("video", "audio"):
            continue
        if kind == "video":
            params = (s.get("codec_name"), s.get("profile"), s.get("width"),
                      s.get("height"), s.get("pix_fmt"), s.get("extradata_hash"))
        else:
            params = (s.get("codec_name"), s.get("sample_rate"), s.get("channels"),
                      s.get("channel_layout"), s.get("extradata_hash"))
        if kind == "video" and int(s.get("has_b_frames") or 0):
            # Cutting by presentation time assumes decode order is display
            # order. GSR never uses B-frames; something else wrote this file.
            raise MergeError("video has B-frames")
        out.append(Stream(int(s["index"]), kind, params, str(s.get("id") or "")))
    return out


async def _packets(path: Path, index: int, start: Optional[float] = None) -> list[Packet]:
    """Packets of stream *index* from about *start* seconds to the end."""
    cmd = ["ffprobe", "-v", "error", "-print_format", "json",
           "-select_streams", str(index),
           "-show_entries", "stream=time_base:packet=pts,duration,flags,data_hash",
           "-show_data_hash", "murmur3"]
    if start is not None and start > 0:
        cmd += ["-read_intervals", f"{start:.6f}%"]
    raw = await _run(cmd + [str(path)])
    data = json.loads(raw)
    streams = data.get("streams") or []
    if not streams:
        raise MergeError(f"{path.name} has no stream {index}")
    tb = Fraction(streams[0]["time_base"])
    out = []
    for p in data.get("packets", []):
        if p.get("pts") is None:
            raise MergeError(f"{path.name} has a packet without a timestamp")
        pts = int(p["pts"]) * tb
        dur = int(p.get("duration") or 0) * tb
        out.append(Packet(pts, pts + dur, "K" in (p.get("flags") or ""), p["data_hash"]))
    out.sort(key=lambda pk: pk.pts)
    return out


async def _duration(path: Path) -> float:
    raw = await _run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                      "-of", "csv=p=0", str(path)], timeout=30)
    try:
        return float(raw.decode().strip())
    except ValueError as exc:
        raise MergeError(f"{path.name} has no duration") from exc


# ── Lining the files up ──────────────────────────────────────────────────────

def _find_runs(haystack: list[Packet], needle: list[Packet]) -> list[int]:
    """Indices in *haystack* where the hashes of *needle* end, in order."""
    want = [p.hash for p in needle]
    have = [p.hash for p in haystack]
    n = len(want)
    return [i + n - 1 for i in range(len(have) - n + 1) if have[i:i + n] == want]


def _audio_offsets(clip_audio: list[Packet], replay_audio: list[Packet],
                   near: Fraction) -> list[tuple[Fraction, Fraction]]:
    """(offset, cut) for every place the clip's last audio packets appear in
    the replay within AUDIO_SLACK of *near*, with a replay packet after them.

    GSR starts each stream of a replay at zero on its own, so a track's offset
    is not the video's: it differs by up to a packet. Silence matches in many
    places, sound in one.
    """
    if not clip_audio:
        return []
    tail = clip_audio[-AUDIO_CHECK_PACKETS:]
    out = []
    for i in _find_runs(replay_audio, tail):
        offset = replay_audio[i].pts - tail[-1].pts
        if abs(offset - near) <= AUDIO_SLACK and i + 1 < len(replay_audio):
            out.append((offset, replay_audio[i + 1].pts - offset))
    return out


async def plan_merge(clip: Path, replay: Path, *, gap: float, window: float) -> MergePlan:
    """Work out how *replay* continues *clip*.

    *gap* is the time between the two save signals, *window* the length of the
    clip the second save asked for. Raises MergeError when the files do not
    overlap or cannot be joined exactly.
    """
    clip_streams, replay_streams = await asyncio.gather(_streams(clip), _streams(replay))
    if [(s.kind, s.params) for s in clip_streams] != [(s.kind, s.params) for s in replay_streams]:
        raise MergeError("the streams differ (recorder settings changed?)")
    video = [s for s in clip_streams if s.kind == "video"]
    if len(video) != 1:
        raise MergeError(f"expected one video stream, found {len(video)}")
    audio = [s for s in clip_streams if s.kind == "audio"]

    clip_dur, replay_dur = await asyncio.gather(_duration(clip), _duration(replay))
    # Where the clip's last frame should be in the replay.
    if gap > window:
        raise MergeError(f"no overlap: the new clip starts {gap - window:.1f}s after the last one ended")
    expected = replay_dur - gap
    if expected <= 0:
        raise MergeError("the replay does not reach back to the last clip")

    clip_v, replay_v = await asyncio.gather(
        _packets(clip, video[0].index, clip_dur - MATCH_PACKETS / 15 - 2),
        _packets(replay, video[0].index, expected - LOOKBACK),
    )
    needle = clip_v[-MATCH_PACKETS:]
    if not needle:
        raise MergeError("the clip has no video packets")
    ends = _find_runs(replay_v, needle)
    # Nearest the estimate first. A still picture matches in many places.
    ends.sort(key=lambda i: abs(float(replay_v[i].end) - expected))
    ends = [i for i in ends if abs(float(replay_v[i].end) - expected) <= MATCH_TOLERANCE]
    if not ends:
        raise MergeError("the clip's last frames are not in the replay")

    clip_a = await asyncio.gather(*[_packets(clip, s.index, clip_dur - 3) for s in audio])
    replay_a = await asyncio.gather(*[_packets(replay, s.index, expected - 3 - MATCH_TOLERANCE)
                                      for s in audio])

    # The offset everything is chosen against: a track with sound at the join
    # matches in exactly one place, which beats the video when the picture is
    # still. Otherwise the video match nearest the estimate.
    guess = replay_v[ends[0]].pts - needle[-1].pts
    tracks = [_audio_offsets(ca, ra, guess) for ca, ra in zip(clip_a, replay_a)]
    if any(not t for t in tracks):
        raise MergeError("the clip's last audio is not in the replay")
    certain = [t[0][0] for t in tracks if len(t) == 1]
    ref = certain[0] if certain else guess

    end = min(ends, key=lambda i: abs(replay_v[i].pts - needle[-1].pts - ref))
    offset = replay_v[end].pts - needle[-1].pts
    picks = [min(t, key=lambda oc: abs(oc[0] - ref)) for t in tracks]

    # The last keyframe at or before the clip's last frame.
    keys = [p for p in replay_v[:end + 1] if p.key]
    if not keys:
        raise MergeError("no keyframe before the join (keyframe interval too long?)")
    video_cut = keys[-1].pts - offset
    if video_cut <= 0:
        raise MergeError("the join would replace the whole clip")
    return MergePlan(offset, video_cut, tuple(picks))


# ── Writing the merged clip ──────────────────────────────────────────────────

def _concat_line(path: Path) -> str:
    return "file '" + str(path).replace("'", "'\\''") + "'"


def _seconds(t: Fraction) -> str:
    return f"{float(t):.9f}"


async def write_merge(clip: Path, replay: Path, plan: MergePlan, out: Path,
                      *, split_clip: bool = False) -> None:
    """Write clip[0:cut) + replay[cut+offset:] for every stream to *out*.

    Every stream is cut on its own through its own concat list. Only the
    replay's audio goes through single-stream files: the demuxer seeks a file
    by its video, so starting the replay's audio at its exact packet needs a
    file holding nothing else. Those are small.

    The clip is read where it is, so a long clip is copied once. The concat
    demuxer ends a file when any stream reaches its out point, which on a file
    whose audio ran ahead of its video could drop the frames just before the
    join; verify_merge catches that, and *split_clip* then gives the clip's
    streams their own files as well, at the cost of copying it twice.
    """
    streams = await _streams(clip)
    replay_ids = [st.id for st in await _streams(replay)]
    if not split_clip and ([st.id for st in streams] != replay_ids or not all(replay_ids)):
        split_clip = True
    parts: list[Path] = []
    ext = clip.suffix or ".mp4"

    def part(name: str) -> Path:
        p = out.with_name(f"{out.stem}.merging-{name}.mp4")
        parts.append(p)
        return p

    try:
        heads = {st.index: clip for st in streams}
        tails = {st.index: replay for st in streams}
        jobs = []
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(replay)]
        for st in streams:
            if st.kind == "audio" or split_clip:
                tails[st.index] = part(f"b{st.index}")
                cmd += ["-map", f"0:{st.index}", "-c", "copy"]
                if not split_clip:
                    # Keep the track id, which is what pairs this file with
                    # the stream picked out of the clip.
                    cmd += ["-streamid", f"0:{int(st.id, 0)}", "-use_stream_ids_as_track_ids", "1"]
                cmd.append(str(tails[st.index]))
        jobs.append(_run(cmd))
        if split_clip:
            cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(clip)]
            for st in streams:
                heads[st.index] = part(f"a{st.index}")
                cmd += ["-map", f"0:{st.index}", "-c", "copy", str(heads[st.index])]
            jobs.append(_run(cmd))
        await asyncio.gather(*jobs)

        lists: list[Path] = []
        for st, offset, cut in plan.cuts(streams):
            head, tail = heads[st.index], tails[st.index]
            lst = out.with_name(f"{out.stem}.merging-{st.index}.txt")
            parts.append(lst)
            lines = ["ffconcat version 1.0"]
            if head == clip:
                # Pick this stream out of the whole clip by its track id.
                lines += ["stream", f"exact_stream_id {st.id}"]
            # inpoint 0 keeps the clip's own timestamps: by default the
            # demuxer moves each file to start at zero, which would shift a
            # stream that does not start at zero against the others.
            lines += [_concat_line(head), "inpoint 0"]
            if st.kind == "video":
                lines.append(f"outpoint {_seconds(cut)}")
            else:
                # All of the clip's audio is kept, and duration (unlike an
                # out point) drops nothing when the video runs past it.
                lines.append(f"duration {_seconds(cut)}")
            lines += [_concat_line(tail), f"inpoint {_seconds(cut + offset)}"]
            lst.write_text("\n".join(lines) + "\n")
            lists.append(lst)

        # -copyts for the same reason as inpoint 0 above: ffmpeg would
        # otherwise move every input to start at zero.
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-copyts"]
        for lst in lists:
            # auto_convert would rewrite H.264 to Annex B on the way through,
            # which puts the parameter sets into the join's keyframe: it still
            # plays, but the packets would no longer be the recorder's own.
            cmd += ["-f", "concat", "-safe", "0", "-auto_convert", "0", "-i", str(lst)]
        cmd += ["-i", str(clip)]
        for i, _ in enumerate(lists):
            cmd += ["-map", f"{i}:0"]
        meta = len(lists)
        cmd += ["-map_metadata", str(meta)]
        for i, st in enumerate(streams):
            cmd += [f"-map_metadata:s:{i}", f"{meta}:s:{st.index}"]
        cmd += ["-c", "copy"]
        if ext.lower() == ".mp4":
            cmd += ["-movflags", "+faststart"]
        cmd += [str(out)]
        await _run(cmd)
    finally:
        for p in parts:
            p.unlink(missing_ok=True)


async def verify_merge(merged: Path, replay: Path, plan: MergePlan) -> None:
    """Check every stream of *merged* matches *replay* packet for packet
    around its join, and that it runs to the end of the replay."""
    streams = await _streams(merged)
    for s, offset, cut in plan.cuts(streams):
        start = max(0.0, float(cut) - 3)
        got, want = await asyncio.gather(
            _packets(merged, s.index, start),
            _packets(replay, s.index, start + float(offset)),
        )
        before = [p for p in got if p.pts < cut][-VERIFY_PACKETS:]
        after = [p for p in got if p.pts >= cut][:VERIFY_PACKETS]
        if not before or not after:
            raise MergeError(f"stream {s.index}: nothing on one side of the join")
        window = before + after
        first = next((i for i, p in enumerate(want)
                      if abs(p.pts - (window[0].pts + offset)) < Fraction(1, 2000)), None)
        if first is None:
            raise MergeError(f"stream {s.index}: the join is not in the replay")
        ref = want[first:first + len(window)]
        if [p.hash for p in ref] != [p.hash for p in window]:
            raise MergeError(f"stream {s.index}: packets around the join differ from the replay")
        for g, w in zip(window, ref):
            if abs((g.pts + offset) - w.pts) > Fraction(1, 2000):
                raise MergeError(f"stream {s.index}: timing around the join is off")
        # Runs to the end: the replay's last packet is the merged clip's last.
        tail_got = await _packets(merged, s.index, max(0.0, float(got[-1].pts) - 1))
        tail_want = await _packets(replay, s.index, max(0.0, float(want[-1].pts) - 1))
        if tail_got[-1].hash != tail_want[-1].hash:
            raise MergeError(f"stream {s.index}: does not end where the replay ends")


async def merge(clip: Path, replay: Path, *, gap: float, window: float) -> Optional[Path]:
    """Append the new part of *replay* to *clip* in place.

    Returns *clip* once it holds the merged recording, or None when the two do
    not overlap or cannot be merged exactly. *clip* is only replaced by a
    result that passed verification; the replay is never touched.
    """
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        return None
    ext = clip.suffix or ".mp4"
    out = clip.with_name(f"{clip.stem}.merging{ext}")
    try:
        plan = await plan_merge(clip, replay, gap=gap, window=window)
        try:
            await write_merge(clip, replay, plan, out)
            await verify_merge(out, replay, plan)
        except MergeError as exc:
            log.info("Merging %s straight from %s did not check out (%s), "
                     "trying with its streams copied out first", replay.name, clip.name, exc)
            await write_merge(clip, replay, plan, out, split_clip=True)
            await verify_merge(out, replay, plan)
    except MergeError as exc:
        log.info("Not merging %s into %s: %s", replay.name, clip.name, exc)
        out.unlink(missing_ok=True)
        return None
    except Exception:
        log.exception("Merging %s into %s failed", replay.name, clip.name)
        out.unlink(missing_ok=True)
        return None
    out.replace(clip)
    log.info("Merged %s into %s: video joins at %.3fs (offset %.6f), audio offsets %s",
             replay.name, clip.name, float(plan.video_cut), float(plan.offset),
             ", ".join(f"{float(o):.6f}" for o, _ in plan.audio))
    return clip
