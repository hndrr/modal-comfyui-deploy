import asyncio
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

from comfy_split import flashvsr, relayvsr, seedvr2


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

        spec = {"id": self.spec["id"], "relayvsr": self.spec["flashvsr"]}
        with patch.object(flashvsr.asyncio, "create_subprocess_exec", side_effect=render) as child:
            result = await relayvsr.relayvsr_worker(spec)
            self.assertEqual(await relayvsr.relayvsr_worker(spec), result)
            child.assert_called_once()
        self.assertEqual(result["status"], "completed")
        marker = json.loads((flashvsr.storage.JOBS / f'{spec["id"]}.started.json').read_text())
        self.assertEqual(marker["device"], "RTX-PRO-6000")
        entry = result["history"]["outputs"]["1"]["images"][0]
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

    async def test_sd_workers_delegate_to_common_worker(self):
        for model, worker in (("relayvsr", relayvsr.relayvsr_worker), ("seedvr2", seedvr2.seedvr2_worker)):
            with self.subTest(model=model), patch.object(flashvsr, "run_worker", return_value={"status": "cancelled"}) as run:
                spec = {"id": self.spec["id"], model: self.spec["flashvsr"]}
                self.assertEqual(await worker(spec), {"status": "cancelled"})
                run.assert_awaited_once_with(spec, model)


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

    def test_sd_frames_preserve_timing_and_close_after_encode(self):
        self.probe.return_value = json.dumps({"streams": [self.stream], "frames": [{"best_effort_timestamp": 125}]})
        target = self.av.open.return_value.__enter__.return_value
        video = target.add_stream.return_value
        for model, module in (("relayvsr", relayvsr), ("seedvr2", seedvr2)):
            with self.subTest(model=model), patch.object(module, "frames") as render:
                packet = SimpleNamespace(duration=None)
                video.encode.side_effect = [[packet], []]
                render.return_value.__iter__.return_value = iter([MagicMock()])
                flashvsr.upscale(self.source, self.output, model)
                render.assert_called_once_with(Path("padded.mp4"), 256, 384)
                render.return_value.close.assert_called_once_with()
                target.add_stream.assert_called_with("libx264", rate=24)
                self.assertEqual(video.codec_context.sample_aspect_ratio, 1)
                self.assertEqual(self.av.VideoFrame.from_ndarray.return_value.pts, 125)
                self.assertEqual(packet.duration, 1000)

    def test_sd_frames_close_on_encode_failure(self):
        self.probe.return_value = json.dumps({"streams": [self.stream], "frames": [{"best_effort_timestamp": 0}]})
        target = self.av.open.return_value.__enter__.return_value
        target.add_stream.side_effect = RuntimeError("encoder unavailable")
        for model, module in (("relayvsr", relayvsr), ("seedvr2", seedvr2)):
            with self.subTest(model=model), patch.object(module, "frames") as render:
                with self.assertRaisesRegex(RuntimeError, "encoder unavailable"):
                    flashvsr.upscale(self.source, self.output, model)
                render.return_value.close.assert_called_once_with()


class SeedVR2FrameTests(unittest.TestCase):
    def test_oversize_frame_fails_before_opening_video(self):
        av = Mock()
        with patch.dict(sys.modules, av=av), self.assertRaisesRegex(ValueError, "FlashVSR"):
            list(seedvr2.frames(Path("padded.mp4"), 8192, 4096))
        av.open.assert_not_called()

    def test_window_tiling_and_frame_order_across_batch_boundaries(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            padded = root / "padded.mp4"
            script = root / "template.dgl"
            script.write_text('window_size = 1\nvae_encode(vae, pixels, rng = rng)\n'
                              'vae_decode(vae, dit_to_vae_latents(vae, latent), dtype = "f32")')
            for width, height, window, batch_size, tiled in ((1024, 512, 9, 162, False),
                                                            (2048, 1536, 5, 25, True),
                                                            (4096, 2048, 1, 10, True)):
                batches = []
                total = batch_size + 2

                def open_video(path):
                    if Path(path) == padded:
                        frames = (SimpleNamespace(to_image=lambda i=i: Image.new("L", (1, 1), i)) for i in range(total))
                    else:
                        self.assertEqual(Path(path).name, "restored.avi")
                        frames = iter(batches[-1])
                    return nullcontext(SimpleNamespace(decode=lambda video: frames))

                def run_cli(command, *, cwd, check):
                    self.assertEqual(Path(command[0]).name, "sd-cli")
                    text = (cwd / command[command.index("--script") + 1]).read_text()
                    self.assertIn(f"window_size = {window}\n", text)
                    self.assertEqual(text.count("tiling = tiling()"), 2 if tiled else 0)
                    indices = []
                    for file in sorted((cwd / "frames").glob("*.png")):
                        with Image.open(file) as image:
                            indices.append(image.getpixel((0, 0)))
                    batches.append(indices)

                with (self.subTest(size=(width, height)), patch.object(seedvr2, "SCRIPT", script),
                      patch.dict(sys.modules, av=SimpleNamespace(open=open_video)),
                      patch.object(seedvr2.subprocess, "run", side_effect=run_cli)):
                    self.assertEqual(list(seedvr2.frames(padded, width, height)), list(range(total)))
                    self.assertEqual([len(batch) for batch in batches], [batch_size, 2])


class RelayVSRFrameTests(unittest.TestCase):
    def test_oversize_is_rejected_before_opening_video(self):
        av = Mock()
        for size in ((16385, 128), (128, 16385), (16384, 16384)):
            with self.subTest(size=size), patch.dict(sys.modules, av=av), self.assertRaises(ValueError):
                next(relayvsr.frames(Path("padded.mp4"), *size))
        av.open.assert_not_called()

    def test_one_cli_run_keeps_the_overlap_once_and_handles_a_short_tail(self):
        import numpy as np

        # At 8192² only five RGB frames fit in one output tensor.
        for count, size, window in ((1, 2, 16), (16, 2, 16), (17, 2, 16), (31, 2, 16), (12, 8192, 5)):
            with self.subTest(count=count, size=size), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                script = root / "template.dgl"
                script.write_text("fn main() { }")
                frames = [SimpleNamespace(to_ndarray=lambda format, i=i: np.full((1, 1, 3), i, np.uint8))
                          for i in range(count)]
                av = SimpleNamespace(open=lambda _: nullcontext(SimpleNamespace(decode=lambda video: iter(frames))),
                                     VideoFrame=SimpleNamespace(from_ndarray=lambda frame, format: frame.item(0)))

                def render(command, *, cwd, check):
                    program = (cwd / command[command.index("--script") + 1]).read_text()
                    for i, start in enumerate(range(0, max(1, count - 1), window - 1)):
                        batch = np.load(cwd / f"input-{i}.npy")
                        self.assertEqual(batch[:, 0, 0, 0].tolist(), list(range(start, min(start + window, count))))
                        self.assertIn(f'save_window("input-{i}.npy", "output-{i}.npy"', program)
                        np.save(cwd / f"output-{i}.npy", batch)

                with (patch.object(relayvsr, "SCRIPT", script), patch.dict(sys.modules, av=av),
                      patch.object(subprocess, "run", side_effect=render) as cli):
                    self.assertEqual(list(relayvsr.frames(root / "padded.mp4", size, size)), list(range(count)))
                    cli.assert_called_once()
                    self.assertFalse(cli.call_args.kwargs["cwd"].exists())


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
