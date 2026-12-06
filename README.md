# DeepKeep

DeepKeep is a simple archival backup system for photos and
videos. It dedupes files and groups them into encrypted packs for archival storage.

My primary goal was to use it to dedupe, encrypt, and backup photos/videos to Amazon S3
Glacier Deep Archive, which the script supports via AWS CLI.

A fundamental design goal is to keep the output format so simple that if this script
were to disappear or be rendered unusable, it would take you virtually no more than a
couple basic unix tools (`tar`, and `age` for encryption) to restore your backups.

## Features

- **Whole-file deduplication.** Scans files in a deterministic order and stores
  each unique SHA-256 once. The catalog tracks distinct paths with the same content.
- **Motion Photo deduplication.** When a standalone `.MP` exactly matches the
  tail of its companion `.MP.jpg`, DeepKeep stores the JPEG intact and omits the
  standalone clip and its `.MP.json` or `.MP.supplemental-metadata.json` sidecars
  from new backups. The JPEG's own metadata is retained. `backup --dry-run` shows
  the files omitted and estimated payload savings. Previously archived clips
  and sidecars remain restorable.
- **Efficient pack uploads.** Groups new files into tar packs with a configurable
  target size, cutting per-object upload overhead. Files stay whole, so large files
  can push a pack past its target.
- **Portable encrypted archives.** Packs are standard tar archives encrypted with
  `age` using a passphrase from `pass` via `age-plugin-batchpass`. Each pack includes
  a `MANIFEST.json` with paths, sizes, timestamps, and checksums.
- **Local catalog and backend recovery.** A SQLite catalog, gzip-compressed at rest,
  tracks files, packs, backup runs, and version history. Browse it in tables or
  plaintext. Successful backups upload an encrypted latest copy and add a historical
  snapshot at most once a week. `upload-catalog` can refresh the backend copy independently.
  `rebuild-catalog` reconstructs the stored-file index from readable pack manifests.
  Catalog snapshots preserve run history, file versions, and deduplicated path aliases.
- **Resumable backups.** Rerunning an interrupted backup retries uploads for locally
  staged encrypted packs and commits packs already marked as uploaded. Committed
  content is deduplicated on the next scan.
- **Local or S3 storage.** Use a filesystem directory or S3 via the AWS CLI, including
  Glacier Deep Archive. Each catalog is bound to one backend configuration for backup writes.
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

## Preparing an Upload Set

`prepare_upload_set.py` prepares a set of files you can copy to a Pixel 5
for upload to Google Photos. From the repository root:

```bash
python prepare_upload_set.py /path/to/Takeout /path/to/Android
python prepare_upload_set.py /path/to/Takeout /path/to/Android --apply
```

The first command previews each change and its reason. `--apply` modifies the
Takeout Google Photos tree in place. The Android tree is read-only input.

1. Remove metadata sidecars (`.json`, `.xmp`, and `.aae`). Keep the original
   Takeout ZIPs if you want to preserve the exported metadata.
2. Remove SHA-256 duplicates from albums, preferring `Photos from YYYY` copies.
   Unique album files stay in place.
3. For photos with the same exact filename and EXIF `CreateDate`, remove smaller
   copies. Matching also checks subseconds and timezone offsets when recorded.
   Photos with missing dates or tied sizes are kept. This step uses `exiftool`
   when same-name photos remain after SHA-256 deduplication.
4. Remove standalone `.MP` files that exactly match the tail of their companion
   `.MP.jpg`. The report lists unmatched `.MP` files.
5. Replace a unique same-name Takeout file only when the Android file is larger
   and both have matching creation dates. Photos use EXIF `CreateDate`, including
   recorded subseconds and offsets. Videos use QuickTime `CreateDate`. This uses
   file size as a proxy for resolution and requires
   `exiftool` for larger candidates. Copy Android-only media into the Google
   Photos root and report additions, ambiguous names, and skipped replacements.
   This stage uses metadata and staged file sizes to check copies without hashing.

The command removes empty album directories and lists those that still contain
files. It requires Python, Click, and Rich. Progress goes to stderr, with
live counters in a terminal and plain stage messages when redirected. The
action report stays on stdout.

Use an existing empty directory outside Takeout as the Android argument to run
the cleanup passes alone. You can rerun preview or apply. Each run plans from the
current files, so Android additions can become eligible for cleanup on a later
run.

Run `python prepare_upload_set.py --list` to see the numbered stages. Use
`--skip 1,2` with either preview or `--apply` to skip sidecar removal and
album deduplication. Stage 6 is the final empty-album cleanup. Cleanup at the
end of stage 2 is part of stage 2.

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

Run `deepkeep.py` and `prepare_upload_set.py` alongside the `deepkeep/` package.
The launchers delegate to Click commands in `cli.py` and `upload_set_cli.py`.
The old `prepare_takeout.py` launcher remains an alias.

- Start with `backup.py`, `restore.py`, or `upload_set.py` to debug a workflow.
- `catalog.py` owns SQLite. `snapshots.py` uploads catalog copies.
- `storage.py` handles backend I/O, `crypto.py` wraps encryption tools, and
  `packs.py` reads and writes archive members.
- `dedupe.py` contains the SHA-256 and Motion Photo comparisons shared by
  backup and Takeout preparation.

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

## Backend Selection

DeepKeep allows exactly one backend in the YAML config.

```yaml
backend:
  type: s3
  bucket: my-backups
  prefix: deepkeep
  storage_class: DEEP_ARCHIVE
  glacier_restore_tier: Bulk
  glacier_restore_days: 5
```

The first real backup binds the catalog to that exact backend config. If you later
change the backend block for the same catalog, `backup` will fail instead of writing to
a different target.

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

## S3 Backend Example

```yaml
catalog_path: /path/to/catalog.sqlite
pack_size_mb: 512
age_pass_entry: backups/deepkeep
work_root: /path/to/work

backend:
  type: s3
  bucket: my-backups
  prefix: deepkeep
  storage_class: DEEP_ARCHIVE
  glacier_restore_tier: Bulk
  glacier_restore_days: 5
```

Field notes:

- `catalog_path`: path to the local catalog; the file contents may be gzip-compressed even if the name does not end in `.gz`
- `pack_size_mb`: minimum pack target size
- `age_pass_entry`: `pass` entry holding the encryption passphrase
- `work_root`: local staging directory for in-progress packs
- `backend.type`: `local` or `s3`
- `root`: local backend storage root
- `bucket`: S3 bucket name
- `prefix`: object prefix inside the bucket
- `storage_class`: S3 storage class used for uploads
- `glacier_restore_tier`: retrieval tier DeepKeep requests for archived S3 restores; default `Bulk`
- `glacier_restore_days`: number of days the temporary restored copy stays available in S3; default `5`

## AWS Authentication

DeepKeep does not implement separate S3 authentication logic. It shells out to the AWS
CLI, so it uses whatever credentials the AWS CLI is already using.

Any normal AWS CLI auth setup works, for example:

- `aws configure`
- `~/.aws/credentials`
- `~/.aws/config`
- environment variables like `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, and `AWS_PROFILE`
- IAM role credentials on an AWS machine

Before running DeepKeep against S3, verify AWS CLI auth:

```bash
aws sts get-caller-identity
```

If that works in your shell, DeepKeep should be able to use the same credentials.

## Must I Create The Bucket First?

Yes.

DeepKeep does not create buckets. The current S3 backend only performs object operations
such as upload, download, listing, and object metadata lookups.

Create the bucket ahead of time.

Example for `us-east-1`:

```bash
aws s3api create-bucket --bucket my-backups --region us-east-1
```

Example for another region like `us-west-2`:

```bash
aws s3api create-bucket \
  --bucket my-backups \
  --region us-west-2 \
  --create-bucket-configuration LocationConstraint=us-west-2
```

## First S3 Backup Checklist

1. Confirm AWS auth:

```bash
aws sts get-caller-identity
```

2. Confirm the bucket exists:

```bash
aws s3 ls
```

3. Create a config file, for example `deepkeep.yaml`:

```yaml
catalog_path: /absolute/path/to/catalog.sqlite
pack_size_mb: 512
age_pass_entry: backups/deepkeep
work_root: /absolute/path/to/work

backend:
  type: s3
  bucket: my-backups
  prefix: deepkeep
  storage_class: STANDARD
```

4. Run a backup:

```bash
deepkeep.py --config deepkeep.yaml backup /path/to/source
```

5. Inspect uploaded objects:

```bash
aws s3 ls s3://my-backups/deepkeep/ --recursive
```

## Recommended First S3 Test

For your first live S3 run, use:

```yaml
storage_class: STANDARD
```

Once upload/list/download behavior is working, switch to:

```yaml
storage_class: DEEP_ARCHIVE
```

This avoids Glacier restore complexity while you are still validating basic connectivity and object layout.

## Current Storage Layout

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

## Commands

Backup:

```bash
deepkeep.py --config deepkeep.yaml backup /path/to/source
```

Restore a prefix:

```bash
deepkeep.py --config deepkeep.yaml restore --dest /restore/path photos/2024/
```

Restore everything:

```bash
deepkeep.py --config deepkeep.yaml restore --dest /restore/path --all
```

Disable Linux hardlink optimization during restore:

```bash
deepkeep.py --config deepkeep.yaml restore --dest /restore/path --all --no-hardlinks
```

Verify a pack:

```bash
deepkeep.py --config deepkeep.yaml verify-pack <pack_id>
```

Rebuild the local catalog from stored packs:

```bash
deepkeep.py --config deepkeep.yaml rebuild-catalog
```

Browse the catalog:

```bash
deepkeep.py --config deepkeep.yaml catalog
deepkeep.py --config deepkeep.yaml catalog runs
deepkeep.py --config deepkeep.yaml catalog files --prefix photos/
deepkeep.py --config deepkeep.yaml catalog --plaintext
```

## Current Limitations

- The S3 backend currently targets real AWS via the AWS CLI.
- Custom S3 endpoints such as MinIO or LocalStack are not yet supported.
- The bucket must already exist.
- If you use `DEEP_ARCHIVE`, catalog snapshots are also uploaded with that same storage class under the current implementation.
- Glacier restore behavior exists, but first-time S3 bring-up is easier with `STANDARD`.
