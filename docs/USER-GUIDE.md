# User Guide

Start with a local backup below, or follow [S3 Setup](S3.md) for AWS.
See the [Glacier Restore Guide](RESTORE.md) for archived objects and the
[FAQ](FAQ.md) for common questions.

## Prerequisites

Required tools:

- Python 3.12+
- `pass`
- `age`
- `age-plugin-batchpass`
- AWS CLI if you use the S3 backend (a local filesystem backend is available for
  testing)

Install Python dependencies:

```bash
python3 -m pip install click PyYAML rich
```

For command config selection:

- use `--config /path/to/deepkeep.yaml` on the main command, or
- set `DEEPKEEP_CONFIG=/path/to/deepkeep.yaml`

If neither is set, DeepKeep defaults to `deepkeep.yaml` in the current directory.

## Encryption Setup

DeepKeep uses `pass` plus `age-plugin-batchpass` for non-interactive passphrase encryption.

Create a pass entry:

```bash
pass insert backups/deepkeep
```

Your YAML config should reference that entry:

```yaml
age_pass_entry: backups/deepkeep
```

DeepKeep reads the first line of that pass entry and sets `AGE_PASSPHRASE_FD` internally for the `age` subprocess. You do not need to export `AGE_PASSPHRASE_FD` yourself.

## Local Backend Example

```yaml
catalog_path: /path/to/catalog.sqlite
pack_size_mb: 512
age_pass_entry: backups/deepkeep
work_root: /path/to/work

backend:
  type: local
  root: /path/to/local-storage
```

Keep the catalog, staging directory, and archive outside the source directory.
`pack_size_mb` is a target; large files stay whole and may exceed it.
The catalog is gzip-compressed at rest regardless of its filename extension.

Each catalog writes to one backend. The first real backup binds the catalog
to its backend configuration. Use a separate catalog when starting an archive
on a different backend.

## Commands

Backup:

```bash
python3 deepkeep.py --config deepkeep.yaml backup /path/to/source
```

Restore a prefix:

```bash
python3 deepkeep.py --config deepkeep.yaml restore --dest /restore/path photos/2024/
```

Restore everything:

```bash
python3 deepkeep.py --config deepkeep.yaml restore --dest /restore/path --all
```

Add `--as-of-run RUN_ID` to restore an older version. Find the run ID with
`catalog runs`. For Deep Archive, follow the [Glacier Restore Guide](RESTORE.md).

Disable Linux hardlink optimization during restore:

```bash
python3 deepkeep.py --config deepkeep.yaml restore --dest /restore/path --all --no-hardlinks
```

Verify a pack:

```bash
python3 deepkeep.py --config deepkeep.yaml verify-pack <pack_id>
```

Browse the catalog:

```bash
python3 deepkeep.py --config deepkeep.yaml catalog
python3 deepkeep.py --config deepkeep.yaml catalog runs
python3 deepkeep.py --config deepkeep.yaml catalog files --prefix photos/
python3 deepkeep.py --config deepkeep.yaml catalog --plaintext
```

## Catalog Verification and Recovery

Check the local catalog with `python3 deepkeep.py verify-catalog`.
Refresh the encrypted backend catalog independently with
`python3 deepkeep.py upload-catalog`.

If the local catalog is lost, retrieve `catalog/latest.sqlite.gz.age` or a
historical snapshot from the backend. Decrypt it with `age` and the backup
passphrase, place the resulting gzip file at the configured `catalog_path`,
and run `verify-catalog`. A snapshot preserves run history, file versions, and
deduplicated path aliases as of the time it was taken.

If no usable catalog copy is available, reconstruct the stored-file index
from readable pack manifests:

```bash
python3 deepkeep.py --config deepkeep.yaml rebuild-catalog
```

A rebuild does not recover the full history or all aliases.

## Storage Layout

DeepKeep stores objects like this:

```text
packs/YYYY/MM/pack-<id>.tar.age
catalog/latest.sqlite.gz.age
catalog/snapshots/catalog-<timestamp>.sqlite.gz.age
```

Notes:

- `catalog/latest.sqlite.gz.age` is uploaded on every successful backup
- historical catalog snapshots are uploaded at most once per week
- catalog uploads are compressed with gzip before age encryption
- under the current implementation, catalog objects use the same backend and storage class as pack objects
