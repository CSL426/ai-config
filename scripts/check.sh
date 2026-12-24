#!/usr/bin/env bash
# Everything to run before a commit, side by side; the test files run in
# parallel, so a full pass takes a few minutes instead of twenty.
# Usage: scripts/check.sh [test file ...]   (no files: the whole suite)
# ACG_CHECK_JOBS limits how many test files run at once (default 8).
set -uo pipefail
cd "$(dirname "$0")/.."
work="$(mktemp -d)"; trap 'rm -rf "$work"' EXIT
export WORK="$work"
fails=0

ruff check ai_config tests >"$work/ruff" 2>&1 & ruff=$!
pyright >"$work/pyright" 2>&1 & types=$!
if [[ $# -gt 0 ]]; then files=("$@"); else
    # 大的先跑,最後才不會剩一個在等。這兩份單獨跑:一份比對整個原始碼資料夾,
    # 會看到別的測試寫出來的快取;一份掃真的家目錄,磁碟忙時很慢
    files=(); while IFS= read -r file; do files+=("$file"); done \
        < <(ls -S tests/test_*.py | grep -v -e test_windows_apply_skills -e test_memory_rekey)
fi
one() { python -m pytest -q -p no:cacheprovider "$1" >"$WORK/$(basename "$1").log" 2>&1; echo "$? $1" >>"$WORK/codes"; }
export -f one
printf '%s\0' "${files[@]}" | xargs -0 -P "${ACG_CHECK_JOBS:-8}" -I{} bash -c 'one "$1"' _ {}
[[ $# -gt 0 ]] || one tests/test_windows_apply_skills.py

wait "$ruff" || { fails=1; echo "✗ ruff"; tail -30 "$work/ruff"; }
wait "$types" || { fails=1; echo "✗ pyright"; tail -30 "$work/pyright"; }
bash -n install.sh || fails=1
git diff --check HEAD || fails=1
# 5 是這份檔裡沒有要跑的測試(全部略過)
while read -r code file; do
    [[ $code == 0 || $code == 5 ]] && continue
    fails=1; echo "✗ $file"; grep -E "^(E  |FAILED|ERROR)" "$work/$(basename "$file").log" | head -20
done <"$work/codes"
ran=$(wc -l <"$work/codes"); passed=$(cat "$work"/*.log | grep -oE "[0-9]+ passed" | awk '{s+=$1} END {print s+0}')
[[ $# -gt 0 || $ran -eq $((${#files[@]} + 1)) ]] || { fails=1; echo "✗ only $ran test files ran"; }
echo "$ran test files, $passed passed"
[[ $# -gt 0 ]] || echo "not run here: tests/test_memory_rekey.py (reads the real home directory; CI runs it)"
[[ $fails == 0 ]] && echo "✓ all checks passed" || echo "✗ checks failed"
exit "$fails"
