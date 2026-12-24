"""A temporary Postgres server that belongs to this process alone."""

import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from glob import glob
from pathlib import Path
from typing import Any

# pg_get_wal_block_info, which tells which index a WAL record belongs to, is new in 16.
OLDEST = 16
STOPPING = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)
TOOLS = ("initdb", "pg_ctl", "postgres", "psql", "pgbench")
PLACES = ("/usr/lib/postgresql/*/bin", "/usr/pgsql-*/bin", "/opt/homebrew/opt/postgresql@*/bin",
          "/usr/local/opt/postgresql@*/bin", "/usr/local/pgsql/bin")  # fmt: skip
SETTINGS = {
    "listen_addresses": "''",  # no network: only the private socket directory
    "fsync": "off",
    "autovacuum": "off",
    "checkpoint_timeout": "1d",  # the only checkpoints are ours, so every run has exactly one, at its start
    "max_wal_size": "1TB",
}


class Failed(Exception):
    """Something the user has to fix. The message is all they see."""


def version(directory: Path) -> int:
    program = directory / "postgres"
    if not program.exists():
        return 0
    output = subprocess.run([program, "--version"], capture_output=True, text=True).stdout
    found = re.search(r"\) (\d+)", output)
    return int(found[1]) if found else 0


def find_binaries(given: str | None) -> Path:
    """The server to use: the given one, else the one on PATH, else the newest in the usual places."""

    def complete(directory: Path) -> bool:
        return all((directory / tool).exists() for tool in TOOLS)

    on_path = Path(shutil.which("initdb") or "/").resolve().parent
    if given or complete(on_path):
        best = Path(given or on_path).absolute()
    else:
        best = max((Path(name) for place in PLACES for name in glob(place)), key=version, default=on_path)
    if not complete(best):
        where = given or "PATH and the usual places"
        raise Failed(f"No Postgres server with {', '.join(TOOLS)} in {where}. Use --pg-bin DIRECTORY.")
    if version(best) < OLDEST:
        raise Failed(f"{best} is Postgres {version(best)}. indextax needs {OLDEST} or later.")
    return best


@contextmanager
def deferred() -> Iterator[None]:
    """Let signals wait until the block is done: a half-started server cannot be stopped cleanly."""
    arrived: list[int] = []
    handlers = {name: signal.signal(name, lambda number, _: arrived.append(number)) for name in STOPPING}
    try:
        yield
    finally:
        for name, handler in handlers.items():
            signal.signal(name, handler)
        if arrived:
            signal.raise_signal(arrived[0])


class Cluster:
    """Started on entry, stopped and deleted on exit. It opens no connection to another."""

    def __init__(self, binaries: Path) -> None:
        self.binaries = binaries
        self.folders: list[Path] = []

    def __enter__(self) -> "Cluster":
        try:
            with deferred():
                self.start()
        except BaseException:
            self.__exit__()
            raise
        return self

    def start(self) -> None:
        self.folders.append(Path(tempfile.mkdtemp(prefix="indextax-")))
        # A socket path may have about 100 bytes, and TMPDIR can be longer than that.
        self.folders.append(Path(tempfile.mkdtemp(prefix=f"indextax-{os.getpid()}-", dir="/tmp")))
        folder, socket = self.folders
        # PGHOST, PGSERVICE and the rest would send psql or pgbench to a real database.
        self.env = {name: value for name, value in os.environ.items() if not name.startswith("PG")}
        self.env |= {"PGHOST": str(socket), "PGPORT": "5432", "PGUSER": "postgres"}
        # Files that do not exist, so that a service name or saved password in a setup file finds nothing.
        self.env |= {"PGSERVICEFILE": str(folder / "none"), "PGPASSFILE": str(folder / "none")}
        options = " ".join(f"-c {name}={value}" for name, value in SETTINGS.items())
        options += f" -k {socket} -p 5432"
        data = ["-D", folder / "pg"]
        self.run("initdb", *data, "-U", "postgres", "-A", "trust", "-E", "UTF8", "--locale=C", "--no-sync")
        self.run("pg_ctl", *data, "-l", folder / "log", "-w", "-o", options, "start")

    def __exit__(self, *_: object) -> None:
        with deferred():  # a second Ctrl-C must not leave a server behind
            for folder in self.folders:
                if (folder / "pg" / "postmaster.pid").exists():
                    stop = [str(self.binaries / "pg_ctl"), "-D", str(folder / "pg"), "-m", "immediate", "-w"]
                    subprocess.run(
                        [*stop, "stop"], env=self.env, stdout=subprocess.DEVNULL, start_new_session=True
                    )
                shutil.rmtree(folder, ignore_errors=True)
                if folder.exists():
                    print(f"indextax: could not delete {folder}", file=sys.stderr)

    def run(self, tool: str, *arguments: object, stdin: str | None = None) -> str:
        # Output goes to files: the server inherits them, and a pipe would never reach its end.
        with tempfile.TemporaryFile("w+") as out, tempfile.TemporaryFile("w+") as err:
            command = [str(self.binaries / tool), *map(str, arguments)]
            source: dict[str, Any] = {"stdin": subprocess.DEVNULL} if stdin is None else {"input": stdin}
            # In a session of its own, so that Ctrl-C reaches only us and the clean-up has one order.
            done = subprocess.run(
                command, env=self.env, text=True, stdout=out, stderr=err, start_new_session=True, **source
            )
            out.seek(0)
            err.seek(0)
            if done.returncode:
                message = err.read().strip().split("\n")
                raise Failed(f"{tool} failed:\n" + "\n".join(message[-8:]))
            return str(out.read()).strip()

    def sql(self, statements: str, database: str = "postgres") -> str:
        return self.run("psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-d", database, stdin=statements)

    def load(self, script: str, database: str) -> None:
        self.run("psql", "-Xq", "-v", "ON_ERROR_STOP=1", "-d", database, "-f", script)

    def replay(self, scripts: list[str], database: str, transactions: int, seed: int) -> None:
        """Run the workload and wait until its server process has reported its statistics."""
        files = [argument for script in scripts for argument in ("-f", script)]
        self.run("pgbench", "-n", "-t", transactions, f"--random-seed={seed}", *files, database)
        others = "select count(*) from pg_stat_activity where datname = '" + database + "'"
        while self.sql(others) != "0":
            time.sleep(0.05)
