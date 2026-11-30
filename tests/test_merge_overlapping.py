"""When the GSR recorder merges a save into the clip before it, and the
notification sound's output device."""

import asyncio
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    import _sandbox  # noqa: F401  keeps every store out of the real home
except ModuleNotFoundError:
    from tests import _sandbox  # noqa: F401

from vice import audio, recorder
from vice.config import Config, OutputConfig, RecordingConfig


class MergeIntoLastClipTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="vice-merge-rec-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        rc = RecordingConfig(merge_overlapping_clips=True)
        self.rec = recorder.GSRRecorder(Config(recording=rc, output=OutputConfig(directory=str(self.dir))))
        self.clip = self.dir / "Vice_Clip_1.mp4"
        self.clip.write_bytes(b"clip")
        self.replay = self.dir / "Replay_2026.mp4"
        self.replay.write_bytes(b"replay")
        self.extended: list[tuple[Path, float]] = []
        self.rec.on_clip_extended(lambda p, d: self.extended.append((p, d)))

    async def _remember(self, signal_at: float = 100.0, duration: float = 30.0) -> None:
        with mock.patch.object(recorder, "_get_duration", mock.AsyncMock(return_value=duration)):
            await self.rec._remember_clip(self.clip, signal_at)

    async def _merge(self, signal_at: float, window: int = 30, result="clip"):
        async def fake_merge(clip, replay, *, gap, window):
            self.merge_args = (clip, replay, gap, window)
            if result == "clip":
                clip.write_bytes(b"clip+more")
                return clip
            return None
        self.merge_args = None
        with mock.patch.object(recorder.clipmerge, "merge", side_effect=fake_merge), \
             mock.patch.object(recorder, "_get_duration", mock.AsyncMock(return_value=40.0)):
            return await self.rec._merge_into_last_clip(self.replay, window, signal_at)

    async def test_an_overlapping_save_extends_the_last_clip(self) -> None:
        await self._remember(signal_at=100.0)
        got = await self._merge(signal_at=110.0)
        self.assertEqual(got, self.clip)
        self.assertEqual(self.merge_args, (self.clip, self.replay, 10.0, 30))
        self.assertFalse(self.replay.exists())
        self.assertEqual(self.extended, [(self.clip, 30.0)])
        # The next save lines up against the merged clip.
        self.assertEqual(self.rec._last_clip.signal_at, 110.0)
        self.assertEqual(self.rec._last_clip.duration, 40.0)

    async def test_a_save_after_the_last_clip_ended_is_its_own_clip(self) -> None:
        await self._remember(signal_at=100.0)
        self.assertIsNone(await self._merge(signal_at=131.0))
        self.assertIsNone(self.merge_args)
        self.assertTrue(self.replay.exists())

    async def test_touching_clips_still_merge(self) -> None:
        await self._remember(signal_at=100.0)
        self.assertEqual(await self._merge(signal_at=130.0), self.clip)

    async def test_off_by_default(self) -> None:
        self.rec.cfg.recording.merge_overlapping_clips = False
        await self._remember()
        self.assertIsNone(self.rec._last_clip)
        self.assertIsNone(await self._merge(signal_at=101.0))

    async def test_not_while_clips_are_re_encoded(self) -> None:
        await self._remember()
        self.rec.cfg.recording.apply_watermark = True
        self.assertIsNone(await self._merge(signal_at=101.0))
        self.assertIsNone(self.merge_args)

    async def test_a_clip_changed_since_saving_is_left_alone(self) -> None:
        await self._remember()
        self.clip.write_bytes(b"trimmed in the UI")
        self.assertIsNone(await self._merge(signal_at=101.0))
        self.assertIsNone(self.merge_args)
        self.assertIsNone(self.rec._last_clip)

    async def test_a_deleted_clip_is_forgotten(self) -> None:
        await self._remember()
        self.clip.unlink()
        self.assertIsNone(await self._merge(signal_at=101.0))
        self.assertIsNone(self.rec._last_clip)

    async def test_not_while_the_ui_is_editing_the_clip(self) -> None:
        await self._remember()
        self.rec.clip_busy_cb = lambda p: p == self.clip
        self.assertIsNone(await self._merge(signal_at=101.0))
        self.assertIsNone(self.merge_args)

    async def test_a_failed_merge_saves_normally(self) -> None:
        await self._remember()
        self.assertIsNone(await self._merge(signal_at=101.0, result=None))
        self.assertTrue(self.replay.exists())
        self.assertEqual(self.extended, [])

    def test_merging_never_restarts_the_recorder(self) -> None:
        from vice.main import ViceDaemon
        daemon = ViceDaemon.__new__(ViceDaemon)
        daemon.cfg = Config()
        before = ViceDaemon._recording_signature(daemon)
        daemon.cfg.recording.merge_overlapping_clips = True
        self.assertEqual(ViceDaemon._recording_signature(daemon), before)


class PendingPressTests(unittest.IsolatedAsyncioTestCase):
    async def _daemon(self, merging: bool):
        from vice.main import ViceDaemon
        daemon = ViceDaemon.__new__(ViceDaemon)
        daemon.cfg = Config()
        daemon.cfg.recording.merge_overlapping_clips = merging
        daemon._session_active = False
        daemon._clip_task = None
        daemon._clip_pending = None
        self.release = asyncio.Event()
        self.saves: list = []

        async def save(duration=None):
            self.saves.append(duration)
            if len(self.saves) == 1:
                await self.release.wait()
        daemon._save_clip = save
        return daemon

    async def _press_during_save(self, merging: bool) -> list:
        daemon = await self._daemon(merging)
        await daemon._handle_clip_hotkey(None)
        await asyncio.sleep(0)
        await daemon._handle_clip_hotkey(45)
        await daemon._handle_clip_hotkey(60)
        self.release.set()
        for _ in range(5):
            await asyncio.sleep(0)
        return self.saves

    async def test_a_press_during_a_merge_saves_again_after_it(self) -> None:
        self.assertEqual(await self._press_during_save(True), [None, 60])

    async def test_without_merging_it_is_ignored_as_before(self) -> None:
        self.assertEqual(await self._press_during_save(False), [None])


class SoundDeviceTests(unittest.IsolatedAsyncioTestCase):
    def tearDown(self) -> None:
        audio.set_output_device("")

    async def _env_for_player(self) -> dict | None:
        seen = {}

        async def spawn(*cmd, **kwargs):
            seen["env"] = kwargs.get("env")
            proc = mock.Mock(returncode=0)
            proc.communicate = mock.AsyncMock(return_value=(b"", b""))
            return proc
        with mock.patch.object(asyncio, "create_subprocess_exec", spawn):
            await audio._run_player("/usr/bin/paplay", Path("/tmp/x.wav"))
        return seen["env"]

    async def test_default_output_leaves_the_environment_alone(self) -> None:
        audio.set_output_device("")
        self.assertIsNone(await self._env_for_player())

    async def test_a_chosen_output_is_passed_to_the_player(self) -> None:
        audio.set_output_device("  alsa_output.headphones  ")
        env = await self._env_for_player()
        self.assertEqual(env["PULSE_SINK"], "alsa_output.headphones")
        self.assertEqual(env.get("PATH"), os.environ.get("PATH"))


if __name__ == "__main__":
    unittest.main()
