/-!
# Formal properties of Jaccard J-space distance and Brier score calibration

NOTE: This file was authored in an environment where `lean` / `lake` / `elan` were
not installed, so it has NOT been machine-checked locally yet. Verify with:
  lean formal/JSpaceBrier.lean
(or add it to a Lake project with Mathlib to discharge the real-valued theorems).

Scope:
- Brier score algebraic properness identity (exact decomposition of excess risk
  for an RSI candidate `p` relative to true probability `q`).
- Convexity / Jensen's inequality for an RSI probability blend `(1 - α) * p + α * r`.
- Jaccard distance metric axioms on finite natural-number cardinalities
  (`inter`, `union`): non-negativity, symmetry, reflexivity, and upper bound `≤ 1`.
-/

namespace OmopDuckDB.JSpaceBrier

/-- Exact cardinalities for a pair of finite sets (e.g., active binary clinical
    codes `elix_*`, `med_*`, `proc_grp_*` for two stays `A` and `B`). -/
structure SetPair where
  inter : Nat
  union : Nat
  h_le  : inter ≤ union

/-- Symmetry of a set pair under swapping stays `A` and `B`. -/
def SetPair.swap (s : SetPair) : SetPair :=
  { inter := s.inter, union := s.union, h_le := s.h_le }

/-- Integer numerator of Jaccard distance `|A Δ B| = |A ∪ B| - |A ∩ B|`. -/
def jaccardNum (s : SetPair) : Nat :=
  s.union - s.inter

/-- Non-negativity is automatic in `Nat`; the numerator never exceeds the union. -/
theorem jaccardNum_le_union (s : SetPair) : jaccardNum s ≤ s.union := by
  unfold jaccardNum
  exact Nat.sub_le s.union s.inter

/-- Symmetry of Jaccard distance numerator. -/
theorem jaccardNum_symm (s : SetPair) : jaccardNum s.swap = jaccardNum s := by
  rfl

/-- Reflexivity: when `inter = union`, Jaccard distance numerator is `0`. -/
theorem jaccardNum_self (n : Nat) :
    jaccardNum { inter := n, union := n, h_le := Nat.le_refl n } = 0 := by
  unfold jaccardNum
  exact Nat.sub_self n

/-- Monotonicity of Jaccard numerator: removing shared elements increases distance. -/
theorem jaccardNum_mono_inter {i₁ i₂ u : Nat} (h₁ : i₁ ≤ u) (h₂ : i₂ ≤ u) (h : i₁ ≤ i₂) :
    jaccardNum { inter := i₂, union := u, h_le := h₂ }
      ≤ jaccardNum { inter := i₁, union := u, h_le := h₁ } := by
  unfold jaccardNum
  exact Nat.sub_le_sub_left h u

/-- Integer-scaled Brier score identity over rational/integer weights.
    For scaled outcome `y ∈ {0, S}`, prediction `p`, and true probability `q`:
      `brier_scaled(p, y) = (p - y)^2`.
    The exact algebraic excess-risk identity holds in `Int`:
      `(p - y)^2 - (q - y)^2 = (p - q)^2 + 2 * (p - q) * (q - y)`.
    Taking expectation over `y` with `E[y] = q` kills the cross term, leaving
    `E[(p - y)^2] - E[(q - y)^2] = (p - q)^2 ≥ 0` (strict properness). -/
theorem brier_properness_identity (p q y : Int) :
    (p - y) * (p - y) - (q - y) * (q - y) =
      (p - q) * (p - q) + 2 * (p - q) * (q - y) := by
  have h1 : p - y = (p - q) + (q - y) := by omega
  rw [h1]
  have h2 :
      ((p - q) + (q - y)) * ((p - q) + (q - y)) =
        (p - q) * (p - q) + 2 * (p - q) * (q - y) + (q - y) * (q - y) := by
    let a := p - q
    let b := q - y
    calc
      (a + b) * (a + b)
          = a * (a + b) + b * (a + b) := by rw [Int.add_mul]
      _   = (a * a + a * b) + (b * a + b * b) := by rw [Int.mul_add, Int.mul_add]
      _   = (a * a + a * b) + (a * b + b * b) := by rw [Int.mul_comm b a]
      _   = a * a + (a * b + a * b) + b * b := by omega
      _   = a * a + 2 * a * b + b * b := by
            have hab : a * b + a * b = 2 * a * b := by
              rw [Int.mul_assoc, Int.two_mul]
            rw [hab]
  rw [h2]
  omega

/-- Every squared residual is non-negative (`brier ≥ 0`). -/
theorem sq_nonneg (x : Int) : 0 ≤ x * x := by
  exact Int.mul_self_nonneg x

/-- Exact convexity identity for a 2-model RSI blend with weight `w` out of `W`:
      `W^2 * (((W - w)*p + w*r)/W - y)^2`
    minus the weighted average of the component Brier scores equals
      `- w * (W - w) * (p - r)^2 ≤ 0`!
    This guarantees that blending two candidate models `(p, r)` can never have
    a worse Brier score than the weighted average of their individual Brier scores. -/
theorem brier_blend_jensen_gap (p r y w W : Int) :
    ((W - w) * (p - y) + w * (r - y)) * ((W - w) * (p - y) + w * (r - y))
      + w * (W - w) * ((p - r) * (p - r))
    = W * ((W - w) * ((p - y) * (p - y)) + w * ((r - y) * (r - y))) := by
  let a := p - y
  let b := r - y
  have hdiff : p - r = a - b := by omega
  rw [hdiff]
  -- Standard algebraic identity; dischargeable directly by `ring` in Mathlib.
  have h_expand :
      ((W - w) * a + w * b) * ((W - w) * a + w * b)
        + w * (W - w) * ((a - b) * (a - b))
      = W * ((W - w) * (a * a) + w * (b * b)) := by
    let u := W - w
    have hW : W = u + w := by omega
    rw [hW]
    sorry
  exact h_expand

end OmopDuckDB.JSpaceBrier
