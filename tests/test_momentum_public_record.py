"""M55 protocol amendment 2: the public record and the vendor-data guard,
exercised on checkpoints built from synthetic prices. No network."""
from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

import scripts.check_vendor_data as check
import scripts.export_m55_public_record as export
import scripts.monitor_momentum_prospective as monitor
from src import momentum_public_record as public
from src.momentum_prospective_monitor import compute_checkpoint_hash
from tests import test_momentum_prospective_processor as synthetic

ROOT = Path(__file__).resolve().parents[1]
PUBLIC_LEDGER = json.loads(export.PUBLIC_LEDGER_PATH.read_text(encoding="utf-8"))


@pytest.fixture()
def full_ledger(tmp_path: Path) -> tuple[Path, list[dict]]:
    path = tmp_path / "full.json"
    path.write_text(json.dumps(PUBLIC_LEDGER, indent=2, sort_keys=True), encoding="utf-8")
    # The same provenance fields the command records.
    checkpoint = synthetic._build(synthetic._ledger(path), provenance={
        "generation_git_head_sha": "test", "generation_source_file_sha256": monitor._source_file_hashes(),
        "generation_source_files_committed": True,
    })
    monitor.processor.append_checkpoint(path, checkpoint)
    return path, json.loads(path.read_text(encoding="utf-8"))


def _rehash(checkpoint: dict) -> None:
    checkpoint.pop("checkpoint_sha256")
    checkpoint["checkpoint_sha256"] = compute_checkpoint_hash(checkpoint)


def test_record_keeps_hashes_dates_labels_and_totals(full_ledger):
    _, ledger = full_ledger
    (record,) = public.build_public_record(ledger)

    assert record["checkpoint_sha256"] == ledger[1]["checkpoint_sha256"]
    assert record["previous_checkpoint_sha256"] == PUBLIC_LEDGER[0]["checkpoint_sha256"]
    assert record["signal_date"] == "2026-08-31"
    assert record["timeliness"]["label"] == "TIMELY"
    assert set(record["base_ledger"]) == set(public.PUBLIC_TOTAL_FIELDS)
    public.verify_public_record([record], PUBLIC_LEDGER)


def test_record_holds_no_symbol_price_or_position(full_ledger):
    _, ledger = full_ledger
    records = public.build_public_record(ledger)
    text = json.dumps(records)

    assert public.vendor_data_fields("record.json", text) == []
    assert not any(symbol in text for symbol in (*synthetic.SYMBOLS, "SPY"))
    assert "eligible_universe_count" not in text and "spy_trend_filter_state" not in text


def test_a_new_ledger_field_stays_private(full_ledger):
    _, ledger = full_ledger
    ledger[1]["something_new"] = {"S19": "104.50"}
    ledger[1]["base_ledger"]["something_new"] = "104.50"
    _rehash(ledger[1])

    assert "104.50" not in json.dumps(public.build_public_record(ledger))


def test_nested_value_in_a_listed_field_is_refused(full_ledger):
    _, ledger = full_ledger
    ledger[1]["base_ledger"]["equity"] = {"S19": "104.50"}
    _rehash(ledger[1])

    with pytest.raises(public.PublicRecordError, match="unexpected value"):
        public.build_public_record(ledger)


def test_broken_chain_and_unlinked_record_are_refused(full_ledger):
    _, ledger = full_ledger
    (record,) = public.build_public_record(ledger)
    with pytest.raises(public.PublicRecordError, match="does not link"):
        public.verify_public_record([{**record, "previous_checkpoint_sha256": "0" * 64}], PUBLIC_LEDGER)
    with pytest.raises(public.PublicRecordError, match="unlisted"):
        public.verify_public_record([{**record, "selected_symbols": ["S19"]}], PUBLIC_LEDGER)

    ledger[1]["signal_date"] = "2026-09-30"
    with pytest.raises(public.PublicRecordError, match="hash-chain"):
        public.build_public_record(ledger)


def test_export_writes_the_record_and_refuses_a_ledger_in_the_repository(full_ledger, tmp_path):
    path, ledger = full_ledger
    output = tmp_path / "record.json"

    assert export.main(["--ledger-path", str(path), "--output", str(output)]) == 0
    assert json.loads(output.read_text(encoding="utf-8")) == public.build_public_record(ledger)
    output.unlink()
    assert export.main(["--ledger-path", str(export.PUBLIC_LEDGER_PATH), "--output", str(output)]) == 1
    assert not output.exists()


def test_monitor_will_not_write_a_signal_checkpoint_inside_the_repository(monkeypatch):
    async def _inputs(**_kwargs):
        raise AssertionError("must not load data")

    monkeypatch.setattr(monitor, "_load_prospective_inputs", _inputs)
    before = export.PUBLIC_LEDGER_PATH.read_bytes()
    result = asyncio.run(monitor.process_pending_checkpoint(
        list(PUBLIC_LEDGER), now_utc=synthetic._utc(synthetic.FIRST_EXECUTION), master_dates=synthetic.MASTER,
        fetch_missing=False, dry_run=False, acknowledged_missing_prices=frozenset(),
    ))

    assert result == 1
    assert export.PUBLIC_LEDGER_PATH.read_bytes() == before


def test_monitor_will_not_start_a_ledger_at_a_missing_path(tmp_path):
    missing = tmp_path / "absent.json"
    with pytest.raises(monitor.MonitorCLIError, match="not an existing file"):
        asyncio.run(monitor.main(["--ledger-path", str(missing)]))
    assert not missing.exists()


def test_committed_public_files_follow_the_amendment():
    assert [cp["checkpoint_type"] for cp in PUBLIC_LEDGER] == ["INITIALIZATION"]
    if export.PUBLIC_RECORD_PATH.exists():
        public.verify_public_record(json.loads(export.PUBLIC_RECORD_PATH.read_text(encoding="utf-8")), PUBLIC_LEDGER)


def test_no_tracked_data_file_holds_prices_or_per_stock_records():
    tracked = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "-z", "--", "*.json", "*.jsonl", "*.csv", "*.tsv"],
        capture_output=True, check=True, timeout=60,
    ).stdout.decode("utf-8").split("\0")
    findings = {
        name: fields for name in tracked if name and (ROOT / name).is_file()
        if (fields := public.vendor_data_fields(name, (ROOT / name).read_text(encoding="utf-8", errors="replace")))
    }
    assert findings == {}


@pytest.mark.parametrize(
    ("name", "text", "expected"),
    [
        ("a.json", '{"positions": {"S19": {"mark_price": "1.5"}}}', ["mark_price", "positions"]),
        ("a.json", '{"selected_symbols": null, "base_ledger": {"equity": "1"}}', []),
        ("a.jsonl", '{"close": 1}\n{"x": 2}\n', ["close"]),
        ("a.csv", "date,symbol,Close\n", ["close"]),
        ("a.json", "{not json", ["unreadable file"]),
    ],
)
def test_vendor_field_detection(name, text, expected):
    assert public.vendor_data_fields(name, text) == expected


def test_scan_finds_data_that_a_later_commit_removed(tmp_path):
    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-C", str(tmp_path), "-c", "user.email=t@example.invalid", "-c", "user.name=t",
             "-c", "commit.gpgsign=false", *args], check=True, capture_output=True, timeout=60,
        )

    git("init", "-q")
    (tmp_path / "keep.txt").write_text("x", encoding="utf-8")
    git("add", "keep.txt")
    git("commit", "-qm", "base")
    git("branch", "base")
    (tmp_path / "leak.json").write_text('{"price": "1.25"}', encoding="utf-8")
    git("add", "leak.json")
    git("commit", "-qm", "add")
    git("rm", "-q", "leak.json")
    git("commit", "-qm", "remove")

    assert check.scan("base..HEAD", tmp_path) == {"leak.json": ["price"]}
