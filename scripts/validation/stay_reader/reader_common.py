"""Shared by the stay reader's scripts: the prompt, how a stay becomes tokens, and the hashes that freeze a run. Needs numpy only."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import numpy as np

HEAD = """Hospital record of an adult with diabetes, up to discharge. Values are in conventional US units, temperature in degrees Celsius.
Something that is not listed was not recorded.

"""
TAIL = "\n\nQuestion: Does this patient have an unplanned return to hospital within 30 days after discharge? Answer yes or no.\nAnswer:"
ANSWERS = (" no", " yes")  # the outcome 0 and 1
MAX_TOKENS = 4096
POINTS = 4  # saved points of one pass over the training stays
PICK = 4000  # stays of the Tune group that choose the saved point
SEEDS = (42, 43, 44)
DAY = re.compile(r"^Day \d+: ")
HERE = Path(__file__).resolve().parent


def sha(data: bytes | str) -> str:
    return hashlib.sha256(data.encode() if isinstance(data, str) else data).hexdigest()


def file_sha(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while block := fh.read(1 << 24):
            h.update(block)
    return h.hexdigest()


def folder_sha(folder: Path) -> str:
    """One hash for a folder's files (names and contents), except notes and the files that only resume a run."""
    files = sorted(p for p in Path(folder).rglob("*") if p.is_file() and p.suffix in (".safetensors", ".json", ".txt", ".jinja", ".model")
                   and ".cache" not in p.relative_to(folder).parts)
    if not files:
        raise SystemExit(f"{Path(folder).name}: no model files.")
    return sha("\n".join(f"{p.relative_to(folder).as_posix()} {file_sha(p)}" for p in files))


def prompt_hash() -> str:
    return sha(json.dumps([HEAD, TAIL, ANSWERS, MAX_TOKENS]))


def code_hash() -> str:
    """The code that writes, reads, trains and scores a stay. Line ends do not count."""
    files = [HERE.parent / "per_patient_agent" / "build_stays.py", *(HERE / n for n in ("reader_common.py", "build_texts.py", "train.py", "score.py"))]
    return sha("\n".join(sha(p.read_bytes().replace(b"\r\n", b"\n")) for p in files))


def answer_ids(tok) -> tuple[int, int]:
    ids = [tok.encode(a, add_special_tokens=False) for a in ANSWERS]
    if any(len(i) != 1 for i in ids) or ids[0] == ids[1]:
        raise SystemExit("yes and no are not single tokens of this model.")
    return ids[0][0], ids[1][0]


def encode(tok, text: str, max_tokens: int = MAX_TOKENS) -> tuple[list[int], int]:
    """``(token ids, how much was cut)``: 0 nothing, 1 the oldest days, 2 also the end of what was left. The question always stays whole."""
    enc = lambda s: tok.encode(s, add_special_tokens=False)  # noqa: E731
    head, tail = enc(HEAD), enc(TAIL)
    room = max_tokens - len(head) - len(tail)
    if room < 1:
        raise ValueError("no room for a stay")
    body = enc(text)
    if len(body) <= room:
        return head + body + tail, 0
    lines = text.split("\n")
    while len(body) > room and any(map(DAY.match, lines)):
        lines.pop(next(i for i, x in enumerate(lines) if DAY.match(x)))
        body = enc("\n".join(lines))
    return head + body[:room] + tail, 1 if len(body) <= room else 2


def batches(lengths: np.ndarray, budget: int, rng: np.random.Generator | None = None, group: int = 50) -> list[np.ndarray]:
    """Rows in batches of similar length, at most ``budget`` tokens each with padding. With ``rng`` in random order, else longest first."""
    lengths = np.asarray(lengths)
    order = np.argsort(-lengths, kind="stable") if rng is None else rng.permutation(len(lengths))
    step = len(order) if rng is None else max(1, group * budget // max(1, int(np.median(lengths))))
    out = []
    for s in range(0, len(order), step):
        part = order[s:s + step]
        part = part[np.argsort(-lengths[part], kind="stable")]
        i = 0
        while i < len(part):
            n = max(1, budget // int(lengths[part[i]]))
            out.append(part[i:i + n])
            i += n
    if rng is not None:
        out = [out[i] for i in rng.permutation(len(out))]
    return out


def read_jsonl(path: Path, limit: int = 0) -> list[dict]:
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            out.append(json.loads(line))
            if limit and len(out) >= limit:
                break
    return out


def logit(p):
    p = np.clip(np.asarray(p, float), 1e-6, 1 - 1e-6)
    return np.log(p / (1 - p))


def expit(z):
    return 1 / (1 + np.exp(-np.asarray(z, float)))
