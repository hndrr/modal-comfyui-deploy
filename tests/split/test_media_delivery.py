import asyncio
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch
import uuid

from aiohttp import web
from aiohttp.test_utils import TestServer

from comfy_split import gateway, media_delivery, media_server, storage
from tests.split.support import remote_mock, volume_mocks


TOKEN = "a" * 48
VALID_JSON = json.dumps({"origin": "https://media.example.test", "source_id": "comfy-split", "token": TOKEN})


class MediaDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def test_load_config_validates_boundary_and_api_origin_override(self):
        self.assertIsNone(media_delivery.load_config({}))
        cfg = media_delivery.load_config({"MEDIA_DELIVERY": VALID_JSON})
        self.assertEqual(cfg, media_delivery.DeliveryConfig("https://media.example.test", "comfy-split", TOKEN))
        overridden = media_delivery.load_config({
            "MEDIA_DELIVERY": VALID_JSON,
            "MEDIA_DELIVERY_API_ORIGIN": "https://api.media.example.test/",
        })
        self.assertEqual(overridden.origin, "https://api.media.example.test")
        for invalid in (
            "not-json",
            json.dumps({"origin": "http://media.example.test", "source_id": "comfy-split", "token": TOKEN}),
            json.dumps({"origin": "https://media.example.test/path", "source_id": "comfy-split", "token": TOKEN}),
            json.dumps({"origin": "https://media.example.test:8443", "source_id": "comfy-split", "token": TOKEN}),
            json.dumps({"origin": "https://media.example.test", "source_id": "local", "token": TOKEN}),
            json.dumps({"origin": "https://media.example.test", "source_id": "comfy-split", "token": "short"}),
            json.dumps({"origin": "https://media.example.test", "source_id": "comfy-split", "token": TOKEN, "extra": 1}),
        ):
            with self.subTest(invalid=invalid), self.assertLogs("comfy_split.media_delivery", level="WARNING"):
                self.assertIsNone(media_delivery.load_config({"MEDIA_DELIVERY": invalid}))

    async def test_deliver_job_streams_new_outputs_with_matching_etag_and_skips_unsupported(self):
        registered = []
        uploaded = []
        media_id = str(uuid.uuid4())
        upload_id = str(uuid.uuid4())
        prompt_id = str(uuid.uuid4())

        async def handle_register(request):
            self.assertEqual(request.headers.get("Authorization"), f"Bearer {TOKEN}")
            body = await request.json()
            registered.append(body)
            if body["filename"].endswith("already.png"):
                return web.json_response({"status": "ready", "media_id": str(uuid.uuid4())})
            # Split the JSON across chunks: a single StreamReader.read() would only see the first part.
            payload = json.dumps({"status": "upload_required", "media_id": media_id, "upload_id": upload_id}).encode()
            response = web.StreamResponse(headers={"Content-Type": "application/json"})
            await response.prepare(request)
            await response.write(payload[:10])
            await asyncio.sleep(0.05)
            await response.write(payload[10:])
            await response.write_eof()
            return response

        async def handle_upload(request):
            self.assertEqual(request.headers.get("Authorization"), f"Bearer {TOKEN}")
            self.assertEqual(request.headers.get("X-Upload-Id"), upload_id)
            self.assertNotIn("Transfer-Encoding", request.headers)
            data = await request.read()
            self.assertEqual(request.headers.get("Content-Length"), str(len(data)))
            uploaded.append((request.match_info["media_id"], request.headers.get("Content-Type"), data))
            return web.json_response({"status": "ready", "media_id": media_id})

        app = web.Application()
        app.router.add_post("/v1/media", handle_register)
        app.router.add_put("/v1/media/{media_id}/content", handle_upload)
        with tempfile.TemporaryDirectory() as tmp:
            async with TestServer(app) as server:
                root = Path(tmp)
                day = root / "2026-12-04"
                day.mkdir()
                png = b"\x89PNG\r\n\x1a\n" + b"payload" * 100
                (day / "193000_12345678_new.png").write_bytes(png)
                (day / "193000_12345678_already.png").write_bytes(b"\x89PNG\r\n\x1a\nalready")
                (day / "193000_12345678_skip.mov").write_bytes(b"movdata")
                expected_etag = media_server.etag((day / "193000_12345678_new.png").stat())
                job = {
                    "id": prompt_id,
                    "status": "completed",
                    "history": {
                        "outputs": {
                            "9": {
                                "images": [
                                    {"type": "output", "subfolder": "2026-12-04", "filename": "193000_12345678_new.png"},
                                    {"type": "output", "subfolder": "2026-12-04", "filename": "193000_12345678_already.png"},
                                ],
                                "videos": [
                                    {"type": "output", "subfolder": "2026-12-04", "filename": "193000_12345678_skip.mov"},
                                ],
                            }
                        }
                    },
                }
                config = media_delivery.DeliveryConfig(str(server.make_url("")).rstrip("/"), "comfy-split", TOKEN)
                count = await media_delivery.deliver_job(config, root, job, asyncio.Lock())
        self.assertEqual(count, 2)
        self.assertEqual([r["output_path"] for r in registered], [
            "2026-12-04/193000_12345678_new.png",
            "2026-12-04/193000_12345678_already.png",
        ])
        self.assertEqual(registered[0]["source_etag"], expected_etag)
        self.assertEqual(registered[0]["remix_origin"], {"prompt_id": prompt_id, "index": 0})
        self.assertEqual(uploaded, [(media_id, "image/png", png)])

    async def test_large_videos_are_registered_up_to_the_single_put_limit(self):
        config = media_delivery.load_config({"MEDIA_DELIVERY": VALID_JSON})
        videos = []
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "clips").mkdir()
            for size in (100_000_001, 100_000_000, 75_000_000, 10_000_000):
                name = f"{size}.mp4"
                with (root / "clips" / name).open("wb") as file:
                    file.truncate(size)
                videos.append({"type": "output", "subfolder": "clips", "filename": name})
            job = {"id": str(uuid.uuid4()), "status": "completed",
                   "history": {"outputs": {"1": {"videos": videos}}}}
            reservation = {"status": "upload_required", "media_id": str(uuid.uuid4()), "upload_id": str(uuid.uuid4())}
            client = MagicMock()
            response = client.put.return_value.__aenter__.return_value
            response.status = 200
            response.content.read = AsyncMock(side_effect=[b'{"status":"ready"}', b""] * 3)
            with patch.object(media_delivery, "_register", return_value=(200, reservation, None)) as register, \
                 self.assertLogs("comfy_split.media_delivery", level="WARNING") as logs:
                count = await media_delivery.deliver_job(config, root, job, asyncio.Lock(), client=client)
        self.assertEqual(count, 3)
        self.assertIn(f"{job['id']} (clips/100000001.mp4)", logs.output[0])
        self.assertEqual([call.args[2]["size_bytes"] for call in register.await_args_list],
                         [100_000_000, 75_000_000, 10_000_000])
        self.assertEqual([call.args[3] for call in register.await_args_list],
                         [{"prompt_id": job["id"], "index": i} for i in (1, 2, 3)])
        self.assertEqual([call.kwargs["timeout"].total for call in client.put.call_args_list], [120, 90, 60])

    async def test_deliver_job_stops_cleanly_on_service_failure(self):
        calls = 0

        async def handle_register(request):
            nonlocal calls
            calls += 1
            return web.json_response({"error": {"code": "capacity_exceeded"}}, status=507)

        app = web.Application()
        app.router.add_post("/v1/media", handle_register)
        with tempfile.TemporaryDirectory() as tmp:
            async with TestServer(app) as server:
                root = Path(tmp)
                (root / "a.png").write_bytes(b"\x89PNG\r\n\x1a\na")
                (root / "b.png").write_bytes(b"\x89PNG\r\n\x1a\nb")
                job = {
                    "id": str(uuid.uuid4()),
                    "status": "completed",
                    "history": {"outputs": {"1": {"images": [
                        {"type": "output", "subfolder": "", "filename": "a.png"},
                        {"type": "output", "subfolder": "", "filename": "b.png"},
                    ]}}},
                }
                config = media_delivery.DeliveryConfig(str(server.make_url("")).rstrip("/"), "comfy-split", TOKEN)
                with self.assertLogs("comfy_split.media_delivery", level="WARNING"):
                    count = await media_delivery.deliver_job(config, root, job, asyncio.Lock())
        self.assertEqual(count, 0)
        self.assertEqual(calls, 1)

    async def test_deliver_job_skips_only_an_unreadable_original(self):
        registered = []
        uploaded = []

        async def handle_register(request):
            registered.append((await request.json())["output_path"])
            return web.json_response({"status": "upload_required", "media_id": str(uuid.uuid4()),
                                      "upload_id": str(uuid.uuid4())})

        async def handle_upload(request):
            uploaded.append(await request.read())
            return web.json_response({"status": "ready"})

        read_chunk = media_delivery._read_chunk

        def failing_read(root, path, *args):
            if path == "a.png":
                raise OSError(5, "Input/output error")
            return read_chunk(root, path, *args)

        app = web.Application()
        app.router.add_post("/v1/media", handle_register)
        app.router.add_put("/v1/media/{media_id}/content", handle_upload)
        with tempfile.TemporaryDirectory() as tmp:
            async with TestServer(app) as server:
                root = Path(tmp)
                (root / "a.png").write_bytes(b"\x89PNG\r\n\x1a\na")
                (root / "b.png").write_bytes(b"\x89PNG\r\n\x1a\nb")
                job = {
                    "id": str(uuid.uuid4()),
                    "status": "completed",
                    "history": {"outputs": {"1": {"images": [
                        {"type": "output", "subfolder": "", "filename": "a.png"},
                        {"type": "output", "subfolder": "", "filename": "b.png"},
                    ]}}},
                }
                config = media_delivery.DeliveryConfig(str(server.make_url("")).rstrip("/"), "comfy-split", TOKEN)
                with patch.object(media_delivery, "_read_chunk", failing_read), \
                     self.assertLogs("comfy_split.media_delivery", level="WARNING"):
                    count = await media_delivery.deliver_job(config, root, job, asyncio.Lock())
        self.assertEqual(registered, ["a.png", "b.png"])
        self.assertEqual(uploaded, [b"\x89PNG\r\n\x1a\nb"])
        self.assertEqual(count, 1)

    async def test_cancelled_read_keeps_output_lock_until_the_file_is_closed(self):
        lock = asyncio.Lock()
        started, release = threading.Event(), threading.Event()

        def slow_read():
            started.set()
            release.wait(5)

        task = asyncio.create_task(media_delivery._disk(lock, slow_read))
        await asyncio.to_thread(started.wait, 5)
        task.cancel()  # e.g. aiohttp cancelling the PUT body on timeout
        await asyncio.sleep(0.05)
        self.assertTrue(lock.locked())
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(lock.locked())

    async def test_controller_finish_schedules_delivery_and_tracks_background_work(self):
        started = asyncio.Event()
        release = asyncio.Event()
        delivered_jobs = []

        async def fake_deliver(config, output_root, job, lock):
            delivered_jobs.append((config, output_root, job, lock))
            started.set()
            await release.wait()
            return 1

        with tempfile.TemporaryDirectory() as tmp, \
             patch.dict(os.environ, {"MEDIA_DELIVERY": VALID_JSON}), \
             patch.object(media_delivery, "deliver_job", side_effect=fake_deliver):
            root = Path(tmp)
            volumes = volume_mocks()
            events = Mock(get_many=remote_mock([]))
            commands = Mock(put=remote_mock())
            controller = gateway.Controller(Mock(), events, commands, volumes, root=root, extensions=[])
            job = controller.journal.enqueue({"prompt": {"1": {"class_type": "SaveImage"}}})
            job["status"] = "running"
            with patch.object(storage, "MOUNTS", {**storage.MOUNTS, "output": str(root / "output")}):
                await controller.finish(job, {"status": "completed", "history": {"outputs": {"1": {"images": [
                    {"type": "output", "subfolder": "2026-12-04", "filename": "193000_abcd1234_out.png"}
                ]}}}})
                await asyncio.wait_for(started.wait(), timeout=2)
                self.assertTrue(controller.background_work())
                release.set()
                await asyncio.gather(*list(controller.delivery_tasks))
                self.assertFalse(controller.background_work())
        self.assertEqual(len(delivered_jobs), 1)
        self.assertEqual(delivered_jobs[0][2]["id"], job["id"])
        self.assertEqual(delivered_jobs[0][2]["status"], "completed")
        self.assertIs(delivered_jobs[0][3], controller.output_lock)
