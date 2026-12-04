"""Unit tests for scripts/merge_h3_lora.py validation, LoRA parsing, and quantization planning."""

import unittest
from unittest.mock import patch

from scripts import merge_h3_lora


def _sample_base_keys(num_blocks: int = 6, prefix: str = "") -> list[str]:
    keys = [f"{prefix}condition_proj.weight", f"{prefix}token_refiner.blocks.0.mlp.fc1.weight"]
    for i in range(num_blocks):
        for proj in ("attn.qkv_proj", "attn.out_proj", "mlp.fc1", "mlp.fc2"):
            keys.append(f"{prefix}blocks.{i}.{proj}.weight")
        keys.append(f"{prefix}blocks.{i}.adaln_proj.linear.weight")
    return keys


class MergeH3LoraValidationTests(unittest.TestCase):
    def test_validate_args_accepts_clean_paths_and_rejects_traversal_or_same_output(self):
        self.assertEqual(
            merge_h3_lora.validate_args("base.safetensors", "sub/out.safetensors", "turbo.safetensors", "int8_convrot", 1.0),
            ("base.safetensors", "sub/out.safetensors", "turbo.safetensors"),
        )
        self.assertEqual(
            merge_h3_lora.validate_args("base.safetensors", "out.safetensors", "", "hybrid_nvfp4_no_fc2", 0.0),
            ("base.safetensors", "out.safetensors", ""),
        )
        bad_cases = [
            dict(base="", output="out.safetensors"),
            dict(base="/abs.safetensors", output="out.safetensors"),
            dict(base="../escape.safetensors", output="out.safetensors"),
            dict(base="base.bin", output="out.safetensors"),
            dict(base="base.safetensors", output="base.safetensors"),
            dict(base="base.safetensors", output="out.safetensors", lora="..\\bad.safetensors"),
            dict(base="base.safetensors", output="out.safetensors", mode="fp8"),
            dict(base="base.safetensors", output="out.safetensors", lora="a.safetensors", strength=0.0),
            dict(base="base.safetensors", output="out.safetensors", lora="a.safetensors", strength=float("nan")),
        ]
        for kwargs in bad_cases:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                merge_h3_lora.validate_args(**kwargs)

    def test_parse_lora_layers_supports_dot_separated_ab_and_down_up_keys_and_rejects_unsupported(self):
        parsed_ab = merge_h3_lora.parse_lora_layers([
            "diffusion_model.blocks.0.mlp.fc1.lora_A.weight",
            "diffusion_model.blocks.0.mlp.fc1.lora_B.weight",
            "diffusion_model.blocks.0.mlp.fc1.alpha",
        ])
        self.assertEqual(
            parsed_ab,
            {
                "blocks.0.mlp.fc1": (
                    "diffusion_model.blocks.0.mlp.fc1.lora_A.weight",
                    "diffusion_model.blocks.0.mlp.fc1.lora_B.weight",
                    "diffusion_model.blocks.0.mlp.fc1.alpha",
                )
            },
        )
        parsed_du = merge_h3_lora.parse_lora_layers([
            "blocks.1.attn.qkv_proj.lora_down.weight",
            "blocks.1.attn.qkv_proj.lora_up.weight",
        ])
        self.assertEqual(
            parsed_du,
            {
                "blocks.1.attn.qkv_proj": (
                    "blocks.1.attn.qkv_proj.lora_down.weight",
                    "blocks.1.attn.qkv_proj.lora_up.weight",
                    None,
                )
            },
        )
        for bad_keys in (
            [],
            ["diffusion_model.blocks.0.mlp.fc1.lora_A.weight"],
            ["diffusion_model.blocks.0.mlp.fc1.dora_scale"],
            [
                "blocks.0.mlp.fc1.lora_A.weight",
                "blocks.0.mlp.fc1.lora_down.weight",
                "blocks.0.mlp.fc1.lora_B.weight",
            ],
        ):
            with self.subTest(bad_keys=bad_keys), self.assertRaises(ValueError):
                merge_h3_lora.parse_lora_layers(bad_keys)

    def test_plan_layer_quantization_assigns_modes_and_checks_compatibility(self):
        keys = _sample_base_keys(num_blocks=6, prefix="diffusion_model.")
        lora = merge_h3_lora.parse_lora_layers([
            "diffusion_model.blocks.2.mlp.fc1.lora_A.weight",
            "diffusion_model.blocks.2.mlp.fc1.lora_B.weight",
            "diffusion_model.token_refiner.blocks.0.mlp.fc1.lora_A.weight",
            "diffusion_model.token_refiner.blocks.0.mlp.fc1.lora_B.weight",
        ])

        int8_plan = merge_h3_lora.plan_layer_quantization(keys, "int8_convrot", lora)
        self.assertEqual(len(int8_plan), 24)
        self.assertEqual(set(int8_plan.values()), {"int8_convrot"})

        hybrid_plan = merge_h3_lora.plan_layer_quantization(keys, "hybrid_nvfp4_no_fc2", lora)
        # Blocks 2 and 3 (middle of 0..5) get NVFP4 on qkv_proj, out_proj, fc1; fc2 and edge blocks stay INT8.
        nvfp4_keys = {k for k, v in hybrid_plan.items() if v == "nvfp4"}
        self.assertEqual(
            nvfp4_keys,
            {
                f"diffusion_model.blocks.{b}.{proj}.weight"
                for b in (2, 3)
                for proj in ("attn.qkv_proj", "attn.out_proj", "mlp.fc1")
            },
        )
        self.assertEqual(hybrid_plan["diffusion_model.blocks.2.mlp.fc2.weight"], "int8_convrot")
        self.assertEqual(hybrid_plan["diffusion_model.blocks.1.mlp.fc1.weight"], "int8_convrot")
        self.assertEqual(hybrid_plan["diffusion_model.blocks.4.mlp.fc1.weight"], "int8_convrot")

    def test_plan_rejects_already_quantized_base_and_unmatched_lora(self):
        keys = _sample_base_keys(num_blocks=6)
        for suffix in (".comfy_quant", ".scale_weight", ".weight_scale"):
            with self.subTest(suffix=suffix), self.assertRaisesRegex(ValueError, "already quantized"):
                merge_h3_lora.plan_layer_quantization([*keys, f"blocks.0.mlp.fc1{suffix}"], "int8_convrot")

        unmatched_lora = merge_h3_lora.parse_lora_layers([
            "diffusion_model.blocks.99.mlp.fc1.lora_A.weight",
            "diffusion_model.blocks.99.mlp.fc1.lora_B.weight",
        ])
        with self.assertRaisesRegex(ValueError, "do not match"):
            merge_h3_lora.plan_layer_quantization(keys, "int8_convrot", unmatched_lora)

    def test_entrypoint_rejects_invalid_args_before_calling_remote(self):
        with patch.object(merge_h3_lora.merge_and_quantize_remote, "remote") as remote:
            with self.assertRaises(ValueError):
                merge_h3_lora.main(base="base.safetensors", output="base.safetensors")
            remote.assert_not_called()
