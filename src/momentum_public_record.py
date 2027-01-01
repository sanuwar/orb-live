"""M55 protocol amendment 2: what may be published about a checkpoint.

The full checkpoint ledger holds vendor prices and per-stock trades and
positions, and is kept outside this repository. The public record is built
from it by copying an explicit list of fields, so a field added to the
ledger later stays private unless it is added here.
"""
from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

from src.momentum_prospective_monitor import CHECKPOINT_TYPE_SIGNAL, validate_hash_chain

PUBLIC_FIELDS = (
    "checkpoint_index", "checkpoint_type", "status", "protocol_freeze_commit_sha",
    "previous_checkpoint_sha256", "checkpoint_sha256", "signal_date", "execution_date",
    "processing_cutoff_utc", "processing_cutoff_ny_date", "latest_completed_regular_session",
    "filings_searched_through", "input_data_sha256", "generation_git_head_sha",
    "generation_source_file_sha256", "generation_source_files_committed",
)
PUBLIC_NESTED_FIELDS: Mapping[str, tuple[str, ...]] = {
    "timeliness": ("label", "completed_sessions_after_execution"),
    "filing": (
        "accession", "period_ending", "file_date", "document_url",
        "raw_holdings_sha256", "normalized_holdings_sha256",
    ),
    "integrity": ("prior_chain_valid", "replay_matches_recorded_decisions", "reconciled"),
}
#: Whole-portfolio figures, published by the owner's decision. The vendor
#: has not confirmed that derived totals may be redistributed.
PUBLIC_TOTAL_FIELDS = ("equity", "max_drawdown_pct", "cumulative_costs", "transaction_count")
LEDGER_VIEWS = ("base_ledger", "stress_ledger")

#: Fields that hold a vendor price or a per-stock record.
VENDOR_KEYS = frozenset({
    "positions", "transactions", "blocked_intents", "selected_symbols", "selected_ranks",
    "universe_symbols_without_signal_bar", "quantity_restatements", "acknowledged_missing_prices",
    "price", "mark_price", "fill_price", "avg_cost_basis", "market_value", "notional",
    "open", "high", "low", "close", "opens", "highs", "lows", "closes",
})
_CSV_PRICE_COLUMNS = frozenset({"open", "high", "low", "close", "price", "mark_price", "vwap"})


class PublicRecordError(RuntimeError):
    """Refused: the public record cannot be built or does not check out."""


def _plain(name: str, value: Any) -> Any:
    """Only single values pass, so a nested structure cannot ride along
    inside a listed field. The source-file hash map is the one exception."""
    if name == "generation_source_file_sha256":
        if isinstance(value, Mapping) and all(isinstance(v, str) for v in value.values()):
            return dict(value)
    elif value is None or isinstance(value, (str, int)):
        return value
    raise PublicRecordError(f"unexpected value in listed field {name!r}")


def _pick(source: Mapping[str, Any], fields: Sequence[str]) -> dict[str, Any]:
    missing = [f for f in fields if f not in source]
    if missing:
        raise PublicRecordError(f"ledger entry lacks {missing}")
    return {f: _plain(f, source[f]) for f in fields}


def build_public_record(ledger: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """One record per signal checkpoint. The initialization entry is not
    repeated: the public ledger file already holds it in full."""
    if not ledger or not validate_hash_chain(ledger):
        raise PublicRecordError("ledger is empty or fails hash-chain validation")
    records = []
    for checkpoint in ledger[1:]:
        if checkpoint.get("checkpoint_type") != CHECKPOINT_TYPE_SIGNAL:
            raise PublicRecordError("unexpected checkpoint type after initialization")
        record = _pick(checkpoint, PUBLIC_FIELDS)
        for name, fields in PUBLIC_NESTED_FIELDS.items():
            record[name] = _pick(checkpoint[name], fields)
        for view in LEDGER_VIEWS:
            record[view] = _pick(checkpoint[view], PUBLIC_TOTAL_FIELDS)
        records.append(record)
    return records


def verify_public_record(records: Sequence[Mapping[str, Any]], public_ledger: Sequence[Mapping[str, Any]]) -> None:
    """What a reader can check without the full ledger: only listed fields
    are present, and each record links to the one before it."""
    if len(public_ledger) != 1:
        raise PublicRecordError("the public ledger must hold the initialization checkpoint only")
    expected_keys = {*PUBLIC_FIELDS, *PUBLIC_NESTED_FIELDS, *LEDGER_VIEWS}
    previous = public_ledger[0]["checkpoint_sha256"]
    for index, record in enumerate(records, start=1):
        if set(record) != expected_keys:
            raise PublicRecordError(f"record {index} has unlisted or missing fields")
        for name, fields in {**PUBLIC_NESTED_FIELDS, **{v: PUBLIC_TOTAL_FIELDS for v in LEDGER_VIEWS}}.items():
            if set(record[name]) != set(fields):
                raise PublicRecordError(f"record {index} has unlisted or missing fields in {name!r}")
        if record["checkpoint_index"] != index or record["previous_checkpoint_sha256"] != previous:
            raise PublicRecordError(f"record {index} does not link to the one before it")
        previous = record["checkpoint_sha256"]


def vendor_data_fields(name: str, text: str) -> list[str]:
    """Price or per-stock fields that hold a value in a JSON, JSON-lines or
    CSV file. Other file types are not checked and need reading."""
    found: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key.lower() in VENDOR_KEYS and value not in (None, "", [], {}):
                    found.add(key.lower())
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    lower, body = name.lower(), text.lstrip("\ufeff")
    try:
        if lower.endswith(".json"):
            walk(json.loads(body))
        elif lower.endswith(".jsonl"):
            for line in body.splitlines():
                if line.strip():
                    walk(json.loads(line))
        elif lower.endswith((".csv", ".tsv")):
            header = body.split("\n", 1)[0].replace("\t", ",").split(",")
            found.update({c.strip().strip('"').lower() for c in header} & _CSV_PRICE_COLUMNS)
    except json.JSONDecodeError:
        return ["unreadable file"]
    return sorted(found)
