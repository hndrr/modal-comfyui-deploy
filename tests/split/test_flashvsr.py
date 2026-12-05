import asyncio
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests.split.support import remote_mock, volume_mocks

from comfy_split import flashvsr


class FlashVSRInputTests(unittest.TestCase):
    def test_upload_and_reused_h3_output_use_the_same_input_contract(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(flashvsr.storage.MOUNTS, input=root):
            for filename in ("uploads/source.mov", "reused/h3_fl2va.mp4"):
                path = Path(root, filename)
                path.parent.mkdir()
                path.touch()
                model, spec = flashvsr.normalize_request({"filename": filename})
                self.assertEqual(model, "flashvsr")
                self.assertEqual(flashvsr.require_existing_file(Path(root), spec["filename"], "video"), path.resolve())
            for filename in ("../source.mp4", ".mcp-transfers/secret.mp4", "audio.wav", "https://example.org/in.mp4"):
                with self.assertRaises(ValueError):
                    flashvsr.normalize_request({"filename": filename})


    def test_supported_models_and_unknown_model(self):
        for model in flashvsr.NODE_TYPES:
            source = {"filename": "clip.mp4"}
            self.assertEqual(flashvsr.normalize_request({**source, "model": model}), (model, source))
        for model in ("other", None, []):
            with self.assertRaisesRegex(ValueError, "model"):
                flashvsr.normalize_request({"filename": "clip.mp4", "model": model})


class FlashVSRWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_publishes_once_and_interrupts_without_publishing(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                output = root / "output"
                output.mkdir()
                source = output / "h3.mp4"
                source.write_bytes(b"synthetic video")
                spec = {"id": "00000000-0000-4000-8000-000000000001",
                        "flashvsr": {"volume": "output", "filename": source.name}}
                volumes = volume_mocks("input", "output", "data")
                resources = (SimpleNamespace(put=remote_mock()),
                             SimpleNamespace(get_many=remote_mock([{"type": "interrupt"}] if cancel else [])), volumes)
                spawn = asyncio.create_subprocess_exec

                async def render(*args, **kwargs):
                    self.assertEqual(args[-2], str(source.resolve()))
                    code = "import time; time.sleep(60)" if cancel else "import shutil,sys; shutil.copyfile(*sys.argv[1:])"
                    return await spawn(sys.executable, "-c", code, *args[-2:], **kwargs)

                with (patch.object(flashvsr, "modal_resources", return_value=resources),
                      patch.dict(flashvsr.storage.MOUNTS, output=str(output)),
                      patch.multiple(flashvsr.storage, JOBS=root/"jobs", STATE=root/"state", OUTPUT=output),
                      patch.object(flashvsr.asyncio, "create_subprocess_exec", side_effect=render) as child):
                    result = await flashvsr.flashvsr_worker(spec)
                    self.assertEqual(await flashvsr.flashvsr_worker(spec), result)
                    child.assert_called_once()
                if cancel:
                    self.assertEqual(result["status"], "cancelled")
                    volumes["output"].commit.aio.assert_not_awaited()
                else:
                    self.assertEqual(result["status"], "completed")
                    entry = result["history"]["outputs"]["1"]["images"][0]
                    self.assertEqual((output / entry["subfolder"] / entry["filename"]).read_bytes(), source.read_bytes())
                    volumes["output"].commit.aio.assert_awaited_once()


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe") and importlib.util.find_spec("av"),
                     "requires FFmpeg and the FlashVSR worker's PyAV")
class FlashVSRMediaTests(unittest.TestCase):
    def test_exact_size_timestamps_and_original_audio(self):
        run = subprocess.run
        def render(command, **kwargs):
            if "inference.run_stream" in command:
                # Replace just the GPU model. Exercise padding, cropping, encoding and audio muxing.
                padded = command[command.index("--input") + 1]
                rendered = command[command.index("--output") + 1]
                self.assertEqual(command[command.index("--width") + 1], "384")
                return run(["ffmpeg", "-v", "error", "-i", padded, "-vf", "scale=384:256",
                            "-c:v", "libx264", rendered], check=True)
            return run(command, **kwargs)

        def probe(path):
            return json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=width,height:frame=best_effort_timestamp_time", "-of", "json", str(path)]))

        def audio_packets(path):
            return subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a",
                                           "-c", "copy", "-f", "data", "-"])

        for audio in (True, False):
            with self.subTest(audio=audio), tempfile.TemporaryDirectory() as tmp:
                source, output = Path(tmp, "input.mp4"), Path(tmp, "result.mp4")
                command = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=190x122:rate=30000/1001"]
                if audio:
                    command += ["-itsoffset", "0.08", "-f", "lavfi", "-i", "sine=sample_rate=48000", "-c:a", "aac"]
                run([*command, "-t", "0.8", "-vf", "select=not(eq(mod(n\\,4)\\,2))", "-fps_mode", "vfr",
                     "-c:v", "libx264", str(source)], check=True)
                with patch.object(flashvsr.subprocess, "run", side_effect=render):
                    flashvsr.upscale(source, output)
                before, after = probe(source), probe(output)
                self.assertEqual(after["streams"][0]["width"], 380)
                self.assertEqual(after["streams"][0]["height"], 244)
                self.assertEqual([f["best_effort_timestamp_time"] for f in after["frames"]],
                                 [f["best_effort_timestamp_time"] for f in before["frames"]])
                if audio:
                    self.assertEqual(audio_packets(source), audio_packets(output))
                    def timing(path):
                        return subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "a",
                            "-show_entries", "packet=pts_time", "-of", "csv=p=0", str(path)])
                    self.assertEqual(timing(source), timing(output))
                else:
                    self.assertEqual(subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "a",
                        "-show_entries", "stream=index", "-of", "csv=p=0", str(output)]), b"")
