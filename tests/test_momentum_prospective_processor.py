"""M55 (Issue #388): the future-checkpoint processor, exercised with
synthetic prices on the real exchange calendar. No network, no M52 cache,
and only a temporary copy of the committed ledger.
"""
from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

import scripts.monitor_momentum_prospective as monitor
import scripts.research_cross_sectional_momentum as m52_cli
from src import cross_sectional_momentum_research as m52
from src import momentum_prospective_processor as processor
from src.momentum_prospective_monitor import compute_checkpoint_hash, validate_hash_chain
from src.orb_capital_target_strategy_family_research import DailySeries

ROOT = Path(__file__).resolve().parents[1]
MASTER = tuple(m52_cli._all_research_calendar_sessions(date(2020, 1, 2), date(2027, 10, 1)))
SYMBOLS = tuple(f"S{i:02d}" for i in range(20))
SAFE = {"strategy_enabled": {"ok": True}, "no_broker_call_path": {"ok": True}}
FILING = m52.NportFiling(
    series_id="S000000000", cik="0000000000", accession="0000000000-26-000001",
    period_ending=date(2026, 3, 31), file_date=date(2026, 5, 22), document_url="https://example.invalid/primary_doc.xml",
)
FIRST_SIGNAL, FIRST_EXECUTION = date(2026, 8, 31), date(2026, 9, 1)
SECOND_SIGNAL, SECOND_EXECUTION = date(2026, 9, 30), date(2026, 10, 1)


def _utc(day: date, hour: int = 22) -> datetime:
    return datetime(day.year, day.month, day.day, hour, tzinfo=timezone.utc)


def _series(symbol: str, through: date, *, price: int = 100, drift: str = "0.01", start: date = date(2025, 1, 2)) -> DailySeries:
    days = tuple(d for d in MASTER if start <= d <= through)
    closes = tuple(Decimal(price) + Decimal(drift) * i for i in range(len(days)))
    return DailySeries(symbol, days, closes, closes, closes, closes, (2_000_000,) * len(days))


def _market(through: date) -> dict[str, DailySeries]:
    """Momentum rises with the symbol number, so S05..S19 are selected."""
    market = {s: _series(s, through, drift=str(Decimal("0.01") * (i + 1))) for i, s in enumerate(SYMBOLS)}
    market["SPY"] = _series("SPY", through, price=400, drift="0.5")
    return market


def _snapshot(symbols: tuple[str, ...] = SYMBOLS) -> m52.UniverseSnapshot:
    holdings = tuple(
        m52.ResolvedHolding(
            raw=m52.RawHolding(name=s, cusip=s, isin=None, asset_category="EC", issuer_category="CORP", invest_country="US"),
            ticker=s, resolution_status="RESOLVED",
        )
        for s in symbols
    )
    return m52.UniverseSnapshot(filing=FILING, holdings=holdings, raw_holdings_sha256="r", normalized_holdings_sha256="n")


@pytest.fixture()
def ledger_path(tmp_path: Path) -> Path:
    """The committed ledger cut back to its initialization checkpoint, so
    months recorded later do not change where these tests start."""
    path = tmp_path / "checkpoints.json"
    initialization = json.loads(monitor.CHECKPOINT_LEDGER_PATH.read_text(encoding="utf-8"))[:1]
    path.write_text(json.dumps(initialization, indent=2, sort_keys=True), encoding="utf-8")
    return path


def _ledger(path: Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))


def _build(ledger: list[dict], *, signal: date = FIRST_SIGNAL, execution: date = FIRST_EXECUTION, **overrides) -> dict:
    kwargs = {
        "ledger": ledger, "now_utc": _utc(execution), "master_dates": MASTER, "filings": (FILING,),
        "filings_searched_through": signal, "snapshots": (_snapshot(),), "series_by_symbol": _market(execution),
        "safety": SAFE, "provenance": {"generation_git_head_sha": "test"},
    }
    kwargs.update(overrides)
    return processor.build_checkpoint(**kwargs)


def _record_first(ledger_path: Path) -> dict:
    checkpoint = _build(_ledger(ledger_path))
    processor.append_checkpoint(ledger_path, checkpoint)
    return checkpoint


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (_utc(date(2026, 8, 28)), processor.STATE_NOT_DUE),
        (_utc(FIRST_SIGNAL, 14), processor.STATE_WAITING_FOR_SIGNAL_COMPLETION),
        (_utc(FIRST_SIGNAL), processor.STATE_WAITING_FOR_EXECUTION_DATA),
        (_utc(FIRST_EXECUTION, 14), processor.STATE_WAITING_FOR_EXECUTION_DATA),
        (_utc(FIRST_EXECUTION), processor.STATE_EXECUTABLE),
    ],
)
def test_states_for_first_signal(ledger_path, now, expected):
    state = processor.evaluate_state(ledger=_ledger(ledger_path), now_utc=now, master_dates=MASTER)
    assert state.state == expected
    assert (state.signal_date, state.execution_date) == (FIRST_SIGNAL, FIRST_EXECUTION)


def test_labor_day_is_not_a_completed_session(ledger_path):
    state = processor.evaluate_state(ledger=_ledger(ledger_path), now_utc=_utc(date(2026, 9, 8), 12), master_dates=MASTER)
    assert state.latest_completed_session == date(2026, 9, 4)


def test_first_checkpoint_content(ledger_path):
    ledger = _ledger(ledger_path)
    checkpoint = _build(ledger)

    assert validate_hash_chain([*ledger, checkpoint])
    assert checkpoint["selected_symbols"] == [f"S{i:02d}" for i in range(19, 4, -1)]
    assert checkpoint["selected_ranks"][0] == {"rank": 1, "symbol": "S19"}
    assert checkpoint["eligible_universe_count"] == 20
    assert checkpoint["timeliness"] == {"label": "TIMELY", "completed_sessions_after_execution": 0}
    assert checkpoint["filing"]["accession"] == FILING.accession
    base, stress = checkpoint["base_ledger"], checkpoint["stress_ledger"]
    assert len(base["positions"]) == 15
    assert all(isinstance(p["quantity"], int) and p["quantity"] > 0 for p in base["positions"].values())
    assert Decimal(base["cash"]) >= 0 and Decimal(stress["cash"]) >= 0
    assert Decimal(stress["cumulative_costs"]) > Decimal(base["cumulative_costs"])
    assert Decimal(base["equity"]) == Decimal(base["cash"]) + sum(Decimal(p["market_value"]) for p in base["positions"].values())


def test_late_processing_is_labelled(ledger_path):
    checkpoint = _build(_ledger(ledger_path), now_utc=_utc(date(2026, 12, 28)))
    assert checkpoint["timeliness"]["label"] == "RECONSTRUCTED_LATE"
    assert checkpoint["timeliness"]["completed_sessions_after_execution"] > 5


def test_append_preserves_existing_bytes_and_refuses_duplicates(ledger_path):
    original = ledger_path.read_bytes()
    checkpoint = _record_first(ledger_path)

    updated = ledger_path.read_bytes()
    assert updated.startswith(original.rstrip()[:-1].rstrip())
    assert _ledger(ledger_path)[0] == json.loads(original)[0]
    assert validate_hash_chain(_ledger(ledger_path))
    with pytest.raises(processor.ProcessorError, match="already recorded"):
        processor.append_checkpoint(ledger_path, checkpoint)
    assert ledger_path.read_bytes() == updated


def test_rerun_after_append_moves_to_next_signal(ledger_path):
    _record_first(ledger_path)
    state = processor.evaluate_state(ledger=_ledger(ledger_path), now_utc=_utc(FIRST_EXECUTION), master_dates=MASTER)
    assert (state.state, state.signal_date) == (processor.STATE_NOT_DUE, SECOND_SIGNAL)


def test_second_checkpoint_extends_the_chain(ledger_path):
    first = _record_first(ledger_path)
    second = _build(_ledger(ledger_path), signal=SECOND_SIGNAL, execution=SECOND_EXECUTION)

    assert second["checkpoint_index"] == 2
    assert second["previous_checkpoint_sha256"] == first["checkpoint_sha256"]
    assert second["integrity"]["quantity_restatements"] == []
    assert second["base_ledger"]["transaction_count"] >= first["base_ledger"]["transaction_count"]


def test_split_restatement_is_recorded_not_refused(ledger_path):
    first = _record_first(ledger_path)
    market = _market(SECOND_EXECUTION)
    s = market["S19"]
    halved = tuple(c / 2 for c in s.closes)
    market["S19"] = DailySeries("S19", s.dates, halved, halved, halved, halved, tuple(v * 2 for v in s.volumes))

    second = _build(_ledger(ledger_path), signal=SECOND_SIGNAL, execution=SECOND_EXECUTION, series_by_symbol=market)

    restated = second["integrity"]["quantity_restatements"][0]
    assert restated["recorded_quantities"] == {k: v["quantity"] for k, v in first["base_ledger"]["positions"].items()}
    assert restated["replayed_quantities"]["S19"] > restated["recorded_quantities"]["S19"]


def test_replay_that_changes_a_recorded_decision_is_refused(ledger_path):
    _record_first(ledger_path)
    market = _market(SECOND_EXECUTION)
    market["S19"] = _series("S19", SECOND_EXECUTION, drift="0")

    with pytest.raises(processor.ProcessorError, match="does not reproduce"):
        _build(_ledger(ledger_path), signal=SECOND_SIGNAL, execution=SECOND_EXECUTION, series_by_symbol=market)


def test_missing_execution_price_needs_acknowledgement(ledger_path):
    market = _market(FIRST_EXECUTION)
    market["S19"] = _series("S19", FIRST_SIGNAL, drift="0.20")

    with pytest.raises(processor.ProcessorError, match="S19:2026-09-01"):
        _build(_ledger(ledger_path), series_by_symbol=market)

    checkpoint = _build(_ledger(ledger_path), series_by_symbol=market, acknowledged_missing_prices=frozenset({"S19:2026-09-01"}))
    assert checkpoint["integrity"]["acknowledged_missing_prices"] == ["S19:2026-09-01"]
    assert {"ledger": "base_ledger", "symbol": "S19", "side": "BUY", "desired_quantity": 0, "filled_quantity": 0,
            "reason": "no execution price available"} in checkpoint["blocked_intents"]


def _without_spy_execution_bar() -> dict[str, DailySeries]:
    market = _market(FIRST_EXECUTION)
    market["SPY"] = _series("SPY", FIRST_SIGNAL, price=400, drift="0.5")
    return market


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"filings_searched_through": date(2026, 8, 28)}, "only searched through"),
        ({"filings": ()}, "no public N-PORT filing"),
        ({"snapshots": ()}, "missing resolved holdings"),
        ({"series_by_symbol": {}}, "SPY bars are missing"),
        ({"series_by_symbol": {"SPY": _series("SPY", FIRST_EXECUTION, start=date(2026, 6, 1))}}, "insufficient"),
        ({"series_by_symbol": _without_spy_execution_bar()}, "execution data incomplete"),
        ({"series_by_symbol": _market(date(2026, 9, 2))}, "dated after the execution date"),
        ({"safety": {"strategy_enabled": {"ok": False}}}, "safety checks"),
        ({"now_utc": _utc(FIRST_SIGNAL)}, "not executable"),
    ],
)
def test_refusals(ledger_path, overrides, message):
    with pytest.raises(processor.ProcessorError, match=message):
        _build(_ledger(ledger_path), **overrides)


def test_configuration_drift_is_refused(ledger_path, monkeypatch):
    monkeypatch.setattr(m52, "MOMENTUM_SKIP_SESSIONS", 20)
    with pytest.raises(processor.ProcessorError, match="configuration drift"):
        _build(_ledger(ledger_path))


def test_tampered_ledger_is_refused(ledger_path):
    ledger = _ledger(ledger_path)
    ledger[0]["base_ledger"]["cash"] = "31000"
    with pytest.raises(processor.ProcessorError, match="hash-chain"):
        _build(ledger)


def test_skipped_signal_in_ledger_is_refused(ledger_path):
    ledger = _ledger(ledger_path)
    skipped = _build(ledger)
    skipped.pop("checkpoint_sha256")
    skipped["signal_date"] = SECOND_SIGNAL.isoformat()
    skipped["checkpoint_sha256"] = compute_checkpoint_hash(skipped)
    with pytest.raises(processor.ProcessorError, match="consecutive month-ends"):
        processor.evaluate_state(ledger=[*ledger, skipped], now_utc=_utc(date(2026, 12, 1)), master_dates=MASTER)


def _run(ledger_path: Path, *, now: datetime, dry_run: bool) -> int:
    return asyncio.run(monitor.process_pending_checkpoint(
        _ledger(ledger_path), now_utc=now, master_dates=MASTER, fetch_missing=False,
        dry_run=dry_run, acknowledged_missing_prices=frozenset(),
    ))


def test_command_dry_run_then_append(ledger_path, monkeypatch):
    async def _inputs(**_kwargs):
        return {"filings": (FILING,), "snapshots": (_snapshot(),), "series_by_symbol": _market(FIRST_EXECUTION)}

    monkeypatch.setattr(monitor, "CHECKPOINT_LEDGER_PATH", ledger_path)
    monkeypatch.setattr(monitor, "_load_prospective_inputs", _inputs)
    monkeypatch.setattr(monitor, "_source_files_committed", lambda: True)
    original = ledger_path.read_bytes()

    assert _run(ledger_path, now=_utc(FIRST_EXECUTION), dry_run=True) == 0
    assert ledger_path.read_bytes() == original
    assert _run(ledger_path, now=_utc(FIRST_EXECUTION), dry_run=False) == 0
    assert [cp["checkpoint_type"] for cp in _ledger(ledger_path)] == ["INITIALIZATION", "SIGNAL"]


def test_command_reads_no_data_unless_executable(ledger_path, monkeypatch):
    async def _inputs(**_kwargs):
        raise AssertionError("must not load data")

    monkeypatch.setattr(monitor, "CHECKPOINT_LEDGER_PATH", ledger_path)
    monkeypatch.setattr(monitor, "_load_prospective_inputs", _inputs)
    original = ledger_path.read_bytes()

    assert _run(ledger_path, now=_utc(FIRST_SIGNAL), dry_run=False) == 0
    assert ledger_path.read_bytes() == original


def test_command_refuses_to_write_from_uncommitted_source(ledger_path, monkeypatch):
    monkeypatch.setattr(monitor, "CHECKPOINT_LEDGER_PATH", ledger_path)
    monkeypatch.setattr(monitor, "_source_files_committed", lambda: False)
    original = ledger_path.read_bytes()

    assert _run(ledger_path, now=_utc(FIRST_EXECUTION), dry_run=False) == 1
    assert ledger_path.read_bytes() == original


def test_new_downloads_never_touch_the_frozen_caches(tmp_path, monkeypatch):
    frozen = tmp_path / "m52" / "sec-nport-cache"
    frozen.mkdir(parents=True)
    (frozen / "a.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(m52_cli, "SEC_CACHE_DIR", frozen)
    monkeypatch.setattr(m52_cli, "OPENFIGI_CACHE_DIR", tmp_path / "m52" / "openfigi-cache")
    monkeypatch.setattr(monitor, "PROSPECTIVE_CACHE_DIR", tmp_path / "prospective")

    with monitor._prospective_reference_cache():
        assert (m52_cli.SEC_CACHE_DIR / "a.json").exists()
        m52_cli._cached_request(m52_cli.SEC_CACHE_DIR, "new", fetch_missing=True, do_fetch=lambda: b"{}")

    assert m52_cli.SEC_CACHE_DIR == frozen
    assert [p.name for p in frozen.iterdir()] == ["a.json"]


def test_bars_after_the_execution_date_are_dropped(tmp_path, monkeypatch):
    class _Bar:
        def __init__(self, day):
            self.symbol, self.trading_date = "SPY", day
            self.open = self.high = self.low = self.close = Decimal(1)
            self.volume = 1

    async def _fetch(*_args, **_kwargs):
        return [_Bar(FIRST_SIGNAL), _Bar(FIRST_EXECUTION), _Bar(date(2026, 9, 2))], []

    monkeypatch.setattr(monitor, "PROSPECTIVE_CACHE_DIR", tmp_path)
    monkeypatch.setattr(m52_cli.m48_cli, "fetch_daily_bars", _fetch)

    series = asyncio.run(monitor._load_daily_bars(["SPY"], signal_date=FIRST_SIGNAL, execution_date=FIRST_EXECUTION, fetch_missing=False))
    assert series["SPY"].dates == (FIRST_SIGNAL, FIRST_EXECUTION)


def test_prospective_cache_is_gitignored():
    assert "artifacts/research-momentum-prospective/" in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
