# Development Guide

## Running Tests

From the repository root, use Python 3.12 or later.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install click PyYAML rich pytest
python -m pytest -q
```

Most tests use local doubles for encryption and AWS. The encrypted CLI tests
run against a temporary local archive with a test passphrase. They skip unless
POSIX, `age`, and `age-plugin-batchpass` are available. Neither group needs AWS
credentials or `pass`.

Run the current-version backup, verification, and restore round trip with:

```bash
python -m pytest -q tests/test_backup_local.py
```

The upgrade tests also require Git and the pre-refactor commit in your local
history. They exercise both CLI versions against the same archive:

```bash
python -m pytest -q tests/test_upgrade_local.py
```

## Code Layout

Run `deepkeep.py` alongside the `deepkeep/` package. The launcher delegates to
Click commands in `cli.py`.

- Start with `backup.py` or `restore.py` to debug a workflow.
- `catalog.py` owns SQLite. `snapshots.py` uploads catalog copies.
- `storage.py` handles backend I/O, `crypto.py` wraps encryption tools, and
  `packs.py` reads and writes archive members.
- `dedupe.py` contains the SHA-256 and Motion Photo comparisons.
