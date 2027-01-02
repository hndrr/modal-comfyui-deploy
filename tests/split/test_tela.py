"""Focused unit and gateway tests for the dedicated Tela backend."""

import asyncio
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase, TestServer

from comfy_split import gateway, input_media, media_server, production, saved_catalog, state, storage, tela
from tests.split.support import remote_mock, volume_mocks


def _seed_models(models_root: Path, input_root: Path) -> None:
    (models_root / "diffusion_models").mkdir(parents=True, exist_ok=True)
    (models_root / "text_encoders").mkdir(parents=True, exist_ok=True)
    (models_root / "loras").mkdir(parents=True, exist_ok=True)
    (models_root / "vae").mkdir(parents=True, exist_ok=True)
    input_root.mkdir(parents=True, exist_ok=True)
    for name in (
        tela.DEFAULT_CHECKPOINTS["fl2va"],
        tela.DEFAULT_CHECKPOINTS["ref2va"],
        tela.DEFAULT_CHECKPOINTS["image"],
        "minimax-h3-fl2va-nvfp4.safetensors",
        "viggle_remake_swap_pruned_int8_convrot.safetensors",
        "viggle_remake_edit_pruned_int8_convrot.safetensors",
    ):
        (models_root / "diffusion_models" / name).write_bytes(b"dit")
    (models_root / "text_encoders" / tela.REQUIRED_TEXT_ENCODER).write_bytes(b"te")
    for name in (
        tela.VIDEO_VAE_INT8,
        tela.AUDIO_VAE_FP32,
        tela.IMAGE_VAES[1],
    ):
        (models_root / "vae" / name).write_bytes(b"vae")
    for name in (
        "minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors",
        "pika_h3_flex_ref2va_v1_bf16.safetensors",
        "pi_h3_dwd_adapter.safetensors",
    ):
        (models_root / "loras" / name).write_bytes(b"lora")
    (input_root / "start.png").write_bytes(b"png")
    (input_root / "ref.png").write_bytes(b"png")
    (input_root / "ref2.jpg").write_bytes(b"jpg")
    (input_root / "guide.mp4").write_bytes(b"mp4")
    (input_root / "guide2.mp4").write_bytes(b"mp4")
    (input_root / "voice.wav").write_bytes(b"wav")
    (input_root / "voice2.wav").write_bytes(b"wav")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class TelaValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.models = root / "models"
        self.inputs = root / "input"
        _seed_models(self.models, self.inputs)

    def tearDown(self):
        self.tmp.cleanup()

    def test_magi2_rejects_only_leading_cover_art(self):
        from comfy_split import magi2

        path = self.inputs / "guide.mp4"
        video = {"codec_type": "video", "width": 320, "height": 240, "duration": "2"}
        cover = {**video, "width": 4032, "height": 3024, "disposition": {"attached_pic": 1}}
        with patch.object(production.subprocess, "run") as probe:
            probe.return_value.returncode = 0
            probe.return_value.stdout = json.dumps({"streams": [cover, video]})
            with self.assertRaisesRegex(ValueError, "guide.mp4.*カバー画像.*本編"):
                magi2.check_reference(path, (path.name, {"video": []}, []))
            self.assertIn("stream_disposition=attached_pic", " ".join(probe.call_args.args[0]))
            probe.return_value.stdout = json.dumps({"streams": [video, cover]})
            magi2.check_reference(path, (path.name, {"video": []}, []))

    @patch.object(tela, "TELA_VERSION", (0, 5, 21))
    def test_continuation_and_guidance_are_per_job(self):
        raw = {"mode": "fl2va", "prompt": "rain", "frames": 124, "cfg": 4.5,
               "extend": [{"filename": "guide.mp4", "frames": 39},
                          {"filename": "guide2.mp4", "frames": 22, "at": -22, "soft": True, "audio": False}],
               "guidance": {"mode": "zero-star", "zero_init": True, "tcfg": True, "norm": 1},
               "slg": {"blocks": [7, 8, 9], "scale": 2.5, "start": .1, "end": .5}}
        spec, _, _ = tela.normalize_request(raw)
        self.assertEqual(tela.normalize_request(spec)[0], spec)
        self.assertEqual(tela.build_render_payload(spec, Path("out.mp4"), input_root=self.inputs)["options"], [
            f"extend={self.inputs}/guide.mp4:39:at=0", f"extend={self.inputs}/guide2.mp4:22:at=-22:no-audio:soft",
            "guidance=zero-star:zero-init,tcfg,norm=1:post", "slg=7,8,9:scale=2.5:range=0.1..0.5:rescale=0"])
        image, _, _ = tela.normalize_request({"mode": "image", "prompt": "rain", "cfg": 2,
                                               "guidance": {"mode": "apg", "momentum": -.1}})
        self.assertEqual(tela.build_render_payload(image, Path("out.png"))["options"], ["guidance=apg:1:5:-0.1"])
        plain, _, _ = tela.normalize_request({"mode": "fl2va", "prompt": "rain", "slg": {"blocks": [0, 49]}})
        self.assertNotIn("guidance", plain)
        self.assertEqual(tela.allowed_gpus(plain), tela.TELA_GPUS)

    @patch.object(tela, "TELA_VERSION", (0, 6, 0))
    def test_prefix_noise_applies_only_to_pinned_video_frames(self):
        raw = {"mode": "fl2va", "prompt": "rain", "frames": 73, "prefix_noise_aug": 0.05}
        clip = {"filename": "guide.mp4", "frames": 39}
        spec, _, _ = tela.normalize_request({**raw, "extend": [clip]})
        self.assertEqual(tela.normalize_request(spec)[0], spec)
        self.assertEqual(tela.build_render_payload(spec, Path("out.mp4"))["options"][-1], "prefix-noise-aug=0.05")
        window = {**raw, "window_frames": 39, "window_blend": "warmup:2:5"}
        self.assertEqual(tela.normalize_request(window)[0]["prefix_noise_aug"], 0.05)
        self.assertNotIn("prefix_noise_aug", tela.normalize_request({**raw, "prefix_noise_aug": 0})[0])
        for change in ({"window_frames": 73}, {"window_blend": "average"}, {"dub": "guide.mp4"},
                       {"canvas": "guide.mp4"}, {"prefix_noise_aug": True}, {"prefix_noise_aug": 0.51},
                       {"window_frames": 73, "extend": [{**clip, "soft": True}]}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "prefix_noise_aug"):
                tela.normalize_request({**window, **change})
        with patch.object(tela, "TELA_VERSION", (0, 5, 26)), self.assertRaisesRegex(ValueError, "v0.6.0"):
            tela.normalize_request(window)

    @patch.object(tela, "TELA_VERSION", (0, 5, 21))
    def test_h3_v521_rejects_incompatible_settings(self):
        base = {"mode": "fl2va", "prompt": "walk", "frames": 73}
        clip = {"filename": "guide.mp4", "frames": 39}
        dub = {"dub": "guide.mp4"}
        slg = {"slg": {"blocks": [1]}}
        with patch.object(tela, "TELA_VERSION", (0, 5, 20)):
            for settings in (dub, {"extend": [clip]}, slg, {"guidance": {"tcfg": True}, "cfg": 2}):
                with self.assertRaisesRegex(ValueError, "v0.5.21"):
                    tela.normalize_request({**base, **settings})
        for settings in (
            {"dub": "../guide.mp4"}, {**dub, "audio": "none"}, {**dub, "extend": [clip]},
            {**dub, "canvas": "guide.mp4"}, {"extend": [clip, clip]}, {"extend": [{**clip, "at": 17}]},
            {"extend": [{**clip, "frames": 22}]}, {"extend": [{**clip, "at": -5}]},
            {"extend": [{**clip, "frames": 73, "audio": False}]}, {"extend": [{**clip, "filename": "/a.mp4"}]},
            {"guidance": {"mode": "apg"}}, {"guidance": {"eta": 1, "mode": "zero-star"}, "cfg": 2},
            {"slg": {"blocks": [50]}}, {"slg": {"blocks": [1], "end": .2, "start": .5}},
            {**slg, "window_frames": 39}, {**slg, "controlnet": {"name": "edge.safetensors", "control": "ref.png"}},
        ):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                tela.normalize_request({**base, **settings})

    @patch.object(tela, "TELA_VERSION", (0, 5, 20))
    def test_video_controls_and_model_lookup(self):
        for file in ("controlnet/pose.safetensors", "loras/dials/eye.safetensors", "dials/light.safetensors"):
            path = self.models / file
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        body = {"mode": "ref2va", "prompt": "walk", "spark_reblock_reuse": False,
                "controlnet": {"name": "pose.safetensors", "control": "guide.mp4", "strength": 1.5, "end": 0.8},
                "dials": [{"name": "eye.safetensors", "strength": -1, "hold": True}, {"name": "light.safetensors"}]}
        spec, _, _ = tela.validate_request(body, models_root=self.models, input_root=self.inputs)
        with patch.dict(tela.MOUNTS, models=str(self.models), input=str(self.inputs)):
            command = tela.build_serve_command(spec)
        self.assertIn(f"{self.models}/controlnet/pose.safetensors:1.5:0:0.8", command)
        self.assertIn(str(self.inputs / "guide.mp4"), command)
        self.assertIn(f"{self.models}/loras/dials/eye.safetensors:-1:hold", command)
        self.assertIn(f"{self.models}/dials/light.safetensors:1", command)
        self.assertIn("spark-reblock-reuse=off", tela.build_render_payload(spec, Path("out.mp4"))["options"])
        for invalid in ({"mode": "image"}, {"controlnet": {**body["controlnet"], "start": .9}},
                        {"controlnet": {**body["controlnet"], "control": "../guide.mp4"}},
                        {"quant": {"dit": "w4a8"}}, {"ref_cache": "auto"}, {"window_frames": 39},
                        {"step_cache": "reuse"}, {"canvas": "guide.mp4"}, {"spark": False},
                        {"loras": [{"name": "pose.safetensors", "mode": "ref"}]},
                        {"dials": [{"name": "eye.safetensors:hold"}]}, {"dials": [{"name": "eye.safetensors", "hold": 1}]}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                tela.normalize_request({**body, **invalid})
        (self.inputs / "guide.mp4").unlink()
        with self.assertRaisesRegex(ValueError, "controlnet.control"):
            tela.validate_request(body, models_root=self.models, input_root=self.inputs)
        with patch.object(tela, "TELA_VERSION", (0, 5, 19)), self.assertRaisesRegex(ValueError, "v0.5.20"):
            tela.normalize_request(body)

    @patch.object(tela, "TELA_VERSION", (0, 5, 20))
    def test_native_lift_overrides_preset_schedule_and_checks_explicit_steps(self):
        body = {"preset": "fl2va_turbo8", "prompt": "rain"}
        model = {"name": "lift.safetensors"}
        split = {**model, "stage1_steps": 2, "stage2_steps": 1, "split": 0.4}
        with self.assertRaisesRegex(ValueError, "latent_upscaler"):
            tela.validate_request({**body, "latent_upscaler": split}, models_root=self.models, input_root=self.inputs)
        (self.models / "latent_upscale_models").mkdir()
        (self.models / "latent_upscale_models/lift.safetensors").touch()
        for lift, suffix in ((split, "x2:2+1:split=0.4"), ({**split, "size": "1664x960", "stage1_steps": 3}, "size=1664x960:3+1:split=0.4"),
                             ({**model, "denoise": 0.3}, "x2:denoise=0.3"), ({"scale": 1.5, **model}, "x1.5")):
            spec, _, _ = tela.validate_request({**body, "latent_upscaler": lift}, models_root=self.models, input_root=self.inputs)
            if "stage1_steps" in lift:
                self.assertNotIn("knots", spec)
                self.assertEqual(spec["steps"], lift["stage1_steps"] + 1)
            command = tela.build_serve_command(spec)
            self.assertTrue(command[command.index("--latent-upscaler") + 1].endswith("/lift.safetensors:" + suffix))
        for invalid in ({"steps": 4}, {"knots": [1, .2, .1, 0]}, {"stop_after_step": 1},
                        {"latent_upscaler": {**model, "split": .5}}, {"latent_upscaler": {**split, "denoise": .2}},
                        {"latent_upscaler": {**split, "size": "2mp"}}, {"latent_upscaler": {**split, "scale": True}},
                        {"latent_upscaler": {**split, "stage1_steps": 0}}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                tela.normalize_request({**body, "latent_upscaler": split, **invalid})

    def test_presets_and_command_generation(self):
        spec, device, _ = tela.validate_request(
            {
                "mode": "fl2va",
                "preset": "fl2va_turbo8",
                "prompt": "sunlight across wall",
                "first_frame": "start.png",
                "refs": ["ref.png"],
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
        self.assertIn("vae-video-dec=int8", cmd)
        self.assertIn("--spark", cmd)
        self.assertIn("on", cmd)
        self.assertIn("--knots", cmd)
        payload = tela.build_render_payload(spec, Path("/tmp/out.mp4"), input_root=self.inputs)
        self.assertEqual(payload["first_frame"], str(self.inputs / "start.png"))
        self.assertEqual(payload["width"], 832)
        self.assertEqual(payload["frames"], 124)
        self.assertNotIn("options", payload)  # Existing jobs keep the v0.4.23 request shape.

    def test_anyflow_requires_its_basis_lora_and_uses_mode_specific_weights(self):
        ref_checkpoint = "Minimax-h3_Singularity_ref2va_Pruned_v1.3_int8.safetensors"
        (self.models / "diffusion_models" / ref_checkpoint).touch()
        for variant, mode, checkpoint in (
            ("t2va", "fl2va", tela.DEFAULT_CHECKPOINTS["fl2va"]),
            ("ref2va", "ref2va", ref_checkpoint),
        ):
            with self.subTest(variant=variant):
                lora = f"anyflow2_h3_{variant}_33b_4step_bf16.safetensors"
                raw = {"preset": f"anyflow2_{variant}", "prompt": "motion"}
                with self.assertRaises(ValueError) as missing:
                    tela.validate_request(raw, models_root=self.models, input_root=self.inputs)
                self.assertIn(lora, str(missing.exception))
                (self.models / "loras" / lora).touch()
                spec, _, _ = tela.validate_request(raw, models_root=self.models, input_root=self.inputs)
                self.assertEqual(spec["mode"], mode)
                cmd = tela.build_serve_command(spec)
                models = Path(tela.MOUNTS["models"])
                self.assertEqual(cmd[cmd.index("--checkpoint") + 1], str(models / "diffusion_models" / checkpoint))
                self.assertEqual([cmd[i+1] for i, arg in enumerate(cmd) if arg == "--lora"],
                                 ["none", f"{models / 'loras' / lora}:1:fold"])
                self.assertEqual([cmd[cmd.index(arg) + 1] for arg in ("--steps", "--sampler", "--cfg", "--shift")],
                                 ["4", "euler", "1", "12/3"])
                edited, _, _ = tela.normalize_request({**raw, "steps": 6})
                self.assertEqual(edited["steps"], 6)
                with self.assertRaisesRegex(ValueError, "basis LoRA"):
                    tela.normalize_request({**raw, "loras": []})

    @patch.object(tela, "TELA_VERSION", (0, 5, 20))
    def test_res_multistep_accepts_sequential_windows_and_rejects_blending(self):
        raw = {"mode": "ref2va", "prompt": "ok", "sampler": "res_multistep",
               "frames": 124, "window_frames": 39, "steps": 4}
        for options in ({"window_blend": "average", "frames": 39}, {},
                        {"refs": [{"filename": "guide.mp4", "prompt_only": True}]},
                        {"window_blend": "pin:5", "refs": ["guide.mp4"]}, {"window_blend": "warmup:4"}):
            with self.subTest(options=options):
                spec, _, _ = tela.normalize_request({**raw, **options})
                cmd = tela.build_serve_command(spec)
                self.assertEqual(cmd[cmd.index("--sampler") + 1], "res_multistep")
        for options in ({"window_blend": "average"}, {"window_blend": "warmup:2:5"},
                        {"refs": ["guide.mp4"]}, {"refs": ["guide.mp4"], "window_blend": "auto"}):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, "window_blend='pin'"):
                tela.normalize_request({**raw, **options})

    @patch.object(tela, "TELA_VERSION", (0, 5, 19))
    def test_res_2s_and_forced_audio_window_on_a_resident_server(self):
        raw = {"mode": "ref2va", "prompt": "rain", "sampler": "res_2s", "refs": ["guide.mp4", "voice.wav"],
               "audio": "forced", "frames": 73, "window_frames": 39, "window_blend": "average"}
        window = {"start_ms": 400, "end_ms": 2800}
        with patch.object(tela, "verify_audio_window") as probe:
            spec, _, _ = tela.validate_request({**raw, "audio_window": window}, models_root=self.models,
                                               input_root=self.inputs)
            probe.assert_called_once_with((self.inputs / "voice.wav").resolve(), window)
        self.assertEqual(tela.normalize_request(spec)[0], spec)
        cmd = tela.build_serve_command(spec)
        self.assertEqual(cmd[cmd.index("--sampler") + 1], "res_2s")
        self.assertEqual(tela.build_render_payload(spec, Path("out.mp4"))["audio"], "forced:400ms-2800ms")
        full = tela.normalize_request(raw)[0]
        self.assertEqual(tela.build_serve_command(full), cmd)
        self.assertEqual(tela.build_render_payload(full, Path("out.mp4"))["audio"], "forced")

    @patch.object(tela, "TELA_VERSION", (0, 5, 19))
    def test_invalid_audio_windows_are_rejected_before_queueing(self):
        raw = {"mode": "fl2va", "prompt": "rain", "refs": ["guide.mp4"], "audio": "forced",
               "audio_window": {"start_ms": 0, "end_ms": 3041}, "frames": 73}
        for options in ({"audio": "generate"}, {"audio": "none"}, {"audio_window": {"start_ms": 0}},
                        *({"audio_window": {"start_ms": a, "end_ms": b}} for a, b in
                          [(-1, 5), (0, 0), (10, 5), (0, 3042), (False, 1), (0, 1.2)])):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, "audio_window"):
                tela.normalize_request({**raw, **options})

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg and ffprobe")
    def test_audio_window_uses_track_length_even_when_video_is_longer(self):
        for ext, codec in (("webm", "libopus"), ("mkv", "libopus"), ("mp4", "aac")):
            with self.subTest(ext=ext):
                path = self.inputs / f"short.{ext}"
                subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=s=64x64:d=3:r=5",
                                "-f", "lavfi", "-i", "sine=duration=1:sample_rate=48000",
                                "-c:v", "libvpx-vp9" if ext != "mp4" else "mpeg4", "-c:a", codec, str(path)], check=True)
                tela.verify_audio_window(path, {"start_ms": 400, "end_ms": 1000})
                with self.assertRaisesRegex(ValueError, "beyond the reference audio"):
                    tela.verify_audio_window(path, {"start_ms": 400, "end_ms": 2800})
        silent = self.inputs / "silent.mp4"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(self.inputs / "short.mp4"),
                        "-an", "-c:v", "copy", str(silent)],
                       check=True)
        with self.assertRaisesRegex(ValueError, "audio track"):
            tela.verify_audio_window(silent, {"start_ms": 0, "end_ms": 500})

    def test_masked_canvas_and_refmods_on_a_resident_server(self):
        refdir = self.models / "refmods" / "characters"
        refdir.mkdir(parents=True)
        (refdir / "lead.safetensors").touch()
        (refdir / "style.safetensors").touch()
        edit = {"canvas": "start.png", "mask": {"filename": "ref.png", "invert": True, "grow": 3, "feather": 8},
                "denoise": 0.6, "diff_diffusion": "auto", "facefix": True,
                "refmods": [{"name": "characters/lead.safetensors", "strength": 0.7, "copies": 2},
                            "characters/style.safetensors"]}
        plain, _, _ = tela.normalize_request({"mode": "image", "preset": "image_pdd6", "prompt": "portrait"})
        edited, _, _ = tela.validate_request({**plain, **edit}, models_root=self.models, input_root=self.inputs)
        self.assertEqual(tela.normalize_request(edited)[0], edited)
        self.assertEqual(tela.build_serve_command(plain), tela.build_serve_command(edited))
        payload = tela.build_render_payload(edited, Path("out.png"), input_root=self.inputs, models_root=self.models)
        self.assertEqual(payload["options"], [
            f"canvas={self.inputs}/start.png", f"mask={self.inputs}/ref.png:invert:grow=3:feather=8",
            "denoise=0.6", "diff-diffusion=auto", "facefix=on",
            f"refmod={refdir}/lead.safetensors:0.7:2", f"refmod={refdir}/style.safetensors:1.0:1",
        ])
        video, _, _ = tela.validate_request({"mode": "fl2va", "prompt": "edit", "canvas": "guide.mp4",
                                             "mask": "ref.png", "frames": 22}, models_root=self.models, input_root=self.inputs)
        self.assertEqual(tela.build_render_payload(video, Path("out.mp4"), input_root=self.inputs)["options"],
                         [f"canvas={self.inputs}/guide.mp4", f"mask={self.inputs}/ref.png"])
        (self.models / "vae" / tela.VIDEO_VAE_INT8).unlink()
        with self.assertRaisesRegex(ValueError, "video_vae"):
            tela.verify_request_files(edited, models_root=self.models, input_root=self.inputs)
        tela.verify_request_files(plain, models_root=self.models, input_root=self.inputs)

    def test_restricted_http_separates_server_flags_from_video_inputs(self):
        raw = {"mode": "ref2va", "prompt": "a turn", "gpu_limit": 80, "refs": ["guide.mp4"],
               "first_frame": "start.png", "refmods": ["char.safetensors"]}
        with patch.object(tela, "RESTRICTED_HTTP", True):
            for name in ("char.safetensors", "cast/char.safetensors"):
                spec = tela.normalize_request({**raw, "refmods": [name]})[0]
                cmd = tela.build_serve_command(spec)
                self.assertIn("--allow-local-paths", cmd)
                self.assertEqual(cmd[cmd.index("--gpu-limit") + 1], "80")
                payload = tela.build_render_payload(spec, Path("out.mp4"), input_root=self.inputs)
                self.assertNotIn("gpu_limit", payload)
                self.assertEqual(payload["first_frame"], str(self.inputs / "start.png"))
                self.assertEqual(payload["refs"], [str(self.inputs / "guide.mp4")])
                if "/" in name:
                    expected = Path(tela.MOUNTS["models"]) / "refmods" / name
                    self.assertEqual(cmd[cmd.index("--refmod") + 1], f"{expected}:1.0:1")
                    self.assertNotIn("options", payload)
                else:
                    self.assertNotIn("--refmod", cmd)
                    self.assertEqual(payload["options"], ["refmod=char.safetensors:1.0:1"])

    def test_creator_inputs_are_checked_before_queueing(self):
        request = {"mode": "image", "prompt": "edit"}
        for bad in (
            {"mask": "ref.png"}, {"facefix": True, "canvas": "start.png"}, {"denoise": 0.5},
            {"canvas": "start.png", "denoise": 0}, {"diff_diffusion": "on"},
            {"canvas": "../start.png"}, {"mode": "fl2va", "canvas": "start.png"},
            {"canvas": "start.png", "mask": {"filename": "ref.png", "grow": -1}},
            {"refmods": ["../outside.safetensors"]},
            {"refmods": [{"name": "a.safetensors", "copies": 11}]},
            {"refmods": [{"name": "a.safetensors", "strength": 1.2}]},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                tela.normalize_request({**request, **bad})
        for missing, field in (({"canvas": "missing.png"}, "canvas"),
                               ({"canvas": "start.png", "mask": "missing.png"}, "mask.filename"),
                               ({"refmods": ["missing.safetensors"]}, r"refmods\[0\].name")):
            with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, field):
                tela.validate_request({**request, **missing}, models_root=self.models, input_root=self.inputs)

    def test_explicit_steps_drops_preset_knots_and_refs_combinations(self):
        spec, _, _ = tela.validate_request(
            {"mode": "fl2va", "preset": "fl2va_turbo8", "prompt": "ok", "steps": 12},
            models_root=self.models,
            input_root=self.inputs,
        )
        self.assertEqual(spec["steps"], 12)
        self.assertNotIn("knots", spec)
        self.assertNotIn("--knots", tela.build_serve_command(spec))

        ref_spec, _, _ = tela.validate_request(
            {
                "mode": "ref2va",
                "prompt": "singing portrait",
                "refs": [
                    {"filename": "ref.png", "size": "512x512"},
                    "ref2.jpg",
                    {"filename": "guide.mp4", "size": "0.5mp"},
                    "voice.wav",
                ],
                "audio": "forced",
                "frames": 719,
            },
            models_root=self.models,
            input_root=self.inputs,
        )
        self.assertEqual(ref_spec["frames"], 719)
        self.assertEqual(ref_spec["audio"], "forced")
        self.assertEqual(len(ref_spec["refs"]), 4)

    @patch.object(tela, "TELA_VERSION", (0, 5, 20))
    def test_reference_controls_preserve_input_paths_and_pin_order(self):
        request = {"mode": "ref2va", "prompt": "garden", "refs": [
            {"filename": "guide.mp4", "prompt_only": True, "size": "0.28mp"},
            {"filename": "ref.png", "prompt_only": True, "size": "max"},
            "voice.wav", {"filename": "ref2.jpg", "size": "match"},
        ], "audio": "forced", "pins": [None, 12]}
        spec, _, _ = tela.validate_request(request, models_root=self.models, input_root=self.inputs)
        self.assertEqual(spec["refs"][1]["filename"], "ref.png")
        payload = tela.build_render_payload(spec, Path("/tmp/out.mp4"), input_root=self.inputs)
        self.assertEqual(payload["refs"], [str(self.inputs / name) for name in (
            "guide.mp4:0.28mp:prompt", "ref.png:max:prompt", "voice.wav", "ref2.jpg:match")])
        self.assertEqual(payload["pins"], "none,12")
        self.assertEqual(tela.soundtrack_path(spec, self.inputs), (self.inputs / "voice.wav").resolve())

        (self.models / "vae" / tela.VIDEO_VAE_INT8).unlink()
        image = {"mode": "image", "prompt": "garden", "refs": [request["refs"][1]]}
        tela.validate_request(image, models_root=self.models, input_root=self.inputs)
        with self.assertRaisesRegex(ValueError, "video_vae"):
            tela.validate_request({**image, "refs": ["ref.png"]}, models_root=self.models, input_root=self.inputs)

    def test_unsupported_reference_controls_are_rejected_before_queueing(self):
        base = {"mode": "ref2va", "prompt": "garden"}
        image = {"filename": "ref.png", "prompt_only": True}
        video = {"filename": "guide.mp4", "prompt_only": True}
        with patch.object(tela, "TELA_VERSION", (0, 5, 19)):
            for ref in (image, {"filename": "ref.png", "size": "max"}, {"filename": "ref.png", "size": "match"}):
                with self.subTest(ref=ref), self.assertRaisesRegex(ValueError, "v0.5.20"):
                    tela.normalize_request({**base, "refs": [ref]})
        with patch.object(tela, "TELA_VERSION", (0, 5, 20)):
            for params in (
                {"refs": [{**image, "prompt_only": "false"}]},
                {"refs": [{"filename": "voice.wav", "prompt_only": True}]},
                {"refs": [{"filename": "guide.mp4", "size": "max"}]},
                {"refs": [image], "pins": [0]},
                {"refs": [video], "audio": "forced"},
                {"refs": [video], "mode": "image"},
                {"refs": ["guide.mp4", image], "preset": "viggle_remake_swap"},
            ):
                with self.subTest(params=params), self.assertRaises(ValueError):
                    tela.normalize_request({**base, **params})

    def test_ref2va_multivideo_preserves_order_and_audio(self):
        request = {"mode": "ref2va", "prompt": "Move like <Video 1> in the light of <Video 2>.",
                   "refs": [{"filename": "guide2.mp4", "size": "0.28mp"}, "ref.png", "guide.mp4"]}
        for audio in ("generate", "forced"):
            with self.subTest(audio=audio):
                params = request if audio == "generate" else {**request, "audio": audio, "refs": [*request["refs"], "voice.wav"]}
                spec, _, _ = tela.validate_request(params, models_root=self.models, input_root=self.inputs)
                self.assertEqual(tela.normalize_request(spec)[0], spec)
                payload = tela.build_render_payload(spec, Path("out.mp4"), input_root=self.inputs)
                names = ["guide2.mp4:0.28mp", "ref.png", "guide.mp4"]
                if audio == "forced":
                    names.append("voice.wav")
                self.assertEqual(payload["refs"], [str(self.inputs / name) for name in names])
                self.assertEqual(payload["audio"], audio)
        for invalid in ({"audio": "forced"}, {"window_frames": 124}, {"preset": "viggle_remake_swap"},
                        {"mode": "image"}, {"mode": "fl2va"}):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "multiple guide videos"):
                tela.normalize_request({**request, **invalid})
        videos = [f"guide{i}.mp4" for i in range(16)]
        self.assertEqual(len(tela.normalize_request({**request, "refs": videos})[0]["refs"]), 16)
        with self.assertRaisesRegex(ValueError, "at most 16"):
            tela.normalize_request({**request, "refs": [*videos, "extra.mp4"]})

    def test_gpu_quantization_compatibility_bidirectional(self):
        spec_w4a4, gpu_w4a4, _ = tela.validate_request(
            {"mode": "fl2va", "prompt": "ok", "quant": {"dit": "w4a4"}},
            models_root=self.models,
            input_root=self.inputs,
        )
        self.assertEqual(gpu_w4a4, "L40S")
        self.assertEqual(tela.allowed_gpus(spec_w4a4), ("L40S",))

        spec_int4_vae, gpu_int4_vae, _ = tela.validate_request(
            {"mode": "fl2va", "prompt": "ok", "quant": {"vae_video_dec": "int4"}},
            models_root=self.models,
            input_root=self.inputs,
        )
        self.assertEqual(gpu_int4_vae, "L40S")
        self.assertEqual(tela.allowed_gpus(spec_int4_vae), ("L40S",))

        spec_bf16, _, _ = tela.validate_request(
            {"mode": "fl2va", "prompt": "ok", "quant": {"vae_video_dec": "int8:bf16"}},
            models_root=self.models, input_root=self.inputs,
        )
        self.assertEqual(tela.allowed_gpus(spec_bf16), ("RTX-PRO-6000", "L40S"))
        self.assertIn("vae-video-dec=int8:bf16", tela.build_serve_command(spec_bf16))

        spec_nvfp4, gpu_nvfp4, _ = tela.validate_request(
            {"mode": "fl2va", "prompt": "ok", "quant": {"dit": "nvfp4"}},
            models_root=self.models,
            input_root=self.inputs,
        )
        self.assertEqual(gpu_nvfp4, "RTX-PRO-6000")
        self.assertEqual(tela.allowed_gpus(spec_nvfp4), ("RTX-PRO-6000",))

        # Conflicting Blackwell + Ada quantization cannot run on any GPU.
        for bad_quant in (
            {"checkpoint": "minimax-h3-fl2va-nvfp4.safetensors", "quant": {"dit": "w4a4"}},
            {"quant": {"dit": "nvfp4", "vae_video_dec": "int4"}},
            {"quant": {"dit": "w4a4"}, "gpu": "RTX-PRO-6000"},
            {"quant": {"vae_video_dec": "int4"}, "gpu": "RTX-PRO-6000"},
            {"quant": {"dit": "nvfp4a8"}, "gpu": "L40S"},
        ):
            with self.subTest(bad_quant=bad_quant):
                with self.assertRaises(ValueError):
                    tela.validate_request({"mode": "fl2va", "prompt": "ok", **bad_quant},
                                          models_root=self.models, input_root=self.inputs)

    def test_viggle_remake_swap_and_pinned_edit(self):
        request = {"mode": "ref2va", "prompt": "Replace the character", "frames": 226,
                   "refs": [{"filename": "guide.mp4", "size": "0.28mp"}, "ref.png", "ref2.jpg"]}
        for preset in ("viggle_remake_swap", "viggle_remake_edit"):
            with self.subTest(preset=preset):
                pinned = preset == "viggle_remake_edit"
                options = {"first_frame": "start.png", "last_frame": "ref2.jpg", "pins": [None, 190], "keyframe_until": 0} if pinned else {}
                spec, _, _ = tela.validate_request(
                    {**request, "preset": preset, **options}, models_root=self.models, input_root=self.inputs,
                )
                cmd = tela.build_serve_command(spec)
                self.assertEqual(cmd[cmd.index("--preset") + 1], "viggle-remake")
                checkpoint = Path(tela.MOUNTS["models"]) / "diffusion_models" / (preset + "_pruned_int8_convrot.safetensors")
                self.assertEqual(cmd[cmd.index("--checkpoint") + 1], str(checkpoint))
                payload = tela.build_render_payload(spec, Path("out.mp4"), input_root=self.inputs)
                self.assertEqual(payload["refs"], [str(self.inputs / "guide.mp4") + ":0.28mp",
                                                   str(self.inputs / "ref.png"), str(self.inputs / "ref2.jpg")])
                self.assertEqual(payload["audio"], "forced")
                if pinned:
                    self.assertEqual(cmd[cmd.index("--knots") + 1], "1,0.983607,0.96,0.923077,0.857143,0.705882,0")
                    self.assertEqual(payload["pins"], "none,190")
                    self.assertEqual(payload["first_frame"], str(self.inputs / "start.png"))
                    self.assertEqual(payload["last_frame"], str(self.inputs / "ref2.jpg"))
                    self.assertEqual(payload["keyframe_until"], 0)
                else:
                    self.assertNotIn("--knots", cmd)  # Inherit the native swap schedule.
                    self.assertNotIn("pins", payload)
                    self.assertEqual(payload["keyframe_until"], 0.9)
                self.assertEqual(tela.normalize_request(spec)[0], spec)  # Saved-job replay.

    def test_remake_accepts_visual_refmod_in_place_of_image(self):
        request = {"mode": "ref2va", "preset": "viggle_remake_swap", "prompt": "ok",
                   "refs": ["guide.mp4"], "refmods": ["character.safetensors"]}
        path = self.models / "refmods" / "character.safetensors"
        path.parent.mkdir()
        for tensor, shape, visual in (("latent", [1, 2, 1, 1, 1], True), ("ref_1", [1, 2, 3, 1, 1], True),
                                      ("latent", [1, 2, 3, 4], False)):
            with self.subTest(tensor=tensor, shape=shape):
                header = json.dumps({tensor: {"shape": shape}}).encode()
                path.write_bytes(len(header).to_bytes(8, "little") + header)
                if visual:
                    spec, _, _ = tela.validate_request(request, models_root=self.models, input_root=self.inputs)
                    self.assertEqual(tela.normalize_request(spec)[0], spec)
                else:
                    with self.assertRaisesRegex(ValueError, "visual RefMod"):
                        tela.validate_request(request, models_root=self.models, input_root=self.inputs)
        for invalid in ({"refs": []}, {"pins": [0]}):
            with self.assertRaises(ValueError):
                tela.normalize_request({**request, **invalid})

    def test_text_int4_and_fp16_decoder_follow_installed_tela(self):
        raw = {"mode": "fl2va", "prompt": "rain", "quant": {"text": "int4"}}

        def validate(args):
            return tela.validate_request(args, models_root=self.models, input_root=self.inputs)[0]

        with patch.object(tela, "TELA_VERSION", (0, 5, 21)):
            self.assertIn("text=int4", tela.build_serve_command(validate(raw)))
            for quant in ({"text": "w4a16"}, {"vae_video_dec": "fp16"}):
                with self.assertRaisesRegex(ValueError, "v0.5.22"):
                    validate({**raw, "quant": quant})
        with patch.object(tela, "TELA_VERSION", (0, 5, 22)):
            with self.assertRaisesRegex(ValueError, "text_encoder"):
                validate(raw)
            self.assertIn("text=w4a16", tela.build_serve_command(validate({**raw, "quant": {"text": "w4a16"}})))
            (self.models / "text_encoders" / tela.W4A8_TEXT_ENCODER).touch()
            (self.models / "text_encoders" / tela.REQUIRED_TEXT_ENCODER).unlink()
            raw["quant"]["vae_video_dec"] = "fp16"
            with self.assertRaisesRegex(ValueError, "video_vae_decode"):
                validate(raw)
            (self.models / "vae" / tela.VIDEO_VAE_INT8).unlink()
            (self.models / "vae" / tela.VIDEO_VAE_FP16).touch()
            spec = validate(raw)
            self.assertEqual(tela.allowed_gpus(spec), tela.TELA_GPUS)
            self.assertIn("vae-video-dec=fp16", tela.build_serve_command(spec))
            self.assertIn("text=int4", tela.build_serve_command(spec))

    @patch.object(tela, "TELA_VERSION", (0, 5, 23))
    def test_spectral_is_per_render_and_checks_schedule_before_dispatch(self):
        base = {"mode": "fl2va", "prompt": "rain", "size": "512x384", "steps": 4}
        plain = tela.normalize_request(base)[0]
        for value in ("on", "on:0.01:0.65", "fixed:0.5@0,1@2", "fixed:16x20@0,24x32@2"):
            with self.subTest(value=value):
                spec = tela.normalize_request({**base, "spectral": value})[0]
                self.assertEqual(tela.normalize_request(spec)[0], spec)
                self.assertEqual(tela.build_serve_command(spec), tela.build_serve_command(plain))
                self.assertEqual(tela.build_render_payload(spec, Path("out.mp4"))["options"], ["spectral=" + value])
        image = tela.normalize_request({"mode": "image", "prompt": "rain", "spectral": "on"})[0]
        self.assertEqual(tela.build_render_payload(image, Path("out.png"))["options"], ["spectral=on"])
        self.assertNotIn("options", tela.build_render_payload(plain, Path("out.mp4")))
        for invalid in ("", True, "on:0", "on:0.2:1.1", "fixed:", "fixed:0.4@1", "fixed:0.7@0,0.5@2",
                        "fixed:0.5@0,1@0", "fixed:1@4", "fixed:0.5@0,1@4", "fixed:26x32@0", "fixed:15x16@0"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "spectral"):
                tela.normalize_request({**base, "spectral": invalid})
        for conflict in ({"sampler": "res_2s"}, {"window_frames": 90}, {"canvas": "guide.mp4"},
                         {"slg": {"blocks": [0]}}, {"stop_after_step": 2}, {"knots": "0.8,0.3,0"}):
            with self.subTest(conflict=conflict), self.assertRaisesRegex(ValueError, "spectral"):
                tela.normalize_request({**base, **conflict, "spectral": "on"})
        with patch.object(tela, "TELA_VERSION", (0, 5, 22)):
            self.assertEqual(tela.normalize_request({**base, "spectral": "off"})[0], plain)
            with self.assertRaisesRegex(ValueError, "v0.5.23"):
                tela.normalize_request({**base, "spectral": "on"})

    @patch.object(tela, "TELA_VERSION", (0, 5, 24))
    def test_spectral_translates_saved_schedules_and_gates_speed(self):
        base = dict(mode="ref2va", refs=["boat.png"], prompt="rain", size="512x384", steps=4)
        for value in ("fixed:0.65@0,1@2", "on:16x20@0,24x32@2", "speed", "speed:0.01:0.65",
                      "speed:0.65@0,1@2", "speed:16x20@0,24x32@2"):
            with self.subTest(value=value):
                spec = tela.normalize_request(dict(base, spectral=value))[0]
                payload = tela.build_render_payload(spec, Path("out.mp4"))
                self.assertEqual(payload["options"], ["spectral=" + value.replace("fixed:", "on:")])
                self.assertEqual(spec["spectral"], value)
        for invalid in ("speed:0", "speed:0.01:2", "speed:1@1", "speed:26x32@0", "on:1@4"):
            with self.subTest(value=invalid), self.assertRaisesRegex(ValueError, "spectral"):
                tela.normalize_request(dict(base, spectral=invalid))
        with patch.object(tela, "TELA_VERSION", (0, 5, 23)):
            for value in ("speed", "speed:0.5@0"):
                with self.assertRaisesRegex(ValueError, "v0.5.24"):
                    tela.normalize_request(dict(base, spectral=value))
            spec = tela.normalize_request(dict(base, spectral="on:0.5@0"))[0]
            self.assertEqual(tela.build_render_payload(spec, Path("out.mp4"))["options"], ["spectral=fixed:0.5@0"])

    @patch.object(tela, "TELA_VERSION", (0, 5, 23))
    def test_fixed_spectral_uses_effective_step_count_and_requires_known_dimensions(self):
        for preset in ({"preset": "ref2va_pika6", "refs": ["ref.png"]}, {"preset": "image_pdd6"}):
            with self.subTest(preset=preset):
                raw = dict(preset, prompt="rain", spectral="fixed:0.5@0,1@5")
                spec = tela.normalize_request(raw)[0]
                self.assertNotIn("steps", spec)
                self.assertEqual(tela.normalize_request(spec)[0], spec)
                raw["spectral"] = "fixed:0.5@0,1@6"
                with self.assertRaisesRegex(ValueError, "spectral steps"):
                    tela.normalize_request(raw)
                self.assertEqual(tela.normalize_request(dict(raw, steps=7))[0]["steps"], 7)

        raw = dict(mode="fl2va", prompt="rain", sampler="piflow", spectral="fixed:0.5@0,1@5")
        with self.assertRaisesRegex(ValueError, "spectral steps"):
            tela.normalize_request(raw)
        self.assertNotIn("steps", tela.normalize_request(dict(raw, spectral="fixed:0.5@0,1@3"))[0])
        self.assertEqual(tela.normalize_request(dict(raw, steps=6))[0]["steps"], 6)
        self.assertEqual(tela.normalize_request(dict(raw, preset="fl2va_turbo8"))[0]["knots"], tela.FL2VA_8STEP_KNOTS)

        raw = dict(mode="image", prompt="rain", spectral="fixed:0.5@0,1@2", checkpoint="other.safetensors")
        with self.assertRaisesRegex(ValueError, "steps or knots"):
            tela.normalize_request(raw)
        with self.assertRaisesRegex(ValueError, "spectral steps"):
            tela.normalize_request(dict(raw, knots="1,0.5,0"))
        tela.normalize_request(dict(raw, knots="1,0.7,0.3,0", size="0.92mp"))

        raw = dict(mode="fl2va", prompt="rain", steps=4, spectral="fixed:16x20@0")
        for dims in ({}, {"size": "0.05mp"}, {"size": "0.92mp"}):
            with self.subTest(dims=dims), self.assertRaisesRegex(ValueError, "size=WxH"):
                tela.normalize_request({**raw, **dims})
        tela.normalize_request(dict(raw, width=320, height=256))

    def test_compact_text_encoders_and_gpu_selection(self):
        request = {"mode": "image", "prompt": "ok"}
        original = tela.normalize_request(request)[0]
        self.assertIn("text=int8", tela.build_serve_command(original))
        for precision, encoder in (("w4a8", tela.W4A8_TEXT_ENCODER),
                                   ("nvfp4", tela.NVFP4_TEXT_ENCODERS[0]),
                                   ("nvfp4a8", tela.NVFP4_TEXT_ENCODERS[1])):
            with self.subTest(precision=precision):
                raw = {**request, "quant": {"text": precision}}
                if precision == "w4a8":
                    raw["gpu"] = "L40S"
                else:
                    with self.assertRaises(ValueError):
                        tela.normalize_request({**raw, "gpu": "L40S"})
                with self.assertRaisesRegex(ValueError, "text_encoder"):
                    tela.validate_request(raw, models_root=self.models, input_root=self.inputs)
                path = self.models / "text_encoders" / encoder
                path.touch()
                spec, gpu, _ = tela.validate_request(raw, models_root=self.models, input_root=self.inputs)
                self.assertEqual(gpu, raw.get("gpu", "RTX-PRO-6000"))
                self.assertIn("text=" + precision, tela.build_serve_command(spec))
                path.unlink()

    def test_render_pacing_and_window_blend_are_per_job(self):
        request = {"mode": "fl2va", "prompt": "The train arrives.\n||\nThe doors open.", "frames": 124, "window_frames": 56}
        plain = tela.normalize_request(request)[0]
        for blend in ("warmup", "warmup:2:5", "warmup:auto:22", "pin:full"):
            with self.subTest(blend=blend):
                spec, _, _ = tela.normalize_request({**request, "window_blend": blend, "gpu_limit": 80})
                self.assertEqual(tela.normalize_request(spec)[0], spec)
                self.assertEqual(tela.build_serve_command(spec), tela.build_serve_command(plain))
                payload = tela.build_render_payload(spec, Path("out.mp4"), input_root=self.inputs)
                self.assertEqual(payload["prompt"], request["prompt"])
                self.assertEqual((payload["window_blend"], payload["gpu_limit"]), (blend, 80))
        for invalid in ({"gpu_limit": 9}, {"gpu_limit": 101}, {"gpu_limit": True}, {"window_blend": "warmup:0"},
                        {"window_blend": "warmup:2:4"}, {"window_blend": "pin:bad"}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                tela.normalize_request({**request, **invalid})

    def test_remake_validates_guide_images_and_keyframes(self):
        request = {"mode": "ref2va", "preset": "viggle_remake_swap", "prompt": "ok",
                   "refs": ["guide.mp4", "ref.png"], "frames": 73}
        for invalid in ({"refs": ["ref.png"]}, {"refs": ["guide.mp4", "voice.wav"]},
                        {"first_frame": "start.png", "pins": [0]}, {"last_frame": "ref.png", "pins": [72]},
                        {"refs": ["guide.mp4", "ref.png", "ref2.jpg"], "pins": [12, 12]}, {"pins": [None]},
                        {"facefix": True, "canvas": "guide.mp4", "mask": "ref.png"},
                        {"pins": [0, 12]}, {"pins": [-1]}, {"pins": [73]}, {"pins": [True]},
                        {"keyframe_until": 1.1}, {"pins": [0], "window_frames": 39}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                tela.normalize_request({**request, **invalid})
        tela.normalize_request({**request, "pins": [0], "window_frames": 39, "keyframe_until": 0})

    def test_validation_rejects_traversal_missing_files_and_incompatible_options(self):
        cases = [
            {"mode": "fl2va", "prompt": "ok", "checkpoint": "../escape.safetensors"},
            {"mode": "fl2va", "prompt": "ok", "first_frame": "/etc/passwd"},
            {"mode": "fl2va", "prompt": "ok", "first_frame": "missing.png"},
            {"mode": "image", "prompt": "ok", "first_frame": "start.png"},
            {"mode": "fl2va", "prompt": "ok", "dwd_adapter": "pi_h3_dwd_adapter.safetensors", "cfg": 2},
            {"mode": "fl2va", "prompt": "ok", "checkpoint": "minimax-h3-fl2va-nvfp4.safetensors", "gpu": "L40S"},
            {"mode": "fl2va", "prompt": "ok", "quant": {"dit": "nvfp4"}, "gpu": "L40S"},
            {"mode": "image", "prompt": "ok", "audio": "generate"},
            {"mode": "image", "prompt": "ok", "frames": 22},
            {"mode": "image", "prompt": "ok", "quant": {"vae_video_dec": "int8"}},
            {"mode": "fl2va", "prompt": "ok", "quant": {"vae_video_dec": "int8:tile"}},
            {"mode": "fl2va", "prompt": "ok", "quant": {"vae_video_dec": "int4:tile"}},
            {"mode": "fl2va", "prompt": "ok", "dwd_adapter": "pi_h3_dwd_adapter.safetensors", "quant": {"vae_video_dec": "int8"}},
            {"mode": "fl2va", "prompt": "ok", "width": 500, "height": 500},
            {"mode": "fl2va", "prompt": "ok", "frames": 24},
            {"mode": "fl2va", "prompt": "ok", "frames": 720},
            {"mode": "fl2va", "prompt": "ok", "audio": "forced"},
            {"mode": "fl2va", "prompt": "ok", "audio": "forced", "refs": ["ref.png"]},
            {"mode": "ref2va", "prompt": "ok", "refs": ["voice.wav", "voice2.wav"]},
            {"mode": "ref2va", "prompt": "ok", "refs": [{"filename": "guide.mp4", "size": "832x480"}]},
            {"mode": "ref2va", "prompt": "ok", "refs": [{"filename": "voice.wav", "size": "0.5mp"}]},
            {"mode": "fl2va", "prompt": "ok", "knots": [1.0, 0.5, 0.6, 0.0]},
            {"mode": "fl2va", "prompt": "ok", "knots": [1.0, 0.5, 0.1]},
            {"mode": "fl2va", "prompt": "ok", "knots": [1.0, 0.50000001, 0.5, 0.0]},
            {"mode": "fl2va", "prompt": "ok", "frames": 73, "window_frames": 22, "dwd_adapter": "pi_h3_dwd_adapter.safetensors"},
            {"mode": "fl2va", "prompt": "ok", "frames": 73, "window_frames": 22, "cfg": 2.0},
        ]
        for body in cases:
            with self.subTest(body=body):
                with self.assertRaises(ValueError):
                    tela.validate_request(body, models_root=self.models, input_root=self.inputs)

        # Single-window requests (including tela snap_window_tokens rounding) allow dwd_adapter and cfg > 1.
        for ok_window in (
            {"frames": 73, "window_frames": 22, "cfg": 1.0},
            {"frames": 73, "window_frames": 70, "dwd_adapter": "pi_h3_dwd_adapter.safetensors"},
            {"frames": 73, "window_frames": 70, "cfg": 2.0},
            {"frames": 39, "window_frames": 22, "dwd_adapter": "pi_h3_dwd_adapter.safetensors"},
            {"frames": 39, "window_frames": 22, "cfg": 2.0},
        ):
            with self.subTest(ok_window=ok_window):
                tela.validate_request({"mode": "fl2va", "prompt": "ok", **ok_window},
                                      models_root=self.models, input_root=self.inputs)

        with self.assertRaisesRegex(ValueError, "22 or 39"):
            tela.normalize_request({"mode": "fl2va", "prompt": "ok", "frames": 24})

    def test_verify_request_files_checks_required_vaes(self):
        vae = self.models / "vae"
        # Missing video decoder VAE rejects default video job before GPU allocation.
        (vae / tela.VIDEO_VAE_INT8).unlink()
        with self.assertRaisesRegex(ValueError, "video_vae_decode"):
            tela.validate_request({"mode": "fl2va", "prompt": "ok"}, models_root=self.models, input_root=self.inputs)

        # DWD + audio="none" without visual refs needs no VAE at all.
        (vae / tela.AUDIO_VAE_FP32).unlink()
        (vae / tela.IMAGE_VAES[1]).unlink()
        tela.validate_request(
            {"mode": "fl2va", "prompt": "ok", "dwd_adapter": "pi_h3_dwd_adapter.safetensors", "audio": "none"},
            models_root=self.models,
            input_root=self.inputs,
        )

        # Adding first_frame with DWD requires video encoder VAE (fp16 or int8).
        with self.assertRaisesRegex(ValueError, "video_vae"):
            tela.validate_request(
                {"mode": "fl2va", "prompt": "ok", "first_frame": "start.png",
                 "dwd_adapter": "pi_h3_dwd_adapter.safetensors", "audio": "none"},
                models_root=self.models,
                input_root=self.inputs,
            )
        (vae / tela.VIDEO_VAE_FP16).write_bytes(b"vae")
        tela.validate_request(
            {"mode": "fl2va", "prompt": "ok", "first_frame": "start.png",
             "dwd_adapter": "pi_h3_dwd_adapter.safetensors", "audio": "none"},
            models_root=self.models,
            input_root=self.inputs,
        )

        # Image mode rejects when neither image VAE nor video_vae_decode exists; accepts ostris image VAE
        # even when a guide video is passed in refs (tela ignores guide videos for 1-frame image output).
        (vae / tela.VIDEO_VAE_FP16).unlink()
        with self.assertRaisesRegex(ValueError, "image_vae"):
            tela.validate_request({"mode": "image", "prompt": "ok"}, models_root=self.models, input_root=self.inputs)
        (vae / tela.IMAGE_VAES[0]).write_bytes(b"img-vae")
        tela.validate_request({"mode": "image", "prompt": "ok", "refs": ["guide.mp4"]},
                              models_root=self.models, input_root=self.inputs)

        # Video with video_vae_decode restored still rejects when audio_vae is missing for audio="generate".
        (vae / tela.VIDEO_VAE_INT8).write_bytes(b"vae")
        with self.assertRaisesRegex(ValueError, "audio_vae"):
            tela.validate_request({"mode": "fl2va", "prompt": "ok"}, models_root=self.models, input_root=self.inputs)
        # audio="none" succeeds without audio_vae even if an audio ref remains in refs (tela drops it).
        tela.validate_request({"mode": "fl2va", "prompt": "ok", "audio": "none", "refs": ["voice.wav"]},
                              models_root=self.models, input_root=self.inputs)


class TelaServerTests(unittest.IsolatedAsyncioTestCase):
    async def test_ensure_ready_starts_reuses_and_stops_subprocess(self):
        port = _free_port()
        stub_script = (
            "import json, sys\n"
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "class H(BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        self.send_response(200); self.send_header('Content-Type','application/json'); self.end_headers()\n"
            "        self.wfile.write(json.dumps({'ready': True}).encode())\n"
            "    def log_message(self, *a): pass\n"
            f"HTTPServer(('127.0.0.1', {port}), H).serve_forever()\n"
        )
        srv = tela.TelaServer(port=port)
        with tempfile.TemporaryDirectory() as tmp:
            srv.log_path = Path(tmp) / "tela.log"
            try:
                with patch.object(tela, "build_serve_command", return_value=[sys.executable, "-c", stub_script]):
                    self.assertTrue(await srv.ensure_ready({"mode": "image"}, "rev-1", startup_timeout=10.0))
                    first_pid = srv.process.pid
                    # Same command + models_revision reuses existing process.
                    self.assertTrue(await srv.ensure_ready({"mode": "image"}, "rev-1", startup_timeout=10.0))
                    self.assertEqual(srv.process.pid, first_pid)
            finally:
                await srv.stop()
            self.assertIsNone(srv.process)

    async def test_ensure_ready_honours_cancel_and_reports_early_exit(self):
        port = _free_port()
        srv = tela.TelaServer(port=port)
        with tempfile.TemporaryDirectory() as tmp:
            srv.log_path = Path(tmp) / "tela.log"
            # Cancel during startup loop before /health is ever ready.
            polls = 0
            async def cancel_on_second():
                nonlocal polls
                polls += 1
                return polls >= 2
            try:
                with patch.object(tela, "build_serve_command", return_value=[sys.executable, "-c", "import time; time.sleep(30)"]):
                    ready = await srv.ensure_ready({"mode": "image"}, "rev-1", startup_timeout=10.0, is_cancelled=cancel_on_second)
                self.assertFalse(ready)
                self.assertIsNone(srv.process)

                # Early crash surfaces exit code + log tail.
                script = "import sys; print('token=' + 'dummy' * 250); print('boom'); sys.exit(3)"
                with patch.object(tela, "build_serve_command", return_value=[sys.executable, "-c", script]):
                    with self.assertRaisesRegex(RuntimeError, r"code 3:[\s\S]*boom") as failure:
                        await srv.ensure_ready({"mode": "image"}, "rev-1", startup_timeout=10.0)
                    self.assertNotIn("dummy", str(failure.exception))
            finally:
                await srv.stop()


class TelaWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def video_server(self, statuses):
        requests = []
        video_path = "/v1/videos/vid_test"
        content = b"\x00\x00\x00\x18ftypmp42fakevideo"

        async def handle(request):
            payload = await request.json() if request.method == "POST" else None
            requests.append((request.method, request.path, payload))
            if request.method == "POST" and request.path == "/v1/videos":
                return web.json_response({"id": "vid_test", "status": "queued", "progress": 0}, status=202)
            if request.method == "GET" and request.path == video_path:
                return web.json_response(next(statuses))
            if request.method == "GET" and request.path == video_path + "/content":
                return web.Response(body=content, content_type="video/mp4")
            if request.method == "DELETE" and request.path == video_path:
                return web.json_response({"deleted": True})
            raise web.HTTPNotFound()

        app = web.Application()
        app.router.add_route("*", "/{path:.*}", handle)
        api = TestServer(app)
        await api.start_server()
        self.addAsyncCleanup(api.close)
        return tela.TelaServer(port=api.port), requests, content

    def test_error_preserves_model_diagnostics_but_hides_credential_values(self):
        for message in (
            "tela: magi2 prompt: vision token expansion exceeds 16384 token limit",
            "tela: invalid token count at position 5",
            "token limit",
            "tela: missing key in model state dict",
            "tela: missing key: blocks.0.weight",
            "tela: attention key dimension does not match",
        ):
            with self.subTest(message=message):
                self.assertEqual(tela._truncate_error(message), message)
        for line in (
            "Bearer dummy", "Authorization: Basic dummy", "HF_TOKEN: dummy", "token=dummy",
            "MODAL_TOKEN_ID=dummy", "AWS_ACCESS_KEY_ID=dummy", "cookies: dummy",
            '{"token_id":"dummy"}', '{"cookies":["dummy"]}', r'{\"token\":\"dummy\"}',
            "token_id dummy", "Token dummy", 'token "dummy"',
            "tela --token-id dummy", "password dummy", "secret dummy", "passwd=dummy",
            "('Cookie', 'dummy')", "Modal-Proxy-Key dummy",
            'config: {"api_key_comfy_org": "dummy"}', "{'access_token': 'dummy'}",
            "tela --token dummy", "tela --api-key=dummy", "key=dummy", "API key dummy", "ACCESS_TOKEN dummy",
            "https://example.test/input?sig=dummy", "https://user:dummy@example.test/",
            "download failed for hf_dummy_value", "password=" + "dummy" * 300,
        ):
            with self.subTest(line=line[:30]):
                self.assertEqual(tela._truncate_error(line + "\nmodel failed"), "[REDACTED]\nmodel failed")

    async def test_cli_failure_keeps_final_cause_without_private_log_lines(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cause = "tela: magi2 prompt: vision token expansion exceeds 16384 token limit"
        script = (f"print('progress\\n' * 900); print('Authorization: hidden'); "
                  f"print('input: /home/test/input'); print('{cause}'); exit(1)")
        with self.assertRaises(RuntimeError) as failure:
            await tela._render_cli([sys.executable, "-c", script], {}, root / "clip.mp4")
        saved = tela._truncate_error(str(failure.exception))
        self.assertLessEqual(len(saved), 1200)
        self.assertTrue(saved.rstrip().endswith(cause))
        self.assertIn("input: [REDACTED]", saved)
        self.assertNotIn("hidden", saved)
        self.assertNotIn("/home/test", saved)

        # The CLI byte window starts inside a single credential, with no following line.
        with self.assertRaises(RuntimeError) as failure:
            await tela._render_cli([sys.executable, "-c", "print('token=' + 'dummy' * 1200); exit(1)"], {}, root / "clip.mp4")
        self.assertNotIn("dummy", tela._truncate_error(str(failure.exception)))

    @patch.object(tela, "TELA_VERSION", (0, 6, 4))
    async def test_magi2_cli_publishes_video_without_starting_h3(self):
        from comfy_split import magi2

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(tela, JOBS=root/"jobs", STATE=root/"state", OUTPUT=root/"output"))
        self.enterContext(patch.dict(tela.MOUNTS, models=str(root/"models"), input=str(root/"input")))
        spec, _, _ = magi2.normalize_request({"prompt": "@private.txt", "seed": 22, "refs": ["actor.png", "rain.wav"]})
        server = tela.TelaServer()
        server.stop = AsyncMock()
        server.ensure_ready = AsyncMock()
        vols = volume_mocks("input", "output", "data", "models")

        async def render(*cmd, **kwargs):
            self.assertEqual(cmd[:2], ("tela", "render"))
            self.assertEqual(cmd[cmd.index("--checkpoint")+1], str(root/"models/magi2-482b/exl3"))
            self.assertEqual(cmd[cmd.index("--text-encoder")+1],
                             str(root/"models/text_encoders/qwen3.5_27b_w4a8_int.safetensors"))
            self.assertEqual(Path(cmd[cmd.index("--prompt")+1][1:]).read_text(), "@private.txt")
            self.assertEqual([cmd[i+1] for i, v in enumerate(cmd) if v == "--ref"],
                             [str(root/"input/actor.png"), str(root/"input/rain.wav")])
            Path(cmd[cmd.index("--output")+1]).write_bytes(b"movie")
            return SimpleNamespace(wait=AsyncMock(return_value=0), returncode=0)

        with patch.object(tela, "server", server), patch.object(asyncio, "create_subprocess_exec", render):
            result = await tela.run_tela_worker({"id": "33333333-3333-4333-8333-333333333333", "tela": spec},
                                                SimpleNamespace(put=remote_mock()), SimpleNamespace(get_many=remote_mock([])), vols)
        self.assertEqual(result["status"], "completed", result)
        server.ensure_ready.assert_not_awaited()
        entry = result["history"]["outputs"]["1"]["images"][0]
        self.assertEqual(entry["format"], "video/mp4")
        self.assertEqual((root/"output"/entry["subfolder"]/entry["filename"]).read_bytes(), b"movie")
        vols["output"].commit.aio.assert_awaited_once()

    @patch.object(tela, "TELA_VERSION", (0, 5, 20))
    @patch.object(tela, "RESTRICTED_HTTP", True)
    async def test_selflift_cli_stop_and_private_resume(self):
        from comfy_split import selflift

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(tela.MOUNTS, data=str(root), models=str(root / "models")))
        self.enterContext(patch.multiple(tela, JOBS=root/"jobs", STATE=root/"state", OUTPUT=root/"output"))
        job_id = "77777777-7777-4777-8777-777777777777"
        args = {"mode": "fl2va", "prompt": "@private.txt", "steps": 4, "frames": 5, "seed": 123,
                "size": "256x256", "audio": "none", "refs": ["ref.png"]}
        spec, _, _ = tela.normalize_request({**args, "stop_after_step": 3})
        cmd = tela.build_serve_command(spec, listen=None)
        self.assertEqual(cmd[:2], ["tela", "render"])
        self.assertNotIn("--allow-local-paths", cmd)
        stub = root / "render.py"
        stub.write_text("""
import json, sys
from pathlib import Path
def value(key):
    return sys.argv[sys.argv.index(key) + 1]
assert value("--stop-after-step") == "3"
assert Path(value("--prompt")[1:]).read_text() == "@private.txt"
assert value("--ref").endswith("/ref.png")
header = json.dumps({"video":{"shape":[24,2,16,16],"dtype":"F32","data_offsets":[0,49152]}}).encode()
Path(value("--output")).write_bytes(len(header).to_bytes(8, "little") + header + bytes(49152))
""")
        vols = volume_mocks("input", "output", "data", "models")
        with patch.object(tela, "build_serve_command", return_value=[sys.executable, str(stub)]):
            result = await tela.run_tela_worker({"id": job_id, "tela": spec}, SimpleNamespace(put=remote_mock()),
                                                SimpleNamespace(get_many=remote_mock([])), vols)
        self.assertEqual(result["status"], "completed", result)
        self.assertFalse(result["history"]["outputs"])
        vols["output"].commit.aio.assert_not_awaited()
        resume = {**args, "resume_from": job_id, "resume_step": 3, "seed": -1}
        _seed_models(root / "models", root / "input")
        def validate(body):
            return tela.validate_request(body, models_root=root/"models", input_root=root/"input")[0]
        for change in ({"resume_from": "../x"}, {"resume_step": 2}, {"size": "512x512"},
                       {"steps": 5}, {"resume_lifted": True}, {"stop_after_step": 3}, {"size": "1mp"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate({**resume, **change})
        original = selflift.latent_path(job_id)
        lifted = selflift.latent_path(job_id, True)
        header = json.dumps({"video": {"shape": [24, 2, 32, 32], "dtype": "F32", "data_offsets": [0, 196608]}}).encode()
        lifted.write_bytes(len(header).to_bytes(8, "little") + header + bytes(196608))
        del resume["size"]
        for file, flag in ((original, False), (lifted, True)):
            saved = validate({**resume, "resume_lifted": flag})
            payload = tela.build_render_payload(saved, root/"video.mp4")
            self.assertEqual(payload["seed"], 123)
            self.assertEqual(payload["size"], "512x512" if flag else "256x256")
            self.assertEqual(payload["options"], [f"canvas={file}", "resume-step=3", "denoise=1"])

    async def test_run_tela_worker_publishes_output_and_records_local_models_revision(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output_dir, jobs_dir, state_dir, models_dir = root / "output", root / "jobs", root / "state", root / "models"
            for d in (output_dir, jobs_dir, state_dir, models_dir):
                d.mkdir()
            (models_dir / "weight.safetensors").write_bytes(b"weights")
            expected_rev = storage.catalog_revision(models_dir)

            vols = volume_mocks("input", "output", "data", "models")
            emitted = []
            events = SimpleNamespace(put=SimpleNamespace(aio=AsyncMock(side_effect=lambda v, **kw: emitted.append(v))))
            commands = SimpleNamespace(
                get=remote_mock("run"),
                get_many=remote_mock([]),
            )

            fake_server, requests, content = await self.video_server(iter([
                {"status": "in_progress", "progress": 65},
                {"status": "in_progress", "progress": 65},
                {"status": "completed", "progress": 100, "tela": {"wall_ms": 12300, "dit_ms": 9900},
                 "frames": 124, "width": 512, "height": 320},
            ]))
            fake_server.ensure_ready = AsyncMock(return_value=True)
            fake_server.stop = AsyncMock()

            spec = {
                "id": "11111111-1111-4111-8111-111111111111",
                "operation": "generate",
                "backend": "tela",
                "allocation": "alloc-1",
                "models_revision": "stale-gateway-rev",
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
                patch.dict(tela.MOUNTS, {**tela.MOUNTS, "models": str(models_dir)}),
                patch.object(tela, "OUTPUT", output_dir),
                patch.object(tela, "JOBS", jobs_dir),
                patch.object(tela, "STATE", state_dir),
                patch.object(tela, "server", fake_server),
            ):
                result = await tela.run_tela_worker(spec, events, commands, vols, device="RTX-PRO-6000")

            self.assertEqual(result["status"], "completed")
            # Ensure sync/async Modal RPC payload fits well below the 8 KiB spawn() limit.
            self.assertLess(len(json.dumps(result).encode()), 8192)
            # Worker records the locally computed models_revision after reloading the Volume.
            self.assertEqual(fake_server.ensure_ready.await_args.args[1], expected_rev)
            rows = media_server.output_rows({"history": result["history"]})
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["kind"], "video")
            saved_file = output_dir / rows[0]["subfolder"] / rows[0]["filename"]
            self.assertEqual(saved_file.read_bytes(), content)
            self.assertEqual(result["history"]["meta"]["1"]["tela"], {
                "wall_ms": 12300, "dit_ms": 9900, "frames": 124, "width": 512, "height": 320,
            })
            self.assertEqual([data["event"]["data"] for data in emitted if data.get("event", {}).get("type") == "progress"],
                             [{"prompt_id": spec["id"], "node": "1", "value": pct, "max": 100, "unit": "percent"}
                              for pct in (0, 65, 100)])
            self.assertEqual([r[:2] for r in requests], [("POST", "/v1/videos"), *[("GET", "/v1/videos/vid_test")] * 3,
                             ("GET", "/v1/videos/vid_test/content"), ("DELETE", "/v1/videos/vid_test")])
            self.assertEqual(requests[0][2]["audio"], "generate")
            self.assertNotIn("out", requests[0][2])
            fake_server.stop.assert_not_awaited()
            self.assertTrue((jobs_dir / (spec["id"] + ".json")).is_file())
            vols["output"].commit.aio.assert_awaited()

    async def test_video_cancel_before_allocation_and_during_render(self):
        server, requests, _ = await self.video_server(iter([{"status": "in_progress", "progress": 65}]))
        server.ensure_ready = AsyncMock(return_value=True)
        server.stop = AsyncMock()
        spec = {"id": "33333333-3333-4333-8333-222222222222", "operation": "generate", "allocation": "alloc-test",
                "tela": {"mode": "ref2va", "prompt": "test", "frames": 22, "seed": 1, "output_format": "mp4"}}
        events = SimpleNamespace(put=remote_mock())
        commands = SimpleNamespace(get=remote_mock("stop"), get_many=remote_mock([]))
        vols = volume_mocks("input", "output", "data", "models")
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(tela, "server", server),
            patch.object(tela, "JOBS", Path(tmp)),
            patch.object(tela, "STATE", Path(tmp)),
            patch.object(tela, "OUTPUT", Path(tmp) / "output"),
        ):
            waiting = await tela.run_tela_worker(spec, events, commands, vols)
            self.assertEqual(waiting["status"], "cancelled")
            server.ensure_ready.assert_not_awaited()
            self.assertEqual(requests, [])

            commands.get.aio.return_value = "run"

            async def interrupt_on_progress(msg, **kwargs):
                if msg.get("event", {}).get("data", {}).get("value") == 65:
                    self.assertEqual(kwargs["partition"], spec["id"])
                    commands.get_many.aio.return_value = [{"type": "interrupt"}]

            events.put.aio.side_effect = interrupt_on_progress
            running = await tela.run_tela_worker(spec, events, commands, vols)
            self.assertEqual(running["status"], "cancelled")
            server.stop.assert_awaited_once()
            self.assertEqual([r[0] for r in requests], ["POST", "GET"])
            self.assertFalse((Path(tmp) / "output").exists())
            vols["output"].commit.aio.assert_not_awaited()

    async def test_video_engine_failure_preserves_reason(self):
        server, requests, _ = await self.video_server(iter([{"status": "failed", "error": {"message": "encoder failed"}}]))
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "result.mp4"
            with self.assertRaisesRegex(RuntimeError, "encoder failed"):
                await tela._render_video(server.url, {"prompt": "test"}, output, AsyncMock())
            self.assertFalse(output.exists())
            self.assertEqual([r[0] for r in requests], ["POST", "GET"])

    async def test_run_tela_worker_interrupt_cancels_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output_dir, jobs_dir, state_dir = root / "output", root / "jobs", root / "state"
            for d in (output_dir, jobs_dir, state_dir):
                d.mkdir()
            vols = volume_mocks("input", "output", "data", "models")
            events = SimpleNamespace(put=remote_mock())

            render_started = threading.Event()
            render_release = threading.Event()
            render_exited = threading.Event()

            async def get_many(*args, **kwargs):
                return [{"type": "interrupt"}] if render_started.is_set() else []

            commands = SimpleNamespace(
                get=remote_mock("run"),
                get_many=SimpleNamespace(aio=AsyncMock(side_effect=get_many)),
            )

            def slow_http(url, payload=None, timeout=60.0):
                render_started.set()
                render_release.wait(timeout=5.0)
                render_exited.set()
                raise RuntimeError("connection closed after server stop")

            fake_server = tela.TelaServer()
            fake_server.ensure_ready = AsyncMock(return_value=True)
            fake_server.stop = AsyncMock(side_effect=lambda: render_release.set())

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
            self.assertTrue(render_started.is_set())
            self.assertTrue(render_exited.wait(timeout=2.0))
            fake_server.stop.assert_awaited()
            self.assertEqual(list(output_dir.rglob("*")), [])

    async def test_run_tela_worker_interrupt_during_startup_skips_render(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output_dir, jobs_dir, state_dir = root / "output", root / "jobs", root / "state"
            for d in (output_dir, jobs_dir, state_dir):
                d.mkdir()
            vols = volume_mocks("input", "output", "data", "models")
            events = SimpleNamespace(put=remote_mock())
            commands = SimpleNamespace(get=remote_mock("run"), get_many=remote_mock([{"type": "interrupt"}]))

            fake_server = tela.TelaServer()
            fake_server.ensure_ready = AsyncMock(return_value=False)
            fake_server.stop = AsyncMock()
            http_spy = unittest.mock.Mock(side_effect=AssertionError("render must not be called"))

            spec = {
                "id": "33333333-3333-4333-8333-333333333333",
                "operation": "generate",
                "backend": "tela",
                "tela": {"mode": "image", "checkpoint": tela.DEFAULT_CHECKPOINTS["image"], "loras": [],
                         "prompt": "test", "prompt_neg": "", "frames": 1, "seed": 7, "output_format": "png",
                         "quant": {}, "spark": False},
            }
            with (
                patch.object(tela, "OUTPUT", output_dir),
                patch.object(tela, "JOBS", jobs_dir),
                patch.object(tela, "STATE", state_dir),
                patch.object(tela, "server", fake_server),
                patch.object(tela, "_http_json", http_spy),
            ):
                result = await tela.run_tela_worker(spec, events, commands, vols, device="RTX-PRO-6000")
            self.assertEqual(result["status"], "cancelled")
            http_spy.assert_not_called()

    async def test_run_tela_worker_started_marker_and_render_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output_dir, jobs_dir, state_dir = root / "output", root / "jobs", root / "state"
            for d in (output_dir, jobs_dir, state_dir):
                d.mkdir()
            vols = volume_mocks("input", "output", "data", "models")
            events = SimpleNamespace(put=remote_mock())
            commands = SimpleNamespace(get=remote_mock("run"), get_many=remote_mock([]))
            fake_server = tela.TelaServer()
            fake_server.ensure_ready = AsyncMock(return_value=True)
            fake_server.stop = AsyncMock()

            # Pre-existing .started.json prevents automatic replay.
            started_id = "44444444-4444-4444-8444-444444444444"
            (jobs_dir / f"{started_id}.started.json").write_text('{"id":"x"}')
            base_tela = {"mode": "image", "checkpoint": tela.DEFAULT_CHECKPOINTS["image"], "loras": [],
                         "prompt": "test", "prompt_neg": "", "frames": 1, "seed": 7, "output_format": "png",
                         "quant": {}, "spark": False}
            with (
                patch.object(tela, "OUTPUT", output_dir),
                patch.object(tela, "JOBS", jobs_dir),
                patch.object(tela, "STATE", state_dir),
                patch.object(tela, "server", fake_server),
            ):
                unknown = await tela.run_tela_worker({"id": started_id, "operation": "generate", "tela": base_tela},
                                                     events, commands, vols, device="RTX-PRO-6000")
            self.assertEqual(unknown["status"], "unknown")
            fake_server.ensure_ready.assert_not_awaited()

            # Render failure stops the server and persists status=failed.
            fail_id = "55555555-5555-4555-8555-555555555555"
            with (
                patch.object(tela, "OUTPUT", output_dir),
                patch.object(tela, "JOBS", jobs_dir),
                patch.object(tela, "STATE", state_dir),
                patch.object(tela, "server", fake_server),
                patch.object(tela, "_http_json", return_value={"ok": False, "error": "CUDA OOM"}),
            ):
                failed = await tela.run_tela_worker({"id": fail_id, "operation": "generate", "tela": base_tela},
                                                    events, commands, vols, device="RTX-PRO-6000")
            self.assertEqual(failed["status"], "failed")
            self.assertIn("CUDA OOM", failed["error"])
            fake_server.stop.assert_awaited()

    async def test_run_tela_worker_preserves_models_revision_when_other_volume_is_busy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output_dir, jobs_dir, state_dir = root / "output", root / "jobs", root / "state"
            for d in (output_dir, jobs_dir, state_dir):
                d.mkdir()
            vols = volume_mocks("input", "output", "data", "models")
            vols["input"].reload.aio = AsyncMock(side_effect=[RuntimeError("open files"), None])
            events = SimpleNamespace(put=remote_mock())
            commands = SimpleNamespace(get=remote_mock("run"), get_many=remote_mock([]))

            def fake_http(url, payload=None, timeout=60.0):
                self.assertTrue(url.endswith("/v1/images/generations"))
                self.assertNotIn("out", payload)
                self.assertEqual(payload["output_format"], "png")
                return {"data": [{"b64_json": "cG5n"}], "size": "512x320"}

            fake_server = tela.TelaServer()
            fake_server.process = SimpleNamespace(poll=lambda: None)
            fake_server.models_revision = "rev-warm"

            async def fake_stop():
                fake_server.process = None
                fake_server.models_revision = None

            fake_server.stop = AsyncMock(side_effect=fake_stop)
            fake_server.ensure_ready = AsyncMock(return_value=True)

            spec = {
                "id": "66666666-6666-4666-8666-666666666666",
                "operation": "generate",
                "backend": "tela",
                "models_revision": "rev-warm",
                "tela": {"mode": "image", "checkpoint": tela.DEFAULT_CHECKPOINTS["image"], "loras": [],
                         "prompt": "test", "prompt_neg": "", "frames": 1, "seed": 7, "output_format": "png",
                         "quant": {}, "spark": False},
            }
            with (
                patch.object(tela, "OUTPUT", output_dir),
                patch.object(tela, "JOBS", jobs_dir),
                patch.object(tela, "STATE", state_dir),
                patch.object(tela, "server", fake_server),
                patch.object(tela, "RESTRICTED_HTTP", True),
                patch.object(tela, "_http_json", side_effect=fake_http),
            ):
                result = await tela.run_tela_worker(spec, events, commands, vols, device="RTX-PRO-6000")

            self.assertEqual(result["status"], "completed")
            fake_server.stop.assert_awaited_once()
            vols["models"].reload.aio.assert_not_awaited()
            self.assertEqual(fake_server.ensure_ready.await_args.args[1], "rev-warm")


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

    async def test_upscale_selects_worker_and_keeps_model_on_retry_and_replay(self):
        flash = SimpleNamespace(spawn=remote_mock(SimpleNamespace(object_id="fc-flash")))
        relay = SimpleNamespace(spawn=remote_mock(SimpleNamespace(object_id="fc-relay")))
        self.control.upscale_workers.update(flashvsr=flash, relayvsr=relay)
        video = self.inputs / "reused_h3.mp4"
        video.touch()
        headers = {"X-Split-Remote-Tool": "1", "X-Modal-Execution-Mode": "split",
                   "Idempotency-Key": "remote-mcp:upscale-1"}
        path = "/_remote_mcp/upscale_video"
        body = {"filename": video.name}
        with patch.dict(gateway.storage.MOUNTS, input=str(self.inputs)):
            self.assertEqual((await self.client.post(path, json=body)).status, 403)
            first = await self.client.post(path, headers=headers, json=body)
            self.assertEqual(first.status, 200)
            receipt = await first.json()
            self.assertEqual((receipt["backend"], receipt["gpu"]), ("flashvsr", "L40S"))
            video.unlink()
            retry = await self.client.post(path, headers=headers, json={**body, "model": "flashvsr"})
            self.assertEqual(await retry.json(), receipt)
            changed = await self.client.post(path, headers=headers, json={**body, "model": "relayvsr"})
            self.assertEqual(changed.status, 409)
            conflict = await self.client.post(path, headers=headers, json={"filename": "other.mp4"})
            self.assertEqual(conflict.status, 409)
            job = self.control.journal.data["jobs"][receipt["prompt_id"]]
            await self.control.spawn(job, "generate")
            self.assertEqual(flash.spawn.aio.call_args.args[0]["flashvsr"], {"volume": "input", **body})
            # H3 outputs are resolved directly from committed job history, without copying into inputs.
            prior = self.control.journal.enqueue({"prompt": {"1": {"class_type": "TelaMiniMaxH3", "inputs": {}}}}, "h3-source")
            prior.update(status="completed", history={"outputs": {"1": {"images": [
                {"type": "output", "filename": "h3.mp4", "subfolder": "clips"}]}}})
            direct = {"source_prompt_id": prior["id"], "output_index": 0, "model": "relayvsr", "scale": 4}
            headers["Idempotency-Key"] = "remote-mcp:upscale-h3-relayvsr"
            source = await self.client.post(path, headers=headers, json=direct)
            self.assertEqual(source.status, 200)
            source_id = (await source.json())["prompt_id"]
            upscale_job = self.control.journal.data["jobs"][source_id]
            self.assertEqual((upscale_job["backend"], upscale_job["gpu"]), ("relayvsr", "L40S"))
            await self.control.spawn(upscale_job, "generate")
            resolved = relay.spawn.aio.call_args.args[0]["relayvsr"]
            self.assertEqual(resolved, {"volume": "output", "filename": "clips/h3.mp4", "scale": 4})
            saved = saved_catalog.SavedCatalog(self.state.parent, self.models).job_workflow({"prompt_id": source_id})
            self.assertEqual((saved["tool"], saved["arguments"]), ("upscale_video", direct))
            replay = production.production("get_job_workflow", {"prompt_id": source_id}, self.control.journal.data["jobs"])
            self.assertEqual((replay["tool"], replay["arguments"]), ("upscale_video", direct))
            replay = production.production("get_job_workflow", {"prompt_id": job["id"]}, self.control.journal.data["jobs"])
            self.assertEqual((replay["tool"], replay["arguments"]), ("upscale_video", {**body, "model": "flashvsr"}))
            self.comfy_worker.spawn.aio.assert_not_awaited()
            self.tela_rtx.spawn.aio.assert_not_awaited()

    async def test_relay_retry_and_dispatch_after_gpu_change(self):
        path = "/_remote_mcp/upscale_video"
        headers = {"X-Split-Remote-Tool": "1", "X-Modal-Execution-Mode": "split",
                   "Idempotency-Key": "remote-mcp:old-relay"}
        args = {"filename": "old.mp4"}
        graph = {"prompt": {"1": {"class_type": "RelayVSRVideo2x", "inputs": args}},
                 "relayvsr": {"volume": "input", **args}}
        job = self.control.journal.enqueue(graph, headers["Idempotency-Key"])
        job.update(backend="relayvsr", gpu="RTX-PRO-6000",
                   mcp_digest=gateway.body_digest({"backend": "relayvsr", "gpu": "RTX-PRO-6000", "relayvsr": args}))
        body = {**args, "model": "relayvsr"}
        retry = await self.client.post(path, headers=headers, json=body)
        self.assertEqual((await retry.json())["prompt_id"], job["id"])
        relay = SimpleNamespace(spawn=remote_mock(SimpleNamespace(object_id="fc-relay")))
        self.control.upscale_workers["relayvsr"] = relay
        await self.control.spawn(job, "generate")
        relay.spawn.aio.assert_awaited_once()
        retry = await self.client.post(path, headers=headers, json=body)
        receipt = await retry.json()
        self.assertEqual((receipt["prompt_id"], receipt["gpu"]), (job["id"], "L40S"))
        conflict = await self.client.post(path, headers=headers, json={**body, "filename": "other.mp4"})
        self.assertEqual(conflict.status, 409)

    async def test_retired_seedvr2_returns_existing_receipt_only(self):
        path = "/_remote_mcp/upscale_video"
        key = "remote-mcp:legacy-seed"
        headers = {"X-Split-Remote-Tool": "1", "X-Modal-Execution-Mode": "split", "Idempotency-Key": key}
        args = {"filename": "old.mp4"}
        graph = {"prompt": {"1": {"class_type": "SeedVR2Video2x", "inputs": args}}}
        job = self.control.journal.enqueue(graph, key)
        job.update(status="completed", backend="seedvr2", gpu="L40S",
                   mcp_digest=gateway.body_digest({"backend": "seedvr2", "gpu": "L40S", "seedvr2": args}))
        body = {**args, "model": "seedvr2"}
        retry = await self.client.post(path, headers=headers, json=body)
        self.assertEqual((await retry.json())["prompt_id"], job["id"])
        headers["Idempotency-Key"] = key + "-new"
        refused = await self.client.post(path, headers=headers, json=body)
        self.assertGreaterEqual(refused.status, 400)
        self.assertIn("relayvsr", (await refused.json())["error"])
        saved = production.production("get_job_workflow", {"prompt_id": job["id"]}, self.control.journal.data["jobs"])
        self.assertEqual(saved["arguments"], body)
        self.assertIn("relayvsr", saved["note"])

        queued = self.control.journal.enqueue(graph, "old-queued-job")
        queued.update(backend="seedvr2", gpu="L40S")
        await self.control.spawn(queued, "generate")
        self.assertEqual(queued["status"], "failed")
        self.comfy_worker.spawn.aio.assert_not_awaited()

    async def test_upscale_jobs_keep_dedicated_gpu_during_manual_and_automatic_switches(self):
        self.control.journal.data["gpu_fallback"].update(enabled=True, minutes=1, gpu="RTX-PRO-6000")
        jobs = {}
        for backend, node in (("flashvsr", "FlashVSRPlusVideo2x"), ("seedvr2", "SeedVR2Video2x"),
                              ("relayvsr", "RelayVSRVideo2x"), ("comfyui", "KSampler")):
            job = self.control.journal.enqueue({"prompt": {"1": {"class_type": node, "inputs": {}}}}, backend)
            job.update(status="running", backend=backend, gpu="L40S", allocation=backend,
                       allocation_granted=False, submitted_at=time.time() - 120)
            jobs[backend] = job
        with patch.object(self.control, "switch_gpu", new_callable=AsyncMock) as switch:
            for backend in ("flashvsr", "seedvr2", "relayvsr"):
                response = await self.client.post(f"/split/jobs/{jobs[backend]['id']}/gpu", json={"gpu": "RTX-PRO-6000"})
                self.assertEqual(response.status, 409)
                self.assertIn(jobs[backend]["gpu"], (await response.json())["error"])
            switch.assert_not_awaited()
            with patch.object(self.control, "read_result", return_value=None):
                await self.control.dispatch_jobs()
            switch.assert_awaited_once_with(jobs["comfyui"], "RTX-PRO-6000", "自動")

    @patch.object(tela, "TELA_VERSION", (0, 6, 4))
    async def test_ideogram_checks_images_before_enqueue(self):
        from PIL import Image
        from comfy_split import ideogram

        self.enterContext(patch.dict(storage.MOUNTS, models=str(self.models), input=str(self.inputs)))
        for path in ideogram.MODELS.values():
            (self.models / path).touch()
        for name, size in [("photo", (4032, 3024)), ("large", (6000, 4000)), ("small", (200, 200)),
                           ("wide", (1540, 256)), ("thin", (1568, 256))]:
            Image.new("1", size).save(self.inputs / (name + ".png"))
        Image.new("L", (256, 256)).save(self.inputs / "motion.png", save_all=True,
                                        append_images=[Image.new("L", (256, 256), 255)])
        headers = {"X-Split-Remote-Tool": "1", "X-Modal-Execution-Mode": "split", "Idempotency-Key": "images"}
        for args, reason in [
            ({"refs": ["photo.png"] * 2}, "23688.*20480"),
            ({"refs": ["thin.png"]}, "thin.png.*6:1"),
            ({"canvas": "large.png"}, "large.png.*16777216"),
            ({"canvas": "small.png"}, "small.png.*256"),
            ({"canvas": "thin.png"}, "thin.png.*6:1"),
            ({"refs": ["ref.png"]}, "ref.png"),
            ({"canvas": "wide.png", "mask": "ref.png"}, "ref.png"),
            ({"refs": ["motion.png"]}, "motion.png"),
            ({"refs": ["photo.png"], "snapback": True, "width": 1024, "height": 1024}, "snapback"),
        ]:
            with self.subTest(args=args):
                response = await self.client.post("/_remote_mcp/ideogram", headers=headers, json={"prompt": "desk", **args})
                self.assertEqual(response.status, 409)
                self.assertRegex((await response.json())["error"], reason)
        self.assertFalse(self.control.journal.data["jobs"])
        edit = {"prompt": "desk", "refs": ["photo.png"]}
        self.assertTrue(ideogram.normalize_request(edit)[0]["snapback"])
        custom, *_ = ideogram.normalize_request({**edit, "width": 1024, "height": 1024})
        self.assertFalse(custom["snapback"])
        await tela.check_uploaded_media(custom, self.volumes["input"])
        # A large reference is downscaled, a custom canvas uses the requested dimensions.
        spec, *_ = ideogram.normalize_request({"prompt": "desk", "refs": ["large.png", "wide.png"],
                                               "canvas": "large.png", "width": 1024, "height": 1024})
        await tela.check_uploaded_media(spec, self.volumes["input"])

    @patch.object(tela, "TELA_VERSION", (0, 6, 4))
    async def test_ideogram_inspects_copies_outside_locks_and_rechecks_before_enqueue(self):
        from PIL import Image
        from comfy_split import ideogram

        # Contended asyncio locks belong to the test's isolated event loop.
        self.enterContext(patch.object(input_media, "_lock", asyncio.Lock()))
        self.enterContext(patch.dict(storage.MOUNTS, models=str(self.models), input=str(self.inputs)))
        for path in ideogram.MODELS.values():
            (self.models / path).touch()
        for name in ("ref.png", "start.png", "mask.png"):
            Image.new("L", (512, 512)).save(self.inputs / name)
        headers = {"X-Split-Remote-Tool": "1", "X-Modal-Execution-Mode": "split", "Idempotency-Key": "edit"}
        body = {"prompt": "desk", "refs": ["ref.png"], "canvas": "start.png", "mask": "mask.png"}
        url = "/_remote_mcp/ideogram"
        read = ideogram._image_size
        inspected = []

        def inspect(path, name, label):
            inspected.append((name, self.control.lock.locked(), input_media._lock.locked()))
            self.assertFalse(path.is_relative_to(self.inputs))
            size = read(path, name, label)
            if name == "mask.png":
                (self.inputs / "ref.png").write_bytes(b"changed")
            return size

        with patch.object(ideogram, "_image_size", side_effect=inspect):
            response = await self.client.post(url, headers=headers, json=body)
        self.assertEqual(inspected, [(name, False, False) for name in ("ref.png", "start.png", "mask.png")])
        self.assertEqual(response.status, 409)
        self.assertIn("ref.png", (await response.json())["error"])
        self.assertFalse(self.control.journal.data["jobs"])

        Image.new("L", (512, 512)).save(self.inputs / "ref.png")
        check = tela.check_uploaded_media
        barrier = asyncio.Barrier(2)

        async def concurrent(*args):
            result = await check(*args)
            await asyncio.wait_for(barrier.wait(), 2)
            return result

        with patch.object(tela, "check_uploaded_media", side_effect=concurrent):
            first, retry = await asyncio.gather(*(self.client.post(url, headers=headers, json=body) for _ in range(2)))
        self.assertEqual((first.status, retry.status), (200, 200))
        self.assertEqual((await first.json())["prompt_id"], (await retry.json())["prompt_id"])
        self.assertEqual(len(self.control.journal.data["jobs"]), 1)

    @patch.object(tela, "TELA_VERSION", (0, 6, 4))
    @patch.object(tela, "RESTRICTED_HTTP", True)
    async def test_ideogram_validates_edits_and_publishes_cli_image(self):
        from PIL import Image
        from comfy_split import ideogram
        from scripts.prepare_models import read_assets

        headers = {"X-Split-Remote-Tool": "1", "X-Modal-Execution-Mode": "split", "Idempotency-Key": "ideogram"}
        url = "/_remote_mcp/ideogram"
        for name in ("start.png", "ref.png"):
            Image.new("L", (512, 512)).save(self.inputs / name)
        raw = {"prompt": "Replace the sign", "seed": 0, "canvas": "start.png", "mask": "ref.png", "denoise": 0.7}
        self.assertEqual((await self.client.post(url, json=raw)).status, 403)
        self.enterContext(patch.dict(storage.MOUNTS, models=str(self.models), input=str(self.inputs)))
        self.enterContext(patch.multiple(tela, JOBS=self.state/"jobs", STATE=self.state, OUTPUT=self.state/"output"))
        self.assertEqual((await self.client.post(url, json=raw, headers=headers)).status, 409)
        for asset in read_assets(Path(__file__).parents[2] / "scripts/ideogram-models.json"):
            (self.models / asset["destination_subdir"] / Path(asset["filename"]).name).touch()
        for bad in ({"mask": "ref.png"}, {"denoise": 0.6}, {"width": 512}, {"width": 512, "height": 513},
                    {"width": 256, "height": 2048}, {"refs": ["guide.mp4"]}, {"canvas": "../outside.png"},
                    {"refs": ["missing.png"]}, {"snapback": True}):
            response = await self.client.post(url, json={"prompt": "a sign", **bad}, headers=headers)
            self.assertEqual(response.status, 409, bad)
        self.assertFalse(self.control.journal.data["jobs"])
        response = await self.client.post(url, json=raw, headers=headers)
        self.assertEqual(response.status, 200)
        receipt = await response.json()
        self.assertEqual(receipt["gpu"], "L40S")
        replay = production.production("get_job_workflow", receipt, self.control.journal.data["jobs"])
        self.assertEqual(replay["tool"], "generate_ideogram")
        self.assertGreater(replay["arguments"]["seed"], 0)
        spec = self.control.journal.data["jobs"][receipt["prompt_id"]]["body"]["tela"]
        self.assertEqual(ideogram.normalize_request(replay["arguments"])[0], spec)

        async def render(cmd, payload, output):
            self.assertEqual(payload["mask"], self.inputs / "ref.png")
            self.assertEqual(payload["canvas"], self.inputs / "start.png")
            self.assertEqual(payload["denoise"], 0.7)
            self.assertNotIn("size", payload)
            output.write_bytes(b"png")
            return {"ok": True}

        with patch.object(tela, "_render_cli", render), patch.object(tela, "server", tela.TelaServer()):
            result = await tela.run_tela_worker({"id": receipt["prompt_id"], "tela": spec},
                                                SimpleNamespace(put=remote_mock()), SimpleNamespace(get_many=remote_mock([])),
                                                self.volumes)
        self.assertEqual(result["status"], "completed", result)
        image = result["history"]["outputs"]["1"]["images"][0]
        self.assertTrue(image["filename"].endswith("_ideogram.png"))
        self.assertEqual((tela.OUTPUT / image["subfolder"] / image["filename"]).read_bytes(), b"png")

    @patch.object(tela, "TELA_VERSION", (0, 6, 4))
    async def test_magi2_reference_limits_before_enqueue(self):
        from PIL import Image
        from comfy_split import magi2

        Image.new("L", (512, 512)).save(self.inputs / "ref.png")
        headers = {"X-Split-Remote-Tool": "1", "X-Modal-Execution-Mode": "split", "Idempotency-Key": "limits"}
        self.enterContext(patch.dict(storage.MOUNTS, models=str(self.models), input=str(self.inputs)))
        for ext in ("mp4", "WAV"):
            names = [f"clip{i}.{ext}" for i in range(11)]
            magi2.normalize_request({"prompt": "rain", "refs": names[:10]})
            with self.assertRaisesRegex(ValueError, "clip10.*10"):
                magi2.normalize_request({"prompt": "rain", "refs": names})
        for refs, seconds, reason in [
            (["ref.png", "voice.wav"], 1, "voice.wav.*2.*30"),
            (["guide.mp4"], 31, "guide.mp4.*2.*30"),
            (["guide.mp4", "guide.mp4", "guide2.mp4"], 21, "guide2.mp4.*60"),
            (["voice.wav", "voice.wav", "voice2.wav"], 21, "voice2.wav.*60"),
            (["voice.wav"], None, "voice.wav"),
        ]:
            info = {"streams": [{"codec_type": "audio"}], "duration_seconds": seconds, "video_duration_seconds": seconds}
            with self.subTest(refs=refs, seconds=seconds), patch.object(production, "probe_streams", return_value=info):
                response = await self.client.post("/_remote_mcp/magi2", headers=headers, json={"prompt": "rain", "refs": refs})
                self.assertEqual(response.status, 409)
                self.assertRegex((await response.json())["error"], reason)
        self.assertFalse(self.control.journal.data["jobs"])

    @patch.object(tela, "TELA_VERSION", (0, 6, 4))
    async def test_magi2_vision_budget_before_enqueue(self):
        from PIL import Image
        from comfy_split import magi2

        self.enterContext(patch.dict(storage.MOUNTS, models=str(self.models), input=str(self.inputs)))
        for _, _, files in magi2.releases("exl3"):
            for _, filename in files:
                target = self.models / filename
                target.parent.mkdir(parents=True, exist_ok=True)
                target.touch()
        (self.models / magi2.WAN_VAE).touch()
        photo = Image.new("L", (4032, 3024))
        photo.save(self.inputs / "photo.jpg")
        exif = Image.Exif()
        exif[274] = 6
        photo.save(self.inputs / "rotated.jpg", exif=exif)
        photo.save(self.inputs / "phone.jpg", "MPO", save_all=True, exif=exif,
                   append_images=[Image.new("L", (128, 96), 255)])
        Image.new("L", (3024, 4032)).save(self.inputs / "portrait.jpg")

        async def submit(key, refs, **extra):
            headers = {"X-Split-Remote-Tool": "1", "X-Modal-Execution-Mode": "split", "Idempotency-Key": key}
            return await self.client.post("/_remote_mcp/magi2", headers=headers,
                                          json={"prompt": "rain", "refs": refs, **extra})

        # The grid alone fills the cap, so even the mandatory prefix does not fit.
        Image.new("L", (4096, 4096)).save(self.inputs / "full.jpg")
        self.assertEqual((await submit("full", ["full.jpg"])).status, 409)
        Image.new("RGB", (32, 32)).save(self.inputs / "motion.webp", save_all=True,
                                       append_images=[Image.new("RGB", (32, 32), "white")])
        response = await submit("motion", ["motion.webp"])
        self.assertEqual(response.status, 409)
        self.assertIn("静止画", (await response.json())["error"])
        for second in ("portrait.jpg", "rotated.jpg", "phone.jpg"):
            response = await submit("photos", ["photo.jpg", second])
            self.assertEqual(response.status, 409)
            reason = (await response.json())["error"]
            for detail in (second, "11,844", "16,384", "縮小", "枚数"):
                self.assertIn(detail, reason)

        # Two images have at least five preceding tokens at the last budget check.
        for name, cols, rows in (("a", 80, 81), ("b", 99, 100), ("c", 80, 85), ("d", 93, 103)):
            Image.new("L", (cols * 32, rows * 32)).save(self.inputs / (name + ".png"))
        self.assertEqual((await submit("over", ["a.png", "b.png"])).status, 409)  # 16,385
        video = {"codec_type": "video", "width": 3840, "height": 2160}
        with patch.object(production, "probe_streams", return_value={"streams": [video], "video_duration_seconds": 2}):
            response = await submit("mixed", ["guide.mp4", "photo.jpg"])
            self.assertEqual(response.status, 409)
            self.assertIn("guide.mp4", (await response.json())["error"])
        self.assertFalse(self.control.journal.data["jobs"])
        await self.control.dispatch_jobs()
        self.tela_rtx.spawn.aio.assert_not_awaited()
        self.tela_l40s.spawn.aio.assert_not_awaited()

        self.assertEqual((await submit("limit", ["c.png", "d.png"])).status, 200)  # 16,384
        self.assertEqual((await submit("one", ["photo.jpg"])).status, 200)
        self.assertEqual((await submit("mpo", ["phone.jpg"])).status, 200)
        # The unresized grid would exceed the cap. Tela scales it to 16,215.
        Image.new("L", (7800, 6400)).save(self.inputs / "large.jpg")
        self.assertEqual((await submit("scaled", ["large.jpg"])).status, 200)
        self.assertEqual((await submit("start", ["rotated.jpg"], first_frame="photo.jpg")).status, 200)

    @patch.object(tela, "TELA_VERSION", (0, 6, 4))
    async def test_magi2_requires_complete_shards_and_preserves_replay(self):
        from PIL import Image
        from comfy_split import magi2

        Image.new("L", (512, 512)).save(self.inputs / "ref.png")
        headers = {"X-Split-Remote-Tool": "1", "X-Modal-Execution-Mode": "split", "Idempotency-Key": "magi2"}
        url = "/_remote_mcp/magi2"
        info = {"streams": [{"codec_type": "audio"}], "duration_seconds": 30, "video_duration_seconds": 30}
        probe = self.enterContext(patch.object(production, "probe_streams", return_value=info))
        raw = {"prompt": "figure_1 runs", "first_frame": "start.png",
               "refs": ["guide.mp4", "ref.png", "voice.wav", "guide2.mp4", "voice2.wav"],
               "checkpoint": "nvfp4", "fps": 12.5, "aspect_ratio": "9:16"}
        self.assertEqual((await self.client.post(url, json=raw)).status, 403)
        with patch.dict(storage.MOUNTS, models=str(self.models), input=str(self.inputs)):
            for _, _, files in magi2.releases("nvfp4"):
                for _, filename in files:
                    target = self.models / filename
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.touch()
            (self.models / magi2.WAN_VAE).touch()
            shard = self.models / magi2.ROOT / "nvfp4/model-00041-of-00041.safetensors"
            shard.unlink()
            self.assertEqual((await self.client.post(url, json=raw, headers=headers)).status, 409)
            shard.touch()
            for invalid in ({"gpu": "L40S"}, {"fps": 24}, {"refs": ["../file.png"]}, {"first_frame": "unknown.jpg"}):
                self.assertEqual((await self.client.post(url, json={**raw, **invalid}, headers=headers)).status, 409)
            self.assertFalse(self.control.journal.data["jobs"])
            response = await self.client.post(url, json=raw, headers=headers)
            self.assertEqual(response.status, 200)
            key = (await response.json())["prompt_id"]
            job = self.control.journal.data["jobs"][key]
            self.assertEqual(tela.allowed_gpus(job), ("RTX-PRO-6000",))
            replay = production.production("get_job_workflow", {"prompt_id": key}, self.control.journal.data["jobs"])
            self.assertEqual(replay["tool"], "generate_magi2")
            spec = job["body"]["tela"]
            self.assertEqual(magi2.normalize_request(replay["arguments"])[0], spec)
            self.assertGreater(spec["seed"], 0)
            probe.reset_mock()
            self.assertEqual((await (await self.client.post(url, json=raw, headers=headers)).json())["prompt_id"], key)
            probe.assert_not_called()
            payload = magi2.render_payload(spec)
            self.assertTrue(payload["text_encoder"].is_file())
            self.assertEqual(payload["first_frame"], self.inputs / "start.png")

    async def test_h3_endpoint_auth_idempotency_after_deletion_and_commit_rollback(self):
        mounts = {**gateway.storage.MOUNTS, "models": str(self.models), "input": str(self.inputs)}
        with patch.dict(gateway.storage.MOUNTS, mounts):
            unauth = await self.client.post("/_remote_mcp/h3", json={"mode": "image", "prompt": "hi"})
            self.assertEqual(unauth.status, 403)

            headers = {
                "X-Split-Remote-Tool": "1",
                "X-Modal-Execution-Mode": "split",
                "Idempotency-Key": "remote-mcp:h3-1",
            }
            payload = {"mode": "fl2va", "preset": "fl2va_turbo8", "prompt": "courtyard", "first_frame": "start.png", "seed": -1}
            first = await self.client.post("/_remote_mcp/h3", headers=headers, json=payload)
            self.assertEqual(first.status, 200)
            receipt1 = await first.json()
            self.assertEqual(receipt1["backend"], "tela")
            self.assertEqual(receipt1["gpu"], "RTX-PRO-6000")

            # Idempotent replay succeeds even if the referenced input file was removed afterward.
            (self.inputs / "start.png").unlink()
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

            # Input Volume commit failure happens before enqueue and leaves the journal untouched.
            input_fail_headers = {**headers, "Idempotency-Key": "remote-mcp:h3-input-fail"}
            next_before = self.control.journal.data["next_number"]
            jobs_before = set(self.control.journal.data["jobs"])
            with patch.object(self.volumes["input"].commit, "aio", side_effect=RuntimeError("input commit failed")):
                input_failed = await self.client.post("/_remote_mcp/h3", headers=input_fail_headers,
                                                      json={"mode": "image", "prompt": "input fail"})
            self.assertEqual(input_failed.status, 500)
            self.assertEqual(set(self.control.journal.data["jobs"]), jobs_before)
            self.assertEqual(self.control.journal.data["next_number"], next_before)

            # Data Volume commit failing after remote upload (e.g. post-commit reload error):
            # - first request and retries while failing return 500 (never an unpersisted 200)
            # - dispatch_jobs will not spawn while commit is failing
            # - once commit recovers, retry returns the exact prompt_id already persisted remotely.
            fail_headers = {**headers, "Idempotency-Key": "remote-mcp:h3-fail"}
            persisted_snapshot = {}

            async def commit_uploads_then_fails_reload():
                persisted_snapshot["data"] = json.loads((self.state / "controller.json").read_text())
                raise RuntimeError("reload failed after remote volume commit")

            with patch.object(self.volumes["data"].commit, "aio", side_effect=commit_uploads_then_fails_reload):
                failed = await self.client.post("/_remote_mcp/h3", headers=fail_headers,
                                                json={"mode": "image", "prompt": "persist retry test"})
                self.assertEqual(failed.status, 500)
                still_failing = await self.client.post("/_remote_mcp/h3", headers=fail_headers,
                                                       json={"mode": "image", "prompt": "persist retry test"})
                self.assertEqual(still_failing.status, 500)
                await self.control.dispatch_jobs()
                # Existing job1 was already spawned once earlier; the uncommitted job must not spawn.
                self.assertEqual(self.tela_rtx.spawn.aio.await_count, 1)

            persisted_ids = [
                jid for jid, row in persisted_snapshot["data"]["jobs"].items()
                if row.get("request_id") == "remote-mcp:h3-fail"
            ]
            self.assertEqual(len(persisted_ids), 1)
            reopened = state.Journal(self.state)
            self.assertIn(persisted_ids[0], reopened.data["jobs"])

            # Retrying after transient failure persists cleanly and returns the exact persisted prompt_id.
            recovered = await self.client.post("/_remote_mcp/h3", headers=fail_headers,
                                               json={"mode": "image", "prompt": "persist retry test"})
            self.assertEqual(recovered.status, 200)
            self.assertEqual((await recovered.json())["prompt_id"], persisted_ids[0])
            self.assertNotIn(persisted_ids[0], self.control._uncommitted_jobs)

            # /_remote_mcp/h3 waits for input_media._lock before reloading input Volume to avoid open-files races.
            reload_called = asyncio.Event()
            original_reload = self.volumes["input"].reload.aio

            async def tracked_reload():
                reload_called.set()
                return await original_reload()

            with patch.object(self.volumes["input"].reload, "aio", side_effect=tracked_reload):
                await input_media._lock.acquire()
                try:
                    req_task = asyncio.create_task(self.client.post(
                        "/_remote_mcp/h3",
                        headers={**headers, "Idempotency-Key": "remote-mcp:h3-lock"},
                        json={"mode": "image", "prompt": "lock serialized"},
                    ))
                    await asyncio.sleep(0.05)
                    self.assertFalse(reload_called.is_set())
                finally:
                    input_media._lock.release()
                lock_resp = await req_task
                self.assertEqual(lock_resp.status, 200)
                self.assertTrue(reload_called.is_set())

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg and ffprobe")
    async def test_dub_and_extend_check_video_duration_before_enqueue(self):
        path = self.inputs / "clip.mp4"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=s=64x64:d=4:r=24",
                        "-f", "lavfi", "-i", "sine=duration=6", "-c:v", "mpeg4", str(path)], check=True)
        headers = {"X-Split-Remote-Tool": "1", "X-Modal-Execution-Mode": "split", "Idempotency-Key": "remote-mcp:dub"}
        body = {"mode": "ref2va", "prompt": "rain", "frames": 107}
        with (patch.dict(gateway.storage.MOUNTS, models=str(self.models), input=str(self.inputs)),
              patch.object(tela, "TELA_VERSION", (0, 5, 21))):
            info = production.production("inspect_media", {"filename": path.name}, {})
            self.assertEqual((info["video_frames_24"], info["video_duration_seconds"]), (96, 4))
            for settings in ({"dub": path.name}, {"frames": 124, "extend": [{"filename": path.name, "frames": 107, "audio": False}]}):
                response = await self.client.post("/_remote_mcp/h3", headers=headers, json={**body, **settings})
                self.assertEqual(response.status, 409)
                self.assertIn("107 frames", (await response.json())["error"])
            self.assertFalse(self.control.journal.data["jobs"])
            payload = {**body, "frames": 90, "dub": path.name, "slg": {"blocks": [4]}}
            response = await self.client.post("/_remote_mcp/h3", headers=headers, json=payload)
            self.assertEqual(response.status, 200)
            args = production.production("get_job_workflow", await response.json(), self.control.journal.data["jobs"])["arguments"]
            replay, _, _ = tela.normalize_request(args)
            self.assertEqual(replay["slg"], payload["slg"])
            self.assertIn(f"dub={path}", tela.build_render_payload(replay, Path("out.mp4"), input_root=self.inputs)["options"])
            path.unlink()
            retry = await self.client.post("/_remote_mcp/h3", headers=headers, json=payload)
            self.assertEqual((await retry.json())["prompt_id"], (await response.json())["prompt_id"])

    async def test_tela_version_gates_new_options_and_preserves_audio_window_in_history(self):
        headers = {"X-Split-Remote-Tool": "1", "X-Modal-Execution-Mode": "split", "Idempotency-Key": "remote-mcp:window"}
        body = {"mode": "ref2va", "prompt": "rain", "refs": ["guide.mp4"], "audio": "forced"}
        window = {"start_ms": 0, "end_ms": 800}
        with patch.dict(gateway.storage.MOUNTS, models=str(self.models), input=str(self.inputs)):
            with patch.object(tela, "TELA_VERSION", (0, 5, 18)):
                for option in ({"sampler": "res_2s"}, {"audio_window": window}):
                    response = await self.client.post("/_remote_mcp/h3", headers=headers, json={**body, **option})
                    self.assertEqual(response.status, 409)
                    self.assertIn("v0.5.19", (await response.json())["error"])

            def check_audio(path, selected):
                self.assertFalse(self.control.lock.locked())
                self.assertFalse(input_media._lock.locked())
                self.assertNotEqual(path.parent, self.inputs)
                self.assertEqual(path.read_bytes(), b"mp4")
                self.assertEqual(selected, window)

            with (patch.object(tela, "TELA_VERSION", (0, 5, 19)),
                  patch.object(tela, "verify_audio_window", side_effect=check_audio) as probe):
                payload = {**body, "sampler": "res_2s", "audio_window": window}
                response = await self.client.post("/_remote_mcp/h3", headers=headers, json=payload)
                self.assertEqual(response.status, 200)
                args = production.production("get_job_workflow", await response.json(), self.control.journal.data["jobs"])["arguments"]
                self.assertEqual(tela.normalize_request(args)[0]["audio_window"], window)
                (self.inputs / "guide.mp4").unlink()
                retry = await self.client.post("/_remote_mcp/h3", headers=headers, json=payload)
                self.assertEqual((await retry.json())["prompt_id"], (await response.json())["prompt_id"])
                probe.assert_called_once()
                changed = await self.client.post("/_remote_mcp/h3", headers=headers, json={**payload, "audio_window": None})
                self.assertEqual(changed.status, 409)

    async def test_audio_check_does_not_enqueue_a_concurrent_retry_twice(self):
        headers = {"X-Split-Remote-Tool": "1", "X-Modal-Execution-Mode": "split", "Idempotency-Key": "remote-mcp:retry"}
        body = {"mode": "ref2va", "prompt": "rain", "refs": ["guide.mp4"], "audio": "forced",
                "audio_window": {"start_ms": 0, "end_ms": 800}}
        barrier = asyncio.Barrier(2)

        async def check(*args):
            await asyncio.wait_for(barrier.wait(), 2)

        with (patch.dict(gateway.storage.MOUNTS, models=str(self.models), input=str(self.inputs)),
              patch.object(tela, "TELA_VERSION", (0, 5, 19)),
              patch.object(tela, "check_uploaded_media", side_effect=check)):
            first, retry = await asyncio.gather(*(self.client.post("/_remote_mcp/h3", headers=headers, json=body)
                                                   for _ in range(2)))
            self.assertEqual((first.status, retry.status), (200, 200))
            self.assertEqual((await first.json())["prompt_id"], (await retry.json())["prompt_id"])
            self.assertEqual(len(self.control.journal.data["jobs"]), 1)

    async def test_gpu_switching_and_get_job_workflow_for_tela_jobs(self):
        mounts = {**gateway.storage.MOUNTS, "models": str(self.models), "input": str(self.inputs)}
        headers = {"X-Split-Remote-Tool": "1", "X-Modal-Execution-Mode": "split"}
        with patch.dict(gateway.storage.MOUNTS, mounts):
            r_nvfp4 = await self.client.post(
                "/_remote_mcp/h3", headers={**headers, "Idempotency-Key": "remote-mcp:nvfp4"},
                json={"mode": "fl2va", "prompt": "nvfp4 clip", "quant": {"dit": "nvfp4"}},
            )
            r_w4a4 = await self.client.post(
                "/_remote_mcp/h3", headers={**headers, "Idempotency-Key": "remote-mcp:w4a4"},
                json={"mode": "fl2va", "prompt": "w4a4 clip", "quant": {"dit": "w4a4"}},
            )
            r_int8 = await self.client.post(
                "/_remote_mcp/h3", headers={**headers, "Idempotency-Key": "remote-mcp:int8"},
                json={"mode": "image", "prompt": "int8 still"},
            )
        nvfp4_id = (await r_nvfp4.json())["prompt_id"]
        w4a4_id = (await r_w4a4.json())["prompt_id"]
        int8_id = (await r_int8.json())["prompt_id"]

        for job_id in (nvfp4_id, w4a4_id, int8_id):
            job = self.control.journal.data["jobs"][job_id]
            job.update(status="running", allocation="alloc-" + job_id[:6], allocation_granted=False,
                       call_id="fc-" + job_id[:6], submitted_at=time.time() - 600)

        # Manual GPU switching obeys allowed_gpus(): NVFP4 cannot move to L40S, W4A4 cannot move to RTX, none can move to L4.
        self.assertEqual((await self.client.post(f"/split/jobs/{nvfp4_id}/gpu", json={"gpu": "L40S"})).status, 409)
        self.assertEqual((await self.client.post(f"/split/jobs/{w4a4_id}/gpu", json={"gpu": "RTX-PRO-6000"})).status, 409)
        self.assertEqual((await self.client.post(f"/split/jobs/{int8_id}/gpu", json={"gpu": "L4"})).status, 409)

        # Compatible int8 job can switch from RTX-PRO-6000 to L40S.
        with patch.object(self.control, "revoke_allocation", new=AsyncMock()):
            ok = await self.client.post(f"/split/jobs/{int8_id}/gpu", json={"gpu": "L40S"})
            self.assertEqual(ok.status, 200)
            self.assertEqual(self.control.journal.data["jobs"][int8_id]["gpu"], "L40S")

        # get_job_workflow returns generate_h3 arguments (preserving gpu) in both production and saved_catalog.
        prod = production.production("get_job_workflow", {"prompt_id": int8_id}, self.control.journal.data["jobs"])
        self.assertEqual(prod["backend"], "tela")
        self.assertEqual(prod["tool"], "generate_h3")
        self.assertIsNone(prod["workflow"])
        self.assertEqual(prod["arguments"]["prompt"], "int8 still")
        self.assertEqual(prod["arguments"]["gpu"], "L40S")

        self.control.journal.save()
        catalog = saved_catalog.SavedCatalog(self.state.parent, self.models)
        saved = catalog.job_workflow({"prompt_id": int8_id})
        self.assertEqual(saved["backend"], "tela")
        self.assertEqual(saved["tool"], "generate_h3")
        self.assertIsNone(saved["workflow"])
        self.assertEqual(saved["arguments"]["prompt"], "int8 still")
        self.assertEqual(saved["arguments"]["gpu"], "L40S")
        _, replayed_gpu, _ = tela.normalize_request(saved["arguments"])
        self.assertEqual(replayed_gpu, "L40S")


if __name__ == "__main__":
    unittest.main()
