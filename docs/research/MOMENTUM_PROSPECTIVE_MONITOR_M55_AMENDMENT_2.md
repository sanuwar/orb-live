# M55 Protocol Amendment 2: private ledger, public record

**Recorded:** 2027-01-01. The commit, pull request and merge times on GitHub are the evidence of when it became public.
**Amends:** [MOMENTUM_PROSPECTIVE_MONITOR_M55.md](MOMENTUM_PROSPECTIVE_MONITOR_M55.md) and [Amendment 1](MOMENTUM_PROSPECTIVE_MONITOR_M55_AMENDMENT_1.md), both left unchanged.
**Implemented by:** the pull request that adds this file.

## State when this was recorded

- The December signal date, 2026-12-31, had passed. Its execution date, 2027-01-04, had not, and no December checkpoint had been computed.
- The checkpoints for August to November 2026 had been computed on 2026-12-31. All four are `RECONSTRUCTED_LATE`.
- A branch holding those four entries in full was public for part of 2027-01-01 and was then withdrawn. It was never merged.

## Why

A checkpoint records per-stock vendor prices, trades and positions. The protocol described the ledger as a derived audit record rather than raw vendor data, and committed it to git. That was wrong: the [redistribution matrix](../publication/p2/DATA_LICENSE_REDISTRIBUTION_MATRIX.md) records that Alpaca data cannot be redistributed.

## Amendments

1. **Where the ledger is kept.** The full hash-chained ledger is kept outside this repository, in a private archive. The ledger file in this repository holds the initialization checkpoint only. The format and the hash chain are unchanged.
2. **How checkpoints are written.** `--ledger-path` names the full ledger. The monitor refuses to write a signal checkpoint to a file inside the repository.
3. **What is published.** `MOMENTUM_PROSPECTIVE_MONITOR_M55_PUBLIC_RECORD.json` holds one record per signal checkpoint, copied field by field from the list in `src/momentum_public_record.py`: dates and processing times, the timeliness label, both chain hashes, filing identifiers and hashes, the input-data hash, the code commit and file hashes, integrity flags, and, for each cost level, portfolio equity, maximum drawdown, cumulative costs and transaction count.
4. **What is not published.** Prices; per-stock trades, quantities, positions and results; selected symbols and ranks; the trend-filter state; universe counts and symbol lists.
5. **Timing.** A `TIMELY` checkpoint is presented as prospective evidence only if its public record was also public before a sixth regular session had completed after its execution date.

## Portfolio totals

Publishing portfolio totals computed from Alpaca data is the repository owner's decision. Alpaca has not confirmed that it is permitted.

## What a reader can check

The links between records, and the code at the named commit. The checkpoint hashes themselves can be recomputed only from the full ledger. A new download cannot rebuild that ledger byte for byte, because adjusted prices change with the retrieval date and each entry records its processing time.

## Unchanged

The frozen candidate and its parameters, data retrieval, the timeliness label, and the minimum of 12 monthly signal cycles. A superseding checkpoint for a defective one is still not implemented.
