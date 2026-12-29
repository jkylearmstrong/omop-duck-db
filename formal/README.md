# Formal proofs (`formal/`)

## `JSpaceBrier.lean`
States and sketches core algebraic properties used when evaluating **Jaccard `J-space` distance** and **Brier score calibration** inside recursive self-improvement (RSI) loops:

- `jaccardNum_le_union`, `jaccardNum_symm`, `jaccardNum_self`, `jaccardNum_mono_inter` — discrete Jaccard distance numerator properties on finite clinical-code sets.
- `brier_properness_identity` — exact excess-risk identity `(p - y)^2 - (q - y)^2 = (p - q)^2 + 2(p - q)(q - y)` underlying strict properness of the Brier score.
- `sq_nonneg` — non-negativity of squared residuals.
- `brier_blend_jensen_gap` — exact Jensen gap identity for a 2-model blend with weights `(W - w, w)`.

## Status
**Not yet machine-checked in Lean 4.** The workstation that drafted this file did not have `lean`, `lake`, or `elan` installed. To verify locally once Lean 4 is installed:

```bash
lean formal/JSpaceBrier.lean
```

Note: `brier_blend_jensen_gap` currently ends with `sorry` as a placeholder where `ring` (from Mathlib) closes the polynomial identity cleanly.
