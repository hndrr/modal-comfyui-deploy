import asyncio
import json
import os
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from comfy_split import runtime, worker as worker_module
from comfy_split.config import Settings
from comfy_split.state import write_json
from tests.split.support import remote_mock, volume_mocks


class WorkerProtocolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        settings = patch.dict(os.environ, Settings().environment())
        settings.start()
        self.addCleanup(settings.stop)

    async def test_real_comfy_protocol_submits_once_relays_and_interrupts(self):
        state = {"submitted": 0, "interrupted": False, "history_reads": 0}
        sockets = []
        process = runtime.ComfyProcess("gpu", 8188)
        output = {"3d": [{"filename": "preview.glb", "subfolder": "nested", "type": "temp"}],
                  "camera_info": [{"position": [1, 2, 3]}], "model_3d_info": [{"scale": [1, 1, 1]}]}

        async def ws(request):
            socket = web.WebSocketResponse()
            await socket.prepare(request)
            sockets.append(socket)
            async for _ in socket:
                pass
            return socket

        async def prompt(request):
            body = await request.json()
            state["submitted"] += 1
            self.assertEqual(body["client_id"], "job-1")
            for socket in sockets:
                await socket.send_json({"type": "progress", "data": {"value": 1, "max": 2}})
                await socket.send_bytes(b"preview")
            return web.json_response({"prompt_id": body["prompt_id"]})

        async def interrupt(request):
            state["interrupted"] = True
            return web.json_response({})

        async def history(request):
            state["history_reads"] += 1
            if state["history_reads"] < 2:
                return web.json_response({})
            async def tail():
                # Native history is committed just before the final WS frames.
                await asyncio.sleep(0.02)
                for socket in sockets:
                    await socket.send_json({"type": "progress", "data": {"value": 2, "max": 2}})
                    await socket.send_json({"type": "executed", "data": {
                        "node": "1", "prompt_id": "job-1", "output": output}})
                    await socket.send_json({"type": "executing", "data": {"node": None, "prompt_id": "job-1"}})
            asyncio.create_task(tail())
            return web.json_response({"job-1": {"outputs": {}, "status": {
                "status_str": "error", "messages": [["execution_interrupted", {}]]}}})

        app = web.Application()
        app.router.add_get("/ws", ws)
        app.router.add_post("/prompt", prompt)
        app.router.add_post("/interrupt", interrupt)
        app.router.add_get("/history/{id}", history)
        server = TestServer(app)
        await server.start_server()
        try:
            fake_process = SimpleNamespace(archive_temp=Mock(), durable_outputs=process.durable_outputs, url=str(server.make_url("/"))[:-1],
                                           process=SimpleNamespace(returncode=None))
            emit = AsyncMock()
            with patch.object(worker_module, "process", fake_process):
                async with ClientSession() as client:
                    result = await worker_module.generate(
                        {"id": "job-1", "body": {"prompt": {"1": {}}}}, client,
                        AsyncMock(return_value=[{"type": "interrupt"}]), emit)
            self.assertEqual(result["status"], "cancelled")
            self.assertEqual(state["submitted"], 1)
            self.assertTrue(state["interrupted"])
            types = [call.args[0]["type"] for call in emit.call_args_list]
            self.assertIn("event", types)
            self.assertIn("preview", types)
            progress = [call.args[0]["event"]["data"]["value"] for call in emit.call_args_list
                        if call.args[0].get("event", {}).get("type") == "progress"]
            self.assertEqual(progress, [1, 2])
            executed = [call.args[0]["event"]["data"]["output"] for call in emit.call_args_list
                        if call.args[0].get("event", {}).get("type") == "executed"]
            self.assertEqual(executed, [output])
        finally:
            await server.close()


class WorkerExecutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {**Settings().environment(),
            "SPLIT_PREFETCH_GPUS": "RTX-PRO-6000",
            "SPLIT_PREFETCH_ENVIRONMENT": "base"}))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.volumes = volume_mocks()
        self.process = SimpleNamespace(archive_temp=Mock(), durable_outputs=lambda x, *_: x,
            stage_output_inputs=Mock(), output_snapshot=Mock(return_value={}), publish_outputs=Mock(),
            url="http://unused.invalid", start=AsyncMock(), stop=AsyncMock(), version=None, has_generated=False)
        self.generate = AsyncMock(return_value={"status": "completed"})
        self.events = SimpleNamespace(put=remote_mock())
        self.enterContext(patch.object(worker_module, "process", self.process))
        self.enterContext(patch.object(worker_module, "JOBS", self.root))
        self.enterContext(patch.object(worker_module, "generate", self.generate))

    async def run_job(self, *, commands=None, device="RTX-PRO-6000", **extra):
        return await worker_module.run_worker(
            {"id": "job", "environment": "base", "operation": "generate", "body": {"prompt": {}}, **extra},
            self.events, commands or SimpleNamespace(get_many=remote_mock([])), self.volumes, device=device)

    async def test_optional_reader_failure_does_not_block_cold_gpu_generation(self):
        child = Mock(returncode=1, wait=AsyncMock(return_value=1))
        async def spawn(*args):
            self.assertTrue((self.root / "job.started.json").is_file())
            self.process.start.assert_not_awaited()
            return child
        with patch("asyncio.create_subprocess_exec", side_effect=spawn) as reader:
            result = await self.run_job(prefetch_candidates=[["removed.safetensors"]])
        reader.assert_awaited_once()
        child.wait.assert_awaited_once()
        self.process.start.assert_awaited_once_with("base", cpu=False, isolated_output=True)
        self.assertEqual(result["status"], "completed")

    async def test_warm_gpu_skips_prefetch(self):
        self.process.version = "base"
        with patch("asyncio.create_subprocess_exec") as spawn:
            result = await self.run_job(prefetch_candidates=[["model.safetensors"]])
        spawn.assert_not_awaited()
        self.assertEqual(result["status"], "completed")

    async def test_snapshot_preloaded_comfy_serves_first_job_without_prefetch(self):
        # Restored from a GPU memory snapshot: running, but no models revision yet.
        self.process.version, self.process.models_revision = "base", None
        with patch("asyncio.create_subprocess_exec") as spawn:
            result = await self.run_job(models_revision="rev-1", prefetch_candidates=[["model.safetensors"]])
        self.process.stop.assert_not_awaited()
        spawn.assert_not_awaited()
        self.volumes["models"].reload.aio.assert_awaited_once()
        self.assertEqual(self.process.models_revision, "rev-1")
        self.assertEqual(result["status"], "completed")

    async def test_first_generation_prefetches_non_te_once_then_skips_warm_followup(self):
        self.process.version, self.process.models_revision = "base", None
        child = Mock(returncode=0, wait=AsyncMock(return_value=0))
        candidates = [["text_encoders/te.safetensors"], ["diffusion_models/dit.safetensors"]]
        with patch("asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=child) as spawn:
            first = await self.run_job(models_revision="rev-1", prefetch_candidates=candidates)
            second = await self.run_job(models_revision="rev-1", prefetch_candidates=candidates)
        spawn.assert_awaited_once()
        self.assertIn("--stage", spawn.await_args.args)
        self.assertIn(json.dumps(["diffusion_models/dit.safetensors"]), spawn.await_args.args)
        self.assertNotIn(json.dumps(["text_encoders/te.safetensors"]), spawn.await_args.args)
        self.assertTrue(self.process.has_generated)
        self.assertEqual((first["status"], second["status"]), ("completed", "completed"))

    async def test_warm_comfy_restarts_after_models_change(self):
        self.process.version, self.process.models_revision = "base", "rev-0"
        await self.run_job(models_revision="rev-1")
        self.process.stop.assert_awaited()

    async def test_preload_pins_environment_or_falls_back_to_lazy_start(self):
        pins = self.root / "environments"
        # The CPU snapshot (or an earlier GPU snapshot) already pinned this environment.
        shared = pins / ".cpu-snapshots" / "deploy-1-base.json"
        write_json(shared, {"deployment": "deploy-1", "environment": "base", "created_at": 1})
        async def warmup_ok(request):
            return web.json_response({"seconds": 0.1, "steps": {}})
        app = web.Application()
        app.router.add_post("/_split/warmup", warmup_ok)
        server = TestServer(app)
        await server.start_server()
        try:
            self.process.url = str(server.make_url("/"))[:-1]
            with (patch.object(worker_module, "selected_environment", return_value="base"),
                  patch.object(worker_module, "ENVIRONMENTS", pins),
                  patch.dict(os.environ, {worker_module.DEPLOYMENT_ENV: "deploy-1"})):
                self.process.start.side_effect = RuntimeError("startup failed")
                await worker_module.preload(self.volumes)
                self.process.stop.assert_awaited_once()
                self.assertTrue(shared.is_file())
                self.volumes["environment"].commit.aio.assert_not_awaited()

                self.process.start.side_effect = None
                self.volumes["environment"].commit.aio.side_effect = RuntimeError("commit failed")
                await worker_module.preload(self.volumes)
                self.assertEqual(self.process.stop.await_count, 2)
                self.assertTrue(shared.is_file())

                self.volumes["environment"].commit.aio.reset_mock(side_effect=True)
                await worker_module.preload(self.volumes)
        finally:
            await server.close()
        self.process.start.assert_awaited_with("base", isolated_output=True)
        pin = json.loads((pins / ".cpu-snapshots" / "deploy-1-base.json").read_text())
        self.assertEqual((pin["deployment"], pin["environment"]), ("deploy-1", "base"))
        self.volumes["environment"].commit.aio.assert_awaited_once()

    async def test_preload_warms_gpu_logs_partial_failures_and_stops_on_timeout(self):
        pins = self.root / "environments"
        calls = []
        async def warmup_handler(request):
            calls.append(request.path)
            if len(calls) == 1:
                return web.json_response({
                    "seconds": 15.2,
                    "steps": {
                        "cublas_mm": {"ok": True, "seconds": 15.0},
                        "comfy_kitchen_nvfp4": {"ok": False, "seconds": 0.1, "error": "NoCapableBackendError: sm90"},
                    },
                })
            return web.Response(status=500, text="warmup error")
        app = web.Application()
        app.router.add_post("/_split/warmup", warmup_handler)
        server = TestServer(app)
        await server.start_server()
        events = []
        try:
            self.process.url = str(server.make_url("/"))[:-1]
            with (patch.object(worker_module, "selected_environment", return_value="base"),
                  patch.object(worker_module, "ENVIRONMENTS", pins),
                  patch.dict(os.environ, {worker_module.DEPLOYMENT_ENV: "deploy-1"}),
                  patch("builtins.print", side_effect=lambda line, **_: events.append(json.loads(line)))):
                await worker_module.preload(self.volumes)
                await worker_module.preload(self.volumes)
                with patch.object(worker_module, "ClientSession", side_effect=TimeoutError("120s")):
                    await worker_module.preload(self.volumes)
        finally:
            await server.close()
        self.assertEqual(calls, ["/_split/warmup", "/_split/warmup"])
        self.process.stop.assert_awaited_once()
        warmup_skipped = [e for e in events if e["event"] == "gpu_snapshot_warmup_skipped"]
        self.assertEqual(len(warmup_skipped), 1)
        self.assertIn("500", warmup_skipped[0]["error"])
        prepared = [e for e in events if e["event"] == "gpu_snapshot_prepared"]
        self.assertEqual(prepared[0]["warmup_failed_steps"], {"comfy_kitchen_nvfp4": "NoCapableBackendError: sm90"})
        self.assertEqual(prepared[1]["warmup_seconds"], None)
        self.assertEqual(prepared[1]["warmup_failed_steps"], {})
        skipped = [e for e in events if e["event"] == "gpu_snapshot_skipped"]
        self.assertEqual(len(skipped), 1)
        self.assertIn("warmup timed out", skipped[0]["error"])

    async def test_bridge_warmup_guards_cpu_and_busy_queue(self):
        import sys
        from importlib import import_module

        with patch.dict(os.environ, {"SPLIT_INTEGRATION": "0"}):
            warmup_mod = import_module("extensions.ComfyUI-Modal-Bridge.warmup")

        fake_queue = SimpleNamespace(get_current_queue=Mock(return_value=([], [])))
        fake_server = SimpleNamespace(PromptServer=SimpleNamespace(instance=SimpleNamespace(prompt_queue=fake_queue)))
        fake_torch = SimpleNamespace(cuda=SimpleNamespace(is_available=lambda: False))
        with patch.dict(sys.modules, {"server": fake_server, "torch": fake_torch}):
            with patch.dict(os.environ, {"SPLIT_CPU": "1"}):
                with self.assertRaises(web.HTTPForbidden):
                    await warmup_mod.warmup(None)
            with patch.dict(os.environ, {"SPLIT_CPU": "0"}):
                fake_queue.get_current_queue.return_value = ([["running"]], [])
                with self.assertRaises(web.HTTPConflict):
                    await warmup_mod.warmup(None)
                fake_queue.get_current_queue.return_value = ([], [])
                response = await warmup_mod.warmup(None)
        self.assertEqual(json.loads(response.text), {"skipped": "no_cuda"})

    async def test_restored_containers_get_their_own_receipt_and_temp_identifiers(self):
        self.process.temp_namespace = "captured"
        with patch.object(worker_module, "WORKER_ID", "captured"):
            await worker_module.restored()
            await self.run_job()
            receipt = json.loads((self.root / "job.started.json").read_text())
        self.assertNotEqual(receipt["worker_id"], "captured")
        self.assertNotEqual(self.process.temp_namespace, "captured")

    async def test_restored_comfy_is_reseeded_or_restarted(self):
        calls = []
        async def restore(request):
            calls.append(request.path)
            return web.json_response({"cpu_guard": False}, status=200 if len(calls) == 1 else 409)
        app = web.Application()
        app.router.add_post("/_split/restore", restore)
        server = TestServer(app)
        await server.start_server()
        try:
            self.process.version, self.process.url = "base", str(server.make_url("/"))[:-1]
            await worker_module.restored()
            self.process.stop.assert_not_awaited()
            await worker_module.restored()
            self.process.stop.assert_awaited_once()
        finally:
            await server.close()
        self.assertEqual(calls, ["/_split/restore"] * 2)

    async def test_superseded_allocation_exits_before_creating_shared_receipts(self):
        commands = SimpleNamespace(get=remote_mock("stop"), get_many=remote_mock([]))
        self.assertEqual((await self.run_job(commands=commands, allocation="old"))["status"], "cancelled")
        self.assertEqual(list(self.root.iterdir()), [])
        self.generate.assert_not_awaited()
        commands.get.aio.return_value = "run"
        self.assertEqual((await self.run_job(commands=commands, allocation="current"))["status"], "completed")
        self.generate.assert_awaited_once()

    async def test_warm_worker_reuses_unchanged_models_and_reloads_a_new_revision(self):
        self.process.version = "base"
        self.process.models_revision = "current"
        await self.run_job(models_revision="current")
        self.volumes["models"].reload.aio.assert_not_awaited()
        self.process.stop.assert_not_awaited()
        await self.run_job(models_revision="new")
        self.process.stop.assert_awaited_once()
        self.volumes["models"].reload.aio.assert_awaited_once()

    async def test_result_receipt_is_written_after_outputs_committed(self):
        sequence = []
        process = runtime.ComfyProcess("gpu", 8188)
        output = {"3d": [{"filename": name, "subfolder": "nested", "type": "temp"}
                         for name in ("preview.glb", "preview.spz")],
                  "camera_info": [{"position": [1, 2, 3], "target": [0, 0, 0]}],
                  "model_3d_info": [{"rotation": [0, 1, 0], "scale": [1, 1, 1]}]}
        original = deepcopy(output)
        expected = deepcopy(output)
        for item in expected["3d"]:
            item.update(type="output", subfolder=f".split-temp/{process.temp_namespace}/nested")
        self.generate.return_value = {"status": "completed", "history": {"outputs": {"1": output}}}
        self.process.archive_temp = process.archive_temp
        self.process.durable_outputs = process.durable_outputs

        def commit_outputs():
            self.assertFalse((self.root / "job.json").exists())
            for item in expected["3d"]:
                path = self.root / "output" / item["subfolder"] / item["filename"]
                self.assertEqual(path.read_bytes(), item["filename"].encode())
            sequence.append("output")

        def notify(event, **kwargs):
            if event["type"] == "worker_phase":
                sequence.append(event["phase"])
                return
            self.assertEqual(event, {"type": "result_ready"})
            receipt = json.loads((self.root / "job.json").read_text())
            self.assertEqual(receipt["history"]["outputs"], {"1": expected})
            sequence.append("result_ready")

        self.volumes["output"].commit.aio.side_effect = commit_outputs
        self.volumes["data"].commit.aio.side_effect = lambda: sequence.append("result")
        self.events.put.aio.side_effect = notify
        with tempfile.TemporaryDirectory() as directory:
            process.temp_root = Path(directory)
            source = process.temp_root / "temp/nested"
            source.mkdir(parents=True)
            for item in output["3d"]:
                (source / item["filename"]).write_bytes(item["filename"].encode())
            with patch.object(runtime, "TEMP_ARCHIVE", self.root / "output/.split-temp"):
                result = await self.run_job()
        self.assertEqual(sequence, ["result", "initializing", "saving", "output", "result", "result_ready"])
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(output, original)
        for item in expected["3d"]:
            path = self.root / "output" / item["subfolder"] / item["filename"]
            self.assertEqual(path.read_bytes(), item["filename"].encode())

    async def test_preempted_input_with_start_receipt_is_not_reexecuted(self):
        (self.root / "job.started.json").write_text("{}")
        result = await self.run_job()
        self.assertEqual(result["status"], "unknown")
        self.generate.assert_not_awaited()
        self.process.start.assert_not_awaited()

    async def test_cpu_worker_uses_shared_commit_protocol_without_retry_on_failure(self):
        self.generate.side_effect = RuntimeError("CUDA-only custom node")
        with (patch.object(worker_module, "CPU_WORKER", True),
              patch("asyncio.create_subprocess_exec") as spawn):
            result = await self.run_job(prefetch_candidates=[["model.safetensors"]])
        spawn.assert_not_awaited()
        self.process.start.assert_awaited_once_with("base", cpu=True, isolated_output=True)
        self.generate.assert_awaited_once()
        self.assertEqual(result["status"], "failed")
        self.assertIn("CUDA-only", result["error"])
        self.assertEqual(json.loads((self.root / "job.json").read_text())["status"], "failed")

    async def test_output_commit_failure_does_not_publish_completion(self):
        self.volumes["output"].commit.aio.side_effect = OSError("output commit failed")
        with self.assertRaisesRegex(OSError, "output commit failed"):
            await self.run_job()
        self.assertTrue((self.root / "job.started.json").exists())
        self.assertFalse((self.root / "job.json").exists())

    async def test_saved_output_survives_a_later_generation_error(self):
        process = runtime.ComfyProcess("gpu", 8188)
        process.output_directory = self.root / "generated"
        process.output_directory.mkdir()
        (process.output_directory / "previous.png").write_bytes(b"previous")
        self.process.output_snapshot = process.output_snapshot
        self.process.publish_outputs = process.publish_outputs

        def fail_after_save(*args):
            (process.output_directory / "partial.png").write_bytes(b"saved")
            raise TimeoutError("sampling timed out")

        self.generate.side_effect = fail_after_save
        fixed_tag = ("2026-12-04", "193000_job_")
        with patch.object(runtime, "OUTPUT", self.root / "output"), \
             patch.object(worker_module, "output_tag", return_value=fixed_tag):
            result = await self.run_job()
        self.assertEqual(result["status"], "failed")
        self.assertIn("sampling timed out", result["error"])
        published = self.root / "output" / "2026-12-04"
        self.assertEqual((published / "193000_job_partial.png").read_bytes(), b"saved")
        self.assertFalse((published / "193000_job_previous.png").exists())
        self.volumes["output"].commit.aio.assert_awaited_once()

    async def test_generation_and_output_publication_errors_are_both_reported(self):
        self.generate.side_effect = RuntimeError("sampling failed")
        self.process.publish_outputs.side_effect = OSError("copy failed")
        result = await self.run_job()
        self.assertEqual(result["status"], "failed")
        self.assertIn("sampling failed", result["error"])
        self.assertIn("copy failed", result["error"])

    async def test_warm_worker_skips_immutable_environment_and_closes_mapped_files(self):
        self.process.version = "base"
        self.volumes["models"].reload.aio.side_effect = [RuntimeError("there are open files preventing the operation"), None]
        result = await self.run_job()
        self.assertEqual(result["status"], "completed", result)
        self.volumes["environment"].reload.aio.assert_not_awaited()
        self.assertEqual(self.volumes["models"].reload.aio.await_count, 2)
        self.process.stop.assert_awaited_once()
