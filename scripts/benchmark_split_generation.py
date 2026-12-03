"""Measure paired cold/warm generations through the deployed Split HTTP worker path."""
import argparse
import asyncio
import hashlib
import json
import os
import time
import uuid
from pathlib import Path

import aiohttp
from dotenv import load_dotenv


async def idle(client):
    async with asyncio.timeout(300):
        while True:
            async with client.get("/split/startup", raise_for_status=False) as response:
                if response.status == 503:
                    await asyncio.sleep(1)
                    continue
                response.raise_for_status()
                startup = await response.json()
            if startup["failed"]:
                raise RuntimeError("Split initialization failed")
            if not startup["ready"]:
                await asyncio.sleep(1)
                continue
            async with client.get("/split/status") as response:
                status = await response.json()
            if status["mode"] != "split" or status["candidate"] or status["transitioning"] or status["busy"]:
                raise RuntimeError("Split needs an idle, active environment for benchmarking.")
            if status["gpu"]["containers"] == 0:
                return status["environment"]
            await asyncio.sleep(5)


async def measure(client, graph, seed, device, directory, volume):
    sampler, = (key for key, node in graph.items()
                if node["class_type"] in {"KSampler", "SamplerCustomAdvanced"})
    target, = (node for node in graph.values() if node["class_type"] in {"RandomNoise", "KSampler"})
    target["inputs"]["noise_seed" if target["class_type"] == "RandomNoise" else "seed"] = seed
    out, = (key for key, node in graph.items() if node["class_type"] in {"SaveVideo", "SaveImage"})
    graph[out]["inputs"]["filename_prefix"] = "split-verification/performance"
    sid = str(uuid.uuid4())
    events = []
    async with client.ws_connect("/ws", params={"clientId": sid}) as ws:
        await ws.receive_json(timeout=30)
        started = time.monotonic()
        body = {"client_id": sid, "prompt": graph, "gpu": device}
        async with client.post("/api/prompt", headers={"Idempotency-Key": sid}, json=body) as response:
            receipt = await response.json()
        if receipt["gpu"] != device:
            raise RuntimeError("GPU selection changed")
        job = receipt["prompt_id"]
        accepted = time.monotonic() - started
        print(f"seed {seed}: accepted {job}", flush=True)
        async with asyncio.timeout(2400):
            while True:
                msg = await ws.receive()
                if msg.type == aiohttp.WSMsgType.BINARY:
                    continue
                if msg.type != aiohttp.WSMsgType.TEXT:
                    raise RuntimeError(f"Disconnected while measuring {job}")
                event = msg.json()
                kind, data = event["type"], event["data"]
                if not isinstance(data, dict) or data.get("prompt_id") != job:
                    continue
                if kind in {"executing", "execution_start", "execution_success",
                            "execution_error", "execution_interrupted"}:
                    events.append([time.monotonic() - started, kind, data.get("node")])
                if kind in {"execution_error", "execution_interrupted"}:
                    raise RuntimeError(f"{kind} at {data.get('node_type')} in {job}")
                if kind == "execution_success":
                    break
        async with client.get("/api/history/" + job) as response:
            history = (await response.json())[job]
        if history["status"]["status_str"] != "success" or not any(
                kind == "executing" and str(node) == sampler for _, kind, node in events):
            raise RuntimeError(f"No observed sampler execution in {job}")
        media, = (item for items in history["outputs"][out].values() if isinstance(items, list)
                  for item in items if isinstance(item, dict) and item.get("type") == "output")
        artifact = directory / (job + Path(media["filename"]).suffix)
        async with client.get("/api/view", params={k: media[k] for k in ("type", "filename", "subfolder")}) as response:
            with artifact.open("wb") as f:
                async for chunk in response.content.iter_chunked(1024 * 1024):
                    f.write(chunk)
        elapsed = time.monotonic() - started
    if not artifact.stat().st_size:
        raise ValueError("Empty output")
    async def read_record(suffix):
        return json.loads(b"".join([part async for part in volume.read_file.aio(f"jobs/{job}{suffix}.json")]))

    start_record, result = await asyncio.gather(read_record(".started"), read_record(""))
    messages = dict(history["status"]["messages"])
    cached = messages.get("execution_cached", {}).get("nodes", [])
    return {"id": job, "device": device, "seed": seed, "worker": start_record["worker_id"],
            "environment": start_record["environment"], "seconds": elapsed, "accept_seconds": accepted,
            "execution_seconds": (messages["execution_success"]["timestamp"] -
                                  messages["execution_start"]["timestamp"]) / 1000,
            "worker_seconds": result["seconds"],
            "receipt_to_execution_seconds": messages["execution_start"]["timestamp"] / 1000 - start_record["at"],
            "execution_end_to_output_commit_seconds": result["finished_at"] - messages["execution_success"]["timestamp"] / 1000,
            "observed_events": events, "cached": cached, "artifact": artifact.name}


async def main(args):
    root = Path(__file__).resolve().parents[1]
    load_dotenv(root / ".env")
    pin = root / ".modal-profile"
    if pin.is_file() and not os.environ.get("MODAL_PROFILE"):
        os.environ["MODAL_PROFILE"] = next(line.strip() for line in pin.read_text().splitlines()
                                           if line.strip() and not line.strip().startswith("#"))
    import modal  # The SDK reads the profile at import time.
    graph = json.loads(args.graph.read_text())
    graph = graph.get("prompt", graph)
    digest = hashlib.sha256(json.dumps(graph, sort_keys=True).encode()).hexdigest()
    origin = await modal.Function.from_name(args.app, "ui").get_web_url.aio()
    volume = modal.Volume.from_name(args.data_volume)
    directory = args.output.parent
    directory.mkdir(parents=True, exist_ok=True)
    headers = {"Modal-Key": os.environ["MODAL_PROXY_KEY"], "Modal-Secret": os.environ["MODAL_PROXY_SECRET"]}
    async with aiohttp.ClientSession(base_url=origin, headers=headers, raise_for_status=True,
                                      timeout=aiohttp.ClientTimeout(total=600)) as client:
        with args.output.open("x") as evidence:
            for rep in range(args.pairs):
                version = await idle(client)
                cold = None
                for offset, state in enumerate(("cold", "warm")):
                    row = await measure(client, graph, rep * 2 + 100 + offset, args.gpu, directory, volume)
                    if version != row["environment"] or (cold and row["worker"] != cold["worker"]):
                        raise RuntimeError("Environment changed or warm run used a different worker")
                    row.update(state=state, pair=rep, graph_sha256=digest)
                    evidence.write(json.dumps(row) + "\n")
                    evidence.flush()
                    print(f"{state} pair {rep+1}: {row['seconds']:.3f}s", flush=True)
                    cold = row
            await idle(client)
            print("GPU containers returned to zero", flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--graph", required=True, type=Path)
    p.add_argument("--output", required=True, type=Path)
    p.add_argument("--pairs", default=3, type=int, choices=range(1, 11))
    p.add_argument("--gpu", default="RTX-PRO-6000", choices=["RTX-PRO-6000", "L4", "L40S"])
    p.add_argument("--app", default="comfyui-split")
    p.add_argument("--data-volume", default="comfy-split-data")
    asyncio.run(main(p.parse_args()))
