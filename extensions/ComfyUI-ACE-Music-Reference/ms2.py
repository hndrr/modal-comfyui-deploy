# Adapted from ACE-Music/ACE-Music-V1-Flash v0.4.4, acemusic/backend/pytorch/latent_encoder.py.
# Apache-2.0 (see LICENSE). Changes: reuse ComfyUI's folded decoder and torch.istft;
# remove the standalone decoder loader and imports.
"""MS2 latent encoder: 48 kHz stereo audio to Flash audio latents, [frames, 128] at 25 Hz.

Two parts run in one forward pass. The trunk reads mid, side and their cross-spectrum. The bass
patch then renders the trunk's latent through the low corner of the frozen Flash audio decoder,
compares it with the input below 188 Hz, and corrects 16 latent directions from the mismatch, so
encoding needs the decoder's weights too.

Weights: ``ms2_latent_encoder.safetensors`` (ACE Music v1 Flash Community License). The network
is a port of the release's ``model.py`` and ``decoder.py`` (Apache-2.0) with the same parameter names.
"""

import torch
from torch import nn
from torch.nn import functional as F


FRAME = 1920
HOP = 480
WIDE = 2 * 4 * 1024  # mid and side, 4 hops per frame, 1024 magnitude bins
FINE = 16 * 7 * 2 * 2  # 16 hops, 7 bins, value and phase advance, real and imaginary
# Frequency bins kept at the input of each decoder block for the low-band render. The release
# measured 0.34 % relative error against the full decoder below 375 Hz.
NARROW = (8, 12, 12, 12, 12, 16, 24)


class Down(nn.Module):
    def __init__(self, inputs, outputs, time, frequency):
        super().__init__()
        self.down = nn.Conv2d(inputs, outputs, (time + 2, frequency + 2), stride=(time, frequency), padding=1)
        self.local = nn.Sequential(
            nn.GroupNorm(8, outputs),
            nn.SiLU(),
            nn.Conv2d(outputs, outputs, 3, padding=1),
            nn.GroupNorm(8, outputs),
            nn.SiLU(),
            nn.Conv2d(outputs, outputs, 1),
        )

    def forward(self, x):
        x = self.down(x)
        return x + self.local(x)


class TimeBlock(nn.Module):
    def __init__(self, width, dilation):
        super().__init__()
        self.pre = nn.LayerNorm(width)
        self.expand = nn.Linear(width, 4 * width)
        self.conv = nn.Conv1d(2 * width, 2 * width, 5, groups=2 * width, padding=2 * dilation, dilation=dilation)
        self.out = nn.Linear(2 * width, width)

    def forward(self, x):
        a, b = self.expand(self.pre(x)).chunk(2, -1)
        return x + self.out(F.silu(self.conv(a.transpose(1, 2)).transpose(1, 2)) * b)


def _advance(unit):
    """Phase advance between adjacent hops as unit phasors, continuous through wraps."""
    return unit * F.pad(unit[:, :-1], (0, 0, 1, 0)).conj()


def _act(snake, x, bins):
    """A decoder block's folded Snake activation on its lowest ``bins`` frequency bins."""
    y = torch.sin(x * snake.alpha[:bins].view(snake.shape))
    return y * y * snake.inverse_beta[:bins].view(snake.shape) + x


def _low_block(block, x, bins):
    """``DecoderBlock.forward`` on the lowest ``bins`` input frequency bins only."""
    shortcut = block.projection(x)
    if block.stride != (1, 1):
        shortcut = F.interpolate(shortcut, scale_factor=block.stride, mode="nearest")
    x = block.conv1(_act(block.act, x, bins))
    x = block.transposed_conv(_act(block.act, x, bins))
    if x.shape[2:] != shortcut.shape[2:]:
        time = (x.shape[2] - shortcut.shape[2]) // 2
        frequency = (x.shape[3] - shortcut.shape[3]) // 2
        x = x[:, :, time : time + shortcut.shape[2], frequency : frequency + shortcut.shape[3]]
    return x + shortcut


def low_mid(decoder, z):
    """Latent [B, T, 128] to the decoder's mid channel below about 375 Hz, [B, T * 1920]."""
    batch, frames, _ = z.shape
    with torch.autocast("cuda", dtype=torch.bfloat16, enabled=z.is_cuda):
        h = decoder.bottleneck_block(z.transpose(1, 2))
        h = decoder.pre_split_block(h.reshape(batch, 1024, 8, frames).permute(0, 1, 3, 2))
        h = torch.cat(h.chunk(2, dim=1), 0)
        for block, bins in zip(decoder.decoder_stream, NARROW, strict=True):
            h = _low_block(block, h[..., :bins].contiguous(), bins)
        h = decoder.output_conv(h)[..., :32].float()
    left, right = torch.complex(h[:, 0], h[:, 1]).chunk(2)
    spectrum = ((left + right) * 0.5).transpose(1, 2)
    spectrum = F.pad(spectrum, (0, 1, 0, 2049 - spectrum.shape[1]))
    return torch.istft(spectrum, 4096, HOP, window=torch.hann_window(4096, device=z.device),
                       length=frames * FRAME + HOP // 2)[:, :frames * FRAME]


class LatentEncoder(nn.Module):
    def __init__(self, subspace=16):
        super().__init__()
        self.register_buffer("window", torch.hann_window(4096), persistent=False)
        self.register_buffer("window_long", torch.hann_window(16384), persistent=False)
        self.register_buffer("window_fine", torch.hann_window(2048), persistent=False)
        self.joint = nn.Sequential(Down(48, 96, 1, 4), Down(96, 192, 1, 4))
        self.fuse = nn.Sequential(Down(192, 192, 2, 2), Down(192, 256, 2, 2))
        self.proj = nn.Sequential(nn.LayerNorm(2048), nn.Linear(2048, 640))
        self.low = nn.Linear(4 * 64 * 2, 640)
        self.wide = nn.Sequential(nn.LayerNorm(WIDE), nn.Linear(WIDE, 640))
        self.seq = nn.Sequential(*(TimeBlock(640, d) for d in (1, 2, 4, 1, 2, 4)))
        self.seq2 = nn.Sequential(*(TimeBlock(640, d) for d in (1, 2, 4, 1, 2, 4)))
        self.head = nn.Sequential(nn.LayerNorm(640), nn.Linear(640, 128))
        self.register_buffer("mean", torch.zeros(128))
        self.register_buffer("std", torch.ones(128))
        self.register_buffer("subspace", torch.zeros(128, subspace))
        self.bass_patch = nn.Sequential(
            nn.Conv1d(4 * 128 + FINE, 256, 3, padding=1),
            nn.SiLU(),
            nn.Conv1d(256, 256, 3, padding=1),
            nn.SiLU(),
            nn.Conv1d(256, 128, 1),
        )
        # The frozen decoder is not a submodule: it has no place in this model's weights.
        object.__setattr__(self, "decoder", None)

    def _stft(self, x, size, hop, window):
        return torch.stft(x, size, hop, window=window, return_complex=True, pad_mode="constant")

    def trunk(self, x):
        """Audio [B, 2, T * 1920] to latent [B, T, 128]."""
        b, _, samples = x.shape
        t = samples // FRAME
        ms = torch.stack((x.mean(1), (x[:, 0] - x[:, 1]) * 0.5), 1)
        spec = self._stft(ms.flatten(0, 1), 4096, HOP, self.window)[:, :2048, : 4 * t].transpose(1, 2)
        mag = spec.abs()
        comp = spec / (mag + 1e-4).pow(0.7)
        low = torch.view_as_real(comp[::2, :, :64]).reshape(b, t, -1)
        unit = spec / (mag + 1e-4)
        step = _advance(unit)
        planes = torch.stack((comp.real, comp.imag, step.real, step.imag), -1)
        cross = unit[1::2] * unit[0::2].conj()
        mm, sm = mag[0::2], mag[1::2]
        ratio = ((sm + 1e-4) / (mm + 1e-4)).log() / 4
        share = sm / (mm + sm + 1e-4)
        stereo = torch.stack((cross.real, cross.imag, ratio, share), -1)
        h = torch.cat((planes[0::2], planes[1::2], stereo), -1)
        h = h.reshape(b, 4 * t, 512, 48).permute(0, 3, 1, 2)
        wide = (mag + 1e-4).pow(0.3).reshape(2 * b, 4 * t, 1024, 2).mean(-1)
        wide = wide.reshape(b, 2, t, 4, 1024).permute(0, 2, 1, 3, 4).reshape(b, t, WIDE)
        with torch.autocast("cuda", dtype=torch.bfloat16, enabled=x.is_cuda):
            h = self.fuse(self.joint(h))
            h = self.proj(h.permute(0, 2, 1, 3).reshape(b, t, -1)) + self.low(low) + self.wide(wide)
            z = self.head(self.seq2(self.seq(h)))
        return self.mean + self.std * z.float()

    def patch_features(self, x, z):
        """Inputs of the bass patch, [B, 960, T]."""
        b, t = len(x), z.shape[1]
        mid = x.mean(1)
        real = torch.view_as_real
        s = self._stft(mid, 4096, HOP, self.window)[:, :16, :-1].transpose(1, 2)  # below 188 Hz
        features = [(z - self.mean) / self.std, real(s / (s.abs() + 1e-4) ** 0.7).reshape(b, t, 128)]
        # One long window per latent frame separates notes around 50 Hz.
        a = self._stft(mid, 16384, FRAME, self.window_long)[:, :32, :-1].transpose(1, 2)
        a = torch.cat((a / (a.abs() + 1e-4) ** 0.7, 3 * _advance(a / (a.abs() + 2))), -1)
        features.append(real(a).reshape(b, t, 128))
        # A short hop below about 150 Hz, so neighbouring bass notes cannot mirror each other.
        f = self._stft(mid, 2048, 120, self.window_fine)[:, :7, : 16 * t].transpose(1, 2)
        f = torch.cat((f / (f.abs() + 1e-4) ** 0.7, _advance(f / (f.abs() + 1e-3))), -1)
        features.append(real(f).reshape(b, t, FINE))
        # The decoder's low mid for the trunk's latent, against the input's.
        p = self._stft(low_mid(self.decoder, z), 4096, HOP, self.window)[:, :16, :-1].transpose(1, 2)
        features.append(2 * real((s - p) / (1 + s.abs() + p.abs()) ** 0.65).reshape(b, t, 128))
        return torch.cat(features, -1).transpose(1, 2).contiguous()

    def forward(self, x):
        z = self.trunk(x)
        correction = self.bass_patch(self.patch_features(x, z)).transpose(1, 2)
        return z + ((correction * self.std) @ self.subspace) @ self.subspace.T

    @torch.inference_mode()
    def encode(self, audio, window=96, context=16):
        """Audio [2, samples] at 48 kHz to latent [ceil(samples / 1920), 128].

        Windows of ``window`` frames with ``context`` frames on each side (the network was trained
        on 112-frame crops), so memory does not grow with the song.
        """
        if audio.shape[-1] % FRAME:
            audio = F.pad(audio, (0, FRAME - audio.shape[-1] % FRAME))
        total = audio.shape[-1] // FRAME
        device = self.mean.device
        out = []
        for start in range(0, total, window):
            left, right = max(0, start - context), min(total, start + window + context)
            part = audio[None, :, left * FRAME : right * FRAME].to(device)
            z = self(part)[0]
            out.append(z[start - left : start - left + min(window, total - start)])
        return torch.cat(out)
