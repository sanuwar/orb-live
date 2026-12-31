# M55 Protocol Amendment 1: processing of prospective checkpoints

**Recorded:** 2026-12-29. **Committed:** 2026-12-31, before the close of that day's regular session, which is the next monthly signal. The commit and pull request times on GitHub are the evidence of when it became public.
**Amends:** [MOMENTUM_PROSPECTIVE_MONITOR_M55.md](MOMENTUM_PROSPECTIVE_MONITOR_M55.md), which is left unchanged.
**Implemented by:** pull request #389 (Issue #388).

## State when this was recorded

- The checkpoint ledger holds only the initialization checkpoint (index 0).
- No price, filing or identifier data had been retrieved for any prospective signal, and nothing had been computed from any.
- The signal dates 2026-08-31, 2026-09-30, 2026-10-30 and 2026-11-30 had already passed. This amendment is therefore **not** prior to those market outcomes, and the operator may have had general knowledge of markets in that period.

The frozen candidate and its parameters are not changed.

## Amendments

1. **Data retrieval (departs from the protocol).** The protocol says only genuinely new bars are retrieved. Each checkpoint instead retrieves the full price window from 2020-01-02 to its execution date. Vendor bars are split- and dividend-adjusted as of retrieval, so joining new bars to older ones would mix two price bases.
2. **Full replay.** Each checkpoint replays all prospective months on that one retrieval. The replay must reproduce every recorded decision (signal date, filing, trend state, selected symbols) or nothing is written. Restated share quantities are recorded. Earlier checkpoints are never edited.
3. **Timeliness label.** `TIMELY` means processed with at most 5 regular sessions completed after the execution date. Anything later is `RECONSTRUCTED_LATE`. The session count is recorded.
4. **Unresolved holdings.** Unresolved or ambiguous holdings are excluded from the universe and counted, as in M52. They do not block a checkpoint.
5. **Separate download cache.** New downloads are written under `artifacts/research-momentum-prospective/`, so the fingerprinted M52 caches stay unchanged. Network access happens only when `--fetch-missing` is given.

## Reporting rules

- `RECONSTRUCTED_LATE` checkpoints are reported separately from `TIMELY` ones and are not presented as prospective evidence.
- Only `TIMELY` checkpoints count toward the protocol's minimum of 12 monthly signal cycles.

## Not yet implemented

The protocol requires a superseding checkpoint when a defect is found in a committed one. There is no code path for that. If a replay cannot reproduce a recorded decision, processing stops until such a path is written, tested and recorded.
