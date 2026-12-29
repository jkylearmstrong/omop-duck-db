/-!
# The distance between two patients (experimental)

Checked with stock Lean 4 (the version in `lean-toolchain`), without Mathlib: `lean PatientDistance.lean` prints nothing when every proof holds.

A patient at a time is a vector: one whole number per coordinate, for example "HbA1c was recorded", "days since the last HbA1c", "its number in %",
age, sex. Numbers are scaled to whole numbers. The proofs are about this model, **not about the Python code** (`omop_etl.patient_distance`, tested on
made-up patients), which uses floating-point numbers, so there the laws hold up to rounding.

The last part holds what is **false or cannot be proved**, with counterexamples.
-/

namespace PatientDistance

/-- A vector: a whole number for every coordinate. -/
abbrev Vec := Nat → Int

/-- The weighted sum of the differences over the coordinates `ks`. -/
def dist (w : Nat → Nat) (ks : List Nat) (v₁ v₂ : Vec) : Nat := (ks.map (fun k => w k * (v₁ k - v₂ k).natAbs)).sum

/-! ## It is a distance, for records and for risks alike

The distance in the records takes the coordinates of the record; the distance in the risks takes one coordinate per model. -/

theorem dist_self (w : Nat → Nat) (ks : List Nat) (v : Vec) : dist w ks v v = 0 := by
  induction ks with
  | nil => rfl
  | cons k ks ih => simp_all [dist]

theorem dist_symm (w : Nat → Nat) (ks : List Nat) (v₁ v₂ : Vec) : dist w ks v₁ v₂ = dist w ks v₂ v₁ := by
  have (k : Nat) : (v₁ k - v₂ k).natAbs = (v₂ k - v₁ k).natAbs := by omega
  simp only [dist, this]

/-- A detour is never shorter. -/
theorem dist_triangle (w : Nat → Nat) (ks : List Nat) (v₁ v₂ v₃ : Vec) : dist w ks v₁ v₃ ≤ dist w ks v₁ v₂ + dist w ks v₂ v₃ := by
  induction ks with
  | nil => simp [dist]
  | cons k ks ih =>
    simp only [dist, List.map_cons, List.sum_cons] at ih ⊢
    have h : (v₁ k - v₃ k).natAbs ≤ (v₁ k - v₂ k).natAbs + (v₂ k - v₃ k).natAbs := by omega
    have := Nat.mul_le_mul_left (w k) h
    rw [Nat.mul_add] at this
    omega

/-- With positive weights, the distance is zero exactly when the vectors agree on every coordinate. -/
theorem dist_zero_iff (w : Nat → Nat) (ks : List Nat) (hw : ∀ k ∈ ks, 0 < w k) (v₁ v₂ : Vec) :
    dist w ks v₁ v₂ = 0 ↔ ∀ k ∈ ks, v₁ k = v₂ k := by
  induction ks with
  | nil => simp [dist]
  | cons k ks ih =>
    have ih := ih (fun j hj => hw j (List.mem_cons_of_mem _ hj))
    have hk := hw k List.mem_cons_self
    simp only [dist, List.map_cons, List.sum_cons, Nat.add_eq_zero_iff, Nat.mul_eq_zero, List.mem_cons, forall_eq_or_imp] at ih ⊢
    rw [ih]
    constructor
    · rintro ⟨h | h, hr⟩
      · omega
      · exact ⟨by omega, hr⟩
    · rintro ⟨h, hr⟩
      exact ⟨Or.inr (by omega), hr⟩

/-- Two patients who differ in one coordinate only, for example sex, are exactly its weight times the difference apart. -/
theorem dist_one_coordinate (w : Nat → Nat) (ks : List Nat) (hn : ks.Nodup) (j : Nat) (hj : j ∈ ks) (v₁ v₂ : Vec) (h : ∀ k ∈ ks, k ≠ j → v₁ k = v₂ k) :
    dist w ks v₁ v₂ = w j * (v₁ j - v₂ j).natAbs := by
  induction ks with
  | nil => simp at hj
  | cons k ks ih =>
    have ⟨hk, hn'⟩ := List.nodup_cons.mp hn
    simp only [dist, List.map_cons, List.sum_cons]
    by_cases hkj : k = j
    · subst hkj
      have : (ks.map (fun i => w i * (v₁ i - v₂ i).natAbs)).sum = 0 := by
        have hz : ∀ i ∈ ks, v₁ i = v₂ i := fun i hi => h i (List.mem_cons_of_mem _ hi) (fun e => hk (e ▸ hi))
        clear ih h hn hn' hk hj
        induction ks with
        | nil => rfl
        | cons a as iha =>
          simp only [List.map_cons, List.sum_cons]
          rw [iha (fun i hi => hz i (List.mem_cons_of_mem _ hi)), hz a List.mem_cons_self]
          simp
      omega
    · have hj' : j ∈ ks := by
        rcases List.mem_cons.mp hj with e | e
        · exact absurd e.symm hkj
        · exact e
      have := ih hn' hj' (fun i hi => h i (List.mem_cons_of_mem _ hi))
      simp only [dist] at this
      rw [this, h k List.mem_cons_self hkj]
      simp

/-! ## The difference is the snapshot delta -/

/-- The step from one vector to the other. -/
def delta (v₁ v₂ : Vec) : Vec := fun k => v₂ k - v₁ k

/-- The distance depends on the step only, not on where it starts. -/
theorem dist_from_delta (w : Nat → Nat) (ks : List Nat) (v₁ v₂ : Vec) : dist w ks v₁ v₂ = dist w ks (fun _ => 0) (delta v₁ v₂) := by
  have (k : Nat) : (v₁ k - v₂ k).natAbs = (0 - (v₂ k - v₁ k)).natAbs := by omega
  simp only [dist, delta, this]

/-- Steps add up: from `v₁` to `v₃` is from `v₁` to `v₂` and on to `v₃`. -/
theorem delta_add (v₁ v₂ v₃ : Vec) (k : Nat) : delta v₁ v₃ k = delta v₁ v₂ k + delta v₂ v₃ k := by
  simp only [delta]; omega

/-! ## Records and risks together -/

/-- The risks of the models at a vector. A model is any fixed function of the vector. -/
def risks (models : Nat → Vec → Int) (v : Vec) : Vec := fun m => models m v

/-- The two distances in one, with weight `l` on the risks. `l = 0` is the distance in the records alone. -/
def both (w u : Nat → Nat) (ks ms : List Nat) (l : Nat) (models : Nat → Vec → Int) (v₁ v₂ : Vec) : Nat :=
  dist w ks v₁ v₂ + l * dist u ms (risks models v₁) (risks models v₂)

theorem both_symm (w u : Nat → Nat) (ks ms : List Nat) (l : Nat) (models : Nat → Vec → Int) (v₁ v₂ : Vec) :
    both w u ks ms l models v₁ v₂ = both w u ks ms l models v₂ v₁ := by
  simp only [both, dist_symm w ks v₁ v₂, dist_symm u ms (risks models v₁)]

theorem both_triangle (w u : Nat → Nat) (ks ms : List Nat) (l : Nat) (models : Nat → Vec → Int) (v₁ v₂ v₃ : Vec) :
    both w u ks ms l models v₁ v₃ ≤ both w u ks ms l models v₁ v₂ + both w u ks ms l models v₂ v₃ := by
  have h₁ := dist_triangle w ks v₁ v₂ v₃
  have h₂ := Nat.mul_le_mul_left l (dist_triangle u ms (risks models v₁) (risks models v₂) (risks models v₃))
  rw [Nat.mul_add] at h₂
  simp only [both]
  omega

/-- Patients with the same record get the same risk from every model that reads only these coordinates. -/
theorem same_record_same_risks (w u : Nat → Nat) (ks ms : List Nat) (hw : ∀ k ∈ ks, 0 < w k) (models : Nat → Vec → Int)
    (hr : ∀ m, ∀ a b : Vec, (∀ k ∈ ks, a k = b k) → models m a = models m b) (v₁ v₂ : Vec) (h : dist w ks v₁ v₂ = 0) :
    dist u ms (risks models v₁) (risks models v₂) = 0 := by
  have hv := (dist_zero_iff w ks hw v₁ v₂).mp h
  have : risks models v₁ = risks models v₂ := funext (fun m => hr m v₁ v₂ hv)
  rw [this, dist_self]

/-- So adding the risks to the distance never separates patients that the records do not separate already. -/
theorem both_zero_iff (w u : Nat → Nat) (ks ms : List Nat) (l : Nat) (hw : ∀ k ∈ ks, 0 < w k) (models : Nat → Vec → Int)
    (hr : ∀ m, ∀ a b : Vec, (∀ k ∈ ks, a k = b k) → models m a = models m b) (v₁ v₂ : Vec) :
    both w u ks ms l models v₁ v₂ = 0 ↔ dist w ks v₁ v₂ = 0 := by
  constructor
  · intro h; simp only [both] at h; omega
  · intro h; simp [both, h, same_record_same_risks w u ks ms hw models hr v₁ v₂ h]

/-! ## How far a risk can move -/

/-- A weighted sum of the coordinates, like the log odds of a logistic regression. -/
def linear (a : Nat → Int) (ks : List Nat) (v : Vec) : Int := (ks.map (fun k => a k * v k)).sum

/-- For a weighted sum there is a bound: when no coefficient is more than `C` times its weight, the sum moves at most `C` times the distance. For a
logistic regression this is about the log odds. -/
theorem linear_moves_at_most (w : Nat → Nat) (a : Nat → Int) (ks : List Nat) (C : Nat) (hC : ∀ k ∈ ks, (a k).natAbs ≤ C * w k) (v₁ v₂ : Vec) :
    (linear a ks v₁ - linear a ks v₂).natAbs ≤ C * dist w ks v₁ v₂ := by
  induction ks with
  | nil => simp [linear, dist]
  | cons k ks ih =>
    have ih := ih (fun j hj => hC j (List.mem_cons_of_mem _ hj))
    have hk := Nat.mul_le_mul_right (v₁ k - v₂ k).natAbs (hC k List.mem_cons_self)
    rw [← Int.natAbs_mul, Int.mul_sub, Nat.mul_assoc] at hk
    simp only [linear, dist, List.map_cons, List.sum_cons, Nat.mul_add] at ih ⊢
    omega

/-! ## The Brier score

Stays with the same vector get the same risk, here `r / S`. Let `n` of them have `k` readmissions. The squared errors, times `S²`, add up to
`k (S - r)² + (n - k) r²`. -/

def squaredErrors (S r : Int) (outcomes : List Bool) : Int := (outcomes.map (fun y => ((if y then S else 0) - r) ^ 2)).sum

theorem squaredErrors_eq (S r : Int) (outcomes : List Bool) :
    squaredErrors S r outcomes = outcomes.count true * (S - r) ^ 2 + outcomes.count false * r ^ 2 := by
  induction outcomes with
  | nil => simp [squaredErrors]
  | cons y ys ih => cases y <;> simp [squaredErrors] at ih ⊢ <;> grind

/-- **The split.** Divided by `n² S²` this reads: Brier score = `q (1 - q)` + `(r/S - q)²`, with `q` the share readmitted. The first part comes from the
data and holds for every model; the second is the model's own. -/
theorem brier_split (S r : Int) (outcomes : List Bool) :
    let k : Int := outcomes.count true
    let n : Int := outcomes.count true + outcomes.count false
    n * squaredErrors S r outcomes = S ^ 2 * (k * (n - k)) + (n * r - S * k) ^ 2 := by
  intro k n
  rw [squaredErrors_eq]
  grind

theorem sq_nonneg (x : Int) : 0 ≤ x ^ 2 := by
  rw [Int.pow_succ, Int.pow_one]
  rcases Int.le_total 0 x with h | h
  · exact Int.mul_nonneg h h
  · exact Int.mul_nonneg_of_nonpos_of_nonpos h h

/-- No risk gets a group of look-alike stays below the first part. -/
theorem brier_floor (S r : Int) (outcomes : List Bool) :
    let k : Int := outcomes.count true
    let n : Int := outcomes.count true + outcomes.count false
    S ^ 2 * (k * (n - k)) ≤ n * squaredErrors S r outcomes := by
  intro k n
  have h := brier_split S r outcomes
  simp only at h
  have : 0 ≤ (n * r - S * k) ^ 2 := by
    rw [Int.pow_succ, Int.pow_one]
    rcases Int.le_total 0 (n * r - S * k) with h' | h'
    · exact Int.mul_nonneg h' h'
    · exact Int.mul_nonneg_of_nonpos_of_nonpos h' h'
  have h2 : n * squaredErrors S r outcomes = S ^ 2 * (k * (n - k)) + (n * r - S * k) ^ 2 := h
  rw [h2]
  exact Int.le_add_of_nonneg_right this

/-! ### The integrated Brier score

The same question for every day `t`: readmitted by day `t` or not. The score adds up the days. This is about stays followed to the last day; with weights
for patients who leave the data early, the split holds only on average, and that is not proved here. -/

/-- How a stay's follow-up ends: a readmission on a day, a death before any readmission, or neither. -/
inductive Ending where
  | readmitted (day : Nat)
  | died (day : Nat)
  | neither

/-- The outcome of day `t`. A patient who died first is not readmitted, on that day and later. -/
def backBy (t : Nat) : Ending → Bool
  | .readmitted day => decide (day ≤ t)
  | .died _ => false
  | .neither => false

/-- Once readmitted by a day, readmitted by every later day. -/
theorem backBy_stays {t u : Nat} (h : t ≤ u) (e : Ending) (ht : backBy t e = true) : backBy u e = true := by
  cases e <;> simp [backBy] at ht ⊢
  omega

/-- What stays with the same vector add on day `t` when the model gives them the risk `r t / S`. -/
def dayErrors (S : Int) (r : Nat → Int) (stays : List Ending) (t : Nat) : Int := squaredErrors S (r t) (stays.map (backBy t))

/-- The part from the data: `S² k (n - k)` with `k` of `n` readmitted by day `t`. -/
def dayFloor (S : Int) (stays : List Ending) (t : Nat) : Int :=
  S ^ 2 * (((stays.map (backBy t)).count true : Int) * (((stays.map (backBy t)).count true + (stays.map (backBy t)).count false : Int) - (stays.map (backBy t)).count true))

/-- The part from the model on day `t`: 0 exactly for the true share of that day. -/
def dayModel (S : Int) (r : Nat → Int) (stays : List Ending) (t : Nat) : Int :=
  (((stays.map (backBy t)).count true + (stays.map (backBy t)).count false : Int) * r t - S * (stays.map (backBy t)).count true) ^ 2

theorem count_both (l : List Bool) : l.count true + l.count false = l.length := by
  induction l with
  | nil => rfl
  | cons b l ih => cases b <;> simp <;> omega

/-- **The split holds for the integrated score:** over any days, it is a floor from the data plus the model's own part. -/
theorem integrated_split (S : Int) (r : Nat → Int) (stays : List Ending) (days : List Nat) :
    stays.length * (days.map (dayErrors S r stays)).sum = (days.map (dayFloor S stays)).sum + (days.map (dayModel S r stays)).sum := by
  induction days with
  | nil => simp
  | cons t ts ih =>
    have h := brier_split S (r t) (stays.map (backBy t))
    have hn := count_both (stays.map (backBy t))
    simp only [List.length_map] at hn
    have hn' : ((stays.map (backBy t)).count true : Int) + (stays.map (backBy t)).count false = stays.length := by exact_mod_cast hn
    simp only at h
    rw [hn'] at h
    simp only [List.map_cons, List.sum_cons, dayErrors, dayFloor, dayModel, hn'] at ih ⊢
    grind

/-- So no curve gets look-alike stays below the floor added over the days. -/
theorem integrated_floor (S : Int) (r : Nat → Int) (stays : List Ending) (days : List Nat) :
    (days.map (dayFloor S stays)).sum ≤ stays.length * (days.map (dayErrors S r stays)).sum := by
  rw [integrated_split]
  have : 0 ≤ (days.map (dayModel S r stays)).sum := by
    induction days with
    | nil => simp
    | cons t ts ih =>
      simp only [List.map_cons, List.sum_cons]
      exact Int.add_nonneg (sq_nonneg _) ih
  omega

/-! ### A blend of two models

For every stay `p` and `r` are the risks of two models and `y` the outcome, all times `S`. The blend is `(u p + w r) / (u + w)`. -/

/-- One stay: the risk of each model and the outcome. -/
structure Judged where
  p : Int
  r : Int
  y : Int

/-- The squared errors of a risk, added up. -/
def total (error : Judged → Int) (stays : List Judged) : Int := (stays.map (fun s => error s ^ 2)).sum

/-- **The blend.** Divided by `(u + w)²`: Brier of the blend + `u w / (u + w)²` times the mean squared difference between the models = the weighted average
of their two Brier scores. So the gain over that average is known without any outcome. -/
theorem blend_split (u w : Int) (stays : List Judged) :
    total (fun s => (u * s.p + w * s.r) - (u + w) * s.y) stays + u * w * total (fun s => s.p - s.r) stays
      = (u + w) * (u * total (fun s => s.p - s.y) stays + w * total (fun s => s.r - s.y) stays) := by
  induction stays with
  | nil => simp [total]
  | cons s ss ih => simp only [total, List.map_cons, List.sum_cons] at ih ⊢; grind

theorem total_nonneg (error : Judged → Int) (stays : List Judged) : 0 ≤ total error stays := by
  induction stays with
  | nil => simp [total]
  | cons s ss ih =>
    simp only [total, List.map_cons, List.sum_cons] at ih ⊢
    exact Int.add_nonneg (sq_nonneg _) ih

/-- A blend is never worse than the weighted average of the two Brier scores, so never worse than the worse model. -/
theorem blend_at_most_average (u w : Nat) (stays : List Judged) :
    total (fun s => ((u : Int) * s.p + w * s.r) - (u + w) * s.y) stays
      ≤ (u + w) * (u * total (fun s => s.p - s.y) stays + w * total (fun s => s.r - s.y) stays) := by
  have h := blend_split u w stays
  have h2 : 0 ≤ (u : Int) * w * total (fun s => s.p - s.r) stays :=
    Int.mul_nonneg (Int.mul_nonneg (Int.natCast_nonneg u) (Int.natCast_nonneg w)) (total_nonneg _ _)
  omega

/-- **A blend can be worse than the better model** (here half and half, with the first model always right), so blending is no sure gain. -/
theorem blend_can_lose : ∃ stays : List Judged,
    2 ^ 2 * total (fun s => s.p - s.y) stays < total (fun s => (s.p + s.r) - 2 * s.y) stays := ⟨[⟨10, 0, 10⟩], by decide⟩

/-- It can also beat both. Which of the two happens is a question for data. -/
theorem blend_can_win : ∃ stays : List Judged,
    total (fun s => (s.p + s.r) - 2 * s.y) stays < 2 ^ 2 * total (fun s => s.p - s.y) stays ∧
    total (fun s => (s.p + s.r) - 2 * s.y) stays < 2 ^ 2 * total (fun s => s.r - s.y) stays := ⟨[⟨10, 0, 10⟩, ⟨10, 0, 0⟩], by decide⟩

/-! ## A second distance: the overlap of two records

Only whether a concept was recorded. The distance is the number of concepts that one of the two has, divided by the number that at least one has (the
Jaccard distance). Unlike `dist` it does not grow with the length of the records. In Lean `0 / 0 = 0`, so two empty records are 0 apart. -/

/-- Which concepts are recorded. -/
abbrev Record := Nat → Bool

def onlyOne (ks : List Nat) (a b : Record) : Nat := ks.countP (fun k => a k != b k)
def atLeastOne (ks : List Nat) (a b : Record) : Nat := ks.countP (fun k => a k || b k)
def overlapDist (ks : List Nat) (a b : Record) : Rat := (onlyOne ks a b : Rat) / (atLeastOne ks a b : Rat)

theorem onlyOne_le (ks : List Nat) (a b : Record) : onlyOne ks a b ≤ atLeastOne ks a b := by
  apply List.countP_mono_left
  intro k _
  cases a k <;> cases b k <;> simp

theorem overlapDist_symm (ks : List Nat) (a b : Record) : overlapDist ks a b = overlapDist ks b a := by
  have h1 : (fun k => a k != b k) = (fun k => b k != a k) := by funext k; cases a k <;> cases b k <;> rfl
  have h2 : (fun k => a k || b k) = (fun k => b k || a k) := by funext k; cases a k <;> cases b k <;> rfl
  simp only [overlapDist, onlyOne, atLeastOne, h1, h2]

/-- Never below 0 and never above 1. -/
theorem overlapDist_range (ks : List Nat) (a b : Record) : 0 ≤ overlapDist ks a b ∧ overlapDist ks a b ≤ 1 := by
  have h := onlyOne_le ks a b
  unfold overlapDist
  generalize onlyOne ks a b = x at h
  generalize atLeastOne ks a b = y at h
  have hx : (0 : Rat) ≤ x := by exact_mod_cast Nat.zero_le x
  by_cases hy : y = 0
  · have : x = 0 := by omega
    subst this; subst hy; exact ⟨by simp [Rat.div_def], by simp [Rat.div_def]; decide⟩
  · have hy' : (0 : Rat) < y := by exact_mod_cast Nat.pos_of_ne_zero hy
    have hxy : (x : Rat) ≤ y := by exact_mod_cast h
    have hi : (0 : Rat) < (y : Rat)⁻¹ := Rat.inv_pos.mpr hy'
    have hm : (y : Rat) * (y : Rat)⁻¹ = 1 := Rat.mul_inv_cancel _ (by grind)
    have h1 := Rat.mul_nonneg hx (Rat.le_of_lt hi)
    have h2 := Rat.mul_nonneg (show (0 : Rat) ≤ y - x by grind) (Rat.le_of_lt hi)
    rw [Rat.div_def]
    exact ⟨h1, by grind⟩

/-- Zero exactly when the same concepts are recorded. -/
theorem overlapDist_zero_iff (ks : List Nat) (a b : Record) : overlapDist ks a b = 0 ↔ ∀ k ∈ ks, a k = b k := by
  have h := onlyOne_le ks a b
  have hz : onlyOne ks a b = 0 ↔ ∀ k ∈ ks, a k = b k := by
    simp [onlyOne, List.countP_eq_zero]
  rw [← hz]
  unfold overlapDist
  generalize onlyOne ks a b = x at h
  generalize atLeastOne ks a b = y at h
  constructor
  · intro h0
    by_cases hy : y = 0
    · omega
    · have hy' : (y : Rat) ≠ 0 := by exact_mod_cast hy
      have : (x : Rat) = 0 := by grind
      exact_mod_cast this
  · intro h0; subst h0; simp [Rat.div_def]

/-- How many concepts are recorded in exactly the given ones of three records. -/
def region (ks : List Nat) (a b c : Record) (x y z : Bool) : Nat := ks.countP (fun k => a k == x && b k == y && c k == z)

theorem counts_from_regions (ks : List Nat) (a b c : Record) :
    let n := region ks a b c
    onlyOne ks a b = n true false false + n true false true + n false true false + n false true true ∧
    onlyOne ks b c = n false true false + n true true false + n false false true + n true false true ∧
    onlyOne ks a c = n true false false + n true true false + n false false true + n false true true ∧
    atLeastOne ks a b = onlyOne ks a b + n true true false + n true true true ∧
    atLeastOne ks b c = onlyOne ks b c + n false true true + n true true true ∧
    atLeastOne ks a c = onlyOne ks a c + n true false true + n true true true := by
  induction ks with
  | nil => simp [region, onlyOne, atLeastOne]
  | cons k ks ih =>
    simp only [region, onlyOne, atLeastOne, List.countP_cons] at ih ⊢
    cases a k <;> cases b k <;> cases c k <;> simp only [bne, BEq.beq, Bool.or_true, Bool.or_false] at ih ⊢ <;> simp at ih ⊢ <;> omega

/-- The triangle without fractions, from the seven regions of three records. -/
theorem overlap_triangle_counts {d₁ d₂ d₃ u₁ u₂ u₃ : Nat} (a b c x y z t : Nat)
    (h₁ : d₁ = a + y + b + z) (h₂ : d₂ = b + x + c + y) (h₃ : d₃ = a + x + c + z)
    (g₁ : u₁ = d₁ + x + t) (g₂ : u₂ = d₂ + z + t) (g₃ : u₃ = d₃ + y + t) :
    d₃ * (u₁ * u₂) ≤ d₁ * (u₂ * u₃) + d₂ * (u₁ * u₃) := by
  subst h₁ h₂ h₃ g₁ g₂ g₃
  simp only [Nat.mul_add, Nat.add_mul]
  grind

theorem ratio_nonneg (d u : Nat) : (0 : Rat) ≤ (d : Rat) / (u : Rat) := by
  by_cases h : u = 0
  · subst h; simp [Rat.div_def]
  · rw [Rat.div_def]
    exact Rat.mul_nonneg (by exact_mod_cast Nat.zero_le d) (Rat.le_of_lt (Rat.inv_pos.mpr (by exact_mod_cast Nat.pos_of_ne_zero h)))

/-- **A detour is never shorter**, so the overlap distance is a true distance as well. -/
theorem overlapDist_triangle (ks : List Nat) (a b c : Record) : overlapDist ks a c ≤ overlapDist ks a b + overlapDist ks b c := by
  obtain ⟨h₁, h₂, h₃, g₁, g₂, g₃⟩ := counts_from_regions ks a b c
  have key := overlap_triangle_counts _ _ _ _ _ _ _ h₁ h₂ h₃ g₁ g₂ g₃
  have n₁ := ratio_nonneg (onlyOne ks a b) (atLeastOne ks a b)
  have n₂ := ratio_nonneg (onlyOne ks b c) (atLeastOne ks b c)
  unfold overlapDist
  by_cases e₁ : atLeastOne ks a b = 0
  · have : onlyOne ks a c = onlyOne ks b c := by omega
    have : atLeastOne ks a c = atLeastOne ks b c := by omega
    grind
  by_cases e₂ : atLeastOne ks b c = 0
  · have : onlyOne ks a c = onlyOne ks a b := by omega
    have : atLeastOne ks a c = atLeastOne ks a b := by omega
    grind
  by_cases e₃ : atLeastOne ks a c = 0
  · have : onlyOne ks a c = 0 := by omega
    have : ((onlyOne ks a c : Nat) : Rat) / (atLeastOne ks a c : Rat) = 0 := by rw [this]; simp [Rat.div_def]
    grind
  clear h₁ h₂ h₃ g₁ g₂ g₃ n₁ n₂
  generalize onlyOne ks a b = d₁ at *
  generalize onlyOne ks b c = d₂ at *
  generalize onlyOne ks a c = d₃ at *
  generalize atLeastOne ks a b = u₁ at *
  generalize atLeastOne ks b c = u₂ at *
  generalize atLeastOne ks a c = u₃ at *
  have q : (d₃ : Rat) * (u₁ * u₂) ≤ d₁ * (u₂ * u₃) + d₂ * (u₁ * u₃) := by exact_mod_cast key
  have p₁ : (0 : Rat) < (u₁ : Rat)⁻¹ := Rat.inv_pos.mpr (by exact_mod_cast Nat.pos_of_ne_zero e₁)
  have p₂ : (0 : Rat) < (u₂ : Rat)⁻¹ := Rat.inv_pos.mpr (by exact_mod_cast Nat.pos_of_ne_zero e₂)
  have p₃ : (0 : Rat) < (u₃ : Rat)⁻¹ := Rat.inv_pos.mpr (by exact_mod_cast Nat.pos_of_ne_zero e₃)
  have m₁ : (u₁ : Rat) * (u₁ : Rat)⁻¹ = 1 := Rat.mul_inv_cancel _ (by exact_mod_cast e₁)
  have m₂ : (u₂ : Rat) * (u₂ : Rat)⁻¹ = 1 := Rat.mul_inv_cancel _ (by exact_mod_cast e₂)
  have m₃ : (u₃ : Rat) * (u₃ : Rat)⁻¹ = 1 := Rat.mul_inv_cancel _ (by exact_mod_cast e₃)
  have h := Rat.mul_nonneg (show (0 : Rat) ≤ d₁ * (u₂ * u₃) + d₂ * (u₁ * u₃) - d₃ * (u₁ * u₂) by grind)
    (Rat.le_of_lt (Rat.mul_pos p₁ (Rat.mul_pos p₂ p₃)))
  have e : ((d₁ : Rat) * (u₂ * u₃) + d₂ * (u₁ * u₃) - d₃ * (u₁ * u₂)) * ((u₁ : Rat)⁻¹ * ((u₂ : Rat)⁻¹ * (u₃ : Rat)⁻¹))
      = d₁ * (u₁ : Rat)⁻¹ + d₂ * (u₂ : Rat)⁻¹ - d₃ * (u₃ : Rat)⁻¹ := by grind
  rw [e] at h
  rw [Rat.div_def, Rat.div_def, Rat.div_def]
  grind

/-- **It sees only what is recorded, not the numbers:** two records with the same concepts and different numbers are 0 apart. -/
theorem overlap_ignores_numbers : ∃ v₁ v₂ : Vec, v₁ ≠ v₂ ∧ overlapDist [0] (fun k => v₁ k != 0) (fun k => v₂ k != 0) = 0 :=
  ⟨fun _ => 7, fun _ => 9, fun h => absurd (congrFun h 0) (by decide), (overlapDist_zero_iff _ _ _).mpr (by decide)⟩

/-! ## What is false, or cannot be proved -/

/-- **A small step can move a risk by any amount.** For every bound `K` there is a model with one split, as in a decision tree, and two patients one step
apart whose risks differ by more than `K` times their distance. So no law "close patients get close risks" holds for tree models. -/
theorem no_bound_for_a_split (K : Nat) : ∃ (model : Vec → Int) (v₁ v₂ : Vec),
    dist (fun _ => 1) [0] v₁ v₂ = 1 ∧ K * dist (fun _ => 1) [0] v₁ v₂ < (model v₁ - model v₂).natAbs := by
  refine ⟨fun v => if v 0 ≤ 0 then 0 else (K : Int) + 1, fun _ => 0, fun _ => 1, by decide, ?_⟩
  simp [dist]
  omega

/-- A number with its unit. -/
structure Measured where
  number : Int
  unit   : Nat

/-- "Different units count as no difference" is **not a distance**: the detour over another unit is shorter than the direct way. -/
def ignoringUnits (a b : Measured) : Nat := if a.unit = b.unit then (a.number - b.number).natAbs else 0

theorem ignoring_units_breaks_the_triangle : ∃ a b c : Measured, ignoringUnits a b + ignoringUnits b c < ignoringUnits a c :=
  ⟨⟨7, 1⟩, ⟨53, 2⟩, ⟨9, 1⟩, by decide⟩

/-- **Distance zero does not mean the same records** when the vector keeps the latest number only: here the earlier numbers differ. -/
theorem latest_number_hides_earlier : ∃ a b : List Int, a ≠ b ∧ a.getLast? = b.getLast? := ⟨[7, 9], [6, 9], by decide, by decide⟩

/-- **Same record, different outcome** is possible, so closeness says nothing certain about outcomes. It holds by definition: a vector does not contain the
outcome. How often it happens is a question for data. -/
theorem same_vector_different_outcome : ∃ a b : Vec × Bool, a.1 = b.1 ∧ a.2 ≠ b.2 := ⟨(fun _ => 0, true), (fun _ => 0, false), rfl, by decide⟩

end PatientDistance
