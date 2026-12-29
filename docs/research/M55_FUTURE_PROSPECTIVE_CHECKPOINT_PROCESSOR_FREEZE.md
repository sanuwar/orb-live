# M55 Future Prospective Checkpoint Processor Freeze

**Issue:** [#388](https://github.com/sanuwar/orb-live/issues/388)\
**Branch:** `m55/future-prospective-checkpoint-processor`\
**Status:** Implementation contract frozen before any prospective result is read.

## Reason for this workstream

The existing M55 launcher already determines `SIGNAL_DUE` for a new monthly
signal, but its non-initialization path exits with the explicit statement that
future-checkpoint processing is documented and not implemented.  Manually
appending a checkpoint would therefore fabricate a result rather than process
the frozen protocol.  This workstream implements that missing path using only
synthetic fixtures; it does not run M55.

## Frozen candidate and boundaries

The processor accepts only the M52 candidate: `top_n=15`,
`vol_target_annualized=None`, $30,000 starting paper capital, base 5 bps and
stress 10 bps ledgers.  It rejects every M53 overlay or parameter change.

It is a once-and-exit, cache-only processor.  It has no broker, account,
order, credential, OpenFIGI, SEC, or polling path.  `--fetch-missing` remains
explicit opt-in and is not exercised by these tests.  The committed M55 ledger
is never changed by this implementation workstream.

## Frozen state machine

For the one next pending monthly signal only, the processor reports exactly one
of these non-writing states unless it can append a checkpoint:

| State | Meaning | Write |
| --- | --- | --- |
| `WAITING_FOR_SIGNAL_COMPLETION` | The scheduled monthly signal session is not complete. | None |
| `WAITING_FOR_EXECUTION_DATA` | The signal is complete, but the corresponding next regular-session execution data are incomplete. | None |
| `EXECUTABLE` | The signal and its next-session execution data are complete and all integrity checks pass. | One append-only checkpoint |
| `NOT_DUE` | The next eligible signal is not yet due, or the completed signal was already recorded. | None |

The repository exchange calendar is authoritative.  In particular,
2026-09-07 is a holiday, never a signal, execution, or valuation session; the
next regular session is 2026-09-08.  On the Tuesday 2026-09-08 startup before
the open, the latest completed prior session is 2026-09-04.

## Required integrity and checkpoint content

Before state evaluation, validate the complete existing hash chain and reject
corruption.  Preserve index 0 byte-for-byte: never rewrite it.  Refuse duplicate
signals or transactions, future filings, ambiguous identifiers, missing source
inputs, configuration drift, incomplete execution data, or broker access.

An executable synthetic checkpoint records the exact signal and execution
dates, filing provenance, selected ranks, intended/filled/blocked transactions,
base and stress paper ledgers, integrity results, and the Issue #362 source
hashes.  Both ledgers use whole shares and nonnegative cash.  Rerunning the
same completed inputs is idempotent and writes nothing.
