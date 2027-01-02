import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from PIL import Image

from comfy_split import dedicated, sdcpp, storage
from tests.split.support import remote_mock, volume_mocks


class ImageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(storage.MOUNTS, models=str(self.root), input=str(self.root)))
        self.enterContext(patch.multiple(storage, JOBS=self.root / "jobs", STATE=self.root / "state",
                                         OUTPUT=self.root / "outputs"))
        manifest = Path(__file__).parents[2] / "scripts/sdcpp-models.json"
        for asset in json.loads(manifest.read_text())["assets"]:
            path = self.root / asset["destination_subdir"] / Path(asset["filename"]).name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"fixture")
        Image.new("RGB", (769, 513)).save(self.root / "subject.jpg")
        Image.new("RGB", (640, 640)).save(self.root / "scene.png")
        self.volumes = volume_mocks("models", "input", "output", "data")
        self.messages = remote_mock([])
        resources = SimpleNamespace(put=remote_mock()), SimpleNamespace(get_many=self.messages), self.volumes
        self.enterContext(patch.object(dedicated, "modal_resources", return_value=resources))

    def test_recipes_with_quoted_paths_and_extra_lora(self):
        name = 'ink "2".safetensors'
        (self.root / "loras" / name).write_bytes(b"extra")
        prompt = '猫\n--script "x"'
        for model, mode, refs, steps in (
            ("krea2_turbo", "txt2img", [], 8), ("krea2_turbo", "style_reference", ["scene.png"], 8),
            ("krea2_turbo", "identity_edit", ["scene.png", "subject.jpg"], 8),
            ("flux3_klein", "txt2img", [], 16), ("flux3_klein", "edit", ["subject.jpg"], 16),
        ):
            with self.subTest(mode=mode, model=model):
                args, gpu, _ = sdcpp.normalize_request(dict(model=model, mode=mode, prompt=prompt, refs=refs,
                                                            loras=[dict(name=name, strength=-0.25)]))
                sdcpp.verify_request_files(args, models_root=self.root, input_root=self.root)
                self.assertEqual(gpu, "L40S")
                self.assertEqual((args["width"], args["height"]), (768, 512) if mode == "edit" else (1024, 1024))
                command = sdcpp.command(args, self.root, self.root / "out.png")
                self.assertEqual(command.count("--script"), 1)
                self.assertTrue(command[command.index("--script")+1].endswith(mode.replace("_", "-") + ".dgl"))
                values = dict(command[i+1].split("=", 1) for i, flag in enumerate(command) if flag == "--dgl-arg")
                self.assertEqual(int(values["steps"]), steps)
                prefix = "<image:scene><image:subject>" if mode == "identity_edit" else ""
                self.assertEqual(values["prompt"], prefix + prompt)
                self.assertEqual(args["prompt"], prompt)
                adapters = [sdcpp.ADAPTERS[mode]] if mode in sdcpp.ADAPTERS else []
                self.assertEqual([Path(p).name for p in json.loads(values["lora_paths"])], adapters + [name])
                self.assertEqual(json.loads(values["lora_strengths"]), [1.0]*len(adapters) + [-0.25])

    def test_edit_uses_primary_mpo_dimensions_and_rejects_animation(self):
        photo = Image.new("RGB", (768, 512))
        photo.save(self.root / "phone.jpg", "MPO", save_all=True, append_images=[Image.new("RGB", (96, 64))])
        args, *_ = sdcpp.normalize_request(dict(model="flux3_klein", mode="edit", prompt="cat", refs=["phone.jpg"]))
        sdcpp.verify_request_files(args, models_root=self.root, input_root=self.root)
        self.assertEqual((args["width"], args["height"]), (768, 512))
        photo.save(self.root / "motion.png", save_all=True, append_images=[Image.new("RGB", photo.size, "white")])
        with self.assertRaisesRegex(ValueError, "still image"):
            sdcpp.verify_request_files({**args, "refs": ["motion.png"]}, models_root=self.root, input_root=self.root)

    def test_invalid_requests(self):
        for change in (dict(mode="edit"), dict(mode="style_reference", refs=["a.png"]*3),
                       dict(model="flux3_klein", mode="edit", refs=["a.png"]*11), dict(refs=["a.png"]),
                       dict(mode="identity_edit", refs=["../a.png"]), dict(gpu="L4"), dict(seed=False),
                       dict(width=257, height=1024), dict(script="x"), dict(steps=0),
                       dict(loras=[dict(name="a.safetensors", strength=5)]),
                       dict(loras=[dict(name="a.safetensors")]*5), dict(loras=[dict(name="../x.safetensors")])):
            with self.subTest(change=change), self.assertRaises(ValueError):
                sdcpp.normalize_request({"model": "krea2_turbo", "prompt": "a", **change})

    async def test_png_publication_retry_and_interrupt(self):
        args, _, _ = sdcpp.normalize_request(dict(model="flux3_klein", prompt="cat", seed=5))
        spec = {"id": str(uuid4()), "sdcpp": args}

        async def render(*cmd, **kwargs):
            out = next(arg.split("=", 1)[1] for arg in cmd if arg.startswith("output_path="))
            Image.new("RGB", (1024, 1024)).save(out)
            return SimpleNamespace(returncode=0, wait=AsyncMock())

        with patch.object(asyncio, "create_subprocess_exec", side_effect=render) as spawn:
            result = await sdcpp.sdcpp_worker_rtx(spec)
            self.assertEqual(result["status"], "completed", result)
            entry = result["history"]["outputs"]["1"]["images"][0]
            self.assertTrue((storage.OUTPUT / entry["subfolder"] / entry["filename"]).is_file())
            self.assertEqual(await sdcpp.sdcpp_worker_rtx(spec), result)
            spawn.assert_awaited_once()
        self.messages.aio.return_value = [{"type": "interrupt"}]
        child = SimpleNamespace(returncode=None, pid=123, wait=AsyncMock())
        with patch.object(asyncio, "create_subprocess_exec", return_value=child), patch.object(dedicated.os, "killpg"):
            result = await sdcpp.sdcpp_worker_l40s({**spec, "id": str(uuid4())})
            self.assertEqual(result["status"], "cancelled")
        self.volumes["output"].commit.aio.assert_awaited_once()
