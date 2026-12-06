"""Configuration loading and backend identity labels."""

from __future__ import annotations

import os
import yaml
from pathlib import Path

from .common import DeepKeepError

PACK_MIN_MB = 512


def expand_config_path(value: str) -> str:
    return os.path.expanduser(os.path.expandvars(value))


def load_config(path: Path) -> dict[str, object]:
    data = yaml.safe_load(path.read_text()) or {}
    if not isinstance(data, dict):
        raise DeepKeepError("config must be a YAML mapping")
    data.setdefault("pack_size_mb", PACK_MIN_MB)
    data.setdefault("catalog_path", str(path.with_suffix(".sqlite")))
    data.setdefault("work_root", str(path.parent / ".deepkeep-work"))
    data["catalog_path"] = expand_config_path(str(data["catalog_path"]))
    data["work_root"] = expand_config_path(str(data["work_root"]))
    if "age_pass_entry" not in data:
        raise DeepKeepError("config must define age_pass_entry")
    cfg = data.get("backend")
    if not isinstance(cfg, dict):
        raise DeepKeepError("config.backend must be a mapping")
    backend_type = cfg.get("type")
    if backend_type == "local":
        if "root" not in cfg:
            raise DeepKeepError("config.backend.root is required for local backend")
        cfg["root"] = expand_config_path(str(cfg["root"]))
    elif backend_type == "s3":
        for key in ("bucket", "prefix"):
            if key not in cfg:
                raise DeepKeepError(f"config.backend.{key} is required for s3 backend")
        cfg.setdefault("storage_class", "DEEP_ARCHIVE")
        cfg.setdefault("glacier_restore_tier", "Bulk")
        cfg.setdefault("glacier_restore_days", 5)
        tier = str(cfg["glacier_restore_tier"])
        if tier not in {"Bulk", "Standard", "Expedited"}:
            raise DeepKeepError("config.backend.glacier_restore_tier must be one of Bulk, Standard, or Expedited")
        days = int(cfg["glacier_restore_days"])
        if days < 1:
            raise DeepKeepError("config.backend.glacier_restore_days must be >= 1")
        cfg["glacier_restore_days"] = days
    else:
        raise DeepKeepError("config.backend.type must be 'local' or 's3'")
    return data


def configured_backend_label(config: dict[str, object]) -> str:
    cfg = config["backend"]
    if cfg["type"] == "local":
        return f"local:{cfg['root']}"
    return f"s3:{cfg['bucket']}/{cfg['prefix']}"
