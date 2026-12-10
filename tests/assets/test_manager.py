from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import patch, MagicMock
from pathlib import Path
from types import SimpleNamespace

from asset_manager import (
    INPUT_VOLUME,
    MODEL_VOLUME,
    OUTPUT_VOLUME,
    AssetManager,
    _default_cross_volume_mover,
    classify_media,
    normalize_volume_path,
)


class FakeBatch:
    def __init__(self, volume, force: bool) -> None:
        self.volume = volume
        self.force = force

    def __enter__(self):
        self.volume.batch_forces.append(self.force)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False

    def put_file(self, local_path, remote_path) -> None:
        self.volume.uploads.append((Path(local_path), str(remote_path)))


class FakeVolume:
    def __init__(self, entries=None, contents=None) -> None:
        self.entries = dict(entries or {})
        self.contents = dict(contents or {})
        self.uploads = []
        self.batch_forces = []
        self.copies = []
        self.removals = []
        self.copy_error = None

    def listdir(self, path: str, recursive: bool = False):
        if path == "/":
            return list(self.entries.values())
        return [
            value
            for key, value in self.entries.items()
            if Path(key).parent.as_posix() == path
        ]

    def read_file_into_fileobj(self, path: str, file_obj) -> None:
        file_obj.write(self.contents[path])

    def batch_upload(self, force: bool = False):
        return FakeBatch(self, force)

    def copy_files(self, source_paths, destination, recursive=False) -> None:
        self.copies.append((list(source_paths), destination, recursive))
        if self.copy_error:
            raise self.copy_error

    def remove_file(self, path: str, recursive: bool = False) -> None:
        self.removals.append((path, recursive))


def entry(path: str, kind: int = 1, size: int = 10, mtime: int = 1_700_000_000):
    return SimpleNamespace(path=path, type=kind, size=size, mtime=mtime)


class HostedMoveTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"COMFY_ASSET_MOUNT_ROOT": str(root)}))
        self.src, self.dst = (root / name for name in (INPUT_VOLUME, OUTPUT_VOLUME))
        self.src.mkdir()
        self.dst.mkdir()
        self.volumes = {name: MagicMock() for name in (INPUT_VOLUME, OUTPUT_VOLUME)}
        self.enterContext(patch("asset_manager.modal.Volume.from_name", side_effect=self.volumes.__getitem__))

    def test_success_commits_destination_before_removing_source(self):
        (self.src / "a").write_bytes(b"asset")
        target = self.dst / "nested/b"
        def check_copy():
            self.assertEqual(target.read_bytes(), b"asset")
            self.assertTrue((self.src / "a").is_file())
        self.volumes[OUTPUT_VOLUME].commit.side_effect = check_copy
        _default_cross_volume_mover(INPUT_VOLUME, "a", OUTPUT_VOLUME, "nested/b", False)
        self.assertFalse((self.src / "a").exists())
        self.assertEqual(target.read_bytes(), b"asset")
        for volume in self.volumes.values():
            volume.commit.assert_called_once()

    def test_existing_destination_without_overwrite_preserves_both(self):
        (self.src / "a").write_bytes(b"new")
        (self.dst / "b").write_bytes(b"existing")
        with self.assertRaises(FileExistsError):
            _default_cross_volume_mover(INPUT_VOLUME, "a", OUTPUT_VOLUME, "b", False)
        self.assertEqual((self.src / "a").read_bytes(), b"new")
        self.assertEqual((self.dst / "b").read_bytes(), b"existing")
        for volume in self.volumes.values():
            volume.commit.assert_not_called()

    def test_overwrite_replaces_file_with_directory_and_directory_with_file(self):
        (self.src / "folder").mkdir()
        (self.src / "folder/item").write_bytes(b"item")
        (self.dst / "target").write_bytes(b"old file")
        _default_cross_volume_mover(INPUT_VOLUME, "folder", OUTPUT_VOLUME, "target", True)
        self.assertFalse((self.src / "folder").exists())
        self.assertEqual((self.dst / "target/item").read_bytes(), b"item")
        (self.src / "file").write_bytes(b"new file")
        _default_cross_volume_mover(INPUT_VOLUME, "file", OUTPUT_VOLUME, "target", True)
        self.assertFalse((self.src / "file").exists())
        self.assertEqual((self.dst / "target").read_bytes(), b"new file")

    def test_failed_destination_commit_preserves_source_and_symlinks_cannot_escape(self):
        (self.src / "a").write_bytes(b"asset")
        self.volumes[OUTPUT_VOLUME].commit.side_effect = RuntimeError("commit failed")
        with self.assertRaisesRegex(RuntimeError, "commit failed"):
            _default_cross_volume_mover(INPUT_VOLUME, "a", OUTPUT_VOLUME, "b", False)
        self.assertEqual((self.src / "a").read_bytes(), b"asset")
        (self.dst / "outside").symlink_to(self.src, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlink"):
            _default_cross_volume_mover(INPUT_VOLUME, "a", OUTPUT_VOLUME, "outside/a", True)
        self.assertEqual((self.src / "a").read_bytes(), b"asset")


class AssetManagerValidationTests(unittest.TestCase):
    def test_normalizes_safe_paths_and_root(self) -> None:
        self.assertEqual(normalize_volume_path("foo//bar"), "foo/bar")
        self.assertEqual(normalize_volume_path(""), "")
        with self.assertRaises(ValueError):
            normalize_volume_path("", allow_root=False)
        for invalid in ("/absolute", "../escape", "foo/../escape", "foo\\bar"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                normalize_volume_path(invalid)

    def test_rejects_leading_or_trailing_whitespace_in_paths(self) -> None:
        for invalid in (" report.png", "report.png ", "  spaced  "):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                normalize_volume_path(invalid)
        # Distinct names must not collapse via strip-like behavior.
        self.assertEqual(normalize_volume_path("report.png"), "report.png")

    def test_media_classification(self) -> None:
        self.assertEqual(classify_media("images/result.PNG", "file"), "image")
        self.assertEqual(classify_media("movie.mp4", "file"), "video")
        self.assertEqual(classify_media("clip.webm", "file"), "video")
        self.assertEqual(classify_media("archive.mkv", "file"), "video")
        self.assertEqual(classify_media("sound.wav", "file"), "audio")
        self.assertEqual(classify_media("folder", "directory"), "directory")

    def test_rejects_unapproved_volume_and_root_delete(self) -> None:
        manager = AssetManager(volume_factory=lambda _: FakeVolume())
        with self.assertRaises(ValueError):
            manager.list_assets("unrelated-volume")
        with self.assertRaises(ValueError):
            manager.delete_asset(INPUT_VOLUME, "")


class AssetManagerOperationTests(unittest.TestCase):
    def test_video_preview_reads_only_the_requested_bytes_of_the_opened_version(self):
        import base64
        from unittest.mock import Mock

        volume = Mock()
        manager = AssetManager(volume_factory=lambda name: volume)
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"COMFY_ASSET_MOUNT_ROOT": directory}):
            root = Path(directory) / INPUT_VOLUME
            root.mkdir()
            clip = root / "clip.mp4"
            clip.write_bytes(b"0123456789")
            info = manager.read_video_preview(INPUT_VOLUME, clip.name)
            with patch("asset_manager.os.pread", wraps=os.pread) as pread:
                data = manager.read_video_preview(INPUT_VOLUME, clip.name, version=info["version"], offset=7, length=2)
                self.assertEqual(base64.b64decode(data), b"78")
                self.assertEqual(pread.call_args.args[1:], (2, 7))
                clip.write_bytes(b"changed")
                with self.assertRaisesRegex(OSError, "changed"):
                    manager.read_video_preview(INPUT_VOLUME, clip.name, version=info["version"], length=1)
                pread.assert_called_once()
            volume.reload.assert_called_once()
            volume.read_file_into_fileobj.assert_not_called()

    def setUp(self) -> None:
        self.input = FakeVolume(
            entries={
                "images/a.png": entry("images/a.png", size=3),
                "folder": entry("folder", kind=2),
            },
            contents={"images/a.png": b"png"},
        )
        self.output = FakeVolume()
        self.model = FakeVolume()
        self.volumes = {
            INPUT_VOLUME: self.input,
            OUTPUT_VOLUME: self.output,
            MODEL_VOLUME: self.model,
        }
        self.cross_moves = []
        self.manager = AssetManager(
            volume_factory=self.volumes.__getitem__,
            cross_volume_mover=lambda *args: self.cross_moves.append(args),
        )

    def test_lists_and_downloads_file(self) -> None:
        assets = self.manager.list_assets(INPUT_VOLUME)
        self.assertEqual([asset.path for asset in assets], ["images/a.png", "folder"])
        with tempfile.TemporaryDirectory() as temp_dir:
            destination = Path(temp_dir) / "a.png"
            self.manager.download_asset(INPUT_VOLUME, "images/a.png", destination)
            self.assertEqual(destination.read_bytes(), b"png")

    def test_rejects_directory_download_and_requires_recursive_delete(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir, self.assertRaises(IsADirectoryError):
            self.manager.download_asset(INPUT_VOLUME, "folder", Path(temp_dir) / "x")
        with self.assertRaises(IsADirectoryError):
            self.manager.delete_asset(INPUT_VOLUME, "folder")
        self.manager.delete_asset(INPUT_VOLUME, "folder", recursive=True)
        self.assertEqual(self.input.removals, [("folder", True)])

    def test_uploads_multiple_files_and_passes_overwrite_flag(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            first = Path(temp_dir) / "first.png"
            second = Path(temp_dir) / "second.txt"
            first.write_bytes(b"1")
            second.write_bytes(b"2")
            uploaded = self.manager.upload_assets(
                INPUT_VOLUME,
                "incoming",
                [first, second],
                overwrite=True,
            )
        self.assertEqual(uploaded, ["incoming/first.png", "incoming/second.txt"])
        self.assertEqual(self.input.batch_forces, [True])

    def test_upload_rejects_duplicate_destination_basenames(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            one = Path(temp_dir) / "a" / "shared.bin"
            two = Path(temp_dir) / "b" / "shared.bin"
            one.parent.mkdir()
            two.parent.mkdir()
            one.write_bytes(b"1")
            two.write_bytes(b"2")
            with self.assertRaises(ValueError) as ctx:
                self.manager.upload_assets(
                    INPUT_VOLUME,
                    "incoming",
                    [one, two],
                    overwrite=True,
                )
            self.assertIn("Duplicate destination filenames", str(ctx.exception))
        self.assertEqual(self.input.uploads, [])

    def test_model_upload_destination_is_restricted(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            model = Path(temp_dir) / "model.safetensors"
            model.write_bytes(b"model")
            with self.assertRaises(ValueError):
                self.manager.upload_assets(MODEL_VOLUME, "misc", [model])
            with patch.dict(os.environ, {"COMFY_ASSET_MOUNT_ROOT": temp_dir}), patch("modal.Function.from_name") as cpu:
                uploaded = self.manager.upload_assets(MODEL_VOLUME, "loras", [model])
            stage = self.model.removals[0][0]
            cpu.return_value.remote.assert_called_once_with(stage.split("/")[1], uploaded, False)
            self.assertEqual(self.model.uploads[0][1], stage + "/model.safetensors")
        self.assertEqual(uploaded, ["loras/model.safetensors"])

    def test_same_volume_move_copies_before_deleting_source(self) -> None:
        moved = self.manager.move_asset(
            INPUT_VOLUME,
            "images/a.png",
            INPUT_VOLUME,
            "archive/a.png",
        )
        self.assertEqual(moved, "archive/a.png")
        self.assertEqual(self.input.copies, [(["images/a.png"], "archive/a.png", False)])
        self.assertEqual(self.input.removals, [("images/a.png", False)])

    def test_copy_failure_keeps_source(self) -> None:
        self.input.copy_error = RuntimeError("copy failed")
        with self.assertRaises(RuntimeError):
            self.manager.move_asset(
                INPUT_VOLUME,
                "images/a.png",
                INPUT_VOLUME,
                "archive/a.png",
            )
        self.assertEqual(self.input.removals, [])

    def test_cross_volume_move_is_limited_to_inputs_and_outputs(self) -> None:
        self.manager.move_asset(
            INPUT_VOLUME,
            "images/a.png",
            OUTPUT_VOLUME,
            "archive/a.png",
            overwrite=True,
        )
        self.assertEqual(
            self.cross_moves,
            [(INPUT_VOLUME, "images/a.png", OUTPUT_VOLUME, "archive/a.png", True)],
        )
        with self.assertRaises(ValueError):
            self.manager.move_asset(
                INPUT_VOLUME,
                "images/a.png",
                MODEL_VOLUME,
                "loras/a.png",
            )

    def test_rejects_move_to_existing_destination_without_overwrite(self) -> None:
        self.input.entries["archive/a.png"] = entry("archive/a.png")
        with self.assertRaises(FileExistsError):
            self.manager.move_asset(
                INPUT_VOLUME,
                "images/a.png",
                INPUT_VOLUME,
                "archive/a.png",
            )
        self.assertEqual(self.input.copies, [])

    def test_rejects_moving_directory_inside_itself(self) -> None:
        with self.assertRaises(ValueError):
            self.manager.move_asset(
                INPUT_VOLUME,
                "folder",
                INPUT_VOLUME,
                "folder/nested",
            )

    def test_rejects_move_onto_ancestor_directory(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            self.manager.move_asset(
                INPUT_VOLUME,
                "images/a.png",
                INPUT_VOLUME,
                "images",
                overwrite=True,
            )
        self.assertIn("ancestor", str(ctx.exception).casefold())
        self.assertEqual(self.input.copies, [])
        self.assertEqual(self.input.removals, [])

    def test_create_directory_uploads_hidden_placeholder(self) -> None:
        from asset_manager import DIR_PLACEHOLDER_NAME

        created = self.manager.create_directory(INPUT_VOLUME, "archive/shots")
        self.assertEqual(created, "archive/shots")
        self.assertEqual(len(self.input.uploads), 1)
        _local_path, remote_path = self.input.uploads[0]
        self.assertEqual(remote_path, f"archive/shots/{DIR_PLACEHOLDER_NAME}")

    def test_create_directory_rejects_existing_file_or_dir(self) -> None:
        with self.assertRaises(FileExistsError):
            self.manager.create_directory(INPUT_VOLUME, "folder")
        self.input.entries["archive.txt"] = entry("archive.txt")
        with self.assertRaises(FileExistsError):
            self.manager.create_directory(INPUT_VOLUME, "archive.txt")

    def test_list_hides_directory_placeholder(self) -> None:
        from asset_manager import DIR_PLACEHOLDER_NAME

        self.input.entries[f"folder/{DIR_PLACEHOLDER_NAME}"] = entry(
            f"folder/{DIR_PLACEHOLDER_NAME}",
            size=0,
        )
        assets = self.manager.list_assets(INPUT_VOLUME, "folder")
        self.assertEqual([asset.path for asset in assets], [])
