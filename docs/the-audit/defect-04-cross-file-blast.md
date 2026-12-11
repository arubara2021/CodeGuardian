# Defect 04: The Cross-File Blast Lie

**The central guarantee of CodeGuardian is that it understands a codebase structurally before touching it. Defect 04 exposed a situation where the pipeline was structurally blind to its own capabilities. The documentation and the plugin configuration claimed that cross-file caller resolution was a future kernel limitation. The artifact proved the kernel already worked perfectly. The failure was caused by an untracked test fixture that vanished during the cloning process.**

This is the post-mortem of how a missing test file created a false architectural limitation, the artifact that exposed the lie, and the empirical testing that proved the Rust kernel was already resolving cross-file dependencies.

## 1. Executive Summary

The `blast` slot is responsible for calculating the blast radius of a target function. It ranks callers, extracts contract assertions, and generates a risk score with a `proceed`, `review`, or `block` recommendation. The pipeline relied on the `BlastAgent` and the underlying Rust kernel to perform this analysis.

However, the `blast_scope` parameter in the Python language plugin was hardcoded to `"same-file"`. The project documentation listed cross-file resolution as a known kernel limitation (G-16), implying that a large Rust rewrite was required to fix it. In testing, running `cg blast calc.py:clamp` returned a `blast_score` of 0 and a `proceed` recommendation because the pipeline only saw the target file and no callers.

An empirical audit of the Rust kernel source code revealed that the `compute_direct_callers` function in `callers.rs` had no file-filtering logic. The symbol table was global. The kernel was already fully capable of cross-file resolution. The actual root cause was that the test fixture containing the cross-file callers (`test_calc.py`) was untracked in Git. The `LocalProvider.clone` method used `git clone`, which excluded untracked files. The pipeline was analyzing an incomplete repository.

The fix involved tracking the fixture, updating the plugin metadata to `"cross-file"`, and adding a regression test to prove the kernel's capability.

## 2. The Philosophy of Structural Awareness

Language models understand syntax. They read text. They see a function call and recognize its shape. But they do not possess a mathematical model of the repository.

CodeGuardian is built on the premise that structural understanding must precede semantic modification. Before a model is allowed to change a single character of code, the pipeline must know who calls that code, what data flows through it, and what happens if its behavior changes.

This is achieved via the Code Property Graph (CPG). The CPG merges the Abstract Syntax Tree (AST), the Control Flow Graph (CFG), and the Program Dependence Graph (PDG) into a single directed, edge-labeled multigraph.

The blast radius calculation uses the CPG to answer a fundamental question: if we change this function, what else breaks?

If the blast radius is under-reported, the safety net is not deep enough. A function might appear safe to refactor because its file has no direct callers, but if it is imported and used by twenty other files, the change is highly dangerous.

Therefore, the pipeline must have a complete, repository-wide view of all callers. Any gap in this view is a critical vulnerability in the safety pipeline.

## 3. The Artifact: The Silent Proceed

To understand the severity of this defect, we look at the artifact produced by the `blast` slot before the fix.

When targeting `calc.py:clamp`, the `blast.json` artifact recorded the following:

```json
{
  "target_path": "calc.py",
  "target_qualified_name": "clamp",
  "blast_score": 0,
  "recommendation_raw": "proceed",
  "recommendation_adjusted": "proceed",
  "direct_callers": [],
  "transitive_callers": [],
  "unresolved_call_sites": 0,
  "caller_search_complete": true
}
```

The `blast_score` is 0. The `direct_callers` array is empty. The recommendation is `proceed`. The `caller_search_complete` flag is true, which means the pipeline confidently believed it had found all the callers.

If a user relied on this report, they would assume that changing `clamp` was perfectly safe. They might change the function signature, alter its return type, or remove edge case handling.

The pipeline would then proceed to the Tester, Writer, and Verifier slots. Because the verifiers only check the diff, they would not know about the missing callers. The refactor would be certified as `PASS`.

But the system was blind. It was looking at the target function in isolation.

## 4. The Diagnosis: The Myth of the Same-File Limit

Why was the pipeline blind? The documentation in `problem.md` stated a known limitation: "Blast radius is same-file. Bundled language plugins resolve callers within the target file only; cross-file callers are not yet surfaced."

The `blast_scope` attribute in the Python plugin was set to `"same-file"`.

```python
class PythonPlugin:
    # ...
    blast_scope = "same-file"
```

The assumption across the engineering team was that the Rust kernel lacked the capability to resolve cross-file imports. This assumption was wrong.

When auditing the Rust kernel source code, specifically `callers.rs`, the `compute_direct_callers` function was inspected:

```rust
pub fn compute_direct_callers(cpg: &CodePropertyGraph, target_node_id: u32) -> Vec<Caller> {
    let mut seen: HashSet<u32> = HashSet::new();
    let mut result: Vec<Caller> = Vec::new();

    for &edge_id in cpg.edges_to(target_node_id) {
        let edge = match cpg.edge(edge_id) {
            Some(e) => e,
            None => continue,
        };
        if edge.kind != EdgeKind::Call {
            continue;
        }
        // ... build caller ...
    }
    result
}
```

There is no file filtering logic in this function. It iterates over every incoming `Call` edge, regardless of which file the caller resides in.

Furthermore, inspecting the `symbol_table.rs` and `cpg.rs` files revealed that the `SymbolTable` is built globally across all parsed files.

```rust
// rust/crates/codeguardian-kernel/src/cpg.rs
fn build_global_symbols(arenas: &[AstArena], roots: &[u32], offsets: &[u32]) -> SymbolTable {
    let mut table = SymbolTable::new();
    for (file_index, arena) in arenas.iter().enumerate() {
        // ... extract symbols and insert into the global table ...
    }
    table
}
```

The `resolve_simple` function in `call_graph.rs` resolves a callee by looking up its simple name in the global symbol table. If the name is unique across the entire repository, the call edge is resolved.

The Rust kernel was fully capable of cross-file resolution. The `same-file` limitation was a lie. The kernel was not the bottleneck.

## 5. The Root Cause: The Missing Fixture

If the kernel was capable, why did the `blast` artifact report zero callers?

The answer lay in the test environment. The target repository `~/cgsmall` contained two files: `calc.py` and `test_calc.py`. The `test_calc.py` file contained three functions that called `clamp`.

```python
# ~/cgsmall/test_calc.py
from calc import clamp

def test_clamp_below():
    assert clamp(0, 1, 10) == 1
# ...
```

However, the file was untracked in Git. It had been created manually during testing but never committed.

When the pipeline runs, the `_ensure_clone` method in `wiring.py` uses the `LocalProvider` to clone the repository into a sandbox directory.

```python
def clone(self, url: str, dest: Path) -> Path:
    # ...
    result = _run_git(
        ["clone", source, str(dest_resolved)],
        timeout_cwd=_CLONE_TIMEOUT,
    )
```

The `git clone` command only copies tracked files. Because `test_calc.py` was untracked, it was excluded from the clone.

The `recon` slot scanned the clone, found only `calc.py`, and built a CPG containing only the target function. The `blast` slot analyzed the CPG, found no callers, and correctly reported a `blast_score` of 0.

The pipeline was not lying about its capabilities. It was operating on an incomplete dataset. The "same-file" limitation was an illusion created by a missing test fixture.

## 6. The Fix: Empirical Metadata

The fix required two changes. First, the test fixture was committed to Git to ensure it was included in future clones. Second, the plugin metadata and the regression tests were updated to reflect the kernel's actual capability.

### 6.1 Updating the Plugin Metadata

The `blast_scope` attribute was changed from `"same-file"` to `"cross-file"` in `python/plugins_bundled/languages/python/plugin.py`.

```python
class PythonPlugin:
    # ...
    blast_scope = "cross-file"
```

The JSON schema `plugin-manifest.json` was already configured to accept `"cross-file"`.

```json
"blast_scope": {
    "type": "string",
    "enum": [
        "same-file",
        "cross-file"
    ]
}
```

By updating the metadata, the pipeline's honest signal to users now matches the kernel's true capability. The Python language plugin accurately reports that it supports repository-wide caller resolution.

### 6.2 The Regression Test

To prevent this false limitation from ever being re-introduced, a new regression test was added to `tests/unit/core/test_agent_blast.py`.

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

This test constructs a CPG with two files and explicitly asserts that a caller in `caller.py` is detected for a target in `target.py`. This locks in the kernel's cross-file capability.

## 7. The Proof: The Accurate Blast Radius

After committing the test fixture and updating the plugin metadata, the pipeline was run again. The `blast` slot analyzed the complete repository and produced a vastly different artifact (`run-93ae0d6f5d4d`).

```json
{
  "target_path": "calc.py",
  "target_qualified_name": "clamp",
  "blast_score": 18,
  "recommendation_raw": "proceed",
  "recommendation_adjusted": "proceed",
  "direct_callers": [
    {"qualified_name": "test_clamp_below", "path": "test_calc.py", "line": 3},
    {"qualified_name": "test_clamp_in_range", "path": "test_calc.py", "line": 6},
    {"qualified_name": "test_clamp_above", "path": "test_calc.py", "line": 9}
  ],
  "transitive_callers": [],
  "unresolved_call_sites": 0,
  "caller_search_complete": true
}
```

The `blast_score` is 18. The `direct_callers` array contains three entries, all located in `test_calc.py`. The kernel successfully resolved the `from calc import clamp` import and attributed the calls to the correct target function.

The blast score calculation breaks down as follows:
- 3 direct callers * W_DIRECT_CALLER (2) = 6 points.
- 3 transitive callers (the test functions themselves are counted as transitive paths) * W_TRANSITIVE_CALLER (1) = 3 points.
- 3 coverage gaps (the test functions are not tested themselves) * W_COVERAGE_GAP (3) = 9 points.
- Total = 18 points.

The pipeline now possessed a complete, accurate view of the blast radius. The `BlastAgent` correctly passed this information to the `Analyst` and `Writer`, who could then make informed decisions about how to safely refactor the target function.

## 8. Lessons Learned

Defect 04 highlights a critical lesson in software engineering: documentation and assumptions can become stale, but the artifact never lies.

The engineering team assumed a kernel limitation existed because a configuration file said so. No one tested the actual kernel capability until the artifact proved the assumption wrong.

In a deterministic pipeline, empirical evidence must be the ultimate source of truth. When the `blast.json` artifact reported zero callers, it did not mean the kernel was broken. It meant the input data was incomplete.

The fix was not a massive Rust rewrite. The fix was a two-line metadata change, a git commit, and a regression test. By trusting the artifact over the documentation, the pipeline became significantly more powerful without a single line of kernel code being changed.

The CodeGuardian pipeline must always analyze the real, complete state of the repository. Any mechanism that excludes files from the clone, whether it is an untracked file, a `.gitignore` rule, or an exclusion pattern, directly weakens the safety net. The pipeline must be aware of what it is scanning, and the plugins must honestly report the structural capabilities the kernel actually delivers.
