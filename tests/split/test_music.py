import asyncio
import json
import struct
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from comfy_split import dedicated, music, storage
from scripts import prepare_music
from tests.split.support import remote_mock, volume_mocks


class MusicTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(storage.MOUNTS, models=str(self.root)))
        self.enterContext(patch.multiple(storage, JOBS=self.root / "jobs", STATE=self.root / "state",
                                         OUTPUT=self.root / "outputs"))
        self.volumes = volume_mocks("models", "output", "data")
        self.messages = remote_mock([])
        resources = SimpleNamespace(put=remote_mock()), SimpleNamespace(get_many=self.messages), self.volumes
        self.enterContext(patch.object(dedicated, "modal_resources", return_value=resources))
        for model, name in music.PACKAGES.items():
            for filename in music.YUE_FILES if model == "yue2" else ("",):
                path = self.root / "audio.cpp" / name / filename
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"fixture")

    async def test_cli_contract_and_durable_output(self):
        spawn = asyncio.create_subprocess_exec
        calls = []

        async def cli(*args, **kwargs):
            calls.append(args)
            return await spawn(sys.executable, "-c",
                "import struct,wave,sys;w=wave.open(sys.argv[1],'wb');w.setparams((2,2,48000,0,'NONE',''));"
                "w.writeframes(struct.pack('<hh',0,-32768)+bytes(4*478)+struct.pack('<hh',16384,0));w.close()", args[args.index("--out") + 1], **kwargs)

        self.enterContext(patch.object(asyncio, "create_subprocess_exec", side_effect=cli))
        for model, expected in (("ace_music", "lyrics=歌詞"), ("yue2", "semantic_max_tokens=750"),
                                ("ace_step", "ace_step.dit_model_path=acestep-v15-xl-turbo"),
                                ("stable_audio", "--duration-seconds")):
            args = {"prompt": "jazz", "model": model, "seed": 1}
            if model != "stable_audio":
                args["lyrics"] = "歌詞"
            spec = {"id": str(uuid4()), "music": music.normalize_request(args)[0]}
            result = await music.music_worker_l4(spec)
            self.assertEqual(result["status"], "completed", result)
            self.assertIn(expected, calls[-1])
            self.assertEqual(calls[-1][calls[-1].index("--out-format") + 1], "pcm16")
            self.assertEqual(result["history"]["waveform"], {"duration": .01, "peaks": [1] + [0]*158 + [.5]})
            self.assertEqual(result, await music.music_worker_l4(spec))
            entry = result["history"]["outputs"]["1"]["audio"][0]
            self.assertTrue((storage.OUTPUT / entry["subfolder"] / entry["filename"]).is_file())
        self.assertEqual(len(calls), 4)

    def test_external_sidecars_and_reused_weights_are_checked_before_dispatch(self):
        for model, files in music.DIRECTORY_FILES.items():
            base = self.root / "audio.cpp"
            (base / music.PACKAGES[model]).unlink()
            directory = base / model
            for name in files:
                file = directory / name
                file.parent.mkdir(parents=True, exist_ok=True)
                if name == "model.safetensors":
                    shared = self.root / "existing.safetensors"
                    shared.write_bytes(b"shared")
                    file.symlink_to(shared)
                else:
                    file.write_bytes(b"fixture")
            expected = directory / music.PACKAGES[model] if model in ("ace_music", "ace_step") else directory
            self.assertEqual(music.package(model, self.root), expected)
            (directory / files[-1]).unlink()
            with self.assertRaisesRegex(ValueError, "not found"):
                music.package(model, self.root)

    def test_xl_planner_config_only_drops_identical_tokens(self):
        path = self.root / "tokenizer_config.json"
        (self.root / "tokenizer.json").write_text('{"added_tokens":[{"id":7,"content":"music"}]}')
        config = {"pad_token": "pad", "added_tokens_decoder": {"7": {"content": "music"}}}
        prepare_music.compact_planner_config(path, config.copy())
        self.assertEqual(json.loads(path.read_text()), {"pad_token": "pad"})
        config["added_tokens_decoder"]["7"]["content"] = "other"
        with self.assertRaisesRegex(ValueError, "Conflicting"):
            prepare_music.compact_planner_config(path, config)

    def test_xl_conversion_checks_logical_names_shapes_and_precision(self):
        layout = [("lm_weights/norm.weight", [2], 30, 0),
                  ("vae_weights/decoder.block.0.res_unit1.snake2.alpha", [1, 2, 1], 30, 32),
                  ("vae_weights/encoder.block.1.conv1.weight_v", [1, 2, 1], 30, 64)]
        vector = {"shape": [2], "dtype": "BF16", "data_offsets": [0, 4]}
        sources = {"lm_weights": {"model.norm.weight": vector},
                   "vae_weights": {"decoder.layers.1.layers.2.layers.2.alpha": vector,
                                   "encoder.layers.2.layers.4.weight_v": {**vector, "shape": [1, 2, 1]}}}
        self.assertEqual(len(prepare_music.xl_plan(layout, sources)), 3)
        for change in ({"shape": [1, 2]}, {"dtype": "F16"}, {"data_offsets": [0, 2]}):
            with self.assertRaises(ValueError):
                prepare_music.xl_plan(layout[:1], {"lm_weights": {"model.norm.weight": {**vector, **change}}})

    def test_xl_q8_blocks_have_independent_scales_and_signed_rounding(self):
        # BF16 values 127, -127, 0.5, -0.5, then zeros and an all-zero second block.
        chunk = struct.pack("<4H", 0x42fe, 0xc2fe, 0x3f00, 0xbf00) + bytes(120)
        self.assertEqual(prepare_music.encode_bf16(chunk, 8),
                         struct.pack("<e4b", 1, 127, -127, 1, -1) + bytes(62))
        self.assertEqual(prepare_music.encode_bf16(chunk, 30), chunk)

    def test_short_yue2_request_caps_minimum_at_token_budget(self):
        args = music.normalize_request({"model": "yue2", "prompt": "pop", "lyrics": "hi", "duration": 1})[0]
        cmd = music.command(args, self.root, "song.wav")
        self.assertIn("semantic_min_tokens=25", cmd)
        self.assertIn("semantic_max_tokens=25", cmd)

    async def test_cancel_and_failure_do_not_publish(self):
        spec = {"id": str(uuid4()), "music": music.normalize_request({"prompt": "test"})[0]}
        child = SimpleNamespace(returncode=None, pid=123, wait=AsyncMock())
        self.messages.aio.return_value = [{"type": "interrupt"}]
        with patch.object(asyncio, "create_subprocess_exec", return_value=child), patch.object(dedicated.os, "killpg") as kill:
            self.assertEqual((await music.music_worker_l40s(spec))["status"], "cancelled")
            kill.assert_called_once_with(123, dedicated.signal.SIGKILL)
            child.wait.assert_awaited_once()
            spec["id"] = str(uuid4())
            child.returncode = 1
            self.assertEqual((await music.music_worker_l4(spec))["status"], "failed")
        self.volumes["output"].commit.aio.assert_not_called()

    def test_incompatible_parameters_and_incomplete_package(self):
        for change in ({"model": "stable_audio", "lyrics": "x"}, {"model": "yue2"}, {"gpu": "H100"},
                       {"duration": 0}, {"bpm": 120}, {"seed": False}, {"out": "/tmp/file"}):
            with self.assertRaises(ValueError):
                music.normalize_request({"prompt": "song", **change})
        (self.root / "audio.cpp" / "yue2" / music.YUE_FILES[-1]).unlink()
        with self.assertRaises(ValueError):
            music.package("yue2", self.root)
