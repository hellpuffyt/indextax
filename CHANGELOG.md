# Changelog

## 0.1.0 (27 December 2026)

First version.

- Measures the WAL and HOT updates that each index costs, by removing it and replaying a pgbench workload.
- Finds indexes that block HOT updates together, and measures them as a group.
- Text and JSON reports. Postgres 16, 17 and 18, macOS and Linux.
