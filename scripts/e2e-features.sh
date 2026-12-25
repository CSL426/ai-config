#!/usr/bin/env bash
# End-to-end feature checks against a real acg executable on Linux or macOS,
# the counterpart of e2e-features.ps1. Every scenario gets its own scratch
# HOME, state, config and data repository, so the machine's own ~/.claude,
# data repo and schedules are never touched. CI runs it after the install
# check; it also runs by hand.
# Usage: e2e-features.sh <acg executable>
# Written for bash 3.2, the one macOS ships. Needs git and python3.
set -uo pipefail
acg="${1:?usage: e2e-features.sh <acg executable>}"
case "$acg" in /*) ;; *) acg="$PWD/$acg" ;; esac
source_root="$(cd "$(dirname "$0")/.." && pwd -P)"
# 產品存的是 resolve 過的路徑;macOS 的 /var 其實是 /private/var
root="$(mktemp -d)"; root="$(cd "$root" && pwd -P)"
export AI_CONFIG_NO_PLUGIN=1 AI_CONFIG_NO_UPDATE_CHECK=1 AI_CONFIG_NO_AUTOPUSH=1
export AI_CONFIG_SKIP_COMPLETION=1 GIT_CONFIG_NOSYSTEM=1 GIT_TERMINAL_PROMPT=0
unset AI_CONFIG_REPO
# git calls made by this script also see only scratch configuration
export HOME="$root/setup-home" XDG_CONFIG_HOME="$root/setup-home/.config"
export XDG_STATE_HOME="$root/setup-home/.local/state" XDG_DATA_HOME="$root/setup-home/.local/share"
mkdir -p "$HOME"

# 排程器是整台機器共用的,不跟著 HOME 走:systemctl --user stop 會停掉真的
# timer。換成只記錄呼叫的替身,repos add 照樣走完它自己的流程
stubs="$root/stubs"; mkdir -p "$stubs"
for tool in systemctl launchctl crontab; do
    printf '#!/bin/sh\necho "%s $*" >> "%s/scheduler-calls.log"\nexit 0\n' "$tool" "$root" > "$stubs/$tool"
    chmod +x "$stubs/$tool"
done
export PATH="$stubs:$PATH"

fails=0
check() { if eval "$2"; then echo "PASS $1"; else echo "FAIL $1"; fails=$((fails+1)); fi; }

# A "machine": its own home, state, config and data repository
machine() {
    local m="$root/$1"
    mkdir -p "$m/home/.claude" "$m/state" "$m/config" "$m/data/claude"
    git init -q "$m/data"
    git -C "$m/data" config user.name e2e
    git -C "$m/data" config user.email e2e@example.invalid
}
# on <machine> <log name> <acg args...>: output goes to <root>/<machine>-<log>.log
on() {
    local m="$root/$1" log="$root/$1-$2.log"; shift 2
    env HOME="$m/home" XDG_STATE_HOME="$m/state" XDG_CONFIG_HOME="$m/config" \
        XDG_DATA_HOME="$m/share" AI_CONFIG_REPO="$m/data" "$acg" "$@" </dev/null >"$log" 2>&1
}
# json <file> <python expression over d>: true when the expression is
json() { python3 -c 'import json, sys; d = json.load(open(sys.argv[1], encoding="utf-8")); sys.exit(0 if eval(sys.argv[2]) else 1)' "$1" "$2"; }
count() { grep -c -F -- "$2" "$1" 2>/dev/null || true; }
new_repo() {
    git init -q "$1"
    git -C "$1" symbolic-ref HEAD refs/heads/main
    git -C "$1" config user.name "$2"
    git -C "$1" config user.email "$2@example.invalid"
}

# ─── 1. repos sync between two machines ──────────────────────────────
echo "== repos sync"
machine a; machine b
remote="$root/remote.git"
git init -q --bare "$remote"; git -C "$remote" symbolic-ref HEAD refs/heads/main
new_repo "$root/a/work" a
printf 'line one\n' > "$root/a/work/notes.txt"
git -C "$root/a/work" add notes.txt; git -C "$root/a/work" commit -q -m "first"
git -C "$root/a/work" remote add origin "$remote"
git -C "$root/a/work" push -q -u origin main
git clone -q "$remote" "$root/b/work"
git -C "$root/b/work" config user.name b; git -C "$root/b/work" config user.email b@example.invalid

# 排程器換成了替身,repos add 沒有理由失敗:失敗就是 FAIL,不退回直接寫清單
register() {
    local work="$root/$1/work" list="$root/$1/state/acg/repos.json"
    on "$1" add repos add "$work"; rc=$?
    check "repos add exits 0 on $1" '[[ $rc -eq 0 ]]'
    check "repos.json on $1 lists the clone" 'json "$list" "d == [\"$work\"]"'
    local m="$root/$1"
    check "repos add scheduled the nightly run on $1 (stubbed scheduler)" '[[ -f "$m/config/systemd/user/acg-autopush.timer" || -f "$m/home/Library/LaunchAgents/com.csl426.acg.autopush.plist" ]]'
}
register a; register b

printf 'line one\nline two from a\n' > "$root/a/work/notes.txt"
on a sync1 repos sync; rc=$?
check "sync on a exits 0 after a local edit" '[[ $rc -eq 0 ]]'
check "the edit from a reached the remote" 'git --git-dir="$remote" show main:notes.txt | grep -q "line two from a"'
check "a has nothing left uncommitted" '[[ -z "$(git -C "$root/a/work" status --porcelain)" ]]'
on b sync1 repos sync; rc=$?
check "sync on b exits 0" '[[ $rc -eq 0 ]]'
check "b sees the edit from a" 'grep -q "line two from a" "$root/b/work/notes.txt"'

printf 'line one (a)\nline two from a\n' > "$root/a/work/notes.txt"
printf 'line one (b)\nline two from a\n' > "$root/b/work/notes.txt"
on a sync2 repos sync; rc=$?
check "a pushes its side of the conflict" '[[ $rc -eq 0 ]] && git --git-dir="$remote" show main:notes.txt | grep -q "line one (a)"'
on b sync2 repos sync; rc=$?
gitdir_b="$(git -C "$root/b/work" rev-parse --absolute-git-dir)"
tip="$(git --git-dir="$remote" rev-parse main)"
check "conflicting sync on b exits non-zero" '[[ $rc -ne 0 ]]'
check "b keeps its edit as the sync commit" 'git -C "$root/b/work" log -1 --format=%s | grep -q "^chore: acg repos sync" && git -C "$root/b/work" show HEAD:notes.txt | grep -q "line one (b)"'
check "b is exactly one commit the remote lacks" '[[ "$(git -C "$root/b/work" rev-list --count "$tip..HEAD")" == 1 ]]'
check "no rebase left in progress on b" '[[ ! -e "$gitdir_b/rebase-merge" && ! -e "$gitdir_b/rebase-apply" ]]'
check "b working tree is clean" '[[ -z "$(git -C "$root/b/work" status --porcelain)" ]]'
check "the remote still has a's side" 'git --git-dir="$remote" show main:notes.txt | grep -q "line one (a)"'
on b list repos list
check "repos list on b marks the clone failed" 'grep -q -F "✗ $root/b/work" "$root/b-list.log"'
check "repos-last.json on b records ok false" 'json "$root/b/state/acg/repos-last.json" "d[\"$root/b/work\"][\"ok\"] is False"'

# ─── 2. the herdr hook stays on the machine that installed it ────────
echo "== herdr hook stays local"
machine h
live="$root/h/home/.claude/settings.json"; stored="$root/h/data/claude/settings.json"
cat > "$live" <<EOF
{
  "theme": "dark",
  "hooks": {
    "SessionStart": [
      {"matcher": "^(startup|resume|clear|compact|fork)\$",
       "hooks": [{"type": "command", "command": "bash '$root/h/home/.claude/hooks/herdr-agent-state.sh' session", "timeout": 10}]},
      {"hooks": [{"type": "command", "command": "echo e2e-shared", "timeout": 5}]}
    ]
  }
}
EOF
on h init init claude; rc=$?
check "init claude exits 0" '[[ $rc -eq 0 ]]'
check "gathered settings keep the ordinary setting" 'json "$stored" "d.get(\"theme\") == \"dark\""'
check "gathered settings keep the shared hook" 'grep -q "echo e2e-shared" "$stored"'
check "gathered settings leave the herdr hook out" '[[ -f "$stored" ]] && ! grep -q "herdr-agent-state.sh" "$stored"'
# 資料庫這邊改一個值,才看得出 apply 真的寫了這個檔
python3 -c 'import json, sys; p = sys.argv[1]; d = json.load(open(p, encoding="utf-8")); d["theme"] = "light"; open(p, "w", encoding="utf-8").write(json.dumps(d, indent=2))' "$stored"
on h apply apply claude --category settings --yes; rc=$?
check "apply claude --category settings exits 0" '[[ $rc -eq 0 ]]'
check "apply wrote the database value" 'json "$live" "d.get(\"theme\") == \"light\""'
check "apply kept the herdr hook in the live settings" 'grep -q "herdr-agent-state.sh" "$live"'
check "apply did not duplicate the shared hook" '[[ "$(count "$live" "echo e2e-shared")" == 1 ]]'

# ─── 3. memory enable writes the current rules block once ───────────
echo "== memory rules block"
machine m
db_rules="$root/m/data/claude/CLAUDE.md"; live_rules="$root/m/home/.claude/CLAUDE.md"
begin='<!-- acg:memory:begin -->'; end='<!-- acg:memory:end -->'
# init 與 push 會保留資料庫裡的舊區塊;enable 要把它換成這一版的
printf '# e2e user rules\n\nKeep this line.\n\n%s\n## e2e stale block\n%s\n' "$begin" "$end" > "$db_rules"
printf '# e2e live rules\n' > "$live_rules"
git -C "$root/m/data" add -A; git -C "$root/m/data" commit -q -m seed
block() { python3 -c 'import sys; t = open(sys.argv[1], encoding="utf-8").read(); b, e = sys.argv[2], sys.argv[3]; print(t[t.index(b):t.index(e) + len(e)])' "$@"; }
on m enable memory enable; rc=$?
check "memory enable exits 0" '[[ $rc -eq 0 ]]'
check "database CLAUDE.md has the block exactly once" '[[ "$(count "$db_rules" "$begin")" == 1 && "$(count "$db_rules" "$end")" == 1 ]]'
check "the stale block text is gone" '! grep -q "e2e stale block" "$db_rules"'
check "the user text outside the block is kept" 'grep -q "Keep this line." "$db_rules"'
check "live CLAUDE.md has the block exactly once" '[[ "$(count "$live_rules" "$begin")" == 1 ]]'
check "database block matches the live block" '[[ "$(block "$db_rules" "$begin" "$end")" == "$(block "$live_rules" "$begin" "$end")" ]]'
source_file="$source_root/ai_config/memory_paths.py"
# bash 3.2 misparses a here-document inside $( ), so it lives in a function
source_block() {
    python3 - "$source_file" <<'PY'
import re, sys
text = open(sys.argv[1], encoding="utf-8").read()
begin = re.search(r'^BLOCK_BEGIN = "(.*)"$', text, re.M).group(1)
end = re.search(r'^BLOCK_END = "(.*)"$', text, re.M).group(1)
body = re.search(r'^RULES_BLOCK = f"""\{BLOCK_BEGIN\}\n(.*?)\{BLOCK_END\}\n"""', text, re.M | re.S).group(1)
print(begin + "\n" + body + end)
PY
}
if [[ -f "$source_file" ]]; then
    expected="$(source_block)"
    check "database block matches RULES_BLOCK in the source" '[[ -n "$expected" && "$(block "$db_rules" "$begin" "$end")" == "$expected" ]]'
else
    echo "SKIP database block matches RULES_BLOCK: $source_file not found"
fi
on m enable2 memory enable; rc=$?
check "a second memory enable keeps one block" '[[ $rc -eq 0 && "$(count "$db_rules" "$begin")" == 1 ]]'
on m init init claude; rc=$?
check "gathering afterwards keeps one current block" '[[ $rc -eq 0 && "$(count "$db_rules" "$begin")" == 1 && "$(block "$db_rules" "$begin" "$end")" == "$(block "$live_rules" "$begin" "$end")" ]]'

# ─── 4. the notes site is built from the packaged reader ─────────────
echo "== notes site"
machine s
mkdir -p "$root/s/notes"
printf '# first note\n\nhello\n' > "$root/s/notes/a.md"
on s site-add site add "$root/s/notes"; rc=$?
check "site add exits 0" '[[ $rc -eq 0 ]]'
on s site-build site build --out "$root/s/site"; rc=$?
check "site build exits 0" '[[ $rc -eq 0 ]]'
check "the packaged reader is in the site" '[[ -f "$root/s/site/index.html" ]] && ls "$root/s/site/assets"/*.js >/dev/null'
check "the note is in the site" "json '$root/s/site/data/index.json' \"[p['title'] for p in d['pages']] == ['first note']\""
on s site-publish site publish; rc=$?
check "site publish refuses before setup" '[[ $rc -ne 0 ]]'

echo "RESULT: $fails failure(s)"
if [[ $fails -eq 0 ]]; then rm -rf "$root"; exit 0; fi
echo "kept $root"
for log in "$root"/*.log; do echo "--- $log"; cat "$log"; done
exit 1
