"""A bundle's network file is TorchScript or it is refused: nothing in a bundle is ever unpickled."""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))

torch = pytest.importorskip("torch")

from omop_etl.model_bundle import BundleIntegrityError, load_model_bundle, write_model_bundle  # noqa: E402

SPEC = {"features": [{"name": "a", "dtype": "float", "impute": 0.0}]}


class _RunsCode:
    def __init__(self, marker):
        self.marker = marker

    def __reduce__(self):
        return (Path.touch, (Path(self.marker),))


def _bundle(folder, file, kind):
    return write_model_bundle(folder, name="demo", version="1", feature_spec=SPEC,
                              components=[{"kind": kind, "file": str(file), "filename": "net.pt"}])


@pytest.mark.parametrize("kind", ["torchscript", "deep_residual"])
def test_a_pickled_model_is_refused_and_its_code_does_not_run(tmp_path, kind):
    marker, file = tmp_path / "code_ran", tmp_path / "net.pt"
    torch.save(_RunsCode(marker), str(file))
    b = load_model_bundle(_bundle(tmp_path / "b", file, kind))  # the hashes are right: only the file type is wrong
    with pytest.raises((BundleIntegrityError, ImportError)):
        b.predict_proba(np.zeros((2, 1)))
    assert not marker.exists()


def test_a_torch_without_torchscript_is_named_as_the_cause(tmp_path, monkeypatch):
    file = tmp_path / "net.pt"
    file.write_bytes(b"any")
    b = load_model_bundle(_bundle(tmp_path / "b", file, "torchscript"))
    monkeypatch.delattr(torch.jit, "load", raising=False)
    with pytest.raises(ImportError, match=r"removed in 2\.16"):
        b.predict_proba(np.zeros((2, 1)))
