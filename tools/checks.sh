#!/bin/sh
# The quality-gate commands, the one home for each: CI calls these by name,
# and tools/hooks/pre-commit runs every name in PRECOMMIT_CHECKS on a copy of
# the staged files, then gitleaks-staged in the repo.
# Read-only. Run from the repo root (or a copy of it): sh tools/checks.sh <check>...
set -eu

# CI runs these too, plus gitleaks-history, pytest and the image scans, which
# take too long for every commit.
PRECOMMIT_CHECKS="ruff bandit pip-audit mcp-ruff mcp-bandit mcp-pip-audit"

# --disable-pip audits the hash-pinned versions as written instead of
# resolving them for this machine, so it works on Windows and for the 3.12
# sidecar lock; it audits the same package set as pip's resolve.
ignored_vulns() {
  grep -v -e '^#' -e '^[[:space:]]*$' .pip-audit-ignore | tr -d '\r' | sed 's/^/--ignore-vuln /'
}

run_check() {
  case "$1" in
    ruff) ruff check src/ tests/ ;;
    bandit) bandit -r src/ --severity-level medium ;;
    # shellcheck disable=SC2046  # one --ignore-vuln flag per word
    pip-audit) pip-audit -r requirements.lock --strict --disable-pip $(ignored_vulns) ;;
    mcp-ruff) ruff check botmcp/ ;;
    mcp-bandit) bandit -r botmcp/ --severity-level medium -x botmcp/tests ;;
    mcp-pip-audit) pip-audit -r botmcp/requirements.lock --strict --disable-pip ;;
    gitleaks-history) gitleaks detect --source . --redact --verbose --exit-code 1 ;;
    gitleaks-staged) gitleaks git --pre-commit --staged --redact --verbose --exit-code 1 ;;
    *) echo "checks.sh: unknown check '$1'" >&2; return 2 ;;
  esac
}

if [ "$#" -eq 0 ]; then
  echo "usage: sh tools/checks.sh <check>...   (--precommit lists the hook's checks)" >&2
  exit 2
fi
if [ "$1" = "--precommit" ]; then
  echo "$PRECOMMIT_CHECKS"
  exit 0
fi
for check in "$@"; do
  echo "== $check"
  run_check "$check"
done
