"""Resolve upstream releases on the deploying machine."""

import json
import os
import re
from http.client import HTTPException
from urllib.parse import quote
from urllib.request import Request, urlopen


REVISION_ENV = "SPLIT_COMFYUI_REVISION"
API = "https://api.github.com/repos"
ACE_REFERENCE_REPO = "hndrr/ComfyUI-ACE-Music-Reference"
ACE_REFERENCE_REVISION_ENV = "SPLIT_ACE_REFERENCE_REVISION"
TELA_REPO = "sfumato-ai/tela"
TELA_TARBALL = "tela-linux-x86_64.tar.gz"
# Also check previously verified binaries independently of GitHub's live metadata.
TELA_VERIFIED_SHA256 = {
    "v0.5.20": "dab5251d125615d40a5582885b649e90bce7a2dab7bdd65ddb8ecf45065046ca",
    "v0.5.23": "0f7e0c457a3b0cc5cba17e01085990e8bca810f8dfb28a7c32c1dc8df304c917",
    "v0.5.24": "ad4cf416ee8052405a18fe870737ced2d84da8bf46535bbe07962b94e6ec30a4",
    "v0.5.25": "5a637c0274550dbd05b4815f882a1ee868700a0629ec0570342f71ca720c411b",
    "v0.6.0": "bdf62398474f58caf9c30caf277527145fef3dfffe404d920e2fd5c83564a5f4",
    "v0.6.1": "265fb60569fff1948731a032e005fd6744498f740cf517f0d237d2cab4b0be03",
    "v0.6.2": "c37eb9cfb9a9652255eb64b4d6152e568e1908f19ba3d81e953e8039357679fe",
    "v0.6.3": "d96497dcbb8c9d11392de5737e4914a652366796f8f5e2db6816a799f9eef363",
    "v0.6.4": "82a99888305b3caa8af5768b2294f10c4b717747c42e61f04afc63e3c77ee183",
}


def github_json(path, *, repo="Comfy-Org/ComfyUI"):
    """Read repository metadata using an optional local GitHub token."""
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(f"{API}/{repo}/{path}", headers=headers)
    with urlopen(request, timeout=15) as response:
        return json.load(response)


def comfy_revision(*, local):
    """Validate the selected SHA; only a local deployment without one resolves Latest."""
    sha = os.environ.get(REVISION_ENV, "").strip()
    if local and not sha:
        try:
            release = github_json("releases/latest")
            tag = release["tag_name"]
            if release["draft"] or release["prerelease"] or not tag:
                raise ValueError("expected a published stable release")
            # target_commitish can be a branch. Resolve the tag as a commit,
            # including when the tag is annotated.
            ref = quote(f"refs/tags/{tag}", safe="")
            sha = github_json(f"commits/{ref}")["sha"]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise RuntimeError(
                "Cannot resolve the latest stable ComfyUI release; check GitHub access/token "
                f"or set {REVISION_ENV} to a known commit SHA"
            ) from exc
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("Missing or invalid split ComfyUI commit SHA")
    if local:
        print(f"Split ComfyUI revision: {sha}", flush=True)
    return sha


def ace_reference_revision(*, local):
    """Resolve main once per deployment and reuse the image SHA at container startup."""
    if local:
        ref = quote("refs/heads/main", safe="")
        try:
            commit = github_json(f"commits/{ref}", repo=ACE_REFERENCE_REPO)
        except (OSError, ValueError, HTTPException) as exc:
            raise RuntimeError(f"Cannot resolve {ACE_REFERENCE_REPO} main on GitHub: {exc}") from exc
        sha = commit.get("sha") if isinstance(commit, dict) else None
    else:
        sha = os.environ.get(ACE_REFERENCE_REVISION_ENV)
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError(f"Missing or invalid commit SHA for {ACE_REFERENCE_REPO} main")
    if local:
        print(f"Split {ACE_REFERENCE_REPO} main revision: {sha}", flush=True)
    return sha


def tela_release():
    """Resolve a stable release and its Linux asset digest."""
    requested = os.environ.get("SPLIT_TELA_VERSION", "").strip()
    ref = f"tags/{quote(requested, safe='')}" if requested else "latest"
    release = github_json(f"releases/{ref}", repo=TELA_REPO)
    if not requested and release["tag_name"] == "v0.6.1":
        # Ref2VA with an image fails with "cannot upgrade shared ledger gate".
        print("Skipping Tela v0.6.1 due to a Ref2VA regression", flush=True)
        ref = "tags/v0.6.0"
        release = github_json(f"releases/{ref}", repo=TELA_REPO)
    tag = release["tag_name"]
    if release["draft"] or release["prerelease"] or not tag:
        raise ValueError(f"Expected a published stable Tela release for {ref}")
    version = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", tag)
    if version and tuple(map(int, version.groups())) < (0, 5, 20):
        raise ValueError(f"RelayVSR X4 and the tela/engine.h C API require Tela v0.5.20 or later, got {tag}")
    asset = next((a for a in release["assets"] if a["name"] == TELA_TARBALL), {})
    digest = re.fullmatch(r"sha256:([0-9a-f]{64})", asset.get("digest") or "")
    if not digest:
        raise ValueError(f"Tela {tag} requires {TELA_TARBALL} with a SHA-256 digest")
    if tag in TELA_VERIFIED_SHA256 and digest[1] != TELA_VERIFIED_SHA256[tag]:
        raise ValueError(f"Tela {tag} {TELA_TARBALL} differs from the verified SHA-256")
    print(f"Split Tela release: {tag}", flush=True)
    return f"https://github.com/{TELA_REPO}/releases/download/{quote(tag, safe='')}/{TELA_TARBALL}", digest[1], tag
