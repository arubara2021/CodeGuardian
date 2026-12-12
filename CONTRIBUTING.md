# Contributing to CodeGuardian

The full contribution guide lives in the documentation tree:

**[docs/contributing/CONTRIBUTING.md](./docs/contributing/CONTRIBUTING.md)**

That document is the definitive contract. It covers the contribution rules, the development environment, the git workflow, the pull request gates, the plugin manifest requirements, code ownership, and the security disclosure policy.

GitHub surfaces this file when someone clicks **Contributing** on the repository page. The redirect above exists so that link lands somewhere useful. All edits belong in `docs/contributing/CONTRIBUTING.md`, not here.

---

## Quick links

| Document | Purpose |
|---|---|
| [`docs/contributing/CONTRIBUTING.md`](./docs/contributing/CONTRIBUTING.md) | The contribution contract, the PR gates, and the plugin rules |
| [`docs/contributing/development.md`](./docs/contributing/development.md) | The development guide: build system, test hierarchy, debugging |
| [`.github/PULL_REQUEST_TEMPLATE.md`](./.github/PULL_REQUEST_TEMPLATE.md) | The exact checklist every PR must satisfy |
| [`CODE_OF_CONDUCT.md`](./CODE_OF_CONDUCT.md) | The Contributor Covenant 2.1 |
| [`SECURITY.md`](./SECURITY.md) | How to report a vulnerability |
| [`docs/git-workflow.md`](./docs/git-workflow.md) | Branch naming, commit format, and PR process |
| [`docs/decisions/`](./docs/decisions/) | The five architectural decision records |
| [`docs/the-audit/`](./docs/the-audit/) | The post-mortems for the six defects the test suite missed |

---

Before opening a pull request, run `just ci`. It executes the full gate: Python lint, Rust lint, unit and contract tests, integration tests, end-to-end tests, the cross-phase sweep, and schema validation. A pull request that fails any step will be blocked.
