"""Writes the M55 public record from the full ledger, which is kept outside
this repository (protocol amendment 2). No network access. Review the
output before publishing it.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if os.fspath(ROOT) not in sys.path:
    sys.path.insert(0, os.fspath(ROOT))

from src import momentum_public_record as public

PUBLIC_LEDGER_PATH = ROOT / "docs" / "research" / "MOMENTUM_PROSPECTIVE_MONITOR_M55_CHECKPOINTS.json"
PUBLIC_RECORD_PATH = ROOT / "docs" / "research" / "MOMENTUM_PROSPECTIVE_MONITOR_M55_PUBLIC_RECORD.json"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger-path", required=True, help="The full ledger, outside this repository.")
    parser.add_argument("--output", default=str(PUBLIC_RECORD_PATH))
    args = parser.parse_args(argv)

    source = Path(args.ledger_path).resolve()
    try:
        if ROOT in source.parents:
            raise public.PublicRecordError("the full ledger must be outside this repository")
        ledger = json.loads(source.read_text(encoding="utf-8"))
        public_ledger = json.loads(PUBLIC_LEDGER_PATH.read_text(encoding="utf-8"))
        if ledger[:1] != public_ledger:
            raise public.PublicRecordError("the full ledger does not start with the public initialization checkpoint")
        records = public.build_public_record(ledger)
        public.verify_public_record(records, public_ledger)
    except public.PublicRecordError as exc:
        print(f"REFUSED: {exc}")
        return 1
    Path(args.output).write_text(json.dumps(records, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    for record in records:
        print(f"{record['signal_date']} {record['timeliness']['label']} {record['checkpoint_sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
