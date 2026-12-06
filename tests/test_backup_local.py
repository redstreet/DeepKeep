"""Round-trip a fresh backup through the current CLI with real encryption."""

from pathlib import Path


def test_backup_verify_and_restore(local_archive, tmp_path):
    run, source, backend, catalog = local_archive

    def invoke(*args):
        result = run(*args)
        assert result.returncode == 0, result.stdout + result.stderr

    binary = bytes(range(256)) * 4097
    clip = b"motion clip"
    expected = {
        Path("nested/data.bin"): binary,
        Path("duplicate.bin"): binary,
        Path("photos/motion.MP.jpg"): b"jpeg " + clip,
        Path("photos/motion.MP.jpg.json"): b'{"jpeg": true}',
    }
    inputs = expected | {
        Path("photos/motion.MP"): clip,
        Path("photos/motion.MP.json"): b'{"clip": true}',
    }
    for relative, data in inputs.items():
        path = source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    assert not catalog.exists()
    invoke("backup", source)
    packs = {path: path.read_bytes() for path in backend.rglob("pack-*.age")}
    assert len(packs) >= 2
    assert all(data.startswith(b"age-encryption.org/v1\n") for data in packs.values())
    invoke("verify-catalog")
    for path in packs:
        invoke("verify-pack", path.name.removeprefix("pack-").removesuffix(".tar.age"))

    invoke("backup", source)
    assert {path: path.read_bytes() for path in backend.rglob("pack-*.age")} == packs

    dest = tmp_path / "restored"
    invoke("restore", "--all", "--dest", dest)
    assert {path.relative_to(dest): path.read_bytes() for path in dest.rglob("*") if path.is_file()} == expected
    assert {path.relative_to(source): path.read_bytes() for path in source.rglob("*") if path.is_file()} == inputs
