"""Focused unit and gateway tests for the dedicated MiniMax-H3 tela backend."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import AioHTTPTestCase

from comfy_split import gateway, media_server, tela
from tests.split.support import remote_mock, volume_mocks


def _seed_models(models_root: Path, input_root: Path) -> None:
    (models_root / "diffusion_models").mkdir(parents=True, exist_ok=True)
    (models_root / "text_encoders").mkdir(parents=True, exist_ok=True)
    (models_root / "loras").mkdir(parents=True, exist_ok=True)
    input_root.mkdir(parents=True, exist_ok=True)
    for name in (
        tela.DEFAULT_CHECKPOINTS["fl2va"],
        tela.DEFAULT_CHECKPOINTS["ref2va"],
        tela.DEFAULT_CHECKPOINTS["image"],
        "minimax-h3-fl2va-nvfp4.safetensors",
    ):
        (models_root / "diffusion_models" / name).write_bytes(b"dit")
    (models_root / "text_encoders" / tela.REQUIRED_TEXT_ENCODER).write_bytes(b"te")
    for name in (
        "minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors",
        "pika_h3_flex_ref2va_v1_bf16.safetensors",
    ):
        (models_root / "loras" / name).write_bytes(b"lora")
    (input_root / "start.png").write_bytes(b"png")
    (input_root / "ref.png").write_bytes(b"png")


class TelaValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.models = root / "models"
        self.inputs = root / "input"
        _seed_models(self.models, self.inputs)

    def tearDown(self):
        self.tmp.cleanup()

    def test_presets_and_command_generation(self):
        spec, device, _ = tela.validate_request(
            {
                "mode": "fl2va",
                "preset": "fl2va_turbo8",
                "prompt": "sunlight across wall",
                "first_frame": "start.png",
                "width": 832,
                "height": 480,
                "frames": 124,
                "seed": 100,
            },
            models_root=self.models,
            input_root=self.inputs,
        )
        self.assertEqual(device, "RTX-PRO-6000")
        self.assertEqual(spec["sampler"], "euler")
        self.assertEqual(spec["shift"], "6/3")
        self.assertEqual(spec["loras"][0]["name"], "minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors")
        cmd = tela.build_serve_command(spec)
        self.assertIn("--spark", cmd)
        self.assertIn("on", cmd)
        self.assertIn("--knots", cmd)
        payload = tela.build_render_payload(spec, Path("/tmp/out.mp4"), input_root=self.inputs)
        self.assertEqual(payload["first_frame"], str(self.inputs / "start.png"))
        self.assertEqual(payload["width"], 832)
        self.assertEqual(payload["frames"], 124)

    def test_validation_rejects_traversal_missing_files_and_incompatible_options(self):
        cases = [
            {"mode": "fl2va", "prompt": "ok", "checkpoint": "../escape.safetensors"},
            {"mode": "fl2va", "prompt": "ok", "first_frame": "/etc/passwd"},
            {"mode": "fl2va", "prompt": "ok", "first_frame": "missing.png"},
            {"mode": "fl2va", "prompt": "ok", "first_frame": "start.png", "refs": ["ref.png"]},
            {"mode": "fl2va", "prompt": "ok", "checkpoint": "minimax-h3-fl2va-nvfp4.safetensors", "gpu": "L40S"},
            {"mode": "fl2va", "prompt": "ok", "quant": {"dit": "nvfp4"}, "gpu": "L40S"},
            {"mode": "image", "prompt": "ok", "audio": "generate"},
            {"mode": "image", "prompt": "ok", "frames": 22},
            {"mode": "fl2va", "prompt": "ok", "width": 500, "height": 500},
        ]
        for body in cases:
            with self.subTest(body=body):
                with self.assertRaises(ValueError):
                    tela.validate_request(body, models_root=self.models, input_root=self.inputs)


class TelaWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_tela_worker_publishes_output_and_keeps_return_under_8kib(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output_dir = root / "output"
            jobs_dir = root / "jobs"
            state_dir = root / "state"
            output_dir.mkdir()
            jobs_dir.mkdir()
            state_dir.mkdir()

            vols = volume_mocks("input", "output", "data", "models")
            emitted = []
            events = SimpleNamespace(put=SimpleNamespace(aio=AsyncMock(side_effect=lambda v, **kw: emitted.append(v))))
            commands = SimpleNamespace(
                get=remote_mock("run"),
                get_many=remote_mock([]),
            )

            def fake_http(url, payload=None, timeout=60.0):
                out_path = Path(payload["out"])
                out_path.write_bytes(b"\x00\x00\x00\x18ftypmp42fakevideo")
                return {"ok": True, "out": str(out_path), "wall_ms": 12300.0, "dit_ms": 9900.0, "frames": 124}

            fake_server = tela.TelaServer()
            fake_server.ensure_ready = AsyncMock()
            fake_server.stop = AsyncMock()

            spec = {
                "id": "11111111-1111-4111-8111-111111111111",
                "operation": "generate",
                "backend": "tela",
                "allocation": "alloc-1",
                "models_revision": "rev-1",
                "tela": {
                    "mode": "fl2va",
                    "checkpoint": tela.DEFAULT_CHECKPOINTS["fl2va"],
                    "loras": [],
                    "prompt": "test prompt",
                    "prompt_neg": "",
                    "frames": 124,
                    "seed": 42,
                    "output_format": "mp4",
                    "quant": {"vae_video_dec": "int8"},
                    "spark": True,
                    "audio": "generate",
                },
            }

            with (
                patch.object(tela, "OUTPUT", output_dir),
                patch.object(tela, "JOBS", jobs_dir),
                patch.object(tela, "STATE", state_dir),
                patch.object(tela, "server", fake_server),
                patch.object(tela, "_http_json", side_effect=fake_http),
            ):
                result = await tela.run_tela_worker(spec, events, commands, vols, device="RTX-PRO-6000")

            self.assertEqual(result["status"], "completed")
            # Ensure sync/async Modal RPC payload fits well below the 8 KiB spawn() limit.
            self.assertLess(len(json.dumps(result).encode()), 8192)
            rows = media_server.output_rows({"history": result["history"]})
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["kind"], "video")
            saved_file = output_dir / rows[0]["subfolder"] / rows[0]["filename"]
            self.assertTrue(saved_file.is_file())
            self.assertTrue((jobs_dir / (spec["id"] + ".json")).is_file())
            vols["output"].commit.aio.assert_awaited()

    async def test_run_tela_worker_interrupt_cancels_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output_dir, jobs_dir, state_dir = root / "output", root / "jobs", root / "state"
            for d in (output_dir, jobs_dir, state_dir):
                d.mkdir()
            vols = volume_mocks("input", "output", "data", "models")
            events = SimpleNamespace(put=remote_mock())
            commands = SimpleNamespace(
                get=remote_mock("run"),
                get_many=remote_mock([{"type": "interrupt"}]),
            )

            def slow_http(url, payload=None, timeout=60.0):
                import time
                time.sleep(5)
                return {"ok": True}

            fake_server = tela.TelaServer()
            fake_server.ensure_ready = AsyncMock()
            fake_server.stop = AsyncMock()

            spec = {
                "id": "22222222-2222-4222-8222-222222222222",
                "operation": "generate",
                "backend": "tela",
                "models_revision": "rev-1",
                "tela": {
                    "mode": "image",
                    "checkpoint": tela.DEFAULT_CHECKPOINTS["image"],
                    "loras": [],
                    "prompt": "test",
                    "prompt_neg": "",
                    "frames": 1,
                    "seed": 7,
                    "output_format": "png",
                    "quant": {},
                    "spark": False,
                },
            }

            with (
                patch.object(tela, "OUTPUT", output_dir),
                patch.object(tela, "JOBS", jobs_dir),
                patch.object(tela, "STATE", state_dir),
                patch.object(tela, "server", fake_server),
                patch.object(tela, "_http_json", side_effect=slow_http),
            ):
                result = await tela.run_tela_worker(spec, events, commands, vols, device="L40S")

            self.assertEqual(result["status"], "cancelled")
            fake_server.stop.assert_awaited()


class TelaGatewayTests(AioHTTPTestCase):
    async def get_application(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.models = root / "models"
        self.inputs = root / "input"
        self.state = root / "state"
        _seed_models(self.models, self.inputs)
        self.state.mkdir()

        self.comfy_worker = SimpleNamespace(
            spawn=remote_mock(SimpleNamespace(object_id="fc-comfy")),
            get_current_stats=remote_mock(SimpleNamespace(num_total_runners=0, backlog=0)),
        )
        self.tela_rtx = SimpleNamespace(
            spawn=remote_mock(SimpleNamespace(object_id="fc-tela-rtx")),
            get_current_stats=remote_mock(SimpleNamespace(num_total_runners=1, backlog=0)),
        )
        self.tela_l40s = SimpleNamespace(
            spawn=remote_mock(SimpleNamespace(object_id="fc-tela-l40s")),
            get_current_stats=remote_mock(SimpleNamespace(num_total_runners=0, backlog=0)),
        )
        self.volumes = volume_mocks("input", "output", "data", "models", "environment")
        self.control = gateway.Controller(
            self.comfy_worker,
            SimpleNamespace(put=remote_mock(), get_many=remote_mock([])),
            SimpleNamespace(put=remote_mock()),
            self.volumes,
            root=self.state,
            extensions=[],
            tela_workers={"RTX-PRO-6000": self.tela_rtx, "L40S": self.tela_l40s},
        )
        self.control.status = AsyncMock()
        app = gateway.web.Application()
        app.router.add_route("*", "/{path:.*}", self.control.handle)
        return app

    async def tearDownAsync(self):
        await super().tearDownAsync()
        self.tmp.cleanup()

    async def test_h3_endpoint_requires_remote_mcp_auth_and_routes_to_tela_worker(self):
        mounts = {**gateway.storage.MOUNTS, "models": str(self.models), "input": str(self.inputs)}
        with patch.dict(gateway.storage.MOUNTS, mounts):
            unauth = await self.client.post("/_remote_mcp/h3", json={"mode": "image", "prompt": "hi"})
            self.assertEqual(unauth.status, 403)

            headers = {
                "X-Split-Remote-Tool": "1",
                "X-Modal-Execution-Mode": "split",
                "Idempotency-Key": "remote-mcp:h3-1",
            }
            payload = {"mode": "image", "preset": "image_pdd6", "prompt": "courtyard", "seed": -1}
            first = await self.client.post("/_remote_mcp/h3", headers=headers, json=payload)
            self.assertEqual(first.status, 200)
            receipt1 = await first.json()
            self.assertEqual(receipt1["backend"], "tela")
            self.assertEqual(receipt1["gpu"], "RTX-PRO-6000")

            # Same request_id with seed=-1 replays the original receipt idempotently.
            replay = await self.client.post("/_remote_mcp/h3", headers=headers, json=payload)
            self.assertEqual(replay.status, 200)
            self.assertEqual((await replay.json())["prompt_id"], receipt1["prompt_id"])

            # Different payload with the same request_id is rejected with 409.
            conflict = await self.client.post(
                "/_remote_mcp/h3", headers=headers, json={**payload, "prompt": "different"}
            )
            self.assertEqual(conflict.status, 409)

            # Dispatch routes exclusively to tela_worker_rtx, never ComfyUI worker.
            job = self.control.journal.data["jobs"][receipt1["prompt_id"]]
            await self.control.spawn(job, "generate")
            self.tela_rtx.spawn.aio.assert_awaited_once()
            self.comfy_worker.spawn.aio.assert_not_awaited()
            spawned_spec = self.tela_rtx.spawn.aio.call_args.args[0]
            self.assertEqual(spawned_spec["backend"], "tela")
            self.assertGreater(spawned_spec["tela"]["seed"], 0)

            # gpu_status counts running tela workers too.
            status = await self.control.gpu_status()
            self.assertEqual(status["containers"], 1)


if __name__ == "__main__":
    unittest.main()
