/-
Executable entry point.  The proofs live in the `HandleProof` library and
are checked at build time; this binary just prints a human-readable summary
of the headline guarantees that `lake build` has verified.
-/
import HandleProof

open HandleProof

/-- The correctness claims, paired with the theorem that establishes them. -/
def claims : List (String × String) :=
  [ ("validity implies ownership",
      "tableValid_implies_owner / slotResolve_some_iff"),
    ("resolution returns the owning object",
      "resolve_returns_owning_object"),
    ("allocation never mints the null (generation 0) handle",
      "slotAllocate_generation_positive / null_generation_never_resolves"),
    ("release reserves the next generation",
      "slotRelease_advances_generation"),
    ("reuse never aliases a prior generation (no ABA)",
      "release_reuse_invalidates_old_handle / table_release_reuse_stale"),
    ("allocation only enters previously free slots",
      "allocate_target_was_free / findFree_is_free"),
    ("allocation preserves every other slot",
      "allocate_preserves_other_slots") ]

def main : IO Unit := do
  IO.println "Generation handle table — Lean-verified guarantees"
  IO.println "====================================================="
  for (claim, theoremName) in claims do
    IO.println s!"* {claim}  [{theoremName}]"
  IO.println ""
  IO.println "All theorems above are checked by `lake build` with no sorry/admit."
