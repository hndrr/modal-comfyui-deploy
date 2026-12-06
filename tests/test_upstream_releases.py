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
        }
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
            self.assertIn("https://example.org/releases/", body)
            issues.append({"state": "open", "body": body})
            created.append(command[command.index("--title") + 1])

        with patch.object(watcher, "api_items", side_effect=read_items), \
             patch.object(watcher.subprocess, "run", side_effect=create_issue):
            watcher.notify_releases(repository, start)
            watcher.notify_releases(repository, start)
        self.assertEqual(created, [
            "ComfyUI v4 の安定版が公開されました",
            "ComfyUI v6 の安定版が公開されました",
            "tela v4 の安定版が公開されました",
        ])
