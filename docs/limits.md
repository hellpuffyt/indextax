# Limits

## Choosing the workload

- **Amount of data.** Page images and index depth depend on the size of the tables. Use realistic row widths.
- **Access pattern.** `random(1, 50000)` spreads the writes evenly. If your writes hit a few hot rows, use
  `random_zipfian` or `random_exponential` in the pgbench script.
- **Transactions.** The example has 10,000 transactions on 50,000 rows. With 2,000 instead, on Postgres 17, page
  images were 4,775 of 5,327 bytes per transaction. With 10,000 on Postgres 18 they were 992 of 1,557.
- **History of the table.** The same index can show another cost if the table was filled and updated in another way
  before. A separate review measured one blocking index as 332, 375, 407 and 395 bytes per transaction,
  depending only on that. indextax runs your workload once before it measures. Compare the order of your indexes,
  not single bytes.
- **Wide or full rows.** An update needs free space on the same page to be HOT. `fillfactor` in your first file
  is respected.

## Differences from your server

| Setting | Here |
|---|---|
| `autovacuum`, `fsync` | off |
| GIN pending lists | merged once, at the end of each run. A server that merges them more often writes more WAL. |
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
  report says so if it concerns at least 5% of the updates, and lists all such indexes of the table, not the one
  to blame.
- Removing an index can change the plan of an `update ... limit` or `for update skip locked` statement, so that
  other rows are written.
- An index on a table that the workload does not write to is listed as not measured.

## Practical

- The disk needs space for about three copies of your data (template, copy and its WAL), plus the WAL of one run, in `TMPDIR`.
- Extensions that your schema uses have to be installed for that Postgres.
- `initdb` refuses to run as root.
- Ctrl-C, Ctrl-\, SIGTERM and SIGHUP stop the server and delete its files. After `kill -9` both stay behind.
- While the server starts, such a signal waits until the start is done.
- `alter database ... set` in the setup file is not copied to the variants. Use `alter role postgres set`.
- `pg_dump -C` writes a `\connect` line, which loads your data into the wrong database. Dump without `-C`.
- There is no time limit and no estimate. If the workload needs the removed index to find its rows, every transaction
  reads the whole table.
- Windows is not supported.
