
# The Rust Kernel

CodeGuardian is built on a hybrid architecture. While the Python engine handles orchestration and model interactions, the Rust kernel handles structural analysis, safety enforcement, and performance-critical operations.

The Rust kernel is not a monolithic binary. It is a collection of specialized crates (`codeguardian-kernel`, `codeguardian-blast`, `codeguardian-sandbox`, `codeguardian-policy`) that are compiled into a native extension for in-process execution, or run as a daemon for out-of-process isolation.

This document provides a comprehensive deep dive into the architecture, algorithms, and data structures of the Rust kernel. It explains how CodeGuardian parses source code, builds its structural models, calculates risk, and enforces sandbox isolation.

## 1. Why Rust?

The decision to build the core analysis and safety layers in Rust is driven by three architectural principles:

1.  **Memory Safety:** CodeGuardian parses untrusted source code from arbitrary repositories. Rust's ownership model and lack of a garbage collector guarantee that parsing a malformed or malicious file will not result in buffer overflows, use-after-free vulnerabilities, or memory leaks.
2.  **Determinism:** Language models are stochastic. The structural analysis must be deterministic. The same repository at the same commit must produce the exact same Code Property Graph and the exact same blast radius. Rust's predictable performance and strict type system ensure that outputs are byte-for-byte reproducible.
3.  **Performance:** Building a graph that merges AST, CFG, and PDG data for a million-line codebase is computationally expensive. Rust's zero-cost abstractions and lack of runtime overhead allow the kernel to build and query these graphs in milliseconds.

## 2. The Parser and AST (`codeguardian-kernel`)

The parsing layer is the foundation of the structural analysis. It is the only part of the system that knows Tree-sitter exists.

### 2.1 The `GrammarSource` Abstraction

CodeGuardian does not hardcode language support. It abstracts the parsing logic behind the `GrammarSource` trait. This trait allows the kernel to parse any language that implements the three required methods: `grammar()`, `classify()`, and `name()`.

Built-in languages (Python, TypeScript, JavaScript, Java, Go, Rust, C, C++) are compiled directly into the kernel. Third-party languages can be loaded at runtime via dynamic shared libraries (`.so` on Linux, `.dylib` on macOS) using the `libloading` crate.

### 2.2 The `AstArena` Data Structure

When Tree-sitter parses a file, it produces a highly nested tree of nodes. Allocating a Rust struct or enum for every node in this tree would be computationally expensive and memory-intensive.

Instead, the kernel flattens the tree into a continuous `Vec` of nodes called an `AstArena`.

```rust
// rust/crates/codeguardian-kernel/src/ast.rs
pub struct AstArena {
    nodes: Vec<AstNode>,
    strings: Vec<String>,
    // ...
}
```

Every node in the tree is assigned a `u32` integer index. Instead of holding pointers to children, a node holds the index of its `parent`, its `first_child`, and its `next_sibling`. This structure is incredibly cache-friendly. Navigating the tree is as simple as reading a `u32` index and jumping to that position in the contiguous array.

### 2.3 Error Recovery and Depth Limits

Language models often generate code that is syntactically valid but malformed. The parser must handle this gracefully. Tree-sitter inserts `ERROR` and `MISSING` nodes to repair the parse. The Rust kernel preserves these nodes in the AST and flags the file as having parse errors.

To prevent pathological inputs from crashing the kernel, the parser enforces a strict `MAX_DEPTH` of 500. If a file is nested more than 500 levels deep, the parser returns a `TreeTooDeep` error rather than overflowing the call stack.

## 3. The Code Property Graph (`cpg.rs`)

The Code Property Graph (CPG) is the unified model that merges four distinct program analyses into a single, queryable graph. It is the most complex component in the Rust kernel.

### 3.1 Graph Components

The CPG is a directed, edge-labeled multigraph. It consists of nodes (`CpgNode`) and edges (`CpgEdge`).

- **Nodes:** A `CpgNode` stores the syntax kind (e.g., `FunctionDef`, `If`, `Call`), the file ID, the start/end byte offsets, the start row/column, and the interned name ID. Nodes do not contain pointers to other nodes.
- **Edges:** A `CpgEdge` stores the `src` node ID, the `dst` node ID, the `EdgeKind` (AST, CFG, PDG, Call), and a label (for call resolution).

The CPG merges four layers of analysis into one graph:

| Layer | Edge Kind | What It Captures |
|---|---|---|
| **AST** | `Ast` | Syntactic parent-to-child structure. |
| **Call Graph** | `Call` | Resolved function call sites. |
| **CFG** | `CfgNormal`, `CfgTrue`, etc. | Control flow paths between statements. |
| **PDG** | `ControlDependence`, `DataDependence` | Program dependence (who relies on who). |

### 3.2 The Wire Format

The CPG is stored in memory as a set of parallel arrays (`Vec<CpgNode>`, `Vec<CpgEdge>`, `Vec<String>`). When the graph needs to be saved to disk or passed between processes, it is serialized into a highly optimized binary wire format.

The format begins with a 64-byte header:

```text
offset  size  field
0       4     magic, b"CGCP"
4       2     format_version, u16 = 1
6       2     header_size, u16 = 64
8       4     flags, u32, bit 0 = incremental
12      8     node_count, u64
20      8     edge_count, u64
28      8     payload_offset, u64 = 64
36      8     payload_length, u64
44      8     payload_checksum, u64 (FNV-1a of the payload)
```

The payload follows the header and contains four sections: nodes, edges, strings, and file paths. Each section is preceded by a `u32` count, allowing the reader to validate the data. A checksum is computed using the FNV-1a 64-bit algorithm, ensuring that a corrupted file is rejected immediately.

## 4. Control Flow Graph (`cfg.rs`)

The Control Flow Graph (CFG) is built for one function at a time. It models the paths of execution through the function's statements.

### 4.1 CFG Construction

The CFG builder traverses the AST nodes of a function body. It defines a sub-CFG for every control flow statement and threads them together.

- **If/Elif/Else:** The `If` node becomes the entry. An edge labeled `CfgTrue` goes to the `then` block, and a `CfgFalse` edge goes to the `else` block.
- **Loops (For/While):** The loop header is the entry. A `CfgTrue` edge goes to the body. A `CfgLoopBack` edge goes from the end of the body back to the header. A `CfgNormal` edge exits the loop.
- **Try/Except:** The try body flows normally. An `Exception` edge goes from the try body to each handler.
- **Terminators:** A `return`, `raise`, `break`, or `continue` statement has no outgoing edges within the current block. They are captured as `ExitKind::Return`, `ExitKind::Break`, etc., and threaded to the correct enclosing block.

### 4.2 The `Block` Abstraction

Building a CFG requires tracking where control flows after a statement. The builder uses a `Block` struct.

```rust
struct Block {
    entry: u32, // The entry node
    exits: Vec<(u32, ExitKind)>, // The nodes where control leaves, and how
}
```

When block A is threaded to block B, the builder iterates through A's exits. Every `Normal` exit is linked to B's entry with a `Normal` edge. Every `Break` exit is linked to B's entry with a `Break` edge. Every `Return` exit is passed up to the parent block.

## 5. Program Dependence Graph (`pdg.rs`)

The PDG models semantic dependencies. It answers the question: "If I change this statement, what other statements are affected?"

The PDG is built over the CFG and computes two types of dependencies: Control Dependence and Data Dependence.

### 5.1 Control Dependence

Control dependence is derived from the post-dominator tree of the CFG.

A node `B` is control-dependent on node `A` if `A` has multiple successors, and `B` can be reached from one successor but not another. In simpler terms, `A` is the `if` statement and `B` is the statement inside the `if` block.

The algorithm computes the immediate post-dominator (IPDOM) of every node. It uses the Cooper-Harvey-Kennedy algorithm, which is highly efficient for this type of graph.

To ensure a single root for the post-dominator tree, the algorithm inserts a virtual exit node `VIRTUAL_EXIT` (`u32::MAX - 1`). Every terminal node (like a `return` or `raise`) gets an edge to this virtual exit.

### 5.2 Data Dependence

Data dependence is derived from intra-function reaching definitions.

A node `B` is data-dependent on node `A` if `A` defines a variable, and `B` uses that variable, and there is a path from `A` to `B` that does not pass through another definition of that variable.

The algorithm runs a standard dataflow analysis:
1. **GEN:** The variables a statement defines.
2. **KILL:** The variables a statement overwrites.
3. **IN/OUT sets:** The sets of definitions reaching the start and end of a statement.

The algorithm iterates over the CFG until it reaches a fixed point. Once stable, it emits a `DataDependence` edge from every reaching definition to its use.

### 5.3 Determinism Guarantee

Dataflow analysis relies on `HashMap` and `HashSet`. The iteration order of these containers in Rust is randomized across processes. If the PDG emitted edges in a random order, the serialized CPG file would change on every build, breaking the audit chain.

To guarantee determinism, the kernel sorts the edges before returning them.

```rust
edges.sort();
edges.dedup();
```

The edges are sorted by `(from, to, kind)`. Two builds of the same repository at the same commit will produce byte-for-byte identical PDG edges.

## 6. Incremental Updates (`incremental.rs`)

Building a full CPG for a large repository takes minutes. CodeGuardian avoids this cost on every run by updating the graph incrementally.

When a single file changes, the `apply_incremental` function updates the graph without re-parsing the rest of the repository. It implements a strict 7-step algorithm:

1. **Look up the file:** Find the `file_id` of the changed file.
2. **Collect inbound edges:** Find every edge from other files that points into the changed file.
3. **Compact nodes:** Remove the nodes belonging to the changed file. Create a mapping from old node IDs to new node IDs for the surviving nodes.
4. **Remap edges:** Update the `src` and `dst` of every surviving edge using the mapping.
5. **Parse new content:** Parse the changed file and append its new nodes and edges to the graph.
6. **Re-resolve inbound edges:** For every saved inbound edge, check if the symbol it pointed to still exists in the new version of the file. If it does, update the edge's `dst` to the new node ID. If it doesn't, drop the edge.
7. **Deduplicate:** Remove duplicate edges.

This algorithm ensures that the graph remains consistent without a full rebuild. The invariant it protects is that no edge survives with a `dst` that points to a removed node.

## 7. Blast Radius Analysis (`codeguardian-blast`)

The Blast Radius Engine traverses the CPG to calculate the risk of a refactor. It consists of four distinct analysis modules.

### 7.1 Contract Violations (`contracts.rs`)

A contract violation exists when a caller relies on an assumption that the target does not guarantee. Detecting this without type information requires syntactic analysis.

The engine looks for a specific pattern: a caller that binds the target's return value to a variable and then immediately dereferences it using a Subscript or Attribute, without first checking if the value is `None`. The engine uses the PDG to determine if the dereference is control-dependent on an `If` node that references the variable.

### 7.2 Coverage Gaps (`coverage.rs`)

A coverage gap exists when a caller is not reached by any test file. The engine identifies test files using naming conventions (e.g., `test_*.py` or `*.test.ts`). It then traces `Call` edges forward from every function in a test file to mark the reachable nodes. Any caller not in this covered set is reported as a gap.

### 7.3 The Blast Score (`score.rs`)

The blast score is a single integer from 0 to 100 that summarizes risk. It is a weighted sum of four components:

```rust
pub fn compute_blast_score(
    direct_callers: u32,
    transitive_callers: u32,
    contract_violations: u32,
    coverage_gaps: u32,
) -> u32 {
    let raw = direct_callers.saturating_mul(W_DIRECT_CALLER) // 2
        .saturating_add(transitive_callers.saturating_mul(W_TRANSITIVE_CALLER)) // 1
        .saturating_add(contract_violations.saturating_mul(W_CONTRACT_VIOLATION)) // 8
        .saturating_add(coverage_gaps.saturating_mul(W_COVERAGE_GAP)); // 3
    raw.min(100)
}
```

The score saturates at 100, ensuring that an extreme number of callers cannot overflow the integer.

### 7.4 The Recommendation Gate (`recommendation.rs`)

The recommendation gate translates the numerical blast score into an actionable decision.

- **Proceed (Score < 31):** The change is safe. The pipeline refactors the target in isolation.
- **Review (Score 31-70):** The change has risk. The pipeline expands the context to include callers and their contract assertions.
- **Block (Score >= 71):** The change is highly dangerous. The pipeline halts and requires user override.

Critical contract violations override the score. Even if the score is low, one critical contract violation forces the recommendation to `Review`. Three critical violations force `Block`.

## 8. Sandbox Backend (`codeguardian-sandbox`)

The sandbox is the execution environment for untrusted code. It is abstracted behind the `SandboxBackend` trait.

```rust
#[async_trait]
pub trait SandboxBackend: Send + Sync {
    async fn create(&self, spec: &SandboxSpec) -> Result<SandboxHandle, SandboxError>;
    async fn execute(&self, handle: &SandboxHandle, request: &ExecutionRequest) -> Result<ExecutionResult, SandboxError>;
    async fn destroy(&self, handle: SandboxHandle) -> Result<(), SandboxError>;
    fn supports_language(&self, language: &str) -> bool;
    fn resource_limits(&self) -> ResourceQuota;
}
```

The kernel includes implementations for Bubblewrap (Linux), Seatbelt (macOS), Docker, and Firecracker.

### 8.1 Environment Sanitization

When a command is executed in the sandbox, it cannot inherit the host environment. The caller can provide a custom environment via `ExecutionRequest.env`, but the kernel sanitizes it.

A fixed list of variables is strictly forbidden. These variables can be used to hijack the execution flow before the sandboxed program even starts.

```rust
pub const FORBIDDEN_ENV_KEYS: &[&str] = &[
    "LD_PRELOAD", // Loads an arbitrary shared library
    "LD_LIBRARY_PATH",
    "DYLD_INSERT_LIBRARIES",
    "PYTHONPATH", // Hijacks module imports
    "NODE_OPTIONS",
    "BASH_ENV", // Sourced by bash before the script runs
    // ...
];
```

If a caller attempts to set `LD_PRELOAD`, the sandbox rejects the request immediately.

### 8.2 Output Truncation

A malicious program could attempt to exhaust the host's memory by printing gigabytes of text to standard output. To prevent this, the sandbox enforces a strict `MAX_OUTPUT_BYTES` limit (16 MB).

If a process writes more than 16 MB to `stdout` or `stderr`, the excess bytes are discarded. The `ExecutionResult` flags the truncation using the `output_truncated` boolean. The pipeline records this truncation in the audit log, indicating that the output was cut off.
