#!/usr/bin/env bash
# Everything to run before a commit, side by side; the test files run in
# parallel, so a full pass takes a minute instead of twenty.
# Usage: scripts/check.sh [test file ...]   (no files: the whole suite)
# ACG_CHECK_JOBS limits how many run at once (default: one per core, at most 16).
set -uo pipefail
cd "$(dirname "$0")/.."
work="$(mktemp -d)"; trap 'rm -rf "$work"' EXIT
fails=0

ruff check ai_config tests scripts >"$work/ruff" 2>&1 & ruff=$!
pyright >"$work/pyright" 2>&1 & types=$!
# 跟 CI 同一支:整套,或只跑指名的幾份
python scripts/ci_tests.py "$@" >"$work/tests" 2>&1 || { fails=1; grep -E "^(FAIL |E  |FAILED|ERROR)" "$work/tests" | head -60; }

wait "$ruff" || { fails=1; echo "✗ ruff"; tail -30 "$work/ruff"; }
wait "$types" || { fails=1; echo "✗ pyright"; tail -30 "$work/pyright"; }
bash -n install.sh || fails=1
git diff --check HEAD || fails=1
tail -1 "$work/tests"
[[ $fails == 0 ]] && echo "✓ all checks passed" || echo "✗ checks failed"
exit "$fails"
