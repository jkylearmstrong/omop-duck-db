/-!
# The agent client: what a language model can see through the gate (experimental)

Checked with stock Lean 4 (the version in `lean-toolchain`), without Mathlib: `lean AgentClient.lean` prints nothing when every proof holds.

A model of the rules in `python/omop_etl/agent_client.py`. The language model is **any function** from what it has seen so far to its next request,
so nothing is assumed about how it behaves. The proofs are about this model of the gate, **not about the Python code or its SQL**
(`tests/test_agent_client.py` tests those on made-up patients), and they say nothing about whether an answer is right. A record counts by its
date: a diagnosis coded after discharge but dated before it is visible here, as it is in the database.
-/

namespace OmopAgentClient

structure Record where
  person  : Nat
  concept : Nat
  day     : Int
  value   : Option Int
  deriving DecidableEq, Repr

/-- The stay is fixed by the site's program. Requests cannot name a patient. -/
structure Stay where
  person    : Nat
  admission : Int
  discharge : Int

/-- A site's data: the records, and the outcome of every patient. -/
structure Database where
  records : List Record
  outcome : Nat → Bool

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
  rs.filter (fun r => decide (r.person = s.person ∧ r.day ≤ s.discharge))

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
theorem forbidden_data_changes_nothing (fx : Fixed) (s : Stay) (before extra after : List Record) (o₁ o₂ : Nat → Bool) (m : Model)
    (h : ∀ r ∈ extra, r.person ≠ s.person ∨ s.discharge < r.day) (n : Nat) (t : Transcript) :
    run fx s ⟨before ++ extra ++ after, o₁⟩ m n t = run fx s ⟨before ++ after, o₂⟩ m n t := by
  apply conversation_depends_on_allowed
  have hnone : extra.filter (fun r => decide (r.person = s.person ∧ r.day ≤ s.discharge)) = [] := by
    rw [List.filter_eq_nil_iff]
    intro r hr
    have := h r hr
    simp only [decide_eq_true_eq]
    omega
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

end OmopAgentClient
