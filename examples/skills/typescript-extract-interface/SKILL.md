---
name: typescript-extract-interface
description: Extract a TypeScript object's shape into a named interface without changing runtime behavior.
trigger: The directive asks to name or extract the structural type of a TypeScript parameter, return value, or object literal.
skill_type: refactor_pattern
language: typescript
state: draft
provides:
  - type-extraction
consumes:
  - typescript-function-body
provenance:
  source_runs: []
  authored_by: human
  commit_hash: unset-example-skill
permission_manifest:
  filesystem: read_only
  network: false
---

# Extract a TypeScript interface

## When this applies

A function parameter or return value carries an inline object type, and the
directive asks for that shape to become a named interface. Interfaces are
erased at compile time, so this is a type-level change with no runtime
effect.

## The blast radius is same-file

Every bundled language plugin declares `blast_scope: same-file` because the
kernel's cross-file call resolution is incomplete. For TypeScript this
matters more than for most languages: an exported interface is consumed
across module boundaries, and the blast report will not show those
consumers.

Before extracting, use `call-graph-slice` to see the callers the kernel
*can* resolve, and treat that list as a lower bound. If the target is
exported, say so in your reasoning and prefer a non-breaking shape.

## What to output

The interface immediately above the refactored function. Both are part of
the output; the runtime splices both. Nothing else — no imports, no other
declarations.

```ts
interface Options {
  timeout: number;
  retries?: number;
}

function request(url: string, options: Options): Promise<Response> {
  // unchanged body
}
```

## Preservation rules

- Optional stays optional. A property the body reads with a fallback is
  `prop?: T`, not `prop: T`.
- Do not narrow a type. If the body handles `string | number`, the
  interface keeps the union.
- Do not add `readonly` unless the directive asks; it can break a caller
  that assigns to the property.
- Keep the parameter name and position. Callers pass it unchanged.
- An output byte-identical to the input is a refusal.

## When to refuse

Refuse with a single line beginning `REFUSED:` when:

- the object's shape depends on a generic the function does not name, so
  the interface would need type parameters the directive did not specify;
- the shape is a mapped or conditional type whose extraction changes
  assignability;
- the target is exported and the blast report cannot show its consumers,
  and the directive does not say whether a breaking change is acceptable.

## Verification

The characterization test must still pass. A type-only extraction cannot
change a runtime assertion; a failing test means the change was not
type-only.
