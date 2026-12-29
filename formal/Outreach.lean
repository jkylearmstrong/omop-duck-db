/-!
# Who is on the outreach list (experimental)

Checked with stock Lean 4 (the version in `lean-toolchain`), without Mathlib: `lean Outreach.lean` prints nothing when every proof holds.

A model of the rules for the daily outreach list, written from the rules and **not from the Python code**, which it says nothing about. Nor does it
say that a listed patient needs a call. Where the rules left something open, the definition here is a choice, marked **Choice**.
-/

namespace OmopOutreach

/-- A patient is a site **and** a person number: the same number at two sites is two people. -/
structure Patient where
  site   : Nat
  number : Nat
  deriving DecidableEq, Repr

/-- `id` is one number per stay over all sites, not a visit number of one site. -/
structure Stay where
  id        : Nat
  person    : Patient
  discharge : Int
  deriving DecidableEq, Repr

inductive Result where
  | reached | declined | noAnswer
  deriving DecidableEq, Repr

inductive Event where
  | contact (stay : Nat) (day : Int) (result : Result) (next : Option Int)
  | optOut (person : Patient)
  | died (person : Patient)
  /-- staff ended this stay's outreach, for example after a readmission; later stays of the person are not affected -/
  | close (stay : Nat)
  /-- takes back the entry with this number (its position in the log) -/
  | takeBack (entry : Nat)
  deriving DecidableEq, Repr

/-- The entries in order of the day and time of the contact, which is the order the code uses. A contact entered late belongs at its own time, while
`add` below puts an entry at the end: the model covers entries made in order. -/
abbrev Log := List Event

/-- An entry counts unless an entry takes it back. **Choice:** taking back a "take back" has no effect; the first entry has to be made again. -/
def counts (log : Log) (i : Nat) : Bool := !log.contains (.takeBack i)

/-- The entries that count, in order. -/
def counting (log : Log) : List Event := (log.zipIdx.filter (fun e => counts log e.2)).map (·.1)

/-- The person opted out or died, by an entry that counts. -/
def blocked (log : Log) (person : Patient) : Bool := (counting log).any (fun e => e == .optOut person || e == .died person)

/-- Staff closed the stay, by an entry that counts. -/
def closed (log : Log) (stay : Nat) : Bool := (counting log).any (fun e => e == .close stay)

/-- The contacts of a stay that count. -/
def contacts (log : Log) (stay : Nat) : List (Int × Result × Option Int) :=
  (counting log).filterMap (fun | .contact s d r n => if s = stay then some (d, r, n) else none | _ => none)

/-- Whether the stay is due on `day`, by its last contact. **Choice:** the limit of three tries does not apply when a next date was agreed. -/
def due (log : Log) (stay : Nat) (day : Int) : Bool :=
  match (contacts log stay).getLast? with
  | none => true
  | some (_, _, some next) => decide (next ≤ day)
  | some (_, .reached, none) => false
  | some (_, .declined, none) => false
  | some (d, .noAnswer, none) => decide (d + 2 ≤ day ∧ (contacts log stay).length < 3)

/-- Whether the last contact agreed a next date. -/
def agreed (log : Log) (stay : Nat) : Bool :=
  match (contacts log stay).getLast? with
  | some (_, _, some _) => true
  | _ => false

/-- What a list is made from. Scores of every model are there; the registry says which one is the champion. -/
structure Input where
  stays    : List Stay
  scores   : Nat → Nat → Nat   -- model, stay
  champion : Nat
  chosen   : Nat → Bool        -- whether the tier of this risk was chosen
  capacity : Nat

/-- No stay of the person ended later, up to `day`. **Choice:** of two that ended on the same day, the one with the larger number is the newest. -/
def newest (stays : List Stay) (s : Stay) (day : Int) : Bool :=
  stays.all (fun o => decide (o.person = s.person → o.discharge ≤ day →
    o.discharge < s.discharge ∨ (o.discharge = s.discharge ∧ o.id ≤ s.id)))

def eligible (x : Input) (log : Log) (day : Int) (s : Stay) : Bool :=
  x.chosen (x.scores x.champion s.id) && newest x.stays s day && decide (0 ≤ day - s.discharge ∧ day - s.discharge ≤ 30)
    && !blocked log s.person && !closed log s.id && due log s.id day

/-- `a` may stand before `b`: agreed follow-ups first, then the higher champion risk. -/
def before (x : Input) (log : Log) (a b : Stay) : Bool :=
  if agreed log a.id = agreed log b.id then decide (x.scores x.champion b.id ≤ x.scores x.champion a.id) else agreed log a.id

/-- The list of a day: the eligible stays in that order, cut at the capacity. -/
def list (x : Input) (log : Log) (day : Int) : List Stay :=
  ((x.stays.filter (eligible x log day)).mergeSort (before x log)).take x.capacity

/-! ## Only the champion -/

/-- Any change to the scores of other models leaves every list as it was. -/
theorem only_the_champion_counts (x : Input) (scores' : Nat → Nat → Nat) (h : scores' x.champion = x.scores x.champion) (log : Log) (day : Int) :
    list { x with scores := scores' } log day = list x log day := by
  have he : eligible { x with scores := scores' } log day = eligible x log day := by
    funext s; simp only [eligible, h]
  have hb : before { x with scores := scores' } log = before x log := by
    funext a b; simp only [before, h]
  simp only [list, he, hb]

/-! ## What being listed means -/

theorem listed_is_eligible (x : Input) (log : Log) (day : Int) (s : Stay) (h : s ∈ list x log day) :
    s ∈ x.stays ∧ eligible x log day s = true := by
  have := List.mem_of_mem_take h
  rwa [List.mem_mergeSort, List.mem_filter] at this

/-- Every listed stay is in a chosen tier, the person's newest, 0 to 30 days after discharge, not closed, and due. -/
theorem listed_means (x : Input) (log : Log) (day : Int) (s : Stay) (h : s ∈ list x log day) :
    x.chosen (x.scores x.champion s.id) = true
    ∧ (∀ o ∈ x.stays, o.person = s.person → o.discharge ≤ day →
        o.discharge < s.discharge ∨ (o.discharge = s.discharge ∧ o.id ≤ s.id))
    ∧ 0 ≤ day - s.discharge ∧ day - s.discharge ≤ 30 ∧ closed log s.id = false ∧ due log s.id day = true := by
  have he := (listed_is_eligible x log day s h).2
  simp only [eligible, newest, Bool.and_eq_true, List.all_eq_true, decide_eq_true_eq, Bool.not_eq_true'] at he
  exact ⟨he.1.1.1.1.1, he.1.1.1.1.2, he.1.1.1.2.1, he.1.1.1.2.2, he.1.2, he.2⟩

/-- Two listed stays of one person have the same number, so nobody is on a list with two different stays. -/
theorem one_stay_per_person (x : Input) (log : Log) (day : Int) (a b : Stay) (ha : a ∈ list x log day) (hb : b ∈ list x log day)
    (hp : a.person = b.person) : a.id = b.id := by
  have ma := listed_means x log day a ha
  have mb := listed_means x log day b hb
  have h₁ := ma.2.1 b (listed_is_eligible x log day b hb).1 hp.symm (by omega)
  have h₂ := mb.2.1 a (listed_is_eligible x log day a ha).1 hp (by omega)
  omega

/-- On every list, agreed follow-ups come first, and within each group a higher champion risk comes earlier. -/
theorem list_is_in_order (x : Input) (log : Log) (day : Int) : (list x log day).Pairwise (fun a b => before x log a b = true) := by
  refine List.Pairwise.sublist (List.take_sublist _ _) (List.pairwise_mergeSort ?_ ?_ _)
  · intro a b c
    simp only [before]
    cases agreed log a.id <;> cases agreed log b.id <;> cases agreed log c.id <;> simp <;> omega
  · intro a b
    simp only [before]
    cases agreed log a.id <;> cases agreed log b.id <;> simp <;> omega

theorem at_most_capacity (x : Input) (log : Log) (day : Int) : (list x log day).length ≤ x.capacity := by
  simp only [list, List.length_take]; omega

/-- **Shows almost nothing:** the same stays, scores, log and day give the same list. When an entry was added in between, the list may differ. -/
theorem same_input_same_list (x y : Input) (l₁ l₂ : Log) (d₁ d₂ : Int) (hx : x = y) (hl : l₁ = l₂) (hd : d₁ = d₂) :
    list x l₁ d₁ = list y l₂ d₂ := by
  subst hx hl hd; rfl

/-! ## Opt-out and death -/

theorem entry_blocks (log : Log) (i : Nat) (person : Patient) (e : Event) (he : e = .optOut person ∨ e = .died person) (hi : log[i]? = some e)
    (hc : Event.takeBack i ∉ log) : blocked log person = true := by
  simp only [blocked, counting, List.any_eq_true, List.mem_map, List.mem_filter]
  refine ⟨e, ⟨(e, i), ⟨List.mem_zipIdx_iff_getElem?.mpr hi, ?_⟩, rfl⟩, ?_⟩
  · simpa [counts] using hc
  · rcases he with h | h <;> simp [h]

/-- After an opt-out or a death that is not taken back, no stay of the person is listed: whatever is added to the log later, on any day, with any
stays (later ones too), scores and capacity. -/
theorem blocked_person_is_never_listed (log more : Log) (i : Nat) (person : Patient) (e : Event) (he : e = .optOut person ∨ e = .died person)
    (hi : log[i]? = some e) (hc : Event.takeBack i ∉ log ++ more) (x : Input) (day : Int) (s : Stay) (hs : s.person = person) :
    s ∉ list x (log ++ more) day := by
  intro h
  have hi' : (log ++ more)[i]? = some e := by
    have hlt : i < log.length := (List.getElem?_eq_some_iff.mp hi).1
    rw [List.getElem?_append_left hlt]; exact hi
  have hb := entry_blocks (log ++ more) i person e he hi' hc
  have := (listed_is_eligible x _ day s h).2
  simp [eligible, hs, hb] at this

/-! ## When a stay is due again -/

theorem never_contacted_is_due (log : Log) (stay : Nat) (day : Int) (h : contacts log stay = []) : due log stay day = true := by
  simp [due, h]

theorem agreed_date (log : Log) (stay : Nat) (day d next : Int) (r : Result) (h : (contacts log stay).getLast? = some (d, r, some next)) :
    due log stay day = true ↔ next ≤ day := by
  simp [due, h]

theorem reached_or_declined_ends (log : Log) (stay : Nat) (day d : Int) (r : Result) (hr : r = .reached ∨ r = .declined)
    (h : (contacts log stay).getLast? = some (d, r, none)) : due log stay day = false := by
  rcases hr with hr | hr <;> subst hr <;> simp [due, h]

theorem no_answer (log : Log) (stay : Nat) (day d : Int) (h : (contacts log stay).getLast? = some (d, .noAnswer, none)) :
    due log stay day = true ↔ d + 2 ≤ day ∧ (contacts log stay).length < 3 := by
  simp [due, h]

/-! ## The log -/

/-- The only way to change the log. **Holds by definition**: that the Python never edits or deletes an entry has to be tested there. -/
def add (log : Log) (e : Event) : Log := log ++ [e]

theorem adding_keeps_entries (log : Log) (e : Event) (i : Nat) (h : i < log.length) : (add log e)[i]? = log[i]? := by
  simp [add, List.getElem?_append_left h]

/-- Taking back entry `i` stops it from counting, for good. -/
theorem taken_back_stops_counting (log more : Log) (i : Nat) : counts (add log (.takeBack i) ++ more) i = false := by
  simp [counts, add]

/-- Any other new entry leaves entry `i` counting or not, as before. -/
theorem other_entries_change_no_count (log : Log) (e : Event) (i : Nat) (h : e ≠ .takeBack i) : counts (add log e) i = counts log i := by
  have : ¬ Event.takeBack i = e := fun h' => h h'.symm
  simp [counts, add, this]

end OmopOutreach
