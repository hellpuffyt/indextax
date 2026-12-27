# indextax

Every Postgres index slows down writes, and its real cost can hide behind another index.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/orders-dark.png">
  <img src="docs/images/orders-light.png" width="805" alt="indextax orders.sql touch.sql prints a table. Removing orders_customer_updated saves 216 bytes of WAL per transaction, orders_customer 124, orders_status 111 and orders_updated 67, all with 0% HOT updates. Removing orders_customer_updated and orders_updated together saves 679 bytes, 44%, and HOT updates go from 0% to 100%. One at a time those two save only 283 bytes in total. The report warns that page images are 64% of the WAL, and that it is not advice to drop an index.">
</picture>

Replays your write workload on a scratch database once per index, with that index removed, and reports
the WAL and HOT updates each one really costs. pganalyze estimates this from a formula; this measures it.

It also finds indexes that hide each other's cost. Postgres can skip all index writes of an update
([a HOT update](https://www.postgresql.org/docs/current/storage-hot.html)) only if no index needs the
changed columns. In the picture, two indexes contain `updated_at`. Remove either one and the other still
blocks HOT updates, so both look cheap. Remove both, and the other two indexes stop costing anything too.

## Install

You need macOS or Linux, Python 3.10 or later, and the programs of a Postgres 16, 17 or 18 server
(`brew install postgresql@18` or `apt install postgresql`), with the `pg_walinspect` extension. Some Linux
systems have it in a separate `contrib` package. There are no other dependencies.
The package is not on PyPI.

```sh
git clone https://github.com/hellpuffyt/indextax.git
cd indextax
python3 -m venv .venv
. .venv/bin/activate
pip install .
```

## 60-second example

```sh
indextax examples/orders.sql examples/touch.sql
```

The first file creates the tables, the indexes and data. The second is a
[pgbench script](https://www.postgresql.org/docs/current/pgbench.html), here one update of a random row:

```sql
\set id random(1, 50000)
update orders set note = md5(note), updated_at = clock_timestamp() where id = :id;
```

For your own database, a dump of a test copy is a good first file. Then write down your most frequent writes:

```sh
pg_dump --no-owner --no-privileges my_test_db > setup.sql
indextax setup.sql writes.sql
```

Edit the first file to try a change before you make it. A BRIN index does not block HOT updates, so with one
of the two indexes changed to BRIN, the whole cost sits on the other:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/brin-dark.png">
  <img src="docs/images/brin-light.png" width="796" alt="After sed changes orders_updated to a BRIN index, indextax brin.sql touch.sql shows that removing orders_customer_updated alone saves 612 bytes per transaction, 39%, and HOT updates go from 0% to 100%.">
</picture>

| Column | Meaning |
|---|---|
| WAL saved | Bytes of write-ahead log per transaction that are no longer written without this index, and the share of the total. This is what goes to disk, replicas and backups. |
| seed spread | Difference between the highest and the lowest run. Each run has other random rows. It is not an error margin: another history of the table or another number of transactions can change the result more. |
| page images | The part of the saving that is copies of whole pages. It depends on how often you have a checkpoint, see [Limits](#what-it-does-not-do). |
| HOT updates | Share of updates of this table that touched no index, before and after. |
| read here | Whether the workload you gave it used the index. It says nothing about your other queries. |

| Option | Meaning |
|---|---|
| `--transactions N` | Transactions per run. The default is 10,000. |
| `--runs N` | Runs per variant, each with its own random seed. The default is 3. |
| `--json` | One JSON object, which also has the WAL written to each index itself. |
| `--pg-bin DIR` | The Postgres to use. Otherwise it takes the one on `PATH`, then the newest it finds. |

You can give several workload files, with weights: `indextax setup.sql update.sql@9 insert.sql@1`.
The exit code is 0 after a report and 2 if something is wrong with the input.

## How it works

1. It starts a Postgres server of its own in a temporary directory, without a network port, and deletes it at
   the end. It has no option to connect to another server, and it ignores `PGHOST`, saved services and saved
   passwords. Your files run as you, though: `\connect` with a full address or `\!` in one of them can reach
   other servers. Use only files that you trust.
2. It loads your first file, runs the workload once so that the pages are no longer freshly packed, and
   vacuums. This database is the template.
3. For each index and each run it copies the template, drops the index, vacuums, makes a checkpoint, replays the
   workload with one client, merges the pending lists of GIN indexes, and reads the WAL position and the update
   counters. Run 1 has the same random
   numbers for every index.
4. If removing all indexes brings back more HOT updates than the single removals explain, it tests each index
   as the only one left. Those that block more HOT updates than their own removal showed are then removed
   together.

Primary keys, unique indexes, exclusion constraints and replica identities are listed but not removed, because
they enforce something. If one of them keeps blocking HOT updates, the report says so. A partitioned index
counts as one.

## What it does not do

- **It does not tell you to drop an index.** A slow query can cost more than the WAL. Look at
  `pg_stat_user_indexes` on every server first, replicas too. The report names indexes that support a foreign key,
  because a delete in the other table needs them.
- **It does not predict production.** The result holds for the data and writes that you give it.
- **It does not measure time.** The server runs without `fsync` and with one client, so times would mislead.
- **Page images depend on checkpoints.** After a checkpoint, the first change to a page logs the whole page.
  Each run starts with one checkpoint, so a short run has too many images per transaction. Choose
  `--transactions` close to the number that you have between two checkpoints.
- **There is no time limit.** If the workload finds its rows with an index, then without it each transaction
  reads the whole table, and the replay can take very long.
- Autovacuum is off during a run, and there are no concurrent or long transactions. In production these can
  prevent HOT updates too.

[docs/limits.md](docs/limits.md) has the rest.

## Comparison

Checked on 24 December 2026.

| | What it gives you | Your workload | Per index | Counts lost HOT updates |
|---|---|---|---|---|
| **indextax** | measured WAL | yes | yes, and groups | yes |
| [pganalyze Index Write Overhead](https://pganalyze.com/docs/indexing-engine/index-write-overhead) | estimate: index entry size / row size * partial index selectivity | not needed | yes | not in the formula |
| [pg_walinspect](https://www.postgresql.org/docs/current/pgwalinspect.html) | measured WAL written to an index, on your real server | yes | yes | no |
| [postgresql_benchmarking_overindexing](https://github.com/psvampa/postgresql_benchmarking_overindexing) | benchmark of unused indexes | its own schema | no | no |
| [HypoPG](https://github.com/HypoPG/hypopg) | whether a query would use an index | reads only | yes | no |

You can also do this by hand with `pgbench` and `pg_current_wal_lsn()`. indextax adds the equal starting state,
the paired runs and the search for indexes that block HOT updates together. PostgreSQL developers are
discussing [selective index updates](https://wiki.postgresql.org/wiki/Heap_HOT_Selective_Index_Updates), which
would make this cost smaller. They are not in a release.

## Tests

The tests run the real program with a real Postgres. They compare a result with a separate measurement in plain
SQL, use index types with a known answer, and stop the program in the middle to see that no server stays behind.
`tools/faults.py` puts 25 faults into the program, one at a time, and checks that the tests fail.

```sh
pip install -e '.[dev]'
pytest
python tools/faults.py
```

Results are in the [engineering journal](docs/ENGINEERING_JOURNAL.md).

## Licence

[MIT](LICENSE)
