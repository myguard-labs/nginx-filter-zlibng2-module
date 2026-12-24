#!/usr/bin/env bash
# Copyright (C) 2026 Thijs Eilander
# SPDX-License-Identifier: BSD-2-Clause
#
# ci/tools/bump-actions.sh -- move every `uses: owner/repo@<sha> # <tag>` pin in
# .github/ to the highest release of the tag's MAJOR line, rewriting both the sha
# and the trailing tag comment. A pin never moves to a lower version.
#
#   ci/tools/bump-actions.sh [--dry-run]
#
# WHY A SHA AND A COMMENT, AND WHY BOTH MUST MOVE TOGETHER
#
# A tag is mutable: whoever owns the action can repoint v5 at any commit, so a
# tag-pinned workflow runs whatever they push. The 40-char sha is the actual
# supply-chain control. But a bare sha is unreadable, so the convention is
# `@<sha> # v5` -- and that makes the comment a second copy of the truth. If a
# bump moves one and not the other, the file says v5 while running v4's code,
# and every later reader (including this script) trusts the lie. So the two are
# always rewritten as a unit, or not at all.
#
# MAJOR-LINE ONLY, ON PURPOSE
#
# v5 -> v6 is a breaking change by semver, and an unattended PR that silently
# crosses it turns a green CI into a debugging session nobody scheduled. This
# resolves the highest release WITHIN the pinned major (v5 -> highest v5.x) and
# reports a waiting major bump as a note for a human to do deliberately.
#
# Requires: gh (authenticated), git. Network: api.github.com.

set -euo pipefail

DRY_RUN=0
[ "${1:-}" = "--dry-run" ] && DRY_RUN=1

cd "$(dirname "$0")/../.."

command -v gh >/dev/null || { echo "FATAL: gh not on PATH" >&2; exit 1; }

CHANGED=0
NOTES=()
# Distinguishes "checked, nothing newer" from "could not check". Without this
# the two look identical in the log, and an expired token turns the weekly bump
# into a no-op that reports success every week -- the pins rot in place while
# the job stays green. Any failure to resolve a pin is fatal at the end.
FAILED=0

# The highest of the version tags on stdin, compared as numbers, with or without v.
highest() {
    awk '{ k = $0; sub(/^v/, "", k); print k "\t" $0 }' \
        | sort -t "$(printf '\t')" -k1,1V | tail -n 1 | cut -f2
}

# One cache entry per repo and major: the same action is pinned in several workflows and
# each lookup is a rate-limited API call.
declare -A RESOLVED_SHA RESOLVED_TAG

# Collect every distinct owner/repo@sha # tag triple across .github/.
# `uses:` values may carry a subpath (github/codeql-action/init), which is NOT
# part of the repo for API purposes -- strip it to the first two segments.
# grep first, by itself: its 1 means nothing found, anything higher is an error.
found="$(grep -rhoE 'uses: [^ ]+@[0-9a-f]{40} # [^ ]+' .github/)" || [ "$?" -eq 1 ] \
    || { echo "FATAL: grep could not read .github/" >&2; exit 1; }
mapfile -t PINS < <(printf '%s' "$found" | sed -E 's/^uses: //' | sort -u)

if [ "${#PINS[@]}" -eq 0 ]; then
    echo "no sha-pinned actions found"
    echo "ACTIONS_CHANGED=0"
    exit 0
fi

for pin in "${PINS[@]}"; do
    ref="${pin%% # *}"          # owner/repo[/sub]@sha
    tag="${pin##* # }"          # v5
    path="${ref%@*}"            # owner/repo[/sub]
    sha="${ref##*@}"
    repo="$(printf '%s' "$path" | cut -d/ -f1,2)"

    major="$(printf '%s' "$tag" | sed -E 's/^v?([0-9]+).*/\1/')"
    if ! printf '%s' "$major" | grep -qE '^[0-9]+$'; then
        NOTES+=("skip $path: tag '$tag' has no numeric major")
        continue
    fi

    line="$repo@$major"

    if [ -z "${RESOLVED_SHA[$line]:-}" ]; then
        # Every release, without drafts and pre-releases. The API lists them by
        # date, so the highest version can be on any page.
        if ! releases="$(gh api --paginate "repos/$repo/releases?per_page=100" \
                -q '.[] | select((.draft or .prerelease) | not) | .tag_name' 2>/dev/null)"; then
            NOTES+=("FAILED $repo: the release list could not be read (auth? rate limit? renamed repo?)")
            FAILED=1
            RESOLVED_SHA[$line]="-"; RESOLVED_TAG[$line]="-"
            continue
        fi
        # Only vN, vN.N and so on name a version, with or without +build metadata.
        versions="$(printf '%s\n' "$releases" \
            | grep -E '^v?[0-9]+(\.[0-9]+)*(\+[0-9A-Za-z.-]+)?$' || true)"
        newest_in_major="$(printf '%s\n' "$versions" \
            | { grep -E "^v?${major}([.+]|$)" || true; } | highest)"
        newest_any="$(printf '%s\n' "$versions" | highest)"

        if [ -z "$newest_in_major" ]; then
            NOTES+=("FAILED $repo: no release on the v${major} line")
            FAILED=1
            RESOLVED_SHA[$line]="-"; RESOLVED_TAG[$line]="-"
            continue
        fi

        # Resolve the tag to a COMMIT sha. An annotated tag points at a tag
        # object, whose own sha the runner cannot check out, so follow it (a
        # bounded number of times). Type and sha come from one call: a failed
        # call leaves nothing, and only a commit is accepted.
        obj="$(gh api "repos/$repo/git/ref/tags/$newest_in_major" \
                 -q '.object.type + " " + .object.sha' 2>/dev/null)" || obj=""
        for _ in 1 2 3 4 5; do
            [[ $obj == "tag "* ]] || break
            obj="$(gh api "repos/$repo/git/tags/${obj#tag }" \
                     -q '.object.type + " " + .object.sha' 2>/dev/null)" || obj=""
        done
        new_sha=""
        [[ $obj == "commit "* ]] && new_sha="${obj#commit }"
        if ! printf '%s' "$new_sha" | grep -qE '^[0-9a-f]{40}$'; then
            NOTES+=("FAILED $repo: could not resolve $newest_in_major to a commit sha")
            FAILED=1
            RESOLVED_SHA[$line]="-"; RESOLVED_TAG[$line]="-"
            continue
        fi

        RESOLVED_SHA[$line]="$new_sha"
        RESOLVED_TAG[$line]="$newest_in_major"

        newest_major="${newest_any#v}"
        if [ "${newest_major%%[.+]*}" -gt "$major" ]; then
            NOTES+=("$repo: newer MAJOR available ($newest_any) -- bump by hand, it may break")
        fi
    fi

    new_sha="${RESOLVED_SHA[$line]}"
    new_tag="${RESOLVED_TAG[$line]}"
    [ "$new_sha" = "-" ] && continue
    [ "$new_sha" = "$sha" ] && continue
    if [ "${tag#v}" != "${new_tag#v}" ] \
       && [ "$(printf '%s\n' "$new_tag" "$tag" | highest)" = "$tag" ]; then
        NOTES+=("kept $path at $tag: the highest release found is $new_tag")
        continue
    fi

    echo "bump $path: ${sha:0:12} ($tag) -> ${new_sha:0:12} ($new_tag)"
    CHANGED=1
    [ "$DRY_RUN" = 1 ] && continue

    # Rewrite sha AND comment as one unit. Anchored on the exact old sha so a
    # second action pinned to a different sha in the same file is untouched, and on
    # the whole tag, so "# v5" does not match inside "# v5.0.1".
    # `--` before the paths: a filename could otherwise be read as an option.
    while IFS= read -r f; do
        # From the environment: a tag is upstream's text, not Perl code.
        old="$path@$sha # $tag" new="$path@$new_sha # $new_tag" \
            perl -pi -e 's/\Q$ENV{old}\E(?=\s|$)/$ENV{new}/g' "$f"
    done < <(grep -rlF "$path@$sha" .github/ -- 2>/dev/null || grep -rlF "$path@$sha" .github/)
done

for n in "${NOTES[@]:-}"; do [ -n "$n" ] && echo "note: $n"; done

if [ "$FAILED" = 1 ]; then
    echo "FATAL: at least one action pin could not be checked -- refusing to" >&2
    echo "  report success. An unreachable API and an up-to-date pin must not" >&2
    echo "  look the same, or the weekly bump rots silently. Check gh auth." >&2
    echo "ACTIONS_CHANGED=$CHANGED"
    exit 1
fi

[ "$CHANGED" = 0 ] && echo "actions: every pin already newest on its major line"
echo "ACTIONS_CHANGED=$CHANGED"
