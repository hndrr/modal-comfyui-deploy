"""CPU checks for the ComfyUI ACE Music reference node and its workflow."""
import importlib.util
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

import numpy as np


PACK = Path(__file__).resolve().parents[2] / "extensions/ComfyUI-ACE-Music-Reference"


class ReferenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("ace_ref_test", PACK / "__init__.py")
        cls.pack = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {spec.name: cls.pack}):
            spec.loader.exec_module(cls.pack)

    def test_workflow_and_missing_inputs(self):
        workflow = json.loads((PACK / "voice-style.json").read_text())
        node, = (n for n in workflow["nodes"] if n["type"] == "AceMusicReference")
        cls = self.pack.NODE_CLASS_MAPPINGS[node["type"]]
        schema = cls.INPUT_TYPES()
        linked = {entry["name"]: None for entry in node["inputs"]}
        self.assertEqual(list(linked), ["model", "clip", "vae", "voice_audio", "style_audio"])
        self.assertEqual(cls.RETURN_TYPES, ("LATENT", "STRING"))
        self.assertEqual(cls.RETURN_NAMES, ("song", "reference_ranges"))
        self.assertEqual([out["type"] for out in node["outputs"]], list(cls.RETURN_TYPES))
        preview, = (n for n in workflow["nodes"] if n["type"] == "PreviewAny")
        link, = node["outputs"][1]["links"]
        self.assertEqual(preview["inputs"][0]["link"], link)
        self.assertIn([link, node["id"], 1, preview["id"], 0, "STRING"], workflow["links"])
        widgets = [name for name in schema["required"] if name not in linked]
        widgets.insert(widgets.index("seed") + 1, "control_after_generate")
        values = dict(zip(widgets, node["widgets_values"], strict=True))
        self.assertEqual(values.pop("control_after_generate"), "fixed")
        with self.assertRaisesRegex(ValueError, "Connect"):
            cls().generate(**linked, **values)
        linked["voice_audio"] = object()
        values["voice_lyrics"] = ""
        with (patch.object(self.pack, "select", return_value=(None, 1.16, 9.24)),
              self.assertLogs(level="INFO") as log,
              self.assertRaisesRegex(ValueError, "voice_lyrics") as error):
            cls().generate(**linked, **values)
        self.assertIn("voice: 1.16–9.24 s", str(error.exception))
        self.assertIn("voice: 1.16–9.24 s", log.output[0])

    def test_plan_limit_and_range_output(self):
        plan = Mock(return_value=("plan", {}))
        clip = Mock()
        clip.cond_stage_model = SimpleNamespace(
            _plan=plan, _run_stage=Mock(),
            encode_token_weights=Mock(return_value=(None, None, {"audio_codes": MagicMock()})),
        )
        clip.tokenize.return_value = {"chat": "prompt\n\n# Reference\nnone\nuse_abc: true"}
        codes = MagicMock()
        codes.__len__.return_value = 526  # 20 seconds plus the silence separating the new song.
        refs = {"voice": (MagicMock(), codes), "style": (MagicMock(), codes)}
        modules = {name: MagicMock() for name in ("torch", "comfy", "comfy.sample", "comfy.samplers")}
        modules["comfy.text_encoders.ace_music_flash"] = SimpleNamespace(
            AceMusicFlashTextEncoder=SimpleNamespace, MUSIC_START=0)
        modules["ace_ref_test.tokenizer"] = SimpleNamespace(encode_references=Mock(return_value=refs))
        with (patch.dict(sys.modules, modules),
              patch.object(self.pack, "select", side_effect=[(None, 4, 24), (None, 1.16, 21.16)])):
            song, ranges = self.pack.AceMusicReference().generate(
                Mock(), clip, None, "test", "new words", 600, 1, "old words",
                -1, -1, 1.16, -1, "slot", voice_audio=object(), style_audio=object())
        self.assertEqual(plan.call_args.args[0]["duration"], 600)
        self.assertEqual(song["type"], "audio")
        self.assertEqual(ranges, "voice: 4.00–24.00 s\nstyle: 1.16–21.16 s")

    def test_auto_passage_and_fixed_start(self):
        passage = self.pack.passage
        rate = passage.SAMPLE_RATE
        audio = np.zeros((24 * rate, 2), dtype=np.float32)
        with self.assertRaisesRegex(ValueError, "silent"):
            passage.window(audio, "style")
        audio[4 * rate:] = 0.25
        self.assertEqual(passage.window(audio, "style"), (4 * rate, 24 * rate))
        self.assertEqual(passage.window(audio, "voice", 8), (8 * rate, 24 * rate))
        with self.assertRaisesRegex(ValueError, "at least 3 seconds"):
            passage.window(audio, "style", 22)

    def test_early_voice_survives_trailing_silence(self):
        passage = self.pack.passage
        rate = passage.SAMPLE_RATE
        audio = np.zeros((24 * rate, 2), dtype=np.float32)
        for seconds in (2, 2.9):
            audio[:round(seconds * rate)] = 0.25
            with self.subTest(seconds=seconds):
                self.assertEqual(passage.window(audio, "voice"), (0, round(3.04 * rate)))

    def test_selected_times_and_duration_boundaries(self):
        # NumPy-backed stereo AUDIO at the native rate. No resampling or model weights.
        class Wave(np.ndarray):
            def detach(self):
                return self

            def float(self):
                return self

            def cpu(self):
                return self

            def expand(self, channels, length):
                return self

            def numpy(self):
                return np.asarray(self)

        torch = SimpleNamespace(from_numpy=np.asarray)
        self.enterContext(patch.dict(sys.modules, {"torch": torch, "torchaudio": Mock()}))
        passage = self.pack.passage
        rate = passage.SAMPLE_RATE
        wave = np.full((1, 2, 34 * rate), 0.25, dtype=np.float32).view(Wave)
        audio = {"waveform": wave, "sample_rate": rate}
        for start, end, expected_end in ((1.1, 4.1, 4.06), (12.02, 32.02, 32.02), (1.16, -1, 21.16)):
            with self.subTest(start=start, end=end):
                selected, first, last = passage.select(audio, "style", start, end)
                self.assertEqual(first, start)
                self.assertAlmostEqual(last, expected_end)
                self.assertEqual(selected.shape[1], round((last - first) * rate) +
                                 passage.SILENCE_FRAMES * passage.SAMPLES_PER_FRAME)
        for start in (-0.005, -0.5):
            for end in (-1, 4):
                with self.assertRaisesRegex(ValueError, "style_start"):
                    passage.select(audio, "style", start, end)
        for end in (2.99, 20.01):
            with self.assertRaisesRegex(ValueError, "3–20"):
                passage.select(audio, "style", 0, end)


class TokenizerTests(unittest.TestCase):
    def setUp(self):
        models = Path(self.enterContext(TemporaryDirectory()))
        root = models / "ace_music_v1_flash/audio-encoder"
        self.paths = [root / name for name in ("ms2/ms2_latent_encoder.safetensors",
                                               "tokenizer/flash-audiotok-lm-lora.safetensors",
                                               "tokenizer/flash-audiotok-lm-projector.safetensors")]
        modules = {name: MagicMock() for name in (
            "torch", "torch.nn", "comfy", "comfy.model_management", "comfy.model_prefetch", "comfy.ops",
            "comfy.ldm.modules.attention", "comfy.text_encoders.ace_music_flash", "comfy.text_encoders.llama",
            "comfy.utils", "comfy.weight_adapter", "comfy.weight_adapter.lora", "ace_ref_test.ms2",
        )}
        modules["folder_paths"] = SimpleNamespace(models_dir=models)
        spec = importlib.util.spec_from_file_location("ace_ref_test.tokenizer", PACK / "tokenizer.py")
        self.tokenizer = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, modules):
            spec.loader.exec_module(self.tokenizer)

    def test_missing_weights_are_reported_together_before_loading(self):
        for path in self.paths:
            with self.assertRaises(FileNotFoundError) as error:
                self.tokenizer.encode_references(None, None, {})
            self.assertEqual(str(error.exception).splitlines()[1:], [str(p) for p in self.paths if not p.exists()])
            self.tokenizer.load_torch_file.assert_not_called()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()

    def test_shared_clip_restored_before_reload_even_if_injection_is_partial(self):
        for path in self.paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        tokenizer = self.tokenizer
        manager = tokenizer.BypassInjectionManager.return_value
        manager.get_hook_count.return_value = 150
        weights = {f"{i}/{key}": object() for i in range(150) for key in ("A", "B")}
        for failure in ("inject", "tokenize", None):
            with self.subTest(failure=failure):
                tokenizer.load_torch_file.side_effect = [{"subspace": np.zeros((1, 1))}, weights, {}]
                clip = Mock()
                adapted = clip.clone.return_value
                adapted.cond_stage_model = clip.cond_stage_model
                adapted.patcher.is_injected = False
                layers = clip.cond_stage_model.layers = [SimpleNamespace(forward=object()) for _ in range(150)]
                original = [layer.forward for layer in layers]

                def inject():
                    for index, layer in enumerate(adapted.cond_stage_model.layers):
                        if index == 80 and failure == "inject":
                            raise MemoryError("partial injection")
                        layer.forward = object()
                    adapted.patcher.is_injected = True

                def eject(patcher):
                    self.assertIs(patcher, adapted.patcher)
                    for layer, forward in zip(layers, original):
                        layer.forward = forward

                adapted.load_model.side_effect = inject
                manager.create_injections.return_value = [SimpleNamespace(eject=eject)]
                clip.load_model.side_effect = lambda: self.assertEqual([layer.forward for layer in layers], original)
                tokenizer.tokenize = Mock(side_effect=RuntimeError("tokenization") if failure == "tokenize" else None)
                args = clip, Mock(), {"voice": (MagicMock(), "words")}
                if failure:
                    with self.assertRaises(MemoryError if failure == "inject" else RuntimeError):
                        tokenizer.encode_references(*args)
                else:
                    self.assertIn("voice", tokenizer.encode_references(*args))
                self.assertEqual(tokenizer.tokenize.call_count, 0 if failure == "inject" else 1)
                clip.load_model.assert_called_once_with()
                self.assertEqual([layer.forward for layer in layers], original)
