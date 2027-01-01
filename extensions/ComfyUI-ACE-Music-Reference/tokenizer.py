# Adapted from ACE-Music/ACE-Music-V1-Flash v0.4.4 (Apache-2.0, see LICENSE):
# acemusic/backend/pytorch/audio_tokenizer.py, acemusic/lm/audio_prompt.py and
# acemusic/backend/song_encoder.py. Run the projector, prompt and level adjustment
# on ComfyUI's CLIP with temporary bypass adapters for the tokenizer LoRA.
# The shared-layer loop adapts FlashLM.step in Comfy-Org/ComfyUI v0.50.0
# (comfy/text_encoders/ace_music_flash.py, GPL-3.0) to return all audio rows.
"""Turn a short vocal or style recording into ACE Flash music tokens on ComfyUI's CLIP."""
from pathlib import Path

import torch
from torch.nn import functional as F

import comfy.model_management as mm
import comfy.model_prefetch as prefetch
import comfy.ops
from comfy.ldm.modules.attention import optimized_attention_for_device
from comfy.text_encoders.ace_music_flash import INSTRUCTION, MUSIC_START, VOCAB
from comfy.text_encoders.llama import rope_matrix
from comfy.utils import load_torch_file
from comfy.weight_adapter import BypassInjectionManager
from comfy.weight_adapter.lora import LoRAAdapter
import folder_paths

from .ms2 import LatentEncoder


def encode_references(clip, vae, clips):
    root = Path(folder_paths.models_dir) / "ace_music_v1_flash" / "audio-encoder"
    ms2_path = root / "ms2/ms2_latent_encoder.safetensors"
    lora_path = root / "tokenizer/flash-audiotok-lm-lora.safetensors"
    projector_path = root / "tokenizer/flash-audiotok-lm-projector.safetensors"
    missing = [str(path) for path in (ms2_path, lora_path, projector_path) if not path.is_file()]
    if missing:
        raise FileNotFoundError("Place the missing ACE Music reference weights at:\n" + "\n".join(missing))

    state = load_torch_file(str(ms2_path))
    net = LatentEncoder(state["subspace"].shape[1])
    net.load_state_dict(state)
    net.eval().to(vae.device)
    mm.load_models_gpu([vae.patcher], force_full_load=True)
    object.__setattr__(net, "decoder", vae.first_stage_model)
    latents = {}
    for kind, (wave, _) in clips.items():
        mm.throw_exception_if_processing_interrupted()
        # Preserve the original level in the DiT prefix. Only the tokenizer uses -13 dBFS.
        latents[kind] = (net.encode(wave).cpu(), net.encode(wave * (10 ** (-13 / 20) / wave.square().mean().sqrt())))
    del net, state

    # Keep the checkpoint's ConvRot INT8 weights intact. Bypass adapters add the
    # low-rank response after each linear operation during tokenization only.
    adapted = clip.clone()
    manager = BypassInjectionManager()
    weights = load_torch_file(str(lora_path))
    for key, down in weights.items():
        if key.endswith("/A"):
            up = weights[key[:-1] + "B"]
            adapter = LoRAAdapter(set(), (up, down, 64, None, None, None))
            manager.add_adapter("lm.layers." + key[:-2].replace("/", "."), adapter)
    injections = manager.create_injections(adapted.cond_stage_model)
    if manager.get_hook_count() != 150 or len(weights) != 300:
        raise ValueError("Incompatible ACE Music Flash tokenizer LoRA or CLIP")
    adapted.patcher.set_injections("ace_audio_tokenizer", injections)
    device = adapted.patcher.load_device
    state = load_torch_file(str(projector_path))
    projector = {key: value.to(device=device, dtype=torch.float32) for key, value in state.items()}
    result = {}
    try:
        adapted.load_model()
        if not adapted.patcher.is_injected:
            raise RuntimeError("ComfyUI could not activate the ACE audio tokenizer LoRA")
        for kind, (latent, leveled) in latents.items():
            tokens = tokenize(adapted, projector, leveled.to(device), clips[kind][1])
            result[kind] = (latent, tokens)
    finally:
        # The clone shares CLIP's layers. A partial injection leaves is_injected false.
        for injection in injections:
            injection.eject(adapted.patcher)
        clip.load_model()
    return result


def tokenize(clip, projector, latent, words):
    lm = clip.cond_stage_model.lm
    tokenizer = clip.tokenizer.lm
    device, dtype = latent.device, torch.bfloat16

    def rows(text):
        ids = tokenizer.encode(text, add_special_tokens=False).ids
        return lm.embed_tokens(torch.tensor(ids, device=device), out_dtype=dtype)

    caption = "Solo singing voice, a cappella, no instruments" if words else "A song"
    lead = f"<|im_start|>system\n# Instruction\n{INSTRUCTION}<|im_end|>\n<|im_start|>user\n# Caption\n{caption}\n\n"
    if words:
        lead += f"# Lyric\n{words}\n\n"
    head = rows(lead + "# Audio\n")
    tail = rows("<|im_end|>\n<|im_start|>assistant\n\n")
    audio = (latent - projector["mean"]) / projector["std"]
    for i in (0, 2, 4):
        audio = F.linear(audio, projector[f"net.{i}.weight"], projector[f"net.{i}.bias"])
        if i != 4:
            audio = F.gelu(audio)
    audio = audio.to(dtype)
    x = torch.cat([head, audio, tail, audio + projector["slot"].to(dtype)])[None]

    # The tokenizer predicts every frame in one causal pass. Flash's normal
    # autoregressive step returns only the final row. Reuse its blocks and two
    # visits to the shared middle layers, keeping all audio answer rows.
    positions = torch.arange(x.shape[1], device=device)[None]
    initial = lm.initial_state(positions, out_dtype=dtype)
    rotary = rope_matrix(lm.compute_freqs_cis(positions, device))
    mask = x.new_full((x.shape[1], x.shape[1]), float("-inf")).triu_(1)
    attention = optimized_attention_for_device(device, mask=True, small_input=True)
    layers = list(lm.layers)
    visits = layers[:16] + layers[8:]
    queue = prefetch.make_prefetch_queue(visits, device, {"prefetch_dynamic_vbars": True})
    try:
        for i, layer in enumerate(visits):
            if i in (8, 16):
                if i == 8:
                    write = lm.projection(x) * comfy.ops.cast_to_input(lm.scale, x, copy=False)
                    anchor = write.float()
                    norm = anchor.square().sum(-1, keepdim=True) + 1e-6
                value = ((initial if i == 8 else x) * comfy.ops.cast_to_input(lm.decay, x, copy=False)).float()
                x = (value - (value * anchor).sum(-1, keepdim=True) / norm * anchor).to(dtype) + write
            prefetch.prefetch_queue_pop(queue, device, layer, dtype, malloc_scope="block")
            x, _ = layer(x, mask, rotary, attention)
        prefetch.prefetch_queue_pop(queue, device, None, dtype, malloc_scope="block")
    finally:
        prefetch.cleanup_prefetch_queues()
    hidden = lm.norm(x[:, -len(latent):])[0].float()
    vocab = lm.embed_tokens(torch.arange(MUSIC_START, VOCAB, device=device), out_dtype=dtype)
    if not torch.isfinite(hidden).all():
        raise ValueError("Non-finite ACE reference embeddings")
    return (hidden @ vocab.float().T).argmax(dim=-1).cpu()
