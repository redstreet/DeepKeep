import hashlib

import pytest

from deepkeep.dedupe import matches_tail, sha256_file


@pytest.mark.parametrize(("clip_bytes", "tail", "expected"), [
    (b"video", b"video", True),
    (b"video", b"other", False),
    (b"", b"", False),
    (b"video", b"video extra", False),
])
def test_motion_photo_tail(tmp_path, clip_bytes, tail, expected):
    clip = tmp_path / "photo.MP"
    jpeg = tmp_path / "photo.MP.jpg"
    clip.write_bytes(clip_bytes)
    jpeg.write_bytes(b"jpeg " + tail)
    assert matches_tail(clip, jpeg) is expected


def test_motion_photo_tail_rejects_bytes_changed_since_scan(tmp_path):
    clip = tmp_path / "photo.MP"
    jpeg = tmp_path / "photo.MP.jpg"
    clip.write_bytes(b"before")
    expected = sha256_file(clip)
    assert expected == hashlib.sha256(b"before").hexdigest()
    clip.write_bytes(b"edited")
    jpeg.write_bytes(b"jpeg edited")
    assert matches_tail(clip, jpeg)
    assert not matches_tail(clip, jpeg, video_size=6, jpeg_size=11, expected_sha256=expected)
