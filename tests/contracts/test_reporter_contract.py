"""Behavioral contract for every registered reporter plugin."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from codeguardian.core.plugins import PluginRegistry

_REPORTER_NAMES = ("sarif", "json", "markdown")


class _MockRunWithBlast:
    def __init__(self, blast_path: Path) -> None:
        self.blast_radius_path = str(blast_path)


class _MockRunEmpty:
    pass


class _CoreReporter:
    """Uniform ``.call`` surface for a ``core.reporting`` format adapter.

    Core reporters are plain adapters, not discovered plugins, so no fault
    barrier wraps them. This shim exists only so one parametrized test can
    exercise plugin-backed and core-backed reporters through the same call
    shape. It asserts the reporting contract, not the barrier contract.
    """

    def __init__(self, plugin: object) -> None:
        self.plugin = plugin

    def call(self, method: str, *args: object) -> object:
        return getattr(self.plugin, method)(*args)


def _reporter_barrier(registry: PluginRegistry, name: str):
    """Resolve a reporter by name from the registry or from core.reporting."""
    if name == "sarif":
        return registry.get_reporter(name)
    from codeguardian.core.reporting import JsonReporter, MarkdownReporter

    core = {"json": JsonReporter, "markdown": MarkdownReporter}
    return _CoreReporter(core[name]())


@pytest.fixture(scope="module")
def registry() -> PluginRegistry:
    return PluginRegistry.discover_bundled()


@pytest.mark.parametrize("reporter_name", _REPORTER_NAMES)
def test_report_returns_non_empty_string(
    registry: PluginRegistry, reporter_name: str
) -> None:
    barrier = _reporter_barrier(registry, reporter_name)
    output = barrier.call("report", _MockRunEmpty())
    assert isinstance(output, str)
    assert len(output) > 20


def test_sarif_report_is_valid_sarif_210(registry: PluginRegistry, tmp_path) -> None:
    blast = tmp_path / "blast_radius.json"
    blast.write_text(
        json.dumps(
            {
                "contract_violations": [
                    {
                        "caller": "src/y.py:g",
                        "assumption": "f never returns None",
                        "risk": "warning",
                    }
                ],
                "coverage_gaps": [
                    {"caller": "src/z.py:h", "reason": "no test covers this path"}
                ],
            }
        )
    )
    barrier = registry.get_reporter("sarif")
    output = barrier.call("report", _MockRunWithBlast(blast))
    sarif = json.loads(output)

    assert sarif["version"] == "2.1.0"
    assert isinstance(sarif["runs"], list) and len(sarif["runs"]) == 1
    run = sarif["runs"][0]
    assert run["tool"]["driver"]["name"] == "codeguardian"
    assert isinstance(run["tool"]["driver"]["version"], str)
    assert isinstance(run["results"], list)
    assert len(run["results"]) == 2

    rule_ids = {result["ruleId"] for result in run["results"]}
    assert "contract-violation" in rule_ids
    assert "coverage-gap" in rule_ids

    for result in run["results"]:
        assert result["level"] in {"error", "warning", "note"}
        assert isinstance(result["message"]["text"], str)
        assert isinstance(result["locations"], list)


def test_sarif_report_empty_run_is_valid(registry: PluginRegistry) -> None:
    barrier = registry.get_reporter("sarif")
    output = barrier.call("report", _MockRunEmpty())
    sarif = json.loads(output)
    assert sarif["version"] == "2.1.0"
    assert sarif["runs"][0]["results"] == []


def test_sarif_reporter_format_attribute(registry: PluginRegistry) -> None:
    plugin = registry.get_reporter("sarif").plugin
    assert plugin.format == "sarif"
    assert plugin.name == "sarif"


@pytest.mark.parametrize("reporter_name", _REPORTER_NAMES)
def test_reporter_name_and_format_attributes(
    registry: PluginRegistry, reporter_name: str
) -> None:
    plugin = _reporter_barrier(registry, reporter_name).plugin
    assert plugin.name == reporter_name
    assert plugin.format == reporter_name


def _finished_run(tmp_path):
    """A minimal terminal run result with one real artifact on disk."""
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    blast = tmp_path / "blast_radius.json"
    blast.write_text(
        json.dumps(
            {
                "target_path": "src/x.py",
                "effective_band": "review",
                "blast_score": 42.5,
                "transitive_callers": ["a", "b"],
                "contract_violations": [],
                "coverage_gaps": [],
                "caller_search_complete": True,
            }
        ),
        encoding="utf-8",
    )
    started = datetime.now(UTC)
    return SimpleNamespace(
        run_id="run-contract",
        status="success",
        started_at=started,
        finished_at=started + timedelta(seconds=2),
        artifact_dir=tmp_path,
        diff_path=None,
        blast_radius_path=blast,
        verification_path=None,
        audit_path=None,
        error=None,
    )


def test_json_report_validates_against_run_summary_schema(tmp_path) -> None:
    import jsonschema
    from codeguardian.core.reporting import JsonReporter

    payload = json.loads(JsonReporter().report(_finished_run(tmp_path)))
    schema = json.loads(
        (
            Path(__file__).resolve().parents[2] / "schemas" / "run-summary.json"
        ).read_text(encoding="utf-8")
    )
    jsonschema.validate(payload, schema)
    assert payload["schema_version"] == "1.1"
    assert payload["run_id"] == "run-contract"


def test_json_report_is_byte_deterministic(tmp_path) -> None:
    from codeguardian.core.reporting import JsonReporter

    run = _finished_run(tmp_path)
    reporter = JsonReporter()
    assert reporter.report(run) == reporter.report(run)


def test_markdown_report_composes_every_generator(tmp_path) -> None:
    from codeguardian.core.reporting import MarkdownReporter

    text = MarkdownReporter().report(_finished_run(tmp_path))
    assert "## CodeGuardian run" in text
    assert "### Change" in text
    assert "### Verification" in text
    assert "## Run summary" in text
    assert "no diff produced" in text


def test_unidentified_run_reports_the_gap_not_a_fabricated_id() -> None:
    from codeguardian.core.reporting import JsonReporter

    payload = json.loads(JsonReporter().report(_MockRunEmpty()))
    assert payload["run_id"] == "unrecorded"
    messages = [f["message"] for f in payload["key_findings"]]
    assert any("run_id was not recorded" in m for m in messages)


def test_sarif_facade_delegates_byte_identically(registry: PluginRegistry) -> None:
    from codeguardian.core.reporting import SarifReporterFacade

    run = _MockRunEmpty()
    assert SarifReporterFacade().report(run) == registry.get_reporter("sarif").call(
        "report", run
    )
