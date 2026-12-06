"""Notify the repository owner once per stable upstream release published after installation."""

import json
import os
import subprocess
from datetime import datetime
from tempfile import NamedTemporaryFile


UPSTREAMS = ("Comfy-Org/ComfyUI", "sfumato-ai/tela")


def api_items(endpoint):
    output = subprocess.check_output(
        ["gh", "api", "--paginate", "--slurp", endpoint],
        text=True,
    )
    return [item for page in json.loads(output) for item in page]


def notify_releases(repository, installed_at):
    issues = api_items(
        f"repos/{repository}/issues?state=all&creator=github-actions%5Bbot%5D&per_page=100",
    )
    seen = {
        line
        for issue in issues if "pull_request" not in issue
        for line in (issue["body"] or "").splitlines()
        if line.startswith("<!-- upstream-release ")
    }
    count = 0
    for upstream in UPSTREAMS:
        releases = api_items(f"repos/{upstream}/releases?per_page=100")
        stable = [release for release in releases if not release["draft"] and not release["prerelease"]]
        for release in sorted(stable, key=lambda r: r["published_at"]):
            marker = f"<!-- upstream-release {upstream} {release['id']} -->"
            if marker in seen or datetime.fromisoformat(release["published_at"]) <= installed_at:
                continue
            title = f"{upstream.split('/')[1]} {release['tag_name']} の安定版が公開されました"
            with NamedTemporaryFile("w", encoding="utf-8") as body:
                body.write(f"@hndrr 新しい安定版が公開されました。\n\n"
                           f"[公式リリースノート]({release['html_url']})\n\n{marker}\n")
                body.flush()
                subprocess.run(["gh", "issue", "create", "--repo", repository,
                                "--title", title, "--body-file", body.name], check=True)
            seen.add(marker)
            count += 1
    print(f"Created {count} release issue(s).")


if __name__ == "__main__":
    repository = os.environ["GITHUB_REPOSITORY"]
    # GitHub keeps the workflow creation time across runs and edits.
    created = subprocess.check_output(
        ["gh", "api", f"repos/{repository}/actions/workflows/upstream-releases.yml", "--jq", ".created_at"],
        text=True,
    ).strip()
    print(f"Watching releases published after {created}.", flush=True)
    notify_releases(repository, datetime.fromisoformat(created))
