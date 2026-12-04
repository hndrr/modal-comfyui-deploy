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
        self.enterContext(patch.dict(prefetch.MOUNTS, models=str(self.root)))
        self.enterContext(patch.dict(os.environ, {
            "SPLIT_PREFETCH_ENVIRONMENT": "env-test", "SPLIT_PREFETCH_GPUS": "L40S, RTX-PRO-6000",
        }))
        self.spec = {"environment": "env-test", "prefetch_candidates": [["text_encoders/model.gguf"]]}

    def test_automatic_selection_tracks_weights_and_prefers_text_encoder(self):
        sources = {"Denoiser": {"model": ["diffusion_models"]}, "Encoder": {"clip": ["text_encoders", "clip"]}}
        graph = {str(i): {"class_type": kind, "inputs": inputs} for i, (kind, inputs) in enumerate((
            ("Denoiser", {"model": "nested/model.gguf"}), ("Encoder", {"clip": "one.safetensors"}),
            ("Encoder", {"clip": "one.safetensors"}), ("Encoder", {"clip": "../other.safetensors"}),
            ("Encoder", {"clip": ["1", 0]}), ("Text", {"prompt": "ignored.safetensors"}),
        ))}
        for name in ("one.safetensors", "two.safetensors"):
            graph["1"]["inputs"]["clip"] = graph["2"]["inputs"]["clip"] = name
            groups = prefetch.graph_candidates(graph, sources)
            expected = [[f"text_encoders/{name}", f"clip/{name}"], ["diffusion_models/nested/model.gguf"]]
            self.assertEqual(groups, expected)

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
        child = Mock(returncode=None, wait=AsyncMock(return_value=-15))
        with patch("asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=child) as spawn:
            with self.assertRaisesRegex(RuntimeError, "ComfyUI startup failed"):
                async with prefetch.during_startup(self.spec, "RTX-PRO-6000"):
                    spawn.assert_awaited_once_with(sys.executable, "-m", "comfy_split.prefetch_reader",
                                                   str(self.root), json.dumps(self.spec["prefetch_candidates"][0]))
                    child.terminate.assert_not_called()
                    raise RuntimeError("ComfyUI startup failed")
        child.terminate.assert_called_once()
        child.wait.assert_awaited_once()

    async def test_unverified_conditions_use_standard_startup(self):
        with patch("asyncio.create_subprocess_exec", new_callable=AsyncMock) as spawn:
            for gpu, environment, overrides in (
                ("L4", "env-test", {}), ("RTX-PRO-6000", "env-new", {}),
                ("RTX-PRO-6000", "env-test", {"SPLIT_PREFETCH_GPUS": ""}),
                ("RTX-PRO-6000", "env-test", {"SPLIT_PREFETCH_ENVIRONMENT": ""}),
            ):
                with self.subTest(gpu=gpu, environment=environment, overrides=overrides), patch.dict(os.environ, overrides):
                    async with prefetch.during_startup({**self.spec, "environment": environment}, gpu):
                        spawn.assert_not_awaited()
            async with prefetch.during_startup({"environment": "env-test"}, "RTX-PRO-6000"):
                spawn.assert_not_awaited()

    async def test_stage_prefetch_runs_non_te_only_when_te_precedes_it(self):
        child = Mock(returncode=None, wait=AsyncMock(return_value=-15))
        spec = {
            "environment": "env-test",
            "prefetch_candidates": [
                ["text_encoders/te.safetensors", "clip/te.safetensors"],
                ["diffusion_models/dit.safetensors"],
                ["vae/vae.safetensors"],
            ],
        }
        with patch("asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=child) as spawn:
            with self.assertRaisesRegex(RuntimeError, "generation interrupted"):
                async with prefetch.during_generation(spec, "RTX-PRO-6000"):
                    spawn.assert_awaited_once_with(
                        sys.executable, "-m", "comfy_split.prefetch_reader", "--stage", str(self.root),
                        json.dumps(["diffusion_models/dit.safetensors"]),
                        json.dumps(["vae/vae.safetensors"]),
                    )
                    raise RuntimeError("generation interrupted")
        child.terminate.assert_called_once()
        child.wait.assert_awaited_once()

        with patch("asyncio.create_subprocess_exec", new_callable=AsyncMock) as spawn:
            for candidates in (
                [["diffusion_models/dit.safetensors"]],
                [["text_encoders/te.safetensors"]],
                [],
            ):
                async with prefetch.during_generation({"environment": "env-test", "prefetch_candidates": candidates}, "RTX-PRO-6000"):
                    pass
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
