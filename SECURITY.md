# Security

## Reporting a problem

Use GitHub's private vulnerability reporting: the **Security** tab of this repository, then **Report a
vulnerability**. Please do not open a public issue for it. Only the latest version gets fixes.

What counts: any way in which indextax itself connects to a server that it did not start, lets another user of
the machine into the temporary server, or leaves your data behind after it ends normally.

## What to know

- **Run only SQL files that you trust.** `psql` and `pgbench` run them as you. Both have commands that start
  programs (`\!`, `\setshell`, `copy ... to program`) and `psql` can connect elsewhere with `\connect`.
- The temporary server has no network port. Its socket and data are in directories that only you can open.
- A dump of production has personal data. While indextax runs, there are copies of it in `TMPDIR`.
  After `kill -9` they stay there.
