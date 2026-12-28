#!/usr/bin/env python3
"""Stay reader, step 2 (Spark, GPU, no network): fine-tunes a LoRA adapter for one seed. Sees the Fit group only.

    python train.py --model /model --fit /fit --seed 42 --out /adapters            one pass, four saved points; a restart goes on from the last one
    python train.py --model /model --fit /fit --seed 42 --out /smoke --smoke 200   measures speed and memory, keeps nothing

The model reads one stay and the question; the loss is the cross-entropy between "yes" and "no" as the next word, without class weights.
Adapters can repeat training text: they are patient data. Only totals are printed.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from reader_common import POINTS, SEEDS, answer_ids, batches, code_hash, encode, prompt_hash, read_jsonl  # noqa: E402

LORA = dict(r=16, lora_alpha=32, lora_dropout=0.05, target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"])
LR, WARMUP, STEP_STAYS = 1e-4, 0.03, 32


def load_base(path: str, device: str):
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    tok = AutoTokenizer.from_pretrained(path, local_files_only=True)
    kind = torch.bfloat16 if device == "cuda" else torch.float32
    model = AutoModelForCausalLM.from_pretrained(path, local_files_only=True, dtype=kind, attn_implementation="sdpa").to(device)
    model.config.use_cache = False
    return tok, model


def yes_no_logits(causal, ids: list[list[int]], words: tuple[int, int], pad: int, device: str):
    """Two numbers per stay, for "no" and "yes" as the word after the last token. ``causal`` is the model with its output layer."""
    import torch

    n = torch.tensor([len(i) for i in ids], device=device)
    x = torch.full((len(ids), int(n.max())), pad, dtype=torch.long)
    for k, i in enumerate(ids):
        x[k, :len(i)] = torch.tensor(i)
    x = x.to(device)
    mask = (torch.arange(x.shape[1], device=device)[None] < n[:, None]).long()
    h = causal.model(input_ids=x, attention_mask=mask, use_cache=False).last_hidden_state
    return causal.lm_head(h[torch.arange(len(ids), device=device), n - 1])[:, list(words)].float()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--model", required=True)
    ap.add_argument("--fit", required=True, type=Path)
    ap.add_argument("--seed", type=int, required=True, choices=SEEDS)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--smoke", type=int, default=0, metavar="STAYS")
    ap.add_argument("--batch-tokens", type=int, default=16384)
    ap.add_argument("--max-hours", type=float, default=30)
    ap.add_argument("--device", default="cuda", choices=("cuda", "cpu"))
    a = ap.parse_args(argv)
    import torch
    from peft import LoraConfig, get_peft_model, set_peft_model_state_dict
    from safetensors.torch import load_file

    t0 = time.time()
    torch.manual_seed(a.seed)
    chosen = set(json.loads((a.fit / f"seed_{a.seed}.json").read_text(encoding="utf-8")))
    stays = [s for s in read_jsonl(a.fit / "fit.jsonl") if s["stay"] in chosen]
    if len(stays) != len(chosen):
        raise SystemExit("the training file does not hold all stays of this seed.")
    total = len(stays)
    if a.smoke:
        stays = stays[:a.smoke]
    tok, base = load_base(a.model, a.device)
    words = answer_ids(tok)
    pad = tok.pad_token_id if tok.pad_token_id is not None else tok.eos_token_id
    enc = [encode(tok, s["text"]) for s in stays]
    ids, cut = [e[0] for e in enc], np.array([e[1] for e in enc])
    y = np.array([s["y"] for s in stays])
    n = np.array([len(i) for i in ids])
    print(f"seed {a.seed}: {len(ids):,} stays, {100 * y.mean():.1f}% readmitted; tokens median {np.median(n):.0f}, 95% below {np.percentile(n, 95):.0f}; "
          f"{100 * (cut > 0).mean():.1f}% lost their oldest days, {100 * (cut == 2).mean():.2f}% more", flush=True)
    model = get_peft_model(base, LoraConfig(task_type="CAUSAL_LM", **LORA))
    model.enable_input_require_grads()
    base.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
    model.train()
    params = [p for p in model.parameters() if p.requires_grad]
    for p in params:
        p.data = p.data.float()  # adapters in full precision, the frozen model in bf16
    # the order depends on the seed only, so a restart goes on with the same steps
    todo = batches(n, a.batch_tokens, np.random.default_rng([a.seed, 1]))
    steps, now = [], []
    for b in todo:
        now.append(b)
        if sum(map(len, now)) >= STEP_STAYS:
            steps.append(now)
            now = []
    if now:
        steps.append(now)
    ends = {math.ceil(len(steps) * (k + 1) / POINTS): k + 1 for k in range(POINTS)}
    opt = torch.optim.AdamW(params, lr=LR, weight_decay=0.0)
    warm = max(1, round(WARMUP * len(steps)))
    rate = lambda s: min((s + 1) / warm, 0.5 * (1 + math.cos(math.pi * max(0, s - warm) / max(1, len(steps) - warm))))  # noqa: E731
    out, first = a.out / f"seed_{a.seed}", 0
    what = {"prompt_sha256": prompt_hash(), "code_sha256": code_hash(), "seed": a.seed, "steps": len(steps), "batch_tokens": a.batch_tokens}
    if not a.smoke:
        out.mkdir(parents=True, exist_ok=True)
        done = [k for k in range(1, POINTS + 1) if (out / f"point_{k}" / "done.json").exists()]
        if done:
            last = out / f"point_{done[-1]}"
            old = json.loads((last / "done.json").read_text(encoding="utf-8"))
            if any(old[k] != v for k, v in what.items()):
                raise SystemExit("the saved points belong to other code or settings. Use a new folder.")
            if done[-1] == POINTS:
                print("this seed is finished")
                return 0
            set_peft_model_state_dict(model, load_file(last / "adapter_model.safetensors"))
            opt.load_state_dict(torch.load(last / "optimizer.pt", map_location=a.device, weights_only=True))
            first = old["step"]
            print(f"goes on after saved point {done[-1]}")
    causal = model.get_base_model()
    t1, seen, loss_sum, loss_n = time.time(), 0, 0.0, 0
    for s in range(first, len(steps)):
        m = sum(map(len, steps[s]))
        torch.manual_seed(a.seed * 1_000_003 + s)  # dropout, the same after a restart
        for g in opt.param_groups:
            g["lr"] = LR * rate(s)
        for b in steps[s]:
            z = yes_no_logits(causal, [ids[i] for i in b], words, pad, a.device)
            loss = torch.nn.functional.cross_entropy(z, torch.tensor(y[b], device=a.device), reduction="sum")
            if not torch.isfinite(loss):
                raise SystemExit("the loss is not a number. Stopped.")
            (loss / m).backward()
            loss_sum, loss_n, seen = loss_sum + float(loss.detach()), loss_n + len(b), seen + int(n[b].sum())
        torch.nn.utils.clip_grad_norm_(params, 1.0)
        opt.step()
        opt.zero_grad(set_to_none=True)
        hours = (time.time() - t1) / 3600
        k = ends.get(s + 1)
        if k and not a.smoke:
            folder = out / f"point_{k}"
            model.save_pretrained(folder)
            torch.save(opt.state_dict(), folder / "optimizer.pt")
            (folder / "done.json").write_text(json.dumps({**what, "step": s + 1}), encoding="utf-8")
            (out / f"point_{k - 1}" / "optimizer.pt").unlink(missing_ok=True)  # only the last one is needed
        if k or (s + 1) % 100 == 0:
            print(f"step {s + 1} of {len(steps)}: loss {loss_sum / loss_n:.4f}, {seen / (time.time() - t1):.0f} tokens a second, "
                  f"{hours * (len(steps) - s - 1) / (s + 1 - first):.1f} h left" + (f", point {k} saved" if k and not a.smoke else ""), flush=True)
            loss_sum, loss_n = 0.0, 0
        if hours > a.max_hours and not (k == POINTS):
            print("STOPPED at the time limit; the same command goes on from the last saved point")
            return 2
    sec = time.time() - t1
    if a.device == "cuda":
        print(f"most GPU memory used: {torch.cuda.max_memory_allocated() / 2**30:.0f} GiB")
    if a.smoke:
        speed = n.sum() / sec
        print(f"SMOKE: {speed:.0f} training tokens a second; one seed of {total:,} stays needs about {n.mean() * total / speed / 3600:.1f} h, {len(SEEDS)} seeds {len(SEEDS) * n.mean() * total / speed / 3600:.1f} h")
    print(f"finished in {(time.time() - t0) / 60:.0f} minutes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
