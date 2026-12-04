"""Shared generation for CPU/GPU workers; validation and legacy stay on GPU."""

import asyncio
import hmac
import json
import os
import queue
import shutil
import time
import uuid
from types import SimpleNamespace

import modal
from aiohttp import ClientSession, ClientTimeout, WSMsgType, web

from comfy_split import job_progress, prefetch
from comfy_split.config import DEPLOYMENT_ENV
from comfy_split.cpu_snapshot import selected_environment
from comfy_split.proxy import proxy
from comfy_split.extensions import run_worker_extensions
from comfy_split.release import REVISION_ENV
from comfy_split.runtime import ComfyProcess, output_tag
from comfy_split.state import write_json
from comfy_split.storage import ENVIRONMENTS, JOBS, STATE, USER

CPU_WORKER = os.environ.get("SPLIT_WORKER_CPU") == "1"
process = ComfyProcess("cpu_worker" if CPU_WORKER else "gpu", 8188)
WORKER_ID = uuid.uuid4().hex


async def preload(volumes):
    """Start ComfyUI before Modal's GPU memory snapshot; jobs start it lazily otherwise."""
    version = selected_environment()
    if not version:
        return
    started = time.monotonic()
    deployment = os.environ[DEPLOYMENT_ENV]
    pin = ENVIRONMENTS / ".cpu-snapshots" / f"{deployment}-{version}.json"
    try:
        await process.start(version, isolated_output=True)
        # The snapshot keeps this environment's venv open; protect it from cleanup.
        write_json(pin, {"deployment": deployment, "environment": version, "created_at": time.time()})
        await volumes["environment"].commit.aio()
    except Exception as error:
        # Keep any pin: the CPU and other GPU snapshots share it, and an extra pin only delays cleanup.
        print(json.dumps({"event": "gpu_snapshot_skipped", "error": str(error)[-500:]}), flush=True)
        await process.stop()
        return
    warmup_seconds = None
    warmup_failed_steps = {}
    try:
        # Initialize CUDA/cuBLAS and kernel libraries with tiny zero-weight tensors
        # so restored containers skip the first-op cold-init stall without caching weights.
        async with ClientSession(timeout=ClientTimeout(total=120)) as client:
            async with client.post(process.url + "/_split/warmup") as response:
                response.raise_for_status()
                payload = await response.json()
                warmup_seconds = payload.get("seconds")
                warmup_failed_steps = {
                    name: step["error"]
                    for name, step in payload.get("steps", {}).items()
                    if not step["ok"]
                }
    except TimeoutError as error:
        # Warmup may still be running on the GPU thread inside ComfyUI; do not snapshot mid-execution.
        print(json.dumps({"event": "gpu_snapshot_skipped", "error": f"warmup timed out: {error}"[-500:]}), flush=True)
        await process.stop()
        return
    except Exception as error:
        print(json.dumps({"event": "gpu_snapshot_warmup_skipped", "error": str(error)[-500:]}), flush=True)
    print(json.dumps({"event": "gpu_snapshot_prepared", "environment": version,
                      "seconds": time.monotonic() - started,
                      "warmup_seconds": warmup_seconds,
                      "warmup_failed_steps": warmup_failed_steps}), flush=True)


async def restored():
    """Every restored container shares the snapshot's memory; renew per-container state."""
    global WORKER_ID
    WORKER_ID = uuid.uuid4().hex
    process.temp_namespace = uuid.uuid4().hex
    if process.version is None:
        return
    try:
        # Reseeds ComfyUI's random generators and clears its model list cache.
        async with ClientSession(timeout=ClientTimeout(total=10)) as client:
            async with client.post(process.url + "/_split/restore") as response:
                response.raise_for_status()
    except Exception as error:
        print(json.dumps({"event": "gpu_snapshot_restart", "error": str(error)[-500:]}), flush=True)
        await process.stop()


async def run_worker(spec, events, commands, volumes, *, device=None):
    session_id = spec["id"]
    result_path = JOBS / (session_id + ".json")
    started_path = JOBS / (session_id + ".started.json")
    started = time.monotonic()
    generating = spec["operation"] == "generate"
    job_output_tag = output_tag(session_id) if generating else None
    referenced = {}  # worker-local output -> published path

    # Only the gateway can grant the current attempt. A late allocation from
    # a cancelled or replaced call must never touch this prompt's receipts.
    if allocation := spec.get("allocation"):
        while time.monotonic() - started < 180:
            await events.put.aio({"type": "allocation_ready", "allocation": allocation}, partition=session_id)
            try:
                decision = await commands.get.aio(partition=allocation, timeout=10)
            except queue.Empty:
                continue
            if decision == "run":
                break
            return {"status": "cancelled"}
        else:
            return {"status": "failed", "error": "GPUの割り当てをゲートウェイで確認できませんでした。"}

    async def emit(value):
        event = value.get("event", {})
        if generating and event.get("type") == "executed":
            detail = event["data"]
            detail["output"] = process.durable_outputs(detail.get("output", {}), job_output_tag, referenced)
        try:
            await events.put.aio(value, block=False, partition=session_id)
        except queue.Full:
            # Preview/progress is best effort. The result journal is authoritative.
            pass

    async def control():
        return await commands.get_many.aio(20, block=False, partition=session_id)

    async def report_phase(phase):
        # Losing an observation must not interrupt initialization or publication.
        try:
            await emit({"type": "worker_phase", "phase": phase})
        except (modal.exception.Error, OSError):
            pass

    async def stop_after_error(message):
        try:
            await process.stop()
        except Exception as stop_error:
            return f"{message} (cleanup error: {stop_error})"
        return message

    result = None
    before = None
    async with ClientSession(timeout=ClientTimeout(total=None), auto_decompress=False) as client:
        try:
            models_revision = spec.get("models_revision")
            # A snapshot-preloaded process has no models revision and has loaded no weights.
            if process.version is not None and (process.version != spec["environment"] or
                    (models_revision and process.models_revision is not None and
                     models_revision != process.models_revision)):
                await process.stop()
            # The mounts are independent. Finish all reloads before retrying a busy
            # mount so process.stop() cannot close handles during another reload.
            mounts = ["environment", "input", "models", "data", "output"]
            if process.version == spec["environment"]:
                mounts.remove("environment")
            if process.version and models_revision and models_revision == process.models_revision:
                mounts.remove("models")
            reloaded = await asyncio.gather(*(volumes[name].reload.aio() for name in mounts),
                                            return_exceptions=True)
            for name, error in zip(mounts, reloaded):
                if not isinstance(error, BaseException):
                    continue
                if not isinstance(error, RuntimeError) or "open files" not in str(error):
                    raise error
                print(json.dumps({"event": "worker_volume_busy", "volume": name, "id": session_id}), flush=True)
                await process.stop()
                await volumes[name].reload.aio()
            journal_path = STATE / "controller.json"
            if journal_path.exists():
                retired = json.loads(journal_path.read_text()).get("retired_jobs", {})
                if session_id in retired:
                    return {"status": retired[session_id]["status"], "history_expired": True}
            if result_path.exists():
                return json.loads(result_path.read_text())
            if started_path.exists():
                # Modal can replay inputs after preemption independently of the
                # configured application retries. Never rerun ambiguous effects.
                result = {"status": "unknown", "error": "実行開始記録がありますが結果がありません。自動再実行はしません。"}
                write_json(result_path, result)
                await volumes["data"].commit.aio()
                return result
            write_json(started_path, {"id": session_id, "at": time.time(), "worker_id": WORKER_ID,
                                     "environment": spec["environment"], "operation": spec["operation"],
                                     "comfy_revision": os.environ.get(REVISION_ENV)})
            await volumes["data"].commit.aio()
            if generating:
                await report_phase("initializing")
            cold_gpu = device if generating and not CPU_WORKER and process.version is None else None
            async with prefetch.during_startup(spec, cold_gpu):
                await process.start(spec["environment"], cpu=CPU_WORKER, isolated_output=generating)
            process.models_revision = models_revision
            print(json.dumps({"event": "cpu_worker_ready" if CPU_WORKER else "gpu_ready", "id": session_id,
                              "seconds": time.monotonic() - started}))
            if spec["operation"] == "validate":
                catalog = await process.catalog(client)
                if catalog.get("import_failures"):
                    raise RuntimeError("GPUで読み込めないノード: " + ", ".join(catalog["import_failures"]))
                result = {"catalog": catalog, "status": "completed"}
            elif spec["operation"] == "legacy":
                result = await legacy(spec, client, control, emit)
            else:
                stage_gpu = device if not CPU_WORKER and not process.has_generated else None
                await asyncio.to_thread(process.stage_output_inputs, spec["body"]["prompt"])
                before = await asyncio.to_thread(process.output_snapshot)
                async with prefetch.during_generation(spec, stage_gpu):
                    result = await asyncio.wait_for(generate_with_extensions(spec, client, control, emit),
                        timeout=int(os.environ.get("SPLIT_GENERATION_TIMEOUT", "1800")))
                process.has_generated = True
                if result.get("history"):
                    history = result["history"]
                    history["outputs"] = process.durable_outputs(history.get("outputs", {}), job_output_tag, referenced)
        except Exception as error:
            result = {"status": "failed", "error": await stop_after_error(str(error) or type(error).__name__)}
        if before is not None:
            # Earlier nodes may have saved files before a later node raised or timed out.
            await report_phase("saving")
            try:
                await asyncio.to_thread(process.publish_outputs, job_output_tag, before, referenced)
            except Exception as publish_error:
                message = f"Output publication failed: {publish_error}"
                if result.get("error"):
                    message = f"{result['error']} ({message})"
                if result["status"] == "completed":
                    result.pop("history", None)
                elif result.get("history"):
                    result["history"]["outputs"] = {}
                result.update(status="failed", error=await stop_after_error(message))
        # Closing model/asset files before reload on the next invocation is the
        # subprocess's responsibility. Incompatible reloads fail, never run stale inputs.
        await asyncio.to_thread(process.archive_temp)
        await volumes["output"].commit.aio()
        if spec["operation"] == "legacy":
            await volumes["data"].commit.aio()
        result["seconds"] = time.monotonic() - started
        result["finished_at"] = time.time()
        write_json(result_path, result)
        await volumes["data"].commit.aio()
        await emit({"type": "result_ready"})
        print(json.dumps({"event": "cpu_worker_finished" if CPU_WORKER else "gpu_finished", "id": session_id,
                          "seconds": result["seconds"], "status": result["status"]}))
        return result


async def generate_with_extensions(spec, client, control, emit):
    guard = spec.get("mcp_guard")
    if guard is not None:
        from comfy_split.mcp_policy import execution_guard, plan, verify_assets

        async with client.get(process.url + "/object_info") as response:
            response.raise_for_status()
            definitions = await response.json()
        calls, _ = plan(spec["body"]["prompt"], definitions)
        if execution_guard(spec["body"], calls, guard["assets"]) != guard:
            raise ValueError(
                "Reviewed workflow or execution environment changed. No provider was called."
            )
        await asyncio.to_thread(verify_assets, guard["assets"])
    host = SimpleNamespace(
        client=client,
        comfy_url=process.url,
        control=control,
        emit=emit,
        proxy=proxy,
        forward=modal.forward,
    )
    return await run_worker_extensions(spec, host, lambda: generate(spec, client, control, emit))


async def generate(spec, client, control, emit):
    job_id = spec["id"]
    body = dict(spec["body"], prompt_id=job_id, client_id=job_id)
    body.pop("gpu", None)
    if spec.get("mcp_guard"):
        from comfy_split.mcp_policy import COMFY

        if any(route[3] == COMFY for route in spec["mcp_guard"]["routes"]):
            key = os.environ.get("COMFY_API_KEY", "").strip()
            if not key:
                raise ValueError("Comfy API key unavailable; no provider was called.")
            # Only the loopback /prompt receives this ephemeral copy. Never put
            # provider credentials into the queued body or durable history.
            body["extra_data"] = {"api_key_comfy_org": key}
    async with client.ws_connect(process.url + "/ws?clientId=" + job_id, compress=0,
                                 max_msg_size=0) as socket:
        async with client.post(process.url + "/prompt", json=body) as response:
            accepted = await response.json()
            if response.status != 200:
                return {"status": "failed", "error": accepted}
            if accepted.get("prompt_id") != job_id:
                raise RuntimeError("ComfyUI did not preserve prompt_id")

        relay_finished = asyncio.Event()

        async def relay():
            async for message in socket:
                if message.type == WSMsgType.TEXT:
                    event = json.loads(message.data)
                    # Final completion is sent only after files have been committed.
                    if event.get("type") == "status":
                        continue
                    if job_progress.is_execution_end(event):
                        relay_finished.set()
                        continue
                    await emit({"type": "event", "event": event})
                elif message.type == WSMsgType.BINARY and len(message.data) < 512 * 1024:
                    await emit({"type": "preview", "data": message.data})

        relay_task = asyncio.create_task(relay())
        try:
            while True:
                for command in await control():
                    if command["type"] == "interrupt":
                        async with client.post(process.url + "/interrupt", json={}) as response:
                            response.raise_for_status()
                async with client.get(process.url + "/history/" + job_id) as response:
                    response.raise_for_status()
                    history = (await response.json()).get(job_id)
                if history:
                    prompt = history.get("prompt")
                    if (
                        spec.get("mcp_guard")
                        and isinstance(prompt, list)
                        and len(prompt) > 3
                        and isinstance(prompt[3], dict)
                    ):
                        prompt[3].pop("api_key_comfy_org", None)
                        prompt[3].pop("auth_token_comfy_org", None)
                    # History becomes available just before the final WS marker.
                    # Let preceding progress/output frames reach the controller
                    # before cancelling the relay; history remains authoritative
                    # if the connection no longer delivers the marker.
                    try:
                        await asyncio.wait_for(relay_finished.wait(), timeout=2)
                    except TimeoutError:
                        pass
                    return {"status": job_progress.history_status(history), "history": history}
                if process.process.returncode is not None:
                    raise RuntimeError("ComfyUI exited while executing the workflow")
                await asyncio.sleep(0.3)
        finally:
            relay_task.cancel()
            await asyncio.gather(relay_task, return_exceptions=True)


async def legacy(spec, client, control, emit):
    """Authenticated, streaming tunnel; no public unauthenticated ComfyUI port."""
    token = spec["token"]
    admission = asyncio.Lock()
    accepting = True

    async def handler(request):
        if not hmac.compare_digest(request.headers.get("Authorization", ""), "Bearer " + token):
            raise web.HTTPForbidden()
        # Manager mutations must always go through the versioned CPU updater.
        path = request.path.removeprefix("/api")
        if "manager" in path or path.startswith(("/customnode", "/v2/customnode", "/snapshot", "/v2/snapshot")):
            return web.json_response({"error": "ノード更新は分離モードで実行してください。"}, status=409)
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            async with admission:
                if not accepting:
                    return web.json_response({"error": "モード切替中です。"}, status=409)
                return await proxy(request, client, process.url)
        return await proxy(request, client, process.url)

    app = web.Application(client_max_size=1024 ** 3)
    app.router.add_route("*", "/{path:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", 8189).start()
    try:
        async with modal.forward(8189) as tunnel:
            await emit({"type": "legacy_ready", "url": tunnel.url})
            last_heartbeat = time.monotonic()
            last_ready = last_heartbeat
            stopping = False
            while True:
                if time.monotonic() - last_ready >= 15:
                    # CPU can restart between consuming the event and persisting
                    # the URL. Reannounce without opening a second GPU session.
                    await emit({"type": "legacy_ready", "url": tunnel.url})
                    last_ready = time.monotonic()
                for command in await control():
                    if command["type"] == "heartbeat":
                        last_heartbeat = time.monotonic()
                    if command["type"] == "stop":
                        stopping = True
                async with admission:
                    if stopping or time.monotonic() - last_heartbeat > 90:
                        accepting = False
                        async with client.get(process.url + "/queue") as response:
                            response.raise_for_status()
                            pending = await response.json()
                        if not any(pending.values()):
                            break
                await asyncio.sleep(1)
        async with client.get(process.url + "/history") as response:
            history = await response.json()
        for item in history.values():
            item["outputs"] = process.durable_outputs(item.get("outputs", {}))
        await process.stop()
        # CPU server is stopped throughout legacy mode, so there is one user writer.
        shutil.copytree(process.root / "user", USER, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("*.db", "*.db-shm", "*.db-wal", "__manager"))
        return {"status": "completed", "legacy_history": history}
    finally:
        await runner.cleanup()
