# Quickstart Guide

This guide takes you from a freshly installed CodeGuardian environment to a completed, end-to-end refactoring run.

CodeGuardian is not a chat interface. It is an autonomous pipeline. You do not converse with the model to get a result. You provide a target, a directive, and a repository. The pipeline then executes a deterministic sequence of eleven slots, writes a diff, verifies it with independent models, and seals a cryptographic audit chain.

This guide is designed to be executed sequentially. Every command is exact. Every expected output is documented so you know exactly what is happening at each stage.

## 1. Prepare the Test Repository

CodeGuardian analyzes real Git repositories. It does not operate on isolated files or uncommitted changes. The very first step of the pipeline is to clone the repository into an isolated sandbox. If your files are not committed to Git, they will not exist in the sandbox.

For this quickstart, we will create a minimal test repository. We will create a small Python file with a function that lacks type hints.

### Step 1.1: Create the Directory
Open your terminal and create a new directory for the test project.

```bash
mkdir -p ~/cg-demo
cd ~/cg-demo
```

### Step 1.2: Create the Target File
Create a Python file named `calc.py`. This file contains a `clamp` function. The function does not have type annotations. It takes three parameters and returns a value.

```bash
cat > calc.py << 'EOF'
def clamp(value, low, high):
    """Bound value into [low, high]."""
    if value < low:
        return low
    if value > high:
        return high
    return value
EOF
```

### Step 1.3: Create the Test File
CodeGuardian's Tester agent will write its own characterization tests. However, it is good practice to have a baseline test file in the repository to ensure the project is healthy.

```bash
cat > test_calc.py << 'EOF'
from calc import clamp

def test_clamp_below():
    assert clamp(0, 1, 10) == 1

def test_clamp_in_range():
    assert clamp(5, 1, 10) == 5

def test_clamp_above():
    assert clamp(20, 1, 10) == 10
EOF
```

### Step 1.4: Initialize Git
This is the most critical step. CodeGuardian uses `git clone` to create the sandbox. If you do not initialize Git and commit your files, the sandbox will be empty. The pipeline will fail with a `FILE_NOT_FOUND` error during the reconnaissance phase.

```bash
git init
git add calc.py test_calc.py
git commit -m "Initial commit with calc module"
```

## 2. Configure the Environment

CodeGuardian requires at least one LLM provider to function. The pipeline routes different phases to different models based on their capability requirements. The Writer and the three Verifiers require the highest capability tier.

For this quickstart, we will assume you are using a cloud provider (like Groq). If you are using a local model via Ollama or llama.cpp, set the `base_url` in your `config.toml` and skip the API key export.

### Step 2.1: Export the API Key
Export your API key to the environment. This ensures the daemon can authenticate with the provider.

```bash
export GROQ_API_KEY="your-api-key-here"
```

### Step 2.2: Set the Model Timeout
If you are using a cloud provider, the default 60-second timeout is sufficient. If you are using a local model, you must increase this timeout. CPU inference takes time.

```bash
export CODEGUARDIAN_MODEL_TIMEOUT_S=600
```

### Step 2.3: Generate the Configuration
CodeGuardian reads its configuration from `~/.codeguardian/config.toml`. You can generate a minimal configuration by copying the example file.

```bash
mkdir -p ~/.codeguardian
cp examples/configs/minimal.toml ~/.codeguardian/config.toml
```

By default, the `sandbox_backend` is set to `"auto"`. On Linux, this will use `bubblewrap`. On macOS, it will use `seatbelt`.

### Step 2.4: Start the Daemon
CodeGuardian runs as a headless daemon. The Rust CLI (`cg`) communicates with the Python daemon over a local WebSocket connection. You must start the daemon before you can run the pipeline.

```bash
cg daemon start
```

You will see output confirming that the daemon is online and listening on a specific port.

```text
Daemon restarted: ONLINE | endpoint=ws://127.0.0.1:48910/rpc | pid=12345 | lockfile=~/.codeguardian/daemon.json
```

### Step 2.5: Verify the Environment
Run the health check to ensure the Python runtime, SQLite database, providers, and sandbox backend are all working correctly.

```bash
cg config doctor
```

Look for the `"ok": true` field in the output. If any component fails, revisit the Installation Guide.

## 3. Execute the Pipeline

Now that the environment is configured and the daemon is running, you can execute the pipeline.

### Step 3.1: The Run Command

The `cg run` command is the entry point for the pipeline.

```bash
cg run --repo ~/cg-demo --target calc.py:clamp --directive "add type hints" --json
```

Let us break down the arguments:

- `--repo ~/cg-demo`: The absolute path to the Git repository.
- `--target calc.py:clamp`: The target file and the specific symbol within that file.
- `--directive "add type hints"`: The natural language instruction for the refactor.
- `--json`: Instructs the CLI to return a machine-readable JSON projection instead of a human-readable text UI.

### Step 3.2: What Happens Next

When you press Enter, the CLI will return a start acknowledgement containing a `run_id`. This ID is your handle to the execution.

```json
{
  "action_id": "act-1234567890",
  "passed": true,
  "projection": {
    "active_slot": null,
    "run_id": "run-abc123def456",
    "status": "running",
    ...
  },
  "run_id": "run-abc123def456",
  "status": "started"
}
```

If you did not pass the `--json` flag, the CLI would display a live, updating terminal UI showing the progress of the pipeline. However, the JSON projection provides the exact same information in a parseable format.

## 4. Watch the Pipeline Execute

The pipeline is not a single API call to a language model. It is an eleven-slot sequence. Each slot performs a specific function. As the pipeline executes, the state is persisted to the SQLite database and streamed to the daemon.

To see the progress of the run, you can query the projection.

```bash
cg run --projection run-abc123def456
```

The output will show the progress of each slot. Here is what happens in each slot.

### Phase 1: Reconnaissance (`recon`)
The Rust kernel reads the entire repository and builds a Code Property Graph (CPG). It parses the Python syntax and constructs a mathematical graph of every file, class, and function.

### Phase 2: Blast Radius (`blast`)
The Blast Radius Engine traverses the CPG. It finds all direct callers of `clamp`. It identifies the contract assertions that the callers assume. It computes the blast score. In our test repository, it will find the three test functions in `test_calc.py`.

### Phase 3: Planning (`analyst`)
The Analyst agent reads the target file and the blast radius report. It selects the context pack (which files the model needs to see). It generates a `RefactorSpec` which defines the changes required to add type hints.

### Phase 4: Safety Net (`tester`)
The Tester agent writes a characterization test. It generates a new file (`cg_characterization_test.py`) containing assertions that lock in the current behavior of `clamp`. It runs this test in the sandbox against the original code. It must pass.

### Phase 5: Synthesis (`writer`)
The Writer agent receives the RefactorSpec, the context pack, and the characterization test. It generates the refactored code. For this target, it will add type annotations (e.g., `value: int, low: int, high: int`).

### Phase 6: Sandbox Verification (`sandbox_verify`)
The deterministic gate runs. It splices the Writer's candidate into the target file. It runs `mypy` to check for static type errors. It runs `pytest` to check the characterization test. If either fails, the pipeline halts or retries.

### Phase 7, 8, 9: Independent Verification
If the sandbox verifies the candidate, the diff is passed to three independent verifiers: Correctness, Security, and Contract. These verifiers are drawn from a different model family than the Writer. They evaluate the diff to ensure the change is semantically safe.

### Phase 10: Skill Curator (`skill_curator`)
The Skill Curator reviews the run trajectory and the verifier verdicts. It produces a markdown skill that summarizes the successful refactoring pattern. This skill can be used in future runs.

### Phase 11: Project Test Suite (`project_test_suite`)
The pipeline runs the repository's native tests (the tests in `test_calc.py`) against the original code. This establishes that the baseline repository was healthy before the refactor was applied.

## 5. Inspect the Results

When the run completes, the status of every slot changes from `"running"` to `"completed"`. The CLI will return the final projection.

To inspect the final state, you can use the `cg audit` command.

```bash
cg audit run-abc123def456
```

This command verifies the cryptographic hash chain of the audit log. If no entries were tampered with, it prints the status.

```text
Audit Chain: SEALED (SHA-256 VERIFIED) | run=run-abc123def456 | entries=20 | 10ms
  Log Path:     /home/user/.codeguardian/runs/run-abc123def456/audit.jsonl
  Genesis Hash: 83e53d2ec97e5d67c0f2fcd3f2d65292189cd484b25d143a78082fa394a80be5
  Chain Tip:    a769534460d3b497f673332b884d8f0e37477e8cefbd84a023b2cd674a2cde8f
```

### 5.1 Reading the Artifacts

Every phase writes its output to an artifact directory. The path is deterministic based on the repository and the run ID.

```bash
ls ~/.codeguardian/artifacts/repos/*/runs/run-abc123def456/slots/
```

You will see JSON files for each slot. The most important files are:

- `blast.json`: The blast radius report, showing the callers and the risk score.
- `tester.json`: The characterization test generated by the model.
- `writer.json`: The refactored candidate source.
- `sandbox_verify.json`: The result of `mypy` and `pytest` inside the sandbox.

### 5.2 Viewing the Diff

The Writer's changes are not applied to your working tree. You must explicitly view the diff. The diff is written to `diff.patch` in the artifact directory.

```bash
cat ~/.codeguardian/artifacts/repos/*/runs/run-abc123def456/diff.patch
```

You will see the exact lines that were changed.

```diff
--- a/calc.py
+++ b/calc.py
@@ -1,4 +1,4 @@
-def clamp(value, low, high):
+def clamp(value: int, low: int, high: int) -> int:
     """Bound value into [low, high]."""
     if value < low:
         return low
```

### 5.3 Applying the Change

If the verifiers passed the diff and you are satisfied with the change, you can apply it to your working tree. This requires the `--apply` flag.

```bash
cg run --repo ~/cg-demo --target calc.py:clamp --directive "add type hints" --apply
```

When you use `--apply`, the pipeline will run the exact same eleven slots. If the run reaches the end, it will write the diff to the repository and commit it. The commit message is generated by the Reporter.

## 6. Understanding the Guarantee

You have just run an autonomous refactoring agent. But this is not a standard chatbot. It did not just generate text based on a prompt. It executed a deterministic pipeline.

The pipeline did not trust the language model.

The Analyst agent produced a context pack. The Tester agent produced a characterization test. The Writer agent produced a candidate.

When the candidate was produced, the `sandbox_verify` slot did not ask the model if the code was correct. It ran `mypy`. It ran `pytest`. If the tool failed, the pipeline recorded a failure.

The three independent verifiers did not share the Writer's context. They evaluated only the diff. Their verdicts were recorded in the audit log.

If the Writer had generated code that broke the behavior of `clamp`, the characterization test would have failed. If the Writer had used `object` annotations instead of `int`, `mypy` would have failed. The pipeline would have recorded the failure and halted.

The result is not just a refactored function. It is a verifiable, auditable proof that the behavior was preserved. The audit log ensures that no entry can be altered without detection. The independent verifiers ensure that no semantic drift was silently endorsed.

This is the value of CodeGuardian. It does not replace the developer. It provides a structural, deterministic safety net that allows autonomous agents to operate safely on enterprise legacy code.
