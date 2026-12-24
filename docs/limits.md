# Limits

## Choosing the workload

- **Amount of data.** Page images and index depth depend on the size of the tables. Use realistic row widths.
- **Access pattern.** `random(1, 50000)` spreads the writes evenly. If your writes hit a few hot rows, use
  `random_zipfian` or `random_exponential` in the pgbench script.
- **Transactions.** The example has 10,000 transactions on 50,000 rows. With 2,000 instead, on Postgres 17, page
  images were 4,778 of 5,330 bytes per transaction. With 10,000 on Postgres 18 they were 992 of 1,557.
- **Wide or full rows.** An update needs free space on the same page to be HOT. `fillfactor` in your first file
  is respected.

## Differences from your server

| Setting | Here |
|---|---|
| `autovacuum`, `fsync` | off |
| checkpoints | one, just before each run |
| `full_page_writes` | on, without `wal_compression` |
| `wal_level` | `replica`. With `logical`, Postgres logs more per update. |
| locale | `C`, UTF-8 |
| data checksums | the default of `initdb`: on since Postgres 18, off before |
| everything else | the default of that Postgres version |

## What can be missed

- A group of indexes that block HOT updates together is reported per table, and only if the shared effect is
  at least 5% of the updates of that table.
- If a unique index or primary key contains the changed column, HOT updates stay blocked whatever you remove. The
  report then shows no gain, and does not name that index as the reason.
- Removing an index can change the plan of an `update ... limit` or `for update skip locked` statement, so that
  other rows are written.
- An index on a table that the workload does not write to is listed as not measured.

## Practical

- The disk needs space for about three copies of your data (template, copy and its WAL), plus the WAL of one run, in `TMPDIR`.
- Extensions that your schema uses have to be installed for that Postgres.
- `initdb` refuses to run as root.
- After `kill -9`, the temporary server and its directory stay behind. Every other way to stop it cleans up.
- Windows is not supported.
