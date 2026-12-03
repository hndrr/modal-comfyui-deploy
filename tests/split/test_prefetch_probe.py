import json
import os
import unittest
from unittest.mock import AsyncMock, patch

from scripts.split_prefetch import probe


class PrefetchProbeTests(unittest.IsolatedAsyncioTestCase):
    async def test_unverified_inputs_use_the_regular_worker(self):
        prompt = {"1": {"class_type": "KSampler", "inputs": {"steps": 4, "seed": 100}}}
        manifest = {"gpu": "RTX-PRO-6000", "environment": "env-test", "comfy_revision": "revision",
                    "graphs": {probe.graph_digest(prompt): ["text_encoders/test.safetensors"]}}
        prompt["1"]["inputs"]["seed"] += 1
        self.assertIn(probe.graph_digest(prompt), manifest["graphs"])
        spec = {"operation": "generate", "environment": "env-test", "body": {"prompt": prompt}}
        for device, version, steps in (("L4", "revision", 4), ("RTX-PRO-6000", "new", 4),
                                       ("RTX-PRO-6000", "revision", 6)):
            with self.subTest(device=device, version=version, steps=steps):
                prompt["1"]["inputs"]["steps"] = steps
                with (patch.object(probe.Path, "read_text", return_value=json.dumps(manifest)),
                      patch.dict(os.environ, {"SPLIT_COMFYUI_REVISION": version}),
                      patch("comfy_split.worker.run_worker", new_callable=AsyncMock) as worker):
                    await probe.run(spec, None, None, {}, gpu=device)
                    worker.assert_awaited_once_with(spec, None, None, {})
