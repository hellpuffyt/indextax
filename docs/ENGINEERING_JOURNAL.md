# Engineering journal

## 1. The question

What does one index cost, in write-ahead log (WAL) and lost HOT updates, for a given write workload?

## 2. First experiment

Postgres 17, a table of 50,000 rows with a primary key and four indexes, 10,000 updates of a random row that
change `updated_at`. Two indexes contain `updated_at`, two do not. WAL of the whole run in bytes, seed 2,
before the tables were aged:

| Removed | WAL | Saved | HOT updates |
|---|---|---|---|
| nothing | 14,412,376 | | 0 |
| `o_updated` | 13,740,368 | 672,008 | 0 |
| `o_updated2` | 13,653,136 | 759,240 | 0 |
| both | 10,690,856 | 3,721,520 | 8,953 |

- The same run twice with the same seed differed by 128 bytes of 14.4 million. The method is repeatable.
- WAL written to those two indexes, by `pg_walinspect`: 669,994 and 756,838 bytes. So removing one index at a
  time told nothing more than counting its own writes. Both miss 2.3 million bytes.

That changed the design: removing single indexes is not enough, indexes that block HOT updates together have
to be found.

## 3. Decisions

| Choice | Reason |
|---|---|
| Find groups by measuring, not from the columns in the catalog | Two indexes without a common column block together too, if one statement changes both columns. BRIN indexes contain the column and do not block. |
| Own server only, no connection option | It drops indexes and turns `fsync` off. It should be impossible to point it at a real database. |
| `psql` and `pgbench` instead of a driver | They come with the server, and no Python package is needed. |
| Report WAL, not time | With `fsync` off, one client and a busy computer, times say little. |
| Show page images separately | They depend on the distance between checkpoints, which a short run does not have. |
| Age the table once, then vacuum | Freshly loaded pages are full, and an update needs free space on the page to be HOT. |

## 4. Found on the way

- The first separate check disagreed: indextax said 356 bytes, the check 265. The check had never created the
  index, so its table had aged differently. In a run of 1,500 transactions, page images were 566 bytes per
  transaction in one state and 479 in the other. With 10,000 transactions the two ways differed by 6%
  (223 and 210). The check now drops the index at the same moment as indextax. The limit is documented.
- A planted fault showed that a test was wrong. "The server keeps running" was not noticed, because the test had
  read the process ID of the short-lived server that `initdb` starts. It now waits for the real one.
- `PGHOST` and `PGSERVICE` in the environment would have sent `psql` to another server. All `PG*` variables are
  removed, and a test sets hostile ones.

## 5. Results

macOS 27 on Apple silicon, Python 3.12, 24 December 2026:

```text
PostgreSQL 18.6    12 passed in 44.49s
PostgreSQL 17.11   12 passed in 42.53s
```

Linux 6.8 on arm64, containers, Python 3.12:

```text
PostgreSQL 18, Debian 13          12 passed in 29.06s
PostgreSQL 16.15, Alpine 3.24     12 passed in 38.23s
```

`python tools/faults.py`, all 12 noticed. Faults 2 and 6 make indextax itself stop with an error, the others give
a wrong result that a test compares:

```text
 1 caught  an index is never removed
 2 caught  variants run on one copy after another, not on identical ones
 3 caught  no checkpoint before a run
 4 caught  shared blockers are not looked for
 5 caught  partitions are ignored
 6 caught  unique indexes are removed
 7 caught  seeds differ between variants
 8 caught  a do-nothing workload gets a report
 9 caught  connection settings leak in
10 caught  the server keeps running
11 caught  the data stays on disk
12 caught  SQL errors are ignored
```

Test coverage was not measured. The workflow in `.github/workflows` has not run yet.
