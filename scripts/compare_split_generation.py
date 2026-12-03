"""Compare recorded cold/warm pairs and verify matched decoded artifacts."""
import argparse
import hashlib
import json
from pathlib import Path
from statistics import median
import subprocess

from PIL import Image


def decoded(path):
    if path.suffix.lower() == ".png":
        with Image.open(path) as image:
            return image.size, image.mode, hashlib.sha256(image.tobytes()).digest()
    if path.suffix.lower() != ".mp4":
        raise ValueError("Expected a PNG or MP4 artifact")
    streams = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries",
        "stream=codec_type,width,height,pix_fmt,r_frame_rate,nb_frames,sample_rate,channels,duration",
        "-of", "json", str(path)]))["streams"]
    digest = subprocess.check_output([
        "ffmpeg", "-v", "error", "-i", str(path), "-map", "0:v:0", "-map", "0:a:0?",
        "-c:v", "rawvideo", "-c:a", "pcm_f32le", "-f", "streamhash", "-hash", "sha256", "-"])
    return streams, digest


def load(path):
    rows = {}
    for line in path.read_text().splitlines():
        row = json.loads(line)
        key = (row["state"], row["pair"])
        if key in rows:
            raise ValueError(f"Duplicate observation {key}")
        if Path(row["artifact"]).name != row["artifact"]:
            raise ValueError("Expected an artifact in the results directory")
        rows[key] = row
    pairs = len(rows) // 2
    expected = {(state, pair) for state in ("cold", "warm") for pair in range(pairs)}
    if pairs < 3 or rows.keys() != expected:
        raise ValueError("Expected at least three complete cold/warm pairs")
    return rows


def compare(before, after):
    base, changed = load(before), load(after)
    if base.keys() != changed.keys():
        raise ValueError("The number of cold/warm pairs differs")
    mismatches = []
    for key, row in base.items():
        other = changed[key]
        if any(row[field] != other[field] for field in ("graph_sha256", "device", "environment", "comfy_revision", "seed")):
            raise ValueError(f"Unmatched benchmark conditions for {key}")
        if decoded(before.parent / row["artifact"]) != decoded(after.parent / other["artifact"]):
            mismatches.append(row["seed"])
    result = {"different_decoded_seeds": mismatches}
    for state in ("cold", "warm"):
        old = median(row["seconds"] for (s, _), row in base.items() if s == state)
        new = median(row["seconds"] for (s, _), row in changed.items() if s == state)
        result[state] = {"before_seconds": old, "after_seconds": new, "reduction_percent": 100 * (1 - new / old)}
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    args = parser.parse_args()
    print(json.dumps(compare(args.before, args.after), indent=2))
