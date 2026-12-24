#!/usr/bin/env python3
"""Unpack and verify an OHDSI Athena OMOP CDM v5.4 vocabulary bundle.

Athena (https://athena.ohdsi.org/) requires an account to generate a vocabulary download ZIP.
This helper downloads (if given ``--url``) or reads (``--zip``) the bundle, verifies optional
SHA-256, safely unpacks it into ``--out``, and checks that the core vocabulary CSVs are present.

Note on CPT4:
    Athena omits CPT4 concept names under the AMA licence. ``load_vocabulary()`` keeps the unnamed CPT4 rows and names
    them ``CPT4 <code>`` (since 0.51.0), so CPT4 procedures map by code. Run Athena's bundled ``cpt4.jar`` in the unpacked
    directory first (requires a UMLS API key / licence) only if you want the full descriptions.
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

REQUIRED_VOCAB_FILES = (
    "CONCEPT.csv",
    "VOCABULARY.csv",
    "CONCEPT_RELATIONSHIP.csv",
    "CONCEPT_ANCESTOR.csv",
    "DOMAIN.csv",
    "CONCEPT_CLASS.csv",
    "RELATIONSHIP.csv",
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def unpack_and_verify(zip_path: Path, out_dir: Path, *, expected_sha256: str | None = None, overwrite: bool = False) -> Path:
    if not zip_path.is_file():
        raise FileNotFoundError(f"Vocabulary ZIP not found: {zip_path}")
    if expected_sha256:
        actual = _sha256_file(zip_path)
        if actual.lower() != expected_sha256.lower():
            raise ValueError(f"SHA-256 mismatch for {zip_path}: expected {expected_sha256}, got {actual}")

    if out_dir.exists() and any(out_dir.iterdir()) and not overwrite:
        raise FileExistsError(f"Output directory is not empty: {out_dir} (pass --overwrite to replace)")
    out_dir.mkdir(parents=True, exist_ok=True)
    out_resolved = out_dir.resolve()

    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            target = (out_resolved / info.filename).resolve()
            if out_resolved not in target.parents and target != out_resolved:
                raise ValueError(f"Refusing unsafe ZIP entry outside output directory: {info.filename}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)

    missing = [name for name in REQUIRED_VOCAB_FILES if not (out_resolved / name).is_file() or (out_resolved / name).stat().st_size == 0]
    if missing:
        raise ValueError(f"Unpacked bundle in {out_resolved} is missing or empty for required file(s): {', '.join(missing)}")
    return out_resolved


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--zip", type=Path, help="Path to a downloaded Athena vocabulary ZIP")
    src.add_argument("--url", help="Download URL for an Athena vocabulary ZIP")
    ap.add_argument("--out", type=Path, required=True, help="Directory to unpack the vocabulary CSVs into")
    ap.add_argument("--sha256", help="Optional expected SHA-256 hex digest of the ZIP")
    ap.add_argument("--overwrite", action="store_true", help="Overwrite existing files in --out")
    args = ap.parse_args(argv)

    tmp_zip: Path | None = None
    try:
        zip_path = args.zip
        if args.url:
            fd, tmp_name = tempfile.mkstemp(suffix=".zip", prefix="athena_vocab_")
            tmp_zip = Path(tmp_name)
            with urllib.request.urlopen(args.url) as resp, open(fd, "wb") as fh:
                shutil.copyfileobj(resp, fh)
            zip_path = tmp_zip

        out = unpack_and_verify(zip_path, args.out, expected_sha256=args.sha256, overwrite=args.overwrite)
    finally:
        if tmp_zip is not None and tmp_zip.exists():
            tmp_zip.unlink()

    print(f"Verified Athena vocabulary unpacked to: {out}")
    if (out / "cpt4.jar").is_file():
        print("Note: cpt4.jar detected. CPT4 codes map without it; run it with your UMLS credentials before load_vocabulary() only for the full CPT4 names.")
    else:
        print("Note: Athena omits CPT4 names under AMA licensing; load_vocabulary() names them 'CPT4 <code>', so CPT4 codes still map.")
    print(f"Next: load_vocabulary({str(out)!r}, 'omop_cdm.duckdb')")
    return 0


if __name__ == "__main__":
    sys.exit(main())
