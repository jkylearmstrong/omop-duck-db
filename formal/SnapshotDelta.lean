/-!
# Snapshots of a patient record: small proofs (experimental)

Checked with stock Lean 4 (the version in `lean-toolchain`), without Mathlib: `lean SnapshotDelta.lean` prints nothing when every proof holds.

**What this is about.** A small model of the rules in `python/omop_etl/snapshot_delta.py`: a record has a person, a concept and a whole-number day,
and a snapshot at `t` keeps the records dated on or before `t`. The proofs are about this model. They say nothing about whether the SQL follows the
model (`tests/test_snapshot_delta.py` compares the two on made-up rows), whether the dates in a database are right, or whether a record dated on or
before `t` was already entered at `t`.

Each theorem says how much it shows. Some show very little, and say so.
-/

namespace OmopDuckDB

/-- A record with a whole-number day. -/
structure Record where
  personId  : Nat
  conceptId : Nat
  eventTime : Int
  deriving DecidableEq, Repr

/-- The whole history at `t`: records dated on or before `t`. -/
def visibleAt (t : Int) (db : List Record) : List Record :=
  db.filter (fun r => decide (r.eventTime ≤ t))

/-- The history at `t` with a lookback of `w` days: dated on or before `t`, and after `t - w`. -/
def visibleWithin (w t : Int) (db : List Record) : List Record :=
  db.filter (fun r => decide (t - w < r.eventTime ∧ r.eventTime ≤ t))

/-- The concept occurs in a list of records. -/
def hasConcept (c : Nat) (rs : List Record) : Prop := ∃ r ∈ rs, r.conceptId = c

/-! ## No later record gets in -/

/-- Equal snapshots give equal features. **Shows almost nothing**: any function gives equal results for equal inputs. It assumes that the feature
reads the snapshot and nothing else, which is the part that has to be checked in the code. -/
theorem same_snapshot_same_feature {α : Type} (f : List Record → α) (t : Int) (db₁ db₂ : List Record)
    (h : visibleAt t db₁ = visibleAt t db₂) : f (visibleAt t db₁) = f (visibleAt t db₂) := by
  rw [h]

/-- Any number of records dated after `t`, put anywhere in the data, leave the snapshot at `t` as it was. This is the real no-leakage statement of the
model. -/
theorem later_records_change_nothing (t : Int) (before later after : List Record) (h : ∀ r ∈ later, t < r.eventTime) :
    visibleAt t (before ++ later ++ after) = visibleAt t (before ++ after) := by
  have hnone : later.filter (fun r => decide (r.eventTime ≤ t)) = [] := by
    rw [List.filter_eq_nil_iff]
    intro r hr
    have := h r hr
    simp only [decide_eq_true_eq]
    omega
  simp [visibleAt, List.filter_append, hnone]

/-- The same with a lookback. -/
theorem later_records_change_nothing_within (w t : Int) (before later after : List Record) (h : ∀ r ∈ later, t < r.eventTime) :
    visibleWithin w t (before ++ later ++ after) = visibleWithin w t (before ++ after) := by
  have hnone : later.filter (fun r => decide (t - w < r.eventTime ∧ r.eventTime ≤ t)) = [] := by
    rw [List.filter_eq_nil_iff]
    intro r hr
    have := h r hr
    simp only [decide_eq_true_eq]
    omega
  unfold visibleWithin
  rw [List.filter_append, List.filter_append, hnone, List.append_nil, List.filter_append]

/-! ## When a concept can be dropped -/

/-- Without a lookback a concept in the snapshot at `t₀` is still there at any later `t₁`: `DROPPED` cannot happen. -/
theorem no_drop_without_lookback (c : Nat) (t₀ t₁ : Int) (db : List Record) (ht : t₀ ≤ t₁) (h : hasConcept c (visibleAt t₀ db)) :
    hasConcept c (visibleAt t₁ db) := by
  obtain ⟨r, hr, hc⟩ := h
  simp only [visibleAt, List.mem_filter, decide_eq_true_eq] at hr
  refine ⟨r, ?_, hc⟩
  simp only [visibleAt, List.mem_filter, decide_eq_true_eq]
  exact ⟨hr.1, by omega⟩

/-- With a lookback it can happen: one record of day 0, a lookback of 30 days, snapshots at days 0 and 30. -/
theorem drop_with_lookback : ∃ (db : List Record) (c : Nat),
    hasConcept c (visibleWithin 30 0 db) ∧ ¬ hasConcept c (visibleWithin 30 30 db) := by
  refine ⟨[⟨1, 7, 0⟩], 7, ⟨⟨1, 7, 0⟩, by decide, rfl⟩, ?_⟩
  rintro ⟨r, hr, _⟩
  have hempty : visibleWithin 30 30 [⟨1, 7, 0⟩] = [] := by decide
  rw [hempty] at hr
  exact absurd hr List.not_mem_nil

/-! ## Differences of numbers

Exact whole numbers (or numbers scaled to whole numbers). The package subtracts floating-point numbers, for which the sum rule holds only up to
rounding. -/

def numDelta (x₀ x₁ : Int) : Int := x₁ - x₀

theorem numDelta_self (x : Int) : numDelta x x = 0 := by
  unfold numDelta; omega

/-- The change from `t₀` to `t₂` is the sum of the changes over `t₁`, when the number is there at all three times. -/
theorem numDelta_add (x₀ x₁ x₂ : Int) : numDelta x₀ x₂ = numDelta x₀ x₁ + numDelta x₁ x₂ := by
  unfold numDelta; omega

/-! ## Rollup to ancestors -/

/-- The concepts in `A` together with everything above them, for any relation `above`. -/
def closure (above : Nat → Nat → Prop) (A : Nat → Prop) (c : Nat) : Prop := A c ∨ ∃ d, A d ∧ above c d

/-- More concepts before the rollup never give fewer after it. Holds for any relation, so it says nothing about `concept_ancestor` being right. -/
theorem closure_monotone (above : Nat → Nat → Prop) (A B : Nat → Prop) (h : ∀ c, A c → B c) : ∀ c, closure above A c → closure above B c := by
  intro c hc
  cases hc with
  | inl ha => exact Or.inl (h c ha)
  | inr hd => exact let ⟨d, hd, hab⟩ := hd; Or.inr ⟨d, h d hd, hab⟩

/-! ## Small counts

Arithmetic only. Neither theorem shows that a table is safe to share. -/

/-- A group of at least `k` stays at least `k` when another group is added. -/
theorem sum_ge_of_part_ge (k c₁ c₂ : Nat) (h : k ≤ c₁) : k ≤ c₁ + c₂ := by omega

/-- If the total is below `k`, so are both parts. This is **not** a check of complementary suppression: see `hidden_part_from_total`. -/
theorem parts_lt_of_sum_lt (k c₁ c₂ : Nat) (h : c₁ + c₂ < k) : c₁ < k ∧ c₂ < k := by omega

/-- Why complementary suppression is needed: a single hidden part follows from the total and the other part. -/
theorem hidden_part_from_total (total shown hidden : Nat) (h : total = shown + hidden) : hidden = total - shown := by omega

/-! ## AUROC and rescaled scores -/

/-- One pair of a case and a control: 2 when the case scores higher, 1 for a tie, 0 otherwise. -/
def pairPoints (case control : Int) : Nat := if control < case then 2 else if case = control then 1 else 0

/-- Points over all pairs. AUROC is this number divided by twice the number of pairs. -/
def aurocPoints (cases controls : List Int) : Nat :=
  (cases.map (fun a => (controls.map (fun b => pairPoints a b)).sum)).sum

theorem pairPoints_map (g : Int → Int) (hg : ∀ a b : Int, a < b → g a < g b) (a b : Int) : pairPoints (g a) (g b) = pairPoints a b := by
  have hab := hg a b
  have hba := hg b a
  unfold pairPoints
  rcases Int.lt_trichotomy a b with h | h | h
  · have := hab h
    repeat' split
    all_goals omega
  · subst h; simp
  · have := hba h
    repeat' split
    all_goals omega

/-- A strictly increasing rescaling leaves AUROC as it was, ties included. The scores are whole numbers here: that temperature scaling is strictly
increasing on real numbers is not proved, and rounding in a computer can turn close scores into ties. -/
theorem auroc_unchanged (g : Int → Int) (hg : ∀ a b : Int, a < b → g a < g b) (cases controls : List Int) :
    aurocPoints (cases.map g) (controls.map g) = aurocPoints cases controls := by
  simp [aurocPoints, List.map_map, Function.comp_def, pairPoints_map g hg]

end OmopDuckDB
