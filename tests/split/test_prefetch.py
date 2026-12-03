import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from comfy_split import prefetch, prefetch_reader


class PrefetchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.manifest = self.root / "manifest.json"
        self.enterContext(patch.object(prefetch, "MANIFEST", self.manifest))
        self.enterContext(patch.dict(prefetch.os.environ, {prefetch.REVISION_ENV: "a" * 40}))
        self.model = self.root / "weight.safetensors"
        self.model.write_bytes(b"example model")
        self.enterContext(patch.dict(prefetch.MOUNTS, models=str(self.root)))
        self.graph = {"1": {"class_type": "KSampler", "inputs": {"steps": 4, "seed": 100}}}
        self.spec = {"environment": "env-test", "body": {"prompt": self.graph}}
        self.manifest.write_text(json.dumps({
            "comfy_revision": "a" * 40, "environment": "env-test", "gpu": "RTX-PRO-6000",
            "graphs": {prefetch.graph_digest(self.graph): [self.model.name]},
        }))

    def test_registered_prompt_inputs_accept_new_text_for_any_node_type(self):
        manifest = json.loads(self.manifest.read_text())
        for kind, field in (("CLIPTextEncode", "text"), ("MiniMaxH3ImageToVideo", "prompt"),
                            ("ExampleEncoder", "caption")):
            with self.subTest(kind=kind):
                inputs = {"weights": "example.safetensors", field: "first prompt"}
                self.graph["2"] = {"class_type": kind, "inputs": inputs}
                fields = {kind: [field]}
                manifest["prompt_inputs"] = fields
                manifest["graphs"] = {prefetch.graph_digest(self.graph, fields): [self.model.name]}
                self.manifest.write_text(json.dumps(manifest))
                inputs[field] = "a different prompt"
                self.assertEqual(prefetch._configured_files(self.spec, "RTX-PRO-6000"), [self.model.name])
                inputs["weights"] = "other.safetensors"
                self.assertEqual(prefetch._configured_files(self.spec, "RTX-PRO-6000"), [])
                inputs["weights"] = "example.safetensors"
                inputs[field] = ["1", 0]
                self.assertEqual(prefetch._configured_files(self.spec, "RTX-PRO-6000"), [])

    def test_existing_manifest_keeps_exact_text_matching(self):
        self.graph["2"] = {"class_type": "CLIPTextEncode", "inputs": {"text": "first prompt"}}
        manifest = json.loads(self.manifest.read_text())
        manifest["graphs"] = {prefetch.graph_digest(self.graph): [self.model.name]}
        self.manifest.write_text(json.dumps(manifest))
        self.assertEqual(prefetch._configured_files(self.spec, "RTX-PRO-6000"), [self.model.name])
        self.graph["2"]["inputs"]["text"] = "different"
        self.assertEqual(prefetch._configured_files(self.spec, "RTX-PRO-6000"), [])

    async def test_matching_graph_starts_reader_and_reaps_it_on_startup_failure(self):
        self.graph["1"]["inputs"]["seed"] += 1
        child = Mock(returncode=None, wait=AsyncMock(return_value=-15))
        with patch("asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=child) as spawn:
            with self.assertRaisesRegex(RuntimeError, "ComfyUI startup failed"):
                async with prefetch.during_startup(self.spec, "RTX-PRO-6000"):
                    spawn.assert_awaited_once_with(sys.executable, "-m", "comfy_split.prefetch_reader",
                                                   str(self.root), self.model.name)
                    child.terminate.assert_not_called()
                    raise RuntimeError("ComfyUI startup failed")
        child.terminate.assert_called_once()
        child.wait.assert_awaited_once()

    async def test_unverified_conditions_use_standard_startup(self):
        with patch("asyncio.create_subprocess_exec", new_callable=AsyncMock) as spawn:
            for gpu, env, sha, steps in (
                ("L4", "env-test", "a" * 40, 4), ("RTX-PRO-6000", "env-new", "a" * 40, 4),
                ("RTX-PRO-6000", "env-test", "b" * 40, 4), ("RTX-PRO-6000", "env-test", "a" * 40, 8),
            ):
                self.spec["environment"] = env
                self.graph["1"]["inputs"]["steps"] = steps
                with self.subTest(gpu=gpu, env=env, sha=sha, steps=steps), patch.dict(
                        prefetch.os.environ, {prefetch.REVISION_ENV: sha}):
                    async with prefetch.during_startup(self.spec, gpu):
                        spawn.assert_not_awaited()
            self.manifest.unlink()
            async with prefetch.during_startup(self.spec, "RTX-PRO-6000"):
                spawn.assert_not_awaited()


class PrefetchReaderTests(unittest.TestCase):
    def test_reader_reads_each_byte_up_to_total_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "models"
            root.mkdir()
            first, second = root / "first", root / "second"
            first.write_bytes(b"12345")
            second.write_bytes(b"abcdefghijk")
            pread = os.pread
            reads = []

            def record_read(fd, size, offset):
                data = pread(fd, size, offset)
                reads.append((os.fstat(fd).st_ino, offset, data))
                return data

            with patch.multiple(prefetch_reader, CHUNK=1, LIMIT=11), patch.object(os, "pread", record_read):
                prefetch_reader.read_weights(root, [Path(first.name), Path(second.name), Path("beyond-limit")])
            self.assertCountEqual(reads, [
                (path.stat().st_ino, offset, bytes([byte]))
                for path, data in ((first, b"12345"), (second, b"abcdef"))
                for offset, byte in enumerate(data)
            ])
            self.assertEqual((first.read_bytes(), second.read_bytes()), (b"12345", b"abcdefghijk"))

    def test_reader_uses_open_file_after_replacement_and_refuses_escape_from_models(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "models"
            weights = root / "weights"
            weights.mkdir(parents=True)
            model = weights / "original"
            model.write_bytes(b"original")
            (root / "alias").symlink_to(model)

            def names():
                yield Path("alias")
                model.rename(weights / "moved")
                model.write_bytes(b"replaced")

            data = []
            pread = os.pread

            def record_read(fd, size, offset):
                data.append(pread(fd, size, offset))
                return data[-1]

            with patch.object(os, "pread", record_read):
                prefetch_reader.read_weights(root, names())
            self.assertEqual(data, [b"original"])
            outside = Path(tmp) / "outside"
            outside.write_bytes(b"other data")
            (root / "link").symlink_to(outside)
            for name in (Path("link"), outside, Path("../outside"), Path("weights")):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    prefetch_reader.read_weights(root, [name])
