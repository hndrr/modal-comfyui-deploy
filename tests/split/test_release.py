import unittest
import runpy
from http.client import IncompleteRead
from pathlib import Path
from urllib.error import HTTPError
from unittest.mock import call, patch

from comfy_split import release


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        """Isolate release selection and token inputs from the invoking shell."""
        env = patch.dict(release.os.environ)
        env.start()
        self.addCleanup(env.stop)
        for key in (release.REVISION_ENV, "SPLIT_TELA_VERSION", "GH_TOKEN", "GITHUB_TOKEN"):
            release.os.environ.pop(key, None)

    def test_tela_uses_selected_release_tag_and_linux_digest(self):
        for requested, tag, endpoint in [("", "v0.6.4", "latest"), ("v0.6.1", "v0.6.1", "tags/v0.6.1"),
                                         ("v0.5.20", "v0.5.20", "tags/v0.5.20")]:
            digest = release.TELA_VERIFIED_SHA256.get(tag, "c" * 64)
            assets = [{"name": "other.zip", "digest": "sha256:" + "d" * 64},
                      {"name": release.TELA_TARBALL, "digest": "sha256:" + digest}]
            data = {"tag_name": tag, "draft": False, "prerelease": False, "assets": assets}
            with self.subTest(tag=tag), patch.dict(release.os.environ, SPLIT_TELA_VERSION=requested), \
                 patch.object(release, "github_json", return_value=data) as api:
                self.assertEqual(release.tela_release(), (
                    f"https://github.com/sfumato-ai/tela/releases/download/{tag}/{release.TELA_TARBALL}", digest, tag))
                api.assert_called_once_with("releases/" + endpoint, repo="sfumato-ai/tela")

    def test_tela_skips_broken_ref2va_release_and_checks_the_replacement(self):
        latest = {"tag_name": "v0.6.1", "draft": False, "prerelease": False}
        digest = release.TELA_VERIFIED_SHA256["v0.6.0"]
        asset = {"name": release.TELA_TARBALL, "digest": "sha256:" + digest}
        fallback = dict(latest, tag_name="v0.6.0", assets=[asset])
        with patch.object(release, "github_json", side_effect=[latest, fallback]) as api:
            self.assertEqual(release.tela_release()[1:], (digest, "v0.6.0"))
            self.assertEqual(api.call_args_list, [call("releases/latest", repo=release.TELA_REPO),
                                                  call("releases/tags/v0.6.0", repo=release.TELA_REPO)])

    def test_tela_serve_skips_drain_only_on_supported_releases(self):
        def metadata(tag):
            digest = release.TELA_VERIFIED_SHA256.get(tag, "c" * 64)
            asset = {"name": release.TELA_TARBALL, "digest": "sha256:" + digest}
            return {"tag_name": tag, "draft": False, "prerelease": False, "assets": [asset]}

        for requested, latest, expected in [
            ("v0.6.0", None, []), ("v0.6.1", None, []), ("v0.6.2", None, ["0"]),
            ("", "v0.6.1", []), ("", "v0.6.2", ["0"]), ("", "v0.6.3", ["0"]),
        ]:
            with self.subTest(requested=requested, latest=latest), \
                 patch.dict(release.os.environ, SPLIT_TELA_VERSION=requested), \
                 patch.object(release, "github_json", side_effect=[metadata(requested or latest), metadata("v0.6.0")]):
                _, _, tag = release.tela_release()
                release.os.environ["SPLIT_TELA_VERSION"] = tag
                worker = runpy.run_path(str(Path(release.__file__).with_name("tela.py")))
                spec = {"mode": "fl2va", "checkpoint": "test.safetensors"}
                cmd = worker["build_serve_command"](spec)
                self.assertEqual([cmd[i + 1] for i, arg in enumerate(cmd) if arg == "--drain-timeout-s"], expected)
                self.assertNotIn("--drain-timeout-s", worker["build_serve_command"](spec, listen=None))

    def test_tela_requires_a_stable_release_with_verifiable_linux_asset(self):
        asset = {"name": release.TELA_TARBALL, "digest": "sha256:" + "a" * 64}
        data = {"tag_name": "v0.5.20", "draft": False, "prerelease": False, "assets": [asset]}
        for change in ({"draft": True}, {"prerelease": True}, {"assets": []},
                       {"assets": [dict(asset, digest=None)]}, {"assets": [dict(asset, digest="sha256:abc")]}):
            with self.subTest(change=change), patch.object(release, "github_json", return_value=data | change), \
                 self.assertRaises(ValueError):
                release.tela_release()

        for tag in ("v0.6.0", "v0.6.3", "v0.6.4"):
            with self.subTest(tag=tag), patch.object(release, "github_json", return_value=dict(data, tag_name=tag)), \
                 self.assertRaisesRegex(ValueError, "differs from the verified SHA-256"):
                release.tela_release()

        with patch.dict(release.os.environ, SPLIT_TELA_VERSION="v0.5.19"), \
             patch.object(release, "github_json", return_value=dict(data, tag_name="v0.5.19")), \
             self.assertRaisesRegex(ValueError, "RelayVSR X4.*v0.5.20"):
            release.tela_release()

    def test_resolves_tag_not_moving_target_branch(self):
        """Resolve the release tag rather than its moving branch for each empty local default."""
        sha = "a" * 40
        data = {"tag_name": "stable/1", "target_commitish": "master", "draft": False, "prerelease": False}
        for env in ({}, {release.REVISION_ENV: ""}, {release.REVISION_ENV: " \t"}):
            with self.subTest(env=env), patch.dict(release.os.environ, env), \
                 patch.object(release, "github_json", side_effect=[data, {"sha": sha}]) as api:
                self.assertEqual(release.comfy_revision(local=True), sha)
            self.assertEqual(api.call_args_list, [call("releases/latest"), call("commits/refs%2Ftags%2Fstable%2F1")])

    def test_unusable_releases_stop_the_deployment(self):
        """Stop on API failures, unpublished releases, missing tags, or invalid SHAs."""
        stable = {"tag_name": "v1", "draft": False, "prerelease": False}
        for responses in ([OSError("offline")], [HTTPError(release.API, 401, "Unauthorized", {}, None)],
                          [dict(stable, draft=True)], [dict(stable, prerelease=True)],
                          [stable, OSError("tag missing")], [stable, {"sha": "master"}]):
            with self.subTest(responses=responses), patch.object(release, "github_json", side_effect=responses):
                with self.assertRaises((RuntimeError, ValueError)):
                    release.comfy_revision(local=True)

    def test_container_without_image_revision_fails_offline(self):
        """Reject missing container revisions without contacting GitHub."""
        for env in ({}, {release.REVISION_ENV: ""}, {release.REVISION_ENV: " \t"}):
            with self.subTest(env=env), patch.dict(release.os.environ, env, clear=True), \
                 patch.object(release, "github_json") as api:
                with self.assertRaises(ValueError):
                    release.comfy_revision(local=False)
                api.assert_not_called()

    def test_explicit_revision_is_reused_locally_and_remotely_without_github(self):
        """Reuse valid explicit SHAs and reject invalid values without release discovery."""
        for local in (True, False):
            for sha in ("a" * 40, "main", "A" * 40):
                with self.subTest(local=local, sha=sha), \
                     patch.dict(release.os.environ, {release.REVISION_ENV: sha}), \
                     patch.object(release, "github_json") as api:
                    if sha == "a" * 40:
                        self.assertEqual(release.comfy_revision(local=local), sha)
                    else:
                        with self.assertRaises(ValueError):
                            release.comfy_revision(local=local)
                    api.assert_not_called()

    def test_ace_reference_lookup_failure_never_falls_back_to_a_previous_revision(self):
        with patch.dict(release.os.environ, {release.ACE_REFERENCE_REVISION_ENV: "a" * 40}):
            for response in (OSError("offline"), IncompleteRead(b"partial", 50),
                             HTTPError(release.API, 404, "Not Found", {}, None),
                             ValueError("invalid JSON"), {}, None, {"sha": None}, {"sha": "main"}):
                with (self.subTest(response=response), patch.object(release, "github_json", side_effect=[response]),
                      self.assertRaisesRegex((RuntimeError, ValueError), "ComfyUI-ACE-Music-Reference.*main")):
                    release.ace_reference_revision(local=True)

    def test_ace_reference_container_needs_a_valid_image_revision_offline(self):
        for env in ({}, {release.ACE_REFERENCE_REVISION_ENV: "main"}):
            with (self.subTest(env=env), patch.dict(release.os.environ, env, clear=True),
                  patch.object(release, "github_json") as api, self.assertRaises(ValueError)):
                release.ace_reference_revision(local=False)
            api.assert_not_called()

    def test_github_uses_available_token_without_requiring_one(self):
        """Authenticate only when a supported token is present."""
        for key in (None, "GH_TOKEN", "GITHUB_TOKEN"):
            with self.subTest(key=key), patch.dict(release.os.environ, {key: "test-token"} if key else {}), \
                 patch.object(release, "urlopen") as request, \
                 patch.object(release.json, "load", return_value={"ok": True}):
                self.assertEqual(release.github_json("releases/latest"), {"ok": True})
                sent = request.call_args.args[0]
                self.assertEqual(sent.get_header("Authorization"), "Bearer test-token" if key else None)

    def test_gpu_verification_requires_a_revision_before_resolving_an_image(self):
        """Keep absent and empty verification SHAs invalid regardless of local dotenv contents."""
        script = Path(__file__).resolve().parents[2] / "scripts/verify_split_gpus.py"
        for env in ({}, {release.REVISION_ENV: ""}, {release.REVISION_ENV: " \t"}):
            with self.subTest(env=env), patch.dict(release.os.environ, env), \
                 patch("dotenv.load_dotenv"), \
                 patch("modal.is_local", return_value=True), \
                 patch.object(release, "github_json", side_effect=AssertionError("Unexpected GitHub lookup")), \
                 self.assertRaisesRegex(ValueError, release.REVISION_ENV):
                runpy.run_path(str(script))
