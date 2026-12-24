"""Replay a write workload once per index, with that index removed, and report the difference."""

import argparse
import json
import os
import signal
import sys
from collections.abc import Callable, Iterable
from typing import Any

from indextax import __version__
from indextax.postgres import Cluster, Failed, find_binaries

Row = dict[str, Any]

# Partitions count as part of their parent, for tables and for indexes.
TREE = """
with recursive tree(root, member) as (
  select oid, oid from pg_class where relkind in ('r', 'p', 'm', 'i', 'I')
  union all
  select root, c.oid from tree join pg_inherits on inhparent = member
  join pg_class c on c.oid = inhrelid and c.relispartition
)"""

INDEXES = """
select coalesce(json_agg(x order by "table", index), '[]') from (
  select i.indexrelid::regclass::text as index, i.indrelid::regclass::text as "table",
    case when i.indisprimary then 'primary key'
         when i.indisunique then 'unique'
         when i.indisexclusion then 'exclusion constraint'
         when i.indisreplident then 'replica identity' end as required
  from pg_index i join pg_class c on c.oid = i.indexrelid
  where not c.relispartition and c.relnamespace not in
    (select oid from pg_namespace where nspname like 'pg\\_%' or nspname = 'information_schema')
) x"""

TABLES = f"""{TREE}
select coalesce(json_object_agg(name, counts), '{{}}') from (
  select root::regclass::text as name, json_build_object(
    'writes', sum(n_tup_ins + n_tup_upd + n_tup_del),
    'updates', sum(n_tup_upd), 'hot', sum(n_tup_hot_upd)) as counts
  from tree join pg_stat_user_tables on relid = member group by root
) x"""

# A record can touch several blocks of one index (a page split), so count it once per index.
OWN_WRITES = f"""{TREE}, records as (
  select distinct start_lsn, relfilenode, record_length
  from pg_get_wal_block_info('START', 'END')
  where reldatabase = (select oid from pg_database where datname = current_database())
)
select coalesce(json_object_agg(name, counts), '{{}}') from (
  select root::regclass::text as name, json_build_object(
    'bytes', coalesce(sum((select sum(record_length) from records r where r.relfilenode = c.relfilenode)), 0),
    'scans', coalesce(sum(pg_stat_get_numscans(c.oid)), 0)) as counts
  from tree join pg_class c on c.oid = member and c.relkind in ('i', 'I') group by root
) x"""


class Lab:
    def __init__(self, cluster: Cluster, workload: list[str], transactions: int, runs: int) -> None:
        self.cluster, self.workload = cluster, workload
        self.transactions, self.runs = transactions, runs
        self.done: dict[frozenset[str], list[Row]] = {}

    def prepare(self, setup: str) -> list[Row]:
        self.cluster.sql("create database base")
        self.cluster.load(setup, "base")
        self.cluster.sql("create extension if not exists pg_walinspect", "base")
        # Freshly loaded pages are full, which hides HOT updates. Age the tables once, for all variants.
        self.cluster.replay(self.workload, "base", self.transactions, seed=0)
        self.cluster.sql("vacuum (freeze, analyze)", "base")
        found: list[Row] = json.loads(self.cluster.sql(INDEXES, "base"))
        return found

    def measure(self, dropped: Iterable[str] = ()) -> list[Row]:
        """Replay the workload on fresh copies without these indexes. Run N always has random seed N."""
        key = frozenset(dropped)
        if key not in self.done:
            what = "without " + ", ".join(sorted(key)) if key else "with every index"
            print(f"replaying {what}", file=sys.stderr)
            self.done[key] = [self.once(key, seed) for seed in range(1, self.runs + 1)]
        return self.done[key]

    def once(self, dropped: frozenset[str], seed: int) -> Row:
        sql = self.cluster.sql
        sql("create database variant template base")
        if dropped:
            sql(f"drop index {', '.join(sorted(dropped))}", "variant")
        start = sql("checkpoint; select pg_current_wal_insert_lsn()", "variant")
        self.cluster.replay(self.workload, "variant", self.transactions, seed)
        end = sql("select pg_current_wal_insert_lsn()")
        sql("select pg_logical_emit_message(true, 'indextax', '')")  # its commit flushes everything before it
        wal, images = sql(
            f"select '{end}'::pg_lsn - '{start}', sum(fpi_size) from pg_get_wal_stats('{start}', '{end}')",
            "variant",
        ).split("|")
        result = {
            "wal": float(wal) / self.transactions,
            "images": float(images) / self.transactions,
            "tables": json.loads(sql(TABLES, "variant")),
        }
        if not dropped:
            result["own"] = json.loads(sql(OWN_WRITES.replace("START", start).replace("END", end), "variant"))
        sql("drop database variant")
        return result


def mean(values: Iterable[float]) -> float:
    numbers = list(values)
    return sum(numbers) / len(numbers)


def hot_share(runs: list[Row], table: str) -> float | None:
    updates = sum(run["tables"][table]["updates"] for run in runs)
    return sum(run["tables"][table]["hot"] for run in runs) / updates if updates else None


def compare(lab: Lab, indexes: list[str], table: str | None) -> Row:
    """What the workload no longer writes when these indexes are gone."""
    before, after = lab.measure(), lab.measure(indexes)
    saved = [old["wal"] - new["wal"] for old, new in zip(before, after, strict=True)]
    return {
        "indexes": indexes,
        "table": table,
        "wal_bytes": mean(saved),
        "wal_bytes_min": min(saved),
        "wal_bytes_max": max(saved),
        "page_image_bytes": mean(r["images"] for r in before) - mean(r["images"] for r in after),
        "own_wal_bytes": mean(sum(r["own"][i]["bytes"] for i in indexes) for r in before) / lab.transactions,
        "hot_with": hot_share(before, table) if table else None,
        "hot_without": hot_share(after, table) if table else None,
        "read_by_workload": any(r["own"][i]["scans"] for r in before for i in indexes),
    }


def shared_blockers(lab: Lab, table: str, singles: list[Row], removable: list[str]) -> list[str]:
    """Indexes that block HOT updates together, so that removing any single one shows no gain."""
    now, best = hot_share(lab.measure(), table), hot_share(lab.measure(removable), table)
    if now is None or best is None:
        return []
    gain = {row["indexes"][0]: max(0.0, row["hot_without"] - now) for row in singles}
    # shortcut: a shared effect below 5 points of HOT updates is ignored, lower this if one is missed
    if len(singles) < 2 or best - now - sum(gain.values()) < 0.05:
        return []
    blockers = []
    for index in gain:
        # An index blocks HOT if it still does so as the only removable index left.
        blocked = best - (hot_share(lab.measure(set(removable) - {index}), table) or 0.0)
        if blocked - gain[index] >= 0.05:  # else its own row shows all of it
            blockers.append(index)
    return blockers if len(blockers) > 1 else []


def study(lab: Lab, setup: str) -> Row:
    found = lab.prepare(setup)
    baseline = lab.measure()
    if not any(table["writes"] for run in baseline for table in run["tables"].values()):
        raise Failed("The workload changed no rows, so there is no write cost to measure.")
    skipped, removable = [], []
    for index in found:
        written = any(run["tables"][index["table"]]["writes"] for run in baseline)
        reason = index["required"] or (None if written else "the workload does not write to its table")
        if reason:
            skipped.append({"index": index["index"], "table": index["table"], "reason": reason})
        else:
            removable.append(index)
    names = [index["index"] for index in removable]
    singles = [compare(lab, [index["index"]], index["table"]) for index in removable]
    groups = []
    for table in sorted({index["table"] for index in removable}):
        blockers = shared_blockers(lab, table, [row for row in singles if row["table"] == table], names)
        if blockers:
            groups.append(compare(lab, blockers, table))
    return {
        "transactions": lab.transactions,
        "runs": lab.runs,
        "baseline": {
            "wal_bytes": mean(run["wal"] for run in baseline),
            "page_image_bytes": mean(run["images"] for run in baseline),
        },
        "indexes": sorted(singles, key=lambda row: -row["wal_bytes"]),
        "shared_hot_blockers": groups,
        "all_removed": compare(lab, names, None) if len(names) > 1 else None,
        "not_measured": skipped,
    }


def render(report: Row, paint: Callable[[str, str], str]) -> str:
    base = report["baseline"]["wal_bytes"]
    lines = [
        f"PostgreSQL {report['postgres']}, {report['transactions']:,} transactions, "
        f"{report['runs']} runs each",
        f"With every index: {base:,.0f} bytes of WAL per transaction, "
        f"{report['baseline']['page_image_bytes']:,.0f} of them page images",
        "",
    ]
    table = [("without", "WAL saved", "", "+/-", "page images", "HOT updates", "read")]
    colors = ["2"]
    rows = [(row["indexes"], row, "") for row in report["indexes"]]
    rows += [(row["indexes"], row, "33;1") for row in report["shared_hot_blockers"]]
    if report["all_removed"]:
        rows.append(([f"all {len(report['indexes'])} of them"], report["all_removed"], ""))
    for labels, row, color in rows:
        *above, last = [labels[0], *(f"+ {label}" for label in labels[1:])]
        hot = "-" if row["hot_with"] is None else f"{row['hot_with']:.0%} -> {row['hot_without']:.0%}"
        table += [(label, *[""] * 6) for label in above]
        table.append((
            last,
            f"{row['wal_bytes']:,.0f} B",
            f"{row['wal_bytes'] / base:.0%}",
            f"{(row['wal_bytes_max'] - row['wal_bytes_min']) / 2:,.0f}",
            f"{row['page_image_bytes']:,.0f} B",
            hot,
            "yes" if row["read_by_workload"] else "no",
        ))  # fmt: skip
        colors += [color] * len(labels)
    widths = [max(map(len, column)) for column in zip(*table, strict=True)]
    for (name, *cells), color in zip(table, colors, strict=True):
        numbers = [cell.rjust(width) for cell, width in zip(cells, widths[1:], strict=True)]
        lines.append(paint("  ".join([name.ljust(widths[0]), *numbers]).rstrip(), color))
    for group in report["shared_hot_blockers"]:
        apart = sum(row["wal_bytes"] for row in report["indexes"] if row["indexes"][0] in group["indexes"])
        lines += [
            "",
            paint(
                f"Each of these {len(group['indexes'])} indexes on {group['table']} blocks HOT updates, "
                "so removing only one hides the cost:",
                "33;1",
            ),
            f"one at a time they save {apart:,.0f} B in total, together {group['wal_bytes']:,.0f} B.",
        ]
    if report["not_measured"]:
        lines += ["", "Not measured:"]
        lines += [f"  {row['index']}: {row['reason']}" for row in report["not_measured"]]
    return "\n".join(lines)


def positive(text: str) -> int:
    number = int(text)
    if number < 1:
        raise ValueError
    return number


def parse(arguments: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="indextax",
        description="Measures what each Postgres index costs your writes, by removing it and replaying them. "
        "Works in a temporary server of its own and never connects to a database of yours.",
    )
    parser.add_argument("setup", help="SQL file that creates the tables, the indexes and realistic data")
    parser.add_argument(
        "workload", nargs="+", help="pgbench script; add @N to a file name to give it weight N"
    )
    parser.add_argument("--transactions", type=positive, default=10_000, metavar="N", help="per run (10000)")
    parser.add_argument("--runs", type=positive, default=3, metavar="N", help="random seeds per variant (3)")
    parser.add_argument("--json", action="store_true", help="print one JSON object")
    parser.add_argument("--pg-bin", metavar="DIR", help="directory with initdb, pg_ctl, psql and pgbench")
    parser.add_argument("--version", action="version", version=__version__)
    return parser.parse_args(arguments)


def main(arguments: list[str] | None = None) -> None:
    options = parse(arguments)
    for name in (signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(name) != signal.SIG_IGN:  # nohup
            signal.signal(name, lambda number, _: sys.exit(128 + number))  # so that the server is stopped
    try:
        with Cluster(find_binaries(options.pg_bin)) as cluster:
            report = study(Lab(cluster, options.workload, options.transactions, options.runs), options.setup)
            report["postgres"] = cluster.sql("show server_version").split()[0]
    except Failed as problem:
        print(f"indextax: {problem}", file=sys.stderr)
        sys.exit(2)
    except KeyboardInterrupt:
        sys.exit(130)
    color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    print(
        json.dumps(report, indent=2)
        if options.json
        else render(report, lambda text, code: f"\x1b[{code}m{text}\x1b[0m" if color and code else text)
    )
