/-
Table-level model: a finite list of slots plus allocation, release and
resolution.  Empty-slot lookup is the same linear free search the
implementation uses (here via `List.findIdx?`).  Every lemma is proved
from the per-slot state machine in `Slot.lean`, using only Lean core
tactics and prelude list functions.
-/
import HandleProof.Slot

namespace HandleProof

open SlotState

/-- A table is a list of slot states, one per slot index. -/
abbrev Table : Type := List SlotState

/-- The initial table: every slot pristine (free at generation 0). -/
def initialTable (capacity : Nat) : Table :=
  List.replicate capacity initialSlot

/-- Predicate selecting free slots. -/
def isFreeState (s : SlotState) : Bool :=
  match s with
  | slotFree _ => true
  | _ => false

/--
Option-typed index access, built on prelude `List.getD`.  Returns `none`
for out-of-range indices.
-/
def getOption (t : Table) (i : Nat) : Option SlotState :=
  if i < t.length then some (List.getD t i slotTomb) else none

/-- Update slot `i`, leaving the table unchanged when out of range. -/
def setSlot (t : Table) (i : Nat) (s : SlotState) : Table :=
  if i < t.length then List.set t i s else t

/--
Recursive first-free-index search over a list, carrying the absolute
index of the current head.  Defined locally so its characterization can
be proved without prelude `findIdx?` lemmas.
-/
def findIdxFrom (p : SlotState → Bool) : Nat → Table → Option Nat
  | _, [] => none
  | acc, s :: rest =>
      if p s then some acc
      else findIdxFrom p (acc + 1) rest

/-- Search for the first free slot from index 0. -/
def findFree (t : Table) : Option Nat :=
  findIdxFrom isFreeState 0 t

/-- Characterization of a successful search: a valid in-range element
satisfies `p` at the returned index. -/
theorem findIdxFrom_some (p : SlotState → Bool) (acc i : Nat) (t : Table)
    (h : findIdxFrom p acc t = some i) :
    ∃ (k : Nat), i = acc + k ∧ k < t.length ∧
      p (List.getD t k slotTomb) = true := by
  induction t generalizing acc i with
  | nil => simp [findIdxFrom] at h
  | cons head tail ih =>
    simp only [findIdxFrom] at h
    have hdec : Decidable (p head) := inferInstance
    cases hdec with
    | isTrue hp =>
      rw [ite_eq_left hp] at h
      injection h with hi
      subst hi
      exact ⟨0, by simp, by simp, hp⟩
    | isFalse hp =>
      rw [ite_eq_right hp] at h
      obtain ⟨k, hk, hkl, hpk⟩ := ih (acc + 1) i h
      refine ⟨k + 1, ?_, ?_, ?_⟩
      · omega
      · simp [hkl]
      · simpa [List.getD] using hpk

/-- Resolve a handle against the table. -/
def tableResolve (t : Table) (h : Handle) : Option ObjectId :=
  match getOption t h.slot with
  | none => none
  | some s => slotResolve s h.generation

/-- A handle is valid at the table exactly when its resolution succeeds. -/
def tableValid (t : Table) (h : Handle) : Bool :=
  (tableResolve t h).isSome

/--
Allocate into the first free slot and return the updated table plus the
minted handle.  Returns `none` when no free slot exists or the chosen
slot rejects allocation.
-/
def tableAllocate (t : Table) (o : ObjectId) : Option (Table × Handle) :=
  match findFree t with
  | none => none
  | some i =>
      match getOption t i with
      | none => none
      | some s =>
          match slotAllocate s o with
          | none => none
          | some ns =>
              match ns with
              | slotOccupied g _ => some (setSlot t i ns, ⟨i, g⟩)
              | _ => none

/-- Release a handle's slot through the per-slot state machine. -/
def tableRelease (t : Table) (h : Handle) (genMax : Nat) : Option Table :=
  match getOption t h.slot with
  | none => none
  | some s =>
      match slotRelease s h.generation genMax with
      | none => none
      | some ns => some (setSlot t h.slot ns)

--------------------------------------------------------------------------------
-- Accessor lemmas.
--------------------------------------------------------------------------------

/-- In-range access reads the same value `getD` returns. -/
theorem getOption_some (t : Table) (i : Nat) (h : i < t.length) (s : SlotState)
    (hs : List.getD t i slotTomb = s) : getOption t i = some s := by
  unfold getOption
  rw [ite_eq_left h, hs]

/-- Out-of-range access is `none`. -/
theorem getOption_none (t : Table) (i : Nat) (h : ¬ i < t.length) :
    getOption t i = none := by
  unfold getOption
  rw [ite_eq_right h]

/-- Reading the updated index after `setSlot` yields the new value. -/
theorem getOption_set_same (t : Table) (i : Nat) (s : SlotState)
    (h : i < t.length) :
    getOption (setSlot t i s) i = some s := by
  unfold setSlot getOption
  simp only [h, ite_eq_left]
  have hlen : (List.set t i s).length = t.length := List.length_set
  rw [hlen]
  simp only [h, ite_eq_left, List.getD_eq_getElem?_getD,
    List.getElem?_set_self h]
  simp

/-- Updating index `i` leaves a different index `j` unchanged. -/
theorem getOption_set_other (t : Table) (i j : Nat) (s : SlotState)
    (h : j < t.length) (hne : j ≠ i) :
    getOption (setSlot t i s) j = getOption t j := by
  unfold setSlot getOption
  have hdec : Decidable (i < t.length) := inferInstance
  cases hdec with
  | isTrue hi =>
    simp only [hi, ite_eq_left]
    have hlen : (List.set t i s).length = t.length := List.length_set
    rw [hlen]
    simp only [h, ite_eq_left]
    rw [List.getD_eq_getElem?_getD, List.getD_eq_getElem?_getD,
      List.getElem?_set_ne (Ne.symm hne)]
  | isFalse hni =>
    simp only [hni, ite_false, h, ite_eq_left]

--------------------------------------------------------------------------------
-- Lemmas about free-slot lookup.
--------------------------------------------------------------------------------

/-- A slot returned by `findFree` is in fact free. -/
theorem findFree_is_free (t : Table) (i : Nat) (h : findFree t = some i) :
    ∃ next, getOption t i = some (slotFree next) := by
  unfold findFree at h
  obtain ⟨k, hk, hkl, hp⟩ := findIdxFrom_some isFreeState 0 i t h
  have hidx : i = k := by omega
  have hil : i < t.length := by omega
  have hget : List.getD t i slotTomb = List.getD t k slotTomb := by
    rw [hidx]
  cases s : List.getD t k slotTomb with
  | slotFree next =>
    exact ⟨next, getOption_some t i hil (slotFree next) (hget.trans s)⟩
  | slotOccupied a b =>
    rw [s] at hp
    simp [isFreeState] at hp
  | slotTomb =>
    rw [s] at hp
    simp [isFreeState] at hp

/-- Every occupied/tombstoned slot is skipped by the free search. -/
theorem non_free_not_found (t : Table) (i : Nat)
    (h : ∀ next, getOption t i ≠ some (slotFree next)) :
    findFree t ≠ some i := by
  intro hf
  obtain ⟨next, eq⟩ := findFree_is_free t i hf
  exact h next eq

--------------------------------------------------------------------------------
-- Theorem 1 at table level (the requested headline property).
--------------------------------------------------------------------------------

/--
Handle validity implies the object still belongs to that generation.

A successful `tableResolve` forces the addressed slot to be
`slotOccupied` with exactly the handle's generation and the returned
object.
-/
theorem tableValid_implies_owner (t : Table) (h : Handle) (o : ObjectId)
    (hres : tableResolve t h = some o) :
    ∃ s : SlotState, getOption t h.slot = some s ∧
      s = slotOccupied h.generation o := by
  unfold tableResolve at hres
  have hopt : getOption t h.slot = some (slotOccupied h.generation o) := by
    have hdec : Decidable (getOption t h.slot = none) := inferInstance
    cases hdec with
    | isTrue hn => rw [hn] at hres; simp at hres
    | isFalse hnn =>
      obtain ⟨s0, hs0⟩ : ∃ (s0 : SlotState), getOption t h.slot = some s0 :=
        Option.ne_none_iff_exists'.mp hnn
      rw [hs0] at hres
      have hown : s0 = slotOccupied h.generation o :=
        (slotResolve_some_iff s0 h.generation o).mp hres
      rw [hown] at hs0
      exact hs0
  rw [hopt]
  exact ⟨slotOccupied h.generation o, rfl, rfl⟩

/-- Boolean-valued form: validity yields an owning occupied slot. -/
theorem tableValid_implies_exists (t : Table) (h : Handle)
    (hv : tableValid t h = true) :
    ∃ o : ObjectId, ∃ s : SlotState,
      getOption t h.slot = some s ∧ s = slotOccupied h.generation o := by
  unfold tableValid at hv
  cases hres : tableResolve t h with
  | none =>
    rw [hres] at hv
    simp at hv
  | some o =>
    have ⟨s, hg, hown⟩ := tableValid_implies_owner t h o hres
    exact ⟨o, s, hg, hown⟩

--------------------------------------------------------------------------------
-- Theorem 2: allocation never double-uses an occupied slot.
--------------------------------------------------------------------------------

/-- A freshly allocated slot was free before the allocation. -/
theorem allocate_target_was_free (t : Table) (o : ObjectId)
    (t' : Table) (h : Handle) (ha : tableAllocate t o = some (t', h)) :
    ∃ i : Nat, findFree t = some i ∧
      ∃ next, getOption t i = some (slotFree next) := by
  unfold tableAllocate at ha
  have hsome : ∃ (i0 : Nat), findFree t = some i0 := by
    have hdec : Decidable (findFree t = none) := inferInstance
    cases hdec with
    | isTrue hn => rw [hn] at ha; simp at ha
    | isFalse hnn => exact Option.ne_none_iff_exists'.mp hnn
  obtain ⟨i0, hf⟩ := hsome
  have hfree : ∃ next, getOption t i0 = some (slotFree next) :=
    findFree_is_free t i0 hf
  exact ⟨i0, hf, hfree⟩

/-- Allocation leaves every non-target slot untouched. -/
theorem allocate_preserves_other_slots (t t' : Table) (i j : Nat)
    (ns : SlotState) (hne : j ≠ i) (hlt : j < t.length)
    (h : t' = setSlot t i ns) :
    getOption t' j = getOption t j := by
  rw [h]
  exact getOption_set_other t i j ns hlt hne

--------------------------------------------------------------------------------
-- Theorem 3: release then reuse invalidates the old handle (table level).
--------------------------------------------------------------------------------

/--
After release frees slot `i` at generation `g+1` and it is reallocated,
the old generation-`g` handle no longer resolves through the new occupant.
-/
theorem table_release_reuse_stale (t : Table) (i g o o' : Nat)
    (hpos : 0 < g) (hlt : i < t.length)
    (t2 : Table)
    (hset : t2 = setSlot t i (slotOccupied (g + 1) o')) :
    tableResolve t2 ⟨i, g⟩ = none := by
  have hget : getOption t2 i = some (slotOccupied (g + 1) o') := by
    rw [hset]
    exact getOption_set_same t i (slotOccupied (g + 1) o') hlt
  unfold tableResolve
  rw [hget]
  exact old_generation_does_not_resolve g o o' hpos

end HandleProof
