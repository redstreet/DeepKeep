"""Storage operations."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Protocol

from .common import DeepKeepError
from .process import require_tool, run


class StorageBackend(Protocol):
    def put_object(self, key: str, path: str) -> None: ...
    def get_object(self, key: str, dest_path: str) -> None: ...
    def exists(self, key: str) -> bool: ...
    def list_objects(self, prefix: str) -> list[str]: ...
    def restore_status(self, key: str) -> str: ...
    def request_restore(self, key: str) -> str: ...


class LocalBackend:
    def __init__(self, backend_name: str, root: Path) -> None:
        self.backend_name = backend_name
        self.root = root

    def _path(self, key: str) -> Path:
        return self.root / key

    def put_object(self, key: str, path: str) -> None:
        dest = self._path(key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dest)

    def get_object(self, key: str, dest_path: str) -> None:
        src = self._path(key)
        if not src.exists():
            raise DeepKeepError(f"object not found: {key}")
        Path(dest_path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest_path)

    def exists(self, key: str) -> bool:
        return self._path(key).exists()

    def list_objects(self, prefix: str) -> list[str]:
        base = self.root / prefix
        if base.is_file():
            return [prefix]
        if not base.exists():
            return []
        return [p.relative_to(self.root).as_posix() for p in sorted(base.rglob("*")) if p.is_file()]

    def restore_status(self, key: str) -> str:
        return "ready" if self.exists(key) else "missing"

    def request_restore(self, key: str) -> str:
        return self.restore_status(key)


class S3Backend:
    def __init__(self, backend_name: str, cfg: dict[str, object]) -> None:
        self.backend_name = backend_name
        self.bucket = str(cfg["bucket"])
        self.prefix = str(cfg["prefix"]).strip("/")
        self.storage_class = str(cfg.get("storage_class", "DEEP_ARCHIVE"))
        self.glacier_restore_tier = str(cfg.get("glacier_restore_tier", "Bulk"))
        self.glacier_restore_days = int(cfg.get("glacier_restore_days", 5))
        require_tool("aws")

    def _uri(self, key: str) -> str:
        full = f"{self.prefix}/{key}".strip("/")
        return f"s3://{self.bucket}/{full}"

    def put_object(self, key: str, path: str) -> None:
        run(
            [
                "aws",
                "s3",
                "cp",
                path,
                self._uri(key),
                "--storage-class",
                self.storage_class,
            ]
        )

    def get_object(self, key: str, dest_path: str) -> None:
        run(["aws", "s3", "cp", self._uri(key), dest_path])

    def exists(self, key: str) -> bool:
        proc = run(["aws", "s3", "ls", self._uri(key)], check=False)
        return proc.returncode == 0

    def list_objects(self, prefix: str) -> list[str]:
        uri = self._uri(prefix)
        proc = run(["aws", "s3", "ls", uri, "--recursive"], check=False)
        if proc.returncode != 0:
            return []
        keys = []
        base = f"{self.prefix}/".strip("/")
        for line in proc.stdout.splitlines():
            parts = line.split()
            if parts:
                key = parts[-1]
                if key.startswith(base):
                    key = key[len(base):].lstrip("/")
                keys.append(key)
        return keys

    def restore_status(self, key: str) -> str:
        proc = run(["aws", "s3api", "head-object", "--bucket", self.bucket, "--key", f"{self.prefix}/{key}"])
        meta = json.loads(proc.stdout or "{}")
        storage_class = str(meta.get("StorageClass", "STANDARD") or "STANDARD")
        if storage_class not in {"GLACIER", "DEEP_ARCHIVE", "GLACIER_IR"}:
            return "ready"
        hdr = str(meta.get("Restore", ""))
        if 'ongoing-request="false"' in hdr:
            return "ready"
        if 'ongoing-request="true"' in hdr:
            return "pending"
        return "cold"

    def request_restore(self, key: str) -> str:
        status = self.restore_status(key)
        if status in {"ready", "pending"}:
            return status
        run(
            [
                "aws",
                "s3api",
                "restore-object",
                "--bucket",
                self.bucket,
                "--key",
                f"{self.prefix}/{key}",
                "--restore-request",
                json.dumps(
                    {
                        "Days": self.glacier_restore_days,
                        "GlacierJobParameters": {"Tier": self.glacier_restore_tier},
                    }
                ),
            ],
        )
        return "pending"


def get_backend(config: dict[str, object]) -> StorageBackend:
    cfg = config["backend"]
    if cfg["type"] == "local":
        return LocalBackend("local", Path(cfg["root"]))
    return S3Backend("s3", cfg)
