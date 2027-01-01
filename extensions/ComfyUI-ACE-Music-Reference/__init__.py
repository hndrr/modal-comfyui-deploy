"""ACE Music v1 Flash voice and style references with native ComfyUI weights."""
import copy
import logging
import re

from .passage import FRAME_RATE, select


class AceMusicReference:
    CATEGORY = "model/conditioning/ace"
    FUNCTION = "generate"
    RETURN_TYPES = ("LATENT",)
    RETURN_NAMES = ("song",)
    DESCRIPTION = "Use a vocal stem, a full mix for style, or both. Connect the result to VAE Decode Audio."

    @classmethod
    def INPUT_TYPES(cls):
        start = ("FLOAT", {"default": -1.0, "min": -1.0, "step": 0.01,
                           "tooltip": "Start in seconds. -1 selects a passage automatically."})
        end = ("FLOAT", {"default": -1.0, "min": -1.0, "step": 0.01,
                         "tooltip": "End in seconds. -1 uses an automatic end. Specify both for a 3–20 s clip."})
        return {
            "required": {
                "model": ("MODEL",), "clip": ("CLIP",), "vae": ("VAE",),
                "caption": ("STRING", {"multiline": True}),
                "lyrics": ("STRING", {"multiline": True, "tooltip": "Lyrics of the new song."}),
                "duration": ("INT", {"default": 30, "min": 1, "max": 600}),
                "seed": ("INT", {"default": 0, "min": 0, "max": 0xffffffffffffffff}),
                "voice_lyrics": ("STRING", {"multiline": True, "default": "",
                                             "tooltip": "Words sung in the selected vocal passage only."}),
                "voice_start": start, "voice_end": end, "style_start": start, "style_end": end,
                "style_mode": (["slot", "turn", "both"],),
            },
            "optional": {
                "voice_audio": ("AUDIO", {"tooltip": "Isolated singing voice."}),
                "style_audio": ("AUDIO", {"tooltip": "Full mix or instrumental."}),
            },
        }

    def generate(self, model, clip, vae, caption, lyrics, duration, seed, voice_lyrics, voice_start,
                 voice_end, style_start, style_end, style_mode, voice_audio=None, style_audio=None):
        if voice_audio is None and style_audio is None:
            raise ValueError("Connect voice_audio, style_audio, or both")
        if not caption.strip():
            raise ValueError("Describe the new song in caption")
        voice_lyrics = voice_lyrics.strip()
        chat_lyrics = lyrics
        if voice_audio is not None:
            if not all(re.sub(r"\[[^\]]*\]", "", s).strip() for s in (lyrics, voice_lyrics)):
                raise ValueError("Provide voice_lyrics for the selected clip and lyrics for the new song")
            heading = "" if voice_lyrics.startswith("[") else "[Verse]\n"
            chat_lyrics = f"{heading}{voice_lyrics}\n\n{lyrics}"
        if len(f"# Caption\n{caption}\n\n# Lyric\n{chat_lyrics}\n") > 4096:
            raise ValueError("Shorten the caption or lyrics to fit the 4096-character prompt")

        import torch
        import comfy.sample
        import comfy.samplers
        from comfy.text_encoders.ace_music_flash import AceMusicFlashTextEncoder, MUSIC_START
        from .tokenizer import encode_references

        if not isinstance(clip.cond_stage_model, AceMusicFlashTextEncoder):
            raise ValueError("Use the CLIP from the ACE Music v1 Flash checkpoint")
        clips = {}
        if voice_audio is not None:
            clips["voice"] = (select(voice_audio, "voice", voice_start, voice_end), voice_lyrics)
        if style_audio is not None:
            clips["style"] = (select(style_audio, "style", style_start, style_end), "")
        refs = encode_references(clip, vae, clips)
        for kind, (_, codes) in refs.items():
            logging.info("ACE Music %s reference: %d frames, %d distinct codes", kind, len(codes), codes.unique().numel())

        tokens = clip.tokenize(caption, lyrics=chat_lyrics, duration=duration, seed=seed, use_abc="voice" in refs)
        tokens["lyrics"] = lyrics  # The DiT sings only the new words.
        if "style" in refs:
            style = refs["style"][1]
            music = "".join(f"<|{code:05d}|>" for code in style.tolist())
            marker = "\n\n# Reference\nnone\nuse_abc: "
            head, found, tail = tokens["chat"].rpartition(marker)
            if not found:
                raise ValueError("Unexpected ACE Music prompt format")
            if style_mode in ("slot", "both"):
                tokens["chat"] = head + marker.replace("none", music) + tail
            if style_mode in ("turn", "both"):
                prior = clip.tokenize("A song", lyrics="", use_abc=False)["chat"]
                plan = f"<think>\ncaption: A song\nduration: {round(len(style) / FRAME_RATE)}\n</think>"
                tokens["chat"] = (prior + plan + "\n\n" + music + "<|im_end|>\n<|im_start|>user\n" +
                                  tokens["chat"].split("<|im_start|>user\n", 1)[1])

        # Use a private method view, never replace methods on the shared CLIP.
        encoder = copy.copy(clip.cond_stage_model)
        encoder.execution_device = clip.patcher.load_device
        if "voice" in refs:
            voice = refs["voice"][1]
            run_stage = encoder._run_stage

            def with_voice(request, prefix, stage, limit, stage_seed, sampling=None):
                if stage != "music":
                    return run_stage(request, prefix, stage, limit, stage_seed, sampling)
                tokenizer = request["tokenizer"].lm
                ids = tokenizer.encode(prefix, add_special_tokens=False).ids + (voice + MUSIC_START).tolist()
                return encoder.lm.generate_stage(ids, limit, stage, stage_seed % (2 ** 64),
                                                 encoder.execution_device, torch.bfloat16, tokenizer)

            encoder._run_stage = with_voice
            plan, metadata = encoder._plan(dict(tokens, duration=duration + len(voice) / FRAME_RATE))
            # Keep the full plan for the LM, while conditioning the DiT on the new duration.
            encoder._plan = lambda _: (plan, metadata)

        cond, _, extra = encoder.encode_token_weights(tokens)
        prefix, codes = refs.get("voice") or refs["style"]
        n = len(prefix)
        extra["audio_codes"] = torch.cat((codes[None], extra["audio_codes"]), dim=1)
        frames = extra["audio_codes"].shape[1]
        latent = torch.zeros(1, 128, frames)
        latent[0, :, :n] = prefix.T
        mask = torch.ones(1, 1, frames)
        mask[..., :n] = 0
        # Flow inpainting keeps the prefix at (1 - sigma) * reference + sigma * noise.
        sigmas = comfy.samplers.calculate_sigmas(model.get_model_object("model_sampling"), "simple", 15)
        samples = comfy.sample.sample_custom(model, comfy.sample.prepare_noise(latent, seed), 1.0,
                                             comfy.samplers.sampler_object("ab3"), sigmas, [[cond, extra]], [],
                                             latent, noise_mask=mask, seed=seed)
        return ({"samples": samples[..., n:].contiguous(), "type": "audio", "downscale_ratio_temporal": 1920},)


NODE_CLASS_MAPPINGS = {"AceMusicReference": AceMusicReference}
NODE_DISPLAY_NAME_MAPPINGS = {"AceMusicReference": "ACE Music Flash · Voice & Style Reference"}
