"""Stage one pinned audio.cpp package on the model Volume, without a GPU."""
import hashlib
import io
import json
import math
import os
from pathlib import Path
import shutil
import struct
import tempfile
from urllib.request import Request, urlopen

import modal

from comfy_split import model_provenance as provenance, music, stems, voice
from comfy_split.artifact_scan import require_clean, scanner_image
from comfy_split.dedicated import require_existing_file
from comfy_split.storage import VOLUME_NAMES

app = modal.App("split-prepare-music")
volume = modal.Volume.from_name(VOLUME_NAMES["models"])
image = (scanner_image(modal.Image.debian_slim(python_version="3.12"))
         .pip_install("huggingface_hub==0.35.1", "numpy==2.3.3").add_local_python_source("comfy_split"))

STEM_REVISION = "6cfb9fb92f11caa4c99665eff95f9ed44daad818"
STEM_SHA256 = {
    "bs_roformer": "c3d3fc0ebf20a21f6dec38df66f919c892efed680dd006de367ec462611200bc",
    "htdemucs": "b0f532ac6e5f373aeb11fa0df73253251e133832d9c8b9942dc58f50bc5b4388",
    "htdemucs_6stems": "71f3d65681a25c28fbf6278fee579f810312eae47d3b26eb04bcd77c77934c0d",
}


def compact_planner_config(path, config):
    # GGUF Radar reads 4 MiB. audio.cpp already loads these entries from tokenizer.json.
    tokens = json.loads(path.with_name("tokenizer.json").read_bytes())["added_tokens"]
    decoder = config.pop("added_tokens_decoder")
    if len(tokens) != len(decoder) or decoder != {str(t.pop("id")): t for t in tokens}:
        raise ValueError("Conflicting ACE-Step planner token definitions")
    path.write_text(json.dumps(config, ensure_ascii=False))


def unpack(header, folder, files):
    """Only called after checking the pinned digest. Never extract arbitrary archive paths."""
    start = header.index(b"audiocpp.embedded_files.names") - 8
    stream = io.BytesIO(header)
    stream.seek(start)

    def number():
        return struct.unpack("<Q", stream.read(8))[0]

    def string():
        return stream.read(number()).decode()

    def array(key, element):
        if string() != "audiocpp." + key or struct.unpack("<II", stream.read(8)) != (9, element):
            raise ValueError("Unexpected audio.cpp metadata")
        return number()

    names = [string() for _ in range(array("embedded_files.names", 8))]
    offsets = [number() for _ in range(array("embedded_files.offsets", 10))]
    size = array("embedded_files.data", 0)
    data = stream.read(size)
    if (len(names) != len(set(names)) or len(offsets) != len(names) + 1 or offsets[0] != 0
            or offsets[-1] != size or len(data) != size or not set(files).issubset(names)):
        raise ValueError("Incomplete audio.cpp sidecars")
    for name, left, right in zip(names, offsets, offsets[1:]):
        if left > right:
            raise ValueError("Invalid embedded file offsets")
        if name not in files:
            continue
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data[left:right])
        if path.suffix == ".json":
            config = json.loads(path.read_bytes())
            if name == "acestep-5Hz-lm-1.7B/tokenizer_config.json":
                compact_planner_config(path, config)
        if path.name in ("tokenizer_config.json", "chat_template.jinja"):
            require_clean(path)
    if folder.name == "stable_audio":
        key = b"audiocpp.model_spec.json"
        stream.seek(header.index(key) + len(key) + 4)
        spec = json.loads(string())
        if spec["family"] != "stable_audio":
            raise ValueError("Unexpected model")
        (folder / "model_spec.json").write_text(json.dumps(spec))
        return None

    # Both ACE packages have three tensor maps after the sidecars, then the GGUF tensor directory.
    # Drop only the three sidecar entries. Offsets are relative to the aligned tensor data.
    magic, version, tensors, fields = struct.unpack("<4sIQQ", header[:24])
    expected = 1815 if folder.name == "ace_step" else 1400
    if (magic, version, tensors, fields) != (b"GGUF", 3, expected, 16):
        raise ValueError("Unexpected ACE package layout")
    rest = stream.tell()
    logical = [string() for _ in range(array("tensor_names", 8))]
    count = array("tensor_ranks", 5)
    ranks = struct.unpack(f"<{count}i", stream.read(count * 4))
    count = array("tensor_shapes", 11)
    shapes = iter(struct.unpack(f"<{count}q", stream.read(count * 8)))
    layout = []
    for name, rank in zip(logical, ranks, strict=True):
        string()  # GGUF may shorten long names. Use the full logical names above.
        dims, = struct.unpack("<I", stream.read(4))
        stream.read(8 * dims)
        kind, offset = struct.unpack("<IQ", stream.read(12))
        layout.append((name, [next(shapes) for _ in range(rank)], kind, offset))
    end = stream.tell()
    if end >= len(header) or any(header[end:end + (-end % 32)]):
        raise ValueError("Invalid tensor alignment")
    head = header[:16] + struct.pack("<Q", fields - 3) + header[24:start] + header[rest:end]
    return head + bytes(-len(head) % 32), end + (-end % 32), layout


def vae_key(name):
    """Map ACE-Step's named residual/stride blocks to ComfyUI's sequential layers."""
    direction, *parts, param = name.split(".")
    if parts[0] != "block":
        layer = {"conv1": 0, "snake1": 6, "conv2": 7}[parts[0]]
        return f"{direction}.layers.{layer}.{param}"
    block = int(parts[1]) + 1
    if parts[2].startswith("res_unit"):
        unit = int(parts[2][-1]) - 1 + (2 if direction == "decoder" else 0)
        sub = {"snake1": 0, "conv1": 1, "snake2": 2, "conv2": 3}[parts[3]]
        layer = f"{unit}.layers.{sub}"
    elif direction == "decoder":
        layer = {"snake1": 0, "conv_t1": 1}[parts[2]]
    else:
        layer = {"snake1": 3, "conv1": 4}[parts[2]]
    return f"{direction}.layers.{block}.layers.{layer}.{param}"


def xl_plan(layout, sources):
    """Validate all four BF16 inputs against the pinned logical tensor map before writing."""
    plan = []
    for name, shape, kind, offset in layout:
        namespace, key = name.split("/", 1)
        if namespace in ("lm_weights", "text_encoder_weights"):
            key = "model." + key
        elif namespace == "vae_weights":
            key = vae_key(key)
            # ComfyUI flattens Snake's [1, channels, 1] parameters without changing their order.
            if key.endswith((".alpha", ".beta")):
                shape = [shape[1]]
        tensor = sources[namespace].pop(key, None)
        if not tensor or tensor["dtype"] != "BF16" or tensor["shape"] != shape:
            raise ValueError(f"Missing or incompatible ACE-Step XL tensor: {namespace}/{key}")
        start, end = tensor["data_offsets"]
        if start < 0 or end - start != math.prod(shape) * 2 or kind not in (0, 1, 8, 30):
            raise ValueError(f"Invalid tensor layout: {name}")
        plan.append((namespace, start, end - start, kind, offset))
    if any(sources.values()):
        raise ValueError("Unexpected extra ACE-Step XL tensors")
    return plan


def encode_bf16(data, kind):
    """Encode a chunk in the format assigned by the Q8-DiT template."""
    if kind == 30:  # BF16 planner, text encoder and VAE
        return data
    import numpy as np

    x = (np.frombuffer(data, dtype="<u2").astype("<u4") << 16).view("<f4")
    if not np.isfinite(x).all():
        raise ValueError("Non-finite ACE-Step XL weights")
    if kind == 0:
        return x.tobytes()
    with np.errstate(over="raise", invalid="raise"):
        if kind == 1:
            return x.astype("<f2").tobytes()
        # GGML Q8_0: one FP16 scale followed by 32 signed bytes, ties away from zero.
        blocks = x.reshape(-1, 32)
        scale = np.max(np.abs(blocks), axis=1) / 127
        inv = np.divide(1, scale, out=np.zeros_like(scale), where=scale != 0)
        values = blocks * inv[:, None]
        packed = np.empty(len(scale), dtype=[("d", "<f2"), ("q", "i1", 32)])
        packed["d"] = scale
        packed["q"] = np.copysign(np.floor(np.abs(values) + 0.5), values)
        return packed.tobytes()


def convert_xl(root, folder, files, inputs):
    from contextlib import ExitStack

    with ExitStack() as stack:
        sources, readers = {}, {}
        for namespace, rel in inputs.items():
            path = require_existing_file(root, rel, "ACE-Step XL SafeTensors")
            if path.suffix != ".safetensors":
                raise ValueError("Expected SafeTensors")
            require_clean(path)
            stream = stack.enter_context(path.open("rb"))
            size, = struct.unpack("<Q", stream.read(8))
            if size > 16 * 1024**2:
                raise ValueError("Oversized SafeTensors header")
            tensors = json.loads(stream.read(size))
            tensors.pop("__metadata__", None)
            sources[namespace] = tensors
            readers[namespace] = stream, stream.tell()

        # The pinned range ends immediately after the first tensor (silence latent).
        rev = "ac4d11eda6855ddedb16e42632e1a9376bfcfa81"
        url = (f"https://huggingface.co/CaptainArni/audio.cpp-gguf/resolve/{rev}/"
               f"ACE-Step1.5-GGUF/xl-turbo-q8dit/{files[0]}")
        length = 65_534_592
        with urlopen(Request(url, headers={"Range": f"bytes=0-{length - 1}"}), timeout=90) as response:
            if response.status != 206:
                raise ValueError("Server did not honor byte range")
            header = response.read(length)
        if hashlib.sha256(header).hexdigest() != "97d9d0b06208736761665c1798f66854b7eb2233dfb234f01fa66d7122cb1dca":
            raise ValueError("Unexpected ACE-Step XL metadata")
        head, data_start, layout = unpack(header, folder, files[1:])
        if layout[0] != ("dit_xl_turbo_silence_latent/silence_latent", [1, 64, 15000], 30, 0):
            raise ValueError("Missing ACE-Step XL silence latent")
        plan = xl_plan(layout[1:], sources)
        final = folder / files[0]
        with final.open("xb") as output:
            output.write(head)
            output.write(header[data_start:])
            for namespace, start, remaining, kind, offset in plan:
                output.write(bytes(-output.tell() % 32))
                if output.tell() != len(head) + offset:
                    raise ValueError("Unexpected GGUF tensor offset")
                stream, base = readers[namespace]
                stream.seek(base + start)
                while remaining:
                    chunk = stream.read(min(remaining, 4 * 1024**2))
                    if not chunk:
                        raise ValueError("Truncated ACE-Step XL tensor")
                    output.write(encode_bf16(chunk, kind))
                    remaining -= len(chunk)
        if final.stat().st_size != len(head) + 10_710_565_056 - data_start:
            raise ValueError("Truncated ACE-Step XL package")
        require_clean(final)
        (folder / "source.json").write_text(json.dumps({"template_revision": rev, "sources": inputs}))


@app.function(image=image, volumes={"/models": volume}, cpu=1, memory=2048, timeout=600,
              retries=0, max_containers=1, scaledown_window=2)
def install(model, checkpoint="", encoder="", planner="", vae=""):
    from huggingface_hub import hf_hub_download

    root = Path("/models").resolve()
    stage = root / ".split-mcp-downloads"
    destination = root / "audio.cpp" / model
    if model not in music.DIRECTORY_FILES and model not in stems.WEIGHTS and model not in voice.WEIGHTS:
        raise ValueError("Unknown audio model")
    if model in voice.WEIGHTS:
        destination = root / "voice" / model
    if stage.is_symlink() or destination.parent.is_symlink():
        raise ValueError("Invalid package or staging path")
    if model in stems.WEIGHTS or model in voice.WEIGHTS:
        if model in voice.WEIGHTS:
            repo, name, revision, digest = voice.WEIGHTS[model]
        else:
            repo, name = "audio-cpp/audio.cpp-gguf", stems.WEIGHTS[model]
            revision, digest = STEM_REVISION, STEM_SHA256[model]
        destination = destination.parent / Path(name).name
        if os.path.lexists(destination):
            raise ValueError("Audio model already exists")
        stage.mkdir(exist_ok=True)
        destination.parent.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=stage) as tmp:
            meta = provenance.source_metadata(repo, name, revision)
            src = Path(hf_hub_download(repo, name, revision=revision, local_dir=tmp))
            record = provenance.verify_file(src, meta, digest)
            require_clean(src)
            provenance.write_receipt(root, destination, record)
            src.rename(destination)
        volume.commit()
        return model + " verified and installed"
    if os.path.lexists(destination) or os.path.lexists(destination.parent / music.PACKAGES[model]):
        raise ValueError("Music package already exists")
    stage.mkdir(exist_ok=True)
    destination.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=stage) as tmp:
        folder = Path(tmp) / model
        folder.mkdir()
        files = music.DIRECTORY_FILES[model]
        if model == "ace_step":
            convert_xl(root, folder, files, {"dit_xl_turbo_weights": checkpoint, "text_encoder_weights": encoder,
                                             "lm_weights": planner, "vae_weights": vae})
        elif model == "stable_audio":
            # The original tensors stay in place. Only fetch the configuration/tokenizer prefix.
            for rel, filename in ((checkpoint, files[2]), (encoder, files[3])):
                target = require_existing_file(root, rel, "SafeTensors")
                if target.suffix != ".safetensors":
                    raise ValueError("Expected SafeTensors")
                require_clean(target)
                link = folder / filename
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(os.path.relpath(target, (destination / filename).parent))
            url = ("https://huggingface.co/audio-cpp/audio.cpp-gguf/resolve/"
                   "d10b30545a7488e023baf7e34833c26a431734d7/Stable-Audio-3-Medium-GGUF/" + music.PACKAGES[model])
            with urlopen(Request(url, headers={"Range": "bytes=0-40185078"}), timeout=90) as response:
                if response.status != 206:
                    raise ValueError("Server did not honor byte range")
                header = response.read(40185079)
            if hashlib.sha256(header).hexdigest() != "d35606b73308de8f5b882ac6942b79eb21e4a14b3b838814766aa78eec4ed8ae":
                raise ValueError("Unexpected Stable Audio metadata")
            unpack(header, folder, (files[1], *files[4:], "LICENSE.md", "LICENSE_GEMMA.md", "NOTICE"))
        else:
            repo = "audio-cpp/ACE-Music-V1-Flash-GGUF"
            rev = "64e7b49ec800af688b0c7d7670d9274eb51fd8ec"
            digest = "ba4214d5165a7868c36971936d96da79d521d120c6bbadaa79bf7952400ea485"
            meta = provenance.source_metadata(repo, files[0], rev)
            if meta["etag"] != digest:
                raise ValueError("Unexpected ACE Music revision")
            src = Path(hf_hub_download(repo, files[0], revision=rev, local_dir=tmp))
            record = provenance.verify_file(src, meta, digest)
            final = folder / files[0]
            with src.open("rb") as original, final.open("xb") as output:
                head, offset, _ = unpack(original.read(50_000_000), folder, (
                    *files[1:], "LICENSE", "LICENSE-py3langid", "dit/tokenizer/merges.txt", "dit/tokenizer/vocab.json"))
                original.seek(offset)
                output.write(head)
                shutil.copyfileobj(original, output, 8 * 1024**2)
            if final.stat().st_size != len(head) + src.stat().st_size - offset:
                raise ValueError("Truncated tensor data")
            require_clean(final)
            (folder / "source.json").write_text(json.dumps({"original": record, "sidecars": "external"}))
        if any(not (folder / f).stat().st_size for f in files if not (folder / f).is_symlink()):
            raise ValueError("Empty model component")
        folder.rename(destination)
    music.package(model, root)
    volume.commit()
    return model + " verified and installed"


@app.local_entrypoint()
def main(model: str, checkpoint: str = "", encoder: str = "", planner: str = "", vae: str = ""):
    print(install.remote(model, checkpoint, encoder, planner, vae))
