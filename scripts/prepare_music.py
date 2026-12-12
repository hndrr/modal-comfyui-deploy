"""Stage one pinned audio.cpp package on the model Volume, without a GPU."""
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import struct
import tempfile
from urllib.request import Request, urlopen

import modal

from comfy_split import model_provenance as provenance, music
from comfy_split.artifact_scan import require_clean, scanner_image
from comfy_split.dedicated import require_existing_file
from comfy_split.storage import VOLUME_NAMES

app = modal.App("split-prepare-music")
volume = modal.Volume.from_name(VOLUME_NAMES["models"])
image = (scanner_image(modal.Image.debian_slim(python_version="3.12"))
         .pip_install("huggingface_hub==0.35.1").add_local_python_source("comfy_split"))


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
            json.loads(path.read_bytes())
        if path.name == "tokenizer_config.json":
            require_clean(path)
    if folder.name == "stable_audio":
        key = b"audiocpp.model_spec.json"
        stream.seek(header.index(key) + len(key) + 4)
        spec = json.loads(string())
        if spec["family"] != "stable_audio":
            raise ValueError("Unexpected model")
        (folder / "model_spec.json").write_text(json.dumps(spec))
        return None

    # ACE Music has three tensor maps after the sidecars, then the GGUF tensor directory.
    # Drop only the three sidecar entries. Offsets are relative to the aligned tensor data.
    magic, version, tensors, fields = struct.unpack("<4sIQQ", header[:24])
    if (magic, version, tensors, fields) != (b"GGUF", 3, 1400, 16):
        raise ValueError("Unexpected ACE Music layout")
    rest = stream.tell()
    for _ in range(array("tensor_names", 8)):
        string()
    stream.read(array("tensor_ranks", 5) * 4)
    stream.read(array("tensor_shapes", 11) * 8)
    for _ in range(tensors):
        string()
        dims, = struct.unpack("<I", stream.read(4))
        stream.read(8 * dims + 12)
    end = stream.tell()
    if end >= len(header) or any(header[end:end + (-end % 32)]):
        raise ValueError("Invalid tensor alignment")
    head = header[:16] + struct.pack("<Q", fields - 3) + header[24:start] + header[rest:end]
    return head + bytes(-len(head) % 32), end + (-end % 32)


@app.function(image=image, volumes={"/models": volume}, cpu=1, memory=2048, timeout=600,
              retries=0, max_containers=1, scaledown_window=2)
def install(model, checkpoint="", encoder=""):
    from huggingface_hub import hf_hub_download

    root = Path("/models").resolve()
    stage = root / ".split-mcp-downloads"
    destination = root / "audio.cpp" / model
    if model not in music.DIRECTORY_FILES or stage.is_symlink() or destination.parent.is_symlink():
        raise ValueError("Invalid package or staging path")
    if os.path.lexists(destination) or os.path.lexists(destination.parent / music.PACKAGES[model]):
        raise ValueError("Music package already exists")
    stage.mkdir(exist_ok=True)
    destination.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=stage) as tmp:
        folder = Path(tmp) / model
        folder.mkdir()
        files = music.DIRECTORY_FILES[model]
        if model == "stable_audio":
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
                head, offset = unpack(original.read(50_000_000), folder, (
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
def main(model: str, checkpoint: str = "", encoder: str = ""):
    print(install.remote(model, checkpoint, encoder))
