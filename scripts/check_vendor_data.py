"""Run before any public push: scans every file in the commits about to be
published for vendor price or per-stock fields (JSON, JSON-lines, CSV).
A file removed again in a later commit is still published, so each commit's
files are checked. Other file types need reading.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if os.fspath(ROOT) not in sys.path:
    sys.path.insert(0, os.fspath(ROOT))

from src.momentum_public_record import vendor_data_fields


def _git(repository: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", os.fspath(repository), *args], capture_output=True, check=True, timeout=120).stdout


def scan(revisions: str, repository: Path = ROOT) -> dict[str, list[str]]:
    findings: dict[str, list[str]] = {}
    for line in _git(repository, "rev-list", "--objects", revisions).decode("utf-8").splitlines():
        sha, _, path = line.partition(" ")
        if not path.lower().endswith((".json", ".jsonl", ".csv", ".tsv")):
            continue
        fields = vendor_data_fields(path, _git(repository, "cat-file", "blob", sha).decode("utf-8", "replace"))
        if fields:
            findings[path] = sorted({*findings.get(path, []), *fields})
    return findings


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    revisions = args[0] if args else "origin/main..HEAD"
    findings = scan(revisions)
    for path, fields in findings.items():
        print(f"VENDOR DATA: {path}: {', '.join(fields)}")
    if findings:
        return 1
    print(f"No price or per-stock fields in {revisions}. Read other file types yourself.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
