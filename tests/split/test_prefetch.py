from importlib import import_module
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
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
                self.assertEqual(prefetch._reader_args(self.spec, "RTX-PRO-6000"), [self.model.name])
                inputs["weights"] = "other.safetensors"
                self.assertEqual(prefetch._reader_args(self.spec, "RTX-PRO-6000"), [])
                inputs["weights"] = "example.safetensors"
                inputs[field] = ["1", 0]
                self.assertEqual(prefetch._reader_args(self.spec, "RTX-PRO-6000"), [])

    def test_existing_manifest_keeps_exact_text_matching(self):
        self.graph["2"] = {"class_type": "CLIPTextEncode", "inputs": {"text": "first prompt"}}
        manifest = json.loads(self.manifest.read_text())
        manifest["graphs"] = {prefetch.graph_digest(self.graph): [self.model.name]}
        self.manifest.write_text(json.dumps(manifest))
        self.assertEqual(prefetch._reader_args(self.spec, "RTX-PRO-6000"), [self.model.name])
        self.graph["2"]["inputs"]["text"] = "different"
        self.assertEqual(prefetch._reader_args(self.spec, "RTX-PRO-6000"), [])

    def test_automatic_selection_tracks_weights_and_prefers_text_encoder(self):
        manifest = json.loads(self.manifest.read_text())
        del manifest["graphs"]
        self.manifest.write_text(json.dumps({**manifest, "auto_models": True}))
        sources = {"Denoiser": {"model": ["diffusion_models"]}, "Encoder": {"clip": ["text_encoders", "clip"]}}
        graph = {str(i): {"class_type": kind, "inputs": inputs} for i, (kind, inputs) in enumerate((
            ("Denoiser", {"model": "nested/model.gguf"}), ("Encoder", {"clip": "one.safetensors"}),
            ("Encoder", {"clip": "one.safetensors"}), ("Encoder", {"clip": "../other.safetensors"}),
            ("Encoder", {"clip": ["1", 0]}), ("Text", {"prompt": "ignored.safetensors"}),
        ))}
        self.spec["body"]["prompt"] = graph
        for name in ("one.safetensors", "two.safetensors"):
            graph["1"]["inputs"]["clip"] = graph["2"]["inputs"]["clip"] = name
            groups = self.spec["prefetch_candidates"] = prefetch.graph_candidates(graph, sources)
            expected = [[f"text_encoders/{name}", f"clip/{name}"], ["diffusion_models/nested/model.gguf"]]
            self.assertEqual(groups, expected)
            self.assertEqual(prefetch._reader_args(self.spec, "RTX-PRO-6000"), ["--candidates", *map(json.dumps, expected)])
        self.assertEqual(prefetch._reader_args(self.spec, "L4"), [])
        del self.spec["prefetch_candidates"]
        self.assertEqual(prefetch._reader_args(self.spec, "RTX-PRO-6000"), [])

    async def test_bridge_discovers_model_choosers_for_installed_nodes(self):
        with patch.dict(os.environ, SPLIT_INTEGRATION="0"):
            bridge = import_module("extensions.ComfyUI-Modal-Bridge.catalog")
        choices = {"text_encoders": ["encoder.gguf"], "loras": ["style.safetensors"],
                   "vae": ["shared.bin"], "checkpoints": ["shared.bin"], "custom_nodes": []}
        roots = {key: [str(self.root / key)] for key in choices}
        roots["custom_nodes"] = []
        folders = SimpleNamespace(models_dir=self.root, folder_names_and_paths=choices,
                                  get_filename_list=choices.__getitem__, get_folder_paths=roots.__getitem__)
        inputs = {"required": {"encoder": (choices["text_encoders"],), "text": ("STRING",)},
                  "optional": {"style": ("COMBO", {"options": choices["loras"]}), "ambiguous": (choices["vae"],)}}
        nodes = SimpleNamespace(NODE_CLASS_MAPPINGS={"CustomLoader": Mock(INPUT_TYPES=lambda: inputs)}, EXTENSION_WEB_DIRS={})
        with (patch.dict(sys.modules, folder_paths=folders, nodes=nodes), patch.object(bridge, "cpu_guard_enabled", return_value=True),
              patch.object(Path, "read_text", return_value=""),
              patch("comfy_split.check_environment.kitchen_report", return_value={})):
            metadata = json.loads((await bridge.catalog(None)).body)
        self.assertEqual(metadata["prefetch_sources"], {"CustomLoader": {"encoder": ["text_encoders"], "style": ["loras"]}})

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
    def test_automatic_lookup_uses_loader_order_and_skips_unavailable_weights(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "models"
            for folder in ("text_encoders", "clip"):
                (root / folder).mkdir(parents=True)
                (root / folder / "model.bin").write_bytes(b"test")
            (root / "clip/alias.bin").symlink_to(root / "text_encoders/model.bin")
            (root / "clip/other.bin").write_bytes(b"other")
            outside = Path(tmp) / "outside.bin"
            outside.write_bytes(b"outside")
            (root / "clip/outside.bin").symlink_to(outside)
            selected = prefetch_reader.resolve_files(root, [
                ["missing.bin"], ["text_encoders/model.bin", "clip/model.bin"], ["clip/alias.bin"],
                ["text_encoders/other.bin", "clip/other.bin"], ["clip/outside.bin"],
            ])
            self.assertEqual(selected, ["text_encoders/model.bin", "clip/other.bin"])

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
