/-
Per-slot generation state machine.

A slot is either `slotFree` (remembering the *next* generation it will hand
out), `slotOccupied` by exactly one object at a positive generation, or
`slotTomb` once its generation field reaches the limit.  The live
generation of an occupied slot is the sole authority on whether a client
handle is still valid.

This module uses only Lean core tactics and `Nat` lemmas (no Mathlib), so
it builds in an air-gapped environment.
-/
namespace HandleProof

/-- Abstract object identifiers. -/
abbrev ObjectId := Nat

/-- An external handle names a slot and the generation it was minted for. -/
structure Handle where
  slot : Nat
  generation : Nat
  deriving DecidableEq

/-- Lifecycle state of one slot: `slotFree nextGen`,
    `slotOccupied gen object`, or `slotTomb`. -/
inductive SlotState : Type where
  | slotFree : Nat → SlotState
  | slotOccupied : Nat → ObjectId → SlotState
  | slotTomb : SlotState
  deriving DecidableEq

open SlotState

/-- A pristine slot is free and its first allocation yields generation 1. -/
def initialSlot : SlotState := slotFree 0

/-- Allocate on a free slot; occupied/tombstoned slots reject allocation. -/
def slotAllocate (s : SlotState) (object : ObjectId) : Option SlotState :=
  match s with
  | slotFree next => some (slotOccupied (if next = 0 then 1 else next) object)
  | _ => none

/-- Resolve a generation against a slot: the object it currently names. -/
def slotResolve (s : SlotState) (g : Nat) : Option ObjectId :=
  match s with
  | slotOccupied generation object =>
      if g = generation then some object else none
  | _ => none

/-- A handle's generation is valid at a slot exactly when it resolves. -/
def slotValid (s : SlotState) (g : Nat) : Bool :=
  (slotResolve s g).isSome

/--
Release the occupant found at generation `g`.

* A mismatched generation returns `none` (the caller holds a stale handle).
* At the generation limit the slot is retired as `slotTomb`.
* Otherwise the slot becomes free, reserving generation `current + 1`.
-/
def slotRelease (s : SlotState) (g : Nat) (genMax : Nat) : Option SlotState :=
  match s with
  | slotOccupied current _ =>
      if g ≠ current then none
      else if current ≥ genMax then some slotTomb
      else some (slotFree (current + 1))
  | _ => none

--------------------------------------------------------------------------------
-- Theorem 1 (headline): a successful resolution means the object still belongs
-- to the handle's generation.
--------------------------------------------------------------------------------

/-- Resolution succeeds at `g` iff the slot is occupied at exactly `g`. -/
theorem slotResolve_some_iff (s : SlotState) (g o : Nat) :
    slotResolve s g = some o ↔ s = slotOccupied g o := by
  cases s with
  | slotFree _ => simp [slotResolve]
  | slotTomb => simp [slotResolve]
  | slotOccupied generation object =>
    have hdec : Decidable (g = generation) := inferInstance
    cases hdec with
    | isTrue heq =>
      constructor
      · intro h
        simp only [slotResolve, heq] at h
        injection h with hobj
        rw [heq.symm, hobj]
      · intro h
        injection h with _ hobj
        simp only [slotResolve, heq, hobj]
        simp
    | isFalse hne =>
      simp only [slotResolve, hne]
      constructor
      · intro h
        simp at h
      · intro h
        injection h with hgen
        exact False.elim (hne hgen.symm)

/-- Direction actually required: validity implies generation membership. -/
theorem slotValid_implies_occupied (s : SlotState) (g : Nat) :
    slotValid s g = true → ∃ o : ObjectId, s = slotOccupied g o := by
  unfold slotValid
  cases hres : slotResolve s g with
  | none => simp [Option.isSome]
  | some o =>
    simp [Option.isSome]
    exact ⟨o, (slotResolve_some_iff s g o).mp hres⟩

/-- A resolution value is always the object of the matching generation. -/
theorem resolve_returns_owning_object (s : SlotState) (g o : ObjectId)
    (h : slotResolve s g = some o) : s = slotOccupied g o :=
  (slotResolve_some_iff s g o).mp h

--------------------------------------------------------------------------------
-- Theorem 2: allocation never mints generation 0 (the null handle).
--------------------------------------------------------------------------------

/-- Every successful allocation yields an occupied slot with positive gen. -/
theorem slotAllocate_generation_positive (s : SlotState) (o : ObjectId)
    (s' : SlotState) (h : slotAllocate s o = some s') :
    ∃ g : Nat, s' = slotOccupied g o ∧ 0 < g := by
  cases s with
  | slotFree next =>
    have hdec : Decidable (next = 0) := inferInstance
    cases hdec with
    | isTrue hz =>
      have hred : slotAllocate (slotFree next) o =
          some (slotOccupied 1 o) := by
        simp only [slotAllocate, hz]
        simp
      rw [hred] at h
      injection h with hs
      exact ⟨1, hs.symm, Nat.lt_succ_self 0⟩
    | isFalse hnz =>
      have hred : slotAllocate (slotFree next) o =
          some (slotOccupied next o) := by
        simp only [slotAllocate, hnz]
        simp
      rw [hred] at h
      injection h with hs
      exact ⟨next, hs.symm, Nat.pos_of_ne_zero hnz⟩
  | slotOccupied _ _ => simp [slotAllocate] at h
  | slotTomb => simp [slotAllocate] at h

/-- The generation-0 (null) handle never resolves on any reachable slot. -/
theorem null_generation_never_resolves (s : SlotState)
    (hnot : ∀ o, s ≠ slotOccupied 0 o) : slotResolve s 0 = none := by
  cases s with
  | slotFree _ => rfl
  | slotTomb => rfl
  | slotOccupied g o =>
    have hnz : g ≠ 0 := by
      intro hz
      have : slotOccupied g o = slotOccupied 0 o := by rw [hz]
      exact hnot o this
    have hdec : Decidable (0 = g) := inferInstance
    cases hdec with
    | isTrue heq => exact False.elim (hnz heq.symm)
    | isFalse hne =>
      simp only [slotResolve, hne, ite_eq_right_iff, false_implies]

--------------------------------------------------------------------------------
-- Theorem 3: the ABA/stale guarantee across a release/reuse cycle.
--------------------------------------------------------------------------------

/-- Releasing below the limit reserves exactly the next generation. -/
theorem slotRelease_advances_generation (g o genMax : Nat) (h : g < genMax) :
    slotRelease (slotOccupied g o) g genMax = some (slotFree (g + 1)) := by
  have hnle : ¬(g ≥ genMax) := Nat.not_le.mpr h
  have hneq : ¬(g ≠ g) := by simp
  simp only [slotRelease, hneq, hnle]
  simp

/-- Allocation on a non-pristine free slot keeps its reserved generation. -/
theorem slotAllocate_keeps_reserved_generation (next _o : Nat) (hn : 0 < next) :
    slotAllocate (slotFree next) o = some (slotOccupied next o) := by
  have hne : next ≠ 0 := Nat.ne_of_gt hn
  simp only [slotAllocate, hne]
  simp

/-- After reuse the old generation no longer resolves (no aliasing). -/
theorem old_generation_does_not_resolve (g _o o' : Nat) (_hg : 0 < g) :
    slotResolve (slotOccupied (g + 1) o') g = none := by
  have hne : g ≠ g + 1 := Nat.ne_of_lt (Nat.lt_succ_self g)
  simp only [slotResolve, hne]
  simp

/--
End-to-end stale guarantee.  If a slot occupied at generation `g` is
released and then reallocated, the resulting slot is occupied at the
strictly larger generation `g+1`, and every handle carrying `g` fails to
resolve through the new occupant.
-/
theorem release_reuse_invalidates_old_handle
    (g o o' genMax : Nat) (hlimit : g < genMax) (hpos : 0 < g) :
    (slotRelease (slotOccupied g o) g genMax).bind
        (fun s => slotAllocate s o')
      = some (slotOccupied (g + 1) o')
    ∧ slotResolve (slotOccupied (g + 1) o') g = none := by
  have hrel : slotRelease (slotOccupied g o) g genMax =
      some (slotFree (g + 1)) :=
    slotRelease_advances_generation g o genMax hlimit
  have halloc : slotAllocate (slotFree (g + 1)) o' =
      some (slotOccupied (g + 1) o') :=
    slotAllocate_keeps_reserved_generation (g + 1) o' (Nat.zero_lt_succ g)
  constructor
  · rw [hrel]
    simp [halloc]
  · exact old_generation_does_not_resolve g o o' hpos

end HandleProof
