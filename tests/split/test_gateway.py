import asyncio
import json
import os
import signal
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import ClientConnectionError, ClientResponseError, ClientSession, web
from aiohttp.test_utils import TestClient, TestServer

from comfy_split import gpu, remote_mcp
from comfy_split.config import Settings
from comfy_split.extension_sources import EXTENSIONS, INTEGRATIONS
from comfy_split.gateway import Controller, api_path
from comfy_split.state import Journal, job_history
from tests.split.support import remote_mock, volume_mocks

ADAPTER = next(iter(INTEGRATIONS.values()))


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_versioned_control_api_preserves_old_clients(self):
        self.worker.get_current_stats = remote_mock(SimpleNamespace(num_total_runners=0))
        for path in ("/modal-control/v1/status", "/split/status"):
            response = await self.client.get(path)
            self.assertEqual(response.status, 200)
            state = await response.json()
            self.assertEqual(state["api_version"], 1)
            self.assertEqual(state["gpu"]["containers"], 0)
            self.assertTrue(state["can_pause_ui"])
        response = await self.client.get("/extensions")
        self.assertNotIn("/split.js", await response.json())
        self.worker.spawn.aio.assert_not_awaited()

    async def test_ui_cannot_pause_during_work_or_legacy_mode(self):
        async def can_pause():
            response = await self.client.get("/modal-control/v1/status")
            return (await response.json())["can_pause_ui"]

        job = self.control.journal.enqueue({"prompt": {"1": {}}})
        for status in ("queued", "dispatching", "running"):
            job["status"] = status
            self.assertFalse(await can_pause(), status)
        job["status"] = "completed"
        self.control.cpu_pinned = True
        self.assertFalse(await can_pause())
        self.control.cpu_pinned = False
        self.assertTrue(await can_pause())
        self.control.journal.data["mode"] = "legacy"
        self.assertFalse(await can_pause())

    async def test_gpu_display_reads_metadata_without_invoking_worker(self):
        self.worker.get_current_stats = remote_mock(SimpleNamespace(num_total_runners=0))
        states = await asyncio.gather(*[self.control.gpu_status() for _ in range(10)])
        self.assertTrue(all(s["phase"] == "stopped" and s["containers"] == 0 for s in states))
        self.worker.get_current_stats.aio.assert_awaited_once()
        self.worker.spawn.aio.assert_not_awaited()
        self.control.gpu_stats_expiry = 0
        self.worker.get_current_stats.aio.return_value = SimpleNamespace(num_total_runners=1)
        self.assertEqual((await self.control.gpu_status())["phase"], "stopping")
        self.control.journal.data["mode"] = "legacy"
        self.assertEqual((await self.control.gpu_status())["phase"], "legacy")
        self.control.gpu_stats_expiry = 0
        self.worker.get_current_stats.aio.side_effect = RuntimeError("unavailable")
        with self.assertLogs("comfy_split.gateway", level="WARNING"):
            failed = await self.control.gpu_status()
        self.assertEqual(failed["phase"], "unknown")
        self.assertIsNone(failed["containers"])
        self.assertIsNone(failed["checked_at"])

    async def test_definition_failure_is_retryable_before_either_gpu_mode(self):
        body = {"prompt": {"1": {"class_type": "Test", "inputs": {}}}}
        for error in (ClientConnectionError("restarting"),
                      ClientResponseError(None, (), status=503), asyncio.TimeoutError()):
            with patch.object(self.control, "objects", AsyncMock(side_effect=error)):
                response = await self.client.post("/api/prompt", json={**body, "gpu": "L40S"})
                self.assertEqual(response.status, 503)
                count = len(self.control.journal.data["jobs"])
                response = await self.client.post("/api/prompt", json=body)
                self.assertEqual(response.status, 503)
                self.assertEqual(len(self.control.journal.data["jobs"]), count)

    async def test_cpu_job_skips_gpu_wait_and_is_not_counted_as_gpu_work(self):
        cpu = SimpleNamespace(spawn=remote_mock(SimpleNamespace(object_id="fc-cpu")),
                              get_current_stats=remote_mock(SimpleNamespace(num_total_runners=1, backlog=0)))
        self.control.cpu_worker = cpu
        self.worker.get_current_stats.aio.return_value = SimpleNamespace(num_total_runners=1, backlog=0)
        job = self.control.journal.enqueue({"prompt": {"1": {"class_type": "Test", "inputs": {}}}})
        job.update(gpu="CPU", gpu_reason="test")
        await self.control.spawn(job, "generate")
        cpu.spawn.aio.assert_awaited_once()
        self.worker.spawn.aio.assert_not_awaited()
        self.worker.get_current_stats.aio.assert_not_awaited()
        self.assertEqual(job["call_id"], "fc-cpu")
        self.assertEqual((await self.control.gpu_status())["phase"], "stopping")
        self.worker.get_current_stats.aio.return_value = SimpleNamespace(num_total_runners=0, backlog=0)
        self.control.gpu_stats_expiry = 0
        status = await self.control.gpu_status()
        self.assertEqual(status["containers"], 0)
        self.assertEqual(status["phase"], "stopped")
        self.assertEqual(status["latest_selection"]["gpu"], "CPU")
        cpu.get_current_stats.aio.assert_not_awaited()

    async def asyncSetUp(self):
        self.enterContext(patch.dict("os.environ", Settings().environment()))
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.worker = SimpleNamespace(spawn=remote_mock(SimpleNamespace(object_id="fc-test")),
            get_current_stats=remote_mock(SimpleNamespace(num_total_runners=0, backlog=0)))
        self.events = SimpleNamespace(get_many=remote_mock([]))
        self.commands = SimpleNamespace(put=remote_mock())
        self.volumes = volume_mocks()
        async def missing_file(_):
            raise FileNotFoundError
            yield b""
        self.volumes["data"].read_file = SimpleNamespace(aio=missing_file)
        self.control = Controller(self.worker, self.events, self.commands, self.volumes,
                                  Path(self.temp.name))

        async def cpu_handler(request):
            if request.path == "/ws":
                socket = web.WebSocketResponse()
                await socket.prepare(request)
                await socket.send_json({"type": "status", "data": {"sid": "upstream"}})
                async for message in socket:
                    await socket.send_str(message.data)
                return socket
            if request.path.startswith("/object_info"):
                definitions = {"Test": {"input": {}}, "SaveImage": {"input": {}},
                               "CustomOptions": {"input": {"optional": {"python_code": ["STRING"]}}}}
                if request.path.startswith("/object_info/"):
                    name = request.path.removeprefix("/object_info/")
                    return web.json_response({name: definitions[name]} if name in definitions else {})
                return web.json_response(definitions)
            if request.path == "/extensions":
                return web.json_response([])
            if request.path == "/_split/jobs":
                self.job_snapshot = await request.json()
                return web.json_response({"jobs": [], "pagination": {"total": 0}})
            reserved = [route for source in EXTENSIONS.values() for route in source["guarded_routes"]]
            # Native ComfyUI has no extension APIs. Adapter routes, however,
            # must be blocked by the gateway even if the upstream returns 200.
            if request.path in reserved:
                raise web.HTTPNotFound()
            return web.json_response({"cpu": True})

        cpu_app = web.Application()
        cpu_app.router.add_route("*", "/{path:.*}", cpu_handler)
        self.cpu_server = TestServer(cpu_app)
        self.addAsyncCleanup(self.cpu_server.close)
        await self.cpu_server.start_server()
        self.control.cpu = SimpleNamespace(url=str(self.cpu_server.make_url("/"))[:-1],
                                           stop=AsyncMock(), start=AsyncMock(), archive_temp=Mock(), prefetch_sources={})
        self.control.client = ClientSession(auto_decompress=False)
        self.addAsyncCleanup(self.control.client.close)
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self.control.handle)
        self.client = TestClient(TestServer(app))
        self.addAsyncCleanup(self.client.close)
        await self.client.start_server()

    async def test_stems_preflight_retry_dispatch_and_archived_outputs(self):
        from comfy_split import stems, storage, studio
        root = Path(self.temp.name)
        self.enterContext(patch.dict(storage.MOUNTS, models=str(root), input=str(root), output=str(root)))
        self.enterContext(patch.object(storage, "TEMP_ARCHIVE", root / ".split-temp"))
        path = "/_remote_mcp/stems"
        headers = {"X-Modal-Execution-Mode": "split", "X-Split-Remote-Tool": "1", "Idempotency-Key": "remote-mcp:parts"}
        args = {"filename": "input.wav"}
        self.assertEqual((await self.client.post(path, json=args)).status, 403)
        self.assertEqual((await self.client.post(path, headers=headers, json=args)).status, 409)
        model = root / "audio.cpp" / Path(stems.WEIGHTS["bs_roformer"]).name
        model.parent.mkdir()
        model.write_bytes(b"GGUFfixture")
        for invalid in (args, {"filename": "../bad.wav"}, {"filename": "a.mp4"},
                        {**args, "model": "yue2"}, {**args, "gpu": "A100"},
                        {**args, "source_prompt_id": "invalid"}):
            self.assertEqual((await self.client.post(path, headers=headers, json=invalid)).status, 409)
        self.assertFalse(self.control.journal.data["jobs"])

        def convert(folder, name, target):
            target.write_bytes(b"prepared")
            return 44100

        conversion = self.enterContext(patch.object(stems, "convert", side_effect=convert))
        response = await self.client.post(path, headers=headers, json=args)
        self.assertEqual(response.status, 200, await response.text())
        key = (await response.json())["prompt_id"]
        journal = self.control.journal
        job = journal.data["jobs"][key]
        dedicated = SimpleNamespace(spawn=remote_mock(SimpleNamespace(object_id="fc-stems")))
        self.control.music_workers["L4"] = dedicated
        await self.control.spawn(job, "generate")
        spec = dedicated.spawn.aio.await_args.args[0]
        self.assertEqual(spec["backend"], "stems")
        self.assertEqual((storage.TEMP_ARCHIVE / "stems" / spec["stems"]["wav"]).read_bytes(), b"prepared")
        self.worker.spawn.aio.assert_not_awaited()
        entries = [{"type": "output", "filename": part+".wav", "part": part} for part in ("vocals", "instrumental")]
        job.update(status="completed", history={"outputs": {"1": {"audio": entries}}})
        journal.retire([key])
        row = studio.library(journal.data, root, 0, 1, "audio")["items"][0]
        self.assertEqual(row["tool"], "separate_stems")
        self.assertEqual(row["arguments"], {**args, "model": "bs_roformer", "gpu": "L4"})
        self.assertEqual(row["outputs"][1]["part"], "instrumental")
        self.assertEqual((await (await self.client.post(path, headers=headers, json=args)).json())["prompt_id"], key)
        source = {"source_prompt_id": key, "output_index": 1}
        self.assertEqual((await self.client.post(path, headers=headers, json=source)).status, 409)
        conversion.assert_called_once()
        headers["Idempotency-Key"] = "remote-mcp:retry"
        self.assertEqual((await self.client.post(path, headers=headers, json={**source,"output_index":2})).status, 409)
        retry = await self.client.post(path, headers=headers, json=source)
        self.assertEqual(retry.status, 200)
        self.assertEqual(conversion.call_args.args[1], "instrumental.wav")
        retry_id = (await retry.json())["prompt_id"]
        cancelled = await self.client.post("/_remote_mcp/cancel", headers=headers, json={"prompt_id": retry_id})
        self.assertEqual((await cancelled.json())["status"], "cancelled")
        dedicated.spawn.aio.assert_awaited_once()

    async def test_sdcpp_submission_preflight_dispatch_and_replay(self):
        from comfy_split import sdcpp, storage
        from comfy_split.dedicated import job_workflow_payload
        from PIL import Image

        headers = {"X-Modal-Execution-Mode": "split", "X-Split-Remote-Tool": "1",
                   "Idempotency-Key": "remote-mcp:image"}
        path = "/_remote_mcp/sdcpp"
        body = {"model": "flux3_klein", "prompt": "cat", "mode": "edit", "refs": ["ref.png"], "gpu": "RTX-PRO-6000"}
        root = Path(self.temp.name)
        self.enterContext(patch.dict(storage.MOUNTS, models=str(root), input=str(root)))
        self.assertEqual((await self.client.post(path, json=body)).status, 403)
        self.assertEqual((await self.client.post(path, headers=headers, json=body)).status, 409)
        for name in sdcpp.components(sdcpp.normalize_request(body)[0])[0].values():
            (root / name).parent.mkdir(exist_ok=True)
            (root / name).write_bytes(b"fixture")
        self.assertEqual((await self.client.post(path, headers=headers, json=body)).status, 409)
        self.assertFalse(self.control.journal.data["jobs"])
        Image.new("RGB", (768, 512)).save(root / "ref.png")
        receipt = await (await self.client.post(path, headers=headers, json=body)).json()
        job = self.control.journal.data["jobs"][receipt["prompt_id"]]
        self.assertEqual(receipt["backend"], "sdcpp")
        self.assertEqual(await (await self.client.post(path, headers=headers, json=body)).json(), receipt)
        self.assertEqual((await self.client.post(path, headers=headers, json={**body, "steps": 20})).status, 409)
        worker = SimpleNamespace(spawn=remote_mock(SimpleNamespace(object_id="fc-img")))
        self.control.sdcpp_workers[body["gpu"]] = worker
        await self.control.spawn(job, "generate")
        self.worker.spawn.aio.assert_not_called()
        args = worker.spawn.aio.await_args.args[0]["sdcpp"]
        self.assertGreaterEqual(args["seed"], 0)
        self.assertEqual(args["width"], 768)
        saved = json.loads((root / "saved-jobs" / (job["id"] + ".json")).read_text())
        replay = job_workflow_payload(saved)
        self.assertEqual(replay["tool"], "generate_sdcpp")
        self.assertEqual(replay["arguments"], {**args, "gpu": body["gpu"]})
        self.assertIsNone(job_workflow_payload({"body": saved["body"]}))

    async def test_scene_analysis_is_explicit_bounded_and_replayable(self):
        from comfy_split import scenes
        path = "/_remote_mcp/studio"
        headers = {"X-Modal-Execution-Mode": "split", "X-Split-Remote-Tool": "1"}
        args = {"action": "scenes", "filename": "demo.mp4", "request_id": "12345678-1111-4111-8111-000000000000"}
        async def post(**changes):
            return await self.client.post(path, headers=headers, json={**args, **changes})

        started, release = asyncio.Event(), asyncio.Event()
        async def analyze(*_):
            started.set()
            await release.wait()
            return 200, {"cuts": [1, 2]}

        mock = self.enterContext(patch.object(scenes, "analyze", side_effect=analyze))
        self.assertEqual((await self.client.post(path, json=args)).status, 403)
        self.assertEqual((await post(action="scenes_status")).status, 200)
        for name in ("../demo.mp4", "file:demo.mp4", "x/demo.mp4", "x.m3u8"):
            self.assertEqual((await post(filename=name)).status, 400)
        mock.assert_not_awaited()
        first = asyncio.create_task(post())
        await asyncio.wait_for(started.wait(), 2)
        again = asyncio.create_task(post())
        other = "12345678-1111-4111-8111-000000000001"
        self.assertEqual((await post(request_id=other)).status, 429)
        self.assertEqual((await post(filename="other.mp4")).status, 409)
        release.set()
        for response in [await first, await again, await post()]:
            self.assertEqual(await response.json(), {"cuts": [1, 2]})
        mock.assert_awaited_once()
        mock.side_effect = TimeoutError()
        self.assertEqual((await post(request_id=other)).status, 504)
        self.assertFalse(self.control.journal.data["jobs"])
        self.worker.spawn.aio.assert_not_awaited()

    async def test_voice_jobs_validate_wavs_replay_and_select_audio_worker(self):
        import wave
        from comfy_split import dedicated, job_progress, storage, voice

        root = Path(self.temp.name)
        self.enterContext(patch.dict(storage.MOUNTS, models=str(root), input=str(root)))
        (root / "voice").mkdir()
        for _, filename, _, _ in voice.WEIGHTS.values():
            (root / "voice" / Path(filename).name).write_bytes(b"GGUFfixture")
        for name in ("ref.wav", "source.wav"):
            with wave.open(str(root / name), "wb") as wav:
                wav.setparams((1, 2, 16000, 0, "NONE", ""))
                wav.writeframes(bytes(32000))
        common = {"X-Modal-Execution-Mode": "split", "X-Split-Remote-Tool": "1"}
        synth = {"voice_ref": "ref.wav", "text": "おはよう", "duration": 2.5}
        convert = {"voice_ref": "ref.wav", "filename": "source.wav"}
        for route, body, model in [("speech", synth, "irodori_gpu"), ("voice_conversion", convert, "miocodec")]:
            package = root / "voice" / Path(voice.WEIGHTS[model][1]).name
            package.unlink()
            r = await self.client.post("/_remote_mcp/" + route, json=body,
                                       headers={**common, "Idempotency-Key": "missing-model"})
            self.assertEqual(r.status, 409)
            self.assertIn("voice model not found", (await r.json())["error"])
            package.write_bytes(b"GGUFfixture")
        for name, frames in (("short.wav", 1), ("long.wav", 600 * 8000), ("min.wav", 4000), ("max.wav", 480000)):
            with wave.open(str(root / name), "wb") as wav:
                wav.setparams((1, 2, 8000, 0, "NONE", ""))
                wav.writeframes(bytes(frames * 2))
        voice.check_inputs(dict(convert, task="convert_voice", filename="min.wav", voice_ref="max.wav"))
        with wave.open(str(root / "utterance.wav"), "wb") as wav:
            wav.setparams((1, 2, 8000, 0, "NONE", ""))
            wav.writeframes(bytes(20 * 8000 * 2))
        voice.check_inputs({"task": "transcribe_speech", "filename": "utterance.wav"})
        broken = bytearray((root / "ref.wav").read_bytes())
        broken[40:44] = (64000).to_bytes(4, "little")  # data extends beyond RIFF
        (root / "broken.wav").write_bytes(broken)
        for route, body, reason in [
            ("speaker", {"voice_ref": "long.wav"}, "voice_ref"),
            ("speaker", {"voice_ref": "ref.wav", "device": "L4"}, "Unsupported"),
            ("speaker", {"voice_ref": "ref.voice.gguf"}, "voice_ref"),
            ("speaker", {"voice_ref": "../ref.wav"}, "voice_ref"),
            ("transcription", {"filename": "long.wav"}, "20 seconds"),
            ("transcription", {"filename": "max.wav"}, "20 seconds"),
            ("speech", dict(synth, duration=True), "duration"),
            ("speech", dict(synth, text=" "), "text"),
            ("speech", dict(synth, duration=61), "duration"),
            ("speech", dict(synth, text="あ" * 3000, duration=60), "1000"),
            ("speech", dict(synth, text="㍿" * 84), "1000"),
            ("speech", dict(synth, text="Ǖ\u0323" * 250), "1000"),
            ("speech", dict(synth, text=("あ" * 29 + "。") * 100, duration=60, device="CPU"), "1000"),
            ("speech", dict(synth, voice_ref=""), "voice_ref"),
            ("voice_conversion", {"filename": "source.wav"}, "voice_ref"),
            ("speech", dict(synth, voice_ref="../ref.wav"), "voice_ref"),
            ("voice_conversion", dict(convert, device="CPU"), "Choose"),
            ("voice_conversion", {"voice_ref": "ref.wav"}, "filename"),
            ("voice_conversion", dict(convert, filename="missing.wav"), "filename"),
            ("speech", dict(synth, voice_ref="short.wav"), "voice_ref"),
            ("voice_conversion", dict(convert, filename="long.wav"), "filename"),
            ("voice_conversion", dict(convert, voice_ref="long.wav"), "voice_ref"),
            ("speech", dict(synth, voice_ref="broken.wav"), "voice_ref"),
            ("voice_conversion", dict(convert, filename="broken.wav"), "filename"),
            ("voice_conversion", dict(convert, voice_ref="broken.wav"), "voice_ref"),
            ("voice_conversion", dict(convert, voice_ref="missing.flac"), "voice_ref"),
        ]:
            r = await self.client.post("/_remote_mcp/" + route, json=body,
                                       headers={**common, "Idempotency-Key": "invalid"})
            self.assertEqual(r.status, 409)
            self.assertIn(reason, (await r.json())["error"])
        self.assertFalse(self.control.journal.data["jobs"])
        worker = SimpleNamespace(spawn=remote_mock(SimpleNamespace(object_id="fc-voice")))
        self.control.music_workers["L4"] = worker
        cpu = SimpleNamespace(spawn=remote_mock(SimpleNamespace(object_id="fc-asr")))
        self.control.voice_cpu_worker = cpu
        for route, body in [("speech", synth), ("voice_conversion", convert), ("transcription", {"filename": "source.wav"}),
                            ("speaker", {"voice_ref": "ref.wav"}),
                            ("speech", dict(synth, device="CPU")),
                            ("speech", {"text": "はい", "duration": 1, "device": "CPU"})]:
            path = "/_remote_mcp/" + route
            suffix = "-auto" if route == "speech" and "voice_ref" not in body else ""
            headers = {**common, "Idempotency-Key": "remote-mcp:" + route + body.get("device", "") + suffix}
            self.assertEqual((await self.client.post(path, json=body)).status, 403)
            r = await self.client.post(path, json=body, headers=headers)
            self.assertEqual(r.status, 200, await r.text())
            key = (await r.json())["prompt_id"]
            job = self.control.journal.data["jobs"][key]
            await self.control.spawn(job, "generate")
            if route in ("transcription", "speaker") or body.get("device") == "CPU":
                self.assertEqual((await (await self.client.post(path, json=body, headers=headers)).json())["prompt_id"], key)
                spec = cpu.spawn.aio.await_args.args[0]
                self.assertNotIn("allocation", spec)
                self.assertEqual(spec["id"], key)
                self.assertEqual(job["gpu"], "CPU")
                self.assertEqual(dedicated.job_workflow_payload(job)["arguments"], body)
                continue
            spec = worker.spawn.aio.await_args.args[0]
            self.assertEqual(spec["backend"], "voice")
            cmd = voice.command(spec["voice"], root, root / "out.wav")
            self.assertEqual(cmd[cmd.index("--voice-ref")+1], str((root / "ref.wav").resolve()))
            if route == "speech":
                self.assertIn("duration_sec=2.5", cmd)
                self.assertIn("clon", cmd)
            else:
                self.assertIn("vc", cmd)
                self.assertEqual(cmd[cmd.index("--audio")+1], str((root / "source.wav").resolve()))
            saved = dedicated.job_workflow_payload(job)
            self.assertEqual(saved["tool"], voice.ROUTES[path])
            self.assertEqual(saved["arguments"], dict(body, device="L4"))
            job.update(status="completed", history={"duration_seconds": 2.45})
            self.assertEqual(job_progress.snapshot(job)["duration_seconds"], 2.45)
            self.assertEqual((await (await self.client.post(path, json=body, headers=headers)).json())["prompt_id"], key)

    async def test_transcription_during_comfy_startup_checks_mounted_model_and_replays(self):
        import wave
        from comfy_split import storage, voice

        root = Path(self.temp.name)
        self.enterContext(patch.dict(storage.MOUNTS, models=str(root), input=str(root)))
        with wave.open(str(root / "clip.wav"), "wb") as wav:
            wav.setparams((1, 2, 16000, 0, "NONE", ""))
            wav.writeframes(bytes(32000))
        self.control.starting = True
        headers = {"X-Modal-Execution-Mode": "split", "X-Split-Remote-Tool": "1", "Idempotency-Key": "asr-startup"}

        async def submit():
            return await self.client.post("/_remote_mcp/transcription", json={"filename": "clip.wav"}, headers=headers)

        reloaded = await submit()
        self.assertEqual(reloaded.status, 409)
        self.assertIn("voice model not found", (await reloaded.json())["error"])

        self.volumes["models"].reload.aio.side_effect = RuntimeError("there are open files preventing the operation")
        missing = await submit()
        self.assertEqual(missing.status, 503)
        self.assertEqual(missing.headers["Retry-After"], "2")
        self.assertIn("same request_id", (await missing.json())["error"])
        (root / "voice").mkdir()
        model = root / "voice" / voice.WEIGHTS["haas"][1]
        model.write_bytes(b"invalid")
        self.assertEqual((await submit()).status, 503)
        self.assertFalse(self.control.journal.data["jobs"])

        model.write_bytes(b"GGUFfixture")
        first, retry = await asyncio.gather(submit(), submit())
        self.assertEqual((first.status, retry.status), (200, 200))
        key = (await first.json())["prompt_id"]
        self.assertEqual((await retry.json())["prompt_id"], key)
        self.assertEqual(list(self.control.journal.data["jobs"]), [key])

    async def test_dedicated_submissions_during_comfy_startup_model_conflict(self):
        from comfy_split import music, stems, storage

        root = Path(self.temp.name)
        self.enterContext(patch.dict(storage.MOUNTS, models=str(root)))
        self.control.starting = True
        self.volumes["models"].reload.aio.side_effect = RuntimeError("there are open files preventing the operation")
        headers = {"X-Modal-Execution-Mode": "split", "X-Split-Remote-Tool": "1"}

        async def submit(route, body):
            return await self.client.post("/_remote_mcp/" + route, json=body,
                                          headers={**headers, "Idempotency-Key": route})

        audio = {"music": {"prompt": "piano"}, "stems": {"filename": "clip.wav"}}
        for route, body in {**audio, "h3": {"mode": "image", "prompt": "cat"},
                            "sdcpp": {"model": "flux3_klein", "prompt": "cat"}}.items():
            response = await submit(route, body)
            self.assertEqual(response.status, 503, route)
            self.assertEqual(response.headers["Retry-After"], "2")
            self.assertIn("same request_id", (await response.json())["error"])
        self.assertFalse(self.control.journal.data["jobs"])

        models = root / "audio.cpp"
        models.mkdir()
        (models / music.PACKAGES["ace_music"]).write_bytes(b"fixture")
        (models / Path(stems.WEIGHTS["bs_roformer"]).name).write_bytes(b"GGUFfixture")
        with patch.object(stems, "prepare", return_value={"wav": "prepared.wav"}) as prepare:
            for route, body in audio.items():
                first = await submit(route, body)
                self.assertEqual(first.status, 200, await first.text())
                self.assertEqual(await (await submit(route, body)).json(), await first.json())
            prepare.assert_awaited_once()
        self.assertEqual(len(self.control.journal.data["jobs"]), 2)

    async def test_voice_conversion_stages_encoded_inputs_once_and_replays_original_names(self):
        from comfy_split import dedicated, stems, storage, voice

        root = Path(self.temp.name)
        self.enterContext(patch.dict(storage.MOUNTS, models=str(root), input=str(root)))
        self.enterContext(patch.object(storage, "TEMP_ARCHIVE", root / ".split-temp"))
        (root / "voice").mkdir()
        (root / "voice" / Path(voice.WEIGHTS["miocodec"][1]).name).write_bytes(b"GGUF")
        body = {"filename": "line.flac", "voice_ref": "ref.mp3", "device": "L40S"}
        headers = {"X-Modal-Execution-Mode": "split", "X-Split-Remote-Tool": "1", "Idempotency-Key": "converted"}

        def convert(folder, name, target, *, max_frames):
            self.assertEqual(max_frames, 60 * 44100 + 1)
            target.write_text(name)
            return 44100

        with patch.object(stems, "convert", side_effect=convert) as decoder:
            ids = []
            for _ in range(2):
                r = await self.client.post("/_remote_mcp/voice_conversion", headers=headers, json=body)
                self.assertEqual(r.status, 200, await r.text())
                ids.append((await r.json())["prompt_id"])
            self.assertEqual(ids[0], ids[1])
            self.assertEqual(decoder.call_count, 2)
        job = self.control.journal.data["jobs"][ids[0]]
        self.assertEqual(dedicated.job_workflow_payload(job)["arguments"], body)
        cmd = voice.command(job["body"]["voice"], root, root / "out.wav")
        self.assertEqual(Path(cmd[cmd.index("--audio") + 1]).read_text(), "line.flac")
        self.assertEqual(Path(cmd[cmd.index("--voice-ref") + 1]).read_text(), "ref.mp3")

    async def test_music_submission_preflight_retry_and_archive(self):
        from comfy_split import music, storage
        headers = {"X-Modal-Execution-Mode": "split", "X-Split-Remote-Tool": "1",
                   "Idempotency-Key": "remote-mcp:music-gateway"}
        path = "/_remote_mcp/music"
        body = {"prompt": "piano"}
        root = Path(self.temp.name)
        self.enterContext(patch.dict(storage.MOUNTS, models=str(root)))
        self.assertEqual((await self.client.post(path, json=body)).status, 403)
        self.assertEqual((await self.client.post(path, headers=headers, json=body)).status, 409)
        self.assertFalse(self.control.journal.data["jobs"])
        (root / "audio.cpp").mkdir()
        (root / "audio.cpp" / music.PACKAGES["ace_music"]).write_bytes(b"fixture")
        r = await self.client.post(path, headers=headers, json=body)
        self.assertEqual(r.status, 200, await r.text())
        key = (await r.json())["prompt_id"]
        self.assertEqual((await (await self.client.post(path, headers=headers, json=body)).json())["prompt_id"], key)
        self.assertEqual((await self.client.post(path, headers=headers, json={"prompt": "changed"})).status, 409)
        journal = self.control.journal
        job = journal.data["jobs"][key]
        self.assertEqual(job["gpu"], "L4")
        self.assertGreaterEqual(job["body"]["music"]["seed"], 0)
        dedicated = SimpleNamespace(spawn=remote_mock(SimpleNamespace(object_id="fc-music")))
        self.control.music_workers["L4"] = dedicated
        with patch("comfy_split.gateway.model_files.catalog_revision") as scan:
            await self.control.spawn(job, "generate")
            scan.assert_not_called()
        self.assertEqual(dedicated.spawn.aio.await_args.args[0]["music"], job["body"]["music"])
        self.worker.spawn.aio.assert_not_called()
        shape = {"duration": 3, "peaks": [0.2, 1.0]}
        job.update(status="completed", history={"waveform": shape, "outputs": {
            "1": {"audio": [{"type": "output", "filename": "take.wav"}]}}})
        query = {"action": "library", "kind": "audio", "limit": 1, "offset": 0}
        async def read(data):
            response = await self.client.post("/_remote_mcp/studio", headers=headers, json=data)
            self.assertEqual(response.status, 200, await response.text())
            return await response.json()
        before = await read(query)
        self.assertEqual(before["items"][0]["tool"], "generate_music")
        self.assertEqual(before["items"][0]["waveform"], shape)
        response = await self.client.post("/history", json={"delete": [key]})
        self.assertEqual(response.status, 200, await response.text())
        self.assertNotIn(key, journal.history())
        operation = {"name": "get_job_workflow", "arguments": {"prompt_id": key}}
        response = await self.client.post("/_remote_mcp/operations", headers=headers, json=operation)
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual((await response.json())["arguments"], before["items"][0]["arguments"])
        self.assertEqual(await read(query), before)
        self.assertEqual((await read({"action": "output", "id": key, "index": 0}))["filename"], "take.wav")
        await read({"action": "save", "id": key, "project": {"name": "test", "timeline": {"tracks": []}}})
        self.assertEqual((await read({"action": "load", "id": key}))["timeline"], {"tracks": []})

    async def test_partial_prompt_dispatches_only_selected_model_inputs(self):
        self.control.cpu.prefetch_sources = {"ExampleLoader": {"weights": ["checkpoints"]}}
        graph = {
            "1": {"class_type": "ExampleLoader", "inputs": {"weights": "used.safetensors"}},
            "2": {"class_type": "ExampleLoader", "inputs": {"weights": "unused.safetensors"}},
            "3": {"class_type": "SaveImage", "inputs": {"images": ["1", 0], "filename_prefix": "output.safetensors"}},
            "4": {"class_type": "SaveImage", "inputs": {"images": ["2", 0]}},
        }
        definitions = {"ExampleLoader": {"output_node": False}, "SaveImage": {"output_node": True}}
        with patch.object(self.control, "objects", AsyncMock(return_value=web.json_response(definitions))):
            response = await self.client.post("/api/prompt", json={"prompt": graph, "partial_execution_targets": ["3"]})
        self.assertEqual(response.status, 200, await response.text())
        job = self.control.journal.data["jobs"][(await response.json())["prompt_id"]]
        await self.control.spawn(job, "generate")
        spec = self.worker.spawn.aio.await_args.args[0]
        self.assertEqual(spec["prefetch_candidates"], [["checkpoints/used.safetensors"]])
        self.assertEqual(spec["body"]["prompt"], graph)

    async def test_rejected_prefetch_admission_leaves_no_queued_job(self):
        self.control.cpu.prefetch_sources = {"Test": {"weights": ["checkpoints"]}}
        graph = {"1": {"class_type": "Test", "inputs": {}}, "2": {"class_type": "Test"}}
        with patch("comfy_split.gateway.prefetch.graph_candidates", side_effect=ValueError("invalid candidate")) as candidates:
            # The test node has a legacy definition with no output_node flag.
            response = await self.client.post("/api/prompt", json={"prompt": graph})
            self.assertEqual(response.status, 409)
            candidates.assert_not_called()
            graph["2"]["inputs"] = {"weights": "model.safetensors"}
            response = await self.client.post("/api/prompt", json={"prompt": graph})
            self.assertEqual(response.status, 409)
            candidates.assert_called_once()
        self.assertFalse(self.control.journal.data["jobs"])
        self.worker.spawn.aio.assert_not_awaited()

    async def test_jobs_use_extension_snapshot_without_modifying_comfy_queue(self):
        job = self.control.journal.enqueue({"prompt": {"1": {"class_type": "Test"}}})
        response = await self.client.get("/api/jobs?limit=5&status=pending")
        self.assertEqual(response.status, 200)
        self.assertEqual(self.job_snapshot["queue"]["queue_pending"][0][1], job["id"])
        self.assertEqual(self.job_snapshot["query"], {"limit": "5", "status": "pending"})
        self.worker.spawn.aio.assert_not_awaited()
        response = await self.client.post("/_split/jobs", json={})
        self.assertEqual(response.status, 404)

    async def test_image_browsing_repair_rejects_existing_candidate(self):
        self.control.journal.data["candidate"] = {"version": "env-existing", "status": "editing"}
        response = await self.client.post("/split/environment/repair-image-browsing")
        self.assertEqual(response.status, 409)
        self.assertEqual(self.control.journal.data["candidate"]["version"], "env-existing")

    async def test_browser_candidate_failure_is_saved_and_can_be_discarded(self):
        """Browser failures must leave a discardable state and preserve the active version."""
        c = self.control
        for stage in ("copy", "startup"):
            with self.subTest(stage=stage):
                with patch("comfy_split.gateway.create_environment", return_value="env-copy",
                        side_effect=OSError("copy failed") if stage == "copy" else None), \
                        patch.object(c.candidate, "start", AsyncMock(side_effect=RuntimeError("startup failed"))):
                    async with c.lock:
                        with self.assertRaisesRegex((OSError, RuntimeError), "failed"):
                            await c.ensure_candidate()
                self.assertEqual(Journal(Path(self.temp.name)).data["candidate"], c.journal.data["candidate"])
                if stage == "copy":
                    self.assertIsNone(c.journal.data["candidate"])
                else:
                    self.assertEqual(c.journal.data["candidate"], {"version": "env-copy", "status": "failed"})
                    response = await self.client.post("/split/environment/discard")
                    self.assertEqual(response.status, 200)
                    self.assertIsNone(c.journal.data["candidate"])
                self.assertEqual(c.journal.data["environment"], "base")
                self.assertFalse(c.background_work())

    async def test_browser_cannot_discard_or_apply_candidate_while_mcp_prepares_it(self):
        """Browser actions must not replace the candidate owned by an ongoing MCP preparation."""
        self.control.journal.data["candidate"] = {"version": None, "status": "creating"}
        self.control.prepare_task = asyncio.create_task(asyncio.Event().wait())
        try:
            for path in ("/split/environment/discard", "/manager/reboot"):
                response = await self.client.post(path)
                self.assertEqual(response.status, 409)
                self.assertEqual(self.control.journal.data["candidate"]["status"], "creating")
                self.assertIsNone(self.control.apply_task)
        finally:
            self.control.prepare_task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await self.control.prepare_task

    async def test_image_browsing_repair_rejects_queued_generation(self):
        self.control.journal.enqueue({"prompt": {"1": {}}})
        response = await self.client.post("/api/split/environment/repair-image-browsing")
        self.assertEqual(response.status, 409)
        self.assertIsNone(self.control.journal.data["candidate"])

    async def test_internal_mcp_requires_both_headers_and_split_mode(self):
        headers = {"X-Modal-Execution-Mode": "split", "X-Split-Remote-Tool": "1"}
        with patch.object(remote_mcp, "run_tool", new_callable=AsyncMock) as run:
            for mode in ("split", "legacy"):
                self.control.journal.data["mode"] = mode
                for missing in headers:
                    response = await self.client.post("/_remote_mcp/call", json={"arguments": {}},
                        headers={key: value for key, value in headers.items() if key != missing})
                    self.assertEqual(response.status, 403)
            response = await self.client.post("/_remote_mcp/call", json={"arguments": {}}, headers=headers)
            self.assertEqual(response.status, 409)
            run.assert_not_awaited()
        self.worker.spawn.aio.assert_not_awaited()

    async def test_read_progress_reports_native_steps_timing_and_errors_only_for_one_job(self):
        headers = {"X-Modal-Execution-Mode": "split", "X-Split-Remote-Tool": "1"}
        job, other = [self.control.journal.enqueue({"prompt":{"1":{}}}) for _ in range(2)]
        async def snapshot():
            response = await self.client.post("/_remote_mcp/progress", json={"prompt_id": job["id"]}, headers=headers)
            self.assertEqual(response.status, 200)
            return await response.json()
        self.assertEqual((await snapshot())["phase"], "queued")
        self.assertIsNone((await snapshot())["progress"])
        job.update(status="running", created_at=100, gpu="CPU")
        self.assertEqual((await snapshot())["phase"], "unknown")
        await self.control.relay_event(job, {"type":"worker_phase", "phase":"initializing"})
        self.assertEqual((await snapshot())["phase"], "initializing")
        async def event(kind, data):
            await self.control.relay_event(job, {"type":"event", "event":{"type":kind,"data":data}})
        await event("execution_start", {"prompt_id":job["id"]})
        self.assertEqual((await snapshot())["phase"], "executing")
        await event("executing", {"node":"2", "prompt_id":job["id"]})
        await event("progress", {"node":"2", "value":3, "max":8, "prompt_id":job["id"]})
        await event("progress", {"node":"4", "value":4, "max":8, "prompt_id":other["id"]})
        self.assertEqual((await snapshot())["progress"], {"node":"2", "value":3, "max":8})
        await event("executing", {"node":"3", "prompt_id":job["id"]})
        self.assertEqual((await snapshot())["progress"], {"node":"3"})
        await event("progress", {"node":"3", "value":65, "max":100, "unit":"percent", "prompt_id":job["id"]})
        self.assertEqual((await snapshot())["progress"], {"node":"3", "value":65, "max":100, "unit":"percent"})
        await self.control.relay_event(job, {"type":"worker_phase", "phase":"saving"})
        self.assertEqual((await snapshot())["phase"], "saving")
        job.update(status="failed", seconds=6, finished_at=112, history={"status":{"messages":[
            ["execution_start",{"timestamp":2000}], ["execution_error",{"timestamp":4500,"node_id":"3",
             "exception_message":"missing input","current_inputs":{"private":"redacted"}}]]}})
        result = await snapshot()
        self.assertEqual(result["phase"], "finished")
        self.assertEqual((result["execution_seconds"],result["elapsed_seconds"],result["worker_seconds"]),(2.5,12,6))
        self.assertEqual(result["error"], {"node_id":"3", "exception_message":"missing input"})
        self.assertIsNone(result["progress"])
        unauthorized = await self.client.post("/_remote_mcp/progress",json={"prompt_id":job["id"]})
        self.assertEqual(unauthorized.status,403)
        self.worker.spawn.aio.assert_not_awaited()

    async def test_remote_cancel_is_scoped_idempotent_and_preserves_terminal_outputs(self):
        headers = {"X-Modal-Execution-Mode": "split", "X-Split-Remote-Tool": "1"}
        jobs = [self.control.journal.enqueue({"prompt":{"1":{}}}) for _ in range(4)]
        queued, running, finished, other = jobs
        running["status"] = "running"
        finished.update(status="completed", history={"outputs":{"file":"keep"}})
        async def cancel(job_id):
            response = await self.client.post("/_remote_mcp/cancel",json={"prompt_id":job_id},headers=headers)
            return response.status, (await response.json())["status"]
        for _ in range(2):
            self.assertEqual(await cancel(queued["id"]), (200, "cancelled"))
            self.assertEqual(await cancel(running["id"]), (200, "cancel_requested"))
        self.commands.put.aio.assert_awaited_once_with({"type":"interrupt"}, partition=running["id"])
        self.assertEqual(await cancel(finished["id"]), (200,"completed"))
        history = await (await self.client.get("/history/"+queued["id"])).json()
        self.assertEqual(history[queued["id"]]["status"]["messages"][0][0], "execution_interrupted")
        self.assertEqual(finished["history"]["outputs"], {"file":"keep"})
        self.control.journal.retire([finished["id"]])
        for _ in range(2):
            self.assertEqual(await cancel(finished["id"]), (200, "completed"))
        self.commands.put.aio.assert_awaited_once()
        self.assertEqual(await cancel("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"), (404,"not_found"))
        self.assertEqual(other["status"], "queued")
        self.worker.spawn.aio.assert_not_awaited()

    async def test_internal_mcp_bad_subprocess_response_is_a_gateway_failure(self):
        for script in ("raise SystemExit(7)", "print('invalid json')"):
            with patch.object(remote_mcp, "BRIDGE_COMMAND", (sys.executable, "-c", script)):
                response = await self.client.post("/_remote_mcp/call", json={"arguments": {}},
                    headers={"X-Modal-Execution-Mode": "split", "X-Split-Remote-Tool": "1"})
                self.assertEqual(response.status, 502)

    async def test_internal_mcp_timeout_kills_the_child_process_group(self):
        marker = Path(self.temp.name) / "child-group"
        child = (f"import os,time; open({str(marker)!r},'w').write(str(os.getpgrp())); "
                 "time.sleep(5)")
        script = (f"import subprocess,sys; subprocess.run([sys.executable,'-c',{child!r}])")
        with patch.object(remote_mcp, "BRIDGE_COMMAND", (sys.executable, "-c", script)), \
             patch.object(remote_mcp, "CALL_TIMEOUT", 1.5), \
             patch.object(remote_mcp.os, "killpg", wraps=os.killpg) as kill:
            response = await self.client.post("/_remote_mcp/call", json={"arguments": {}},
                headers={"X-Modal-Execution-Mode": "split", "X-Split-Remote-Tool": "1"})
            self.assertEqual(response.status, 504)
            kill.assert_called_once_with(int(marker.read_text()), signal.SIGKILL)

    async def test_edit_upload_view_and_websocket_never_spawn_gpu(self):
        for path in ("/", "/api/object_info", "/models", "/view?filename=a.png", "/extensions"):
            response = await self.client.get(path)
            self.assertEqual(response.status, 200)
        response = await self.client.post("/api/upload/image", data=b"input")
        self.assertEqual(response.status, 200)
        response = await self.client.post("/api/userdata/workflows%2Ftest.json", json={})
        self.assertEqual(response.status, 200)
        async with self.client.ws_connect("/ws?clientId=browser") as socket:
            message = await socket.receive_json()
            self.assertEqual(message["data"]["sid"], "browser")
        self.worker.spawn.aio.assert_not_awaited()
        self.volumes["input"].commit.aio.assert_awaited()

    async def test_workflow_draft_and_queue_enforce_the_same_node_rules(self):
        url = "/api/userdata/workflows%2Fdraft.json"
        draft = {"nodes": [{"type": "MissingTestNode"}, {"type": "Group"}, {"type": "Note"}],
                 "definitions": {"subgraphs": [{"id": "Group", "nodes": [{"type": "Test"}]}]}}
        res = await self.client.post(url, json=draft)
        self.assertEqual(res.status, 200)
        self.assertEqual(json.loads(res.headers["X-Split-Missing-Nodes"]), ["MissingTestNode"])
        with patch("comfy_split.gateway.proxy") as forward:
            res = await self.client.post(url, json={
                "nodes": [{"type": "CustomOptions"}],
                "definitions": {"subgraphs": [{"id": "CustomOptions", "nodes": []}]},
            })
            self.assertEqual(res.status, 409)
            self.assertIn("Workflow scan: CustomOptions", (await res.json())["error"])
            forward.assert_not_awaited()
        for kind in ("MissingTestNode", "Exec Python Code Script", "CustomOptions"):
            body = {"prompt": {"1": {"class_type": kind, "inputs": {}}}}
            res = await self.client.post("/prompt", json=body)
            self.assertEqual(res.status, 409)
            if kind == "CustomOptions":
                self.assertIn("Workflow scan: CustomOptions", (await res.json())["error"])
        for path in (url, "/api/userdata/workflows%2Fmove%2Fdraft.json",
                     "/api/userdata/notes%2Fdraft.txt/move/workflows%2Fdraft.json"):
            res = await self.client.post(path, json={"nodes": [{"type": "Exec Python Code Script"}]})
            self.assertEqual(res.status, 409, path)
        self.assertFalse(self.control.journal.data["jobs"])
        self.worker.spawn.aio.assert_not_awaited()

    async def test_legacy_prompt_requires_a_json_object_before_forwarding(self):
        self.control.journal.data.update(mode="legacy", session={"url": self.control.cpu.url, "token": "test"})
        with patch("comfy_split.gateway.proxy") as forward:
            for body in ("[]", "null"):
                res = await self.client.post("/prompt", data=body, headers={"Content-Type": "application/json"})
                self.assertEqual(res.status, 409)
            forward.assert_not_awaited()

    async def test_invalid_node_types_are_rejected_before_schema_lookup(self):
        with patch.object(self.control, "objects") as lookup:
            for name in (".", ".."):
                draft = await self.client.post("/api/userdata/workflows%2Ftest.json", json={"nodes": [{"type": name}]})
                prompt = await self.client.post("/prompt", json={"prompt": {"1": {"class_type": name, "inputs": {}}}})
                self.assertEqual((draft.status, prompt.status), (409, 409))
            lookup.assert_not_awaited()

    async def test_parallel_tabs_serialize_durable_acceptance(self):
        responses = await asyncio.gather(*[
            self.client.post("/prompt", json={"prompt": {"1": {"class_type": "Test", "inputs": {}}}})
            for _ in range(3)])
        ids = {(await response.json())["prompt_id"] for response in responses}
        self.assertEqual(len(ids), 3)
        disk = Journal(Path(self.temp.name))
        self.assertEqual(set(disk.data["jobs"]), ids)
        self.assertEqual(self.volumes["data"].commit.aio.await_count, 3)
        self.worker.spawn.aio.assert_not_awaited()

    async def test_manager_import_diagnostics_do_not_stage_an_environment(self):
        for path in ("/v2/customnode/import_fail_info", "/v2/customnode/import_fail_info_bulk"):
            response = await self.client.post(path, json={"urls": []})
            self.assertEqual(response.status, 200)
        self.assertIsNone(self.control.journal.data["candidate"])
        self.worker.spawn.aio.assert_not_awaited()

    async def test_cancel_pending_batch_does_not_wake_gpu(self):
        job = self.control.journal.enqueue({"prompt": {"1": {}}})
        response = await self.client.post("/api/jobs/cancel", json={"job_ids": [job["id"]]})
        self.assertEqual(response.status, 200)
        self.assertEqual(job["status"], "cancelled")
        self.worker.spawn.aio.assert_not_awaited()
        self.commands.put.aio.assert_not_awaited()

    async def test_remote_python_failure_is_terminal_but_network_failure_is_not(self):
        namespace = {}
        # A fixed fixture with Modal's remote traceback filename, not user input.
        exec(compile("def fail():\n raise RuntimeError('remote failure')", "<ta-test>:/root/worker.py", "exec"), namespace)  # noqa: S102
        try:
            namespace["fail"]()
        except RuntimeError as error:
            remote_error = error
        call = SimpleNamespace(get=remote_mock())
        with patch("comfy_split.gateway.modal.FunctionCall.from_id", return_value=call):
            call.get.aio.side_effect = remote_error
            result = await self.control.read_result({"id": "missing-test-result", "call_id": "fc-test"})
            self.assertEqual(result["status"], "failed")
            call.get.aio.side_effect = ConnectionError("network unavailable")
            with self.assertRaises(ConnectionError):
                await self.control.read_result({"id": "missing-test-result", "call_id": "fc-test"})

    async def test_dispatch_fills_three_slots_and_refills_out_of_order(self):
        cpu = SimpleNamespace(spawn=remote_mock(SimpleNamespace(object_id="fc-cpu")))
        self.control.cpu_worker = cpu
        jobs = []
        for device in ("CPU", "CPU", self.control.session_gpu, self.control.session_gpu, "L4"):
            job = self.control.journal.enqueue({"prompt": {"1": {}}})
            job.update(gpu=device, gpu_reason="test")
            jobs.append(job)
        self.control.workers["L4"] = self.worker
        self.control.read_result = AsyncMock(return_value=None)
        await self.control.dispatch_jobs()
        self.assertEqual([j["status"] for j in jobs], ["running", "queued", "running", "running", "queued"])
        self.control.read_result.side_effect = lambda j: {"status": "completed"} if j is jobs[3] else None
        await self.control.dispatch_jobs()
        self.assertEqual([j["status"] for j in jobs], ["running", "queued", "running", "completed", "running"])
        self.assertEqual(cpu.spawn.aio.await_count, 1)
        self.assertEqual(self.worker.spawn.aio.await_count, 3)
        jobs[2]["status"] = "unknown"
        self.control.read_result.side_effect = lambda j: {"status": "completed"} if j is jobs[0] else None
        await self.control.dispatch_jobs()
        self.assertEqual([j["status"] for j in jobs], ["completed", "queued", "unknown", "completed", "running"])

    async def test_allocation_timeout_and_manual_switch_only_grant_current_attempt(self):
        self.control.workers.update(L4=self.worker, L40S=self.worker)
        self.control.read_result = AsyncMock(return_value=None)
        call = SimpleNamespace(cancel=remote_mock())
        self.enterContext(patch("modal.FunctionCall.from_id", return_value=call))
        job = self.control.journal.enqueue({"prompt": {"1": {}}})
        job.update(gpu="L4", gpu_reason="test")
        with patch("time.time", return_value=1000):
            await self.control.dispatch_jobs()
        initial = job["allocation"]
        with patch("time.time", return_value=1179):
            await self.control.dispatch_jobs()
        self.assertEqual(job["gpu"], "L4")
        with patch("time.time", return_value=1180):
            await self.control.dispatch_jobs()
        self.assertEqual(job["gpu"], "RTX-PRO-6000")
        self.assertNotEqual(job["allocation"], initial)
        await self.control.relay_event(job, {"type": "allocation_ready", "allocation": initial})
        self.commands.put.aio.assert_awaited_with("stop", partition=initial, partition_ttl=240)
        url = "/split/jobs/" + job["id"] + "/gpu"
        self.assertEqual((await self.client.post(url, json={"gpu": "L40S"})).status, 200)
        await self.control.dispatch_jobs()
        token = job["allocation"]
        job["submitted_at"] -= 300
        await self.control.dispatch_jobs()
        self.assertEqual(job["gpu"], "L40S")
        await self.control.relay_event(job, {"type": "allocation_ready", "allocation": token})
        self.commands.put.aio.assert_awaited_with("run", partition=token, partition_ttl=240)
        self.assertTrue(Journal(Path(self.temp.name)).data["jobs"][job["id"]]["allocation_granted"])
        self.assertEqual((await self.client.post(url, json={"gpu": "L4"})).status, 409)
        self.assertEqual(call.cancel.aio.await_count, 2)

    async def test_fallback_settings_and_cancelling_allocation(self):
        settings = {"enabled": False, "minutes": 1, "gpu": "L40S"}
        url = "/split/gpu-fallback"
        self.assertEqual((await self.client.post(url, json={**settings, "minutes": 0})).status, 400)
        self.assertEqual((await self.client.post(url, json=settings)).status, 200)
        self.assertEqual(Journal(Path(self.temp.name)).data["gpu_fallback"], settings)
        job = self.control.journal.enqueue({"prompt": {"1": {}}})
        job.update(gpu=self.control.session_gpu, gpu_reason="test")
        self.control.read_result = AsyncMock(return_value=None)
        await self.control.dispatch_jobs()
        job["submitted_at"] -= 300
        await self.control.dispatch_jobs()
        state = await (await self.client.get("/split/status")).json()
        self.assertEqual([j["id"] for j in state["waiting_for_gpu"]], [job["id"]])
        self.assertEqual(job["gpu"], self.control.session_gpu)
        with patch("modal.FunctionCall.from_id", return_value=SimpleNamespace(cancel=remote_mock())):
            await self.control.cancel([job["id"]])
        self.assertEqual(job["status"], "cancelled")
        self.assertNotIn("allocation", job)
        job = self.control.journal.enqueue({"prompt": {"1": {}}})
        job["mcp_guard"] = {"routes": [["approved"]]}
        await self.control.dispatch_jobs()
        self.assertNotIn("allocation", job)

    async def test_interrupt_and_unlabelled_previews_are_scoped_during_parallel_runs(self):
        jobs = [self.control.journal.enqueue({"prompt": {"1": {}}, "client_id": sid})
                for sid in ("same", "same", "other")]
        for job in jobs:
            job["status"] = "running"
        response = await self.client.post("/api/interrupt", json={})
        self.assertEqual(response.status, 409)
        self.commands.put.aio.assert_not_awaited()
        self.assertEqual((await self.client.post("/api/interrupt", json={"prompt_id": jobs[1]["id"]})).status, 200)
        self.commands.put.aio.assert_awaited_once_with({"type": "interrupt"}, partition=jobs[1]["id"])
        self.control.broadcast = AsyncMock()
        for job in jobs:
            await self.control.relay_event(job, {"type": "preview", "data": b"preview"})
        self.control.broadcast.assert_awaited_once_with(b"preview", "other")

    async def test_browser_receives_its_preview_during_an_mcp_job(self):
        browser = self.control.journal.enqueue({"prompt": {"1": {}}, "client_id": "browser"})
        mcp = self.control.journal.enqueue({"prompt": {"1": {}}})
        browser["status"] = mcp["status"] = "running"
        async with self.client.ws_connect("/ws?clientId=browser") as socket:
            await socket.receive_json()  # Initial queue status.
            await self.control.relay_event(mcp, {"type": "preview", "data": b"mcp preview"})
            await self.control.relay_event(browser, {"type": "preview", "data": b"browser preview"})
            await self.control.broadcast(b"end", "browser")
            self.assertEqual(await socket.receive_bytes(timeout=2), b"browser preview")
            self.assertEqual(await socket.receive_bytes(timeout=2), b"end")

    async def test_preview_is_visible_while_a_same_client_job_cannot_generate(self):
        body = {"prompt": {"1": {}}, "client_id": "browser"}
        sender = self.control.journal.enqueue(body)
        peer = self.control.journal.enqueue(body)
        sender["status"] = "running"
        peer.update(allocation="attempt", allocation_granted=False)
        self.control.broadcast = AsyncMock()
        for status in ("running", "unknown"):
            with self.subTest(status=status):
                peer["status"] = status
                self.control.broadcast.reset_mock()
                await self.control.relay_event(sender, {"type": "preview", "data": b"preview"})
                self.control.broadcast.assert_awaited_once_with(b"preview", "browser")

    async def test_spawn_failure_keeps_dispatch_intent_and_prevents_second_job(self):
        job = self.control.journal.enqueue({"prompt": {"1": {}}})
        self.worker.spawn.aio.side_effect = RuntimeError("connection lost after send")
        with self.assertRaises(RuntimeError):
            await self.control.spawn(job, "generate")
        disk = Journal(Path(self.temp.name))
        disk.recover()
        self.assertEqual(disk.data["jobs"][job["id"]]["status"], "unknown")
        self.assertIsNone(disk.next_job())

    async def test_denied_current_allocation_unblocks_queue_after_ambiguous_spawn(self):
        job = self.control.journal.enqueue({"prompt": {"1": {}}})
        following = self.control.journal.enqueue({"prompt": {"2": {}}})
        self.worker.spawn.aio.side_effect = [RuntimeError("lost spawn reply"), SimpleNamespace(object_id="fc-next")]
        with self.assertRaisesRegex(RuntimeError, "lost spawn reply"):
            await self.control.dispatch_jobs()
        await self.control.relay_event(job, {"type": "allocation_ready", "allocation": "superseded"})
        await self.control.dispatch_jobs()
        self.assertEqual(job["status"], "unknown")
        self.assertEqual(following["status"], "queued")

        await self.control.relay_event(job, {"type": "allocation_ready", "allocation": job["allocation"]})
        self.commands.put.aio.assert_awaited_with("stop", partition=job["allocation"], partition_ttl=240)
        # Recovery must still finish this attempt if the worker already consumed "stop".
        self.control.journal = Journal(Path(self.temp.name))
        await self.control.dispatch_jobs()
        jobs = self.control.journal.data["jobs"]
        self.assertEqual(jobs[job["id"]]["status"], "failed")
        self.assertEqual(jobs[job["id"]]["history"]["status"]["status_str"], "error")
        self.assertEqual(jobs[following["id"]]["status"], "running")

    async def test_session_gpu_alias_counts_named_pool_but_dispatches_to_session_worker(self):
        for device in ("L4", "L40S"):
            pools = {}
            def lookup(app, name):
                pools[name] = SimpleNamespace(spawn=remote_mock(SimpleNamespace(object_id="fc-test")),
                    get_current_stats=remote_mock(SimpleNamespace(num_total_runners=0, backlog=0)))
                return pools[name]
            def session(app, name):
                method = lookup(app, name)
                return lambda: SimpleNamespace(run=method)
            with (patch("modal.Function.from_name", side_effect=lookup),
                  patch("modal.Cls.from_name", side_effect=session)):
                self.control.workers = gpu.deployed_workers("test", device)
            named_pool = pools[gpu.WORKERS[device]]
            named_pool.get_current_stats.aio.return_value = SimpleNamespace(num_total_runners=1, backlog=0)
            self.control.gpu_stats_expiry = 0
            self.assertEqual((await self.control.gpu_status())["containers"], 1)
            job = self.control.journal.enqueue({"prompt": {"1": {}}})
            job.update(gpu=device, gpu_reason="manual")
            await self.control.spawn(job, "generate")
            pools[gpu.SESSION_WORKER].spawn.aio.assert_awaited_once()


    async def test_progress_counts_finished_non_output_nodes_and_preserves_real_outputs(self):
        job = self.control.journal.enqueue({"prompt": {str(n): {} for n in range(1, 5)}})
        self.control.broadcast = AsyncMock()
        async def relay(kind, data):
            await self.control.relay_event(job, {"type": "event", "event": {"type": kind, "data": data}})
        await relay("execution_cached", {"prompt_id": job["id"], "nodes": ["1"]})
        output = {"images": [{"filename": "real.png", "type": "output", "subfolder": ""}]}
        await relay("executed", {"prompt_id": job["id"], "node": "4", "output": output})
        states = {"1": {"state": "finished"}, "2": {"state": "finished"},
                  "3": {"state": "running", "value": 1, "max": 4},
                  "4": {"state": "finished"}, "expanded-child": {"state": "finished"}}
        for _ in range(2):
            await relay("progress_state", {"prompt_id": job["id"], "nodes": states})
        await relay("progress_state", {"prompt_id": "another-job", "nodes": {"3": {"state": "finished"}}})
        emitted = [call.args[0] for call in self.control.broadcast.call_args_list]
        completed = [event["data"] for event in emitted if event["type"] == "executed"]
        self.assertEqual(completed, [{"prompt_id": job["id"], "node": "2", "display_node": "2", "output": {}}])
        # The native frontend now counts cached node 1 + completed node 2 (50%).
        self.assertEqual(len({"1"} | {event["node"] for event in completed}) / 4, 0.5)
        self.assertEqual(job["deferred_events"][0]["data"]["output"], output)

    async def test_speaker_is_visible_before_completion_and_retrievable_after_retirement(self):
        from comfy_split import input_media

        job = self.control.journal.enqueue({"prompt": {"1": {}}}, request_id="speaker-test")
        job.update(backend="voice", status="running", gpu="CPU")
        history = {"outputs": {}, "model": "irodori", "speaker_file": "sample.voice.gguf"}

        async def reload_input():
            self.assertTrue(input_media._lock.locked())
            self.assertEqual(job["status"], "running")

        self.volumes["input"].reload.aio.side_effect = reload_input
        await self.control.finish(job, {"status": "completed", "history": history})
        self.volumes["input"].reload.aio.assert_awaited_once()
        for retired in (False, True):
            if retired:
                self.control.journal.retire([job["id"]])
                await self.control.persist()
                self.control.journal = Journal(Path(self.temp.name))
                self.assertEqual(self.control.journal.data["retired_jobs"][job["id"]]["history"],
                                 {"model": "irodori", "speaker_file": "sample.voice.gguf"})
            response = await self.client.post("/_remote_mcp/progress", json={"prompt_id": job["id"]},
                                              headers={"X-Modal-Execution-Mode": "split", "X-Split-Remote-Tool": "1"})
            self.assertEqual(response.status, 200)
            progress = await response.json()
            self.assertEqual(progress["status"], "completed")
            self.assertEqual(progress["speaker_file"], "sample.voice.gguf")

    async def test_terminal_event_waits_for_files_and_readable_history_even_with_backlog(self):
        job = self.control.journal.enqueue({"prompt": {"1": {}}, "client_id": "browser"})
        job["status"] = "running"
        history = {"outputs": {"1": {"images": [{"filename": "saved.png"}]}},
                   "status": {"status_str": "success", "messages": [
                       ["execution_success", {"prompt_id": job["id"], "timestamp": 123}]]}}
        success = {"type": "event", "event": {"type": "execution_success", "data": {"prompt_id": job["id"]}}}
        progress = {"type": "event", "event": {"type": "progress", "data": {"value": 1, "max": 2}}}
        self.events.get_many.aio.side_effect = [[progress] * 100, [success]]
        self.control.broadcast = AsyncMock()
        ready = asyncio.Event()
        self.volumes["output"].reload.aio.side_effect = ready.wait
        task = asyncio.create_task(self.control.finish(job, {"status": "completed", "history": history}))
        await asyncio.sleep(0)
        self.assertEqual(job["status"], "running")
        self.assertTrue(all(call.args[0]["type"] == "progress" for call in self.control.broadcast.call_args_list))
        async def visible(event, client_id=None):
            self.assertEqual(Journal(Path(self.temp.name)).history()[job["id"]]["outputs"], history["outputs"])
        self.control.broadcast.side_effect = visible
        ready.set()
        await task
        self.assertEqual(job["status"], "completed")
        self.assertEqual(Journal(Path(self.temp.name)).history()[job["id"]], job_history(job))
        kinds = [call.args[0]["type"] for call in self.control.broadcast.call_args_list]
        self.assertEqual(kinds[-4:], ["executed", "execution_success", "executing", "status"])
        self.assertEqual(kinds.count("execution_success"), 1)
        self.assertEqual(self.events.get_many.aio.await_count, 2)

    async def test_worker_failure_has_valid_history_and_error_notification(self):
        job = self.control.journal.enqueue({"prompt": {"1": {}}})
        self.control.broadcast = AsyncMock()
        await self.control.finish(job, {"status": "failed", "error": "worker stopped"})
        event = self.control.broadcast.call_args_list[0].args[0]
        self.assertEqual(event["type"], "execution_error")
        self.assertEqual(event["data"]["exception_message"], "worker stopped")
        self.assertEqual(event["data"]["node_id"], "")
        self.assertIn("create_time", job["history"]["prompt"][3])

    async def test_mode_switch_refuses_queued_jobs(self):
        self.control.journal.enqueue({"prompt": {"1": {}}})
        response = await self.client.post("/split/mode", json={"mode": "legacy"})
        self.assertEqual(response.status, 409)
        self.worker.spawn.aio.assert_not_awaited()

    async def test_legacy_uses_same_gpu_function_and_hides_token(self):
        response = await self.client.post("/split/mode", json={"mode": "legacy"})
        self.assertEqual(response.status, 202)
        session = self.control.journal.data["session"]
        self.assertEqual(session["status"], "queued")
        started = asyncio.Event()
        async def spawn(spec):
            started.set()
            return SimpleNamespace(object_id="fc-test")
        self.worker.spawn.aio.side_effect = spawn
        self.control.read_result = AsyncMock(return_value=None)
        self.control.cleanup_storage = AsyncMock()
        task = asyncio.create_task(self.control.dispatch())
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.worker.spawn.aio.assert_awaited_once()
        spec = self.worker.spawn.aio.call_args.args[0]
        self.assertEqual(spec["operation"], "legacy")
        state = await (await self.client.get("/split/status")).json()
        self.assertNotIn(spec["token"], json.dumps(state))

    async def test_failed_environment_does_not_change_active_revision(self):
        self.control.journal.data["candidate"] = {"version": "env-broken", "status": "validating"}
        self.control.candidate = SimpleNamespace(url=self.control.cpu.url, stop=AsyncMock())
        # Missing verified Manager queue status must fail before GPU validation.
        with (patch("asyncio.create_subprocess_exec", side_effect=RuntimeError("bad dependency")),
              self.assertLogs("comfy_split.gateway", level="ERROR")):
            await self.control.apply_environment()
        self.assertEqual(self.control.journal.data["environment"], "base")
        self.assertEqual(self.control.journal.data["candidate"]["status"], "failed")
        self.assertEqual(self.control.journal.data["candidate"]["error"], "Unrecognized Manager queue status")
        self.worker.spawn.aio.assert_not_awaited()

    async def test_mode_is_not_ready_until_cpu_has_restarted(self):
        self.control.journal.data.update(mode="legacy", session={"stopping": True})
        ready = asyncio.Event()
        self.control.cpu.start.side_effect = lambda *_args, **_kwargs: None
        async def delayed_start(*_args, **_kwargs):
            await ready.wait()
        self.control.cpu.start.side_effect = delayed_start
        task = asyncio.create_task(self.control.end_legacy({"status": "completed"}))
        await asyncio.sleep(0)
        self.assertEqual(self.control.journal.data["mode"], "legacy")
        ready.set()
        await task
        self.assertEqual(self.control.journal.data["mode"], "split")

    async def test_environment_recovery_reuses_existing_gpu_result(self):
        self.control.journal.data["candidate"] = {"version": "env-test", "status": "validating"}
        self.control.journal.data["session"] = {"id": "validation", "operation": "validate",
            "call_id": "fc-existing", "result": {"status": "completed", "catalog": {"nodes": [], "objects": {}}}}
        self.control.candidate = SimpleNamespace(stop=AsyncMock(), start=AsyncMock(),
                                                catalog=AsyncMock(return_value={"nodes": []}))
        checked = SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b"", None)))
        with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=checked)), \
             patch("comfy_split.gateway.environment_path", return_value=Path(self.temp.name) / "candidate"):
            await self.control.apply_environment(resume=True)
        self.assertEqual(self.control.journal.data["environment"], "env-test")
        self.assertIsNone(self.control.journal.data["session"])
        self.worker.spawn.aio.assert_not_awaited()

    async def test_plain_prompt_is_idempotent_and_optional_endpoints_are_absent(self):
        self.assertEqual(self.control.plugins, [])
        body = {"prompt": {"1": {"class_type": "SaveImage", "inputs": {}}}}
        responses = [await self.client.post("/prompt", json=body, headers={"Idempotency-Key": "plain"}) for _ in range(2)]
        self.assertEqual([r.status for r in responses], [200, 200])
        self.assertEqual((await responses[0].json())["prompt_id"], (await responses[1].json())["prompt_id"])
        for path in [route for source in EXTENSIONS.values() for route in source["guarded_routes"]] + [source["prefix"] + "catalog" for source in INTEGRATIONS.values()]:
            self.assertEqual((await self.client.get(path)).status, 404)
        self.worker.spawn.aio.assert_not_awaited()

    async def test_disabled_adapter_rejects_before_acceptance(self):
        response = await self.client.post("/prompt", json={"prompt": {
            "1": {"class_type": ADAPTER["node_prefix"] + "Text", "inputs": {}}}})
        self.assertEqual(response.status, 409)
        self.assertEqual(self.control.journal.data["jobs"], {})
        self.worker.spawn.aio.assert_not_awaited()

    async def test_optional_observer_failure_does_not_block_native_events(self):
        def broken(_event):
            raise RuntimeError("Extension failure")
        self.control.plugins = [SimpleNamespace(event=broken)]
        socket = SimpleNamespace(send_json=AsyncMock())
        self.control.sockets = {"native": [socket]}
        event = {"type": "progress", "data": {"value": 1, "max": 2}}
        with self.assertLogs("comfy_split.gateway", level="ERROR"):
            await self.control.broadcast(event)
        socket.send_json.assert_awaited_once_with(event)

    async def test_extension_events_preserve_targeted_and_global_recipients(self):
        events = [{"type": name} for name in ("source", "derived", "nested")]
        def additional(event):
            return {"source": [events[1]], "derived": [events[2]]}.get(event["type"], [])
        self.control.plugins = [SimpleNamespace(event=additional)]
        first = SimpleNamespace(send_json=AsyncMock())
        second = SimpleNamespace(send_json=AsyncMock())
        self.control.sockets = {"first": [first], "second": [second]}
        for recipient in ("first", None):
            with self.subTest(recipient=recipient):
                first.send_json.reset_mock()
                second.send_json.reset_mock()
                await self.control.broadcast(events[0], recipient)
                delivered = [call.args[0] for call in first.send_json.call_args_list]
                self.assertEqual(delivered, list(reversed(events)))
                other = [call.args[0] for call in second.send_json.call_args_list]
                self.assertEqual(other, delivered if recipient is None else [])


class RoutingTests(unittest.TestCase):
    def test_api_prefix_normalization(self):
        self.assertEqual(api_path("/api/prompt"), "/prompt")
        self.assertEqual(api_path("/apiculture"), "/apiculture")
