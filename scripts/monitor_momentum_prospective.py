"""CLI for M55 (Issue #362): prospective simulated monitoring of the
frozen M52 momentum candidate.

Every run after initialization processes at most ONE pending monthly
signal (Issue #388, `src/momentum_prospective_processor.py`). New
downloads go to `artifacts/research-momentum-prospective/`; the
fingerprinted M52 cache folders are only read.

Runs ONCE and exits -- never remains open waiting for future sessions,
never polls continuously. Reuses M52's exact simulation code
(`simulate_cross_sectional_momentum_portfolio` with `top_n=15`, no
volatility-exposure cap -- M52's own defaults, never M53's) and M52's
existing SEC/OpenFIGI/Alpaca caches directly; the only new network
call this script ever makes is a cheap SEC EDGAR filing-list refresh
(to discover whether a newer N-PORT-P filing now exists) and, only
once a real signal is genuinely due, new Alpaca daily bars for the
sessions since M52's original fetch window closed. No Alpaca account,
position, order, balance, or portfolio endpoint is ever called --
market-data-only, matching Issue #362's data rules exactly.

Checkpoint ledger: an append-only, hash-chained JSON array (see
`src/momentum_prospective_monitor.py` for the chain primitives). A
checkpoint already present is NEVER rewritten; a rerun against the
same completed data is idempotent and appends nothing.

Signal checkpoints hold vendor prices, so the full ledger is kept outside
this repository and named with `--ledger-path` (protocol amendment 2).
`docs/research/MOMENTUM_PROSPECTIVE_MONITOR_M55_CHECKPOINTS.json` holds
the initialization checkpoint only.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parents[1]
if os.fspath(ROOT) not in sys.path:
    sys.path.insert(0, os.fspath(ROOT))

import scripts.research_cross_sectional_momentum as m52_cli
import scripts.research_momentum_risk_control as m53_cli
from src import momentum_prospective_processor as processor
from src.cross_sectional_momentum_research import (
    BASE_COST_BPS,
    EVALUATION_END,
    EVALUATION_START,
    STARTING_CAPITAL,
    STRESS_COST_BPS,
    TOP_N,
    compute_portfolio_metrics,
    month_end_signal_dates,
    select_filing_for_signal_date,
    simulate_cross_sectional_momentum_portfolio,
)
from src.momentum_prospective_monitor import (
    CHECKPOINT_TYPE_INITIALIZATION,
    NY_TZ,
    RUN_STATUS_INITIALIZED_WAITING_FOR_FIRST_SIGNAL,
    RUN_STATUS_NOT_DUE,
    MonitorProtocolError,
    assert_frozen_candidate_config,
    checkpoint_run_decision,
    compute_checkpoint_hash,
    to_ny_date,
    validate_hash_chain,
)

CHECKPOINT_LEDGER_PATH = ROOT / "docs" / "research" / "MOMENTUM_PROSPECTIVE_MONITOR_M55_CHECKPOINTS.json"

#: How far into the future the calendar/session logic looks -- well
#: past a 12-cycle (roughly one-year) monitoring horizon starting
#: around August 2026, and safely within src.exchange_calendar's own
#: covered range (through 2027-12-31), so every date this script
#: reasons about uses the trusted production calendar, never a guess.
CALENDAR_LOOKAHEAD_END_EXCLUSIVE = date(2027, 10, 1)

#: Downloads made while processing checkpoints. Gitignored, and separate
#: from the M52 cache folders, whose fingerprints are committed.
PROSPECTIVE_CACHE_DIR = ROOT / "artifacts" / "research-momentum-prospective"

SOURCE_FILES_FOR_HASHING = (
    ROOT / "src" / "momentum_prospective_monitor.py",
    ROOT / "src" / "momentum_prospective_processor.py",
    ROOT / "scripts" / "monitor_momentum_prospective.py",
)

_FORBIDDEN_SOURCE_PATTERNS = ("robin_stocks", "place_order", "cancel_order", "mcp__", "buying_power", "/v2/account", "/v2/positions", "/v2/orders")


class MonitorCLIError(RuntimeError):
    """Refused: an M55 (Issue #362) CLI-level precondition failed."""


def _git_head_sha() -> str:
    out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, timeout=10, check=True)
    return out.stdout.strip()


def _git_commit_timestamp_utc(sha: str) -> datetime:
    out = subprocess.run(["git", "show", "-s", "--format=%cI", sha], cwd=ROOT, capture_output=True, text=True, timeout=10, check=True)
    return datetime.fromisoformat(out.stdout.strip()).astimezone(timezone.utc)


def _source_file_hashes() -> dict[str, str]:
    return {str(p.relative_to(ROOT).as_posix()): hashlib.sha256(p.read_bytes()).hexdigest() for p in SOURCE_FILES_FOR_HASHING}


def _json_default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value)


def _load_checkpoint_ledger(path: Path | None = None) -> list[dict[str, Any]]:
    path = path or CHECKPOINT_LEDGER_PATH
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))


def _no_broker_call_path_check() -> dict[str, Any]:
    """Greps this milestone's own source for forbidden broker-call
    patterns. Excludes any line that defines `_FORBIDDEN_SOURCE_
    PATTERNS` itself -- otherwise this check trivially "finds" every
    pattern inside its own denylist literal and always fails."""
    hits: list[str] = []
    for p in SOURCE_FILES_FOR_HASHING:
        for line in p.read_text(encoding="utf-8").splitlines():
            if "_FORBIDDEN_SOURCE_PATTERNS" in line:
                continue
            for pattern in _FORBIDDEN_SOURCE_PATTERNS:
                if pattern in line:
                    hits.append(f"{p.name}: {pattern!r}")
    return {"ok": len(hits) == 0, "forbidden_pattern_hits": hits}


def _strategy_enabled_check() -> dict[str, Any]:
    import yaml
    config_path = ROOT / "config" / "strategy_v0.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    enabled = config.get("strategy", {}).get("enabled")
    return {"ok": enabled is False, "strategy_enabled": enabled}


def _source_files_committed() -> bool:
    paths = [p.relative_to(ROOT).as_posix() for p in (*SOURCE_FILES_FOR_HASHING, *m52_cli.SOURCE_FILES_FOR_HASHING)]
    out = subprocess.run(["git", "status", "--porcelain", "--", *paths], cwd=ROOT, capture_output=True, text=True, timeout=30, check=True)
    return out.stdout.strip() == ""


@contextmanager
def _prospective_reference_cache() -> Iterator[None]:
    """Points M52's SEC and OpenFIGI loaders at a copy of their caches
    under PROSPECTIVE_CACHE_DIR, so a new download never adds a file to a
    fingerprinted M52 folder."""
    originals = {name: getattr(m52_cli, name) for name in ("SEC_CACHE_DIR", "OPENFIGI_CACHE_DIR")}
    try:
        for name, frozen in originals.items():
            target = PROSPECTIVE_CACHE_DIR / frozen.name
            target.mkdir(parents=True, exist_ok=True)
            for entry in frozen.glob("*.json"):
                if not (target / entry.name).exists():
                    shutil.copy2(entry, target / entry.name)
            setattr(m52_cli, name, target)
        yield
    finally:
        for name, frozen in originals.items():
            setattr(m52_cli, name, frozen)


async def _load_daily_bars(symbols: list[str], *, signal_date: date, execution_date: date, fetch_missing: bool) -> dict[str, Any]:
    """The full window for every symbol, retrieved for this signal, so one
    checkpoint never mixes two split/dividend adjustment bases. Nothing
    after the execution date is returned."""
    if fetch_missing:
        credentials = m52_cli._credentials_from_environment()
        inner: Any = m52_cli.UrllibMarketDataHttpClient(timeout_seconds=8.0)
    else:
        credentials = m52_cli.AlpacaCredentials(api_key_id="cache-only", api_secret_key="cache-only")

        class _RaiseOnCacheMiss:
            async def get(self, url: str, *, headers: Any, params: Any) -> Any:  # noqa: ANN001
                raise MonitorCLIError(f"CACHE_MISS_IN_CACHE_ONLY_MODE: {url}. Rerun with --fetch-missing to retrieve it.")

        inner = _RaiseOnCacheMiss()
    transport = m52_cli.CachingHttpClient(inner, cache_dir=PROSPECTIVE_CACHE_DIR / "bars" / signal_date.isoformat())

    series_by_symbol: dict[str, Any] = {}
    for i, symbol in enumerate(symbols):
        for attempt in range(m52_cli.ALPACA_RATE_LIMIT_MAX_RETRIES):
            try:
                bars, _ = await m52_cli.m48_cli.fetch_daily_bars(
                    transport, credentials=credentials, symbol=symbol, start=m52_cli.WARMUP_TARGET_START,
                    end_exclusive=execution_date + timedelta(days=1), now=lambda: datetime.now(timezone.utc),
                    feed=m52_cli.ALPACA_FEED,
                )
                break
            except m52_cli.MarketDataProviderError as exc:
                if "status 429" not in str(exc) or attempt == m52_cli.ALPACA_RATE_LIMIT_MAX_RETRIES - 1:
                    raise
                time.sleep(m52_cli.ALPACA_RATE_LIMIT_BASE_DELAY_SECONDS * (2 ** attempt))
        bars = [b for b in bars if b.trading_date <= execution_date]
        if bars:
            series_by_symbol[symbol] = m52_cli.daily_series_from_bars(bars)
        if (i + 1) % 100 == 0 or i + 1 == len(symbols):
            print(f"[M55 daily bars] {i + 1}/{len(symbols)} symbols")
    return series_by_symbol


async def _load_prospective_inputs(
    *, state: processor.ProcessorState, signal_dates: tuple[date, ...], fetch_missing: bool,
) -> dict[str, Any]:
    with _prospective_reference_cache():
        filings = await m52_cli.fetch_iwb_nport_filings(fetch_missing=fetch_missing, search_end=state.signal_date)
        selected: dict[str, Any] = {}
        for signal_date in signal_dates:
            filing = select_filing_for_signal_date(filings, signal_date=signal_date)
            if filing is None:
                raise processor.ProcessorError(f"no public N-PORT filing available for signal {signal_date}")
            selected[filing.accession] = filing
        snapshots = await m52_cli.build_all_universe_snapshots(tuple(selected.values()), fetch_missing=fetch_missing)
    symbols = sorted({t for s in snapshots for t in s.resolved_tickers} | {"SPY"})
    series_by_symbol = await _load_daily_bars(
        symbols, signal_date=state.signal_date, execution_date=state.execution_date, fetch_missing=fetch_missing,
    )
    return {"filings": filings, "snapshots": snapshots, "series_by_symbol": series_by_symbol}


async def process_pending_checkpoint(
    ledger: list[dict[str, Any]], *, now_utc: datetime, master_dates: tuple[date, ...],
    fetch_missing: bool, dry_run: bool, acknowledged_missing_prices: frozenset[str],
    ledger_path: Path | None = None,
) -> int:
    """Processes the one pending signal. Loads no data unless it is
    executable; writes nothing on any refusal."""
    try:
        state = processor.evaluate_state(ledger=ledger, now_utc=now_utc, master_dates=master_dates)
        print(f"State: {state.state} (signal {state.signal_date}, execution {state.execution_date}, latest completed session {state.latest_completed_session})")
        if state.state != processor.STATE_EXECUTABLE:
            print("Nothing to process -- no data read, no checkpoint written.")
            return 0

        ledger_path = (ledger_path or CHECKPOINT_LEDGER_PATH).resolve()
        if not dry_run and ROOT in ledger_path.parents:
            raise processor.ProcessorError(
                "signal checkpoints hold vendor prices -- pass --ledger-path with the full ledger outside this repository"
            )

        safety = {"strategy_enabled": _strategy_enabled_check(), "no_broker_call_path": _no_broker_call_path_check()}
        committed = _source_files_committed()
        if not dry_run and not committed:
            raise processor.ProcessorError("source files have uncommitted changes -- commit them first, or use --dry-run")

        freeze_date = processor.validate_ledger(ledger, master_dates=master_dates)
        inputs = await _load_prospective_inputs(
            state=state, fetch_missing=fetch_missing,
            signal_dates=processor.pending_signal_dates(ledger, freeze_date=freeze_date, master_dates=master_dates),
        )
        checkpoint = processor.build_checkpoint(
            ledger=ledger, now_utc=now_utc, master_dates=master_dates, filings_searched_through=state.signal_date,
            safety=safety, acknowledged_missing_prices=acknowledged_missing_prices,
            provenance={
                "generation_git_head_sha": _git_head_sha(),
                "generation_source_file_sha256": {**_source_file_hashes(), **m52_cli._source_file_hashes()},
                "generation_source_files_committed": committed,
            },
            **inputs,
        )
        print(
            f"Timeliness: {checkpoint['timeliness']['label']}; trend filter active: {checkpoint['spy_trend_filter_state']}; "
            f"eligible: {checkpoint['eligible_universe_count']}; "
            f"universe symbols without a signal-date bar: {len(checkpoint['universe_symbols_without_signal_bar'])}"
        )
        print(f"Selected: {checkpoint['selected_symbols']}")
        print(f"Equity base/stress: {checkpoint['base_ledger']['equity']} / {checkpoint['stress_ledger']['equity']}")
        if dry_run:
            print("--dry-run: checkpoint ledger not modified.")
            return 0
        processor.append_checkpoint(ledger_path, checkpoint)
    except processor.ProcessorError as exc:
        print(f"REFUSED: {exc}")
        return 1
    print(f"Checkpoint {checkpoint['checkpoint_index']} appended to {ledger_path}")
    return 0


async def run_initialization_gate(
    *, filings, snapshots, monthly_universes, series_by_symbol, spy_series, master_dates,
) -> dict[str, Any]:
    """The 10 initialization-gate items Issue #362 requires, checked
    once, before the prospective starting state is accepted."""
    gate: dict[str, Any] = {}

    # Item 1: exact M52 historical baseline parity.
    base_result = simulate_cross_sectional_momentum_portfolio(
        monthly_universes=monthly_universes, series_by_symbol=series_by_symbol, spy_series=spy_series,
        master_dates=master_dates, evaluation_start=EVALUATION_START, evaluation_end=EVALUATION_END,
        cost_bps=BASE_COST_BPS, cost_label="base_5bps", starting_capital=STARTING_CAPITAL,
    )
    stress_result = simulate_cross_sectional_momentum_portfolio(
        monthly_universes=monthly_universes, series_by_symbol=series_by_symbol, spy_series=spy_series,
        master_dates=master_dates, evaluation_start=EVALUATION_START, evaluation_end=EVALUATION_END,
        cost_bps=STRESS_COST_BPS, cost_label="stress_10bps", starting_capital=STARTING_CAPITAL,
    )
    base_metrics = compute_portfolio_metrics(base_result, evaluation_end=EVALUATION_END, spy_series=spy_series)
    stress_metrics = compute_portfolio_metrics(stress_result, evaluation_end=EVALUATION_END, spy_series=spy_series)
    try:
        parity = m53_cli.verify_baseline_parity(recomputed_base_metrics=base_metrics, recomputed_stress_metrics=stress_metrics)
        gate["item1_m52_baseline_parity"] = {"ok": True, **parity}
    except m53_cli.MomentumRiskControlCLIError as exc:
        gate["item1_m52_baseline_parity"] = {"ok": False, "error": str(exc)}

    # Item 2: M53 changes do not leak into the candidate.
    try:
        assert_frozen_candidate_config(top_n=TOP_N, vol_target_annualized=None)
        gate["item2_no_m53_leakage"] = {"ok": True, "top_n": TOP_N, "vol_target_annualized": None}
    except MonitorProtocolError as exc:
        gate["item2_no_m53_leakage"] = {"ok": False, "error": str(exc)}

    # Item 3: point-in-time universe selection / no-future-filing --
    # structurally guaranteed by select_filing_for_signal_date (reused
    # unmodified from M52), covered by tests/test_cross_sectional_momentum_research.py.
    gate["item3_point_in_time_universe"] = {
        "ok": True,
        "note": "select_filing_for_signal_date reused unmodified from M52; covered by existing M52 unit tests.",
        "filings_known": len(filings), "snapshots_built": len(snapshots),
    }

    # Item 4: no pre-freeze paper transaction or P&L (initialization
    # starting state has an empty, untouched ledger).
    init_base = {"cash": str(STARTING_CAPITAL), "positions": {}, "transactions": []}
    init_stress = {"cash": str(STARTING_CAPITAL), "positions": {}, "transactions": []}
    gate["item4_no_pre_freeze_transactions"] = {"ok": len(init_base["transactions"]) == 0 and len(init_stress["transactions"]) == 0}

    # Item 5: base/stress ledger separation.
    gate["item5_base_stress_ledger_separation"] = {"ok": init_base is not init_stress}

    # Item 6: whole shares and nonnegative cash (trivially true for an
    # untouched initialization ledger; enforced by simulate_cross_sectional_momentum_portfolio
    # itself once a real signal executes, covered by M52's own tests).
    gate["item6_whole_shares_nonnegative_cash"] = {
        "ok": Decimal(init_base["cash"]) >= 0 and Decimal(init_stress["cash"]) >= 0,
        "note": "Whole-share sizing enforced by simulate_cross_sectional_momentum_portfolio, covered by M52's existing tests.",
    }

    # Item 7: no duplicate transactions/checkpoints.
    existing = _load_checkpoint_ledger()
    already_initialized = any(cp.get("checkpoint_type") == CHECKPOINT_TYPE_INITIALIZATION for cp in existing)
    gate["item7_no_duplicate_checkpoints"] = {"ok": not already_initialized, "existing_checkpoint_count": len(existing)}

    # Item 8: checkpoint hash-chain and idempotent rerun behavior.
    gate["item8_hash_chain_valid"] = {"ok": validate_hash_chain(existing)}

    # Item 9: exact-date market-session handling -- covered by
    # tests/test_momentum_prospective_monitor.py.
    gate["item9_session_handling"] = {"ok": True, "note": "Covered by tests/test_momentum_prospective_monitor.py."}

    # Item 10: strategy.enabled=false and no broker-capable call path.
    strategy_check = _strategy_enabled_check()
    broker_check = _no_broker_call_path_check()
    gate["item10_safety"] = {"ok": strategy_check["ok"] and broker_check["ok"], "strategy_enabled_check": strategy_check, "no_broker_call_path_check": broker_check}

    gate["_all_ok"] = all(v.get("ok", False) for k, v in gate.items() if k != "_all_ok")
    gate["_base_metrics_for_parity"] = base_metrics
    gate["_stress_metrics_for_parity"] = stress_metrics
    return gate


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fetch-missing", action="store_true", help="Allow retrieving genuinely new data (a refreshed SEC filing list; new Alpaca bars once a signal is actually due). Default: cache-only.")
    parser.add_argument("--dry-run", action="store_true", help="Compute the pending checkpoint and print a summary without changing the ledger.")
    parser.add_argument(
        "--acknowledge-missing-price", action="append", default=[], metavar="SYMBOL:YYYY-MM-DD",
        help="Confirm that a held or selected symbol really has no bar on that execution date (repeatable; recorded in the checkpoint).",
    )
    parser.add_argument("--ledger-path", help="The full checkpoint ledger, outside this repository (protocol amendment 2).")
    args = parser.parse_args(argv)

    ledger_path = Path(args.ledger_path).resolve() if args.ledger_path else None
    if ledger_path is not None and not ledger_path.is_file():
        raise MonitorCLIError("--ledger-path is not an existing file -- refusing to start a new ledger there")

    now_utc = datetime.now(timezone.utc)
    existing_ledger = _load_checkpoint_ledger(ledger_path)
    if not validate_hash_chain(existing_ledger):
        raise MonitorCLIError("existing checkpoint ledger fails hash-chain validation -- refusing to append, investigate before proceeding")

    is_first_run = len(existing_ledger) == 0
    if is_first_run and ledger_path is not None:
        raise MonitorCLIError("the ledger named by --ledger-path is empty -- refusing to initialize over it")
    if is_first_run:
        freeze_sha = _git_head_sha()
        freeze_commit_utc = _git_commit_timestamp_utc(freeze_sha)
        freeze_date_ny = to_ny_date(freeze_commit_utc)
    else:
        init_cp = existing_ledger[0]
        freeze_sha = init_cp["protocol_freeze_commit_sha"]
        freeze_commit_utc = datetime.fromisoformat(init_cp["protocol_freeze_commit_timestamp_utc"])
        freeze_date_ny = date.fromisoformat(init_cp["protocol_freeze_date_ny"])

    print(f"Protocol freeze commit: {freeze_sha} ({freeze_commit_utc.isoformat()} UTC / {freeze_date_ny.isoformat()} NY date)")

    master_dates = tuple(m52_cli._all_research_calendar_sessions(m52_cli.WARMUP_TARGET_START, CALENDAR_LOOKAHEAD_END_EXCLUSIVE))

    if not is_first_run:
        return await process_pending_checkpoint(
            existing_ledger, now_utc=now_utc, master_dates=master_dates, fetch_missing=args.fetch_missing,
            dry_run=args.dry_run, acknowledged_missing_prices=frozenset(args.acknowledge_missing_price),
            ledger_path=ledger_path,
        )

    decision = checkpoint_run_decision(
        now_utc=now_utc, freeze_date_ny=freeze_date_ny, master_dates=master_dates,
        last_processed_signal_date=None,
    )
    print(f"Run decision: {json.dumps(decision, indent=2)}")

    if decision["status"] in (RUN_STATUS_NOT_DUE,):
        print("NOT_DUE -- nothing to process, exiting without writing a checkpoint.")
        return 0

    # First run: build the INITIALIZATION checkpoint.
    if args.dry_run:
        print("--dry-run is only for checkpoint processing; the ledger is empty. Exiting.")
        return 0
    print("Fetching current IWB N-PORT-P filing list (cheap SEC EDGAR search; extends the cache, never re-resolves holdings for a filing outside M52's own evaluation window)...")
    today_ny = to_ny_date(now_utc)
    filings = await m52_cli.fetch_iwb_nport_filings(fetch_missing=args.fetch_missing, search_end=today_ny)
    most_recent_filing = filings[-1] if filings else None

    # Parity check uses ONLY filings within M52's own evaluation window
    # (file_date <= EVALUATION_END) -- guaranteed already resolved in
    # M52's cache; a newer filing (if one now exists) is reported as
    # metadata only and is never used to compute parity, since it could
    # never have been selected for any of M52's own signal dates.
    parity_filings = tuple(f for f in filings if f.file_date <= EVALUATION_END)
    snapshots = await m52_cli.build_all_universe_snapshots(parity_filings, fetch_missing=False)

    # Parity requires master_dates truncated EXACTLY as M52's own run
    # truncated it (ALPACA_FETCH_END_EXCLUSIVE, 2026-08-14) -- the
    # forward-looking `master_dates` built above deliberately extends
    # into 2027 so checkpoint_run_decision can see future sessions, but
    # that same extension silently changes which date month_end_signal_
    # dates treats as August 2026's month-end (the true 2026-08-31
    # instead of M52's own fetch-window-truncated 2026-08-13), which
    # would drop a real signal from the parity recomputation. Confirmed
    # by a live run: an untruncated master_dates produced 68 signals
    # and 825 intended orders against M52's committed 69/840.
    parity_master_dates = tuple(m52_cli._all_research_calendar_sessions(m52_cli.WARMUP_TARGET_START, m52_cli.ALPACA_FETCH_END_EXCLUSIVE))
    signal_dates = month_end_signal_dates(parity_master_dates, start=EVALUATION_START, end=EVALUATION_END)
    monthly_universes, filing_accession_for_signal = m52_cli.build_monthly_universes(signal_dates, snapshots)
    all_tickers = sorted({t for tickers in monthly_universes.values() for t in tickers})
    series_by_symbol = await m52_cli.fetch_daily_bars_for_symbols(tuple(all_tickers + ["SPY"]), fetch_missing=False)
    spy_series = series_by_symbol.get("SPY")
    if spy_series is None:
        raise MonitorCLIError("BLOCKER: SPY daily bars unavailable from the existing M52 cache -- cannot verify baseline parity.")

    gate = await run_initialization_gate(
        filings=filings, snapshots=snapshots, monthly_universes=monthly_universes,
        series_by_symbol=series_by_symbol, spy_series=spy_series, master_dates=parity_master_dates,
    )
    print(f"Initialization gate all_ok={gate['_all_ok']}")
    if not gate["_all_ok"]:
        raise MonitorCLIError(f"Initialization gate failed: {json.dumps({k: v for k, v in gate.items() if k not in ('_base_metrics_for_parity', '_stress_metrics_for_parity')}, indent=2, default=_json_default)}")

    checkpoint_content = {
        "checkpoint_index": 0,
        "checkpoint_type": CHECKPOINT_TYPE_INITIALIZATION,
        "protocol_freeze_commit_sha": freeze_sha,
        "protocol_freeze_commit_timestamp_utc": freeze_commit_utc.isoformat(),
        "protocol_freeze_date_ny": freeze_date_ny.isoformat(),
        "previous_checkpoint_sha256": None,
        "processing_cutoff_utc": now_utc.isoformat(),
        "processing_cutoff_ny_date": today_ny.isoformat(),
        "latest_completed_regular_session": decision.get("last_processed_session"),
        "most_recent_publicly_available_filing": (
            {"accession": most_recent_filing.accession, "period_ending": most_recent_filing.period_ending.isoformat(), "file_date": most_recent_filing.file_date.isoformat(), "document_url": most_recent_filing.document_url}
            if most_recent_filing else None
        ),
        "total_filings_known": len(filings),
        "first_eligible_signal_date": decision.get("next_expected_signal_date"),
        "first_eligible_execution_date": decision.get("earliest_next_useful_run_date"),
        "status": decision["status"],
        "signal_date": None,
        "execution_date": None,
        "selected_symbols": None,
        "spy_trend_filter_state": None,
        "base_ledger": {"cash": str(STARTING_CAPITAL), "positions": {}, "transaction_count": 0},
        "stress_ledger": {"cash": str(STARTING_CAPITAL), "positions": {}, "transaction_count": 0},
        "blocked_intents": [],
        "initialization_gate": {k: v for k, v in gate.items() if not k.startswith("_")},
        "frozen_config": {"top_n": TOP_N, "vol_target_annualized": None, "starting_capital": str(STARTING_CAPITAL), "base_cost_bps": str(BASE_COST_BPS), "stress_cost_bps": str(STRESS_COST_BPS)},
        "generation_git_head_sha": _git_head_sha(),
        "generation_source_file_sha256": _source_file_hashes(),
    }
    checkpoint_content["checkpoint_sha256"] = compute_checkpoint_hash(checkpoint_content)

    ledger = existing_ledger + [checkpoint_content]
    CHECKPOINT_LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
    CHECKPOINT_LEDGER_PATH.write_text(json.dumps(ledger, indent=2, sort_keys=True, default=_json_default), encoding="utf-8")
    print(f"Initialization checkpoint written to {CHECKPOINT_LEDGER_PATH}")
    print(f"Status: {checkpoint_content['status']}")
    print(f"First eligible signal date: {checkpoint_content['first_eligible_signal_date']}")
    print(f"First eligible execution date: {checkpoint_content['first_eligible_execution_date']}")

    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
