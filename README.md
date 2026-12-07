# DeepKeep

DeepKeep is a simple archival backup system for photos and
videos. It dedupes files and groups them into encrypted packs for archival storage.

My primary goal was to use it to dedupe, encrypt, and backup photos/videos to Amazon S3
Glacier Deep Archive, which the script supports via AWS CLI.

A fundamental design goal is to keep the output format so simple that if this script
were to disappear or be rendered unusable, it would take you virtually no more than a
couple basic unix tools (`tar`, and `age` for encryption) to restore your backups.

## Is DeepKeep for You?

DeepKeep is for encrypted, deduplicated archives you expect to restore
occasionally, not for real-time sync. It requires `age`,
`age-plugin-batchpass`, and `pass`, and each catalog writes to one storage
backend. Choose local storage for immediate access or S3 Glacier Deep Archive
if you can wait for retrieval.

## Features

### Deduplication

- **Whole-file deduplication.** Scans files in a deterministic order and stores
  each unique SHA-256 once. The catalog tracks distinct paths with the same content.
- **Motion Photo deduplication.** When a standalone `.MP` exactly matches the
  tail of its companion `.MP.jpg`, DeepKeep stores the JPEG intact and omits the
  standalone clip and its `.MP.json` or `.MP.supplemental-metadata.json` sidecars
  from new backups. The JPEG's own metadata is retained. `backup --dry-run` shows
  the files omitted and estimated payload savings. Previously archived clips
  and sidecars remain restorable.

### Archive Storage

- **Efficient pack uploads.** Groups new files into tar packs with a configurable
  target size, cutting per-object upload overhead. Files stay whole, so large files
  can push a pack past its target.
- **Portable encrypted archives.** Packs are standard tar archives encrypted with
  `age` using a passphrase from `pass` via `age-plugin-batchpass`. Each pack includes
  a `MANIFEST.json` with paths, sizes, timestamps, and checksums.
- **Local or S3 storage.** Use a filesystem directory or S3 via the AWS CLI, including
  Glacier Deep Archive. Each catalog is bound to one backend configuration for backup writes.

### Catalog and Recovery

- **Local catalog and backend recovery.** A SQLite catalog, gzip-compressed at rest,
  tracks files, packs, backup runs, and version history. Browse it in tables or
  plaintext. Successful backups upload an encrypted latest copy and add a historical
  snapshot at most once a week. `upload-catalog` can refresh the backend copy independently.
  `rebuild-catalog` reconstructs the stored-file index from readable pack manifests.
  Catalog snapshots preserve run history, file versions, and deduplicated path aliases.
- **Resumable backups.** Rerunning an interrupted backup retries uploads for locally
  staged encrypted packs and commits packs already marked as uploaded. Committed
  content is deduplicated on the next scan.

### Restore and Verification

- **Selective and historical restores.** Restore by path prefix, across the full catalog,
  or as of a backup run. Restores preserve modification times where possible and skip
  existing files by default. Duplicate paths can be hardlinked on Linux and become
  pointer files on Windows.
- **Glacier retrieval.** Restore requests default to Bulk and keep restored copies
  available for five days. Both settings are configurable. Rerun the same command
  to check pending packs and download those that are ready. See the [restore guide](docs/RESTORE.md).
- **Verification and dry runs.** Backups run a quick SQLite check. `verify-catalog`
  and `verify-pack` provide on-demand catalog and checksum checks. `backup --dry-run`
  reports estimated files, bytes, and packs without writing to the archive. Backup
  and restore show progress and timing.

## See It in Action

This local backup scans two copies of the same file, stores the content once,
and keeps both paths in the catalog.

**Back up a folder**

```text
$ python3 deepkeep.py backup /path/to/source
Started: 2026-12-07 08:21:08 UTC
pack 1/1      b 00:00 e 00:00 u 00:00
                    Backup Summary
┏━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━┳━━━━━━━━━━━━━┓
┃ Outcome                       ┃ Files ┃ Source size ┃
┡━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━╇━━━━━━━━━━━━━┩
│ Source scanned                │     2 │  176.00 KiB │
├───────────────────────────────┼───────┼─────────────┤
│ Backed up                     │     1 │   88.00 KiB │
│ Whole-file duplicates         │     1 │   88.00 KiB │
│ Motion Photo clips omitted    │     0 │    0.00 KiB │
│ Motion Photo sidecars omitted │     0 │    0.00 KiB │
└───────────────────────────────┴───────┴─────────────┘
Payload avoided: 88.00 KiB (50.0%)
Packs used: 1
Sizes are logical file bytes before packing and encryption.
Completed: 2026-12-07 08:21:09 UTC  total time taken for backup: 00:01
```

**Browse the catalog**

```text
$ python3 deepkeep.py catalog files
                                 Catalog Files
┏━━━━━━━━━━━━━━━━┳━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━┓
┃ Path           ┃   Size ┃ Modified             ┃ Pack         ┃ Run          ┃
┡━━━━━━━━━━━━━━━━╇━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━┩
│ album/lake.jpg │ 90,112 │ 2026-08-07 18:00:00  │ 10773f2b1caa │ aebd7d0e12fd │
│                │        │ UTC                  │              │              │
│ trips/lake.jpg │ 90,112 │ 2026-08-07 18:00:00  │ 10773f2b1caa │              │
│                │        │ UTC                  │              │              │
└────────────────┴────────┴──────────────────────┴──────────────┴──────────────┘
```

**See what lands in S3**

Illustrative S3 listing using the local run's object keys and sizes. No AWS
upload was made for this example.

```text
$ aws s3 ls s3://my-backups/deepkeep/ --recursive
2026-12-07 08:21:09       1906 deepkeep/catalog/latest.sqlite.gz.age
2026-12-07 08:21:09       1906 deepkeep/catalog/snapshots/catalog-20261207T082108Z.sqlite.gz.age
2026-12-07 08:21:08     102598 deepkeep/packs/2026/12/pack-10773f2b1caa.tar.age
```

## Your First Backup

1. Install the [prerequisites](docs/USER-GUIDE.md#prerequisites) and
   [set up your encryption passphrase](docs/USER-GUIDE.md#encryption-setup).
2. Create `deepkeep.yaml` in the repo root from the [local backend example](docs/USER-GUIDE.md#local-backend-example).
   Keep the catalog, staging directory, and archive outside the source directory.
3. From the repo root, run `python3 deepkeep.py backup /path/to/source`. Add
   `--dry-run` to preview without writing anything.

## Documentation

- [User Guide](docs/USER-GUIDE.md): configuration, backup, restore, and catalog recovery
- [S3 Setup](docs/S3.md): credentials, bucket, and first S3 backup
- [Glacier Restore Guide](docs/RESTORE.md): request and download archived packs
- [FAQ](docs/FAQ.md)
- [Development Guide](docs/DEVELOPMENT.md): tests and code layout
