#!/usr/bin/env python3
"""Stay reader, step 3 (Spark, GPU, no network): one number per stay, the log odds of "yes" against "no". Sees texts without outcomes.

    python score.py --model /model --texts /texts --set tune --adapter /adapters/seed_42/point_1 --first 4000 --out /scores
    python score.py --model /model --texts /texts --set tune --out /scores                          the same model without fine-tuning
    python score.py --model /model --texts /texts --set check --frozen /scores/frozen.json --seed 42 --out /scores

The Check group needs ``--frozen`` (written by gate1.py): the prompt, the code, the base model and the adapter must have the frozen hashes, and
the adapter is the frozen one. Finished stays are skipped on a restart. Only totals are printed.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from reader_common import answer_ids, batches, code_hash, encode, folder_sha, prompt_hash, read_jsonl  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--model", required=True)
    ap.add_argument("--texts", required=True, type=Path)
    ap.add_argument("--set", required=True, choices=("tune", "check"))
    ap.add_argument("--adapters", type=Path, help="folder with seed_<n>/point_<k>")
    ap.add_argument("--seed", type=int)
    ap.add_argument("--point", type=int)
    ap.add_argument("--first", type=int, default=0, help="only the first stays of the file, which is in random order")
    ap.add_argument("--frozen", type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--batch-tokens", type=int, default=32768)
    ap.add_argument("--max-hours", type=float, default=12)
    ap.add_argument("--device", default="cuda", choices=("cuda", "cpu"))
    a = ap.parse_args(argv)
    if (a.seed is None) != (a.adapters is None):
        ap.error("--seed and --adapters go together")
    point = a.point
    if a.set == "check":
        if not a.frozen or a.seed is None or a.first or a.point:
            ap.error("the Check group needs --frozen, --adapters and --seed, and takes all stays and the frozen point")
        fz = json.loads(a.frozen.read_text(encoding="utf-8"))
        point = fz["seeds"][str(a.seed)]["point"]
        now = {"prompt_sha256": prompt_hash(), "code_sha256": code_hash(), "model_sha256": folder_sha(Path(a.model))}
        for k, v in now.items():
            if fz[k] != v:
                raise SystemExit(f"{k}: not the frozen one. Nothing was scored.")
        if folder_sha(a.adapters / f"seed_{a.seed}" / f"point_{point}") != fz["seeds"][str(a.seed)]["adapter_sha256"]:
            raise SystemExit("the adapter is not the frozen one. Nothing was scored.")
    elif a.seed is not None and not point:
        ap.error("--point is missing")
    import torch
    from train import load_base, yes_no_logits

    tag = "untrained" if a.seed is None else f"seed_{a.seed}_point_{point}"
    a.out.mkdir(parents=True, exist_ok=True)
    f = a.out / f"{a.set}_{tag}.jsonl"
    done = {s["stay"] for s in read_jsonl(f)} if f.exists() else set()
    stays = read_jsonl(a.texts / f"{a.set}.jsonl", a.first)
    left = [s for s in stays if s["stay"] not in done]
    if not left:
        print(f"{a.set}, {tag}: all {len(stays):,} stays are scored")
        return 0
    tok, model = load_base(a.model, a.device)
    if a.seed is not None:
        from peft import PeftModel

        model = PeftModel.from_pretrained(model, a.adapters / f"seed_{a.seed}" / f"point_{point}").merge_and_unload()
    model.eval()
    words = answer_ids(tok)
    pad = tok.pad_token_id if tok.pad_token_id is not None else tok.eos_token_id
    enc = [encode(tok, s["text"]) for s in left]
    n = np.array([len(e[0]) for e in enc])
    t0, scored, stopped = time.time(), 0, False
    with open(f, "a", encoding="utf-8") as fh, torch.inference_mode():
        for b in batches(n, a.batch_tokens):
            z = yes_no_logits(model, [enc[i][0] for i in b], words, pad, a.device).double().cpu().numpy()
            if not np.isfinite(z).all():
                raise SystemExit("a score is not a number. Stopped.")
            for i, (no, yes) in zip(b, z):
                fh.write(json.dumps({"stay": left[i]["stay"], "z": float(yes - no)}) + "\n")
            fh.flush()
            scored += len(b)
            if time.time() - t0 > a.max_hours * 3600:
                stopped = scored < len(left)
                break
    sec = time.time() - t0
    cut = np.array([e[1] for e in enc])
    print(f"{a.set}, {tag}: {scored:,} stays scored, {len(left) - scored:,} left; {sec / 60:.1f} minutes, {1000 * sec / 60 / scored:.1f} minutes per 1,000 stays, "
          f"{n.mean() * len(left) / max(sec, 1e-9) if not stopped else float('nan'):.0f} tokens a second; {100 * (cut > 0).mean():.1f}% lost their oldest days")
    if stopped:
        print("STOPPED at the time limit; the same command goes on where it ended")
    return 2 if stopped else 0


if __name__ == "__main__":
    raise SystemExit(main())
