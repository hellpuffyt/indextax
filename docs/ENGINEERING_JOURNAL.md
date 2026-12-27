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
  (223 and 210). The check now drops the index at the same moment as indextax. The effect is in [limits.md](limits.md).
- A planted fault showed that a test was wrong. "The server keeps running" was not noticed, because the test had
  read the process ID of the short-lived server that `initdb` starts. It now waits for the real one.
- The first group finder put every blocking index into the group, also one whose cost its own row already showed.
  A table with one such index and a hidden pair reported all three. Now an index has to block more than its
  own removal explains.
- The check for left-over sockets first looked at all of `/tmp`. Two test runs at the same time then failed each
  other. The directory name now has the process ID.
- `PGHOST` and `PGSERVICE` in the environment would have sent `psql` to another server. All `PG*` variables are
  removed, and a test sets hostile ones.

## 5. Independent review

A reviewer compared commit 035d0fb with a harness of their own and agreed on every saving within 4 bytes. They
also found these faults. They are fixed and covered by tests:

- The report said nothing where somebody would drop an index. It now names foreign keys, says when an index that
  stays keeps HOT updates blocked (from the counter of updates that moved to a new page), warns when page images
  are more than half of the WAL, and ends with what it is not.
- `DROP INDEX` leaves changed catalog pages, about 11 KB of page images that the workload paid for. With 20
  transactions, an index that blocks every HOT update seemed to save WAL. Each copy is now vacuumed first.
- "+/-" was only the spread between seeds. It has that name now, and none is shown for one run.
- GIN indexes keep new entries in a list that autovacuum merges later, so half of their cost was missing. indextax
  now merges the lists at the end of a run, inside the measurement.
- Ctrl-\ left the server running, and a signal in the first half second could leave a directory. Signals now wait
  until the start is done.
- `\connect service=prod` in a setup file worked. Service and password files are now hidden.

While the tests were written, limits for HOT updates were lowered after a result: from 0.9 to 0.8 in the example
(measured 0.89) and from 0.8 to 0.7 for expression and partitioned indexes (measured 0.79). The first updates of
a short run find some pages full. A tool that finds no group or no blocker gives 0 there.

## 6. Results after the review

26 tests on each of these. macOS 27 on Apple silicon, Python 3.12, 25 December 2026, in five parts:

```text
PostgreSQL 18.6    26 passed
PostgreSQL 17.11   26 passed
```

A fresh clone on macOS, installed as the README says, PostgreSQL 18.6, 27 December 2026, in three parts:

```text
Python 3.15.3      26 passed
Python 3.10.21     26 passed
```

Linux 6.8 on arm64, containers, ordinary user, 27 December 2026, in three parts:

```text
PostgreSQL 18, Debian 13, Python 3.12       26 passed
PostgreSQL 17, Alpine, Python 3.13          26 passed
PostgreSQL 16, Alpine, Python 3.13          26 passed
```

In the first try on Debian, the four tests that stop indextax failed: the server seemed to be alive. It was a
zombie. Python was process 1 in that container, and nothing there collects the status of processes whose parent is
gone. With `docker run --init` the server is gone at once.

`python tools/faults.py`, PostgreSQL 18.6, all 25 noticed. Faults 2, 6, 8 and 9 make indextax itself stop with an
error. The others give a wrong result or leave something behind, and a test notices that:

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
14 caught  removing an index is charged to it
15 caught  GIN pending lists stay
16 caught  small groups are missed
17 caught  page images are wrong
18 caught  every index is read
19 caught  kept blockers are not named
20 caught  foreign keys are not named
21 caught  names reach the terminal raw
22 caught  saved services work
23 caught  Ctrl-\ is not handled
24 caught  signals interrupt the start
25 caught  SQL errors are ignored
```

Fault 14 removes the extra vacuum. In a run of 20 transactions, an index that blocks every HOT update then seems to
save 698 bytes per transaction. Fault 15 removes the merge, and a GIN index then shows 215 bytes instead of 710.

The first run on GitHub, on x86-64 Linux, passed all tests but missed fault 24: the test sends its signals after fixed
delays, and none of them fell into the start on that machine. A 27th test now sends the signal during the start. The
program did not change.

Test coverage was not measured.
