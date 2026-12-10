from __future__ import annotations

import os
import queue
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

_CACHE_DIR = tempfile.TemporaryDirectory()
with mock.patch.dict(os.environ, {"COMFY_ASSET_CACHE_DIR": _CACHE_DIR.name}):
    import asset_rpc
from asset_manager import AssetEntry


def setUpModule():
    unittest.addModuleCleanup(_CACHE_DIR.cleanup)


class MaterializeConcurrencyTests(unittest.TestCase):
    def test_parallel_materialize_uses_unique_temporary_files(self) -> None:
        entry = AssetEntry(
            volume="comfy-inputs",
            path="images/example.png",
            name="example.png",
            kind="file",
            size=7,
            modified_at=datetime(2026, 8, 4, tzinfo=UTC),
            media_type="image",
        )
        barrier = threading.Barrier(2)
        temp_paths: list[Path] = []
        paths_lock = threading.Lock()
        manager = mock.Mock()

        def download(_entry: AssetEntry, destination: Path) -> None:
            with paths_lock:
                temp_paths.append(Path(destination))
            barrier.wait(timeout=1)
            Path(destination).write_bytes(b"content")

        manager.download_listed_asset.side_effect = download
        with tempfile.TemporaryDirectory() as directory:
            cached = Path(directory) / "cached.png"
            with (
                mock.patch.object(asset_rpc, "MANAGER", manager),
                mock.patch.object(asset_rpc, "_cached_path", return_value=cached),
                mock.patch.object(asset_rpc, "_evict_cache_if_needed"),
                ThreadPoolExecutor(max_workers=2) as executor,
            ):
                results = list(executor.map(asset_rpc._materialize, [entry, entry]))

            self.assertEqual(len(set(temp_paths)), 2)
            self.assertTrue(all(".tmp." in path.name for path in temp_paths))
            self.assertTrue(all(not path.exists() for path in temp_paths))
            self.assertEqual(cached.read_bytes(), b"content")
            self.assertTrue(all(result["path"] == cached.as_posix() for result in results))

    def test_stream_lease_survives_cache_file_eviction(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "cached.mp4"
            workspace = root / "workspace"
            workspace.mkdir()
            source.write_bytes(b"video-bytes")

            with mock.patch.object(asset_rpc, "WORKSPACE", workspace):
                leased = asset_rpc._lease_materialized(
                    {
                        "path": source.as_posix(),
                        "name": "example.mp4",
                        "media_type": "video/mp4",
                        "size": source.stat().st_size,
                    }
                )

            lease_path = Path(leased["path"])
            self.assertNotEqual(lease_path, source)
            self.assertTrue(leased["cleanup"])
            source.unlink()
            self.assertEqual(lease_path.read_bytes(), b"video-bytes")
            lease_path.unlink()

    def test_oversized_asset_is_leased_before_cache_eviction(self) -> None:
        entry = AssetEntry(
            volume="comfy-inputs",
            path="models/oversized.bin",
            name="oversized.bin",
            kind="file",
            size=10,
            modified_at=datetime(2026, 8, 5, tzinfo=UTC),
            media_type="file",
        )
        manager = mock.Mock()
        manager.download_listed_asset.side_effect = lambda _entry, destination: Path(
            destination
        ).write_bytes(b"0123456789")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = root / "cache"
            thumbs = root / "thumbs"
            workspace = root / "workspace"
            cache.mkdir()
            thumbs.mkdir()
            workspace.mkdir()
            with (
                mock.patch.object(asset_rpc, "MANAGER", manager),
                mock.patch.object(asset_rpc, "CACHE_DIR", cache),
                mock.patch.object(asset_rpc, "THUMB_DIR", thumbs),
                mock.patch.object(asset_rpc, "WORKSPACE", workspace),
                mock.patch.object(asset_rpc, "CACHE_MAX_BYTES", 4),
                mock.patch.object(asset_rpc, "CACHE_MAX_FILES", 64),
                mock.patch.object(asset_rpc, "LEASE_MAX_BYTES", 4),
            ):
                leased = asset_rpc._materialize_for_stream(entry, thumbnail=False)
                cached = asset_rpc._cached_path(entry)

            lease_path = Path(leased["path"])
            self.assertEqual(lease_path.read_bytes(), b"0123456789")
            self.assertFalse(cached.exists())
            lease_path.unlink()

    def test_active_stream_leases_enforce_count_and_byte_limits(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            first_source = root / "first.bin"
            second_source = root / "second.bin"
            first_source.write_bytes(b"123456")
            second_source.write_bytes(b"abcdef")
            payload = {
                "name": "asset.bin",
                "media_type": "application/octet-stream",
                "size": 6,
            }

            with (
                mock.patch.object(asset_rpc, "WORKSPACE", workspace),
                mock.patch.object(asset_rpc, "LEASE_MAX_FILES", 1),
                mock.patch.object(asset_rpc, "LEASE_MAX_BYTES", 10),
            ):
                first = asset_rpc._lease_materialized(
                    {**payload, "path": first_source.as_posix()}
                )
                with self.assertRaisesRegex(RuntimeError, "file limit"):
                    asset_rpc._lease_materialized(
                        {**payload, "path": second_source.as_posix()}
                    )
                Path(first["path"]).unlink()

                with mock.patch.object(asset_rpc, "LEASE_MAX_FILES", 2):
                    first = asset_rpc._lease_materialized(
                        {**payload, "path": first_source.as_posix()}
                    )
                    with self.assertRaisesRegex(RuntimeError, "byte limit"):
                        asset_rpc._lease_materialized(
                            {**payload, "path": second_source.as_posix()}
                        )
                    Path(first["path"]).unlink()


class ImageThumbnailTests(unittest.TestCase):
    def test_rgb_jpeg_thumbnail_avoids_draft_scaling(self) -> None:
        from PIL import Image, JpegImagePlugin

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.jpg"
            destination = Path(directory) / "thumbnail.jpg"
            Image.new("RGB", (1024, 768), "red").save(source)

            with (
                mock.patch.object(asset_rpc, "THUMB_MAX_EDGE", 64),
                mock.patch.object(
                    JpegImagePlugin.JpegImageFile, "draft",
                    side_effect=AssertionError("JPEG draft scaling must not run"),
                ),
            ):
                asset_rpc._resize_image_to_jpeg(source, destination)

            with Image.open(destination) as thumbnail:
                thumbnail.load()
                self.assertEqual(thumbnail.format, "JPEG")
                self.assertEqual(thumbnail.mode, "RGB")
                self.assertEqual(thumbnail.size, (64, 48))


class SavedThumbnailTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.saved = self.root / "saved"
        self.manager = mock.Mock()
        self.enterContext(mock.patch.multiple(asset_rpc, SAVED_THUMBS=self.saved,
                          CACHE_DIR=self.root / "files", THUMB_DIR=self.root / "local",
                          WORKSPACE=self.root, MANAGER=self.manager))
        self.enterContext(mock.patch.dict(asset_rpc._list_cache, clear=True))
        self.enterContext(mock.patch.dict(asset_rpc._local_revision, clear=True))
        self.entry = AssetEntry("comfy-inputs", "day/a.png", "a.png", "file", 100,
                                datetime(2026, 8, 5, tzinfo=UTC), "image")
        self.manager.list_assets.return_value = [self.entry]
        self.manager.upload_assets.return_value = [self.entry.path]
        self.color = "red"

        def download(_entry, destination):
            from PIL import Image
            Image.new("RGB", (16, 16), self.color).save(destination, format="PNG")

        self.manager.download_listed_asset.side_effect = download

    def call(self, method, **params):
        request = {"id": 1, "method": method, "params": {"volume": self.entry.volume, **params}}
        handler = asset_rpc.handle_delete_many if method == "delete_many" else asset_rpc.handle
        response = handler(request)
        self.assertTrue(response["ok"], response)
        return response["result"]

    def test_reuse_then_overwrite_even_with_identical_source_metadata(self):
        params = {"path": self.entry.path, "thumbnail": True}
        first = self.call("materialize", **params)
        self.assertEqual(len(list(self.saved.rglob("*.jpg"))), 1)
        with mock.patch.object(asset_rpc, "THUMB_DIR", self.root / "cold"):
            second = self.call("materialize", **params)
            self.assertEqual(first["etag"], second["etag"])
            self.manager.download_listed_asset.assert_called_once()
            self.color = "blue"
            self.call("upload", destination="day", files=["a.png"], overwrite=True)
            third = self.call("materialize", **params)
        self.assertNotEqual(first["etag"], third["etag"])
        self.assertEqual(self.manager.download_listed_asset.call_count, 2)
        self.assertEqual(list(self.saved.rglob("*.jpg"))[0].read_bytes(), Path(third["path"]).read_bytes())

    def test_failed_cleanup_cannot_restore_old_thumbnail_after_restart(self):
        params = {"path": self.entry.path, "thumbnail": True}
        before = self.call("materialize", **params)
        self.color = "blue"
        with (mock.patch.object(asset_rpc.shutil, "rmtree", side_effect=OSError("busy")),
              self.assertLogs(level="WARNING")):
            self.call("upload", destination="day", files=["a.png"], overwrite=True)
        # Simulate the next container reading only the persistent Volume.
        with (mock.patch.multiple(asset_rpc, THUMB_DIR=self.root / "cold-thumbs",
                                  CACHE_DIR=self.root / "cold-files"),
              mock.patch.dict(asset_rpc._local_revision, clear=True)):
            after = self.call("materialize", **params)
        self.assertNotEqual(before["etag"], after["etag"])
        self.assertEqual(self.manager.download_listed_asset.call_count, 2)

    def test_other_previews_complete_while_a_folder_is_being_removed(self):
        remove = asset_rpc.shutil.rmtree
        started, resume = threading.Event(), threading.Event()

        def slow_remove(path):
            started.set()
            self.assertTrue(resume.wait(5))
            remove(path)

        asset_rpc._saved_node(self.entry.volume, "old-folder/a.png").mkdir(parents=True)
        with (mock.patch.object(asset_rpc.shutil, "rmtree", side_effect=slow_remove),
              mock.patch.object(asset_rpc, "VIDEO_LOCK_TIMEOUT_SEC", 0.01),
              ThreadPoolExecutor(max_workers=2) as pool):
            deletion = pool.submit(self.call, "delete", path="old-folder", recursive=True)
            try:
                self.assertTrue(started.wait(2))
                preview = pool.submit(self.call, "materialize", path=self.entry.path, thumbnail=True)
                self.assertTrue(Path(preview.result(2)["path"]).is_file())
                self.call("video_info", path="elsewhere.mp4")
            finally:
                resume.set()
            deletion.result(2)

    def test_external_removal_reconciles_full_listing_before_search_and_pagination(self):
        nodes = [asset_rpc._saved_node(self.entry.volume, f"day/{name}")
                 for name in ("a.png", "b.png", "c.png", "removed")]
        for node in nodes:
            node.mkdir(parents=True)
            (node / "thumb.jpg").touch()
        self.manager.list_assets.return_value = [
            replace(self.entry, name=name, path=f"day/{name}") for name in ("a.png", "b.png", "c.png")
        ]
        with mock.patch.object(Path, "iterdir", autospec=True, side_effect=Path.iterdir) as scans:
            result = self.call("list", path="day", search=".png", page_size=1, refresh=True)
            self.assertEqual(len(result["entries"]), 1)
            self.call("list", path="day", search="a.png")
            self.call("list", path="day", page=2, page_size=1)
            scans.assert_called_once_with(nodes[0].parent)
            self.call("list", path="day", refresh=True)
            self.assertEqual(scans.call_count, 2)
        self.assertEqual([node.exists() for node in nodes], [True, True, True, False])

    def test_moves_and_bulk_folder_deletion_remove_only_successful_paths(self):
        old = asset_rpc._saved_node(self.entry.volume, self.entry.path)
        old.mkdir(parents=True)
        self.manager.move_asset.return_value = "gallery/a.png"
        self.call("move", source_volume=self.entry.volume, source_path=self.entry.path,
                  destination_volume="comfy-outputs", destination_path="gallery/a.png")
        self.assertFalse(old.exists())
        folder = asset_rpc._saved_node("comfy-outputs", "gallery")
        kept = asset_rpc._saved_node("comfy-outputs", "keep.png")
        asset_rpc._saved_node("comfy-outputs", "gallery/a.png").mkdir(parents=True)
        kept.mkdir()
        def delete(volume, path, recursive):
            if path == "keep.png":
                raise RuntimeError("busy")

        self.manager.delete_asset.side_effect = delete
        with mock.patch.object(asset_rpc.time, "sleep"):
            result = self.call("delete_many", volume="comfy-outputs",
                               items=[{"path": "gallery", "recursive": True}, {"path": "keep.png"}])
        self.assertEqual(result["paths"], ["gallery"])
        self.assertFalse(folder.exists())
        self.assertTrue(kept.exists())
        self.manager.delete_asset.side_effect = None
        self.call("delete", volume="comfy-outputs", path="keep.png")
        self.assertFalse(kept.exists())

    def test_video_placeholder_stays_local_and_a_new_container_retries(self):
        video = replace(self.entry, path="day/a.mp4", name="a.mp4", media_type="video")
        with mock.patch.object(asset_rpc.shutil, "which", return_value=None):
            local = Path(asset_rpc._ensure_thumbnail(video)["path"])
        self.assertTrue(local.is_file())
        self.assertFalse(self.saved.exists())
        with (mock.patch.object(asset_rpc, "THUMB_DIR", self.root / "cold"),
              mock.patch.object(asset_rpc.shutil, "which", return_value="ffmpeg"),
              mock.patch.object(asset_rpc, "_extract_video_poster") as extract):
            def poster(source, destination):
                asset_rpc._resize_image_to_jpeg(source, destination)
                return True
            extract.side_effect = poster
            asset_rpc._ensure_thumbnail(video)
        extract.assert_called_once()
        self.assertEqual(len(list(self.saved.rglob("*.jpg"))), 1)


class VideoPreviewLockTests(unittest.TestCase):
    def test_video_read_gives_up_while_a_mutation_holds_the_lock(self):
        # Waiting past the bridge deadline would restart the worker and fail the upload.
        manager = mock.Mock()
        with (mock.patch.multiple(asset_rpc, MANAGER=manager, VIDEO_LOCK_TIMEOUT_SEC=0.01),
              asset_rpc.LOCK):
            response = asset_rpc.handle({"id": 1, "method": "video_info",
                                         "params": {"volume": "comfy-inputs", "path": "a.mp4"}})
        self.assertFalse(response["ok"])
        self.assertIn("waiting for another asset operation", response["error"])
        manager.read_video_preview.assert_not_called()
        self.assertFalse(asset_rpc.LOCK.locked())


class VideoPosterExtractionTests(unittest.TestCase):
    def test_extract_tries_multiple_strategies_until_one_succeeds(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
            calls.append(list(cmd))
            out = Path(cmd[-1])
            # Fail first attempt, succeed on second.
            if len(calls) < 2:
                return mock.Mock(returncode=1, stdout=b"", stderr=b"fail")
            out.write_bytes(b"x" * 200)
            return mock.Mock(returncode=0, stdout=b"", stderr=b"")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "clip.mp4"
            dest = root / "poster.jpg"
            source.write_bytes(b"fake-video")
            with (
                mock.patch.object(asset_rpc.shutil, "which", return_value="/usr/bin/ffmpeg"),
                mock.patch("subprocess.run", side_effect=fake_run),
            ):
                ok = asset_rpc._extract_video_poster(source, dest)

            self.assertTrue(ok)
            self.assertTrue(dest.exists())
            self.assertGreater(dest.stat().st_size, 128)
            self.assertGreaterEqual(len(calls), 2)
            # First strategy seeks to 1s (skip black intro frames).
            self.assertIn("-ss", calls[0])
            self.assertIn("1", calls[0])

    def test_extract_attempts_share_a_deadline_under_the_wait_timeout(self) -> None:
        clock = {"t": 0.0}
        timeouts: list[float] = []

        def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
            timeout = kwargs["timeout"]
            timeouts.append(timeout)
            # Every attempt burns its whole budget before failing.
            clock["t"] += timeout
            return mock.Mock(returncode=1, stdout=b"", stderr=b"fail")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "clip.mp4"
            dest = root / "poster.jpg"
            source.write_bytes(b"fake-video")
            with (
                mock.patch.object(asset_rpc.shutil, "which", return_value="/usr/bin/ffmpeg"),
                mock.patch.object(asset_rpc, "_now", side_effect=lambda: clock["t"]),
                mock.patch("subprocess.run", side_effect=fake_run),
            ):
                self.assertFalse(asset_rpc._extract_video_poster(source, dest))

        # Followers waiting on the single-flight event must never time out first.
        self.assertLess(
            asset_rpc.POSTER_TOTAL_BUDGET_SEC, asset_rpc.THUMB_WAIT_TIMEOUT_SEC
        )
        self.assertLessEqual(sum(timeouts), asset_rpc.POSTER_TOTAL_BUDGET_SEC)
        # The deadline cuts the tail attempts short instead of running every one.
        self.assertLess(len(timeouts), len(asset_rpc._video_poster_attempts(source, dest)))

    def test_extract_returns_false_when_ffmpeg_missing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "clip.mp4"
            dest = Path(directory) / "poster.jpg"
            source.write_bytes(b"fake")
            with mock.patch.object(asset_rpc.shutil, "which", return_value=None):
                self.assertFalse(asset_rpc._extract_video_poster(source, dest))
            self.assertFalse(dest.exists())

    def test_thumb_digest_includes_generation_version(self) -> None:
        entry = AssetEntry(
            volume="comfy-outputs",
            path="out/a.mp4",
            name="a.mp4",
            kind="file",
            size=99,
            modified_at=datetime(2026, 8, 5, tzinfo=UTC),
            media_type="video",
        )
        with mock.patch.object(asset_rpc, "THUMB_GEN_VERSION", "v-test"):
            digest_a = asset_rpc._entry_digest(entry, kind="thumb")
        with mock.patch.object(asset_rpc, "THUMB_GEN_VERSION", "v-other"):
            digest_b = asset_rpc._entry_digest(entry, kind="thumb")
        self.assertNotEqual(digest_a, digest_b)
        # File cache keys stay stable across thumb gen bumps.
        file_a = asset_rpc._entry_digest(entry, kind="file")
        with mock.patch.object(asset_rpc, "THUMB_GEN_VERSION", "v-other"):
            file_b = asset_rpc._entry_digest(entry, kind="file")
        self.assertEqual(file_a, file_b)


class DirectoryListingTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(asset_rpc._list_cache, clear=True))
        self.listing = self.enterContext(mock.patch.object(asset_rpc.MANAGER, "list_assets"))
        self.sleep = self.enterContext(mock.patch.object(asset_rpc.time, "sleep"))
        self.limited = asset_rpc.ResourceExhaustedError("listing quota reached")

    def test_retries_share_the_successful_attempt_with_queued_previews(self):
        entries = []
        self.listing.side_effect = [self.limited, self.limited, entries]
        with mock.patch.object(asset_rpc, "_now", side_effect=[10.0, 20.0, 30.0]):
            self.assertIs(asset_rpc._load_entries("comfy-inputs", "", since=9), entries)
            self.assertIs(asset_rpc._load_entries("comfy-inputs", "", since=29), entries)
        self.assertEqual(self.sleep.call_args_list, [mock.call(1), mock.call(2)])
        self.assertEqual(self.listing.call_count, 3)

    def test_exhaustion_is_shared_by_waiters_but_a_new_request_can_recover(self):
        self.listing.side_effect = self.limited
        with mock.patch.object(asset_rpc, "_now", return_value=20.0):
            for queued_at in (10.0, 19.0):
                with self.assertRaisesRegex(asset_rpc.ResourceExhaustedError, "listing quota reached"):
                    asset_rpc._load_entries("comfy-inputs", "", since=queued_at)
        self.assertEqual(self.sleep.call_args_list, [mock.call(n) for n in (1, 2, 4, 8)])
        self.assertEqual(self.listing.call_count, 5)
        self.assertIsNone(asset_rpc._list_cache["comfy-inputs:"].snapshot)
        self.listing.side_effect = None
        self.listing.return_value = []
        self.assertEqual(asset_rpc._load_entries("comfy-inputs", "", since=21), [])
        self.assertEqual(self.listing.call_count, 6)

    def test_backoff_allows_other_listings_and_invalidation(self):
        waiting = threading.Event()
        resume = threading.Event()
        old, fresh = [], []
        self.listing.side_effect = [self.limited, [], fresh, old]

        def pause(_delay):
            waiting.set()
            self.assertTrue(resume.wait(5))

        self.sleep.side_effect = pause
        with ThreadPoolExecutor(max_workers=2) as pool:
            original = pool.submit(asset_rpc._load_entries, "comfy-inputs", "")
            try:
                self.assertTrue(waiting.wait(2))
                self.assertEqual(pool.submit(asset_rpc._load_entries, "comfy-outputs", "").result(2), [])
                pool.submit(asset_rpc._invalidate_list_cache, "comfy-inputs").result(2)
                self.assertIs(pool.submit(asset_rpc._load_entries, "comfy-inputs", "").result(2), fresh)
            finally:
                resume.set()
            self.assertIs(original.result(2), old)
        self.assertIs(asset_rpc._load_entries("comfy-inputs", ""), fresh)
        self.assertEqual(self.listing.call_count, 4)

    def test_backoff_runs_outside_the_lock_and_queued_requests_share_it(self):
        waiting = threading.Event()
        resume = threading.Event()
        cached, fresh = [], []
        self.listing.side_effect = [cached, self.limited, fresh]

        def pause(_delay):
            waiting.set()
            self.assertTrue(resume.wait(5))

        self.sleep.side_effect = pause
        self.assertIs(asset_rpc._load_entries("comfy-inputs", ""), cached)
        with ThreadPoolExecutor(max_workers=3) as pool:
            refresh = pool.submit(
                asset_rpc._load_entries, "comfy-inputs", "", since=asset_rpc._now() + 1
            )
            try:
                self.assertTrue(waiting.wait(2))
                queued = pool.submit(
                    asset_rpc._load_entries, "comfy-inputs", "", since=asset_rpc._now()
                )
                self.assertIs(pool.submit(asset_rpc._load_entries, "comfy-inputs", "").result(2), cached)
            finally:
                resume.set()
            self.assertIs(refresh.result(2), fresh)
            self.assertIs(queued.result(2), fresh)
        self.assertEqual(self.listing.call_count, 3)


class MaterializeEntryValidationTests(unittest.TestCase):
    def test_current_server_entry_replaces_supplied_metadata(self) -> None:
        current = AssetEntry(
            volume="comfy-inputs",
            path="asset.png",
            name="asset.png",
            kind="file",
            size=42,
            modified_at=datetime(2026, 8, 5, tzinfo=UTC),
            media_type="image",
        )
        manager = mock.Mock()
        manager.list_assets.return_value = [current]

        with mock.patch.object(asset_rpc, "MANAGER", manager):
            result = asset_rpc._entry_from_params(
                {
                    "volume": "comfy-inputs",
                    "path": "asset.png",
                    "name": "stale.html",
                    "modified_at": "2025-01-01T00:00:00+00:00",
                    "size": 1,
                    "kind": "file",
                }
            )

        self.assertIs(result, current)
        manager.list_assets.assert_called_once_with("comfy-inputs", "")

    def test_queued_previews_share_only_a_fresh_listing(self) -> None:
        entry = AssetEntry("comfy-inputs", "dir/a.png", "a.png", "file", 10,
                           datetime(2026, 8, 5, tzinfo=UTC), "image")
        params = {"volume": entry.volume, "path": entry.path}
        with (
            mock.patch.dict(asset_rpc._list_cache, clear=True),
            mock.patch.object(asset_rpc.MANAGER, "list_assets", side_effect=[[entry], []]) as listing,
            mock.patch.object(asset_rpc, "_now", side_effect=[10.0, 20.0]),
        ):
            self.assertEqual(asset_rpc._entry_from_params(params, since=8.0), entry)
            self.assertEqual(asset_rpc._entry_from_params(params, since=9.0), entry)
            with self.assertRaises(FileNotFoundError):
                asset_rpc._entry_from_params(params, since=11.0)
        self.assertEqual(listing.call_args_list, [mock.call("comfy-inputs", "dir")] * 2)

    def test_deleted_asset_never_reaches_cached_materialization(self) -> None:
        manager = mock.Mock()
        manager.list_assets.return_value = []

        with (
            mock.patch.object(asset_rpc, "MANAGER", manager),
            mock.patch.object(asset_rpc, "_materialize_for_stream") as materialize,
        ):
            for thumbnail in (False, True):
                with self.subTest(thumbnail=thumbnail):
                    response = asset_rpc.handle(
                        {
                            "id": 1,
                            "method": "materialize",
                            "params": {
                                "volume": "comfy-inputs",
                                "path": "deleted.png",
                                "name": "deleted.png",
                                "modified_at": "2025-01-01T00:00:00+00:00",
                                "kind": "file",
                                "thumbnail": thumbnail,
                            },
                        }
                    )
                    self.assertFalse(response["ok"])

        materialize.assert_not_called()


class QueueShutdownTests(unittest.TestCase):
    def test_waits_for_in_progress_work_after_queue_becomes_empty(self) -> None:
        high_q: queue.Queue[str] = queue.Queue()
        low_q: queue.Queue[str] = queue.Queue()
        high_q.put("work")
        self.assertEqual(high_q.get_nowait(), "work")
        self.assertTrue(high_q.empty())
        self.assertEqual(high_q.unfinished_tasks, 1)

        def finish_work() -> None:
            time.sleep(0.03)
            high_q.task_done()

        worker = threading.Thread(target=finish_work)
        worker.start()
        started = time.monotonic()
        asset_rpc._wait_for_queues(
            high_q,
            low_q,
            timeout=0.5,
            poll_interval=0.005,
        )
        elapsed = time.monotonic() - started
        worker.join(timeout=1)

        self.assertGreaterEqual(elapsed, 0.02)
        self.assertEqual(high_q.unfinished_tasks, 0)


class DeleteRetryTests(unittest.TestCase):
    def test_missing_asset_is_an_idempotent_success(self) -> None:
        manager = mock.Mock()
        manager.delete_asset.side_effect = FileNotFoundError("already deleted")

        with (
            mock.patch.object(asset_rpc, "MANAGER", manager),
            mock.patch("time.sleep") as sleep,
        ):
            result = asset_rpc._delete_one_with_retry(
                "comfy-inputs", "missing.png", False, retries=3
            )

        self.assertEqual(result, ("ok", "missing.png", None))
        manager.delete_asset.assert_called_once()
        sleep.assert_not_called()

    def test_transient_failure_is_retried(self) -> None:
        manager = mock.Mock()
        manager.delete_asset.side_effect = [RuntimeError("temporary"), None]

        with (
            mock.patch.object(asset_rpc, "MANAGER", manager),
            mock.patch("time.sleep") as sleep,
        ):
            result = asset_rpc._delete_one_with_retry(
                "comfy-inputs", "retry.png", False, retries=3
            )

        self.assertEqual(result, ("ok", "retry.png", None))
        self.assertEqual(manager.delete_asset.call_count, 2)
        sleep.assert_called_once_with(0.15)


if __name__ == "__main__":
    unittest.main()
