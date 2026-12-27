"""Every test runs the real program, which starts a real Postgres."""

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from indextax.postgres import Cluster, find_binaries

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
TABLE = """
create table t (id int primary key, a int not null, b int not null, note text not null);
insert into t select n, n, n, repeat('x', 80) from generate_series(1, 5000) n;
"""


def command(*arguments):
    return [sys.executable, "-m", "indextax", *map(str, arguments)]


def assert_nothing_left(process, temporary):
    assert list(temporary.iterdir()) == []
    assert list(Path("/tmp").glob(f"indextax-{process.pid}-*")) == []


def run(directory, setup, workload, *options, transactions=1500, **environment):
    """Run indextax and check that it left nothing behind."""
    (directory / "setup.sql").write_text(setup)
    (directory / "work.sql").write_text(workload)
    temporary = directory / "tmp"
    temporary.mkdir(exist_ok=True)
    process = subprocess.Popen(
        command(
            "--transactions",
            transactions,
            "--runs",
            2,
            directory / "setup.sql",
            directory / "work.sql",
            *options,
        ),
        env=os.environ | {"TMPDIR": str(temporary)} | environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    out, err = process.communicate()
    assert "Traceback" not in err, err
    assert_nothing_left(process, temporary)
    return subprocess.CompletedProcess(process.args, process.returncode, out, err)


def measure(*arguments, **environment):
    done = run(*arguments, "--json", **environment)
    assert done.returncode == 0, done.stderr
    report = json.loads(done.stdout)
    return report, {row["indexes"][0]: row for row in report["indexes"]}


def test_two_indexes_on_the_updated_column_are_reported_together(tmp_path):
    setup, work = ((EXAMPLES / name).read_text() for name in ("orders.sql", "touch.sql"))
    report, single = measure(tmp_path, setup, work)
    [pair] = report["shared_hot_blockers"]
    assert pair["indexes"] == ["orders_customer_updated", "orders_updated"]
    assert single["orders_updated"]["hot_without"] == single["orders_customer_updated"]["hot_without"] == 0
    assert pair["hot_with"] == 0 and pair["hot_without"] > 0.8
    apart = single["orders_updated"]["wal_bytes"] + single["orders_customer_updated"]["wal_bytes"]
    assert pair["wal_bytes"] > 1.5 * apart
    assert report["not_measured"] == [{"index": "orders_pkey", "table": "orders", "reason": "primary key"}]


def test_indexes_that_share_no_column_can_block_together(tmp_path):
    setup = TABLE + "create index on t (a); create index on t (b); create index on t (note);"
    work = "\\set id random(1, 5000)\nupdate t set a = a + 1, b = b + 1 where id = :id;"
    report, _ = measure(tmp_path, setup, work)
    assert [group["indexes"] for group in report["shared_hot_blockers"]] == [["t_a_idx", "t_b_idx"]]


def test_a_blocker_whose_cost_is_visible_is_not_in_the_group(tmp_path):
    setup = TABLE + "create index alone on t (a); create index one on t (b); create index two on t (b, id);"
    second = tmp_path / "second.sql"
    second.write_text("\\set id random(1, 5000)\nupdate t set b = b + 1 where id = :id;")
    third = tmp_path / "third.sql"
    third.write_text(work := "\\set id random(1, 5000)\nupdate t set a = a + 1 where id = :id;")
    report, single = measure(tmp_path, setup, work, second, f"{third}@2")
    assert single["alone"]["hot_without"] == pytest.approx(0.75, abs=0.05)  # weights 1 + 2 of 4
    assert [group["indexes"] for group in report["shared_hot_blockers"]] == [["one", "two"]]


def test_a_single_blocker_costs_more_than_its_own_writes(tmp_path):
    """Compare with a measurement made without indextax's own queries: pg_stat_wal and plain SQL."""
    setup = TABLE + "create index on t (b);"
    index = "create index blocker on t (a);"
    work = "\\set id random(1, 5000)\nupdate t set a = a + 1 where id = :id;"
    report, single = measure(tmp_path, setup + index, work)
    blocker = single["blocker"]
    assert blocker["hot_with"] == 0 and blocker["hot_without"] > 0.9
    assert blocker["wal_bytes"] > 1.5 * blocker["own_wal_bytes"]
    assert single["t_b_idx"]["hot_without"] == 0
    assert single["t_b_idx"]["wal_bytes"] == pytest.approx(single["t_b_idx"]["own_wal_bytes"], rel=0.25)
    assert report["shared_hot_blockers"] == []

    wal, images = {}, {}
    with Cluster(find_binaries(None)) as cluster:
        for name, change in {"plain": "drop index blocker", "indexed": ""}.items():
            cluster.sql(f"create database {name}")
            cluster.sql(setup + index, name)
            cluster.replay([str(tmp_path / "work.sql")], name, 1500, seed=0)
            cluster.sql("vacuum (freeze, analyze)", name)
            cluster.sql(f"{change}; create extension pg_walinspect", name)
            cluster.sql("vacuum (freeze)", name)
            cluster.sql("checkpoint", name)
            start = cluster.sql("select pg_current_wal_insert_lsn()", name)
            cluster.sql("select pg_stat_reset_shared('wal')", name)
            cluster.replay([str(tmp_path / "work.sql")], name, 1500, seed=1)
            wal[name] = int(cluster.sql("select wal_bytes from pg_stat_wal", name)) / 1500
            total = f"select sum(fpi_length) from pg_get_wal_records_info('{start}', pg_current_wal_lsn())"
            images[name] = int(cluster.sql(total, name)) / 1500
    assert blocker["wal_bytes"] == pytest.approx(wal["indexed"] - wal["plain"], rel=0.05)
    assert report["baseline"]["wal_bytes"] == pytest.approx(wal["indexed"], rel=0.05)
    assert blocker["page_image_bytes"] == pytest.approx(images["indexed"] - images["plain"], rel=0.1)


def test_a_short_run_does_not_charge_an_index_for_its_own_removal(tmp_path):
    setup = """
    create table t (id int primary key, a int, b int);
    insert into t select n, n, n from generate_series(1, 200) n;
    create index blocker on t (a); create index free on t using brin (b);
    """
    work = "\\set id random(1, 200)\nupdate t set a = a + 1 where id = :id;"
    _, single = measure(tmp_path, setup, work, transactions=20)
    assert single["blocker"]["wal_bytes"] > 0
    assert single["free"]["wal_bytes"] == pytest.approx(0, abs=20)  # was about -550 with the catalog pages


def test_gin_index_pays_for_merging_its_pending_list(tmp_path):
    setup = "create table t (id int, words int[]); create index words on t using gin (words);"
    work = "\\set n random(1, 100000)\ninsert into t values (:n, array[:n, :n + 1, :n + 2, :n + 3]);"
    _, single = measure(tmp_path, setup, work)
    wal = {}
    with Cluster(find_binaries(None)) as cluster:
        for name, change in {"plain": "drop index words", "indexed": ""}.items():
            cluster.sql(f"create database {name}")
            cluster.sql(setup, name)
            cluster.replay([str(tmp_path / "work.sql")], name, 1500, seed=0)
            cluster.sql("vacuum (freeze, analyze)", name)
            cluster.sql(change, name)
            cluster.sql("vacuum (freeze)", name)
            cluster.sql("checkpoint", name)
            cluster.sql("select pg_stat_reset_shared('wal')", name)
            cluster.replay([str(tmp_path / "work.sql")], name, 1500, seed=1)
            cluster.sql("vacuum t", name)
            wal[name] = int(cluster.sql("select wal_bytes from pg_stat_wal", name)) / 1500
    assert single["words"]["wal_bytes"] == pytest.approx(wal["indexed"] - wal["plain"], rel=0.15)


def test_kinds_of_indexes_with_a_known_answer(tmp_path):
    setup = """
    create table brin (id int primary key, v int);
    insert into brin select n, n from generate_series(1, 3000) n;
    create index brin_v on brin using brin (v);
    create table expr (id int primary key, v text);
    insert into expr select n, n from generate_series(1, 3000) n;
    create index expr_v on expr (upper(v));
    create table "Odd one" (id int primary key, v int, w int unique);
    insert into "Odd one" select n, n, n from generate_series(1, 3000) n;
    create index "Odd; name" on "Odd one" (v);
    create table parts (id int, v int, primary key (id)) partition by range (id);
    create table parts_1 partition of parts for values from (0) to (1500);
    create table parts_2 partition of parts for values from (1500) to (9999);
    insert into parts select n, n from generate_series(1, 3000) n;
    create index parts_v on parts (v);
    create table quiet (v int); create index quiet_v on quiet (v);
    """
    work = "\\set id random(1, 3000)\nbegin;" + "".join(
        f"update {table} set v = {value} where {where};\n"
        for table, value, where in [
            ("brin", "v + 1", "id = :id"),
            ("expr", "md5(v)", "id = :id"),
            ('"Odd one"', "v + 1", "v = :id"),
            ("parts", "v + 1", "id = :id"),
        ]
    )
    report, single = measure(tmp_path, setup, work + "commit;")
    assert set(single) == {"brin_v", "expr_v", '"Odd; name"', "parts_v"}
    # BRIN does not block HOT updates. The share is the same without it.
    assert single["brin_v"]["hot_with"] > 0.5
    assert single["brin_v"]["hot_without"] == pytest.approx(single["brin_v"]["hot_with"], abs=0.02)
    assert single["brin_v"]["wal_bytes"] < 0.2 * single["expr_v"]["wal_bytes"]
    for name in ("expr_v", "parts_v"):
        assert single[name]["hot_with"] == 0 and single[name]["hot_without"] > 0.7, name
        assert single[name]["own_wal_bytes"] > 50, name
        assert not single[name]["read_by_workload"], name
    assert single['"Odd; name"']["read_by_workload"]
    reasons = {row["index"]: row["reason"] for row in report["not_measured"]}
    assert reasons == {
        "brin_pkey": "primary key",
        "expr_pkey": "primary key",
        '"Odd one_pkey"': "primary key",
        '"Odd one_w_key"': "unique",
        "parts_pkey": "primary key",
        "quiet_v": "the workload does not write to its table",
    }


def test_same_question_same_answer_even_with_someone_elses_connection_settings(tmp_path):
    setup = TABLE + "create index on t (a);"
    # The table's own WAL depends on the seed, the index's does not. So the seeds have to be paired.
    work = "\\set n random(1, 1900)\ninsert into t select max(id) + 1, :n, 1, repeat('y', :n) from t;"
    first, _ = measure(tmp_path, setup, work)
    hostile = {"PGHOST": "db.invalid", "PGPORT": "1", "PGSERVICE": "prod", "PGOPTIONS": "-c x"}
    second, _ = measure(tmp_path, setup, work, **hostile)
    a, b = first["indexes"][0], second["indexes"][0]
    assert a["wal_bytes"] == pytest.approx(b["wal_bytes"], rel=0.02)
    assert a["wal_bytes_min"] <= a["wal_bytes"] <= a["wal_bytes_max"]
    assert a["wal_bytes_max"] - a["wal_bytes_min"] < 0.05 * a["wal_bytes"]


def test_a_service_name_in_a_setup_file_finds_no_server(tmp_path):
    """The stand-in for a real database is a second temporary server."""
    with Cluster(find_binaries(None)) as other:
        home = tmp_path / "home"
        home.mkdir()
        (home / ".pg_service.conf").write_text(
            f"[prod]\nhost={other.env['PGHOST']}\nport=5432\nuser=postgres\n"
        )
        done = run(tmp_path, "\\connect service=prod\n" + TABLE, "select 1;", HOME=str(home))
        assert done.returncode == 2 and "service" in done.stderr
        assert other.sql("select count(*) from pg_class where relname = 't'") == "0"


def test_text_report_warns_before_somebody_drops_an_index(tmp_path):
    setup = f"""{TABLE}
    create table parent (id int primary key); insert into parent values (1);
    alter table t add p int not null default 1 constraint t_parent references parent, add unique (a, id);
    create index t_p on t (p); create index t_b on t (b); create index "evil\x1b[31m\nname" on t (a);
    """
    done = run(tmp_path, setup, "\\set id random(1, 5000)\nupdate t set a = a + 1 where b = :id;")
    assert done.returncode == 0, done.stderr
    lines = done.stdout.split("\n")
    rows = {line.split()[0]: line.split()[-1] for line in lines if " -> " in line}
    assert rows == {"t_p": "no", "t_b": "yes", r'"evil\x1b[31m\nname"': "no"}
    assert "seed spread" in done.stdout and "read here" in done.stdout
    warnings = " ".join(done.stdout.split())  # they are wrapped
    assert "! t_p supports foreign key t_parent. Without it, a delete in parent may" in warnings
    assert (
        "stay blocked whatever you remove, by an index that enforces something: t_a_id_key, t_pkey."
        in warnings
    )
    assert "! Page images are " in warnings  # a short run after a checkpoint
    assert "all 3 of them" in done.stdout and "  t_pkey: primary key" in lines
    assert "not advice to drop an index" in done.stdout and "pg_stat_user_indexes" in done.stdout
    assert "\x1b" not in done.stdout + done.stderr


def test_closed_pipe_and_a_single_run(tmp_path):
    (tmp_path / "setup.sql").write_text(TABLE + "create index on t (a);")
    (tmp_path / "work.sql").write_text("insert into t select max(id) + 1, 1, 1, 'new' from t;")
    start = command("--transactions", 50, "--runs", 1, tmp_path / "setup.sql", tmp_path / "work.sql")
    done = subprocess.run(start, capture_output=True, text=True)
    [row] = [line for line in done.stdout.split("\n") if line.startswith("t_a_idx")]
    assert row.split()[4] == "-"  # one run has no spread
    process = subprocess.Popen(start, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    process.stdout.close()
    err = process.stderr.read()
    assert process.wait() == 1 and "BrokenPipe" not in err


@pytest.mark.parametrize(
    ("setup", "work", "message"),
    [
        ("insert into nope values (1);", "select 1;", 'relation "nope" does not exist'),
        ("\\connect postgres\n" + TABLE, "select 1;", "created no table"),
        (TABLE, "update t set nope = 1;", 'column "nope" of relation "t" does not exist'),
        (TABLE, "update t set a = 1 where id = -1;", "changed no rows"),
    ],
)
def test_mistakes_get_a_plain_message(tmp_path, setup, work, message):
    done = run(tmp_path, setup, work)
    assert (done.returncode, done.stdout) == (2, "")
    assert message in done.stderr


def test_missing_server(tmp_path):
    done = run(tmp_path, TABLE, "select 1;", "--pg-bin", tmp_path)
    assert done.returncode == 2 and "--pg-bin" in done.stderr


def start_endless(directory):
    signal.signal(signal.SIGINT, signal.default_int_handler)  # a background job of a shell ignores it
    return subprocess.Popen(
        command(EXAMPLES / "orders.sql", EXAMPLES / "touch.sql", "--transactions", 10_000_000),
        env=os.environ | {"TMPDIR": str(directory)},
        stderr=subprocess.PIPE,
    )


def wait_for(process, condition):
    deadline = time.monotonic() + 60
    while not (found := condition()):
        assert time.monotonic() < deadline and process.poll() is None
        time.sleep(0.01)
    return found


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT])
def test_stopping_it_stops_the_server(tmp_path, number):
    process = start_endless(tmp_path)
    server = None
    try:
        # initdb has a short-lived server with such a file too, but only the real one becomes ready.
        [file, *_] = wait_for(
            process,
            lambda: [f for f in tmp_path.glob("indextax-*/pg/postmaster.pid") if "ready" in f.read_text()],
        )
        server = int(file.read_text().split()[0])
        time.sleep(3)  # into the replay
        process.send_signal(number)
        process.communicate(timeout=30)
        assert process.returncode == 128 + number
        assert_nothing_left(process, tmp_path)
        with pytest.raises(ProcessLookupError):
            os.kill(server, 0)
    finally:
        process.kill()
        if server:
            with contextlib.suppress(ProcessLookupError):
                os.kill(server, signal.SIGQUIT)


def test_a_signal_waits_until_the_server_starts():
    """The next test hits the start by chance only, on a machine of another speed."""
    finished = []

    class Interrupted(Cluster):
        def start(self):
            signal.raise_signal(signal.SIGTERM)
            finished.append(True)

    before = signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
    try:
        with pytest.raises(SystemExit):
            Interrupted(Path()).__enter__()
    finally:
        signal.signal(signal.SIGTERM, before)
    assert finished == [True]


@pytest.mark.parametrize("delay", [0, 0.05, 0.1, 0.2, 0.4, 0.8])
def test_stopping_it_while_the_server_starts(tmp_path, delay):
    process = start_endless(tmp_path)
    try:
        wait_for(process, lambda: list(tmp_path.glob("indextax-*")))
        time.sleep(delay)
        process.send_signal(signal.SIGTERM)
        process.communicate(timeout=30)
        assert process.returncode == 128 + signal.SIGTERM
        time.sleep(0.5)  # a surviving initdb would write again
        assert_nothing_left(process, tmp_path)
    finally:
        process.kill()
