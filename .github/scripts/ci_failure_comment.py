"""Print the pull request comment for a failed CI run: which checks failed, and how each one ended.

Usage: ci_failure_comment.py LOG_DIR, with STEPS (GitHub's `toJSON(steps)`) and RUN_URL in the
environment. Each check writes its output to LOG_DIR/<step id>.txt.
"""

import json
import os
import re
import sys
from pathlib import Path

# ci.yml finds the previous comment by this first line, so the two must match.
MARKER = "<!-- ci-failure -->"
CHECKS = {
    "install": "Install dependencies",
    "lint": "Ruff lint",
    "format": "Ruff format check",
    "types": "Type check",
    "tests": "Tests",
}
# The end of the output is where ruff, mypy and pytest summarise. GitHub caps a comment at 65,536
# characters, which five checks at this size stay under.
_MAX_LINES = 60
_MAX_CHARS = 10_000
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
# pytest prints warnings between the tracebacks and the summary, where they would crowd both out.
_PYTEST_WARNINGS = re.compile(r"^=+ warnings summary .*?^-- Docs: .*?\n", re.DOTALL | re.MULTILINE)
_FENCE = "`" * 6  # longer than any fence likely to appear in a log


def build_comment(steps: dict[str, dict], logs: dict[str, str], run_url: str) -> str:
    failed = [check for check in CHECKS if steps.get(check, {}).get("outcome") == "failure"]
    names = ", ".join(CHECKS[check] for check in failed) or "setup, before any check ran"
    parts = [MARKER, f"**CI failed: {names}** ([full log]({run_url}))"]
    for check in failed:
        log = _PYTEST_WARNINGS.sub("", _ANSI.sub("", logs.get(check, "")))
        lines = log.strip().splitlines()
        tail = "\n".join(lines[-_MAX_LINES:])[-_MAX_CHARS:] or "(no output)"
        parts += ["", f"### {CHECKS[check]}", "", f"{_FENCE}text", tail, _FENCE]
    return "\n".join(parts) + "\n"


if __name__ == "__main__":
    log_dir = Path(sys.argv[1])
    logs = {path.stem: path.read_text(errors="replace") for path in log_dir.glob("*.txt")}
    print(build_comment(json.loads(os.environ["STEPS"]), logs, os.environ["RUN_URL"]), end="")
