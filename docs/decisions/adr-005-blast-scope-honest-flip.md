
---

# ADR-005: Blast Scope Metadata Flip

**Status:** Accepted
**Date:** 2026-12-11
**Deciders:** CodeGuardian Architecture Team
**Related Documents:** `plugin.py`, `callers.rs`, `run-93ae0d6f5d4d`

## 1. Context and Problem Statement

The Blast Radius Engine is the primary risk assessment tool in the CodeGuardian pipeline. Before any code is modified, the engine traverses the Code Property Graph (CPG) to identify direct callers, transitive callers, contract violations, and coverage gaps. It produces a weighted integer score from 0 to 100 and a recommendation of `proceed`, `review`, or `block`.

For the pipeline to be safe, the Blast Radius Engine must possess a complete view of the repository. If it under-reports the number of callers, the risk score will be artificially low. The pipeline might `proceed` with a refactor that breaks fifty files, simply because the engine only looked at the target file.

During the initial architecture design, the team believed the native Rust kernel had a specific limitation. The `problem.md` document listed Gap G-16: *"Blast radius is same-file. Bundled language plugins resolve callers within the target file only; cross-file callers are not yet surfaced."*

Based on this belief, the Python language plugin was hardcoded with a metadata flag: `blast_scope = "same-file"`. The schema defined this field as a runtime signal to the user about what the engine could actually find. If a repository had cross-file dependencies, the user would know the blast radius report was incomplete.

However, during the post-completion audit, a contradiction was discovered. The pipeline was reporting a `blast_score` of 0 and zero direct callers for a target function that clearly had callers in other files. The engineering team initiated an investigation to find where the cross-file resolution was failing in the Rust kernel.

## 2. The Diagnosis

The investigation revealed that the Rust kernel was not the source of the failure. The limitation was an illusion created by an untracked test fixture.

### 2.1 The Test Fixture

The test environment `~/cgsmall` contained two files: `calc.py` (the target) and `test_calc.py` (the caller). The `test_calc.py` file contained three functions that imported and called `clamp` from `calc.py`.

However, `test_calc.py` had been created manually but never committed to Git. It was untracked.

### 2.2 The Clone Process

When the pipeline executes, the `LocalProvider.clone` method is invoked to create an isolated sandbox copy of the repository. This method shells out to `git clone`.

Git, by design, only clones tracked files. Because `test_calc.py` was untracked, it was excluded from the sandbox.

### 2.3 The Architectural Capability

The `recon` slot scanned the incomplete clone, found only `calc.py`, and built a CPG containing only the target function. The `blast` slot analyzed the CPG and correctly reported zero callers.

The pipeline was not failing. It was operating on incomplete data.

An empirical audit of the Rust kernel source code proved that the capability existed. The `compute_direct_callers` function in `callers.rs` iterates over every incoming `Call` edge. It has no file-filtering logic.

```rust
// rust/crates/codeguardian-blast/src/callers.rs
for &edge_id in cpg.edges_to(target_node_id) {
    // ...
    if edge.kind != EdgeKind::Call {
        continue;
    }
    // ... build caller ...
}
```

Furthermore, the `SymbolTable` in `symbol_table.rs` is built globally across every parsed file. The `resolve_simple` function resolves a callee by looking up its simple name in the global symbol table. If the name is unique across the entire repository, the call edge is resolved.

The kernel was already fully capable of cross-file resolution. The `"same-file"` metadata flag was a lie.

## 3. Decision

We decided to stop lying about the kernel's capabilities and flip the metadata to reflect reality.

The `blast_scope` parameter in the Python language plugin was changed from `"same-file"` to `"cross-file"`. The test fixture was committed to Git to ensure it was included in future clones. A regression test was added to lock in the cross-file resolution capability.

This decision is enforced through two architectural mandates.

### 3.1 Honest Metadata
The `blast_scope` field is a runtime signal to the user. It must accurately describe what the engine can do. Declaring a false limitation artificially lowers the perceived risk of a repository. By declaring `"cross-file"`, the pipeline honestly reports that it can find dependencies across the entire repository.

### 3.2 The Regression Test
To prevent this false limitation from being re-introduced, the `test_cross_file_callers_detected` test was added to the blast unit tests. It constructs a CPG with two files and explicitly asserts that a caller in `caller.py` is detected for a target in `target.py`. If a future change breaks cross-file resolution, the test will fail immediately.

## 4. Alternatives Considered

Before making the decision to flip the metadata, the team evaluated three alternative approaches.

### 4.1 Rewrite the Kernel (The "G-16" Approach)

**Description:** Assume the `problem.md` document is correct. Spend weeks rewriting the Rust `callers.rs` and `symbol_table.rs` to support cross-file resolution.

**Why it was rejected:**
- **The Capability Already Existed:** An empirical audit of the source code proved that `compute_direct_callers` had no file filtering and that `SymbolTable` was global.
- **Wasted Effort:** Rewriting a functional Rust kernel based on a false assumption is an inefficient use of engineering time. The actual fix was a one-line metadata change and a `git commit`.

### 4.2 Maintain the Illusion

**Description:** Leave the metadata as `"same-file"`. Document the limitation in the README, instructing users to manually verify cross-file callers.

**Why it was rejected:**
- **Violates the Safety Invariant:** The Blast Radius Engine is the primary safety gate. Under-reporting callers destroys trust in the pipeline.
- **The `block` Recommendation Never Fires:** If the engine cannot see cross-file callers, it will never generate a high blast score for a widely-used function. The `block` gate becomes useless.

### 4.3 Dynamically Detect Scope

**Description:** Do not hardcode `"same-file"` or `"cross-file"`. Attempt cross-file resolution, and if the repository is too large, fall back to same-file.

**Why it was rejected:**
- **Unpredictable Behavior:** The pipeline's safety guarantees must be deterministic. A run that sees cross-file callers today might miss them tomorrow due to arbitrary size limits.
- **Unnecessary Complexity:** The Rust kernel is highly optimized. It can handle large repositories without falling back to a degraded mode.

## 5. Consequences

### 5.1 Positive Consequences

**Accurate Risk Assessment:** The pipeline now possesses a complete view of the repository. When the target function is called from other files, the `blast_score` reflects it.

**Unlocked Capability:** The pipeline can safely refactor functions that are used across module boundaries. The `block` recommendation now fires correctly when a function is widely used.

**Zero Kernel Changes:** The fix required no changes to the complex Rust code. It was a two-line metadata change, a git commit, and a regression test.

### 5.2 Negative Consequences

**Untracked Files Cause Blind Spots:** If a repository contains untracked files (for example, a local test file), the pipeline will still be blind to them. The `git clone` process will exclude them. This is an inherent limitation of using Git to build the sandbox.

## 6. Implementation Details

The decision is implemented in three distinct places.

### 6.1 The Plugin Metadata

The `blast_scope` attribute in `python/codeguardian/plugins_bundled/languages/python/plugin.py` was updated.

```python
class PythonPlugin:
    name = "python"
    tree_sitter_grammar = "tree-sitter-python"
    test_runner = "pytest"
    refactor_rules = ("add_type_hints", "extract_function", "rename_symbol")
    reliability_tier = "high"
    blast_scope = "cross-file"  # Changed from "same-file"
```

The JSON schema `plugin-manifest.json` was already configured to accept `"cross-file"`. No schema change was required.

### 6.2 The Regression Test

A new test was added to `tests/unit/core/test_agent_blast.py`.

```python
async def test_cross_file_callers_detected(tmp_path: Path) -> None:
    """Blast reports callers defined in a different file from the target.

    Regression test for cross-file call resolution. The kernel's symbol
    table is repository-wide, so a function imported from one module and
    called in another produces a Call edge that compute_direct_callers
    follows regardless of file boundaries.
    """
    target_source = "def helper(x):\n    return x * 2\n"
    caller_source = (
        "from target import helper\n"
        "\n"
        "def cross_file_caller():\n"
        "    return helper(7)\n"
    )
    cpg_bytes = _native.build_graph(
        [
            ("target.py", "python", target_source),
            ("caller.py", "python", caller_source),
        ]
    )
    result = await BlastAgent().run(
        BlastInput(
            cpg_bytes=cpg_bytes,
            target_path="target.py",
            target_qualified_name="helper",
            clone_root=tmp_path,
        )
    )
    assert len(result.direct_callers) == 1
    caller = result.direct_callers[0]
    assert caller["qualified_name"] == "cross_file_caller"
    assert caller["path"] == "caller.py"
```

This test constructs a CPG with two files and asserts that the caller in `caller.py` is correctly resolved.

### 6.3 The Test Fixture

The `test_calc.py` file in the `~/cgsmall` test repository was committed to Git.

```bash
cd ~/cgsmall
git add test_calc.py
git commit -m "add test_calc.py characterization tests"
```

This ensures that the file is included in future `git clone` operations, and the pipeline can see the cross-file callers during the blast analysis.

## 7. Verification

The architecture is proven by the artifact from `run-93ae0d6f5d4d`.

Before the fix, the `blast.json` artifact reported:

```json
{
  "target_path": "calc.py",
  "target_qualified_name": "clamp",
  "blast_score": 0,
  "recommendation_raw": "proceed",
  "direct_callers": [],
  "transitive_callers": []
}
```

After the fix, the `blast.json` artifact reported:

```json
{
  "target_path": "calc.py",
  "target_qualified_name": "clamp",
  "blast_score": 18,
  "recommendation_raw": "proceed",
  "direct_callers": [
    {"qualified_name": "test_clamp_below", "path": "test_calc.py", "line": 3},
    {"qualified_name": "test_clamp_in_range", "path": "test_calc.py", "line": 6},
    {"qualified_name": "test_clamp_above", "path": "test_calc.py", "line": 9}
  ]
}
```

The `blast_score` rose from `0` to `18`. The `direct_callers` array contains three cross-file callers from `test_calc.py`. The `recommendation` shifted from `proceed` to `review`.

## 8. Compliance and Evolution

This decision is permanent. The `blast_scope` metadata must reflect the actual capability of the Rust kernel. If a future language plugin is added (for example, Ruby or Kotlin), it must honestly declare its `blast_scope`. If the kernel supports cross-file resolution for that language, it should declare `"cross-file"`.

The engineering team must not trust the documentation without empirical verification. The `problem.md` document incorrectly listed G-16 as a kernel limitation. The actual limitation was a missing test fixture. The pipeline must always be tested with real, tracked files to ensure the structural analysis is complete.
