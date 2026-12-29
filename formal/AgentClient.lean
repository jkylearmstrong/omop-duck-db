/-!
# The agent client: what a language model can see through the gate (experimental)

Checked with stock Lean 4 (the version in `lean-toolchain`), without Mathlib: `lean AgentClient.lean` prints nothing when every proof holds.

A model of the rules in `python/omop_etl/agent_client.py`. The language model is **any function** from what it has seen so far to its next request,
so nothing is assumed about how it behaves. The proofs are about this model of the gate, **not about the Python code or its SQL**
(`tests/test_agent_client.py` tests those on made-up patients), and they say nothing about whether an answer is right.

The last part, *What the data hides*, is about the other side: errors that no model behind this gate can notice, however often it asks.
-/

namespace OmopAgentClient

/-- A patient is a site **and** a person number: the same number at two sites is two people. -/
structure Patient where
  site   : Nat
  person : Nat
  deriving DecidableEq, Repr

structure Record where
  patient : Patient
  concept : Nat
  day     : Int
  value   : Option Int
  deriving DecidableEq, Repr

/-- The stay is fixed by the site's program. Requests cannot name a patient. -/
structure Stay where
  patient   : Patient
  admission : Int
  discharge : Int

/-- A site's data: the records, and the outcome of every patient. -/
structure Database where
  records : List Record
  outcome : Patient → Bool

/-- What the model may ask. `other` stands for everything that is not a tool. Days count from admission. -/
inductive Request where
  | recordOn (day : Int)
  | changes (day₀ day₁ : Int)
  | meaning (concept : Nat)
  | other (text : String)

/-- A record as it is shown: no person, and a day counted from admission. -/
structure Shown where
  concept : Nat
  day     : Int
  value   : Option Int
  deriving DecidableEq, Repr

inductive Reply where
  | rows (r : List Shown)
  | text (s : String)
  | refused

/-- The records that the rules allow for a stay. -/
def allowed (s : Stay) (rs : List Record) : List Record :=
  rs.filter (fun r => decide (r.patient = s.patient ∧ r.day ≤ s.discharge))

def view (s : Stay) (day : Int) (rs : List Record) : List Shown :=
  ((allowed s rs).filter (fun r => decide (r.day - s.admission ≤ day))).map (fun r => ⟨r.concept, r.day - s.admission, r.value⟩)

/-- What the gate uses besides the patient's data: the concept table, and how two views are compared. Both are the same for every patient. -/
structure Fixed where
  names   : Nat → String
  compare : List Shown → List Shown → String

/-- The gate. -/
def reply (fx : Fixed) (s : Stay) (db : Database) : Request → Reply
  | .recordOn d => if d ≤ s.discharge - s.admission then .rows (view s d db.records) else .refused
  | .changes d₀ d₁ => if d₀ ≤ d₁ ∧ d₁ ≤ s.discharge - s.admission then .text (fx.compare (view s d₀ db.records) (view s d₁ db.records)) else .refused
  | .meaning c => .text (fx.names c)
  | .other _ => .refused

/-- What the model has seen: its requests, each with the reply. The log keeps the same. -/
abbrev Transcript := List (Request × Reply)

/-- A model: from what it has seen to its next request, or `none` when it stops asking. -/
abbrev Model := Transcript → Option Request

/-- A conversation of at most `limit` requests. The limit is a parameter: every theorem below holds for any value, so it can be set from measured use. -/
def run (fx : Fixed) (s : Stay) (db : Database) (m : Model) : (limit : Nat) → Transcript → Transcript
  | 0, t => t
  | n + 1, t => match m t with
    | none => t
    | some q => run fx s db m n (t ++ [(q, reply fx s db q)])

/-! ## The main theorem -/

theorem reply_depends_on_allowed (fx : Fixed) (s : Stay) (db₁ db₂ : Database) (h : allowed s db₁.records = allowed s db₂.records)
    (q : Request) : reply fx s db₁ q = reply fx s db₂ q := by
  cases q <;> simp [reply, view, h]

/-- Two databases that agree on this patient's records up to discharge give the same conversation, for every model, every limit and every start.
The outcomes may differ, since `h` says nothing about them. -/
theorem conversation_depends_on_allowed (fx : Fixed) (s : Stay) (db₁ db₂ : Database) (m : Model)
    (h : allowed s db₁.records = allowed s db₂.records) (n : Nat) (t : Transcript) : run fx s db₁ m n t = run fx s db₂ m n t := by
  induction n generalizing t with
  | zero => rfl
  | succ n ih =>
    unfold run
    cases m t with
    | none => rfl
    | some q => simp only [reply_depends_on_allowed fx s db₁ db₂ h q, ih]

/-- The same in plain terms: add any records of other patients or dated after discharge, anywhere, and change every outcome. No model can notice. -/
theorem forbidden_data_changes_nothing (fx : Fixed) (s : Stay) (before extra after : List Record) (o₁ o₂ : Patient → Bool) (m : Model)
    (h : ∀ r ∈ extra, r.patient ≠ s.patient ∨ s.discharge < r.day) (n : Nat) (t : Transcript) :
    run fx s ⟨before ++ extra ++ after, o₁⟩ m n t = run fx s ⟨before ++ after, o₂⟩ m n t := by
  apply conversation_depends_on_allowed
  have hnone : extra.filter (fun r => decide (r.patient = s.patient ∧ r.day ≤ s.discharge)) = [] := by
    rw [List.filter_eq_nil_iff]
    intro r hr
    have := h r hr
    simp only [decide_eq_true_eq]
    rintro ⟨h₁, h₂⟩
    rcases this with h | h
    · exact h h₁
    · omega
  simp only [allowed, List.filter_append, hnone, List.append_nil]

/-! ## Refusals, the limit and the log -/

/-- Whether a request is refused depends on the request and the stay, never on the data. -/
theorem refusal_ignores_data (fx : Fixed) (s : Stay) (db₁ db₂ : Database) (q : Request) :
    reply fx s db₁ q = .refused ↔ reply fx s db₂ q = .refused := by
  cases q <;> simp only [reply] <;> (try split) <;> simp

/-- At most `limit` requests are answered or refused after the start. -/
theorem at_most_limit_requests (fx : Fixed) (s : Stay) (db : Database) (m : Model) (limit : Nat) (t : Transcript) :
    (run fx s db m limit t).length ≤ t.length + limit := by
  induction limit generalizing t with
  | zero => simp [run]
  | succ n ih =>
    unfold run
    cases m t with
    | none => simp
    | some q =>
      have := ih (t ++ [(q, reply fx s db q)])
      simp only [List.length_append, List.length_cons, List.length_nil] at this
      simp only
      omega

/-- Nothing that was seen is ever taken out of the log. -/
theorem log_only_grows (fx : Fixed) (s : Stay) (db : Database) (m : Model) (n : Nat) (t : Transcript) :
    t <+: run fx s db m n t := by
  induction n generalizing t with
  | zero => exact List.prefix_rfl
  | succ n ih =>
    unfold run
    cases m t with
    | none => exact List.prefix_rfl
    | some q => exact List.IsPrefix.trans (List.prefix_append t _) (ih _)

/-- A request that is not a tool, or asks for a day after discharge, gets nothing back and is still one entry in the log. -/
theorem refused_request_is_logged (fx : Fixed) (s : Stay) (db : Database) (m : Model) (t : Transcript) (d : Int)
    (hd : s.discharge - s.admission < d) (hm : m t = some (.recordOn d)) : run fx s db m 1 t = t ++ [(.recordOn d, .refused)] := by
  have : ¬ d ≤ s.discharge - s.admission := by omega
  simp [run, hm, reply, this]

/-- Whatever is asked, one step adds exactly one entry. -/
theorem every_request_is_logged (fx : Fixed) (s : Stay) (db : Database) (m : Model) (t : Transcript) (q : Request) (hm : m t = some q) :
    run fx s db m 1 t = t ++ [(q, reply fx s db q)] := by
  simp [run, hm]

/-! ## The answer -/

/-- The rows that can be cited. A comparison and a concept's name cannot. -/
def rowsOf : Reply → List Shown
  | .rows r => r
  | _ => []

def seen (t : Transcript) : List Shown := t.flatMap (fun e => rowsOf e.2)

/-- What the model says at the end: a risk in thousandths with the records it relies on. `none` when it crashed or said nothing usable. -/
structure Claim where
  risk     : Nat
  evidence : List Shown

/-- The recorded risk: the claimed one when it is in range and all its evidence was shown, else missing. There is no other source of a risk. -/
def recorded (t : Transcript) : Option Claim → Option Nat
  | some c => if c.risk ≤ 1000 ∧ ∀ e ∈ c.evidence, e ∈ seen t then some c.risk else none
  | none => none

/-- A recorded risk is the model's own, in range, and rests only on records it was shown. **Not shown:** that the evidence supports the risk. -/
theorem recorded_risk_is_backed (t : Transcript) (a : Option Claim) (r : Nat) (h : recorded t a = some r) :
    ∃ c, a = some c ∧ c.risk = r ∧ r ≤ 1000 ∧ ∀ e ∈ c.evidence, e ∈ seen t := by
  cases a with
  | none => simp [recorded] at h
  | some c =>
    simp only [recorded] at h
    split at h
    · rename_i hc
      cases h
      exact ⟨c, rfl, rfl, hc.1, hc.2⟩
    · cases h

/-! ## A program between the model and the gate

The model's text can pass through another program before it reaches the gate: one that picks the model, repeats a call, or fails. `relay` is **any**
function of what was seen and what the model said. The model together with the relay is again a `Model`, so nothing has to be assumed about the relay
either. This covers what goes *into* that program and comes back to the gate. **Not covered:** what the program does with the text besides, such as
sending it to another machine. -/

def behind (relay : Transcript → Option Request → Option Request) (m : Model) : Model := fun t => relay t (m t)

/-- Forbidden data stays unnoticed behind any relay, down to the recorded risk: `final` is what the relay hands over as the answer. -/
theorem relay_learns_nothing_forbidden (relay : Transcript → Option Request → Option Request) (final : Transcript → Option Claim) (fx : Fixed) (s : Stay)
    (before extra after : List Record) (o₁ o₂ : Patient → Bool) (m : Model) (h : ∀ r ∈ extra, r.patient ≠ s.patient ∨ s.discharge < r.day) (n : Nat) :
    let t₁ := run fx s ⟨before ++ extra ++ after, o₁⟩ (behind relay m) n []
    let t₂ := run fx s ⟨before ++ after, o₂⟩ (behind relay m) n []
    recorded t₁ (final t₁) = recorded t₂ (final t₂) := by
  simp only [forbidden_data_changes_nothing fx s before extra after o₁ o₂ (behind relay m) h n []]

/-- When nothing comes back for the answer, the risk is missing, whatever was seen. -/
theorem failed_relay_is_missing (t : Transcript) : recorded t none = none := rfl

/-- The limit holds behind any relay, also one that asks more often than the model did. -/
theorem relay_keeps_the_limit (relay : Transcript → Option Request → Option Request) (fx : Fixed) (s : Stay) (db : Database) (m : Model) (limit : Nat) :
    (run fx s db (behind relay m) limit []).length ≤ limit := by
  simpa using at_most_limit_requests fx s db (behind relay m) limit []

/-! ## What the data hides

The theorems above say what the gate keeps out. These say what it cannot put in. What happened (a *world*) reaches the model only through what was
recorded. If two worlds leave the same records, nothing the model does can tell them apart, and that puts a floor under its errors. The floor
comes from the data; a better model, or a higher limit of requests, does not lower it. These theorems do not say how high the floor is in a
real database: that has to be estimated from data. -/

/-- **The limit of detection.** `recordedAs` is any way of turning what happened into a database. Two worlds whose allowed records are the same give
the same conversation and the same final answer, for every model, every limit and every way of answering. -/
theorem same_records_same_answer {World Answer : Type} (recordedAs : World → Database) (fx : Fixed) (s : Stay) (m : Model)
    (final : Transcript → Answer) (limit : Nat) (w₁ w₂ : World) (h : allowed s (recordedAs w₁).records = allowed s (recordedAs w₂).records) :
    final (run fx s (recordedAs w₁) m limit []) = final (run fx s (recordedAs w₂) m limit []) := by
  rw [conversation_depends_on_allowed fx s _ _ m h]

/-- **The floor under the error, two worlds.** One answer `a` for two worlds with the true values `v₁` and `v₂`: the two errors add up to at least the
distance between the values. So in one of the worlds the error is at least half of it. -/
theorem error_floor (a v₁ v₂ : Int) : (v₁ - v₂).natAbs ≤ (a - v₁).natAbs + (a - v₂).natAbs := by omega

/-- **The floor under the error, many stays.** Stays that look the same get the same yes or no. Among them, at least the smaller of the two outcome groups
is wrong. -/
theorem wrong_at_least (outcomes : List Bool) (answer : Bool) :
    min (outcomes.count true) (outcomes.count false) ≤ (outcomes.filter (fun y => y != answer)).length := by
  have h : (outcomes.filter (fun y => y != answer)).length = outcomes.count (!answer) := by
    rw [List.count_eq_length_filter]
    congr 1
    apply List.filter_congr
    intro y _
    cases y <;> cases answer <;> rfl
  rw [h]
  cases answer <;> simp <;> omega

/-! ### Two such errors in OMOP data -/

/-- A diagnosis as it happened: with the day it was entered, which the OMOP tables do not hold. -/
structure Entry where
  record  : Record
  entered : Int

/-- What the database keeps of the entries. -/
def stored (es : List Entry) : List Record := es.map (·.record)

/-- **Late coding cannot be seen.** Change the days of entry in any way: the database is the same, so by `same_records_same_answer` no model can tell a
diagnosis known during the stay from one that was coded weeks after discharge. -/
theorem entry_day_is_lost (es : List Entry) (change : Entry → Int) : stored (es.map (fun e => { e with entered := change e })) = stored es := by
  simp [stored, Function.comp_def]

/-- What a gate that knew patients by the number alone would show. -/
def allowedByNumber (s : Stay) (rs : List Record) : List Record :=
  rs.filter (fun r => decide (r.patient.person = s.patient.person ∧ r.day ≤ s.discharge))

/-- **The number alone mixes people up.** Person 7 of site 1 has no record; person 7 of site 2 has one. By the number alone it is shown for the stay at
site 1; with site and number it is not. -/
theorem number_alone_mixes_patients : ∃ (s : Stay) (rs : List Record), (∀ r ∈ rs, r.patient ≠ s.patient) ∧ allowed s rs = [] ∧ allowedByNumber s rs = rs ∧ rs ≠ [] :=
  ⟨⟨⟨1, 7⟩, 0, 4⟩, [⟨⟨2, 7⟩, 100, 2, none⟩], by decide, by decide, by decide, by decide⟩

end OmopAgentClient
