"""M55 (Issue #388): processes ONE pending monthly signal into ONE
append-only checkpoint. Implements the contract frozen in
docs/research/M55_FUTURE_PROSPECTIVE_CHECKPOINT_PROCESSOR_FREEZE.md.

No network access and no strategy logic of its own. The caller supplies
already-loaded inputs; selection and accounting are M52's frozen
`simulate_cross_sectional_momentum_portfolio`, called with its defaults.

Each checkpoint is a full replay, from the first prospective signal, on a
single data snapshot. Vendor bars are split- and dividend-adjusted as of
the retrieval date, so splicing newly retrieved bars onto older ones
would mix two price bases. Earlier checkpoints are never rewritten: the
replay must reproduce their recorded decisions (signal date, filing,
trend state, selected symbols) or nothing is written, and any change in
restated share quantities is recorded.
"""
from __future__ import annotations

import hashlib
import json
import os
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping, Sequence

from src import cross_sectional_momentum_research as m52
from src.momentum_prospective_monitor import (
    CHECKPOINT_TYPE_INITIALIZATION,
    CHECKPOINT_TYPE_SIGNAL,
    assert_frozen_candidate_config,
    compute_checkpoint_hash,
    first_eligible_signal_date,
    latest_completed_regular_session,
    month_end_sessions,
    to_ny_date,
    validate_hash_chain,
)

STATE_WAITING_FOR_SIGNAL_COMPLETION = "WAITING_FOR_SIGNAL_COMPLETION"
STATE_WAITING_FOR_EXECUTION_DATA = "WAITING_FOR_EXECUTION_DATA"
STATE_EXECUTABLE = "EXECUTABLE"
STATE_NOT_DUE = "NOT_DUE"

CHECKPOINT_STATUS_SIGNAL_RECORDED = "SIGNAL_RECORDED"
TIMELY = "TIMELY"
RECONSTRUCTED_LATE = "RECONSTRUCTED_LATE"
#: A checkpoint is TIMELY only if at most this many regular sessions had
#: completed after its execution date when it was processed (one trading
#: week). The raw count is recorded too.
TIMELY_MAX_SESSIONS_AFTER_EXECUTION = 5

#: M52 constants that define the candidate, written as literals so that a
#: later edit to the research module cannot silently change what M55
#: monitors.
EXPECTED_CANDIDATE_CONSTANTS: Mapping[str, str] = {
    "TOP_N": "15",
    "STARTING_CAPITAL": "30000",
    "BASE_COST_BPS": "0.0005",
    "STRESS_COST_BPS": "0.0010",
    "MOMENTUM_LOOKBACK_SESSIONS": "252",
    "MOMENTUM_SKIP_SESSIONS": "21",
    "TREND_FILTER_SMA_SESSIONS": "200",
    "LIQUIDITY_LOOKBACK_SESSIONS": "60",
    "MIN_MEDIAN_CLOSE": "10",
    "MIN_MEDIAN_DOLLAR_VOLUME": "50000000",
    "MIN_MEDIAN_SHARE_VOLUME": "500000",
    "MIN_SESSION_COVERAGE_PCT": "0.95",
}

_COST_SCENARIOS = (("base_ledger", "base_5bps", "BASE_COST_BPS"), ("stress_ledger", "stress_10bps", "STRESS_COST_BPS"))


class ProcessorError(RuntimeError):
    """Refused: the checkpoint cannot be produced from trustworthy inputs.
    Nothing is written."""


@dataclass(frozen=True)
class ProcessorState:
    state: str
    signal_date: date
    execution_date: date
    latest_completed_session: date | None


def _frozen_config() -> dict[str, Any]:
    return {
        "top_n": m52.TOP_N, "vol_target_annualized": None, "starting_capital": str(m52.STARTING_CAPITAL),
        "base_cost_bps": str(m52.BASE_COST_BPS), "stress_cost_bps": str(m52.STRESS_COST_BPS),
    }


def assert_candidate_unchanged() -> None:
    assert_frozen_candidate_config(top_n=m52.TOP_N, vol_target_annualized=None)
    drifted = {
        name: str(getattr(m52, name))
        for name, expected in EXPECTED_CANDIDATE_CONSTANTS.items()
        if str(getattr(m52, name)) != expected
    }
    if drifted:
        raise ProcessorError(f"configuration drift in the frozen M52 candidate: {drifted}")


def _signal_checkpoints(ledger: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [cp for cp in ledger if cp.get("checkpoint_type") == CHECKPOINT_TYPE_SIGNAL]


def validate_ledger(ledger: Sequence[Mapping[str, Any]], *, master_dates: Sequence[date]) -> date:
    """Returns the freeze date. The ledger must start with the
    initialization checkpoint, chain correctly, and record consecutive
    month-end signals from the first eligible one -- no gap, repeat or
    reordering."""
    assert_candidate_unchanged()
    if not ledger or ledger[0].get("checkpoint_type") != CHECKPOINT_TYPE_INITIALIZATION:
        raise ProcessorError("ledger must begin with the initialization checkpoint")
    if not validate_hash_chain(ledger):
        raise ProcessorError("ledger fails hash-chain validation")
    if [cp.get("checkpoint_index") for cp in ledger] != list(range(len(ledger))):
        raise ProcessorError("checkpoint indexes are not consecutive")
    if ledger[0].get("frozen_config") != _frozen_config():
        raise ProcessorError("frozen configuration in the ledger differs from the current candidate")
    signals = _signal_checkpoints(ledger)
    if len(signals) != len(ledger) - 1:
        raise ProcessorError("unexpected checkpoint type after initialization")
    freeze_date = date.fromisoformat(ledger[0]["protocol_freeze_date_ny"])
    first = first_eligible_signal_date(freeze_date_ny=freeze_date, master_dates=master_dates)
    expected = [d for d in month_end_sessions(master_dates) if first is not None and d >= first][: len(signals)]
    if [cp.get("signal_date") for cp in signals] != [d.isoformat() for d in expected]:
        raise ProcessorError("recorded signal dates are not the consecutive month-ends from the first eligible signal")
    return freeze_date


def _next_session(master_dates: Sequence[date], day: date) -> date:
    i = bisect_right(master_dates, day)
    if i >= len(master_dates):
        raise ProcessorError(f"calendar does not extend past {day}")
    return master_dates[i]


def pending_signal_dates(ledger: Sequence[Mapping[str, Any]], *, freeze_date: date, master_dates: Sequence[date]) -> tuple[date, ...]:
    """Every signal from the first eligible one through the next
    unrecorded one. The last element is the pending signal."""
    first = first_eligible_signal_date(freeze_date_ny=freeze_date, master_dates=master_dates)
    month_ends = [d for d in month_end_sessions(master_dates) if first is not None and d >= first]
    count = len(_signal_checkpoints(ledger)) + 1
    # The final month present in `master_dates` may be truncated, so it is
    # never accepted as a true month-end.
    if len(month_ends) <= count:
        raise ProcessorError("calendar does not extend far enough to identify the next month-end signal")
    return tuple(month_ends[:count])


def evaluate_state(
    *, ledger: Sequence[Mapping[str, Any]], now_utc: datetime, master_dates: Sequence[date],
) -> ProcessorState:
    freeze_date = validate_ledger(ledger, master_dates=master_dates)
    signal_date = pending_signal_dates(ledger, freeze_date=freeze_date, master_dates=master_dates)[-1]
    execution_date = _next_session(master_dates, signal_date)
    latest = latest_completed_regular_session(now_utc=now_utc, master_dates=master_dates)
    if latest is None or latest < signal_date:
        state = STATE_WAITING_FOR_SIGNAL_COMPLETION if to_ny_date(now_utc) >= signal_date else STATE_NOT_DUE
    elif latest < execution_date:
        state = STATE_WAITING_FOR_EXECUTION_DATA
    else:
        state = STATE_EXECUTABLE
    return ProcessorState(state=state, signal_date=signal_date, execution_date=execution_date, latest_completed_session=latest)


def input_data_sha256(series_by_symbol: Mapping[str, Any]) -> str:
    """Fingerprint of exactly the bars the replay consumed."""
    digest = hashlib.sha256()
    for symbol in sorted(series_by_symbol):
        s = series_by_symbol[symbol]
        for row in zip(s.dates, s.opens, s.highs, s.lows, s.closes, s.volumes):
            digest.update(f"{symbol}|{'|'.join(str(v) for v in row)}\n".encode("utf-8"))
    return digest.hexdigest()


def _has_bar(series: Any, day: date) -> bool:
    if series is None:
        return False
    i = bisect_left(series.dates, day)
    return i < len(series.dates) and series.dates[i] == day


def _last_close(series: Any, day: date) -> Decimal:
    return series.closes[bisect_right(series.dates, day) - 1]


def _positions_before(result: Any, day: date) -> dict[str, int]:
    held: dict[str, int] = {}
    for snapshot in result.daily_snapshots:
        if snapshot.date >= day:
            break
        held = snapshot.positions
    return dict(held)


def _positions_on(result: Any, day: date) -> dict[str, int]:
    return next((dict(s.positions) for s in result.daily_snapshots if s.date == day), {})


def _average_costs(transactions: Sequence[Any]) -> dict[str, tuple[int, Decimal]]:
    """Weighted-average cost per share, the same rule the frozen
    simulation applies: updated on buys, unchanged by partial sells."""
    book: dict[str, tuple[int, Decimal]] = {}
    for t in transactions:
        quantity, average = book.get(t.symbol, (0, Decimal(0)))
        if t.side == "BUY":
            new_quantity = quantity + t.quantity
            book[t.symbol] = (new_quantity, (average * quantity + t.notional + t.cost) / new_quantity)
        elif quantity - t.quantity > 0:
            book[t.symbol] = (quantity - t.quantity, average)
        else:
            book.pop(t.symbol, None)
    return book


def _ledger_view(result: Any, *, series_by_symbol: Mapping[str, Any], execution_date: date) -> dict[str, Any]:
    final = result.daily_snapshots[-1]
    if final.date != execution_date or final.cash != result.final_cash:
        raise ProcessorError("reconciliation failed: daily snapshots disagree with the simulated ledger")
    book = _average_costs(result.transactions)
    if {s: q for s, (q, _) in book.items()} != final.positions:
        raise ProcessorError("reconciliation failed: positions disagree with the transaction ledger")

    positions: dict[str, Any] = {}
    market_value = Decimal(0)
    unrealized = Decimal(0)
    for symbol in sorted(final.positions):
        quantity, average = book[symbol]
        close = _last_close(series_by_symbol[symbol], execution_date)
        value = close * quantity
        gain = (close - average) * quantity
        market_value += value
        unrealized += gain
        positions[symbol] = {
            "quantity": quantity, "avg_cost_basis": average, "mark_price": close,
            "market_value": value, "unrealized_pnl": gain,
        }
    if final.cash + market_value != final.equity:
        raise ProcessorError("reconciliation failed: cash plus positions does not equal equity")

    peak = m52.STARTING_CAPITAL
    max_drawdown = Decimal(0)
    for snapshot in result.daily_snapshots:
        peak = max(peak, snapshot.equity)
        max_drawdown = max(max_drawdown, (peak - snapshot.equity) / peak)

    def _row(t: Any) -> dict[str, Any]:
        return {
            "symbol": t.symbol, "side": t.side, "quantity": t.quantity, "price": t.price,
            "notional": t.notional, "cost": t.cost, "reason": t.reason, "realized_pnl": t.realized_pnl,
        }

    return {
        "cash": final.cash,
        "positions": positions,
        "equity": final.equity,
        "transaction_count": len(result.transactions),
        "transactions": [_row(t) for t in result.transactions if t.date == execution_date],
        "blocked_intents": [
            {"symbol": b.symbol, "side": b.side, "desired_quantity": b.desired_quantity,
             "filled_quantity": b.filled_quantity, "reason": b.reason}
            for b in result.blocked_intents if b.date == execution_date
        ],
        "cumulative_costs": sum((t.cost for t in result.transactions), Decimal(0)),
        "cumulative_realized_pnl": sum((t.realized_pnl for t in result.transactions if t.realized_pnl is not None), Decimal(0)),
        "unrealized_pnl": unrealized,
        "max_drawdown_pct": max_drawdown,
        "gross_exposure_pct": market_value / final.equity if final.equity else Decimal(0),
    }


def _json_native(value: Any) -> Any:
    def _default(v: Any) -> Any:
        if isinstance(v, (date, datetime)):
            return v.isoformat()
        if isinstance(v, Decimal):
            return str(v)
        raise ProcessorError(f"cannot serialize {type(v).__name__} into a checkpoint")

    return json.loads(json.dumps(value, default=_default))


def build_checkpoint(
    *,
    ledger: Sequence[Mapping[str, Any]],
    now_utc: datetime,
    master_dates: Sequence[date],
    filings: Sequence[Any],
    filings_searched_through: date,
    snapshots: Sequence[Any],
    series_by_symbol: Mapping[str, Any],
    safety: Mapping[str, Any],
    provenance: Mapping[str, Any],
    acknowledged_missing_prices: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Builds, but does not write, the checkpoint for the one pending
    signal. `acknowledged_missing_prices` holds "SYMBOL:YYYY-MM-DD"
    entries the operator has confirmed have no bar for a real reason
    (for example a delisting); the frozen simulation then treats them as
    it always has."""
    state = evaluate_state(ledger=ledger, now_utc=now_utc, master_dates=master_dates)
    if state.state != STATE_EXECUTABLE:
        raise ProcessorError(f"not executable: {state.state}")
    if not safety or not all(check.get("ok") is True for check in safety.values()):
        raise ProcessorError(f"safety checks did not pass: {dict(safety)}")

    freeze_date = validate_ledger(ledger, master_dates=master_dates)
    signal_dates = pending_signal_dates(ledger, freeze_date=freeze_date, master_dates=master_dates)
    signal_date, execution_date = state.signal_date, state.execution_date
    execution_dates = [_next_session(master_dates, d) for d in signal_dates]

    if filings_searched_through < signal_date:
        raise ProcessorError(f"filing list only searched through {filings_searched_through}, before the signal date {signal_date}")
    snapshot_by_accession = {s.filing.accession: s for s in snapshots}
    monthly_universes: dict[date, tuple[str, ...]] = {}
    accessions: dict[date, str] = {}
    for d in signal_dates:
        filing = m52.select_filing_for_signal_date(filings, signal_date=d)
        if filing is None:
            raise ProcessorError(f"no public N-PORT filing available for signal {d}")
        snapshot = snapshot_by_accession.get(filing.accession)
        if snapshot is None or not snapshot.resolved_tickers:
            raise ProcessorError(f"missing resolved holdings for filing {filing.accession} (signal {d})")
        monthly_universes[d] = snapshot.resolved_tickers
        accessions[d] = filing.accession

    spy = series_by_symbol.get("SPY")
    if spy is None:
        raise ProcessorError("SPY bars are missing")
    for d, e in zip(signal_dates, execution_dates):
        window = m52.TREND_FILTER_SMA_SESSIONS + 1
        if not _has_bar(spy, d) or bisect_right(spy.dates, d) < window:
            raise ProcessorError(f"SPY history is insufficient for the trend filter on {d}")
        if not _has_bar(spy, e):
            raise ProcessorError(f"SPY has no bar on execution date {e}: execution data incomplete")
    future = sorted(sym for sym, s in series_by_symbol.items() if s.dates and s.dates[-1] > execution_date)
    if future:
        raise ProcessorError(f"bars dated after the execution date {execution_date}: {future[:10]}")

    results = {}
    for ledger_key, cost_label, cost_name in _COST_SCENARIOS:
        results[ledger_key] = m52.simulate_cross_sectional_momentum_portfolio(
            monthly_universes=monthly_universes, series_by_symbol=series_by_symbol, spy_series=spy,
            master_dates=master_dates, evaluation_start=execution_dates[0], evaluation_end=execution_date,
            cost_bps=getattr(m52, cost_name), cost_label=cost_label, starting_capital=m52.STARTING_CAPITAL,
            filing_accession_for_signal=accessions,
        )
    base = results["base_ledger"]
    signals = {s.signal_date: s for s in base.monthly_signals if s.signal_date in set(signal_dates)}
    if set(signals) != set(signal_dates):
        raise ProcessorError("the replay did not produce every expected signal")

    missing: set[str] = set()
    for result in results.values():
        for d, e in zip(signal_dates, execution_dates):
            for symbol in set(signals[d].selected) | set(_positions_before(result, e)):
                if not _has_bar(series_by_symbol.get(symbol), e):
                    missing.add(f"{symbol}:{e.isoformat()}")
    unacknowledged = sorted(missing - acknowledged_missing_prices)
    if unacknowledged:
        raise ProcessorError(f"no execution-day bar for: {unacknowledged}. Confirm the reason before acknowledging.")

    restatements: list[dict[str, Any]] = []
    for recorded in _signal_checkpoints(ledger):
        d = date.fromisoformat(recorded["signal_date"])
        replayed = signals[d]
        now_decision = (accessions[d], replayed.trend_active, list(replayed.selected))
        then_decision = (recorded["filing"]["accession"], recorded["spy_trend_filter_state"], recorded["selected_symbols"])
        if now_decision != then_decision:
            raise ProcessorError(
                f"replay does not reproduce the recorded decision for {d}: recorded {then_decision}, now {now_decision}. "
                "Investigate and record a documented correction; the original checkpoint stays."
            )
        e = date.fromisoformat(recorded["execution_date"])
        for ledger_key, result in results.items():
            before = {s: p["quantity"] for s, p in recorded[ledger_key]["positions"].items()}
            after = _positions_on(result, e)
            if before != after:
                restatements.append({"ledger": ledger_key, "execution_date": e, "recorded_quantities": before, "replayed_quantities": after})

    views = {key: _ledger_view(result, series_by_symbol=series_by_symbol, execution_date=execution_date) for key, result in results.items()}
    for key, result in results.items():
        keys = [(t.date, t.symbol, t.side, t.reason) for t in result.transactions]
        if len(keys) != len(set(keys)):
            raise ProcessorError(f"{key}: duplicate transaction")
        if any(s.cash < 0 for s in result.daily_snapshots):
            raise ProcessorError(f"{key}: negative cash")

    signal = signals[signal_date]
    filing = next(f for f in filings if f.accession == accessions[signal_date])
    snapshot = snapshot_by_accession[filing.accession]
    latest = state.latest_completed_session
    sessions_late = bisect_right(master_dates, latest) - bisect_right(master_dates, execution_date)

    content = _json_native({
        "checkpoint_index": len(ledger),
        "checkpoint_type": CHECKPOINT_TYPE_SIGNAL,
        "status": CHECKPOINT_STATUS_SIGNAL_RECORDED,
        "protocol_freeze_commit_sha": ledger[0]["protocol_freeze_commit_sha"],
        "previous_checkpoint_sha256": ledger[-1]["checkpoint_sha256"],
        "processing_cutoff_utc": now_utc,
        "processing_cutoff_ny_date": to_ny_date(now_utc),
        "latest_completed_regular_session": latest,
        "signal_date": signal_date,
        "execution_date": execution_date,
        "timeliness": {
            "label": TIMELY if sessions_late <= TIMELY_MAX_SESSIONS_AFTER_EXECUTION else RECONSTRUCTED_LATE,
            "completed_sessions_after_execution": sessions_late,
        },
        "filing": {
            "accession": filing.accession, "period_ending": filing.period_ending, "file_date": filing.file_date,
            "document_url": filing.document_url, "raw_holdings_sha256": snapshot.raw_holdings_sha256,
            "normalized_holdings_sha256": snapshot.normalized_holdings_sha256,
            "holdings_count": len(snapshot.holdings), "resolved_count": len(snapshot.resolved_tickers),
            "unresolved_count": snapshot.unresolved_count,
        },
        "filings_searched_through": filings_searched_through,
        "spy_trend_filter_state": signal.trend_active,
        "eligible_universe_count": signal.eligible_count,
        "universe_symbols_without_signal_bar": sorted(
            s for s in monthly_universes[signal_date] if not _has_bar(series_by_symbol.get(s), signal_date)
        ),
        "selected_symbols": list(signal.selected),
        "selected_ranks": [{"rank": i, "symbol": s} for i, s in enumerate(signal.selected, start=1)],
        **views,
        "blocked_intents": [{"ledger": key, **intent} for key, view in views.items() for intent in view["blocked_intents"]],
        "integrity": {
            "prior_chain_valid": True,
            "replay_matches_recorded_decisions": True,
            "reconciled": True,
            "safety": safety,
            "quantity_restatements": restatements,
            "acknowledged_missing_prices": sorted(missing),
        },
        "input_data_sha256": input_data_sha256(series_by_symbol),
        "frozen_config": _frozen_config(),
        **provenance,
    })
    content["checkpoint_sha256"] = compute_checkpoint_hash(content)
    return content


def append_checkpoint(path: Path, checkpoint: Mapping[str, Any]) -> None:
    """Appends one element to the JSON array without re-serializing what
    is already there, so earlier checkpoints stay byte-for-byte."""
    original = path.read_bytes()
    ledger = json.loads(original)
    if any(cp.get("signal_date") == checkpoint["signal_date"] for cp in ledger):
        raise ProcessorError(f"signal {checkpoint['signal_date']} is already recorded")
    if not validate_hash_chain([*ledger, checkpoint]):
        raise ProcessorError("new checkpoint does not extend the hash chain")

    newline = b"\r\n" if b"\r\n" in original else b"\n"
    head = original.rstrip()
    if not head.endswith(b"]"):
        raise ProcessorError("ledger file is not a JSON array")
    head = head[:-1].rstrip()
    element = json.dumps(checkpoint, indent=2, sort_keys=True).split("\n")
    addition = newline.join(("  " + line).encode("utf-8") for line in element)
    updated = head + b"," + newline + addition + newline + b"]" + original[len(original.rstrip()):]

    if not updated.startswith(head) or json.loads(updated) != [*ledger, dict(checkpoint)]:
        raise ProcessorError("append verification failed")
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(updated)
    os.replace(temporary, path)
