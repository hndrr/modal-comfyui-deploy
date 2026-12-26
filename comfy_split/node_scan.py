"""Scan a fetched node distribution as data before running its install hooks."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def require_clean_node(path):
    root = Path(path).resolve(strict=True)
    # GuardDog scans source files; a link to a different tree isn't part of
    # the immutable distribution we are transferring into the candidate.
    has_source = False
    for folder, dirs, files in os.walk(root):
        dirs[:] = [name for name in dirs if name != ".git"]
        if any((Path(folder) / name).is_symlink() for name in (*dirs, *files)):
            raise ValueError("Node scan: symlink in node distribution")
        for name in files:
            suffix = Path(name).suffix.lower()
            if suffix in {".pyc", ".pyd", ".so", ".dll", ".dylib", ".exe", ".whl"}:
                raise ValueError(f"Node scan: unsupported precompiled code in {name}")
            if suffix in {".py", ".js", ".mjs", ".cjs"}:
                has_source = True
    if not has_source:
        raise ValueError("Node scan: no Python or JavaScript source to inspect")
    with tempfile.TemporaryDirectory() as temp:
        result = subprocess.run(
            ["/opt/split-node-scan/bin/python", "-I", __file__, str(root)],
            cwd=temp, env={"HOME": temp, "PATH": "/usr/bin:/bin"}, capture_output=True, timeout=300)
    if result.returncode:
        # Manager 4.7 shows only the first line of a clone failure.
        trace, _, cause = result.stderr.decode(errors="replace").strip().rpartition("\n")
        detail = cause.strip() or f"exit code {result.returncode}"
        if trace:
            detail += "\n" + trace[-350:]
        raise ValueError("Node scan failed: " + detail[:350])
    reports = json.loads(result.stdout)
    if len(reports) != 2:
        raise ValueError("Node scan incomplete")
    for report in reports:
        if report["errors"]:
            raise ValueError(f"Node scan incomplete ({report['ecosystem']}): {report['errors']}")
        score = report["score"]
        if not isinstance(score, (float, int)) or not 0 <= score <= 10:
            raise ValueError("Invalid GuardDog score")
        if score > 3:
            raise ValueError(f"GuardDog {report['ecosystem']} risk {score}/10: {report['risks']}")


if __name__ == "__main__":
    # GuardDog imports registry-popularity detectors even for a local scan.
    # The trusted scanner subprocess needs filesystem access only.
    def offline(event, args):
        if event in {"socket.connect", "socket.getaddrinfo"}:
            raise OSError("Offline node source scan")
    sys.addaudithook(offline)
    from guarddog.analyzer.analyzer import Analyzer, YaraRule, get_sourcecode_rules
    from guarddog.ecosystems import ECOSYSTEM

    class SourceAnalyzer(Analyzer):
        def __init__(self, ecosystem):
            # GuardDog's default initializer also fetches package popularity data.
            # Only the bundled YARA rules apply to already-downloaded node trees.
            self.ecosystem = ecosystem
            self.yara_ruleset = {rule.id for rule in get_sourcecode_rules(ecosystem, YaraRule)}
            self.exclude = [".git"]
            if not self.yara_ruleset:
                raise RuntimeError("Missing GuardDog source rules")

    reports = []
    for ecosystem in (ECOSYSTEM.PYPI, ECOSYSTEM.NPM):
        scanner = SourceAnalyzer(ecosystem)
        report = scanner.analyze_sourcecode(sys.argv[1])
        risk = scanner.calculate_package_risk_score(report)
        reports.append(dict(ecosystem=ecosystem.name, errors=list(report["errors"])[:5],
                            score=risk["score"], risks=[r.category for r in risk.get("_risks", [])[:5]]))
    print(json.dumps(reports))
