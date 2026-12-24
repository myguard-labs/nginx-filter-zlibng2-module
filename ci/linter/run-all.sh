#!/usr/bin/env bash
# Run every ci/linter/lint-*.sh side by side and report once, after all have ended.
#
# Usage:
#   ci/linter/run-all.sh                 lint every tracked file
#   ci/linter/run-all.sh --staged        hook mode: the index picks the files, but they
#                                        are read from disk, unstaged edits included
#   ci/linter/run-all.sh --list          list the checks and exit
#   ci/linter/run-all.sh <file>...       lint exactly these files
#
# Env:
#   LINT_MODE=staged|all      same as --staged / default
#   LINT_ONLY="c sh"          run only these checkers
#   LINT_SKIP_SEMGREP=1       leave out Semgrep in lint-c.sh
#   LINT_JOBS=N               checkers at once (default 0 = all)
#
# Exit: 0 all clean, 1 findings, 2 a linter is missing or LINT_ONLY has an unknown name.
# A new lint-<name>.sh is picked up by its name; without files to check it exits 0.

set -uo pipefail

ROOT="$(git rev-parse --show-toplevel)" || exit 2
# Linting the wrong tree, or nothing, must not read as clean.
cd "$ROOT" || exit 2

MODE="${LINT_MODE:-all}"
FILES=()
for a in "$@"; do
    case "$a" in
        --staged) MODE=staged ;;
        --all)    MODE=all ;;
        --list)   ls ci/linter/lint-*.sh; exit 0 ;;
        -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
        *)        FILES+=("$a") ;;
    esac
done
export LINT_MODE="$MODE"

echo "== lint (mode: $MODE) =="

ALL=()
SEL=()
for s in ci/linter/lint-*.sh; do
    name="$(basename "$s" .sh)"; name="${name#lint-}"
    ALL+=("$name")
    if [ -n "${LINT_ONLY:-}" ] && [[ " $LINT_ONLY " != *" $name "* ]]; then
        continue
    fi
    SEL+=("$name")
done

# A typo in LINT_ONLY selects nothing: that is "could not run", never "clean".
if [ "${#SEL[@]}" -eq 0 ]; then
    if [ "${#ALL[@]}" -eq 0 ]; then
        echo "no ci/linter/lint-*.sh found -- wrong tree?" >&2
    else
        echo "LINT_ONLY=\"${LINT_ONLY:-}\" matched no checker; known: ${ALL[*]}" >&2
    fi
    exit 2
fi
# One unknown name beside a valid one is a typo too, not something to skip.
for n in ${LINT_ONLY:-}; do
    if [[ " ${ALL[*]} " != *" $n "* ]]; then
        echo "unknown checker in LINT_ONLY: $n; known: ${ALL[*]}" >&2
        exit 2
    fi
done

JOBS="${LINT_JOBS:-0}"
[ "$JOBS" -eq 0 ] 2>/dev/null && JOBS="${#SEL[@]}"
[ "$JOBS" -ge 1 ] 2>/dev/null || JOBS=1

BUF="$(mktemp -d "${TMPDIR:-/tmp}/lint-buf.XXXXXX")"
trap 'rm -rf "$BUF"' EXIT INT TERM

for name in "${SEL[@]}"; do
    while [ "$(jobs -rp | wc -l)" -ge "$JOBS" ]; do wait -n; done
    {
        "ci/linter/lint-$name.sh" "${FILES[@]+"${FILES[@]}"}" \
            > "$BUF/$name.out" 2>&1
        # A file, because the collective wait below gives no per-child status.
        echo "$?" > "$BUF/$name.rc"
    } &
done
wait

rc=0 missing=0 failed=()
for name in "${SEL[@]}"; do
    cat "$BUF/$name.out"
    # No .rc file: the subshell was killed. That is a failure.
    crc="$(cat "$BUF/$name.rc" 2>/dev/null || echo 1)"
    case "$crc" in
        0) ;;
        2) missing=1; failed+=("$name(tool missing)") ;;
        *) rc=1;      failed+=("$name") ;;
    esac
done

if [ "$missing" -eq 1 ]; then
    echo "== FAIL: ${failed[*]} -- run ci/linter/install-linters.sh ==" >&2
    exit 2
fi
if [ "$rc" -ne 0 ]; then
    echo "== FAIL: ${failed[*]} ==" >&2
    exit 1
fi
echo "== all linters clean =="
