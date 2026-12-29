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
