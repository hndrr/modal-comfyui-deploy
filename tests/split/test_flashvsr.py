import asyncio
import ctypes as ct
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from tests.split.support import remote_mock, volume_mocks

from comfy_split import flashvsr, relayvsr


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


    def test_scale_is_opt_in_and_x4_requires_relayvsr(self):
        args = {"filename": "clip.mp4", "model": "relayvsr"}
        self.assertEqual(flashvsr.normalize_request(args), flashvsr.normalize_request({**args, "scale": 2}))
        self.assertEqual(flashvsr.normalize_request({**args, "scale": 4})[1]["scale"], 4)
        for model, scale in (("flashvsr", 4), ("relayvsr", True), ("relayvsr", "4"), ("relayvsr", 3)):
            with self.assertRaisesRegex(ValueError, "scale"):
                flashvsr.normalize_request({**args, "model": model, "scale": scale})

    def test_source_job_and_index_validation(self):
        job_id = "f3c01c1a-4883-480e-9611-ebdd118e7055"
        source = {"source_prompt_id": job_id}
        self.assertEqual(flashvsr.normalize_request(source), ("flashvsr", {**source, "output_index": 0}))
        for body in ({}, {**source, "filename": "input.mp4"}, {**source, "output_index": -1},
                     {**source, "output_index": True}, {"source_prompt_id": "invalid"}):
            with self.subTest(body=body), self.assertRaises(ValueError):
                flashvsr.normalize_request(body)

    def test_only_completed_video_outputs_can_be_reused(self):
        args = {"source_prompt_id": "source", "output_index": 0}
        for jobs in ({}, *({"source": {"status": status}} for status in ("running", "failed", "cancelled"))):
            with self.subTest(jobs=jobs), self.assertRaisesRegex(ValueError, "completed video job"):
                flashvsr.resolve_output(args, jobs)
        files = [{"type": "output", "filename": name} for name in ("still.png", "sound.wav", "clip.mp4")]
        jobs = {"source": {"status": "completed", "history": {"outputs": {"1": {"files": files}}}}}
        for index in (0, 1, 3):
            with self.subTest(index=index), self.assertRaisesRegex(ValueError, "video output_index"):
                flashvsr.resolve_output({**args, "output_index": index}, jobs)


class FlashVSRWorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = root / "output"
        self.output.mkdir()
        self.source = self.output / "h3.mp4"
        self.source.write_bytes(b"synthetic video")
        self.spec = {"id": "00000000-0000-4000-8000-000000000001",
                     "flashvsr": {"volume": "output", "filename": self.source.name}}
        self.volumes = volume_mocks("input", "output", "data")
        self.messages = remote_mock([])
        resources = (SimpleNamespace(put=remote_mock()), SimpleNamespace(get_many=self.messages), self.volumes)
        self.enterContext(patch.object(flashvsr, "modal_resources", return_value=resources))
        self.enterContext(patch.dict(flashvsr.storage.MOUNTS, output=str(self.output)))
        self.enterContext(patch.multiple(flashvsr.storage, JOBS=root/"jobs", STATE=root/"state", OUTPUT=self.output))

    async def test_relay_publishes_mp4_to_output_volume_once(self):
        spawn = asyncio.create_subprocess_exec

        async def render(*args, **kwargs):
            self.assertEqual(args[-2], str(self.source.resolve()))
            return await spawn(sys.executable, "-c", "import shutil,sys; shutil.copyfile(*sys.argv[1:])",
                               *args[-2:], **kwargs)

        spec = {"id": self.spec["id"], "relayvsr": {**self.spec["flashvsr"], "scale": 4}}
        with patch.object(flashvsr.asyncio, "create_subprocess_exec", side_effect=render) as child:
            result = await relayvsr.relayvsr_worker(spec)
            self.assertEqual(await relayvsr.relayvsr_worker(spec), result)
            child.assert_called_once()
        self.assertEqual(result["status"], "completed")
        marker = json.loads((flashvsr.storage.JOBS / f'{spec["id"]}.started.json').read_text())
        self.assertEqual(marker["device"], "L40S")
        entry = result["history"]["outputs"]["1"]["images"][0]
        self.assertTrue(entry["filename"].endswith("_upscaled_4x.mp4"))
        self.assertEqual((self.output / entry["subfolder"] / entry["filename"]).read_bytes(), self.source.read_bytes())
        self.volumes["output"].commit.aio.assert_awaited_once()

    async def test_cancel_reaps_child_even_if_process_group_already_exited(self):
        self.messages.aio.return_value = [{"type": "interrupt"}]
        child = SimpleNamespace(returncode=None, pid=42, wait=AsyncMock(return_value=0))
        with (patch.object(asyncio, "create_subprocess_exec", return_value=child),
              patch.object(flashvsr.os, "killpg", side_effect=ProcessLookupError) as kill):
            result = await flashvsr.flashvsr_worker(self.spec)
        self.assertEqual(result["status"], "cancelled")
        kill.assert_called_once_with(child.pid, flashvsr.signal.SIGKILL)
        child.wait.assert_awaited_once()
        self.volumes["output"].commit.aio.assert_not_awaited()

    async def test_deadline_records_failure_and_reaps_running_child(self):
        child = await asyncio.create_subprocess_exec(sys.executable, "-c", "import time; time.sleep(10)",
                                                     start_new_session=True)
        with (patch.dict(flashvsr.os.environ, SPLIT_GENERATION_TIMEOUT="0"),
              patch.object(asyncio, "create_subprocess_exec", return_value=child)):
            result = await flashvsr.flashvsr_worker(self.spec)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], "Upscale timed out after 0s")
        self.assertEqual(await flashvsr.flashvsr_worker(self.spec), result)
        self.assertEqual(child.returncode, -flashvsr.signal.SIGKILL)
        self.volumes["output"].commit.aio.assert_not_awaited()

    async def test_nonzero_exit_records_failure_without_publishing(self):
        async def render(*args, stderr, **kwargs):
            stderr.write(b"invalid video")
            return SimpleNamespace(returncode=2, wait=AsyncMock(return_value=2))

        with patch.object(asyncio, "create_subprocess_exec", side_effect=render) as child:
            result = await flashvsr.flashvsr_worker(self.spec)
            self.assertEqual(await flashvsr.flashvsr_worker(self.spec), result)
            child.assert_awaited_once()
        self.assertEqual((result["status"], result["error"]), ("failed", "invalid video"))
        self.volumes["output"].commit.aio.assert_not_awaited()

    async def test_started_or_retired_job_is_not_rendered_again(self):
        job_id = self.spec["id"]
        flashvsr.write_json(flashvsr.storage.JOBS / f"{job_id}.started.json", {"id": job_id})
        with patch.object(asyncio, "create_subprocess_exec") as child:
            result = await flashvsr.flashvsr_worker(self.spec)
            self.assertEqual(result["status"], "unknown")
            flashvsr.write_json(flashvsr.storage.STATE / "controller.json",
                                {"retired_jobs": {job_id: {"status": "completed"}}})
            result = await flashvsr.flashvsr_worker(self.spec)
            self.assertEqual(result, {"status": "completed", "history_expired": True})
            child.assert_not_awaited()


class UpscaleMetadataTests(unittest.TestCase):
    def setUp(self):
        self.stream = {"width": 160, "height": 120, "time_base": "1/24000", "avg_frame_rate": "0/1",
                       "sample_aspect_ratio": "0:0", "side_data_list": [{"rotation": 90}]}
        self.source, self.output = Path("input.mp4"), Path("output.mp4")
        self.av = MagicMock()
        self.enterContext(patch.dict(sys.modules, av=self.av))
        self.probe = self.enterContext(patch.object(flashvsr.subprocess, "check_output"))
        self.run = self.enterContext(patch.object(flashvsr.subprocess, "run", return_value=SimpleNamespace(returncode=0)))

    def test_unusable_timestamps_are_rejected_before_inference(self):
        for times in ((0, None), (0, 0), (2, 1)):
            frames = [{} if t is None else {"best_effort_timestamp": t} for t in times]
            self.probe.return_value = json.dumps({"streams": [self.stream], "frames": frames})
            with self.subTest(times=times), self.assertRaisesRegex(ValueError, "frame timestamp"):
                flashvsr.upscale(self.source, self.output)
            self.run.assert_not_called()

    def test_relayvsr_frames_preserve_timing_and_close_after_encode(self):
        self.probe.return_value = json.dumps({"streams": [self.stream], "frames": [{"best_effort_timestamp": 125}]})
        target = self.av.open.return_value.__enter__.return_value
        video = target.add_stream.return_value
        with patch.object(relayvsr, "frames") as render:
            packet = SimpleNamespace(duration=None)
            video.encode.side_effect = [[packet], []]
            render.return_value.__iter__.return_value = iter([MagicMock()])
            flashvsr.upscale(self.source, self.output, "relayvsr")
            render.assert_called_once_with(Path("padded.mp4"), 256, 384, 2)
            render.return_value.close.assert_called_once_with()
            target.add_stream.assert_called_with("libx264", rate=24)
            self.assertEqual(video.codec_context.sample_aspect_ratio, 1)
            self.assertEqual(self.av.VideoFrame.from_ndarray.return_value.pts, 125)
            self.assertEqual(packet.duration, 1000)

    def test_relayvsr_frames_close_on_encode_failure(self):
        self.probe.return_value = json.dumps({"streams": [self.stream], "frames": [{"best_effort_timestamp": 0}]})
        target = self.av.open.return_value.__enter__.return_value
        target.add_stream.side_effect = RuntimeError("encoder unavailable")
        with patch.object(relayvsr, "frames") as render:
            with self.assertRaisesRegex(RuntimeError, "encoder unavailable"):
                flashvsr.upscale(self.source, self.output, "relayvsr")
            render.return_value.close.assert_called_once_with()


class RelayVSRFrameTests(unittest.TestCase):
    def test_oversize_is_rejected_before_opening_video(self):
        av = Mock()
        for size in ((16385, 128), (128, 16385), (16384, 16384)):
            with self.subTest(size=size), patch.dict(sys.modules, av=av), self.assertRaises(ValueError):
                next(relayvsr.frames(Path("padded.mp4"), *size))
        av.open.assert_not_called()

    def test_one_engine_keeps_the_overlap_once_and_handles_a_short_tail(self):
        import numpy as np

        # Use tiny numbered frames and vary the output size used to budget each window.
        for count, size, spans in ((1, 128, [(0, 1)]), (73, 1664, [(0, 73)]), (16, 4096, [(0, 16)]),
                                   (17, 4096, [(0, 16), (15, 17)]), (31, 4096, [(0, 16), (15, 31)]),
                                   (12, 8192, [(0, 5), (4, 9), (8, 12)])):
            with self.subTest(count=count, size=size):
                frames = [SimpleNamespace(to_ndarray=lambda format, i=i: np.full((1, 1, 3), i, np.uint8))
                          for i in range(count)]
                av = SimpleNamespace(open=lambda _: nullcontext(SimpleNamespace(decode=lambda video: iter(frames))),
                                     VideoFrame=SimpleNamespace(from_ndarray=lambda frame, format: frame.item(0)))
                lib = Mock()
                batches = []

                def render(engine, rgb, n, h, w, scale):
                    batches.append(rgb[:, 0, 0, 0].tolist())
                    output = np.repeat(np.repeat(rgb, scale, axis=1), scale, axis=2)
                    return output.ctypes.data_as(ct.POINTER(ct.c_uint8))

                lib.relayvsr_render.side_effect = render
                with patch.dict(sys.modules, av=av), patch.object(ct, "CDLL", return_value=lib):
                    self.assertEqual(list(relayvsr.frames(Path("padded.mp4"), size, size, 4)), list(range(count)))
                self.assertIn(b":x4:vae=", lib.tela_open.call_args.args[0][1])
                self.assertEqual(batches, [list(range(start, end)) for start, end in spans])
                lib.tela_open.assert_called_once()
                lib.tela_close.assert_called_once_with(lib.tela_open.return_value)

    def test_tela_render_error_releases_engine(self):
        import numpy as np

        lib = Mock()
        lib.relayvsr_render.return_value = None
        lib.tela_error.return_value = b"render failed"
        av = MagicMock()
        av.open.return_value.__enter__.return_value.decode.return_value = [av.frame]
        av.frame.to_ndarray.return_value = np.zeros((64, 64, 3), np.uint8)
        with (patch.dict(sys.modules, av=av), patch.object(ct, "CDLL", return_value=lib),
              self.assertRaisesRegex(RuntimeError, "render failed")):
            next(relayvsr.frames(Path("padded.mp4"), 128, 128))
        lib.tela_close.assert_called_once_with(lib.tela_open.return_value)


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
                self.assertEqual(command[command.index("--attn-kernel") + 1], "triton_block_sparse")
                return run(["ffmpeg", "-v", "error", "-i", padded, "-vf", "scale=384:256",
                            "-c:v", "libx264", rendered], check=True)
            return run(command, **kwargs)

        def probe(path):
            return json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=width,height:frame=best_effort_timestamp_time", "-of", "json", str(path)]))

        def audio_packets(path):
            return subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a",
                                           "-c", "copy", "-f", "data", "-"])

        def relay_frames(padded, width, height, scale):
            import av
            with av.open(str(padded)) as video:
                for frame in video.decode(video=0):
                    yield frame.reformat(width=width, height=height, format="rgb24")

        for model, scale, audio in (("flashvsr", 2, True), ("flashvsr", 2, False),
                                    ("relayvsr", 2, True), ("relayvsr", 4, True)):
            with self.subTest(model=model, scale=scale, audio=audio), tempfile.TemporaryDirectory() as tmp:
                source, output = Path(tmp, "input.mp4"), Path(tmp, "result.mp4")
                command = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=190x122:rate=30000/1001"]
                if audio:
                    command += ["-itsoffset", "0.08", "-f", "lavfi", "-i", "sine=sample_rate=48000", "-c:a", "aac"]
                run([*command, "-t", "0.8", "-vf", "select=not(eq(mod(n\\,4)\\,2))", "-fps_mode", "vfr",
                     "-c:v", "libx264", str(source)], check=True)
                with (patch.object(flashvsr.subprocess, "run", side_effect=render),
                      patch.object(relayvsr, "frames", relay_frames)):
                    flashvsr.upscale(source, output, model, scale)
                before, after = probe(source), probe(output)
                self.assertEqual(after["streams"][0]["width"], 190 * scale)
                self.assertEqual(after["streams"][0]["height"], 122 * scale)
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
