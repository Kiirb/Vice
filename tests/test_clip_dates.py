import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

try:
    import _sandbox  # noqa: F401  keeps every store out of the real home
except ImportError:
    from tests import _sandbox  # noqa: F401

from vice.config import Config, OutputConfig

try:
    from vice.share import ShareServer, name_date
except ImportError:  # aiohttp missing
    ShareServer = None


@unittest.skipIf(ShareServer is None, "aiohttp not installed")
class NameDateTests(unittest.TestCase):
    def test_recorder_filename_styles(self) -> None:
        cases = {
            "Among-Us__2025-08-15__21-58-04": datetime(2025, 8, 15, 21, 58, 4),
            "Among-Us__2025-08-15__22-52-58_trim": datetime(2025, 8, 15, 22, 52, 58),
            "Replay_2026-08-07_20-18-03": datetime(2026, 8, 7, 20, 18, 3),
            "2026-08-03_2235": datetime(2026, 8, 3, 22, 35),
            "Overwatch-2_2026-11-29_1807": datetime(2026, 11, 29, 18, 7),
            "vice_20260803_223512": datetime(2026, 8, 3, 22, 35, 12),
        }
        for stem, expected in cases.items():
            with self.subTest(stem=stem):
                self.assertEqual(name_date(stem), expected)

    def test_names_without_a_real_date(self) -> None:
        for stem in ("Vice_Clip_4_Overwatch-2", "2026-13-40__25-00-00", "clip 12345678_123456789"):
            with self.subTest(stem=stem):
                self.assertIsNone(name_date(stem))


@unittest.skipIf(ShareServer is None, "aiohttp not installed")
class ClipTimeTests(unittest.TestCase):
    def _clip(self, tmp: str, name: str, mtime: datetime) -> Path:
        path = Path(tmp) / name
        path.write_bytes(b"x")
        os.utime(path, (mtime.timestamp(), mtime.timestamp()))
        return path

    def test_setting_picks_the_name_or_the_modified_date(self) -> None:
        touched = datetime(2026, 4, 6, 12, 0, 0)
        with tempfile.TemporaryDirectory() as tmp:
            clip = self._clip(tmp, "Fortnite__2024-12-18__21-50-03.mp4", touched)
            unnamed = self._clip(tmp, "Vice_Clip_4.mp4", touched)

            server = ShareServer(Config(output=OutputConfig(directory=tmp)))
            self.assertTrue(server.cfg.output.date_from_filename)
            self.assertEqual(server._clip_time(clip), datetime(2024, 12, 18, 21, 50, 3))
            self.assertEqual(server._clip_time(unnamed), touched)

            server.cfg.output.date_from_filename = False
            self.assertEqual(server._clip_time(clip), touched)

    def test_clip_json_reports_the_chosen_date(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clip = self._clip(tmp, "Replay_2026-08-07_20-18-03.mp4", datetime(2026, 9, 1))
            server = ShareServer(Config(output=OutputConfig(directory=tmp)))
            info = server._clip_json(clip.stem, clip, {})
            self.assertEqual(info["created_at"], "2026-08-07T20:18:03")


if __name__ == "__main__":
    unittest.main()
