"""The pre-commit hook and CI run the same quality-gate checks, each defined
once in tools/checks.sh (see CLAUDE.md: Tests and CI)."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHECKS = (ROOT / "tools" / "checks.sh").read_text(encoding="utf-8")
CI = "\n".join(
    p.read_text(encoding="utf-8")
    for p in sorted((ROOT / ".github" / "workflows").glob("*.y*ml"))
)
HOOK = (ROOT / "tools" / "hooks" / "pre-commit").read_text(encoding="utf-8")

GATE_TOOLS = re.compile(r"(?<![\w.-])(ruff|bandit|pip-audit|gitleaks)(?![\w.-])")
# Workflow lines that may name a gate tool without running it.
NOT_A_CALL = re.compile(
    r"^(#|-?\s*name:|pip install |curl |\| sudo tar |GITLEAKS_VERSION=)"
)
# CI checks the hook runs in another form: the full history can't be scanned
# per commit, so the hook scans the staged diff.
HOOK_COUNTERPARTS = {"gitleaks-history": "gitleaks-staged"}


def _precommit_checks():
    m = re.search(r'^PRECOMMIT_CHECKS="([^"]*)"', CHECKS, re.M)
    assert m, "PRECOMMIT_CHECKS not found in tools/checks.sh"
    return set(m.group(1).split())


def _defined_checks():
    return set(re.findall(r"^ {4}([\w-]+)\)", CHECKS, re.M))


def _ci_checks():
    calls = re.findall(r"tools/checks\.sh((?: [\w-]+)+)", CI)
    return {name for call in calls for name in call.split()}


def _hook_checks():
    assert "checks.sh --precommit" in HOOK
    return _precommit_checks() | set(re.findall(r'checks\.sh"? ([\w-]+)', HOOK)) - {"--precommit"}


def test_every_check_ci_runs_also_runs_in_the_hook():
    hook = _hook_checks()
    missing = {c for c in _ci_checks() if HOOK_COUNTERPARTS.get(c, c) not in hook}
    assert missing == set()


def test_ci_runs_every_hook_check():
    ci_side = _ci_checks() | {
        hook for ci, hook in HOOK_COUNTERPARTS.items() if ci in _ci_checks()
    }
    assert _hook_checks() <= ci_side


def test_every_named_check_is_defined():
    assert _ci_checks() | _hook_checks() <= _defined_checks()


def test_ci_reaches_gate_tools_only_through_checks_sh():
    offenders = []
    for line in CI.splitlines():
        line = line.strip()
        if "tools/checks.sh" in line or NOT_A_CALL.match(line):
            continue
        if GATE_TOOLS.search(line):
            offenders.append(line)
    assert offenders == []
