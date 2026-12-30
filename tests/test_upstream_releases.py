import io
import json
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from scripts import notify_upstream_releases as watcher


class UpstreamReleaseTests(unittest.TestCase):
    def test_external_references_stay_out_of_quoted_changes(self):
        notes = ("- [Improve sampling](https://github.com/example/upstream/pull/12) (#12)\n"
                 "- [Fix caching](/example/other/issues/34) (example/other#34)\n"
                 "- Reduce memory by @contributor in https://github.com/example/upstream/pull/56\n"
                 "- https://github.com/example/other/issues/78#issuecomment-1\n"
                 "- @example/team")
        self.assertEqual(watcher.excerpts(notes), "> Improve sampling\n\n> Fix caching\n\n> Reduce memory")

    def test_gradio_notifies_only_newer_stable_versions_and_reports_meteorjson(self):
        file = {"upload_time_iso_8601": "2026-12-02T00:00:00Z", "yanked": False}
        releases = {v: [file] for v in ("6.8.0", "6.9.0", "6.9.0.post1", "6.10.0", "6.11.0rc1")}
        releases["6.11.0"] = [dict(file, yanked=True)]
        pypi = {
            "https://pypi.org/pypi/gradio/json": {"releases": releases},
            "https://pypi.org/pypi/gradio/6.9.0.post1/json": {"info": {"requires_dist": ["meteorjson>=3"]}},
            "https://pypi.org/pypi/gradio/6.10.0/json": {"info": {"requires_dist": ["other"]}},
        }
        changelog = ("## 6.10.0\n### Fixes\n"
                     "- [#23](https://github.com/example/project/pull/23) Update UI. Thanks @author!\n"
                     "## 6.9.0\n- Old change")
        with (
            patch.object(Path, "read_text", return_value='[project]\ndependencies = ["gradio==6.9.0"]'),
            patch.object(watcher, "web_json", side_effect=pypi.__getitem__),
            patch.object(watcher, "upstream_file", return_value=changelog),
            patch.object(watcher, "compare", side_effect=AssertionError("PyPI is not a GitHub repository")),
        ):
            patch_release, minor = watcher.stable_releases(watcher.GRADIO)
            self.assertEqual(patch_release.tag, "6.9.0.post1")
            self.assertIn("`meteorjson` の指定があります", watcher.release_body(patch_release))
            body = watcher.release_body(minor)
            self.assertIn("固定版 `6.9.0` → 今回 `6.10.0`", body)
            self.assertIn("`meteorjson` の指定がありません", body)
            self.assertIn("> Update UI.", body)
            self.assertNotRegex(body, r"Old change|Thanks|@author|#23|/pull/")

    def test_catch_up_and_repeat_with_closed_issues(self):
        repository = "example/deploy"
        start = datetime.fromisoformat("2026-12-01T09:00:00+09:00")

        def release(number, day, **fields):
            return dict(id=number, tag_name=f"v{number}", published_at=f"2026-12-{day:02}T00:00:00Z",
                        html_url=f"https://example.org/releases/v{number}", prerelease=False, draft=False) | fields

        releases = {
            "Comfy-Org/ComfyUI": [
                release(6, 4), release(4, 3, body="## What's Changed\n- Fix sampling by @alice in https://github.com/test/repo/pull/10"), release(3, 2), release(2, 2, prerelease=True),
                release(1, 1), release(0, 1, published_at="2026-11-29T01:00:00Z"),
            ],
            "sfumato-ai/tela": [release(3, 1, published_at="2026-11-30T00:00:00Z"),
                                release(4, 4), release(5, 4, draft=True, published_at=None)],
            "artokun/comfyui-mcp": [release(4, 4), release(5, 4, prerelease=True)],
        }

        def file(day, *, yanked=False):
            return {"upload_time_iso_8601": f"2026-12-{day:02}T12:00:00Z", "yanked": yanked}

        pypi = {"releases": {
            "1.6.4": [{"upload_time_iso_8601": "2026-11-30T00:00:00Z", "yanked": False}, file(4)],
            "1.7.0": [file(3), file(4)], "1.7.0.post1": [file(4)],
            "1.8.0rc1": [file(4)], "1.8.0.dev2": [file(4)], "1.8.0": [file(4, yanked=True)],
            "1.8.1": [],
        }}
        # A previously handled release stays handled even after its issue was closed.
        issues = [{"state": "closed", "body": "<!-- upstream-release Comfy-Org/ComfyUI 3 -->"}]
        created = []

        def read_items(endpoint):
            if "/issues?" in endpoint:
                self.assertIn("state=all", endpoint)
                self.assertIn("creator=github-actions%5Bbot%5D", endpoint)
                return list(issues)
            upstream = endpoint.split("/releases?")[0].removeprefix("repos/")
            return releases[upstream]

        def create_issue(command, *, text):
            self.assertTrue(text)
            self.assertEqual(command[:3], ["gh", "issue", "create"])
            body = Path(command[command.index("--body-file") + 1]).read_text(encoding="utf-8")
            self.assertIn("@hndrr", body)
            if "Modal SDK" in command[command.index("--title") + 1]:
                self.assertIn("https://pypi.org/project/modal/", body)
                self.assertIn("<!-- upstream-release pypi/modal ", body)
            else:
                self.assertIn("https://example.org/releases/", body)
            if command[command.index("--title") + 1].startswith("ComfyUI "):
                self.assertIn("直前の安定版 `v3` → 今回 `v4`", body)
                self.assertIn("今回 `v6`", body)
                self.assertIn("Fix sampling", body)
                self.assertNotIn("@alice", body)
                self.assertNotIn("/pull/10", body)
                self.assertIn("| comfyui-manager | 4.0 | 4.1 |", body)
                self.assertIn("| comfyui-frontend-package | 1.2 | 1.2 |", body)
                self.assertIn("| comfy-kitchen | 指定なし | 0.2 |", body)
            if command[command.index("--title") + 1].startswith("tela "):
                self.assertIn("直前の安定版 `v3` → 今回 `v4`", body)
                self.assertIn("sfumato-ai/tela/compare/v3...v4", body)
                self.assertIn("generate_h3 や Studio に公開するか", body)
            if command[command.index("--title") + 1].startswith("Modal SDK "):
                self.assertIn("今回 `1.7.0.post1`", body)
                self.assertIn("SDK note for 1.7.0", body)
                self.assertNotIn("Old SDK note", body)
            number = len(issues) + 1
            issues.append({"number": number, "state": "open", "body": body})
            created.append(command[command.index("--title") + 1])
            return f"https://github.com/{repository}/issues/{number}\n"

        def upstream_file(repo, path, tag):
            if path == "py/CHANGELOG.md":
                return "### 1.7.0 (2026-12-01)\nSDK note for 1.7.0\n### 1.6.4\nOld SDK note"
            if path == "manager_requirements.txt":
                return "comfyui_manager==" + ("4.0" if tag == "v3" else "4.1")
            return "comfyui-frontend-package==1.2 # comment\n" + ("" if tag == "v3" else "comfy-kitchen==0.2")

        with (
            patch.object(watcher, "api_items", side_effect=read_items),
            patch.object(watcher, "upstream_file", side_effect=upstream_file),
            patch.object(watcher, "gh_json", return_value={"ahead_by": 1, "commits": [{"commit": {"message": "Fix sampler"}}]}),
            patch.object(watcher, "pinned_updates", return_value=()),
            patch.object(watcher, "urlopen", side_effect=lambda *a, **kw: io.BytesIO(json.dumps(pypi).encode())),
            patch.object(watcher.subprocess, "check_output", side_effect=create_issue),
        ):
            watcher.notify_releases(repository, start)
            watcher.notify_releases(repository, start)
        self.assertEqual(created, [
            "ComfyUI の安定版の更新を確認する",
            "tela の更新を MCP・Studio に反映するか確認する",
            "comfyui-mcp の安定版の更新を確認する",
            "Modal SDK の安定版の更新を確認する",
        ])

    def test_follow_up_uses_open_issue_and_starts_a_new_one_after_closure(self):
        source = watcher.TELA
        issue = {"number": 12, "state": "open", "comments": 1, "body": watcher.marker(source, "1") + "\r\n"}
        current = {"state": "open"}
        comments = [{"user": {"login": "contributor"}, "body": watcher.marker(source, "2")}]
        releases = [watcher.Release(source, "v2", "2", "2026-12-02T00:00:00Z", "https://example.org/v2")]
        start = datetime.fromisoformat("2026-12-01T00:00:00Z")
        commands = []

        def send(command, *, text):
            body = Path(command[command.index("--body-file") + 1]).read_text()
            commands.append(command[2:4])
            if command[2] == "comment":
                comments.append({"user": {"login": "github-actions[bot]"}, "body": body})
            return "https://github.com/example/deploy/issues/13"

        with (
            patch.object(watcher, "api_items", side_effect=lambda url: comments if "/comments?" in url else [issue]),
            patch.object(watcher, "gh_json", return_value=current) as read_issue,
            patch.object(watcher, "stable_releases", side_effect=lambda repo: releases if repo == source else ()),
            patch.object(watcher, "pinned_updates", return_value=()),
            patch.object(watcher.subprocess, "check_output", side_effect=send),
        ):
            watcher.notify_releases("example/deploy", start)
            watcher.notify_releases("example/deploy", start)
            # The listing still says open when the issue has closed before publication.
            current["state"] = "closed"
            releases.append(watcher.Release(source, "v3", "3", "2026-12-03T00:00:00Z", "https://example.org/v3"))
            watcher.notify_releases("example/deploy", start)
        self.assertEqual(commands, [["comment", "12"], ["create", "--title"]])
        self.assertEqual([c.args for c in read_issue.call_args_list], [("repos/example/deploy/issues/12",)] * 2)

    def test_pinned_engines_and_model_files(self):
        def hub(head, *, turbo="new", note="v2"):
            return {"sha": head, "siblings": [
                {"rfilename": "turbo/dit.safetensors", "lfs": {"sha256": turbo}},
                {"rfilename": "README.md", "blobId": note},
            ]}

        latest = hub("model-head")
        def get_model(url):
            return latest if "/main?" in url else hub("model-pin", turbo="old", note="v1")

        with (
            patch.object(watcher, "ENGINES", [("test engine", "test/engine", "pin", "アップスケール")]),
            patch.object(watcher, "MODELS", [("Turbo", "test/model", "model-pin", ["turbo/dit.safetensors"])]),
            patch.object(watcher, "gh_json", side_effect=lambda url: {"sha": "head"} if url.endswith("/HEAD") else
                         {"ahead_by": 1, "commits": [{"commit": {"message": "Optimize CUDA upscale (#123)"}}]}),
            patch.object(watcher, "web_json", side_effect=get_model),
        ):
            engine, model = list(watcher.pinned_updates(set()))
            self.assertIn("Optimize CUDA upscale", engine[2])
            self.assertNotIn("#123", engine[2])
            self.assertNotIn("/issues/123", engine[2])
            self.assertIn("turbo/dit.safetensors", model[2])
            self.assertNotIn("README.md", model[2])
            seen = {engine[3], model[3]}
            latest = hub("readme-only-change")
            self.assertEqual(list(watcher.pinned_updates(seen)), [])
            latest = hub("another-head", turbo="old")
            self.assertEqual(list(watcher.pinned_updates({engine[3]})), [])
            latest = {"sha": "removed", "siblings": []}
            removed, = watcher.pinned_updates(seen)
            self.assertIn("削除", removed[2])
