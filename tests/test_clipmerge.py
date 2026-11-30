"""Merging an overlapping replay save into the clip before it.

The fixtures stand in for gpu-screen-recorder: one continuous recording, and
"saves" that are stream copies of parts of it, so the same moment is the
same packets in every file, the way GSR's replays are.
"""

import asyncio
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

try:
    import _sandbox  # noqa: F401  keeps every store out of the real home
except ModuleNotFoundError:
    from tests import _sandbox  # noqa: F401

from vice import clipmerge

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")


def _encoders() -> str:
    if not FFMPEG:
        return ""
    return subprocess.run([FFMPEG, "-hide_banner", "-encoders"],
                          capture_output=True, text=True).stdout


HAVE_CODECS = "libx264" in _encoders() and "libopus" in _encoders()


def _record(path: Path, seconds: float, *, still: bool = False) -> None:
    """A recording with a keyframe every second, two Opus tracks and no
    B-frames, like GSR's. *still* keeps the picture unchanged throughout."""
    video = (f"color=c=gray:size=160x90:rate=30:duration={seconds}" if still
             else f"testsrc2=size=160x90:rate=30:duration={seconds}")
    subprocess.run([
        FFMPEG, "-v", "error", "-y",
        "-f", "lavfi", "-i", video,
        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={seconds}",
        "-f", "lavfi", "-i", f"anoisesrc=r=48000:a=0.1:d={seconds}",
        "-map", "0", "-map", "1", "-map", "2",
        "-c:v", "libx264", "-g", "30", "-bf", "0", "-pix_fmt", "yuv420p",
        "-c:a", "libopus", "-b:a", "64k",
        str(path),
    ], check=True)


def _save(source: Path, out: Path, start: float, end: float) -> None:
    """A stream copy of *source* from about *start* to *end*, starting at a
    keyframe and at zero like a replay."""
    subprocess.run([
        FFMPEG, "-v", "error", "-y", "-ss", f"{start}", "-i", str(source),
        "-t", f"{end - start}", "-map", "0", "-c", "copy",
        "-avoid_negative_ts", "make_zero", str(out),
    ], check=True)


def _frames(path: Path) -> list[str]:
    out = subprocess.run([FFMPEG, "-v", "error", "-i", str(path), "-map", "0:v",
                          "-f", "framemd5", "-"], capture_output=True, text=True).stdout
    return [line.rsplit(",", 1)[-1].strip() for line in out.splitlines() if not line.startswith("#")]


def _duration(path: Path) -> float:
    return asyncio.run(clipmerge._duration(path))


@unittest.skipUnless(FFMPEG and FFPROBE and HAVE_CODECS, "ffmpeg with libx264 and libopus needed")
class MergeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="vice-merge-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def _setup(self, *, still: bool = False):
        source = self.dir / "source.mp4"
        _record(source, 20, still=still)
        clip = self.dir / "clip.mp4"
        replay = self.dir / "replay.mp4"
        # The clip ends at 9 s; the replay holds 4 s to 14 s.
        _save(source, clip, 3, 9)
        _save(source, replay, 4, 14)
        return source, clip, replay

    def test_extends_the_clip_with_only_the_new_part(self) -> None:
        source, clip, replay = self._setup()
        before = _frames(clip)
        result = asyncio.run(clipmerge.merge(clip, replay, gap=5.0, window=6))
        self.assertEqual(result, clip)
        merged = _frames(clip)
        # The clip's own frames come first, then the replay's frames after
        # them, each once.
        self.assertEqual(merged[:len(before) - 30], before[:len(before) - 30])
        replay_frames = _frames(replay)
        self.assertEqual(merged[-len(replay_frames) + 60:], replay_frames[60:])
        self.assertEqual(len(merged), len(set(range(len(merged)))))
        self.assertAlmostEqual(_duration(clip), 14 - 3, delta=0.2)
        self.assertFalse(list(self.dir.glob("*.merging*")), "temp files left behind")
        self.assertTrue(replay.exists(), "the replay is the caller's to delete")

    def test_merged_clip_matches_the_recording_frame_for_frame(self) -> None:
        source, clip, replay = self._setup()
        asyncio.run(clipmerge.merge(clip, replay, gap=5.0, window=6))
        reference = self.dir / "reference.mp4"
        _save(source, reference, 3, 14)
        merged, want = _frames(clip), _frames(reference)
        self.assertEqual(merged, want[:len(merged)])
        self.assertGreaterEqual(len(merged), len(want) - 1)

    def test_clip_grows_past_any_single_replay(self) -> None:
        source = self.dir / "source.mp4"
        _record(source, 24)
        clip = self.dir / "clip.mp4"
        _save(source, clip, 2, 6)
        for start, end in ((3, 9), (6, 12), (9, 15), (12, 18)):
            replay = self.dir / f"replay{end}.mp4"
            _save(source, replay, start, end)
            self.assertIsNotNone(asyncio.run(clipmerge.merge(clip, replay, gap=3.0, window=4)))
        self.assertAlmostEqual(_duration(clip), 16, delta=0.2)

    def test_a_still_picture_is_lined_up_by_the_sound(self) -> None:
        source, clip, replay = self._setup(still=True)
        result = asyncio.run(clipmerge.merge(clip, replay, gap=5.0, window=6))
        self.assertEqual(result, clip)
        self.assertAlmostEqual(_duration(clip), 14 - 3, delta=0.2)

    def test_no_overlap_keeps_both(self) -> None:
        source, clip, replay = self._setup()
        before = clip.read_bytes()
        # Asked for 4 s, but the last clip ended 5 s ago.
        self.assertIsNone(asyncio.run(clipmerge.merge(clip, replay, gap=5.0, window=4)))
        self.assertEqual(clip.read_bytes(), before)

    def test_unrelated_recordings_are_not_merged(self) -> None:
        source, clip, _ = self._setup()
        other = self.dir / "other.mp4"
        _record(other, 10)
        before = clip.read_bytes()
        self.assertIsNone(asyncio.run(clipmerge.merge(clip, other, gap=1.0, window=6)))
        self.assertEqual(clip.read_bytes(), before)

    def test_a_wrong_estimate_is_not_trusted(self) -> None:
        source, clip, replay = self._setup()
        before = clip.read_bytes()
        # The frames match 5 s back, not 2 s back as the signals claim.
        self.assertIsNone(asyncio.run(clipmerge.merge(clip, replay, gap=2.0, window=6)))
        self.assertEqual(clip.read_bytes(), before)

    def test_different_streams_are_not_merged(self) -> None:
        source, clip, replay = self._setup()
        mono = self.dir / "mono.mp4"
        subprocess.run([FFMPEG, "-v", "error", "-y", "-i", str(replay), "-map", "0:v",
                        "-map", "0:a:0", "-c", "copy", str(mono)], check=True)
        self.assertIsNone(asyncio.run(clipmerge.merge(clip, mono, gap=5.0, window=6)))


class FindRunsTests(unittest.TestCase):
    def _pk(self, h: str) -> clipmerge.Packet:
        return clipmerge.Packet(clipmerge.Fraction(0), clipmerge.Fraction(0), False, h)

    def test_every_place_the_run_ends(self) -> None:
        hay = [self._pk(h) for h in "abcabcab"]
        self.assertEqual(clipmerge._find_runs(hay, [self._pk("b"), self._pk("c")]), [2, 5])

    def test_no_match(self) -> None:
        hay = [self._pk(h) for h in "aaaa"]
        self.assertEqual(clipmerge._find_runs(hay, [self._pk("b")]), [])


if __name__ == "__main__":
    unittest.main()
