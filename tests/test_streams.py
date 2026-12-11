"""Streaming copies for remote viewing, and the smaller copy share links serve."""

import asyncio
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

try:
    import _sandbox  # noqa: F401  keeps every store out of the real home
except ModuleNotFoundError:
    from tests import _sandbox  # noqa: F401

from vice.config import Config

try:
    from vice import streams
    from vice.share import ShareServer
except ModuleNotFoundError:
    streams = None
    ShareServer = None

HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _make_clip(path: Path, seconds: int = 5) -> None:
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error",
         "-f", "lavfi", "-i", f"testsrc=size=640x360:rate=30:duration={seconds}",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
         "-c:v", "libx264", "-preset", "ultrafast", "-g", "60", "-c:a", "aac",
         "-shortest", "-y", str(path)],
        check=True,
    )


@unittest.skipUnless(streams is not None and HAVE_FFMPEG, "needs aiohttp and ffmpeg")
class StreamManagerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.clip = root / "Vice_Clip_1.mp4"
        _make_clip(self.clip)
        self.manager = streams.StreamManager(root / "cache")
        self.addAsyncCleanup(self.manager.stop)

    async def test_playlists_exist_before_the_encode_finishes(self) -> None:
        job = await self.manager.ensure("Vice_Clip_1", self.clip)
        master = await self.manager.file_for(job.sid, None, "master.m3u8")
        self.assertIsNotNone(master)
        self.assertIn("v0/full.m3u8", master.read_text())
        playlist = (await self.manager.file_for(job.sid, "v0", "full.m3u8")).read_text()
        # The whole clip is listed up front, so the player sees its length.
        self.assertEqual(playlist.count("#EXTINF"), 3)
        self.assertIn("#EXT-X-ENDLIST", playlist)

    async def test_segments_wait_for_the_encoder_and_all_arrive(self) -> None:
        job = await self.manager.ensure("Vice_Clip_1", self.clip)
        for n in range(job.segment_count):
            seg = await self.manager.file_for(job.sid, "v0", f"seg_{n:05d}.ts")
            self.assertIsNotNone(seg, n)
            self.assertGreater(seg.stat().st_size, 0)
        await job.task
        self.assertTrue(job.done)
        self.assertTrue((job.folder / "done").exists())

    async def test_the_same_clip_reuses_its_stream(self) -> None:
        first = await self.manager.ensure("Vice_Clip_1", self.clip)
        second = await self.manager.ensure("Vice_Clip_1", self.clip)
        self.assertIs(first, second)

    async def test_a_changed_file_gets_a_new_stream(self) -> None:
        first = await self.manager.ensure("Vice_Clip_1", self.clip)
        await first.task
        _make_clip(self.clip, seconds=3)
        second = await self.manager.ensure("Vice_Clip_1", self.clip)
        self.assertNotEqual(first.sid, second.sid)

    async def test_paths_outside_the_stream_are_refused(self) -> None:
        job = await self.manager.ensure("Vice_Clip_1", self.clip)
        for sid, variant, name in ((job.sid, "..", "meta.json"), ("..", None, "master.m3u8"),
                                   (job.sid, None, "../x"), (job.sid, "v0", "/etc/passwd"),
                                   ("nope", None, "master.m3u8")):
            with self.subTest(sid=sid, variant=variant, name=name):
                self.assertIsNone(await self.manager.file_for(sid, variant, name))

    async def test_a_missing_segment_is_not_waited_on_forever(self) -> None:
        job = await self.manager.ensure("Vice_Clip_1", self.clip)
        await job.task
        start = time.monotonic()
        self.assertIsNone(await self.manager.file_for(job.sid, "v0", "seg_09999.ts"))
        self.assertLess(time.monotonic() - start, 2)

    async def test_purge_drops_the_stream(self) -> None:
        job = await self.manager.ensure("Vice_Clip_1", self.clip)
        await job.task
        self.manager.purge_slug("Vice_Clip_1")
        self.assertFalse(job.folder.exists())
        self.assertIsNone(self.manager.job(job.sid))

    async def test_purge_stops_an_encode_in_progress(self) -> None:
        job = await self.manager.ensure("Vice_Clip_1", self.clip)
        self.manager.purge_slug("Vice_Clip_1")
        await asyncio.gather(job.task, return_exceptions=True)
        self.assertFalse(job.folder.exists())

    async def test_the_cache_limit_drops_the_oldest_finished_stream(self) -> None:
        job = await self.manager.ensure("Vice_Clip_1", self.clip)
        await job.task
        self.manager.enforce_cache_limit(limit=1)
        self.assertFalse(job.folder.exists())

    async def test_a_finished_stream_survives_a_restart(self) -> None:
        job = await self.manager.ensure("Vice_Clip_1", self.clip)
        await job.task
        fresh = streams.StreamManager(self.manager.root.parent)
        fresh.clean_unfinished()
        self.assertIsNotNone(await fresh.file_for(job.sid, "v0", "seg_00000.ts"))

    async def test_half_built_streams_are_cleaned_at_start(self) -> None:
        job = await self.manager.ensure("Vice_Clip_1", self.clip)
        job.task.cancel()
        await asyncio.gather(job.task, return_exceptions=True)
        leftover = self.manager.root / "deadbeef"
        leftover.mkdir(parents=True)
        self.manager.clean_unfinished()
        self.assertFalse(leftover.exists())

    async def test_a_small_clip_needs_no_share_copy(self) -> None:
        self.manager.prepare_share_copy("Vice_Clip_1", self.clip)
        await asyncio.gather(*self.manager._share_tasks.values())
        self.assertIsNone(self.manager.share_copy(self.clip))


@unittest.skipUnless(ShareServer is not None and HAVE_FFMPEG, "needs aiohttp and ffmpeg")
class StreamRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        from aiohttp.test_utils import TestClient, TestServer

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.clip = root / "Vice_Clip_1.mp4"
        _make_clip(self.clip)
        cfg = Config()
        cfg.output.directory = str(root)
        self.server = ShareServer(cfg)
        self.server._streams = streams.StreamManager(root / "cache")
        self.addAsyncCleanup(self.server._streams.stop)
        self.server._clips["Vice_Clip_1"] = self.clip
        self.client = TestClient(TestServer(self.server._local_app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def test_the_stream_plays_through_the_api(self) -> None:
        resp = await self.client.post("/api/clips/Vice_Clip_1/stream")
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        self.assertTrue(body["ok"])
        master = await self.client.get(body["url"])
        self.assertEqual(master.status, 200)
        self.assertEqual(master.headers["Content-Type"], "application/vnd.apple.mpegurl")
        base = body["url"].rsplit("/", 1)[0]
        seg = await self.client.get(f"{base}/v0/seg_00000.ts")
        self.assertEqual(seg.status, 200)
        self.assertEqual(seg.headers["Content-Type"], "video/mp2t")
        self.assertGreater(len(await seg.read()), 0)

    async def test_an_unknown_clip_is_404(self) -> None:
        resp = await self.client.post("/api/clips/nope/stream")
        self.assertEqual(resp.status, 404)

    async def test_deleting_the_clip_drops_its_stream(self) -> None:
        body = await (await self.client.post("/api/clips/Vice_Clip_1/stream")).json()
        sid = body["url"].split("/")[2]
        job = self.server._streams.job(sid)
        await job.task
        await self.client.delete("/api/clips/Vice_Clip_1")
        self.assertFalse(job.folder.exists())

    async def test_share_links_serve_the_share_copy_once_it_exists(self) -> None:
        from aiohttp.test_utils import TestClient, TestServer

        public = TestClient(TestServer(self.server._public_app))
        await public.start_server()
        self.addAsyncCleanup(public.close)
        token = self.server.share_url("Vice_Clip_1").rsplit("/c/", 1)[1]
        original = await (await public.get(f"/v/{token}")).read()
        self.assertEqual(len(original), self.clip.stat().st_size)

        manager = self.server._streams
        manager.share_root.mkdir(parents=True, exist_ok=True)
        small = manager.share_root / f"{streams._file_key(self.clip)}.mp4"
        small.write_bytes(b"small copy")
        served = await (await public.get(f"/v/{token}")).read()
        self.assertEqual(served, b"small copy")


if __name__ == "__main__":
    unittest.main()
