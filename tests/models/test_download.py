import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import preserve_model
from comfy_split import model_files


class DownloadPersistenceTests(unittest.TestCase):
    def test_batch_rejection_leaves_every_previous_model_in_place(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            upload_id = str(uuid4())
            staged = root / ".split-model-uploads" / upload_id
            staged.mkdir(parents=True)
            (root / "loras").mkdir()
            paths = ["loras/first.gguf", "loras/second.gguf"]
            for path in paths:
                (staged / Path(path).name).write_bytes(b"new")
                (root / path).write_bytes(b"previous")
            volume = Mock()
            with (patch.object(preserve_model, "MODEL_DIR", root), patch.object(preserve_model, "volume", volume),
                  patch.object(preserve_model, "require_clean", side_effect=[{}, ValueError("scan rejected")])):
                with self.assertRaisesRegex(ValueError, "scan rejected"):
                    preserve_model.publish_model_uploads.local(upload_id, paths, overwrite=True)
            volume.commit.assert_not_called()
            self.assertEqual([(root / path).read_bytes() for path in paths], [b"previous"] * 2)

    def test_missing_only_reuses_a_verified_model_without_contacting_hub(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            existing = root / "controlnet/pose.safetensors"
            existing.parent.mkdir()
            existing.write_bytes(b"existing")
            hub = SimpleNamespace(hf_hub_download=Mock())
            with (patch.dict("sys.modules", {"huggingface_hub": hub}),
                  patch.object(preserve_model, "MODEL_DIR", root), patch.object(preserve_model, "_prune_progress"),
                  patch.object(preserve_model, "_publish_progress")):
                args = dict(repo_id="test/model", filename=existing.name, destination_subdir="model_patches", missing_only=True)
                result = preserve_model.preserve_model.local(**args, expected_sha256=hashlib.sha256(b"existing").hexdigest())
                self.assertTrue(result["reused"])
                with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                    preserve_model.preserve_model.local(**args, expected_sha256="0" * 64)
                hub.hf_hub_download.assert_not_called()
                self.assertEqual(existing.read_bytes(), b"existing")

    def test_success_is_reported_only_after_the_volume_commit(self):
        self.run_download(commit_error=None)

    def test_commit_failure_is_reported_as_failure(self):
        self.run_download(commit_error=RuntimeError("commit failed"))

    def run_download(self, commit_error):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "cached-model"
            source.write_bytes(b"complete model")
            destination = root / "models/diffusion_models/model.safetensors"
            committed = False
            phases = []

            def commit():
                nonlocal committed
                self.assertEqual(destination.read_bytes(), source.read_bytes())
                if commit_error:
                    raise commit_error
                committed = True

            def publish(_call_id, payload):
                phases.append(payload["phase"])
                if payload["phase"] == "done":
                    self.assertTrue(committed)

            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            hub = SimpleNamespace(hf_hub_download=Mock(return_value=str(source)),
                                  hf_hub_url=Mock(return_value="metadata-url"),
                                  get_hf_file_metadata=Mock(return_value=SimpleNamespace(
                                      commit_hash="a" * 40, etag=digest, size=source.stat().st_size)))
            with (
                patch.dict("sys.modules", {"huggingface_hub": hub}),
                patch.object(preserve_model, "MODEL_DIR", root / "models"),
                patch.object(preserve_model, "volume", SimpleNamespace(commit=commit)),
                patch.object(preserve_model, "_prune_progress"),
                patch.object(preserve_model, "require_clean", return_value={"verdict": "CLEAN"}),
                patch.object(preserve_model, "_publish_progress", side_effect=publish),
            ):
                def download():
                    return preserve_model.preserve_model.local(
                        repo_id="test/model", filename="model.safetensors",
                        destination_subdir="diffusion_models",
                        expected_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
                    )

                if commit_error:
                    with self.assertRaisesRegex(RuntimeError, "commit failed"):
                        download()
                    self.assertEqual(phases[-1], "error")
                    self.assertNotIn("done", phases)
                else:
                    result = download()
                    self.assertEqual(result["size_bytes"], source.stat().st_size)
                    self.assertEqual(hub.hf_hub_download.call_args.kwargs["revision"], "a" * 40)
                    receipt, = (root / "models/.model-provenance").glob("*.json")
                    self.assertEqual(json.loads(receipt.read_text()), result["provenance"])
                    self.assertEqual(result["provenance"]["sha256"], digest)
                    self.assertEqual(phases[-1], "done")


class Magi2AssetTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(preserve_model, "MODEL_DIR", self.root))
        self.volume = self.enterContext(patch.object(preserve_model, "volume"))
        self.scan = self.enterContext(patch.object(preserve_model, "require_clean"))
        self.reserve = self.enterContext(patch.object(model_files, "reserve", wraps=model_files.reserve))
        self.hub = Mock()
        self.enterContext(patch.dict("sys.modules", {"huggingface_hub": self.hub}))

    def asset(self, name, data, *, lfs):
        relative = "magi2/" + name
        self.enterContext(patch.object(preserve_model, "MAGI2_RELEASES", [
            ("repo", "revision", [(name, relative)]),
        ]))
        info = SimpleNamespace(path=name, size=len(data), lfs=None, blob_id=None)
        if lfs:
            info.lfs = SimpleNamespace(sha256=hashlib.sha256(data).hexdigest())
        else:
            blob = f"blob {len(data)}\0".encode() + data
            info.blob_id = hashlib.sha1(blob, usedforsecurity=False).hexdigest()
        self.hub.HfApi.return_value.get_paths_info.return_value = [info]

        def download(repo, source, *, revision, local_dir):
            self.assertEqual((repo, source, revision), ("repo", name, "revision"))
            path = Path(local_dir) / source
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            return str(path)

        self.hub.hf_hub_download.side_effect = download
        return self.root / relative

    def test_lfs_publishes_once_and_checks_existing_bytes_on_retry(self):
        dest = self.asset("audio/model.safetensors", b"weights", lfs=True)
        install = preserve_model.preserve_magi2_assets.local
        self.assertEqual(install()["saved"], ["magi2/audio/model.safetensors"])
        self.assertEqual(dest.read_bytes(), b"weights")
        self.assertEqual(install()["saved"], [])
        dest.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            install()
        self.assertEqual(dest.read_bytes(), b"changed")
        self.hub.hf_hub_download.assert_called_once()
        self.assertEqual(self.scan.call_count, 2)
        self.scan.assert_called_with(dest)
        self.reserve.assert_called_once()
        self.volume.commit.assert_called_once()

    def test_git_blob_verification_precedes_json_validation_and_publish(self):
        dest = self.asset("text_encoder/config.json", b"{}", lfs=False)
        self.assertEqual(preserve_model.preserve_magi2_assets.local()["saved"], ["magi2/text_encoder/config.json"])
        dest.write_bytes(b"[]")
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            preserve_model.preserve_magi2_assets.local()
        self.reserve.assert_called_once()
        self.volume.commit.assert_called_once()

    def test_rejected_scan_and_invalid_json_do_not_publish(self):
        self.scan.side_effect = ValueError("scan rejected")
        for name, error in (("vae.safetensors", ValueError), ("config.json", json.JSONDecodeError)):
            with self.subTest(name=name):
                dest = self.asset(name, b"invalid", lfs=name.endswith(".safetensors"))
                with self.assertRaises(error):
                    preserve_model.preserve_magi2_assets.local()
                self.assertFalse(dest.exists())
        self.scan.assert_called_once()
        self.reserve.assert_not_called()
        self.volume.commit.assert_not_called()

    def test_rejects_symlinked_staging_and_destination_paths(self):
        dest = self.asset("config.json", b"{}", lfs=False)
        for link in (self.root / ".split-mcp-downloads", dest.parent, dest):
            with self.subTest(link=link):
                link.parent.mkdir(exist_ok=True)
                link.symlink_to(self.root / "missing")
                with self.assertRaisesRegex(ValueError, "staging|Symlink"):
                    preserve_model.preserve_magi2_assets.local()
                link.unlink()
        self.hub.hf_hub_download.assert_not_called()
        self.reserve.assert_not_called()
        self.volume.commit.assert_not_called()
