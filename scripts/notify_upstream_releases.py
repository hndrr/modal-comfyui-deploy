"""Open GitHub issues for stable releases and updates to pinned video engines and model files."""

import hashlib
import json
import os
import re
import subprocess
import tomllib
from dataclasses import dataclass
from datetime import datetime
from functools import cache
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote
from urllib.request import urlopen

from comfy_split import flashvsr, seedvr2


UPSTREAMS = ("Comfy-Org/ComfyUI", "sfumato-ai/tela", "artokun/comfyui-mcp")
COMFY, TELA, MCP = UPSTREAMS
MODAL = "pypi/modal"
SCOPE = {
    COMFY: "通常構成と Split の起動、カスタムノード、既存ワークフローの生成。",
    TELA: "Tela 本体は Split のデプロイ時に安定版を選択します。今回追加・変更された生成モード、"
          "引数、プリセットを generate_h3 や Studio に公開するか、この Issue で判断します。"
          "既存の画像・動画生成、GPU と量子化設定への影響も確認します。",
    MCP: "Split のワークフロー編集・ノード照会。上流のツールや引数をリモート MCP で公開できるか。",
    MODAL: "CLI と各イメージの SDK。通常構成・Split の起動、Volume 操作、HTTP 中継。",
}
ENGINES = (
    ("stable-diffusion.cpp", seedvr2.ENGINE_REPO, seedvr2.ENGINE_REV, "SeedVR2 3B の sd-cli・DGL スクリプトと L40S 向け CUDA ビルド。"),
    ("FlashVSR+", flashvsr.ENGINE_REPO, flashvsr.SOURCE_REV, "FlashVSR+ Turbo の推論コード・依存パッケージと L40S での2倍アップスケール。"),
)
MODELS = (
    ("SeedVR2 3B", seedvr2.MODEL_REPO, seedvr2.MODEL_REV, seedvr2.MODEL_FILES),
    ("FlashVSR+ Turbo", flashvsr.MODEL_REPO, flashvsr.MODEL_REV, flashvsr.MODEL_FILES),
)


@dataclass
class Release:
    source: str
    tag: str
    key: str
    published: str
    url: str
    notes: str = ""
    previous: str = ""


def gh_json(endpoint):
    return json.loads(subprocess.check_output(["gh", "api", endpoint], text=True, stderr=subprocess.PIPE))


def api_items(endpoint):
    output = subprocess.check_output(["gh", "api", "--paginate", "--slurp", endpoint], text=True)
    return [item for page in json.loads(output) for item in page]


@cache
def upstream_file(repo, path, ref):
    endpoint = f"repos/{repo}/contents/{path}?ref={quote(ref, safe='')}"
    result = subprocess.run(["gh", "api", "-H", "Accept: application/vnd.github.raw+json", endpoint],
                            text=True, capture_output=True)
    if result.returncode and "(HTTP 404)" in result.stderr:
        return ""
    result.check_returncode()
    return result.stdout


def web_json(url):
    with urlopen(url, timeout=30) as response:
        return json.load(response)


def stable_releases():
    for upstream in UPSTREAMS:
        releases = api_items(f"repos/{upstream}/releases?per_page=100")
        previous = ""
        for r in sorted(releases, key=lambda r: (r["published_at"] or "", r["id"])):
            if r["draft"] or r["prerelease"]:
                continue
            yield Release(upstream, r["tag_name"], str(r["id"]), r["published_at"], r["html_url"], r.get("body") or "", previous)
            previous = r["tag_name"]

    releases = []
    for version, files in web_json("https://pypi.org/pypi/modal/json")["releases"].items():
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*(?:\.post[0-9]+)?", version) or not any(not f["yanked"] for f in files):
            continue
        published = min(f["upload_time_iso_8601"] for f in files)
        releases.append(Release(MODAL, version, version, published, f"https://pypi.org/project/modal/{version}/"))
    yield from sorted(releases, key=lambda r: r.published)


def excerpts(notes, limit=6):
    """Quote upstream text without importing GitHub mentions, HTML or issue-control markers."""
    lines = []
    github_target = (r"(?:(?:(?:https?:)?//)?(?:(?:www|api)\.)?github\.com/[^\s<>)\]]+"
                     r"|/(?:[\w.-]+/[\w.-]+/)?(?:pulls?|issues|discussions)/\d+[^\s<>)\]]*)")
    for line in notes.splitlines():
        line = line.strip()
        if re.match(r"^#+\s*(new contributors|contributors)\b", line, re.I):
            break
        if not line or line.startswith(("#", "<", "```")) or re.match(r"^\W*(full changelog|compare changes)\b", line, re.I):
            continue
        line = re.sub(r"^[-*]\s+", "", line)
        # Keep the change description; posting the upstream PR link creates a backlink there.
        line = re.sub(r"\s+by @\S+ in https?://github\.com/\S+", "", line, flags=re.I)
        line = re.sub(r"\[([^\]]*)\]\(<?" + github_target + r">?\)", r"\1", line, flags=re.I)
        line = re.sub(github_target, "", line, flags=re.I)
        line = re.sub(r"(?:[\w.-]+/[\w.-]+)?#\d+\b|(?<!\w)GH-\d+\b", "", line, flags=re.I)
        line = re.sub(r"(?<!\w)@[\w-]+(?:/[\w-]+)?(?:\[bot\])?", "", line)
        line = re.sub(r"\(\s*\)|<>|\[\s*\]", "", line).strip()
        if not line:
            continue
        line = line.replace("@", "@\u200b").replace("<", "&lt;").replace(">", "&gt;")
        lines.append("> " + (line[:397] + "…" if len(line) > 400 else line))
        if len(lines) == limit:
            break
    return "\n\n".join(lines)


def compare(repo, base, head):
    span = f"{quote(base, safe='')}...{quote(head, safe='')}"
    link = f"https://github.com/{repo}/compare/{span}"
    try:
        diff = gh_json(f"repos/{repo}/compare/{span}")
    except subprocess.CalledProcessError as error:
        if "(HTTP 404)" not in (error.stderr or ""):
            raise
        return f"[コミット差分]({link})。GitHub で比較元・比較先を解決できませんでした。"
    titles = [c["commit"]["message"].splitlines()[0] for c in diff["commits"]]
    titles = [s for s in titles if not re.match(r"^(chore:\s*)?release v?\d", s, re.I)]
    summary = excerpts("\n".join(titles[-6:]))
    return f"[変更先に含まれるコミット {diff['ahead_by']} 件]({link})" + ("\n\n" + summary if summary else "")


def comfy_versions(tag):
    versions = {}
    for filename, names in (("requirements.txt", ("comfyui-frontend-package", "comfy-kitchen")),
                            ("manager_requirements.txt", ("comfyui-manager",))):
        contents = upstream_file(COMFY, filename, tag) if tag else ""
        requirements = [line.partition("#")[0].strip() for line in contents.splitlines()]
        for name in names:
            pattern = name.replace("-", "[-_.]") + r"(?![\w.-])\s*(.*)"
            specs = [m[1].strip().removeprefix("==") or "固定なし" for line in requirements
                     if (m := re.fullmatch(pattern, line, re.I))]
            versions[name] = " / ".join(specs)
    return versions


def release_body(r):
    base = r.previous
    notes = r.notes
    url = f"[公式リリース]({r.url})"
    if r.source == MODAL:
        deps = tomllib.loads(Path("pyproject.toml").read_text())["project"]["dependencies"]
        base = next(d.removeprefix("modal==") for d in deps if d.startswith("modal=="))
        changelog = upstream_file("modal-labs/modal-client", "py/CHANGELOG.md", "HEAD")
        section = re.search(rf"^### {re.escape(r.tag)}(?= |$)[^\n]*\n(.*?)(?=^#{{1,3}} |\Z)", changelog, re.S | re.M)
        notes = section[1].replace("](/docs/", "](https://modal.com/docs/") if section else ""
        url += " · [Python SDK の変更履歴](https://modal.com/docs/sdk/py/releases)"
    elif r.source == MCP:
        base = "v" + json.loads(Path("mcp/package.json").read_text())["dependencies"]["comfyui-mcp"]
    baseline = "直前の安定版" if r.source in (COMFY, TELA) else "リポジトリの固定版"
    text = (f"@hndrr {baseline} `{base or '不明'}` → 今回 `{r.tag}`（公開 {r.published[:10]} UTC）\n\n"
            f"{url}\n\n## 公式の変更内容（抜粋）\n\n"
            f"{excerpts(notes) or 'この版の変更説明は公式ノートに掲載されていません。'}")
    if r.source != MODAL and base and base != r.tag:
        text += f"\n\n## {baseline}からの差分\n\n" + compare(r.source, base, r.tag)
    if r.source == COMFY:
        old, new = comfy_versions(base), comfy_versions(r.tag)
        text += ("\n\n## Split が採用する依存の組み合わせ\n\n"
                 f"| パッケージ | {base or '比較元なし'} | {r.tag} |\n|---|---|---|\n")
        for name in ("comfyui-frontend-package", "comfyui-manager", "comfy-kitchen"):
            text += f"| {name} | {old[name] or '指定なし'} | {new[name] or '指定なし'} |\n"
        text += (f"\n[本体の依存](https://github.com/{COMFY}/blob/{r.tag}/requirements.txt) · "
                 f"[Manager の依存](https://github.com/{COMFY}/blob/{r.tag}/manager_requirements.txt)。"
                 "実際のデプロイで SHA を指定した場合はそのコミットの組み合わせを使います。")
    return text + f"\n\n## この環境で確認する箇所\n\n{SCOPE[r.source]}"


def marker(source, key):
    return f"<!-- upstream-release {source} {key} -->"


def post(repository, title, body, key):
    with NamedTemporaryFile("w", encoding="utf-8") as f:
        f.write(body + "\n\n" + key + "\n")
        f.flush()
        subprocess.run(["gh", "issue", "create", "--repo", repository, "--title", title, "--body-file", f.name], check=True)


def model_files(info, files):
    # Compare the weights actually downloaded by the image. Ignore model-card and other variant changes.
    return {s["rfilename"]: (s.get("lfs") or {}).get("sha256") or s["blobId"]
            for s in info["siblings"] if s["rfilename"] in files}


def pinned_updates(seen):
    for name, repo, pin, scope in ENGINES:
        head = gh_json(f"repos/{repo}/commits/HEAD")["sha"]
        key = marker(repo, head)
        if head == pin or key in seen:
            continue
        body = (f"@hndrr 採用中の固定 SHA `{pin[:12]}` → 上流 HEAD `{head[:12]}`\n\n"
                f"{compare(repo, pin, head)}\n\n## この環境で確認する箇所\n\n{scope}")
        yield f"{name} の推論エンジンに更新があります（{head[:7]}）", body, key

    for name, repo, pin, paths in MODELS:
        url = f"https://huggingface.co/api/models/{repo}/revision"
        latest = web_json(f"{url}/main?blobs=true")
        head = latest["sha"]
        if head == pin:
            continue
        old = model_files(web_json(f"{url}/{pin}?blobs=true"), paths)
        new = model_files(latest, paths)
        changed = [p for p in paths if old.get(p) != new.get(p)]
        if not changed:
            continue
        # A later README-only commit has the same weight signature.
        signature = hashlib.sha256(json.dumps(new, sort_keys=True).encode()).hexdigest()
        key = marker(f"hf/{repo}", signature)
        if key in seen:
            continue
        body = (f"@hndrr {name} の専用ワーカーが取得するモデルファイルに差分があります。\n\n"
                f"[採用中の {pin[:12]}](https://huggingface.co/{repo}/tree/{pin}) → "
                f"[更新先の {head[:12]}](https://huggingface.co/{repo}/tree/{head})\n\n"
                "| モデルファイル | 差分 |\n|---|---|\n")
        for path in changed:
            change = "削除" if path not in new else "追加" if path not in old else "内容変更"
            body += f"| `{path}` | {change} |\n"
        body += "\n既存のエンジンでの重み読み込み、2倍アップスケールの出力・フレーム数・音声保持を確認します。"
        yield f"{name} の Hugging Face モデルに更新があります（{head[:7]}）", body, key


def notify_releases(repository, installed_at):
    issues = api_items(f"repos/{repository}/issues?state=all&creator=github-actions%5Bbot%5D&per_page=100")
    seen = {line for issue in issues if "pull_request" not in issue for line in (issue["body"] or "").splitlines()
            if line.startswith("<!-- upstream-release ")}
    count = 0
    for r in stable_releases():
        key = marker(r.source, r.key)
        if key in seen or datetime.fromisoformat(r.published) <= installed_at:
            continue
        name = "Modal SDK" if r.source == MODAL else r.source.split("/")[1]
        title = (f"{name} {r.tag} の変更を MCP・Studio に反映するか確認する" if r.source == TELA
                 else f"{name} {r.tag} の安定版が公開されました")
        post(repository, title, release_body(r), key)
        seen.add(key)
        count += 1
    for title, body, key in pinned_updates(seen):
        post(repository, title, body, key)
        seen.add(key)
        count += 1
    print(f"Created {count} release issue(s).")


if __name__ == "__main__":
    repository = os.environ["GITHUB_REPOSITORY"]
    created = subprocess.check_output(
        ["gh", "api", f"repos/{repository}/actions/workflows/upstream-releases.yml", "--jq", ".created_at"],
        text=True,
    ).strip()
    print(f"Watching releases published after {created}.", flush=True)
    notify_releases(repository, datetime.fromisoformat(created))
