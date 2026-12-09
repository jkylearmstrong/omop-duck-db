"""Tests for scripts/download_athena_vocab.py."""

from __future__ import annotations

import hashlib
import zipfile
from pathlib import Path

import pytest

from scripts.download_athena_vocab import REQUIRED_VOCAB_FILES, main, unpack_and_verify


def _make_vocab_zip(path: Path, files: tuple[str, ...] = REQUIRED_VOCAB_FILES) -> str:
    with zipfile.ZipFile(path, "w") as zf:
        for name in files:
            zf.writestr(name, "col1\tcol2\n1\tx\n")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_unpack_and_verify_succeeds(tmp_path: Path):
    z = tmp_path / "athena.zip"
    digest = _make_vocab_zip(z)
    out = tmp_path / "vocab"
    res = unpack_and_verify(z, out, expected_sha256=digest)
    assert res == out.resolve()
    for name in REQUIRED_VOCAB_FILES:
        assert (out / name).is_file()
    assert main(["--zip", str(z), "--out", str(tmp_path / "vocab2")]) == 0


def test_unpack_and_verify_rejects_bad_sha256_and_missing_files(tmp_path: Path):
    z = tmp_path / "athena.zip"
    _make_vocab_zip(z, files=("CONCEPT.csv",))
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        unpack_and_verify(z, tmp_path / "v1", expected_sha256="0" * 64)
    with pytest.raises(ValueError, match="missing or empty"):
        unpack_and_verify(z, tmp_path / "v2")


def test_unpack_and_verify_blocks_zip_slip(tmp_path: Path):
    z = tmp_path / "evil.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("../escape.txt", "nope")
    with pytest.raises(ValueError, match="unsafe ZIP entry"):
        unpack_and_verify(z, tmp_path / "vocab")
