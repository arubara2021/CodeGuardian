# Procedural skills

A skill is a reusable pattern the pipeline learned from a run, or that a
human authored. It is stored as a `SKILL.md` with YAML frontmatter and a
Markdown body. The frontmatter is the contract; the body is the guidance a
model reads when the skill is retrieved.

## The frontmatter contract

`schemas/skill.json` v1.1 is `additionalProperties: false`. A key that is
not listed there fails admission. There is **no** top-level `version`,
`author`, or `license` — `license` lives inside `provenance`.

### Required

| Field | Constraint |
|---|---|
| `name` | `^[a-z0-9-]+$` — lowercase letters, digits, hyphens |
| `description` | string |
| `trigger` | string — when to use this skill |
| `skill_type` | `refactor_pattern` \| `test_pattern` \| `language_rule` \| `project_convention` |
| `language` | string |
| `state` | `draft` \| `trial` \| `active` \| `stable` \| `retired` \| `stale` \| `archived` |

### Optional

| Field | Constraint |
|---|---|
| `effectiveness` | number in `[0, 1]` |
| `total_uses`, `total_successes` | integer `>= 0` |
| `created_at`, `last_used_at` | RFC 3339 date-time |
| `prerequisites` | array of skill names, each `^[a-z0-9-]+$` |
| `provides`, `consumes` | array of capability labels |
| `supersedes` | array of skill names, each `^[a-z0-9-]+$` |
| `provenance` | object; requires `source_runs`, `authored_by`, `commit_hash` |
| `permission_manifest` | object; requires `filesystem`, `network` |
| `extensions` | free-form object |

`provenance.authored_by` is `skill_curator` or `human`. `provenance` itself
is `additionalProperties: false`: only `source_runs`, `authored_by`,
`commit_hash`, and `license`.

`permission_manifest.filesystem` is `none`, `sandbox_only`, `read_only`, or
`full`. Any executable asset a skill references is bounded by this manifest,
intersected with the calling agent's authority. Authority only narrows.

## Lifecycle

```text
draft -> trial -> active -> stable -> retired
```

A skill is promoted by evidence, not by assertion. `trial_runs_before_active`
defaults to 3: a skill must survive three real runs before it is trusted in
production retrieval. `retire_threshold` (0.3) and `retire_after_runs` (20)
retire a skill whose effectiveness decays. Every transition is recorded.

`cg skill list`, `cg skill inspect <name>`, `cg skill promote <name>`, and
`cg skill retire <name>` drive the lifecycle from the CLI.

## Admission

Every candidate passes the admission scanner before it is stored. It rejects
prompt-injection markers, invisible Unicode, shell substitution, and
exfiltration patterns. A skill body is model-facing text; a hostile one is an
attack on every future run that retrieves it.

`admission_strict = true` in `[skills]` promotes warnings to blocks. It is off
by default because benign bodies trip `long_line` and `external_url`.

## Authoring one

1. Copy an example from `examples/skills/`.
2. Change `name`, `description`, `trigger`, and the body.
3. Set `state: draft`. A hand-authored skill has not earned `active`.
4. Replace `provenance.commit_hash` with the commit the pattern came from.
   The examples carry an explicit placeholder, not a real hash.
5. Validate the frontmatter against `schemas/skill.json` before committing.

## Retrieval is bounded

Retrieval seeds lexically, optionally blends a local embedding, optionally
reranks with a cross-encoder, and hydrates bodies under a token budget
(`retrieval_token_budget`, default 3000). Every stage degrades rather than
fails, and `stages_run` records which ran. An empty result is tagged so a
caller can tell an empty library from a query that matched nothing.
