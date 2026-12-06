"""Notify the repository owner once per stable upstream release published after installation."""

import json
import os
import re
import subprocess
from datetime import datetime
from tempfile import NamedTemporaryFile
from urllib.request import urlopen


UPSTREAMS = ("Comfy-Org/ComfyUI", "sfumato-ai/tela", "artokun/comfyui-mcp")


def api_items(endpoint):
    output = subprocess.check_output(
        ["gh", "api", "--paginate", "--slurp", endpoint],
        text=True,
    )
    return [item for page in json.loads(output) for item in page]


def stable_releases():
    for upstream in UPSTREAMS:
        releases = api_items(f"repos/{upstream}/releases?per_page=100")
        for release in sorted(releases, key=lambda r: r["published_at"] or ""):
            if release["draft"] or release["prerelease"]:
                continue
            product = upstream.split("/")[1]
            yield (release["published_at"], f"{upstream} {release['id']}",
                   f"{product} {release['tag_name']}", release["html_url"])

    with urlopen("https://pypi.org/pypi/modal/json", timeout=30) as response:
        versions = json.load(response)["releases"]
    modal_releases = []
    for version, files in versions.items():
        # PyPI normalizes versions. Modal publishes final, post, and frequent dev builds.
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*(?:\.post[0-9]+)?", version):
            continue
        if not any(not file["yanked"] for file in files):
            continue
        published = min(file["upload_time_iso_8601"] for file in files)
        url = f"https://pypi.org/project/modal/{version}/"
        modal_releases.append((published, f"pypi/modal {version}", f"Modal SDK {version}", url))
    yield from sorted(modal_releases)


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
    for published, release_id, label, url in stable_releases():
        marker = f"<!-- upstream-release {release_id} -->"
        if marker in seen or datetime.fromisoformat(published) <= installed_at:
            continue
        title = f"{label} の安定版が公開されました"
        with NamedTemporaryFile("w", encoding="utf-8") as body:
            body.write(f"@hndrr 新しい安定版が公開されました。\n\n[公式リリース]({url})\n\n{marker}\n")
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
