"""Archive entries and staged pack records."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass
class Entry:
    source: Path
    rel_path: str
    member_path: str
    size: int
    sha256: str
    mtime: str
    byte_offset: int | None = None
    member_pack_id: str | None = None
    verify_on_pack: bool = False

    def manifest(self) -> dict[str, object]:
        return {
            "member_path": self.member_path,
            "original_path": self.rel_path,
            "size": self.size,
            "sha256": self.sha256,
            "mtime": self.mtime,
            **({"byte_offset": self.byte_offset} if self.byte_offset is not None else {}),
            **({"member_pack_id": self.member_pack_id} if self.member_pack_id is not None else {}),
        }


@dataclass
class StagedPack:
    pack_id: str
    run_id: str
    created_at: str
    object_key: str
    status: str
    tar_path: str
    enc_path: str
    entries: list[dict[str, object]]

    def as_dict(self) -> dict[str, object]:
        return {
            "pack_id": self.pack_id,
            "run_id": self.run_id,
            "created_at": self.created_at,
            "object_key": self.object_key,
            "status": self.status,
            "tar_path": self.tar_path,
            "enc_path": self.enc_path,
            "entries": self.entries,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> StagedPack:
        return cls(
            pack_id=str(data["pack_id"]),
            run_id=str(data["run_id"]),
            created_at=str(data["created_at"]),
            object_key=str(data["object_key"]),
            status=str(data["status"]),
            tar_path=str(data["tar_path"]),
            enc_path=str(data["enc_path"]),
            entries=list(data.get("entries", [])),
        )

    def tar_file(self) -> Path:
        return Path(self.tar_path)

    def enc_file(self) -> Path:
        return Path(self.enc_path)

    def state_file(self) -> Path:
        return self.tar_file().parent / "state.json"

    def entry_objects(self) -> list[Entry]:
        return [
            Entry(
                source=Path(str(item["source"])),
                rel_path=str(item["original_path"]),
                member_path=str(item["member_path"]),
                size=int(item["size"]),
                sha256=str(item["sha256"]),
                mtime=str(item["mtime"]),
                byte_offset=item.get("byte_offset"),
                member_pack_id=item.get("member_pack_id"),
                verify_on_pack=item.get("verify_on_pack", False),
            )
            for item in self.entries
        ]

    def append_entry(self, entry: Entry) -> None:
        self.entries.append(
            {
                "source": str(entry.source),
                **entry.manifest(),
                **({"verify_on_pack": True} if entry.verify_on_pack else {}),
            }
        )
