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
- The first group finder put every blocking index into the group, also one whose cost its own row already showed.
  A table with one such index and a hidden pair reported all three. Now an index has to block more than its
  own removal explains.
- The check for left-over sockets first looked at all of `/tmp`. Two test runs at the same time then failed each
  other. The directory name now has the process ID.
- `PGHOST` and `PGSERVICE` in the environment would have sent `psql` to another server. All `PG*` variables are
  removed, and a test sets hostile ones.

## 5. Results

macOS 27 on Apple silicon, Python 3.12, 24 December 2026. The computer was busy with other work, so the times
say little:

```text
PostgreSQL 18.6    13 passed in 99.29s
PostgreSQL 17.11   13 passed in 81.12s
```

Linux 6.8 on arm64, containers, ordinary user, Python 3.12:

```text
PostgreSQL 18.7, Debian 13        13 passed in 87.48s
PostgreSQL 16.15, Alpine 3.24     13 passed in 65.85s
```

`python tools/faults.py`, all 14 noticed. Faults 2 and 6 make indextax itself stop with an error. The others
give a wrong result or leave something behind, and a test notices that:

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
12 caught  the socket directory stays
13 caught  visible blockers join the group
14 caught  SQL errors are ignored
```

Test coverage was not measured. The workflow in `.github/workflows` has not run yet.
