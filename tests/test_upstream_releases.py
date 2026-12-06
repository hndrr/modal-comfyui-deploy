import io
import json
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from scripts import notify_upstream_releases as watcher


class UpstreamReleaseTests(unittest.TestCase):
    def test_catch_up_and_repeat_with_closed_issues(self):
        repository = "example/deploy"
        start = datetime.fromisoformat("2026-12-01T09:00:00+09:00")

        def release(number, day, **fields):
            return dict(id=number, tag_name=f"v{number}", published_at=f"2026-12-{day:02}T00:00:00Z",
                        html_url=f"https://example.org/releases/v{number}", prerelease=False, draft=False) | fields

        releases = {
            "Comfy-Org/ComfyUI": [
                release(6, 4), release(4, 3), release(3, 2), release(2, 2, prerelease=True),
                release(1, 1), release(0, 1, published_at="2026-11-29T01:00:00Z"),
            ],
            "sfumato-ai/tela": [release(4, 4), release(5, 4, draft=True, published_at=None)],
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

        def create_issue(command, *, check):
            self.assertTrue(check)
            body = Path(command[command.index("--body-file") + 1]).read_text(encoding="utf-8")
            self.assertIn("@hndrr", body)
            if "Modal SDK" in command[command.index("--title") + 1]:
                self.assertIn("https://pypi.org/project/modal/", body)
                self.assertIn("<!-- upstream-release pypi/modal ", body)
            else:
                self.assertIn("https://example.org/releases/", body)
            issues.append({"state": "open", "body": body})
            created.append(command[command.index("--title") + 1])

        with (
            patch.object(watcher, "api_items", side_effect=read_items),
            patch.object(watcher, "urlopen", side_effect=lambda *a, **kw: io.BytesIO(json.dumps(pypi).encode())),
            patch.object(watcher.subprocess, "run", side_effect=create_issue),
        ):
            watcher.notify_releases(repository, start)
            watcher.notify_releases(repository, start)
        self.assertEqual(created, [
            "ComfyUI v4 の安定版が公開されました",
            "ComfyUI v6 の安定版が公開されました",
            "tela v4 の安定版が公開されました",
            "comfyui-mcp v4 の安定版が公開されました",
            "Modal SDK 1.7.0 の安定版が公開されました",
            "Modal SDK 1.7.0.post1 の安定版が公開されました",
        ])
