"""Static model inspection. Only the scanner processes need the extra packages."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

MODEL_AUDIT = "0.2.58"
GGUF_RADAR = "0.1.4"
MODEL_PACKAGES = (f"modelaudit[onnx]=={MODEL_AUDIT}", f"gguf-radar=={GGUF_RADAR}")
TEMPLATES = {"tokenizer_config.json", "chat_template.json", "chat_template.jinja"}
WEIGHTS = {".safetensors", ".gguf", ".onnx", ".pt", ".pth", ".ckpt", ".bin", ".pkl", ".pickle"}


def scanner_image(image, *, nodes=False):
    # Keep pip from seeing ComfyUI-Manager in /opt/split-core during scanner setup.
    scanner_env = "env -u PYTHONPATH -u PIP_CONSTRAINT"
    image = image.run_commands(
        f"{scanner_env} python -m venv /opt/split-scan",
        f"{scanner_env} /opt/split-scan/bin/pip install " + " ".join(f"'{p}'" for p in MODEL_PACKAGES),
    )
    if nodes:
        image = image.run_commands(
            f"{scanner_env} python -m venv /opt/split-node-scan",
            f"{scanner_env} /opt/split-node-scan/bin/pip install guarddog==3.2.0",
        )
    return image


def scan_model(file, filename=None):
    """Read the local artifact. A missing or incomplete scanner report fails closed."""
    path = Path(file).absolute()
    name = Path(filename or path.name).name
    ext = Path(name).suffix.lower()
    radar = ext == ".gguf" or name in TEMPLATES
    scanner = "gguf-radar" if radar else "modelaudit"
    row = dict(scanner=scanner, version=GGUF_RADAR if radar else MODEL_AUDIT,
               verdict="ERROR", findings=[])
    if not radar and ext not in WEIGHTS:
        return {**row, "scanner": None, "version": None, "findings": ["Unsupported model format"]}
    try:
        if not path.is_file() or path.is_symlink():
            raise ValueError("Expected a regular model file")
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "report.json"
            env = {"PATH": "/opt/split-scan/bin:" + os.environ["PATH"], "HOME": directory,
                   "PROMPTFOO_DISABLE_TELEMETRY": "1", "HF_HUB_OFFLINE": "1", "NO_COLOR": "1"}
            if radar:
                args = ["gguf-radar", "scan", "--no-token", "--json", str(report), str(path)]
            elif ext == ".safetensors":
                binary = shutil.which("modelaudit", path=env["PATH"])
                if not binary:
                    raise ValueError("ModelAudit is unavailable")
                args = [str(Path(binary).with_name("python")), "-I", __file__, str(path), str(report)]
            else:
                args = ["modelaudit", "scan", "--no-cache", "--no-triage", "--no-whitelist",
                        "--max-size", "128GB", "--timeout", "3600", "--format", "json",
                        "--output", str(report), str(path)]
            proc = subprocess.run(args, env=env, cwd=directory, capture_output=True, timeout=3660)
            if not report.is_file():
                raise ValueError(f"Scanner returned {proc.returncode} without a report: "
                                 + proc.stderr.decode(errors="replace")[-320:])
            data = json.loads(report.read_text())
        if radar:
            target, = data["results"]
            item, = target["files"]
            verdict = target["verdict"]
            if (item["verdict"] != verdict or target["files_not_scanned"]
                    or proc.returncode != {"CLEAN": 0, "ERROR": 1, "SUSPICIOUS": 2, "MALICIOUS": 2}[verdict]):
                raise ValueError("Incomplete GGUF Radar result")
            details = {k: item[k] for k in ("anomalies", "duplicate_keys", "overlay_bytes", "overlay_magic",
                       "slack_nonzero_bytes", "dead_block_payloads", "neg_zero_scales", "zero_scale_content",
                       "zero_scale_data_blocks", "template_findings", "error") if item.get(k)}
            row.update(verdict=verdict, findings=[details] if details else [])
        elif ext == ".safetensors":
            if proc.returncode or data["verdict"] not in {"ERROR", "CLEAN", "SUSPICIOUS"}:
                raise ValueError("Invalid SafeTensors scan report")
            row.update(data)
        else:
            names = set(data["scanner_names"])
            expected = {".safetensors": {"safetensors"}, ".onnx": {"onnx"}}.get(
                ext, {"pickle", "pytorch_binary", "pytorch_zip"})
            findings = [i["message"][:400] for i in data["issues"]
                        if i.get("severity") in {"warning", "critical", "error"}]
            if proc.returncode == 1 or (proc.returncode == 0 and findings):
                row.update(verdict="SUSPICIOUS", findings=findings or ["Security finding"])
            elif (proc.returncode or not data["success"] or data["has_errors"]
                  or data["files_scanned"] < 1 or not expected.intersection(names)):
                reasons = [str(check.get("message", check.get("name", "")))[:400]
                           for check in data["checks"] if check.get("status") in {"failed", "skipped"}]
                reasons += [str(issue["message"])[:400] for issue in data["issues"]]
                row["findings"] = list(dict.fromkeys(findings + reasons))[:10] or [
                    f"Incomplete scan: exit={proc.returncode}, scanners={sorted(names)}, "
                    f"files={data['files_scanned']}, success={data['success']}, errors={data['has_errors']}"]
            else:
                row.update(verdict="CLEAN")
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
        row["findings"] = [str(exc)[:500]]
    return row


if __name__ == "__main__":
    # The general CLI declines large SafeTensors. This pinned format scanner reads
    # bounded metadata and reconciles every tensor extent with the actual file size.
    # Its separate compliance hash pass supplies no malware verdict.
    from modelaudit.scanners.safetensors_scanner import SafeTensorsScanner

    class StructureScanner(SafeTensorsScanner):
        def add_file_integrity_check(self, path, result):
            pass

    result = StructureScanner({"max_file_read_size": 128 * 1024**3}).scan(sys.argv[1])
    findings = [i.message[:400] for i in result.issues if i.severity.value in {"warning", "critical"}]
    incomplete = (not result.success or result.metadata.get("analysis_incomplete")
                  or result.metadata.get("scan_outcome") == "inconclusive")
    verdict = "SUSPICIOUS" if findings else "ERROR" if incomplete else "CLEAN"
    if incomplete:
        findings.extend(c.message[:400] for c in result.checks if c.status.value == "failed")
    Path(sys.argv[2]).write_text(json.dumps(dict(verdict=verdict, scope="safetensors_structure_and_metadata",
        findings=list(dict.fromkeys(findings))[:12])))


def require_clean(file, filename=None):
    row = scan_model(file, filename)
    if row["verdict"] != "CLEAN":
        raise ValueError(f"Model scan {row['verdict']} ({row['scanner']}): "
                         + json.dumps(row["findings"], ensure_ascii=False)[:900])
    return row
