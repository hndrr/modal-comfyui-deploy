"""Run a voice task on Modal with audio already in the input Volume."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

import modal

from comfy_split import music, storage, voice
from comfy_split.dedicated import cli_steps

app = modal.App("split-voice")
data_volume = modal.Volume.from_name(storage.VOLUME_NAMES["data"])
output_volume = modal.Volume.from_name(storage.VOLUME_NAMES["output"])
options = dict(cpu=4, memory=16384, block_network=True, retries=0, timeout=600, scaledown_window=2,
               volumes={storage.MOUNTS[k]: modal.Volume.from_name(storage.VOLUME_NAMES[k]).read_only()
                        for k in ("input", "models")})


@app.function(image=modal.Image.debian_slim(python_version="3.12").apt_install("ffmpeg")
              .add_local_python_source("comfy_split", copy=True),
              volumes={**options["volumes"], storage.MOUNTS["output"]: output_volume},
              block_network=True, timeout=120, scaledown_window=2)
async def prepare_gpu(args):
    voice.package(args, Path(storage.MOUNTS["models"]))
    return await voice.prepare_inputs(args, output_volume)


def infer(args, results):
    if args.get("device", "CPU") == "CPU":
        voice.check_inputs(args)
    with tempfile.TemporaryDirectory() as folder:
        if args["task"] == "transcribe_speech":
            output = Path(folder) / "transcript.json"
            with output.open("wb") as stdout:
                subprocess.run(voice.command(args, Path(storage.MOUNTS["models"]), output), stdout=stdout, check=True)
            results.put(json.dumps(voice.transcript(output, args["filename"]), ensure_ascii=False).encode())
            return 1, {}
        output = Path(folder) / "voice.wav"
        with cli_steps(voice.command(args, Path(storage.MOUNTS["models"]), output)) as steps:
            for argv, limit in steps:
                subprocess.run(argv, check=True, timeout=limit)
        if args["device"] == "CPU":
            data_volume.commit()
        info = voice.inspect_output(output, args)[2]
        # Large single results need network blob uploads, disabled on these workers.
        count = 0
        with output.open("rb") as stream:
            while chunk := stream.read(512 * 1024):
                results.put(chunk)
                count += 1
        return count, {"duration_seconds": info["duration_seconds"], "model": info["model"]}


gpu_options = {**options, "volumes": {**options["volumes"], storage.MOUNTS["output"]: output_volume.read_only()}}
workers = {gpu: app.function(name="voice_" + gpu.lower(), image=music.image(), gpu=gpu, **gpu_options)(infer)
           for gpu in music.GPUS}
cpu_options = {**options, "volumes": {**options["volumes"], storage.MOUNTS["data"]: data_volume}}
workers["CPU"] = app.function(name="voice_cpu", image=voice.cpu_image(), **cpu_options)(infer)


@app.local_entrypoint()
def main(task: str, request: str, out: str):
    args, device, _ = voice.normalize_request(task, json.loads(request))
    if os.path.lexists(out):
        raise FileExistsError(out)
    if not Path(out).parent.is_dir():
        raise NotADirectoryError(Path(out).parent)
    if device != "CPU":
        args = prepare_gpu.remote(args)
    with modal.Queue.ephemeral() as results:
        count, metadata = workers[device].remote(args, results)
        data = b"".join(results.get(timeout=10) for _ in range(count))
    # Publish only a complete result, without replacing an existing destination.
    with tempfile.TemporaryDirectory(dir=Path(out).parent) as folder:
        pending = Path(folder) / "result"
        pending.write_bytes(data)
        os.link(pending, out)
    print(json.dumps({"output": out, **metadata}))
