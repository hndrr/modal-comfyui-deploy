"""Open GitHub issues for stable releases and updates to pinned video engines and model files."""

import hashlib
import json
import os
import re
import subprocess
import tomllib
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime
from functools import cache
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote
from urllib.request import urlopen

from comfy_split import flashvsr, music, relayvsr, voice


UPSTREAMS = ("Comfy-Org/ComfyUI", "sfumato-ai/tela", "artokun/comfyui-mcp")
COMFY, TELA, MCP = UPSTREAMS
AUDIO = "0xShug0/audio.cpp"
SPEECH = "nyosegawa/speech.cpp"
IRODORI = "nyosegawa/irodori-cpu"
AUDIO_PINS = {AUDIO: music.VERSION, SPEECH: voice.SPEECH_VERSION, IRODORI: voice.IRODORI_VERSION}
MODAL = "pypi/modal"
GRADIO = "pypi/gradio"
PYPI_NAMES = {MODAL: "Modal SDK", GRADIO: "Gradio"}
STABLE_VERSION = r"[0-9]+(?:\.[0-9]+)*(?:\.post[0-9]+)?"
SCOPE = {
    IRODORI: "Linux x64 CPU 配布物と SHA256SUMS、モデル・話者ファイルの互換性、voice と say の引数、WAV の形式と実測秒数。",
    SPEECH: "Linux x64 CPU 配布物と SHA256SUMS、Haas-ja-v1.5 の GGUF 互換性、verbatim の引数、区間・トークンの時刻付き JSON。",
    AUDIO: "CUDA 版のビルド、作曲と音源分離の引数・出力形式・尺、Irodori-TTS v5 の参照音声と指定尺、MioCodec v2 の声質変換。",
    COMFY: "通常構成と Split の起動、カスタムノード、既存ワークフローの生成。",
    TELA: "H3 と RelayVSR X2/X4 が使う共通の Tela は Split のデプロイ時に安定版を選択します。今回追加・変更された生成モード、"
          "引数、プリセットを generate_h3 や Studio に公開するか、この Issue で判断します。"
          "既存の画像・動画生成、GPU と量子化設定への影響も確認します。"
          "RelayVSR の C API と2倍・4倍拡大時の画角・時刻・音声を確認します。",
    MCP: "Split のワークフロー編集・ノード照会。上流のツールや引数をリモート MCP で公開できるか。",
    MODAL: "CLI と各イメージの SDK。通常構成・Split の起動、Volume 操作、HTTP 中継。",
    GRADIO: "更新時は `pyproject.toml` と `preserve_model.py` の固定版を揃え、`uv.lock` を更新します。"
            "ローカル版と Split でモデル保存、進捗表示、リセットを確認します。"
            "JSON 処理に使うライブラリの保守状況も確認します。",
}
ENGINES = (
    ("FlashVSR+", flashvsr.ENGINE_REPO, flashvsr.SOURCE_REV, "FlashVSR+ Turbo の推論コード・依存パッケージと L40S での2倍アップスケール。"),
)
MODELS = (
    ("RelayVSR X2/X4", relayvsr.MODEL_REPO, relayvsr.MODEL_REV, relayvsr.MODEL_FILES),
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
    notes_since: str = ""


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


def version_key(version):
    release, _, post = version.partition(".post")
    # PEP 440 treats 6.34 and 6.34.0 as equal before comparing post releases.
    parts = list(map(int, release.split(".")))
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts), int(post or -1)


def stable_releases(upstream):
    if upstream not in PYPI_NAMES:
        releases = api_items(f"repos/{upstream}/releases?per_page=100")
        previous = ""
        for r in sorted(releases, key=lambda r: (r["published_at"] or "", r["id"])):
            if r["draft"] or r["prerelease"]:
                continue
            if pin := AUDIO_PINS.get(upstream):
                # GitHub also labels some preview builds as ordinary releases.
                tag = r["tag_name"]
                if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag) or version_key(tag[1:]) <= version_key(pin[1:]):
                    continue
                yield Release(upstream, tag, tag, r["published_at"], r["html_url"], r.get("body") or "", pin)
                continue
            yield Release(upstream, r["tag_name"], str(r["id"]), r["published_at"], r["html_url"], r.get("body") or "", previous)
            previous = r["tag_name"]
        return

    package = upstream.split("/")[1]
    deps = tomllib.loads(Path("pyproject.toml").read_text())["project"]["dependencies"]
    pin = next(d.split("==")[1] for d in deps if d.startswith(f"{package}=="))
    releases = []
    for version, files in web_json(f"https://pypi.org/{upstream}/json")["releases"].items():
        if not re.fullmatch(STABLE_VERSION, version) or not any(not f["yanked"] for f in files):
            continue
        if upstream == GRADIO and version_key(version) <= version_key(pin):
            continue
        published = min(f["upload_time_iso_8601"] for f in files)
        releases.append(Release(upstream, version, version, published,
                                f"https://pypi.org/project/{package}/{version}/", previous=pin))
    if upstream == GRADIO:
        # Changelog ranges follow version order, even when PyPI uploads arrive out of order.
        previous = pin
        for release in sorted(releases, key=lambda r: version_key(r.tag)):
            release.notes_since = previous
            previous = release.tag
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


def gradio_excerpts(r):
    changelog = upstream_file("gradio-app/gradio", "gradio/CHANGELOG.md", f"gradio@{r.tag}")
    base = r.notes_since or r.previous
    unavailable = "この版の変更内容を確認できませんでした。"
    sections = []
    for match in re.finditer(rf"^## ({STABLE_VERSION})\n(.*?)(?=^## |\Z)", changelog, re.S | re.M):
        version, notes = match.groups()
        if not sections and version != r.tag:
            continue
        if base and version_key(version) <= version_key(base):
            break
        changes = excerpts(re.sub(r" +Thanks @.*$", "", notes, flags=re.M))
        sections.append(f"### {version}\n\n{changes or unavailable}")
    return "\n\n".join(sections) or unavailable


def release_body(r):
    base = r.previous
    notes = r.notes
    url = f"[公式リリース]({r.url})"
    if r.source == MODAL:
        changelog = upstream_file("modal-labs/modal-client", "py/CHANGELOG.md", "HEAD")
        section = re.search(rf"^### {re.escape(r.tag)}(?= |$)[^\n]*\n(.*?)(?=^#{{1,3}} |\Z)", changelog, re.S | re.M)
        notes = section[1].replace("](/docs/", "](https://modal.com/docs/") if section else ""
        url += " · [Python SDK の変更履歴](https://modal.com/docs/sdk/py/releases)"
    elif r.source == MCP:
        base = "v" + json.loads(Path("mcp/package.json").read_text())["dependencies"]["comfyui-mcp"]
    if r.source == GRADIO:
        summary = gradio_excerpts(r)
        requires_dist = web_json(f"https://pypi.org/pypi/gradio/{r.tag}/json")["info"].get("requires_dist")
        url += " · [Gradio の変更履歴](https://gradio.app/changelog)"
        if requires_dist is None:
            url += "\n\nPyPI の直接依存に `meteorjson` の指定があるか確認できませんでした。"
        else:
            uses_meteorjson = any(re.match(r"meteorjson(?![\w.-])", d, re.I) for d in requires_dist)
            url += f"\n\nPyPI の直接依存に `meteorjson` の指定が{'あります' if uses_meteorjson else 'ありません'}。"
    else:
        summary = excerpts(notes) or "この版の変更説明は公式ノートに掲載されていません。"
    baseline = "直前の安定版" if r.source in (COMFY, TELA) else "リポジトリの固定版"
    text = (f"@hndrr {baseline} `{base or '不明'}` → 今回 `{r.tag}`（公開 {r.published[:10]} UTC）\n\n"
            f"{url}\n\n## 公式の変更内容（抜粋）\n\n{summary}")
    if r.source not in PYPI_NAMES and base and base != r.tag:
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


RELEASE_MARKER = re.compile(r"^<!-- upstream-release (\S+) \S+ -->$", re.MULTILINE)


def notification_bodies(updates):
    # One notification per scan when it fits GitHub's 65,536-character body limit.
    body = ""
    for text, key in updates:
        section = text.removeprefix("@hndrr ") + "\n\n" + key
        if body and len(body) + len(section) + 7 > 65536:
            yield body
            body = ""
        body = body + "\n\n---\n\n" + section if body else "@hndrr " + section
    if body:
        yield body


def post(repository, number, title, body):
    with NamedTemporaryFile("w", encoding="utf-8") as f:
        f.write(body)
        f.flush()
        if number and gh_json(f"repos/{repository}/issues/{number}")["state"] != "open":
            number = None
        target = ["comment", str(number)] if number else ["create", "--title", title]
        url = subprocess.check_output(["gh", "issue", *target, "--repo", repository, "--body-file", f.name], text=True)
        return number or int(url.strip().rsplit("/", 1)[1])


def model_files(info, files):
    # Compare the weights actually downloaded by the image. Ignore model-card and other variant changes.
    return {s["rfilename"]: (s.get("lfs") or {}).get("sha256") or s["blobId"]
            for s in info["siblings"] if s["rfilename"] in files}


def pinned_updates(seen, check=nullcontext):
    for name, repo, pin, scope in ENGINES:
        with check(repo):
            head = gh_json(f"repos/{repo}/commits/HEAD")["sha"]
            key = marker(repo, head)
            if head == pin or key in seen:
                continue
            body = (f"@hndrr 採用中の固定 SHA `{pin[:12]}` → 上流 HEAD `{head[:12]}`\n\n"
                    f"{compare(repo, pin, head)}\n\n## この環境で確認する箇所\n\n{scope}")
            yield repo, f"{name} の推論エンジンの更新を確認する", body, key

    for name, repo, pin, paths in MODELS:
        with check(f"hf/{repo}"):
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
            body += "\n既存のエンジンでの重み読み込み、各倍率での出力・フレーム数・音声保持を確認します。"
            yield f"hf/{repo}", f"{name} の Hugging Face モデルの更新を確認する", body, key


def notify_releases(repository, installed_at):
    issues = api_items(f"repos/{repository}/issues?state=all&creator=github-actions%5Bbot%5D&per_page=100")
    seen = set()
    open_issues = {}
    for issue in issues:
        markers = list(RELEASE_MARKER.finditer((issue["body"] or "").replace("\r\n", "\n")))
        if "pull_request" in issue or not markers:
            continue
        source = markers[0][1]
        seen.update(m[0] for m in markers)
        if issue["state"] == "open":
            open_issues[source] = issue["number"]
        if issue.get("comments"):
            for comment in api_items(f"repos/{repository}/issues/{issue['number']}/comments?per_page=100"):
                if comment["user"]["login"] == "github-actions[bot]":
                    seen.update(m[0] for m in RELEASE_MARKER.finditer((comment["body"] or "").replace("\r\n", "\n")))

    def publish(source, title, entries):
        number = open_issues.get(source)
        for body in notification_bodies(entries):
            number = post(repository, number, title, body)

    failures = []

    @contextmanager
    def check(source):
        try:
            yield
        except Exception as error:
            error.add_note(f"Upstream: {source}")
            failures.append(error)

    count = 0
    for source in (*UPSTREAMS, *AUDIO_PINS, *PYPI_NAMES):
        with check(source):
            entries = []
            for release in stable_releases(source):
                key = marker(source, release.key)
                if key in seen or datetime.fromisoformat(release.published) <= installed_at:
                    continue
                entries.append((release_body(release), key))
                seen.add(key)
            if entries:
                name = PYPI_NAMES.get(source, source.split("/")[1])
                title = (f"{name} の更新を MCP・Studio に反映するか確認する" if source == TELA
                         else f"{name} の安定版の更新を確認する")
                publish(source, title, entries)
                count += len(entries)
    for source, title, body, key in pinned_updates(seen, check):
        with check(source):
            publish(source, title, [(body, key)])
            count += 1
    print(f"Notified {count} update(s).")
    if failures:
        raise ExceptionGroup("Upstream checks failed", failures)


if __name__ == "__main__":
    repository = os.environ["GITHUB_REPOSITORY"]
    created = subprocess.check_output(
        ["gh", "api", f"repos/{repository}/actions/workflows/upstream-releases.yml", "--jq", ".created_at"],
        text=True,
    ).strip()
    print(f"Watching releases published after {created}.", flush=True)
    notify_releases(repository, datetime.fromisoformat(created))
