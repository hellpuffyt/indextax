# Contributing

A useful bug report has the output of `indextax --json`, the Postgres version, and the smallest setup and
workload files that show the problem. Do not attach real customer data.

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]'
ruff check . && ruff format --check .
mypy
pytest
python tools/faults.py
```

- A change to what is measured needs a test with a real Postgres and a known answer, and a fault in
  `tools/faults.py` that this test catches.
- indextax must never connect to a server that it did not start.
- It uses the Python standard library and the programs that come with Postgres only.
