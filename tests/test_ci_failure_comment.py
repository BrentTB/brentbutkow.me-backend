"""The comment CI posts on a pull request when it fails."""

import importlib.util
from pathlib import Path

import yaml

_GITHUB = Path(__file__).resolve().parents[1] / ".github"
_spec = importlib.util.spec_from_file_location(
    "ci_failure_comment", _GITHUB / "scripts" / "ci_failure_comment.py"
)
comment = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(comment)

_CI = (_GITHUB / "workflows" / "ci.yml").read_text()


def _build(outcomes: dict[str, str], logs: dict[str, str]) -> str:
    steps = {check: {"outcome": outcome} for check, outcome in outcomes.items()}
    return comment.build_comment(steps, logs, "https://example.test/run/1")


def test_names_each_failed_check_and_quotes_only_its_output():
    body = _build(
        {"install": "success", "lint": "failure", "types": "success", "tests": "failure"},
        {
            "lint": "\x1b[31mE501\x1b[0m Line too long",
            "types": "Success: no issues found",
            "tests": "FAILED tests/test_x.py::test_y",
        },
    )

    assert body.startswith(comment.MARKER)
    assert "CI failed: Ruff lint, Tests" in body
    assert "https://example.test/run/1" in body
    assert "E501 Line too long" in body  # colour codes stripped
    assert "FAILED tests/test_x.py::test_y" in body
    assert "no issues found" not in body


def test_keeps_the_end_of_long_output_within_githubs_comment_limit():
    log = "\n".join(f"{n} " + "x" * 5000 for n in range(500)) + "\nFAILED last"
    checks = list(comment.CHECKS)

    body = _build(dict.fromkeys(checks, "failure"), dict.fromkeys(checks, log))

    assert body.count("FAILED last") == len(checks)
    assert len(body) < 65_536


def test_drops_pytest_warnings_but_keeps_the_traceback_and_summary():
    log = (
        "E   assert 1 == 2\n"
        "=== warnings summary ===\nold_api is deprecated\n\n-- Docs: https://docs.pytest.org/\n"
        "=== short test summary info ===\nFAILED tests/test_x.py::test_y\n"
    )

    body = _build({"tests": "failure"}, {"tests": log})

    assert "deprecated" not in body
    assert "E   assert 1 == 2\n=== short test summary info" in body


def test_failure_before_any_check_still_says_so():
    assert "before any check ran" in _build({}, {})


def test_workflow_uses_the_same_step_ids_and_marker():
    steps = yaml.safe_load(_CI)["jobs"]["lint-type-test"]["steps"]
    by_id = {step["id"]: step for step in steps if "id" in step}

    assert {check: step["name"] for check, step in by_id.items()} == comment.CHECKS
    for check, step in by_id.items():
        assert f'tee "$LOGS/{check}.txt"' in step["run"]
    assert f'startswith("{comment.MARKER}")' in _CI
