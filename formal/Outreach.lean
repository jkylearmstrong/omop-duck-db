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

/-- How one entry changes a person's open promise. `mine` tells the person's stays. An agreed next date opens a promise and replaces an earlier one;
reaching the person without a new date settles it; a try without an answer leaves it open. -/
def promiseStep (mine : Nat → Bool) (now : Option Nat) : Event → Option Nat
  | .contact s _ r next => if mine s then (if next.isSome then some s else if r = .noAnswer then now else none) else now
  | _ => now

/-- The stay with the person's open promise, if there is one. So a person has at most one. -/
def promise (stays : List Stay) (log : Log) (p : Patient) : Option Nat :=
  (counting log).foldl (promiseStep (fun i => stays.any (fun o => decide (o.id = i ∧ o.person = p)))) none

/-- Everything a listed stay needs, apart from being the person's stay to list. -/
def ready (x : Input) (log : Log) (day : Int) (s : Stay) : Bool :=
  x.chosen (x.scores x.champion s.id) && decide (0 ≤ day - s.discharge ∧ day - s.discharge ≤ 30)
    && !blocked log s.person && !closed log s.id && due log s.id day

/-- The stay holds an open promise and can be listed today. -/
def kept (x : Input) (log : Log) (day : Int) (s : Stay) : Bool := decide (promise x.stays log s.person = some s.id) && ready x log day s

/-- The person's stay to list is the newest one, except on a day when an open promise is due. **Choice:** the promise then goes before the newest stay, and
the newest stay is listed on the next day it is due. -/
def eligible (x : Input) (log : Log) (day : Int) (s : Stay) : Bool :=
  ready x log day s && (kept x log day s || (newest x.stays s day && !x.stays.any (fun o => decide (o.person = s.person) && kept x log day o)))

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
    funext s; simp only [eligible, kept, ready, h]
  have hb : before { x with scores := scores' } log = before x log := by
    funext a b; simp only [before, h]
  simp only [list, he, hb]

/-! ## What being listed means -/

theorem listed_is_eligible (x : Input) (log : Log) (day : Int) (s : Stay) (h : s ∈ list x log day) :
    s ∈ x.stays ∧ eligible x log day s = true := by
  have := List.mem_of_mem_take h
  rwa [List.mem_mergeSort, List.mem_filter] at this

/-- Every listed stay is in a chosen tier, 0 to 30 days after discharge, not closed, and due. It is the person's newest, or it holds their open promise. -/
theorem listed_means (x : Input) (log : Log) (day : Int) (s : Stay) (h : s ∈ list x log day) :
    x.chosen (x.scores x.champion s.id) = true
    ∧ (promise x.stays log s.person = some s.id ∨ ∀ o ∈ x.stays, o.person = s.person → o.discharge ≤ day →
        o.discharge < s.discharge ∨ (o.discharge = s.discharge ∧ o.id ≤ s.id))
    ∧ 0 ≤ day - s.discharge ∧ day - s.discharge ≤ 30 ∧ closed log s.id = false ∧ due log s.id day = true := by
  have he := (listed_is_eligible x log day s h).2
  simp only [eligible, kept, ready, newest, Bool.and_eq_true, Bool.or_eq_true, List.all_eq_true, decide_eq_true_eq, Bool.not_eq_true'] at he
  obtain ⟨⟨⟨⟨⟨h₁, h₂, h₃⟩, _⟩, h₅⟩, h₆⟩, h₇⟩ := he
  exact ⟨h₁, h₇.elim (fun k => Or.inl k.1) (fun k => Or.inr k.1), h₂, h₃, h₅, h₆⟩

/-- Two listed stays of one person have the same number, so nobody is on a list with two different stays. -/
theorem one_stay_per_person (x : Input) (log : Log) (day : Int) (a b : Stay) (ha : a ∈ list x log day) (hb : b ∈ list x log day)
    (hp : a.person = b.person) : a.id = b.id := by
  have ⟨ia, ea⟩ := listed_is_eligible x log day a ha
  have ⟨ib, eb⟩ := listed_is_eligible x log day b hb
  have la := listed_means x log day a ha
  have lb := listed_means x log day b hb
  simp only [eligible, Bool.and_eq_true, Bool.or_eq_true, Bool.not_eq_true'] at ea eb
  have clash : ∀ s o : Stay, o ∈ x.stays → o.person = s.person → kept x log day o = true →
      x.stays.any (fun o => decide (o.person = s.person) && kept x log day o) = false → False := by
    intro s o ho hs hk hn
    rw [List.any_eq_false] at hn
    exact hn o ho (by simp [hs, hk])
  rcases ea.2 with ka | ⟨na, oa⟩ <;> rcases eb.2 with kb | ⟨nb, ob⟩
  · simp only [kept, Bool.and_eq_true, decide_eq_true_eq] at ka kb
    have := ka.1.symm.trans (hp ▸ kb.1)
    exact Option.some.inj this
  · exact (clash b a ia hp ka ob).elim
  · exact (clash a b ib hp.symm kb oa).elim
  · simp only [newest, List.all_eq_true, decide_eq_true_eq] at na nb
    have h₁ := na b ib hp.symm (by omega)
    have h₂ := nb a ia hp (by omega)
    omega

/-! ## A promised call is not lost -/

/-- A stay that holds an open promise and is ready is eligible, whatever other stays the person has. -/
theorem kept_is_eligible (x : Input) (log : Log) (day : Int) (s : Stay) (h : kept x log day s = true) : eligible x log day s = true := by
  have hr : ready x log day s = true := by
    simp only [kept, Bool.and_eq_true] at h; exact h.2
  simp [eligible, h, hr]

/-- **A new stay does not take the promise away.** `o` is any stay nobody was contacted about yet: of this person or another, later or not, with any
risk. A promised stay that is ready stays eligible. The capacity can still make it wait: eligible is not listed. -/
theorem new_stay_keeps_promise (x : Input) (log : Log) (day : Int) (s o : Stay) (h : kept x log day s = true)
    (ho : ∀ d r n, Event.contact o.id d r n ∉ counting log) : eligible { x with stays := o :: x.stays } log day s = true := by
  apply kept_is_eligible
  have hp : promise (o :: x.stays) log s.person = promise x.stays log s.person := by
    have go : ∀ (es : List Event) (now : Option Nat), (∀ d r n, Event.contact o.id d r n ∉ es) →
        es.foldl (promiseStep (fun i => (o :: x.stays).any (fun q => decide (q.id = i ∧ q.person = s.person)))) now
          = es.foldl (promiseStep (fun i => x.stays.any (fun q => decide (q.id = i ∧ q.person = s.person)))) now := by
      intro es
      induction es with
      | nil => intro now _; rfl
      | cons e es ih =>
        intro now hn
        have hrest : ∀ d r n, Event.contact o.id d r n ∉ es := fun d r n hm => hn d r n (List.mem_cons_of_mem _ hm)
        simp only [List.foldl_cons]
        have hstep : promiseStep (fun i => (o :: x.stays).any (fun q => decide (q.id = i ∧ q.person = s.person))) now e
            = promiseStep (fun i => x.stays.any (fun q => decide (q.id = i ∧ q.person = s.person))) now e := by
          cases e with
          | contact i d r n =>
            have : o.id ≠ i := fun hi => hn d r n (by rw [hi]; exact List.mem_cons_self)
            simp [promiseStep, this]
          | _ => rfl
        rw [hstep]
        exact ih _ hrest
    exact go _ none ho
  simp only [kept, ready, hp] at h ⊢
  exact h

/-- A try without an answer leaves the promise open, on whatever stay it was entered. -/
theorem no_answer_keeps_promise (mine : Nat → Bool) (es : List Event) (now : Option Nat) (stay : Nat) (d : Int) :
    (es ++ [Event.contact stay d .noAnswer none]).foldl (promiseStep mine) now = es.foldl (promiseStep mine) now := by
  simp [List.foldl_append, promiseStep]

/-- Reaching the person without agreeing a new date settles it, also when that was about another stay of theirs. -/
theorem reached_settles_promise (mine : Nat → Bool) (es : List Event) (now : Option Nat) (stay : Nat) (d : Int) (h : mine stay = true) :
    (es ++ [Event.contact stay d .reached none]).foldl (promiseStep mine) now = none := by
  simp [List.foldl_append, promiseStep, h]

/-- **What the first version did wrong.** It listed only the newest stay. Here a person agreed on day 1 to a call on day 5 and had a newer stay of low risk on
day 3: the promised stay is not the newest, the newest is not in a chosen tier, and the call would have been lost. Now it is listed. -/
theorem newest_alone_loses_a_promise : ∃ (x : Input) (log : Log) (s : Stay), kept x log 5 s = true ∧ newest x.stays s 5 = false
    ∧ x.stays.filter (fun o => newest x.stays o 5 && ready x log 5 o) = [] ∧ eligible x log 5 s = true :=
  ⟨⟨[⟨1, ⟨1, 7⟩, 0⟩, ⟨2, ⟨1, 7⟩, 3⟩], fun _ i => if i = 1 then 9 else 0, 0, fun r => decide (5 ≤ r), 10⟩, [.contact 1 1 .reached (some 5)], ⟨1, ⟨1, 7⟩, 0⟩,
    by decide, by decide, by decide, by decide⟩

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
  simp [eligible, ready, hs, hb] at this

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
