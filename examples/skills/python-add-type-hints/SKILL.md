---
name: python-add-type-hints
description: Annotate a Python function's parameters and return without changing its runtime behavior.
trigger: The directive asks for type hints on a Python function that has none, or has partial annotations.
skill_type: refactor_pattern
language: python
state: draft
provides:
  - type-annotation
consumes:
  - python-function-body
provenance:
  source_runs: []
  authored_by: human
  commit_hash: unset-example-skill
permission_manifest:
  filesystem: read_only
  network: false
---

# Add type hints to a Python function

## When this applies

The target is a Python function whose parameters or return type are
unannotated, and the directive asks for annotations. This is a
behavior-preserving change: annotations are evaluated at definition time
and, apart from `__annotations__`, do not alter what the function does.

## Read the body first

Retrieve the full function body before writing anything. An annotation
inferred from the signature alone is a guess. A parameter named `timeout`
might be an `int`, a `float`, or `None`; only the body tells you.

If the body accepts `None` for a parameter, the annotation is
`T | None`, not `T`. If it returns different types on different branches,
the return annotation is the union, not the most common one.

## What to output

The entire refactored function, from `def` through the last line of the
body. Nothing before it, nothing after it. No imports, no surrounding
module code, no test file.

If an annotation needs a name that is not already imported, do not add the
import — your output is one function. Use a string annotation
(`"Decimal"`) or refuse and name the missing import. Adding a module-level
import is outside the output contract and the splice will drop it.

## Preservation rules

- Do not remove a parameter a caller passes.
- Do not reorder positional parameters.
- Do not rename a parameter — callers may pass it by keyword.
- Do not add a parameter unless the directive explicitly asks for it.
- An output byte-identical to the input is a refusal, not a result.

## Annotating `self` and `cls`

Leave `self` and `cls` unannotated. Annotating them adds noise and can
create a forward-reference cycle with the enclosing class.

## When to refuse

Refuse with a single line beginning `REFUSED:` when:

- the body cannot be retrieved, so the types would be guessed;
- the function is dynamically typed in a way annotations cannot express
  without `Any` everywhere, which adds no information;
- the directive is ambiguous about which of two signatures is wanted;
- a caller in the blast report would break under the annotation you would
  write.

Behavior preservation wins over the directive. Refuse rather than break a
caller.

## Verification

The characterization test the Tester wrote must still pass. Annotations do
not change behavior, so a test that fails after this change means the
change was not annotation-only.
