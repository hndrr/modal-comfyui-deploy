"""Run with SPLIT_TEST_SCENE_PYTHON pointing to the isolated detector interpreter."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from aiohttp import web

from comfy_split import scenes, storage
from tests.split.support import volume_mocks


@unittest.skipUnless(os.getenv("SPLIT_TEST_SCENE_PYTHON") and shutil.which("ffmpeg") and shutil.which("ffprobe"),
                     "requires ffmpeg and the isolated detector environment")
class SceneTests(unittest.IsolatedAsyncioTestCase):
    async def test_video_frames_only_and_cleanup(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        work = root / "work"
        work.mkdir()
        self.enterContext(patch.dict(storage.MOUNTS, input=str(root)))
        self.enterContext(patch.object(scenes, "PYTHON", Path(os.environ["SPLIT_TEST_SCENE_PYTHON"])))
        self.enterContext(patch.object(tempfile, "tempdir", str(work)))
        control = SimpleNamespace(volumes=volume_mocks())
        video = "color=black:s=128x96:r=24:d=3"
        for name, source in [("black.mp4", video), ("audio.mp4", "sine=duration=1"),
                             ("cuts.mp4", video + r",drawbox=color=white:t=fill:enable=between(t\,1\,1.99)")]:
            subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", source,
                            "-c:v", "mpeg4", str(root / name)], check=True)
        self.assertEqual(await scenes.analyze(control, "cuts.mp4"), (200, {"cuts": [1.0, 2.0]}))
        self.assertEqual(await scenes.analyze(control, "black.mp4"), (200, {"cuts": []}))
        (root / "broken.mp4").write_bytes(b"\0\0\0\x18ftypisom")
        (root / "playlist.mp4").write_bytes(b"#EXTM3U\nfile:///test.mp4")
        for name in ("broken.mp4", "audio.mp4", "playlist.mp4"):
            with self.assertRaises(web.HTTPBadRequest):
                await scenes.analyze(control, name)
        with patch.object(scenes, "TIMEOUT", 0), self.assertRaises(TimeoutError):
            await scenes.analyze(control, "cuts.mp4")
        self.assertTrue((root / "cuts.mp4").is_file())
        self.assertEqual(list(work.iterdir()), [])
