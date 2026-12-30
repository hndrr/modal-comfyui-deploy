"""Run a voice task on Modal with WAV files already in the input Volume."""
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
options = dict(cpu=4, memory=16384, block_network=True, retries=0, timeout=600, scaledown_window=2,
               volumes={storage.MOUNTS[k]: modal.Volume.from_name(storage.VOLUME_NAMES[k]).read_only()
                        for k in ("input", "models")})


def infer(args):
    voice.check_inputs(args)
    with tempfile.TemporaryDirectory() as folder:
        if args["task"] == "transcribe_speech":
            output = Path(folder) / "transcript.json"
            with output.open("wb") as stdout:
                subprocess.run(voice.command(args, Path(storage.MOUNTS["models"]), output), stdout=stdout, check=True)
            return json.dumps(voice.transcript(output), ensure_ascii=False).encode(), None
        output = Path(folder) / "voice.wav"
        with cli_steps(voice.command(args, Path(storage.MOUNTS["models"]), output)) as steps:
            for argv, limit in steps:
                subprocess.run(argv, check=True, timeout=limit)
        if args["device"] == "CPU":
            data_volume.commit()
        return output.read_bytes(), voice.inspect_output(output, args)[2]["duration_seconds"]


workers = {gpu: app.function(name="voice_" + gpu.lower(), image=music.image(), gpu=gpu, **options)(infer)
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
    data, seconds = workers[device].remote(args)
    with open(out, "xb") as file:
        file.write(data)
    print(json.dumps({"output": out, **({"duration_seconds": seconds} if seconds is not None else {})}))
