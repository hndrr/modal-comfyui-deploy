"""CPU-only HTTP control plane. GPU calls occur only in explicit operations."""

import asyncio
import contextlib
import json
import logging
import os
import secrets
import time
import traceback
import uuid
from pathlib import Path
from urllib.parse import quote, unquote

import modal
from aiohttp import ClientError, ClientSession, ClientTimeout, WSMsgType, web

from comfy_split.proxy import proxy
from comfy_split import stems, storage, voice
from comfy_split import node_packs
from comfy_split.dedicated import require_existing_file
from comfy_split.extensions import load_extensions, check_requirements, reserved_route
from comfy_split.runtime import (
    ComfyProcess, create_environment, environment_path, initialize_environment,
)
from comfy_split import flashvsr, gpu, job_progress, manager_queue, mcp_policy, media_delivery, model_files, music, prefetch, sdcpp, tela, workflow_scan
from comfy_split.job_progress import waiting_for_gpu
from comfy_split.state import ACTIVE, Journal, body_digest, job_history, write_json

log = logging.getLogger(__name__)


def api_path(path):
    return path[4:] if path.startswith("/api/") else path


def manager_path(path):
    path = path.removeprefix("/v2")
    return path.startswith(("/manager/", "/customnode/", "/snapshot/", "/comfyui_manager/"))


class Controller:
    def __init__(self, worker, events, commands, volumes, root=storage.STATE, *, ui_function=None,
                 warmed_cpu=None, extensions=None, other_workers=None, cpu_worker=None, tela_workers=None, upscale_workers=None, music_workers=None,
                 sdcpp_workers=None, voice_cpu_worker=None):
        """Create the controller's journal, locks and background-task state."""
        self.worker = worker  # Default worker exposed to existing controller extensions.
        self.session_gpu = os.environ.get("SPLIT_SESSION_GPU", gpu.DEFAULT)
        self.workers = {self.session_gpu: worker, **(other_workers or {})}
        self.tela_workers = dict(tela_workers or {})
        self.upscale_workers = dict(upscale_workers or {})
        self.music_workers = dict(music_workers or {})
        self.scene_analysis = None
        self.sdcpp_workers = dict(sdcpp_workers or {})
        self.dedicated_workers = [*self.tela_workers.values(), *self.upscale_workers.values(),
                                  *self.music_workers.values(), *self.sdcpp_workers.values()]
        self.cpu_worker = cpu_worker
        self.voice_cpu_worker = voice_cpu_worker
        self.events, self.commands, self.volumes = events, commands, volumes
        self.journal = Journal(root)
        self.lock = asyncio.Lock()
        self.cpu = warmed_cpu or ComfyProcess("cpu", 8187)
        self.candidate = ComfyProcess("candidate", 8190)
        self.sockets = {}
        self.task = None
        self.apply_task = None
        self.prepare_task = None
        self.model_hash_task = None
        self.delivery_tasks = set()
        self.media_delivery = media_delivery.load_config()
        self.output_lock = asyncio.Lock()  # Output reloads vs. delivery reads (Modal rejects reloads with open files).
        self.client = None
        self.candidate_relays = {}
        self.gpu_stats_lock = asyncio.Lock()
        self.gpu_stats = None
        self.gpu_stats_expiry = 0
        self.ui_function = ui_function
        self.cpu_pinned = None
        self.cpu_scaling_lock = asyncio.Lock()
        self.cleanup_due = 0.0
        self.plugins = load_extensions(self) if extensions is None else [factory(self) for factory in extensions]
        self.starting = False
        self.startup_phase = "initializing"
        self.snapshot_status = None
        self._uncommitted_jobs = set()

    async def cleanup_storage(self):
        """Caller holds the controller lock; metadata reads never start a GPU."""
        if self.starting or self.background_work() or self.journal.data["mode"] != "split":
            return
        if time.monotonic() < self.cleanup_due:
            return
        self.cleanup_due = time.monotonic() + 5
        stats = await gpu.pool_stats([*self.workers.values(), *self.dedicated_workers,
                                      *(worker for worker in (self.cpu_worker, self.voice_cpu_worker) if worker)])
        if any(s.num_total_runners or s.backlog for s in stats):
            return
        data = self.journal.data
        from comfy_split.mcp_approvals import prune
        prune(data.get("mcp_reviews", {}))
        environment_volume = self.volumes["environment"]
        environments = [Path(entry.path).name async for entry in
                        environment_volume.iterdir.aio("/", recursive=False)]
        receipts = await storage.remote_receipts(self.volumes["data"])
        temporary = await storage.remote_files(self.volumes["output"], "/.split-temp")
        live = ["temp"] if self.cpu.process and self.cpu.process.returncode is None else []
        plan = storage.cleanup_plan(data, environments, receipts, temporary,
                                    live_temp_namespaces=live,
                                    snapshot_environments=await storage.snapshot_environments(environment_volume))
        # A durable tombstone precedes every receipt deletion, including old
        # validation/legacy sessions that no longer appear in the main journal.
        self.journal.retire(plan["expired_jobs"])
        result_statuses = {entry["path"]: entry["result"].get("status") for entry in receipts}
        for name in plan["receipts"]:
            job_id = name.removesuffix(".started.json") if name.endswith(".started.json") else name[:-5]
            data["retired_jobs"].setdefault(job_id, {"id": job_id,
                "status": result_statuses.get(job_id + ".json") or "failed"})
        await self.persist()
        for name in plan["receipts"]:
            with contextlib.suppress(FileNotFoundError):
                await self.volumes["data"].remove_file.aio("/jobs/" + name)
        for version in plan["environments"]:
            with contextlib.suppress(FileNotFoundError):
                await environment_volume.remove_file.aio("/" + version, recursive=True)
        if not data.get("core_copy_pruned") and not plan["unresolved_receipts"]:
            async for entry in environment_volume.iterdir.aio("/base/comfy", recursive=False):
                if Path(entry.path).name != "custom_nodes":
                    await environment_volume.remove_file.aio(entry.path, recursive=True)
            data["core_copy_pruned"] = True
            await self.persist()
        for relative in plan["temporary_files"]:
            with contextlib.suppress(FileNotFoundError):
                await self.volumes["output"].remove_file.aio("/.split-temp/" + relative)
        parents = {parent for relative in plan["temporary_files"] for parent in Path(relative).parents
                   if parent != Path(".")}
        for parent in sorted(parents, key=lambda path: len(path.parts), reverse=True):
            path = "/.split-temp/" + parent.as_posix()
            with contextlib.suppress(FileNotFoundError):
                entries = [entry async for entry in self.volumes["output"].iterdir.aio(path, recursive=False)]
                if not entries:
                    await self.volumes["output"].remove_file.aio(path, recursive=True)
        await storage.prune_speakers(self.volumes)
        self.cleanup_due = time.monotonic() + 300
        if any(plan[key] for key in ("expired_jobs", "receipts", "environments", "temporary_files")):
            log.info("Storage cleanup: %s", {key: len(plan[key]) for key in (
                "expired_jobs", "receipts", "environments", "temporary_files")})

    def background_work(self):
        """Report work that must keep the CPU alive, including candidate preparation."""
        data = self.journal.data
        return bool(self.prepare_task or self.model_hash_task or self.delivery_tasks or data["session"] or any(
            job["status"] in {"queued", "dispatching", "running"}
            for job in data["jobs"].values()) or
            (data["candidate"] and data["candidate"]["status"] in {"creating", "validating"}))

    async def pin_cpu(self, needed):
        if self.ui_function is None:
            return
        async with self.cpu_scaling_lock:
            needed = needed or self.starting
            if self.cpu_pinned == needed:
                return
            await self.ui_function.update_autoscaler.aio(min_containers=int(needed))
            self.cpu_pinned = needed

    async def reconcile_cpu_scaling(self):
        if self.ui_function is None:
            return
        needed = self.background_work()
        candidate = self.journal.data["candidate"]
        if not needed and candidate and candidate["status"] == "editing":
            # Manager installs continue after their HTTP request returns. Keep
            # the CPU alive until its native queue finishes, then persist files.
            if self.candidate.process and self.candidate.process.returncode is None:
                state = await manager_queue.read_queue(self.client, self.candidate.url, timeout=5)
                needed = manager_queue.busy(state)
                if not needed and self.cpu_pinned:
                    from comfy_split.split_admin import refresh_nodes
                    await refresh_nodes(self, state)
                    await self.volumes["environment"].commit.aio()
        await self.pin_cpu(needed)

    async def gpu_status(self):
        # Control-plane metadata only: never invoke the GPU to display its state.
        async with self.gpu_stats_lock:
            if time.monotonic() >= self.gpu_stats_expiry:
                try:
                    stats = await gpu.pool_stats([*self.workers.values(), *self.dedicated_workers])
                    self.gpu_stats = {"containers": sum(s.num_total_runners for s in stats),
                                      "checked_at": time.time()}
                except Exception:
                    log.warning("Could not read GPU container count", exc_info=True)
                    self.gpu_stats = {"containers": None, "checked_at": None}
                self.gpu_stats_expiry = time.monotonic() + 5
            result = dict(self.gpu_stats)
        data = self.journal.data
        count = result["containers"]
        gpu_busy = any(j["status"] in ACTIVE and j.get("gpu") != "CPU" for j in data["jobs"].values())
        if count is None:
            phase = "unknown"
        elif count == 0:
            phase = "starting" if gpu_busy or data["session"] else "stopped"
        elif data["session"] and data["session"].get("stopping"):
            phase = "stopping"
        elif data["mode"] == "legacy":
            phase = "legacy"
        elif data["session"]:
            phase = "maintenance"
        elif gpu_busy:
            phase = "active"
        else:
            phase = "stopping"
        latest = next((job for job in reversed(data["jobs"].values()) if "gpu" in job), None)
        selection = {"prompt_id": latest["id"], "gpu": latest["gpu"], "gpu_reason": latest["gpu_reason"]} if latest else None
        return dict(result, phase=phase, latest_selection=selection)

    async def persist(self):
        # Acquire before acknowledging durable work; a closed browser must not
        # let the CPU disappear while dispatch/maintenance runs in the background.
        if self.background_work():
            await self.pin_cpu(True)
        self.journal.save()
        await self.volumes["data"].commit.aio()
        self._uncommitted_jobs.clear()

    async def start(self, app):
        """Recover durable state and interrupted preparations before starting CPU services."""
        self.client = ClientSession(timeout=ClientTimeout(total=None), auto_decompress=False)
        self.journal.recover()
        for operation in self.journal.data.get("admin_operations", {}).values():
            if operation.get("_hash") and operation["status"] == "running":
                operation.update(status="unknown", error="CPU restarted during file verification.")
            if operation["tool"] == "prepare_environment" and operation["status"] in {"dispatching", "running"}:
                operation.update(status="unknown", error="CPU restarted during environment preparation.")
        candidate = self.journal.data["candidate"]
        session = self.journal.data["session"]
        if candidate and candidate["status"] in {"creating", "validating"}:
            if not (session and session.get("operation") == "validate"):
                candidate.update(status="failed", error="環境更新中にCPUが再起動しました。旧環境を維持しています。")
                if candidate["version"] is None:
                    self.journal.data["candidate"] = None
        await self.persist()
        if self.snapshot_status is not None:
            await self.start_comfy()
        # Retention can remove large old environments. Let the UI and first
        # requests finish before the dispatcher performs normal idle cleanup.
        self.cleanup_due = time.monotonic() + 300
        for extension in self.plugins:
            await extension.start()
        self.task = asyncio.create_task(self.dispatch())
        if candidate and candidate["status"] == "validating" and session:
            self.apply_task = asyncio.create_task(self.apply_environment(resume=True))

    async def start_comfy(self):
        """Prepare node packs only when a request needs the local ComfyUI runtime."""
        # StartupGate shares one initialization task. Dedicated jobs must be
        # able to acquire the journal lock while pip and node validation run.
        await asyncio.to_thread(initialize_environment)
        await self.volumes["environment"].commit.aio()
        await self.volumes["data"].commit.aio()
        await self.refresh_node_packs()
        self.startup_phase = "starting_comfy"
        warm_process = self.cpu.process
        if self.journal.data["mode"] == "split":
            await self.cpu.start(self.journal.data["environment"], cpu=True)
        else:
            await self.cpu.stop()
        if self.snapshot_status is not None:
            self.snapshot_status["reused"] = (warm_process is not None and
                self.cpu.process is warm_process and self.cpu.version is not None and
                self.cpu.version == self.snapshot_status.get("environment"))

    async def refresh_node_packs(self):
        if not node_packs.enabled():
            return
        data = self.journal.data

        def idle():
            return (data["mode"] == "split" and not self.journal.busy()
                    and not data["candidate"] and not data["session"])

        async with self.lock:
            if not idle():
                log.info("Managed node refresh deferred until an idle CPU startup")
                return
            previous = data["environment"]
            last_refresh = data.get(node_packs.REFRESH_KEY) or {}
        deployment = os.environ.get(node_packs.DEPLOYMENT_ENV, "unversioned")
        revisions = await asyncio.to_thread(node_packs.snapshot_revisions, previous)
        if (revisions and last_refresh.get("deployment") == deployment
                and last_refresh.get("revisions") == revisions):
            log.info("Managed nodes reused without GitHub access: %s (last update: %s)",
                     previous, last_refresh.get("status"))
            return
        if (not revisions and last_refresh.get("status") == "failed"
                and last_refresh.get("deployment") == deployment
                and last_refresh.get("environment") == previous
                and time.time() < last_refresh.get("checked_at", 0) + node_packs.REFRESH_RETRY_SECONDS):
            log.info("Managed node repair deferred after a recent failure: %s", previous)
            return
        started = time.monotonic()
        self.startup_phase = "updating_nodes"
        await self.pin_cpu(True)
        try:
            try:
                version = await asyncio.to_thread(node_packs.prepare_environment, previous)
                if version is not None:
                    # Validate imports without starting a GPU or running any node/API task.
                    self.startup_phase = "validating_nodes"
                    await self.candidate.start(version, cpu=True)
                    node_packs.check_catalog(await self.candidate.catalog(self.client))
            except Exception:
                log.exception("Managed node refresh failed; keeping environment %s", previous)
                # A valid snapshot is reused until redeployment. Missing/broken
                # snapshots can recover on a later startup after the cooldown,
                # which must survive CPU restarts as well.
                async with self.lock:
                    if data["environment"] == previous:
                        data[node_packs.REFRESH_KEY] = {"deployment": deployment,
                            "environment": previous, "revisions": revisions,
                            "status": "failed", "checked_at": time.time()}
                        await self.persist()
                return
            finally:
                await self.candidate.stop()
            # Commit the complete snapshot before any new job can reference it.
            if version is not None:
                await self.volumes["environment"].commit.aio()
            revisions = await asyncio.to_thread(node_packs.snapshot_revisions, version or previous)
            async with self.lock:
                # A dedicated job may have arrived during preparation.
                if data["environment"] != previous or not idle():
                    log.info("Managed node activation deferred after state changed")
                    return
                data["environment"] = version or previous
                data[node_packs.REFRESH_KEY] = {"deployment": deployment,
                    "revisions": revisions,
                    "status": "updated" if version else "unchanged", "checked_at": time.time()}
                await self.persist()
            log.info("Managed nodes checked for deployment: %s -> %s (%.2fs)",
                     previous, version or previous, time.monotonic() - started)
        finally:
            await self.pin_cpu(False)

    async def close(self, app):
        """Cancel background tasks and stop ComfyUI before closing the HTTP client."""
        for extension in self.plugins:
            await extension.close()
        await self.close_candidate_relays()
        for task in (self.task, self.apply_task, self.prepare_task, *list(self.delivery_tasks)):
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        await self.cpu.stop()
        await self.candidate.stop()
        if self.client:
            await self.client.close()

    async def broadcast(self, event, client_id=None):
        for extension in self.plugins:
            try:
                additional = tuple(extension.event(event))
            except Exception:
                log.exception("Extension event observer failed")
                continue
            for extra in additional:
                await self.broadcast(extra, client_id)
        targets = list(self.sockets.items())
        for sid, sockets in targets:
            if client_id and sid != client_id:
                continue
            for socket in list(sockets):
                try:
                    if isinstance(event, bytes):
                        await asyncio.wait_for(socket.send_bytes(event), 2)
                    else:
                        await asyncio.wait_for(socket.send_json(event), 2)
                except (ConnectionError, asyncio.TimeoutError):
                    sockets.discard(socket)

    async def status(self):
        count = sum(len(items) for items in self.journal.queue().values())
        await self.broadcast({"type": "status", "data": {
            "status": {"exec_info": {"queue_remaining": count}}}})

    async def command(self, session_id, type_):
        await self.commands.put.aio({"type": type_}, partition=session_id)

    async def spawn(self, record, operation):
        target = record.get("gpu", self.session_gpu)
        # The prior job may still own a warm container. Return to the dispatcher
        # while it scales down so cancellation and status stay responsive.
        if operation != "generate" and target != "CPU":
            others = await gpu.pool_stats([*(w for device, w in self.workers.items() if device != target),
                                           *self.dedicated_workers])
            if any(s.num_total_runners or s.backlog for s in others):
                return
        backend = record.get("backend") if operation == "generate" else None
        upscaling = backend in flashvsr.NODE_TYPES
        if upscaling:
            # A job queued before a deployment runs on the currently deployed worker.
            target = record["gpu"] = flashvsr.MODEL_GPUS[backend]
        pools = {"music": self.music_workers, "stems": self.music_workers,
                 "voice": {**self.music_workers, "CPU": self.voice_cpu_worker},
                 "sdcpp": self.sdcpp_workers, "tela": self.tela_workers}
        dedicated = backend in pools or upscaling
        extra = {}
        if operation == "generate" and backend not in ("music", "stems", "voice", "sdcpp"):
            await self.volumes["input"].commit.aio()
            if not upscaling:
                await self.volumes["models"].reload.aio()
                root = Path(storage.MOUNTS["models"])
                extra["models_revision"] = await asyncio.to_thread(model_files.catalog_revision, root)
            if not dedicated and target != "CPU" and record.get("prefetch_candidates"):
                extra["prefetch_candidates"] = record["prefetch_candidates"]
        if dedicated:
            worker = self.upscale_workers.get(backend) if upscaling else pools[backend].get(target)
            if worker is None:
                await self.finish(record, {"status": "failed", "error": f"{backend} 専用ワーカー（{target}）が利用できません。"})
                return
        else:
            try:
                check_requirements(record.get("body"), record)
                for extension in self.plugins:
                    hook = getattr(extension, "before_dispatch", None)
                    if hook:
                        values = hook(record)
                        if set(values) & {"id", "operation", "environment", "body", "token", "mcp_guard", "models_revision", "prefetch_candidates", "allocation"}:
                            raise ValueError("Extension attempted to replace core worker fields")
                        extra.update(values)
            except ValueError as error:
                await self.finish(record, {"status": "failed", "error": str(error)})
                return
            worker = self.cpu_worker if target == "CPU" else self.workers[target]
        # Persist intent BEFORE spawn. A crash between spawn and call-id commit
        # leaves an unknown job, which recovery must never blindly resubmit.
        self.gpu_stats_expiry = 0
        if operation == "generate" and target != "CPU" and not record.get("mcp_guard", {}).get("routes"):
            extra["allocation"] = uuid.uuid4().hex
            record.update(allocation=extra["allocation"], submitted_at=time.time(), allocation_granted=False)
        record["status"] = "dispatching"
        await self.persist()
        if dedicated:
            spec = {"id": record["id"], "operation": "generate", "backend": backend,
                    backend: record["body"][backend], **extra}
        else:
            spec = {"id": record["id"], "operation": operation,
                    "environment": record["environment"]}
            for key in ("body", "token", "mcp_guard"):
                if key in record:
                    spec[key] = record[key]
            spec.update(extra)
        try:
            call = await worker.spawn.aio(spec)
        except Exception:
            if operation == "generate":
                record.update(status="unknown", error="実行ワーカーの呼び出し結果を確認できません。")
                await self.persist()
            raise
        record["call_id"] = call.object_id
        record["status"] = "running"
        await self.persist()

    async def read_result(self, record):
        try:
            return await storage.read_json(self.volumes["data"], "jobs/" + record["id"] + ".json")
        except FileNotFoundError:
            pass
        if not record.get("call_id"):
            if record.get("allocation_rejected"):
                return {"status": "failed", "error": "GPUワーカーの呼び出しを確認できず、生成開始前に割り当てを拒否しました。"}
            return None
        call = modal.FunctionCall.from_id(record["call_id"])
        try:
            return await call.get.aio(timeout=0)
        except modal.exception.FunctionTimeoutError as error:
            # This is a terminal worker failure, unlike a poll with no result yet.
            return {"status": "failed", "error": str(error)}
        except (TimeoutError, modal.exception.TimeoutError):
            return None
        except Exception as error:
            # FunctionCall failure is terminal; a network failure is not.
            if isinstance(error, modal.exception.RemoteError) or any(
                    frame.filename.startswith("<ta-") for frame in traceback.extract_tb(error.__traceback__)):
                return {"status": "failed", "error": str(error)}
            raise

    async def drain_events(self, record, *, all_pending=False):
        while True:
            events = await self.events.get_many.aio(100, block=False, partition=record["id"])
            for event in events:
                await self.relay_event(record, event)
            if not all_pending or len(events) < 100:
                break

    async def relay_event(self, record, event):
        """Relay worker progress while deferring output notifications until files are durable."""
        if event["type"] == "worker_phase":
            if event["phase"] == "saving" or (event["phase"] == "initializing" and not record.get("worker_phase")):
                record["worker_phase"] = event["phase"]
            return
        if event["type"] == "allocation_ready":
            token = event["allocation"]
            current = record.get("allocation") == token
            grant = current and record["status"] == "running"
            if grant:
                record["allocation_granted"] = True
                record.setdefault("worker_phase", "initializing")
                await self.persist()
            elif (current and record["status"] == "unknown" and not record.get("call_id")
                  and record.get("allocation_granted") is False):
                # No call ID to poll. Persist the pre-start failure before the worker exits.
                record["allocation_rejected"] = True
                await self.persist()
            await self.commands.put.aio("run" if grant else "stop", partition=token, partition_ttl=240)
            return
        for extension in self.plugins:
            hook = getattr(extension, "worker_event", None)
            if hook and await hook(record, event):
                return
        if event["type"] == "legacy_ready":
            record["url"] = event["url"]
            await self.persist()
        elif event["type"] in {"event", "preview"}:
            data = event.get("event", event.get("data"))
            client_id = record.get("body", {}).get("client_id")
            if event["type"] == "preview" and any(
                j["id"] != record["id"] and j["status"] == "running" and not waiting_for_gpu(j)
                and (not client_id or j.get("body", {}).get("client_id") == client_id)
                for j in self.journal.data["jobs"].values()
            ):
                # Unaddressed previews reach every socket. Give targeted previews priority.
                return
            for notification in job_progress.live_events(record, data):
                await self.broadcast(notification, client_id)

    async def finish(self, record, result):
        # A result can arrive while more than one dispatch batch remains queued.
        await self.drain_events(record, all_pending=True)
        for extension in self.plugins:
            hook = getattr(extension, "finished", None)
            if hook:
                try:
                    await hook(record)
                except Exception:
                    log.warning("Extension cleanup failed for %s", record["id"])
        async with self.output_lock:
            await self.volumes["output"].reload.aio()
        # The CPU worker publishes speaker files to the input volume. Make
        # the file visible to list_inputs and /view before publishing success.
        if (result.get("history") or {}).get("speaker_file"):
            from comfy_split import input_media
            async with input_media._lock:
                await self.volumes["input"].reload.aio()
        record.update({key: value for key, value in result.items()
                       if key in {"status", "error", "history", "seconds"}})
        record["finished_at"] = time.time()
        record["history"] = job_history(record)
        deferred = record.pop("deferred_events", [])
        record.pop("completed_nodes", None)
        await self.persist()
        self.cleanup_due = 0
        for notification in job_progress.finished_events(record, deferred):
            await self.broadcast(notification, record.get("body", {}).get("client_id"))
        await self.status()
        if record["status"] == "completed" and self.media_delivery:
            snapshot = {"id": record["id"], "status": record["status"], "history": record.get("history")}
            task = asyncio.create_task(self.deliver_outputs(snapshot))
            self.delivery_tasks.add(task)
            task.add_done_callback(self.delivery_tasks.discard)

    async def deliver_outputs(self, job):
        try:
            await media_delivery.deliver_job(self.media_delivery, Path(storage.MOUNTS["output"]), job, self.output_lock)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("Auto media delivery failed for %s", job.get("id"), exc_info=True)

    async def dispatch(self):
        while True:
            try:
                async with self.lock:
                    await self.reconcile_cpu_scaling()
                    session = self.journal.data["session"]
                    if session:
                        if session.get("status") == "queued":
                            await self.spawn(session, session["operation"])
                        await self.drain_events(session)
                        if session.get("call_id") or session.get("status") == "dispatching":
                            if session.get("operation") == "legacy" and not session.get("stopping"):
                                await self.command(session["id"], "heartbeat")
                            result = await self.read_result(session)
                            if result:
                                session["result"] = result
                                session["status"] = result["status"]
                                await self.persist()
                                if session["operation"] == "legacy":
                                    await self.end_legacy(result)
                    elif self.journal.data["mode"] == "split" and not self.journal.data["candidate"]:
                        await self.dispatch_jobs()
                    await self.cleanup_storage()
                await asyncio.sleep(0.5)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Dispatcher failed; preserving journal for recovery")
                await asyncio.sleep(2)

    async def dispatch_jobs(self):
        fallback = self.journal.data["gpu_fallback"]
        for job in list(self.journal.data["jobs"].values()):
            if job["status"] not in ACTIVE - {"queued"}:
                continue
            try:
                await self.drain_events(job)
                result = await self.read_result(job)
                if result and not (result.get("status") == "unknown" and job["status"] == "unknown"):
                    await self.finish(job, result)
                elif (waiting_for_gpu(job) and fallback["enabled"] and not job.get("gpu_switched")
                      and job.get("gpu", self.session_gpu) != fallback["gpu"]
                      and job.get("backend") not in ("music", "stems", "voice", "sdcpp") and job.get("backend") not in flashvsr.NODE_TYPES
                      and (job.get("backend") != "tela" or fallback["gpu"] in tela.allowed_gpus(job))
                      and time.time() - job["submitted_at"] >= 60 * fallback["minutes"]):
                    await self.switch_gpu(job, fallback["gpu"], "自動")
            except Exception:
                log.exception("Could not reconcile job %s; will retry", job["id"])
        while job := self.journal.next_job():
            if job["id"] in self._uncommitted_jobs:
                try:
                    await self.persist()
                except Exception:
                    log.exception("Could not commit queued job %s; will retry", job["id"])
                    break
            await self.spawn(job, "generate")
            await self.status()

    async def revoke_allocation(self, job):
        # Invalidate the grant before replacing or cancelling the Modal call.
        token = job.pop("allocation")
        call_id = job["call_id"]
        job["call_id"] = None
        await self.persist()
        try:
            await modal.FunctionCall.from_id(call_id).cancel.aio()
        except Exception:
            log.warning("Could not cancel superseded allocation for %s", job["id"], exc_info=True)
            await self.commands.put.aio("stop", partition=token, partition_ttl=240)

    async def switch_gpu(self, job, device, reason):
        previous = job.get("gpu", self.session_gpu)
        job.update(status="queued", gpu=device, gpu_switched=True,
                   gpu_reason=f"割り当て待ちのため{previous}から{reason}切り替え")
        await self.revoke_allocation(job)

    async def end_legacy(self, result):
        async with self.output_lock:
            await self.volumes["output"].reload.aio()
        await self.volumes["data"].reload.aio()
        for job_id, history in result.get("legacy_history", {}).items():
            if job_id not in self.journal.data["jobs"]:
                self.journal.data["jobs"][job_id] = {
                    "id": job_id, "number": history["prompt"][0],
                    "body": {"prompt": history["prompt"][2]}, "status": "completed",
                    "history": history, "created_at": time.time(), "finished_at": time.time(), "error": None}
        await self.cpu.start(self.journal.data["environment"], cpu=True)
        self.journal.data.update(mode="split", session=None)
        await self.persist()
        await self.broadcast({"type": "split_mode", "data": {"mode": "split"}})

    async def websocket(self, request):
        sid = request.query.get("clientId") or str(uuid.uuid4())
        socket = web.WebSocketResponse(compress=False, max_msg_size=0)
        await socket.prepare(request)
        self.sockets.setdefault(sid, set()).add(socket)
        if self.journal.data["candidate"] and self.journal.data["candidate"]["status"] == "editing":
            await self.attach_candidate(sid)
        count = sum(len(q) for q in self.journal.queue().values())
        await socket.send_json({"type": "status", "data": {
            "sid": sid, "status": {"exec_info": {"queue_remaining": count}}}})
        try:
            # Relay CPU custom-node events, while queue/status belongs to us.
            async with self.client.ws_connect(self.cpu.url + "/ws", params={"clientId": sid},
                                              compress=0) as upstream:
                async def receive():
                    async for message in upstream:
                        if message.type == WSMsgType.TEXT:
                            data = json.loads(message.data)
                            if data.get("type") != "status":
                                await socket.send_json(data)
                task = asyncio.create_task(receive())
                try:
                    async for message in socket:
                        if message.type == WSMsgType.TEXT:
                            await upstream.send_str(message.data)
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        finally:
            self.sockets[sid].discard(socket)
            if not self.sockets[sid]:
                self.sockets.pop(sid, None)
        return socket

    async def cancel(self, ids):
        for job_id in ids:
            job = self.journal.data["jobs"].get(job_id)
            if not job:
                continue
            if job["status"] == "queued" or waiting_for_gpu(job):
                waiting = waiting_for_gpu(job)
                job["status"] = "cancelled"
                job["finished_at"] = time.time()
                job["history"] = job_history(job)
                if waiting:
                    await self.revoke_allocation(job)
                    await self.finish(job, {"status": "cancelled"})
            elif job["status"] in {"dispatching", "running"}:
                await self.command(job_id, "interrupt")
        await self.persist()
        await self.status()

    async def mode(self, request):
        desired = (await request.json()).get("mode")
        async with self.lock:
            if desired == self.journal.data["mode"]:
                return web.json_response({"mode": desired})
            if desired not in {"split", "legacy"}:
                raise ValueError("Invalid mode")
            for extension in self.plugins:
                hook = getattr(extension, "before_mode", None)
                if hook:
                    hook(desired)
            if desired == "legacy":
                self.journal.assert_idle()
                await self.volumes["input"].commit.aio()
                await self.volumes["data"].commit.aio()
                await self.cpu.stop()
                session = {"id": str(uuid.uuid4()), "operation": "legacy", "status": "queued",
                           "environment": self.journal.data["environment"],
                           "token": secrets.token_urlsafe(32), "call_id": None}
                self.journal.data.update(mode="legacy", session=session)
                await self.persist()
            elif desired == "split":
                session = self.journal.data["session"]
                if not session or not session.get("url"):
                    raise ValueError("GPUの起動完了を待ってから切り替えてください。")
                async with self.client.get(session["url"] + "/queue", headers={
                    "Authorization": "Bearer " + session["token"]}) as response:
                    response.raise_for_status()
                    if any((await response.json()).values()):
                        raise ValueError("実行中または待機中の生成があります。")
                session["stopping"] = True
                await self.command(session["id"], "stop")
                await self.persist()
        return web.json_response({"mode": desired, "transitioning": True}, status=202)

    async def ensure_candidate(self, *, restore_image_browsing=False):
        """Ensure an editable candidate under the caller's lock, persisting preparation failures."""
        if restore_image_browsing and self.journal.data["candidate"]:
            raise ValueError("既存の環境更新を完了または破棄してから修復してください。")
        if not self.journal.data["candidate"]:
            self.journal.assert_idle()
            # Reserve before any subprocess/network operation can yield.
            self.journal.data["candidate"] = {"status": "creating", "version": None}
            try:
                await self.persist()
                await self.create_candidate(restore_image_browsing=restore_image_browsing)
            except Exception:
                candidate = self.journal.data["candidate"]
                candidate["status"] = "failed"
                if candidate["version"] is None:
                    self.journal.data["candidate"] = None
                await self.persist()
                raise
            self.journal.data["candidate"]["status"] = "editing"
            await self.persist()
            return
        candidate = self.journal.data["candidate"]
        if candidate["status"] != "editing":
            raise ValueError("環境更新処理中です。状態画面を確認してください。")
        await self.candidate.start(candidate["version"], cpu=True, manager=True)
        for sid in tuple(self.sockets):
            await self.attach_candidate(sid)

    async def create_candidate(self, *, restore_image_browsing=False):
        """Build and start the reserved candidate without depending on browser relays."""
        # The caller reserves a creating candidate before releasing the lock.
        # Copying a Volume and importing nodes can take minutes; MCP runs this
        # outside its request and the controller lock so reads stay responsive.
        candidate = self.journal.data["candidate"]
        options = {"restore_image_browsing": True} if restore_image_browsing else {}
        version = await asyncio.to_thread(create_environment, self.journal.data["environment"], **options)
        candidate["version"] = version
        await self.volumes["environment"].commit.aio()
        await self.candidate.start(version, cpu=True, manager=True)
        for sid in tuple(self.sockets):
            await self.attach_candidate(sid)

    async def close_candidate_relays(self):
        tasks = list(self.candidate_relays.values())
        self.candidate_relays.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def attach_candidate(self, sid):
        """Leave a failed browser connection available for a later relay retry."""
        if sid in self.candidate_relays and not self.candidate_relays[sid].done():
            return
        try:
            socket = await self.client.ws_connect(self.candidate.url + "/ws",
                                                  params={"clientId": sid}, compress=0)
        except (ClientError, OSError, asyncio.TimeoutError):
            log.warning("Could not attach browser relay to candidate; retry on reconnect", exc_info=True)
            return
        async def relay():
            try:
                async for message in socket:
                    if message.type == WSMsgType.TEXT:
                        event = json.loads(message.data)
                        if event.get("type") != "status":
                            await self.broadcast(event, sid)
            finally:
                await socket.close()
        self.candidate_relays[sid] = asyncio.create_task(relay())

    async def apply_environment(self, resume=False):
        candidate = self.journal.data["candidate"]
        try:
            # Manager may still have an installation queue executing.
            if not resume:
                queue = await manager_queue.read_queue(self.client, self.candidate.url, timeout=None)
                if manager_queue.busy(queue):
                    raise RuntimeError("Managerのインストール完了を待ってください。")
            version = candidate["version"]
            await self.close_candidate_relays()
            await self.candidate.stop()
            python = str(environment_path(version) / "venv/bin/python")
            check = await asyncio.create_subprocess_exec(python, "-m", "comfy_split.check_environment",
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            output, _ = await check.communicate()
            if check.returncode:
                raise RuntimeError(output.decode(errors="replace"))
            await self.candidate.start(version, cpu=True, manager=True)
            cpu_catalog = await self.candidate.catalog(self.client)
            await self.candidate.stop()
            await self.volumes["environment"].commit.aio()
            await self.volumes["models"].commit.aio()
            async with self.lock:
                if resume:
                    session = self.journal.data["session"]
                else:
                    session = {"id": str(uuid.uuid4()), "operation": "validate", "status": "queued",
                               "environment": version, "call_id": None}
                    self.journal.data["session"] = session
                    await self.persist()
            timeout_seconds = int(os.environ.get("SPLIT_VALIDATION_TIMEOUT", "3600"))
            deadline = time.time() + timeout_seconds
            while "result" not in session:
                if time.time() >= deadline:
                    await self.command(session["id"], "interrupt")
                    raise RuntimeError(f"GPU validation timed out after {timeout_seconds} seconds")
                await asyncio.sleep(0.5)
            result = session["result"]
            if result["status"] != "completed":
                raise RuntimeError(result.get("error", "GPU validation failed"))
            catalog = result["catalog"]
            catalog["cpu_nodes"] = cpu_catalog["nodes"]
            write_json(environment_path(version) / "catalog.json", catalog)
            write_json(environment_path(version) / "validated.json", {"at": time.time()})
            await self.volumes["environment"].commit.aio()
            await self.cpu.start(version, cpu=True)
            async with self.lock:
                from comfy_split.split_admin import settle_apply
                settle_apply(self, version, True)
                self.journal.data.update(environment=version, candidate=None, session=None)
                await self.persist()
                self.cleanup_due = 0
            await self.broadcast({"type": "split_environment", "data": {"status": "ready"}})
        except Exception as error:
            log.exception("Environment validation failed")
            async with self.lock:
                from comfy_split.split_admin import settle_apply
                settle_apply(self, candidate["version"], False)
                candidate["status"] = "failed"
                candidate["error"] = str(error)
                # Clear session to allow discard to proceed. Send interrupt command
                # to stop any running GPU validation before clearing the session.
                session = self.journal.data["session"]
                if session and session.get("operation") == "validate":
                    if session.get("call_id"):
                        await self.command(session["id"], "interrupt")
                    self.journal.data["session"] = None
                await self.persist()
            await self.cpu.start(self.journal.data["environment"], cpu=True)

    async def manager(self, request, path):
        """Proxy Manager requests, staging edits and rejecting restarts during preparation."""
        body = await request.read() if request.can_read_body else None
        if path.endswith("/snapshot/restore"):
            return web.json_response({"error": "Snapshot restore installs nodes outside the scanned Manager queue. Install the required nodes from the registry."}, status=409)
        if path.endswith("/queue/task") and body:
            task = json.loads(body)
            if task.get("kind") in {"update-comfyui", "update_comfyui"}:
                return web.json_response({"error": "ComfyUI本体の更新は再デプロイが必要です。"}, status=409)
        # ComfyUI core upgrades are deployments, not node-environment mutations.
        if "update_comfyui" in path or "comfyui/update" in path or "comfyui_switch_version" in path:
            return web.json_response({"error": "ComfyUI本体は固定バージョンです。再デプロイで更新します。"}, status=409)
        if path.endswith(("/reboot", "/restart")):
            async with self.lock:
                if self.prepare_task:
                    raise ValueError("候補環境の準備完了を待ってください。")
                if self.journal.data["candidate"]:
                    if self.apply_task and not self.apply_task.done():
                        return web.json_response({"status": "validating"}, status=202)
                    self.journal.data["candidate"]["status"] = "validating"
                    await self.persist()
                    self.apply_task = asyncio.create_task(self.apply_environment())
                else:
                    if self.journal.busy():
                        raise ValueError("生成中は再起動できません。")
                    await self.cpu.stop()
                    await self.cpu.start(self.journal.data["environment"], cpu=True)
            return web.json_response({"status": "restarting"}, status=202)
        # Manager has some GET mutations too; default unknown routes to staging.
        readonly = (request.method == "POST" and path.endswith((
            "/import_fail_info", "/import_fail_info_bulk"))) or (
            request.method == "GET" and any(path.endswith(suffix) for suffix in (
            "/getlist", "/getmappings", "/version", "/queue/status", "/notice",
            "/get_unresolved", "/get_installed", "/fetch_updates", "/installed",
            "/is_legacy_manager_ui", "/queue/history", "/queue/history_list",
            "/channel_url_list", "/db_mode", "/policy/update", "/get_current")))
        async with self.lock:
            if not readonly:
                await self.ensure_candidate()
                await self.pin_cpu(True)
            candidate = self.journal.data["candidate"]
            if candidate and candidate["status"] == "editing":
                await self.candidate.start(candidate["version"], cpu=True, manager=True)
                origin = self.candidate.url
            else:
                origin = self.cpu.url
            return await proxy(request, self.client, origin, body=body)

    @staticmethod
    def receipt(job):
        return {"prompt_id": job["id"], "number": job["number"], "node_errors": {},
                **{k: job[k] for k in ("gpu", "gpu_reason", "backend") if k in job}}

    async def existing_submission(self, key, submission, digest):
        for row in self.journal.data.get("mcp_reviews", {}).values():
            if row.get("key") == key:
                raise ValueError("request_id was already used with different content.")
        for existing in (*self.journal.data["jobs"].values(), *self.journal.data["retired_jobs"].values()):
            if existing.get("request_id") == key:
                previous = existing.get("mcp_digest") or existing.get("body_digest") or body_digest(existing.get("body"))
                valid_digests = {digest}
                if submission["backend"] == "relayvsr":
                    # Receipts issued before the L40S switch include the old GPU in their digest.
                    valid_digests.add(body_digest({**submission, "gpu": "RTX-PRO-6000"}))
                if previous not in valid_digests:
                    raise ValueError("request_id was already used with different content.")
                if existing["id"] in self._uncommitted_jobs:
                    await self.persist()
                return web.json_response(self.receipt(existing))
        return None

    async def check_submission_models(self, backend, arguments):
        starting = self.starting
        try:
            await self.volumes["models"].reload.aio()
            reloaded = True
        except RuntimeError as exc:
            if not starting or "there are open files preventing the operation" not in str(exc):
                raise
            reloaded = False

        # Audio workers reload and check the same package again before inference.
        # Tela and sd.cpp need a fresh mount for their combined model/input checks.
        if backend in ("voice", "stems", "music"):
            root = Path(storage.MOUNTS["models"])
            try:
                if backend == "voice":
                    voice.package(arguments, root)
                elif backend == "stems":
                    stems.package(arguments["model"], root)
                else:
                    music.package(arguments["model"], root)
                return None
            except ValueError:
                if reloaded:
                    raise
        if not reloaded:
            return web.json_response(
                {"error": f"Cannot verify the {backend} model yet. Retry with the same request_id."},
                status=503, headers={"Retry-After": "2"},
            )

    def prepare_prompt(self, body):
        for extension in self.plugins:
            body = extension.prepare(body)
        check_requirements(body)
        workflow_scan.inspect_graph(body.get("prompt"))
        return body

    async def select_gpu(self, requested, graph, definitions):
        """Reuse a running GPU for immediate speed-priority API/I/O admissions."""
        selection = gpu.select_gpu(requested, graph, definitions)
        if requested != "auto-speed" or selection["gpu"] not in {"CPU", "L4"}:
            return selection
        try:
            stats = await gpu.pool_stats(self.workers.values())
        except Exception:
            log.warning("Could not check for a warm GPU; using graph selection", exc_info=True)
            return selection
        running = [device for device, stat in zip(self.workers, stats) if stat.num_total_runners]
        if len(running) == 1 and running[0] in gpu.WORKERS:
            reason = "速度優先：起動済みGPUで外部API・素材入出力を実行"
            if selection["gpu"] == "L4":
                reason += "。" + selection["gpu_reason"]
            return {"gpu": running[0], "gpu_reason": reason}
        return selection

    def admit_prompt(self, body, request_id, selection=None, *, graph=None):
        existing = request_id and any(
            j.get("request_id") == request_id
            for j in (*self.journal.data["jobs"].values(), *self.journal.data["retired_jobs"].values())
        )
        admissions = [(ext, ext.admit(body, existing)) for ext in self.plugins if hasattr(ext, "admit")]
        if selection and not existing and selection["gpu"] != "CPU" and self.cpu.prefetch_sources:
            candidates = prefetch.graph_candidates(body["prompt"] if graph is None else graph, self.cpu.prefetch_sources)
            if candidates:
                selection = {**selection, "prefetch_candidates": candidates}
        job = self.journal.enqueue(body, request_id)
        if selection and not existing:
            job.update(selection)
        for ext, admission in admissions:
            ext.accepted(job, admission)
        return job

    async def commit_prompt(self):
        await self.volumes["input"].commit.aio()
        await self.persist()

    async def handle(self, request):
        """Route CPU control requests and reject candidate discard during preparation."""
        path = api_path(request.path)
        try:
            if path.startswith("/_remote_mcp/review/"):
                from comfy_split.mcp_approvals import review
                return await review(self, request, path)
            if path.startswith("/_split/"):
                raise web.HTTPNotFound()
            if reserved_route(path):
                for extension in self.plugins:
                    response = await extension.handle(request, path)
                    if response is not None:
                        return response
                raise web.HTTPNotFound()
            if path == "/view" and request.query.get("type") == "temp":
                # Previously persisted temp references remain readable after the
                # normal ComfyUI startup cleanup has been restored.
                root = (storage.TEMP_ARCHIVE / "temp").resolve()
                file = (root / request.query.get("subfolder", "") / request.query.get("filename", "")).resolve()
                if not file.is_relative_to(root):
                    raise web.HTTPForbidden()
                if file.is_file():
                    return web.FileResponse(file)
            if path in {"/split/status", "/modal-control/v1/status"}:
                data = self.journal.data
                return web.json_response({"api_version": 1, "mode": data["mode"], "environment": data["environment"],
                    "dependencies": getattr(self.cpu, "dependencies", {}),
                    "gpu": await self.gpu_status(),
                    "gpu_fallback": data["gpu_fallback"],
                    "waiting_for_gpu": [{"id": j["id"], "gpu": j.get("gpu", self.session_gpu),
                        "wait_seconds": max(0, int(time.time() - j["submitted_at"]))}
                        for j in data["jobs"].values() if waiting_for_gpu(j)],
                    "candidate": data["candidate"], "busy": self.journal.busy(),
                    "can_pause_ui": data["mode"] == "split" and not self.cpu_pinned and not self.background_work(),
                    "transitioning": bool(data["session"] and (
                        not data["session"].get("url") or data["session"].get("stopping"))),
                    "unknown_jobs": [j["id"] for j in data["jobs"].values() if j["status"] == "unknown"]})
            if path == "/split/gpu-fallback" and request.method == "POST":
                settings = await request.json()
                if (not isinstance(settings, dict) or set(settings) != {"enabled", "minutes", "gpu"}
                    or type(settings["enabled"]) is not bool or type(settings["minutes"]) is not int
                    or not 1 <= settings["minutes"] <= 60 or settings["gpu"] not in tuple(gpu.WORKERS)):
                    return web.json_response({"error": "有効・無効、待ち時間（1〜60分）、代替GPUを指定してください。"}, status=400)
                async with self.lock:
                    self.journal.data["gpu_fallback"] = settings
                    await self.persist()
                return web.json_response(settings)
            if path.startswith("/split/jobs/") and path.endswith("/gpu") and request.method == "POST":
                body = await request.json()
                device = body.get("gpu") if isinstance(body, dict) else None
                if device not in tuple(gpu.WORKERS):
                    return web.json_response({"error": "切り替え先のGPUを指定してください。"}, status=400)
                async with self.lock:
                    job = self.journal.data["jobs"].get(path.removeprefix("/split/jobs/").removesuffix("/gpu"))
                    if not job or not waiting_for_gpu(job) or device == job.get("gpu", self.session_gpu):
                        return web.json_response({"error": "割り当て待ちのジョブに別のGPUを指定してください。"}, status=409)
                    if job.get("backend") in flashvsr.NODE_TYPES:
                        device = job.get("gpu", flashvsr.MODEL_GPUS[job["backend"]])
                        return web.json_response({"error": f"このアップスケールモデルは {device} 専用です。"}, status=409)
                    if job.get("backend") == "sdcpp" and device not in sdcpp.WORKERS:
                        return web.json_response({"error": "stable-diffusion.cpp は L40S と RTX PRO 6000 に対応しています。"}, status=409)
                    if job.get("backend") in ("music", "stems", "voice") and device not in music.GPUS:
                        return web.json_response({"error": "audio.cpp は L4 と L40S に対応しています。"}, status=409)
                    if job.get("backend") == "tela" and device not in tela.allowed_gpus(job):
                        return web.json_response({"error": f"このTelaジョブは{device}に切り替えられません。"}, status=409)
                    await self.switch_gpu(job, device, "手動")
                    return web.json_response({"prompt_id": job["id"], "gpu": device})
            if path == "/split/mode" and request.method == "POST":
                return await self.mode(request)
            if path == "/split/environment/discard" and request.method == "POST":
                async with self.lock:
                    if self.prepare_task or self.journal.data["session"] or (self.apply_task and not self.apply_task.done()):
                        raise ValueError("更新処理の完了を待ってください。")
                    await self.close_candidate_relays()
                    await self.candidate.stop()
                    self.journal.data["candidate"] = None
                    await self.persist()
                    self.cleanup_due = 0
                return web.json_response({"status": "discarded"})
            if path == "/split/environment/apply" and request.method == "POST":
                async with self.lock:
                    await self.ensure_candidate()
                return await self.manager(request, "/manager/reboot")
            if path == "/split/environment/repair-image-browsing" and request.method == "POST":
                async with self.lock:
                    await self.ensure_candidate(restore_image_browsing=True)
                return await self.manager(request, "/manager/reboot")
            if path == "/_remote_mcp/submit":
                from comfy_split.remote_mcp import authorize
                from comfy_split.mcp_approvals import MAX_BODY, submit
                authorize(request, self.journal.data["mode"])
                key = request.headers.get("Idempotency-Key")
                if not key or len(key) > 160:
                    raise ValueError("MCP submission requires a bounded idempotency key.")
                body = await request.clone(client_max_size=MAX_BODY + 1).json()
                async with self.lock:
                    authorize(request, self.journal.data["mode"])
                    return await submit(self, body, key)
            if path == "/_remote_mcp/studio":
                from comfy_split.studio import handle
                return await handle(self, request)
            if path in voice.ROUTES or path in {"/_remote_mcp/h3", "/_remote_mcp/magi2", "/_remote_mcp/ideogram", "/_remote_mcp/upscale_video", "/_remote_mcp/music",
                        "/_remote_mcp/stems", "/_remote_mcp/sdcpp"}:
                from comfy_split.remote_mcp import authorize
                from comfy_split.mcp_approvals import MAX_BODY
                authorize(request, self.journal.data["mode"])
                key = request.headers.get("Idempotency-Key")
                if not key or len(key) > 160:
                    raise ValueError("MCP submission requires a bounded idempotency key.")
                body = await request.clone(client_max_size=MAX_BODY + 1).json()
                async with self.lock:
                    authorize(request, self.journal.data["mode"])
                    if path in voice.ROUTES:
                        backend, node_type = "voice", voice.NODE
                        arguments, selected_gpu, gpu_reason = voice.normalize_request(voice.ROUTES[path], body)
                    elif path.endswith("/sdcpp"):
                        backend, node_type = "sdcpp", sdcpp.NODE
                        arguments, selected_gpu, gpu_reason = sdcpp.normalize_request(body)
                    elif path.endswith("/music"):
                        backend, node_type = "music", music.NODE
                        arguments, selected_gpu, gpu_reason = music.normalize_request(body)
                    elif path.endswith("/stems"):
                        backend, node_type = "stems", stems.NODE
                        arguments, selected_gpu, gpu_reason = stems.normalize_request(body)
                    elif model := tela.CLI_MODELS.get(path.rsplit("/", 1)[-1]):
                        backend, node_type = "tela", model.NODE
                        arguments, selected_gpu, gpu_reason = model.normalize_request(body)
                    elif path.endswith("/h3"):
                        backend, node_type = "tela", tela.TELA_NODE_TYPE
                        arguments, selected_gpu, gpu_reason = tela.normalize_request(body)
                    else:
                        backend, arguments = flashvsr.normalize_request(body)
                        x4 = arguments.get("scale") == 4
                        node_type = "RelayVSRVideo4x" if x4 else flashvsr.NODE_TYPES[backend]
                        name = "RelayVSR X4" if x4 else flashvsr.MODEL_NAMES[backend]
                        selected_gpu, gpu_reason = flashvsr.MODEL_GPUS[backend], f"{name} 専用 GPU"
                    submission = {"backend": backend, "gpu": selected_gpu, backend: arguments}
                    digest = body_digest(submission)
                    probe_media = backend == "tela" and (
                        any(k in arguments for k in ("audio_window", "dub", "extend"))
                        or (arguments["mode"] in tela.CLI_MODELS
                            and any(arguments.get(k) for k in ("refs", "canvas", "mask")))
                    )
                    if probe_media or backend in ("stems", "voice"):
                        if (receipt := await self.existing_submission(key, submission, digest)) is not None:
                            return receipt
                    if backend in ("stems", "voice"):
                        if (retry := await self.check_submission_models(backend, arguments)) is not None:
                            return retry

                checked_media = None
                if probe_media:
                    checked_media = await tela.check_uploaded_media(arguments, self.volumes["input"])
                elif backend == "stems":
                    prepared = await stems.prepare(self, arguments)
                elif backend == "voice":
                    from comfy_split import input_media
                    async with input_media._lock:
                        await self.volumes["input"].reload.aio()
                        prepared = await voice.prepare_inputs(arguments, self.volumes["output"], self.output_lock)

                async with self.lock:
                    authorize(request, self.journal.data["mode"])
                    # Another submission can win the same key during the media check.
                    if (receipt := await self.existing_submission(key, submission, digest)) is not None:
                        return receipt
                    # Allow an identical retry to return a pre-existing SeedVR2 receipt.
                    if backend == "seedvr2":
                        raise ValueError("SeedVR2 3B の新規受付は終了しました。RelayVSR X2（relayvsr）を選んでください。")
                    if backend in ("music", "tela", "sdcpp"):
                        if (retry := await self.check_submission_models(backend, arguments)) is not None:
                            return retry
                    from comfy_split import input_media
                    if backend in ("stems", "voice"):
                        worker_args = prepared
                    elif backend == "music":
                        if arguments["seed"] == -1:
                            arguments["seed"] = secrets.randbelow(2**32)
                        worker_args = arguments
                    elif backend in flashvsr.NODE_TYPES and "source_prompt_id" in arguments:
                        source = arguments["source_prompt_id"]
                        jobs = self.journal.data["jobs"]
                        if source not in jobs:
                            from comfy_split.studio import archived
                            jobs = {source: archived(self.journal.path.parent, source)}
                        worker_args = flashvsr.resolve_output(arguments, jobs)
                    else:
                        if backend in ("tela", "sdcpp") and "resume_from" in arguments:
                            await self.volumes["data"].reload.aio()
                        async with input_media._lock:
                            await self.volumes["input"].reload.aio()
                            input_root = Path(storage.MOUNTS["input"])
                            if backend in ("tela", "sdcpp"):
                                verify = tela.verify_request_files if backend == "tela" else sdcpp.verify_request_files
                                await asyncio.to_thread(verify, arguments,
                                                        models_root=Path(storage.MOUNTS["models"]), input_root=input_root)
                                if checked_media:
                                    await asyncio.to_thread(tela.verify_media_versions, input_root, checked_media)
                                if arguments["seed"] == -1:
                                    arguments["seed"] = secrets.randbelow(0xFFFFFFFF) + 1
                                worker_args = arguments
                            else:
                                require_existing_file(input_root, arguments["filename"], "video")
                                worker_args = {"volume": "input", **arguments}
                            await self.volumes["input"].commit.aio()
                    prompt_body = {
                        "prompt": {"1": {"class_type": node_type, "inputs": arguments}},
                        "client_id": "remote-mcp",
                        backend: worker_args,
                    }
                    job = self.journal.enqueue(prompt_body, key)
                    job.update(gpu=selected_gpu, gpu_reason=gpu_reason, backend=backend, mcp_digest=digest)
                    self._uncommitted_jobs.add(job["id"])
                    await self.persist()
                await self.status()
                return web.json_response(self.receipt(job))
            if path == "/_remote_mcp/operations":
                from comfy_split.remote_mcp import operations
                return await operations(self, request)
            if path == "/_remote_mcp/call":
                from comfy_split.remote_mcp import call
                return await call(request, mode=self.journal.data["mode"])
            if path in {"/_remote_mcp/media", "/_remote_mcp/cancel", "/_remote_mcp/progress"}:
                from comfy_split.remote_mcp import authorize
                authorize(request, self.journal.data["mode"])
                if path.endswith("/media"):
                    from comfy_split.input_media import handle
                    return await handle(request, self.volumes["input"])
                body = await request.json()
                if not isinstance(body, dict) or not isinstance(body.get("prompt_id"), str):
                    raise web.HTTPBadRequest(text="Expected a prompt_id")
                job_id = str(uuid.UUID(body["prompt_id"]))
                if path.endswith("/progress"):
                    job = self.journal.data["jobs"].get(job_id) or self.journal.data["retired_jobs"].get(job_id)
                    if job is None:
                        return web.json_response({"prompt_id": job_id, "status": "not_found"}, status=404)
                    return web.json_response(job_progress.snapshot(job))
                async with self.lock:
                    job = self.journal.data["jobs"].get(job_id) or self.journal.data["retired_jobs"].get(job_id)
                    if job is None:
                        return web.json_response({"prompt_id": job_id, "status": "not_found"}, status=404)
                    if job["status"] == "queued" or waiting_for_gpu(job):
                        await self.cancel([job_id])
                    elif job["status"] in {"dispatching", "running"}:
                        if not job.get("cancel_requested"):
                            await self.command(job_id, "interrupt")
                            job["cancel_requested"] = True
                            await self.persist()
                        return web.json_response({"prompt_id": job_id, "status": "cancel_requested"})
                    return web.json_response({"prompt_id": job_id, "status": job["status"]})
            inspected_body = None
            missing = []
            if request.method == "POST" and path.startswith("/userdata/"):
                name = path.removeprefix("/userdata/")
                if any(part in {"", ".", ".."} for part in name.split("/")):
                    raise ValueError("Invalid user data path")
                raw_name = api_path(request.rel_url.raw_path).removeprefix("/userdata/")
                if "/move/" in raw_name:
                    source, dest = map(unquote, raw_name.split("/move/", 1))
                    if (dest.startswith("workflows/") and dest.lower().endswith(".json")
                            and not (source.startswith("workflows/") and source.lower().endswith(".json"))):
                        raise ValueError("Save the JSON into the workflow library to scan it before importing")
                elif name.startswith("workflows/") and name.lower().endswith(".json"):
                    inspected_body = await request.read()
                    types, subgraphs = workflow_scan.inspect_graph(json.loads(inspected_body), editor=True)
                    if types and self.journal.data["mode"] == "split":
                        query = {t: {"class_type": t} for t in types}
                        try:
                            defs = json.loads((await self.objects("/object_info", graph=query)).body)
                        except (ClientError, asyncio.TimeoutError):
                            return web.json_response({"error": "ノード定義を取得できません。保存を再試行してください。"},
                                                     status=503, headers={"Retry-After": "2"})
                        workflow_scan.check_declared_inputs(types, defs)
                        missing = sorted(types - defs.keys() - subgraphs - workflow_scan.EDITOR_NODES)
            if self.journal.data["mode"] == "legacy":
                if request.headers.get("X-Modal-Execution-Mode") == "split":
                    return web.json_response({"error": "This client requires split mode."}, status=409)
                session = self.journal.data["session"]
                if not session or not session.get("url") or session.get("stopping"):
                    return web.json_response({"error": "GPUの起動・モード切替中です。"}, status=503,
                                             headers={"Retry-After": "2"})
                if path == "/extensions":
                    return await self.extensions(session["url"], session["token"])
                if path == "/prompt" and request.method == "POST":
                    inspected_body = await request.read()
                    body = json.loads(inspected_body)
                    if not isinstance(body, dict):
                        raise ValueError("Prompt body must be an object")
                    workflow_scan.inspect_graph(body.get("prompt"))
                return await proxy(request, self.client, session["url"], session["token"], body=inspected_body)
            if path == "/ws":
                return await self.websocket(request)
            if path == "/extensions":
                return await self.extensions(self.cpu.url)
            if path.startswith("/object_info"):
                if not self.journal.data["candidate"]:
                    await self.volumes["models"].reload.aio()
                return await self.objects(path)
            if path.startswith("/models") and not self.journal.data["candidate"]:
                await self.volumes["models"].reload.aio()
            if path.startswith("/extensions/"):
                response = await self.extension_file(path)
                if response is not None:
                    return response
            if path == "/prompt" and request.method == "POST":
                body = await request.json()
                async with self.lock:
                    # Mode may have changed while the request body was being read.
                    if self.journal.data["mode"] != "split":
                        raise ValueError("This client requires split mode.")
                    request_id = request.headers.get("Idempotency-Key")
                    # Older MCP Workers must fail closed during an independent rollout.
                    if request.headers.get("X-Modal-Execution-Mode") == "split" and (
                        (request_id or "").startswith("remote-mcp:")
                        or (
                            isinstance(body, dict)
                            and body.get("client_id") in {"comfyui-mcp", "remote-mcp"}
                        )
                    ):
                        raise ValueError(
                            "Update the Worker to submit through the MCP approval endpoint."
                        )
                    if not isinstance(body, dict):
                        raise ValueError("Prompt body must be an object")
                    saved_gpu = request.cookies.get("split_gpu", "auto")
                    requested = gpu.request_gpu(body.pop("gpu", saved_gpu if saved_gpu in gpu.CHOICES and saved_gpu != "CPU" else "auto"))
                    if requested == "CPU":
                        raise ValueError("CPU試行はMCPのenqueue_workflowで指定してください。")
                    body = self.prepare_prompt(body)
                    graph = body.get("prompt")
                    if not isinstance(graph, dict) or not graph:
                        raise ValueError("prompt must be a non-empty object")
                    try:
                        definitions = json.loads((await self.objects("/object_info", graph=graph)).body)
                    except (ClientError, asyncio.TimeoutError):
                        return web.json_response({"error": "ノード定義を取得できません。CPUの準備完了後に再試行してください。"},
                                                 status=503, headers={"Retry-After": "2"})
                    node_types = {node["class_type"] for node in graph.values()}
                    workflow_scan.check_declared_inputs(node_types, definitions)
                    missing = sorted(node_types - definitions.keys())
                    if missing:
                        raise ValueError("不足ノード: " + ", ".join(missing))
                    graph = mcp_policy.executable_graph(graph, definitions, body.get("partial_execution_targets"))
                    if requested != "auto":
                        body["gpu"] = requested
                    selection = await self.select_gpu(requested, graph, definitions)
                    job = self.admit_prompt(body, request_id, selection, graph=graph)
                    await self.commit_prompt()
                await self.status()
                return web.json_response(self.receipt(job))
            for extension in self.plugins:
                response = await extension.handle(request, path)
                if response is not None:
                    return response
            if (path == "/jobs" or path.startswith("/jobs/")) and request.method == "GET":
                async with self.client.post(self.cpu.url + "/_split/jobs", json={
                    "queue": self.journal.queue(), "history": self.journal.history(),
                    "query": dict(request.query),
                    "job_id": path.split("/")[2] if path.startswith("/jobs/") else None,
                }) as response:
                    return web.Response(body=await response.read(), status=response.status,
                                        content_type="application/json")
            if path in ("/queue", "/prompt") and request.method == "GET":
                queue = self.journal.queue()
                return web.json_response(queue if path == "/queue" else {
                    "exec_info": {"queue_remaining": sum(len(v) for v in queue.values())}})
            if path == "/queue" and request.method == "POST":
                body = await request.json()
                async with self.lock:
                    ids = [j["id"] for j in self.journal.data["jobs"].values() if j["status"] == "queued"] if body.get("clear") else body.get("delete", [])
                    await self.cancel(ids)
                return web.json_response({})
            if path == "/interrupt" and request.method == "POST":
                body = await request.json() if request.can_read_body else {}
                async with self.lock:
                    ids = [body["prompt_id"]] if body.get("prompt_id") else [
                        j["id"] for j in self.journal.data["jobs"].values() if j["status"] == "running"]
                    if len(ids) > 1:
                        return web.json_response({"error": "実行中のジョブを選んで中断してください。"}, status=409)
                    await self.cancel(ids)
                return web.json_response({})
            if path.startswith("/jobs/") and path != "/jobs/cancel" and path.endswith("/cancel") and request.method == "POST":
                async with self.lock:
                    await self.cancel([path.split("/")[2]])
                return web.json_response({"cancelled": True})
            if path == "/jobs/cancel" and request.method == "POST":
                async with self.lock:
                    await self.cancel((await request.json()).get("job_ids", []))
                return web.json_response({"cancelled": True})
            if path.startswith("/history"):
                if request.method == "GET":
                    history = self.journal.history()
                    if path != "/history":
                        key = path.rsplit("/", 1)[-1]
                        history = {key: history[key]} if key in history else {}
                    return web.json_response(history)
                body = await request.json()
                async with self.lock:
                    archive = []
                    for key, job in self.journal.data["jobs"].items():
                        if job["status"] not in ACTIVE and (body.get("clear") or key in body.get("delete", [])):
                            if job.get("backend") and job["status"] == "completed":
                                archive.append(key)
                            else:
                                job["history"] = None
                    self.journal.retire(archive)
                    await self.persist()
                return web.json_response({})
            if path == "/free":
                # Never wake a GPU just to free its memory.
                return web.json_response({})
            if manager_path(path):
                return await self.manager(request, path)
            # CPU APIs cannot cause GPU activation. Unknown custom endpoints stay
            # local and can return unsupported, rather than triggering inference.
            async def commit_files():
                await asyncio.to_thread(self.cpu.archive_temp, legacy_paths=True)
                for name in ("input", "data", "output"):
                    await self.volumes[name].commit.aio()
            return await proxy(request, self.client, self.cpu.url, body=inspected_body,
                response_headers={"X-Split-Missing-Nodes": json.dumps([t[:64] for t in missing[:8]])} if missing else None,
                before_response=commit_files if request.method in {"POST", "PUT", "DELETE"} else None)
        except (ValueError, TypeError, RecursionError) as error:
            return web.json_response({"error": str(error)}, status=409)

    async def objects(self, path, *, graph=None):
        # Admission needs only the graph's definitions. Keep them live, without
        # enumerating every unrelated node's dynamic model/file choices.
        names = {node["class_type"] for node in graph.values()
                 if isinstance(node, dict) and isinstance(node.get("class_type"), str)} if isinstance(graph, dict) else None
        paths = ["/object_info/" + quote(name, safe="") for name in names] if names is not None else ["/object_info"]
        objects = {}
        for node_path in paths:
            async with self.client.get(self.cpu.url + node_path) as response:
                response.raise_for_status()
                objects.update(await response.json())
        catalog_path = environment_path(self.journal.data["environment"]) / "catalog.json"
        if catalog_path.exists():
            catalog = json.loads(catalog_path.read_text())
            # Managed packs are CPU-importable and always use live definitions.
            # Old GPU catalogs must not resurrect removed or disabled node IDs.
            catalog["objects"] = {name: definition for name, definition in catalog["objects"].items()
                                  if (names is None or name in names) and not node_packs.is_managed_node(definition)}
            # Live CPU definitions take precedence so model/file choices stay fresh.
            for name, sections in catalog.get("choice_sources", {}).items():
                if name in objects or name not in catalog["objects"]:
                    continue
                for section, fields in sections.items():
                    for field, folder in fields.items():
                        async with self.client.get(self.cpu.url + "/models/" + folder) as response:
                            if response.status == 200:
                                catalog["objects"][name]["input"][section][field][0] = await response.json()
            if names is not None:
                # Only admission consumes this marker; GPU catalog entries are
                # useful for graph validation but do not prove a CPU import.
                catalog["objects"] = {name: {**definition, "_split_cpu_imported": False}
                                      for name, definition in catalog["objects"].items()}
            objects = dict(catalog["objects"], **objects)
        if path != "/object_info":
            name = path.rsplit("/", 1)[-1]
            objects = {name: objects[name]} if name in objects else {}
        return web.json_response(objects)

    async def extensions(self, origin, token=None):
        headers = {"Authorization": "Bearer " + token} if token else {}
        async with self.client.get(origin + "/extensions", headers=headers) as response:
            response.raise_for_status()
            items = await response.json()
        catalog_path = environment_path(self.journal.data["environment"]) / "catalog.json"
        if catalog_path.exists():
            for name, root in json.loads(catalog_path.read_text())["extensions"].items():
                directory = self.extension_root(root)
                if directory:
                    items.extend("/extensions/" + quote(name, safe="") + "/" + p.relative_to(directory).as_posix()
                                 for p in directory.rglob("*.js"))
        return web.json_response(list(dict.fromkeys(items)))

    def extension_root(self, root):
        # Catalog GPU paths are resolved to the immutable environment, not trusted
        # as arbitrary files accessible to a browser.
        value = str(root)
        marker = "/custom_nodes/"
        if marker not in value:
            return None
        base = environment_path(self.journal.data["environment"]) / "comfy/custom_nodes"
        resolved = (base / value.split(marker, 1)[1]).resolve()
        return resolved if resolved.is_relative_to(base.resolve()) else None

    async def extension_file(self, path):
        parts = path.split("/", 3)
        catalog_path = environment_path(self.journal.data["environment"]) / "catalog.json"
        if len(parts) != 4 or not catalog_path.exists():
            return None
        root = json.loads(catalog_path.read_text())["extensions"].get(parts[2])
        directory = self.extension_root(root) if root else None
        if not directory:
            return None
        file = (directory / parts[3]).resolve()
        if not file.is_relative_to(directory) or not file.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(file)


def application(controller):
    from comfy_split.startup import StartupGate
    from comfy_split.gateway_access import boundary, ENV

    startup = StartupGate(controller)
    app = web.Application(client_max_size=1024 ** 3, middlewares=[boundary(os.getenv(ENV, ""))])
    app.router.add_route("*", "/{path:.*}", startup.handle)
    app.on_startup.append(startup.start)
    app.on_cleanup.append(startup.close)
    return app


def make_controller(volumes=None, *, warmed_cpu=None):
    names = json.loads(os.environ["SPLIT_VOLUMES"])
    volumes = volumes or {key: modal.Volume.from_name(name) for key, name in names.items()}
    app_name = os.environ["SPLIT_APP"]
    session_gpu = os.environ.get("SPLIT_SESSION_GPU", gpu.DEFAULT)
    workers = gpu.deployed_workers(app_name, session_gpu)
    return Controller(workers.pop(session_gpu),
        modal.Queue.from_name(app_name + "-events", create_if_missing=True),
        modal.Queue.from_name(app_name + "-commands", create_if_missing=True), volumes,
        ui_function=modal.Function.from_name(app_name, "ui"), warmed_cpu=warmed_cpu,
        other_workers=workers, cpu_worker=modal.Function.from_name(app_name, "cpu_worker"),
        tela_workers=tela.deployed_workers(app_name),
        sdcpp_workers={key: modal.Function.from_name(app_name, name) for key, name in sdcpp.WORKERS.items()},
        voice_cpu_worker=modal.Function.from_name(app_name, "voice_worker_cpu"),
        music_workers={key: modal.Function.from_name(app_name, "music_worker_" + key.lower()) for key in music.GPUS},
        upscale_workers={model: modal.Function.from_name(app_name, model + "_worker") for model in flashvsr.ACTIVE_MODELS})


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    web.run_app(application(make_controller()), host="0.0.0.0", port=8000)
