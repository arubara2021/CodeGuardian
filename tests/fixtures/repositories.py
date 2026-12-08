"""Spec-driven fixture repositories.

A fixture repository is generated from a mapping of relative paths to
file contents, not from a directory checked into the tree. Adding a
scenario means adding a dictionary, and a reader can see the entire
input in one place instead of walking a fixture directory.

The repositories are deliberately tiny — five to ten files. Graph
construction on a real repository costs seconds on a Windows-mounted
filesystem; a gate that takes minutes to set up is a gate that gets
skipped. A small repo still exercises the real parser, the real symbol
table, and the real caller graph, which is what the pipeline needs.

Git initialisation is attempted and its outcome recorded. A machine
without git, or without a configured identity, still gets a usable
source tree; ``BuiltRepo.head_commit`` is ``None`` and the caller decides
whether that matters for its assertion. Nothing here silently pretends
a commit happened.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "BUILTIN_SPECS",
    "BuiltRepo",
    "RepoSpec",
    "build_repo",
    "spec_by_name",
]

_GIT_TIMEOUT_S = 30.0


@dataclass(frozen=True, slots=True)
class RepoSpec:
    """One fixture repository's complete input.

    Attributes:
        name: Identifier used in the directory name and in reports.
        files: Relative POSIX paths mapped to file contents.
        target_path: The file a refactor scenario targets.
        target_symbol: The declaration inside that file.
        git: Whether to initialise a repository and commit.
        language: The kernel language name for the target file.
    """

    name: str
    files: dict[str, str]
    target_path: str
    target_symbol: str = ""
    git: bool = True
    language: str = "python"

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("RepoSpec.name must be non-empty")
        if not self.files:
            raise ValueError("RepoSpec.files must not be empty")
        if self.target_path not in self.files:
            raise ValueError(
                f"target_path {self.target_path!r} is not among the spec's files"
            )


@dataclass(frozen=True, slots=True)
class BuiltRepo:
    """A materialised fixture repository and what happened during setup."""

    spec: RepoSpec
    root: Path
    head_commit: str | None = None
    git_error: str = ""

    @property
    def target_file(self) -> Path:
        """Return the absolute path of the target file."""
        return self.root / self.spec.target_path

    @property
    def target(self) -> str:
        """Return the ``path:symbol`` form the pipeline accepts."""
        if self.spec.target_symbol:
            return f"{self.spec.target_path}:{self.spec.target_symbol}"
        return self.spec.target_path

    def read(self, relative: str) -> str:
        """Read one file from the materialised tree."""
        return (self.root / relative).read_text(encoding="utf-8")


def _git(root: Path, *args: str) -> tuple[int, str]:
    """Run one git command inside ``root`` and return its code and output."""
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, str(exc)
    merged = "\n".join(p.strip() for p in (proc.stdout, proc.stderr) if p.strip())
    return int(proc.returncode), merged


def build_repo(spec: RepoSpec, parent: Path) -> BuiltRepo:
    """Write ``spec`` under ``parent`` and optionally commit it.

    Args:
        spec: The repository's complete input.
        parent: Directory the repository directory is created inside.

    Returns:
        A ``BuiltRepo``. When git is unavailable or unconfigured,
        ``head_commit`` is ``None`` and ``git_error`` names the reason.

    Raises:
        OSError: When a file cannot be written. A fixture that could not
            be materialised is a setup failure, not a degraded result.
    """
    root = parent / spec.name
    root.mkdir(parents=True, exist_ok=True)
    for relative, content in sorted(spec.files.items()):
        destination = root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(content, encoding="utf-8", newline="\n")
    if not spec.git:
        return BuiltRepo(spec=spec, root=root)
    code, detail = _git(root, "init", "--quiet")
    if code != 0:
        return BuiltRepo(spec=spec, root=root, git_error=detail or "git init failed")
    # Identity is set locally so a machine with no global git config can
    # still produce a commit. It never writes to the user's configuration.
    _git(root, "config", "user.email", "fixture@codeguardian.test")
    _git(root, "config", "user.name", "CodeGuardian Fixture")
    _git(root, "add", "-A")
    code, detail = _git(root, "commit", "--quiet", "-m", "fixture baseline")
    if code != 0:
        return BuiltRepo(spec=spec, root=root, git_error=detail or "git commit failed")
    code, head = _git(root, "rev-parse", "HEAD")
    return BuiltRepo(
        spec=spec,
        root=root,
        head_commit=head.strip() if code == 0 else None,
        git_error="" if code == 0 else head,
    )


_CALLEE = '''"""A leaf helper with no downstream callers of its own."""


def normalize(value):
    """Return the value with surrounding whitespace removed."""
    return value.strip()
'''

_TARGET = '''"""The refactor target. Two modules call into it."""

from helpers import normalize


def slugify(text):
    """Return a lowercase, hyphen-separated slug for ``text``."""
    cleaned = normalize(text)
    return cleaned.lower().replace(" ", "-")
'''

_CALLER_A = '''"""First caller of the target."""

from service import slugify


def title_slug(title):
    """Return the slug for a title."""
    return slugify(title)
'''

_CALLER_B = '''"""Second caller of the target, one hop further out."""

from naming import title_slug


def entry_slug(entry):
    """Return the slug for an entry mapping."""
    return title_slug(entry["title"])
'''

_TEST_TARGET = '''"""Characterisation test for the target's observable behaviour."""

from service import slugify


def test_slugify_lowercases_and_hyphenates():
    assert slugify("Hello World") == "hello-world"


def test_slugify_trims():
    assert slugify("  Padded  ") == "padded"
'''

_README = """# Fixture repository

A minimal Python package with a two-hop caller chain into `service.slugify`.
Generated by `tests/fixtures/repositories.py`; not checked into the tree.
"""

BUILTIN_SPECS: dict[str, RepoSpec] = {
    "chain": RepoSpec(
        name="chain",
        files={
            "README.md": _README,
            "helpers.py": _CALLEE,
            "service.py": _TARGET,
            "naming.py": _CALLER_A,
            "entries.py": _CALLER_B,
            "test_service.py": _TEST_TARGET,
        },
        target_path="service.py",
        target_symbol="slugify",
    ),
    "leaf": RepoSpec(
        name="leaf",
        files={
            "README.md": _README,
            "helpers.py": _CALLEE,
            "test_helpers.py": (
                '"""Characterisation test for the leaf helper."""\n\n'
                "from helpers import normalize\n\n\n"
                "def test_normalize_trims():\n"
                '    assert normalize("  x  ") == "x"\n'
            ),
        },
        target_path="helpers.py",
        target_symbol="normalize",
    ),
}
"""Two scenarios: a target with callers, and a target with none.

The pair matters because a blast-radius gate that only ever sees a
target with callers cannot distinguish "computed zero" from "failed to
compute". The leaf repo is the control.
"""


def spec_by_name(name: str) -> RepoSpec:
    """Return a built-in spec, or raise naming the available ones."""
    spec = BUILTIN_SPECS.get(name)
    if spec is None:
        raise ValueError(
            f"unknown fixture spec {name!r}; available: {sorted(BUILTIN_SPECS)}"
        )
    return spec
