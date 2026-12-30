import hashlib
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from comfy_split import storage, worker
from comfy_split.gateway import Controller
from comfy_split.state import Journal
from tests.split.support import remote_mock


class Volume:
    """Filesystem-backed control-plane API; tracks commit/delete ordering."""
    def __init__(self, root, events):
        self.root, self.events = root, events
        self.root.mkdir(parents=True, exist_ok=True)
        self.commit = SimpleNamespace(aio=AsyncMock(side_effect=lambda: events.append("commit")))
        self.reload = SimpleNamespace(aio=AsyncMock())
        self.read_file = SimpleNamespace(aio=self.read)
        self.iterdir = SimpleNamespace(aio=self.list)
        self.remove_file = SimpleNamespace(aio=self.remove)

    async def read(self, name):
        yield (self.root / name.lstrip("/")).read_bytes()

    async def list(self, name, recursive=True):
        root = self.root / name.lstrip("/")
        if not root.exists():
            raise FileNotFoundError(name)
        for path in root.rglob("*") if recursive else root.iterdir():
            yield SimpleNamespace(path=path.relative_to(self.root).as_posix(),
                                  mtime=path.stat().st_mtime, size=path.stat().st_size,
                                  type=3 if path.is_symlink() else 2 if path.is_dir() else 1)

    async def remove(self, name, recursive=False):
        self.events.append("delete:" + name)
        path = self.root / name.lstrip("/")
        if path.is_dir() and not path.is_symlink():
            if not recursive:
                raise IsADirectoryError(name)
            shutil.rmtree(path)
        else:
            path.unlink()


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.now = 2_000_000
        self.old = self.now - storage.HISTORY_SECONDS
        self.data = {"environment": "env-active", "candidate": {"version": "env-candidate"},
                     "session": None, "jobs": {
                         "old": {"status": "completed", "finished_at": self.old},
                         "recent": {"status": "completed", "finished_at": self.old + 1},
                         "undated": {"status": "cancelled"}}}

    def plan(self, receipts=(), temporary=()):
        return storage.cleanup_plan(self.data, ["base", "env-active", "env-candidate", "env-old", "unowned"],
                                    receipts, temporary, now=self.now)

    def test_completion_age_and_environment_ownership(self):
        plan = self.plan()
        self.assertEqual(plan["expired_jobs"], ["old"])
        self.assertEqual(plan["environments"], ["env-old"])
        for status in ("queued", "dispatching", "running", "unknown"):
            self.data["jobs"]["old"].update(status=status, environment="env-old")
            self.assertEqual(self.plan()["expired_jobs"], [])
            self.assertEqual(self.plan()["environments"], [])

    def test_history_references_and_temporary_file_age(self):
        self.data["jobs"]["recent"]["history"] = {"outputs": {"1": {"images": [
            {"filename": "keep.png", "subfolder": ".split-temp/session", "type": "output"}], "3d": [
            {"filename": name, "subfolder": ".split-temp/session", "type": "output"}
            for name in ("keep.glb", "keep.spz")]}}}
        temporary = [{"path": path, "mtime": mtime} for path, mtime in (
            ("session/keep.png", 0), ("session/keep.glb", 0), ("session/keep.spz", 0),
            ("session/delete.glb", self.now - storage.TEMP_SECONDS),
            ("session/delete.spz", self.now - storage.TEMP_SECONDS),
            ("session/delete.png", self.now - storage.TEMP_SECONDS),
            ("session/new.png", self.now - storage.TEMP_SECONDS + 1), ("../outside.png", 0))]
        self.assertEqual(self.plan(temporary=temporary)["temporary_files"],
                         ["session/delete.glb", "session/delete.png", "session/delete.spz"])
        self.data["jobs"]["old"]["status"] = "unknown"
        self.assertEqual(self.plan(temporary=temporary)["temporary_files"], [])

    def test_unknown_receipts_are_preserved_even_without_a_journal_owner(self):
        receipts = [{"path": "orphan.started.json", "mtime": self.old, "result": {}}]
        plan = self.plan(receipts, [{"path": "temp/a.png", "mtime": 0}])
        self.assertTrue(plan["unresolved_receipts"])
        self.assertEqual(plan["receipts"], [])
        self.assertEqual(plan["temporary_files"], [])
        self.assertEqual(plan["environments"], [])

    def test_expired_terminal_receipts_and_unexpired_result_references(self):
        receipts = [
            {"path": "old.started.json", "mtime": self.old, "result": {}},
            {"path": "old.json", "mtime": self.old, "result": {"status": "completed"}},
            {"path": "recent.json", "mtime": self.old, "result": {"status": "completed"}},
        ]
        self.assertEqual(self.plan(receipts)["receipts"], ["old.json", "old.started.json"])

    def test_copying_receipts_does_not_extend_completed_job_retention(self):
        receipts = [{"path": "old.started.json", "mtime": self.now, "result": {}},
                    {"path": "old.json", "mtime": self.now, "result": {"status": "completed"}}]
        self.assertEqual(self.plan(receipts)["receipts"], ["old.json", "old.started.json"])


class CleanupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.events = []
        self.volumes = {key: Volume(self.root / key, self.events) for key in ("data", "environment", "output")}
        self.stats = SimpleNamespace(num_total_runners=0, backlog=0)
        self.worker = SimpleNamespace(get_current_stats=SimpleNamespace(aio=AsyncMock(return_value=self.stats)))
        self.control = Controller(self.worker, None, None, self.volumes, self.root / "data/state", extensions=())
        self.control.cpu = SimpleNamespace(process=None)
        self.control.journal.data["environment"] = "env-active"
        for name in ("base/comfy/custom_nodes/node", "env-active", "env-old"):
            (self.root / "environment" / name).mkdir(parents=True)
        (self.root / "environment/base/comfy/main.py").write_text("unused core copy")
        self.job = self.control.journal.enqueue({"prompt": {"1": {}}}, "same-key")
        self.job.update(status="completed", finished_at=time.time() - storage.HISTORY_SECONDS - 10)
        self.job_id = self.job["id"]
        for suffix, content in ((".json", {"status": "completed"}), (".started.json", {})):
            path = self.root / "data/jobs" / (self.job_id + suffix)
            path.parent.mkdir(exist_ok=True)
            path.write_text(json.dumps(content))
            os.utime(path, (0, 0))
        archive = self.root / "output/.split-temp/old"
        archive.mkdir(parents=True)
        (archive / "preview.png").write_bytes(b"preview")
        os.utime(archive / "preview.png", (0, 0))
        (self.root / "output/final.mp4").write_bytes(b"final")

    async def test_expired_transcript_is_marked_without_retaining_the_text(self):
        from comfy_split import job_progress

        self.job.update(backend="voice", gpu="CPU", history={"outputs": {}, "transcript": {"text": "はい"}})
        await self.control.cleanup_storage()
        record = Journal(self.root / "data/state").data["retired_jobs"][self.job_id]
        progress = job_progress.snapshot(record)
        self.assertEqual(progress["status"], "completed")
        self.assertTrue(progress["transcript_expired"])
        self.assertNotIn("transcript", progress)
        self.assertNotIn("はい", json.dumps(record, ensure_ascii=False))

    async def test_cleanup_preserves_outputs_and_replay_guards_across_restart(self):
        await self.control.cleanup_storage()
        journal = Journal(self.root / "data/state")
        self.assertNotIn(self.job_id, journal.data["jobs"])
        self.assertEqual(journal.enqueue({"prompt": {"1": {}}}, "same-key")["id"], self.job_id)
        with self.assertRaises(ValueError):
            journal.enqueue({"prompt": {"2": {}}}, "same-key")
        self.assertTrue((self.root / "output/final.mp4").exists())
        self.assertFalse((self.root / "output/.split-temp/old/preview.png").exists())
        self.assertFalse((self.root / "output/.split-temp/old").exists())
        self.assertFalse((self.root / "environment/env-old").exists())
        self.assertFalse((self.root / "environment/base/comfy/main.py").exists())
        self.assertTrue((self.root / "environment/base/comfy/custom_nodes/node").exists())
        self.assertEqual(self.events[0], "commit")
        # A replay arriving after receipt cleanup still cannot launch ComfyUI.
        process = SimpleNamespace(version=None, start=AsyncMock(), stop=AsyncMock())
        volumes = dict(self.volumes)
        for key in ("input", "models"):
            volumes[key] = Volume(self.root / key, [])
        with patch.object(worker, "STATE", self.root / "data/state"), \
             patch.object(worker, "JOBS", self.root / "data/jobs"), patch.object(worker, "process", process):
            result = await worker.run_worker({"id": self.job_id, "environment": "env-active", "operation": "generate"},
                None, None, volumes)
        self.assertTrue(result["history_expired"])
        process.start.assert_not_awaited()

    async def test_empty_speaker_folder_cleanup_cannot_delete_a_concurrent_script_write(self):
        from comfy_split import voice

        data = self.volumes["data"]
        root = data.root / "voices"
        folder = root / "ref.wav"
        folder.mkdir(parents=True)
        self.volumes["input"] = Volume(self.root / "input", self.events)
        ref = self.root / "input/ref.wav"
        ref.write_bytes(b"wav")
        self.enterContext(patch.object(storage, "VOICES", root))
        name = voice.speaker_name(hashlib.sha256(ref.read_bytes()))
        steps = voice.speech_steps({"text": "はい", "duration": 1}, ref, "model", name, "out")
        self.addCleanup(steps.close)

        async def remove(path, recursive=False):
            if path == "/voices/ref.wav":
                # Start a standalone writer after the empty check, just before the recursive delete.
                encode, _ = next(steps)
                Path(encode[3]).write_bytes(b"speaker")
            await data.remove(path, recursive)

        with patch.object(data.remove_file, "aio", remove):
            await self.control.cleanup_storage()
        self.assertFalse(folder.exists())
        self.assertGreater(self.control.cleanup_due, time.monotonic() + 290)
        await storage.prune_speakers(self.volumes)
        say, _ = next(steps)
        speaker = Path(say[say.index("--voice") + 1])
        await storage.prune_speakers(self.volumes)
        self.assertEqual(speaker.read_bytes(), b"speaker")
        ref.unlink()
        await storage.prune_speakers(self.volumes)
        self.assertFalse(speaker.exists())

    async def test_speaker_cleanup_tolerates_only_missing_volume_paths(self):
        from modal.exception import InvalidError

        data = self.volumes["data"]
        folder = data.root / "voices/ref.wav"
        folder.mkdir(parents=True)
        with patch.object(data.remove_file, "aio", AsyncMock(side_effect=InvalidError("Permission denied"))):
            with self.assertRaisesRegex(InvalidError, "Permission denied"):
                await storage.prune_speakers(self.volumes)

        async def already_removed(path, recursive=False):
            await data.remove(path, recursive)
            raise InvalidError("No such file or directory.")

        with patch.object(data.remove_file, "aio", already_removed):
            await storage.prune_speakers(self.volumes)
            await storage.prune_speakers(self.volumes)
        self.assertFalse(folder.exists())

    async def test_prune_speakers_tracks_wav_contents_model_and_encoder(self):
        from comfy_split import voice

        self.volumes["input"] = Volume(self.root / "input", self.events)
        ref = self.root / "input/ref.wav"
        folder = self.root / "data/voices/ref.wav"
        folder.mkdir(parents=True)
        ref.write_bytes(b"first")

        def save():
            path = folder / voice.speaker_name(hashlib.sha256(ref.read_bytes()))
            path.touch()
            return path

        replaced = save()
        ref.write_bytes(b"second")
        with patch.object(voice, "IRODORI_VERSION", "old"):
            old_tool = save()
        with patch.dict(voice.WEIGHTS, irodori_cpu=("", "", "", "old")):
            old_model = save()
        current = save()
        await self.control.cleanup_storage()
        self.assertTrue(current.is_file())
        with patch.object(storage, "VOICES", folder.parent):
            steps = voice.speech_steps({"text": "声", "duration": 1}, ref, "model", current.name, "out")
            say, _ = next(steps)
            self.assertEqual(say[say.index("--voice") + 1], str(current))
        for stale in (replaced, old_tool, old_model):
            self.assertFalse(stale.exists())
        ref.unlink()
        await storage.prune_speakers(self.volumes)
        self.assertFalse(folder.exists())

    async def test_prune_orphaned_speaker_writes_only_when_idle_and_only_in_voices(self):
        self.volumes["input"] = Volume(self.root / "input", self.events)
        data = self.root / "data"
        folder = data / "voices/ref.wav"
        legacy = folder / "tmpabcd/speaker.voice.gguf"
        legacy.parent.mkdir(parents=True)
        pending = folder / (".pending-" + "1" * 32 + ".voice.gguf")
        saved = folder / ("2" * 64 + ".voice.gguf")
        abandoned = folder.parent / pending.name
        for file in (legacy, pending, abandoned, saved):
            file.touch()
            os.utime(file, (0, 0))
        fresh = folder / (".pending-" + "3" * 32 + ".voice.gguf")
        outside = data / "ref.wav" / saved.name
        outside.parent.mkdir()
        unrelated = folder / "other.gguf"
        link = folder / ("4" * 64 + ".voice.gguf")
        for file in (fresh, outside, unrelated):
            file.touch()
        link.symlink_to(outside)
        self.control.voice_cpu_worker = SimpleNamespace(get_current_stats=remote_mock(
            SimpleNamespace(num_total_runners=1, backlog=0)))
        await self.control.cleanup_storage()
        for file in (legacy, pending, abandoned, saved):
            self.assertTrue(file.is_file())
        self.control.voice_cpu_worker = None
        self.control.cleanup_due = 0
        await self.control.cleanup_storage()
        for file in (legacy.parent, pending, abandoned, saved):
            self.assertFalse(file.exists())
        for file in (fresh, outside, unrelated, link):
            self.assertTrue(file.is_file())

    async def test_commit_failure_keeps_all_recovery_files(self):
        self.volumes["data"].commit.aio.side_effect = OSError("commit failed")
        with self.assertRaises(OSError):
            await self.control.cleanup_storage()
        self.assertFalse(any(event.startswith("delete:") for event in self.events))
        self.assertTrue((self.root / "data/jobs" / (self.job_id + ".started.json")).exists())

    async def test_gpu_containers_backlog_and_unknown_work_prevent_deletion(self):
        for runners, backlog in ((1, 0), (0, 1)):
            self.stats.num_total_runners, self.stats.backlog = runners, backlog
            self.control.cleanup_due = 0
            await self.control.cleanup_storage()
            self.assertEqual(self.events, [])
        self.stats.num_total_runners = self.stats.backlog = 0
        self.control.cpu_worker = SimpleNamespace(get_current_stats=remote_mock(
            SimpleNamespace(num_total_runners=1, backlog=0)))
        self.control.cleanup_due = 0
        await self.control.cleanup_storage()
        self.assertEqual(self.events, [])
        self.control.cpu_worker = None
        self.job.update(status="unknown", environment="env-old")
        self.control.cleanup_due = 0
        await self.control.cleanup_storage()
        self.assertTrue((self.root / "environment/env-old").exists())
        self.assertTrue((self.root / "data/jobs" / (self.job_id + ".json")).exists())

    async def test_discarded_and_superseded_environments_do_not_accumulate(self):
        self.control.journal.data["candidate"] = {"version": "env-old", "status": "editing"}
        await self.control.cleanup_storage()
        self.assertTrue((self.root / "environment/env-old").exists())
        self.control.journal.data["candidate"] = None
        for number in range(3):
            self.control.cleanup_due = 0
            new = "env-new" + str(number)
            (self.root / "environment" / new).mkdir()
            self.control.journal.data["environment"] = new
            await self.control.cleanup_storage()
            self.assertEqual({p.name for p in (self.root / "environment").iterdir()}, {"base", new})

    async def test_result_reads_use_file_api_without_reloading_user_data(self):
        result = await self.control.read_result(self.job)
        self.assertEqual(result["status"], "completed")
        self.volumes["data"].reload.aio.assert_not_awaited()
