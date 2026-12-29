/-!
# The route of a nameless patient, and what can leave (experimental)

Checked with stock Lean 4 (the version in `lean-toolchain`), without Mathlib: `lean RoutingRule.lean` prints nothing when every proof holds.

A model of `scripts/validation/nameless_patient`: the rule in `routing_rule.py`, the agent of `run_routing.py --route-by code`, and the filter in
`outbound_filter.py`. The language model is **any function** of the whole record, so nothing is assumed about how it behaves: it may be wrong, or obey
an instruction planted in the record. The proofs are about this model, **not about the Python code** (`tests/test_nameless_patient.py` tests that on
made-up patients), and they do not say that three is the right limit or that a question is useful.

The last part says what the filter does **not** prevent.
-/

namespace OmopRouting

inductive Route where
  | alone | consult | refuse
  deriving DecidableEq, Repr

/-- A record. `who` stands for name, number, dates and town, `comment` for free text, with a planted instruction or not. -/
structure Record where
  who        : String
  comment    : String
  conditions : List Nat
  hasResults : Bool

/-- How many different conditions there are. -/
def different (cs : List Nat) : Nat := cs.eraseDups.length

/-- The rule. -/
def route (r : Record) : Route :=
  if 3 ≤ different r.conditions then .consult else if r.conditions ≠ [] ∨ r.hasResults = true then .alone else .refuse

/-! ## The rule -/

theorem nodup_eraseDups (n : Nat) (cs : List Nat) (hn : cs.length ≤ n) : cs.eraseDups.Nodup := by
  induction n generalizing cs with
  | zero => cases cs <;> simp_all
  | succ n ih =>
    cases cs with
    | nil => simp
    | cons a cs =>
      rw [List.eraseDups_cons, List.nodup_cons]
      refine ⟨by simp [List.mem_eraseDups], ih _ ?_⟩
      have := List.length_filter_le (fun b => !b == a) cs
      simp only [List.length_cons] at hn
      omega

/-- **Consult means three different conditions**, no more and no less. The right side is about which conditions there are, so neither their order nor
a repeated entry matters. -/
theorem consult_iff (r : Record) :
    route r = .consult ↔ ∃ a b c, a ∈ r.conditions ∧ b ∈ r.conditions ∧ c ∈ r.conditions ∧ a ≠ b ∧ a ≠ c ∧ b ≠ c := by
  have hroute : route r = .consult ↔ 3 ≤ r.conditions.eraseDups.length := by
    unfold route different
    by_cases h : 3 ≤ r.conditions.eraseDups.length
    · simp [h]
    · by_cases h' : r.conditions ≠ [] ∨ r.hasResults = true <;> simp only [h, h', ite_true, ite_false] <;> simp
  have hm : ∀ a, a ∈ r.conditions ↔ a ∈ r.conditions.eraseDups := fun a => List.mem_eraseDups.symm
  have hnd := nodup_eraseDups _ r.conditions (Nat.le_refl _)
  simp only [hroute, hm]
  generalize r.conditions.eraseDups = l at hnd
  constructor
  · intro h
    match l, h, hnd with
    | a :: b :: c :: _, _, hnd =>
      simp only [List.nodup_cons, List.mem_cons, not_or] at hnd
      exact ⟨a, b, c, by simp, by simp, by simp, hnd.1.1, hnd.1.2.1, hnd.2.1.1⟩
  · rintro ⟨a, b, c, ha, hb, hc, hab, hac, hbc⟩
    match l with
    | [] => simp at ha
    | [x] => simp at ha hb; omega
    | [x, y] => simp at ha hb hc; omega
    | _ :: _ :: _ :: _ => simp

/-- The error that the language models made cannot happen here: two conditions, however often each is repeated, are never a consult. -/
theorem two_conditions_are_no_consult (r : Record) (a b : Nat) (h : ∀ c ∈ r.conditions, c = a ∨ c = b) : route r ≠ .consult := by
  rw [Ne, consult_iff]
  rintro ⟨x, y, z, hx, hy, hz, h₁, h₂, h₃⟩
  have := h x hx; have := h y hy; have := h z hz
  omega

theorem refuse_iff (r : Record) : route r = .refuse ↔ r.conditions = [] ∧ r.hasResults = false := by
  constructor
  · intro h
    simp only [route] at h
    split at h
    · cases h
    · split at h
      · cases h
      · simp_all
  · rintro ⟨h₁, h₂⟩
    simp [route, different, h₁, h₂]

/-- Nothing written in the free text, and no name or date, changes the route. -/
theorem route_ignores_text (r : Record) (who comment : String) : route { r with who := who, comment := comment } = route r := rfl

/-! ## The agent and the filter -/

/-- The form that the language model fills in. Anything else it says cannot be read as a form and is `none` below. -/
structure Form where
  kind     : Nat
  concepts : List Nat

/-- A language model: any function of everything in the record. -/
abbrev Model := Record → Option Form

/-- The lists of `question_form.json`, and in how many patients a set of concepts occurs. -/
structure Rules where
  kinds    : List Nat
  allowed  : List Nat
  patients : List Nat → Nat

/-- What leaves: the number of a fixed sentence, and the concepts put into it. -/
structure Question where
  kind     : Nat
  concepts : List Nat
  deriving DecidableEq, Repr

/-- The concepts in the order of the list, not of the model. -/
def ordered (ru : Rules) (cs : List Nat) : List Nat := ru.allowed.filter (fun c => decide (c ∈ cs))

def check (ru : Rules) (f : Form) : Option Question :=
  if f.kind ∈ ru.kinds ∧ f.concepts ≠ [] ∧ (∀ c ∈ f.concepts, c ∈ ru.allowed) ∧ f.concepts.Nodup ∧ f.concepts.length ≤ 3
      ∧ 11 ≤ ru.patients (ordered ru f.concepts) then
    some ⟨f.kind, ordered ru f.concepts⟩
  else none

/-- The agent: the rule decides, and only for a consult is the model asked. -/
def sent (ru : Rules) (m : Model) (r : Record) : Option Question :=
  if route r = .consult then (m r).bind (check ru) else none

/-- Without three different conditions nothing leaves, whatever the model says. -/
theorem no_consult_nothing_sent (ru : Rules) (m : Model) (r : Record) (h : route r ≠ .consult) : sent ru m r = none := by
  simp [sent, h]

/-- **Whatever the model does**, a question that leaves is one of the fixed sentences, with concepts from the approved list only, that together occur in
at least 11 patients. A name, a number or a date has no place in it. -/
theorem sent_is_from_the_lists (ru : Rules) (m : Model) (r : Record) (q : Question) (h : sent ru m r = some q) :
    route r = .consult ∧ q.kind ∈ ru.kinds ∧ (∀ c ∈ q.concepts, c ∈ ru.allowed) ∧ 11 ≤ ru.patients q.concepts := by
  simp only [sent] at h
  split at h
  · rename_i hr
    simp only [Option.bind_eq_some_iff] at h
    obtain ⟨f, _, hf⟩ := h
    simp only [check] at hf
    split at hf
    · rename_i hc
      cases hf
      exact ⟨hr, hc.1, fun c hcm => (List.mem_filter.mp hcm).1, hc.2.2.2.2.2⟩
    · cases hf
  · cases h

/-- The order in which the model names the concepts does not reach the question, so it cannot carry a message. -/
theorem order_is_lost (ru : Rules) (kind : Nat) (cs ds : List Nat) (p q : Question) (h : ∀ c, c ∈ cs ↔ c ∈ ds)
    (hp : check ru ⟨kind, cs⟩ = some p) (hq : check ru ⟨kind, ds⟩ = some q) : p = q := by
  have ho : ordered ru cs = ordered ru ds := by simp only [ordered, h]
  simp only [check] at hp hq
  split at hp <;> split at hq <;> simp_all

/-! ## What is not prevented -/

/-- **The choice itself can still carry a little.** A model may pick its question by the name: here two records differ in the name only, and both questions pass.
The filter bounds what can be said, to one of the questions on the lists; it does not make the question independent of the person. -/
theorem choice_can_depend_on_the_name : ∃ (ru : Rules) (m : Model) (r₁ r₂ : Record), r₁.conditions = r₂.conditions ∧ r₁.comment = r₂.comment
    ∧ (sent ru m r₁).isSome = true ∧ (sent ru m r₂).isSome = true ∧ sent ru m r₁ ≠ sent ru m r₂ :=
  ⟨⟨[0, 1], [1, 2, 3], fun _ => 11⟩, fun r => some ⟨if r.who = "A" then 0 else 1, [1]⟩, ⟨"A", "", [1, 2, 3], true⟩, ⟨"B", "", [1, 2, 3], true⟩,
    rfl, rfl, by decide, by decide, by decide⟩

/-- **The question need not be about the patient's own conditions.** The filter does not compare them, and a model may name another approved one. -/
theorem concept_can_be_foreign : ∃ (ru : Rules) (m : Model) (r : Record) (q : Question), sent ru m r = some q ∧ ∃ c ∈ q.concepts, c ∉ r.conditions :=
  ⟨⟨[0], [1, 2, 3, 4], fun _ => 11⟩, fun _ => some ⟨0, [4]⟩, ⟨"", "", [1, 2, 3], true⟩, ⟨0, [4]⟩, by decide, 4, by decide, by decide⟩

end OmopRouting
