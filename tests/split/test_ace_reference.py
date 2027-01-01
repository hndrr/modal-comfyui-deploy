"""CPU checks for the ComfyUI ACE Music reference node and its workflow."""
import importlib.util
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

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
        self.assertEqual(cls.RETURN_TYPES, ("LATENT",))
        widgets = [name for name in schema["required"] if name not in linked]
        widgets.insert(widgets.index("seed") + 1, "control_after_generate")
        values = dict(zip(widgets, node["widgets_values"], strict=True))
        self.assertEqual(values.pop("control_after_generate"), "fixed")
        with self.assertRaisesRegex(ValueError, "Connect"):
            cls().generate(**linked, **values)
        linked["voice_audio"] = object()
        values["voice_lyrics"] = ""
        with self.assertRaisesRegex(ValueError, "voice_lyrics"):
            cls().generate(**linked, **values)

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
