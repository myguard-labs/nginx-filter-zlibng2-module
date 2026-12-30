#!/usr/bin/env bash
# Shows that the lint gate and the scripts of ci/ can fail: "clean" must differ from
# "ran nothing". Every check asserts the failing direction.
#
# Usage:  ci/linter/selftest.sh
# Exit:   0 all controls held, 1 one or more did not.
#
# Needs jq and gpg, no linter.

set -uo pipefail

ROOT="$(git rev-parse --show-toplevel)" || exit 2
cd "$ROOT" || exit 2

rc=0

# case <expected-exit> <description> -- command...
case_() {
    local want="$1" desc="$2"; shift 2
    local out got
    out="$("$@" 2>&1)"; got=$?
    if [ "$got" -eq "$want" ]; then
        echo "ok   $desc (exit $got)"
    else
        echo "FAIL $desc: expected exit $want, got $got" >&2
        echo "$out" | sed 's/^/       | /' >&2
        rc=1
    fi
}

# An unmatched selector is "could not run" (2), not "clean" (0).
case_ 2 "unknown LINT_ONLY exits 2" \
    env LINT_ONLY=nosuchchecker ci/linter/run-all.sh

# Also when every one of several names is unknown.
case_ 2 "LINT_ONLY of only-bogus names exits 2" \
    env LINT_ONLY="c-lang shellscript" ci/linter/run-all.sh

# The message names the value and the known checkers. Captured first: with pipefail a
# pipe into grep would give the exit 2 of run-all.sh.
msg="$(env LINT_ONLY=nosuchchecker ci/linter/run-all.sh 2>&1)"
if printf '%s\n' "$msg" | grep -q 'matched no checker; known: .*sh'; then
    echo "ok   unmatched-selector message names value and known checkers"
else
    echo "FAIL unmatched-selector message is not actionable" >&2
    rc=1
fi

# --list needs no linter.
case_ 0 "--list works" ci/linter/run-all.sh --list

# The checks of workflow_policy.py, on short workflows that are wrong or right.
case_ 0 "workflow_policy.py: its own tests" python3 ci/linter/test_workflow_policy.py

# Wiring: a checker that nothing starts looks like a clean tree. core.hooksPath
# replaces .git/hooks/, so the hook has to start pre-commit itself.
case_ 0 "the commit hook invokes the pre-commit-config hooks" \
    grep -q '^ *pre-commit run' .githooks/pre-commit

# run-all.sh finds checkers by glob, but the workflows name them in LINT_ONLY: a new
# one must not be missing there.
missing=""
only="$(sed -n 's/^ *LINT_ONLY: *//p' .github/workflows/lint.yml .github/workflows/security-scanners.yml)"
for s in ci/linter/lint-*.sh; do
    n="${s#ci/linter/lint-}"; n="${n%.sh}"
    printf '%s\n' "$only" | tr ' ' '\n' | grep -qx "$n" || missing="$missing $n"
done
for n in $only; do
    [ -x "ci/linter/lint-$n.sh" ] || missing="$missing no-such-checker:$n"
done
if [ -z "$missing" ]; then
    echo "ok   the workflows name every checker, and no other"
else
    echo "FAIL checkers absent from the LINT_ONLY of the workflows:$missing" >&2
    echo "       | they run locally and in the hook, but never on a PR" >&2
    rc=1
fi

case_ 0 "lint-spelling is dispatched by run-all.sh" \
    bash -c 'ci/linter/run-all.sh --list | grep -q lint-spelling.sh'

badroot="$(mktemp -d)"
trap 'rm -rf "$badroot"' EXIT INT TERM

# A file list that cannot be made is "could not run" (2) too, not "no files" (0).
mkdir "$badroot/bin"
printf '#!/bin/sh\n[ "$1" != ls-files ] || exit 1\nexec "%s" "$@"\n' "$(command -v git)" \
    > "$badroot/bin/git"
chmod +x "$badroot/bin/git"
case_ 2 "a failing git ls-files is exit 2, not clean" \
    env -u LINT_MODE "PATH=$badroot/bin:$PATH" ci/linter/lint-sh.sh

# says_ <text> <command>...: the command's exit status, or 9 when the text is
# not in its output.
says_() {
    bash -c 'out="$("$@" 2>&1)"; got=$?; printf "%s\n" "$out"
        printf "%s\n" "$out" | grep -qF -- "$0" || exit 9; exit "$got"' "$@"
}

# A typo beside a valid name must not be skipped; and --staged says what it reads.
case_ 2 "an unknown name beside a valid one in LINT_ONLY" \
    says_ "unknown checker in LINT_ONLY: nosuchchecker" \
    env LINT_ONLY="sh nosuchchecker" ci/linter/run-all.sh
case_ 0 "--help: --staged reads from disk" \
    says_ "are read from disk" ci/linter/run-all.sh --help

# The bump scripts, on a copy of the tree with a stub for the network.
bump="$badroot/bump"
mkdir -p "$bump/ci/tools" "$bump/ci/linter" "$bump/.github/workflows" "$bump/bin"
cp ci/tools/bump-actions.sh ci/tools/bump-tools.sh "$bump/ci/tools/"
old_sha="$(printf '%040d' 1)" tag_sha="$(printf '%040d' 2)" commit_sha="$(printf '%040d' 3)"
printf '      - uses: actions/checkout@%s # v5\n' "$old_sha" > "$bump/pin.orig"
# The stub lists releases in the order given. One call gives at most one page;
# only --paginate gives them all. With STUB_JSON it runs the -q filter on that.
cat > "$bump/bin/gh" <<'STUB'
#!/bin/sh
case "$1 $2" in
    "release list") printf '%s\n' $STUB_RELEASES | head -n 40; exit "${STUB_LIST_RC:-0}" ;;
    "api --paginate") [ -z "$STUB_JSON" ] || { printf '%s\n' "$STUB_JSON" | jq -r "$5"; exit; }
        printf '%s\n' $STUB_RELEASES; exit "${STUB_LIST_RC:-0}" ;;
    "api repos/actions/checkout/releases"*) printf '%s\n' $STUB_RELEASES | head -n 100 ;;
    "api repos/actions/checkout/git/ref/tags/v5."*) echo "$STUB_REF"; exit "${STUB_RC:-0}" ;;
    "api repos/actions/checkout/git/tags/"*) echo "commit $STUB_COMMIT" ;;
    *) exit 1 ;;
esac
STUB
chmod +x "$bump/bin/gh"
# bump_ <exit> <expected pin> <ref answer> <ref exit> <description>
bump_() {
    cp "$bump/pin.orig" "$bump/.github/workflows/x.yml"
    case_ "$1" "bump-actions: $5" env "PATH=$bump/bin:$PATH" "STUB_REF=$3" "STUB_RC=$4" \
        "STUB_COMMIT=$commit_sha" "STUB_RELEASES=v5.1.0" "$bump/ci/tools/bump-actions.sh"
    case_ 0 "bump-actions: $5, pin" grep -q "@$2 " "$bump/.github/workflows/x.yml"
}
bump_ 1 "$old_sha" "" 1 "a failing lookup changes nothing"
bump_ 1 "$old_sha" "tree $tag_sha" 0 "an unexpected type changes nothing"
bump_ 0 "$commit_sha" "tag $tag_sha" 0 "an annotated tag gives its commit"
bump_ 0 "$commit_sha" "commit $commit_sha" 0 "a lightweight tag"

# releases_ <exit> <output text> <pinned tag> <releases> <list exit> <expected pin> <description>
releases_() {
    printf '      - uses: actions/checkout@%s # %s\n' "$old_sha" "$3" > "$bump/.github/workflows/x.yml"
    case_ "$1" "bump-actions: $7" says_ "$2" env "PATH=$bump/bin:$PATH" "STUB_RELEASES=$4" \
        "STUB_LIST_RC=$5" "STUB_REF=commit $commit_sha" "$bump/ci/tools/bump-actions.sh"
    case_ 0 "bump-actions: $7, pin" grep -q "@$6\$" "$bump/.github/workflows/x.yml"
}
releases_ 0 "-> ${commit_sha:0:12} (v5.10.0)" v5 "v5.2.0 v5.10.0 v5.9.9" 0 \
    "$commit_sha # v5.10.0" "the highest version wins, not the first listed"
releases_ 0 "kept actions/checkout at v5.3.0" v5.3.0 "v5.2.9" 0 \
    "$old_sha # v5.3.0" "a pin never goes down"
many="$(printf 'v6.%s.0 ' $(seq 150))"
releases_ 0 "newer MAJOR available (v7.0.0)" v5 "v7.0.0 $many v5.1.0" 0 \
    "$commit_sha # v5.1.0" "the pinned major is found beyond the first pages"
releases_ 1 "the release list could not be read" v5 "v5.1.0" 1 \
    "$old_sha # v5" "a failing release list is not an empty one"
releases_ 0 "(v5.2.0+build.1)" v5 "v5.1.0 v5.2.0+build.1" 0 \
    "$commit_sha # v5.2.0+build.1" "a release with build metadata counts"
STUB_JSON='[{"tag_name":"v5.3.0","draft":true},{"tag_name":"v5.2.0","prerelease":true},
    {"tag_name":"v5.1.0"}]' releases_ 0 "(v5.1.0)" v5 "" 0 \
    "$commit_sha # v5.1.0" "drafts and pre-releases are left out"
# The same action and sha under a tag and under a longer one that starts with it.
printf '      - uses: actions/checkout@%s # %s\n' "$old_sha" v5 "$old_sha" v5.0.1 \
    > "$bump/.github/workflows/x.yml"
case_ 0 "bump-actions: a tag and a longer one" env "PATH=$bump/bin:$PATH" STUB_RELEASES=v5.1.0 \
    "STUB_REF=commit $commit_sha" "$bump/ci/tools/bump-actions.sh"
case_ 0 "bump-actions: a tag and a longer one, pins" \
    test "$(grep -c "@$commit_sha # v5\.1\.0\$" "$bump/.github/workflows/x.yml")" = 2

# grep's error is not "no pins found": here it has no .github/ to read.
mkdir -p "$bump/nogithub/ci/tools"
cp ci/tools/bump-actions.sh "$bump/nogithub/ci/tools/"
case_ 1 "bump-actions: an unreadable .github/ stops it" \
    says_ "could not read .github/" env "PATH=$bump/bin:$PATH" \
    "$bump/nogithub/ci/tools/bump-actions.sh" --dry-run

printf '#!/bin/sh\necho %s\n' "'{\"info\": {\"version\": \"2.0.0\"}}'" > "$bump/bin/curl"
chmod +x "$bump/bin/curl"
# pins_ <exit> <version in the installer> <version in lint-c.sh> <description>
pins_() {
    printf 'semgrep==%s\nruff==%s\n' "$2" 2.0.0 > "$bump/ci/linter/install-linters.sh"
    printf 'semgrep==%s\n' "$3" > "$bump/ci/linter/lint-c.sh"
    case_ "$1" "bump-tools: $4" env "PATH=$bump/bin:$PATH" "$bump/ci/tools/bump-tools.sh" --dry-run
}
pins_ 0 2.0.0 2.0.0 "equal pins, already newest"
pins_ 1 2.0.0 1.0.0 "one pin behind, the first already newest"
pins_ 1 1.0.0 0.9.0 "pins that disagree before a bump"

# compute-versions.sh, on a copy with stubs for the network and throw-away keys, one
# for each project and one that has expired.
srv="${badroot:?}/srv"
srv_keys="$srv/.github/scripts/release-keys"
mkdir -p "$srv_keys" "$srv/bin" "$srv/www" "$srv/made"
mkdir -m 700 "$srv/gpg"
cp .github/scripts/compute-versions.sh "$srv/.github/scripts/"
gpg_() {
    gpg --no-options --homedir "$srv/gpg" --batch --yes --pinentry-mode loopback \
        --passphrase '' "$@" 2>> "$srv/gpg.log"
}
gpg_ --quick-gen-key nginx@example.org ed25519 sign never
gpg_ --quick-gen-key angie@example.org ed25519 sign never
gpg_ --faked-system-time 20200101T000000 --quick-gen-key expired@example.org ed25519 sign 1y
for name in nginx angie; do gpg_ --export "$name@example.org" > "$srv_keys/$name.gpg"; done
# sign_ <signer> <file> [gpg option]...
sign_() { gpg_ --local-user "$1@example.org" --armor --output "$2.asc" "${@:3}" --detach-sign "$2"; }
for name in nginx-1.31.1 nginx-1.31.2 nginx-1.30.2 angie-1.12.6 angie-1.12.10 angie-1.13.0; do
    mkdir "$srv/made/$name"
    tar -czf "$srv/www/$name.tar.gz" -C "$srv/made" "$name"
    sign_ "${name%%-*}" "$srv/www/$name.tar.gz"
done
printf '<a href="/download/nginx-%s.tar.gz">\n' 1.31.2 1.31.1 1.30.2 1.26.3 > "$srv/www/download.html"
cp -r "$srv/www" "$srv/www.orig"
# curl gives the file with the last part of the URL as its name.
cat > "$srv/bin/curl" <<'STUB'
#!/bin/sh
while [ "$#" -gt 1 ]; do [ "$1" != -o ] || out="$2"; shift; done
cp "$STUB_WWW/${1##*/}" "$out" 2>/dev/null || exit 22
STUB
cat > "$srv/bin/gh" <<'STUB'
#!/bin/sh
[ "$*" = "api repos/webserver-llc/angie/releases/latest --jq $4" ] || exit 9
printf '%s\n' "$STUB_ANGIE" | jq -r "$4" || exit 1
exit "${STUB_RC:-0}"
STUB
chmod +x "$srv/bin/"*
# srv_env <mainline> <stable> <angie>: versions.env with these. The checksum is "old"
# for a version that the site does not have.
srv_env() {
    local pin version sum release
    for pin in "NGINX_MAINLINE NGINX_MAINLINE nginx-$1" "NGINX_STABLE NGINX_STABLE nginx-$2" \
        "NGINX_OLDEST NGINX_OLDEST nginx-1.26.3" "ANGIE_VERSION ANGIE angie-$3"; do
        read -r version sum release <<< "$pin"
        printf '%s=%s\n' "$version" "${release#*-}"
        printf '%s_SHA256=%s\n' "$sum" "$(sha256sum "$srv/www.orig/$release.tar.gz" 2>/dev/null |
            grep -oE '^[0-9a-f]{64}' || echo old)"
    done
}
srv_before=(1.31.1 1.30.1 1.12.7)
# srv_ <exit> <output text> <description> <mainline> <stable> <Angie> [variable]...
# The versions are those that must be pinned after it, and every other line must be as
# before. Call it after a change to $srv/www, which it puts back.
srv_() {
    local want="$1" text="$2" desc="$3" after=("${@:4:3}"); shift 6
    srv_env "${srv_before[@]}" > "$srv/.github/versions.env"
    srv_env "${after[@]}" > "$srv/after.env"
    case_ "$want" "compute-versions: $desc" says_ "$text" env "PATH=$srv/bin:$PATH" \
        "STUB_WWW=$srv/www" 'STUB_ANGIE={"tag_name": "Angie-1.12.10"}' "$@" \
        "$srv/.github/scripts/compute-versions.sh"
    case_ 0 "compute-versions: $desc, pins" diff "$srv/after.env" "$srv/.github/versions.env"
    rm -rf "$srv/www"
    cp -r "$srv/www.orig" "$srv/www"
}
kept=("${srv_before[@]}")
srv_ 0 "ANGIE_VERSION: 1.12.7 -> 1.12.10" "newer versions" 1.31.2 1.30.2 1.12.10
srv_before=(1.31.2 1.30.2 1.12.10)
srv_ 0 "ANGIE_VERSION: stays 1.12.10" "the same versions" "${srv_before[@]}"
# No download then either.
rm "$srv/www/"*.tar.gz*
srv_ 0 "ANGIE_VERSION: stays 1.12.10" "the same versions need no tarball" "${srv_before[@]}"
srv_before=(1.31.10 1.30.10 1.12.10)
srv_ 0 "ANGIE_VERSION: stays 1.12.10" "older versions" "${srv_before[@]}" \
    'STUB_ANGIE={"tag_name": "Angie-1.12.6"}'
srv_before=("${kept[@]}")
# The nginx versions come first, and are newer in all of these: they must not move alone.
srv_ 1 "no release version found for ANGIE_VERSION" "Angie marked as a pre-release" "${kept[@]}" \
    'STUB_ANGIE={"tag_name": "Angie-1.13.0", "prerelease": true}'
srv_ 1 "no release version found for ANGIE_VERSION" "Angie marked as a draft" "${kept[@]}" \
    'STUB_ANGIE={"tag_name": "Angie-1.13.0", "draft": true}'
srv_ 1 "found for ANGIE_VERSION: '1.13.0-rc1'" "a pre-release by its name" "${kept[@]}" \
    'STUB_ANGIE={"tag_name": "Angie-1.13.0-rc1"}'
srv_ 1 "no release version found for ANGIE_VERSION" "an answer without a version" "${kept[@]}" \
    'STUB_ANGIE={"message": "x"}'
srv_ 1 "release of Angie cannot be read" "an answer that is no JSON" "${kept[@]}" 'STUB_ANGIE=<html>'
srv_ 1 "release of Angie cannot be read" "a failing call" "${kept[@]}" STUB_RC=1
echo '<html>' > "$srv/www/download.html"
srv_ 1 "no release version found for NGINX_MAINLINE" "a page without nginx versions" "${kept[@]}"
rm "$srv/www/download.html"
srv_ 1 "page of nginx cannot be read" "no nginx page" "${kept[@]}"
for name in nginx-1.31.2 angie-1.12.10; do
    file="$srv/www/$name.tar.gz"
    rm "$file"
    srv_ 1 "$name.tar.gz cannot be downloaded" "$name without a tarball" "${kept[@]}"
    rm "$file.asc"
    srv_ 1 "the signature of $name.tar.gz cannot be downloaded" "$name without a signature" "${kept[@]}"
    echo x > "$file.asc"
    srv_ 1 "$name.tar.gz has no good signature" "$name with an unreadable signature" "${kept[@]}"
    tar -czf "$file" -C "$srv/made" "$name" --owner=x
    srv_ 1 "$name.tar.gz has no good signature" "$name changed after signing" "${kept[@]}"
    # The key of the other project is as unknown here as any other.
    other=nginx
    [ "${name%%-*}" != nginx ] || other=angie
    sign_ "$other" "$file"
    srv_ 1 "$name.tar.gz has no good signature" "$name signed with another key" "${kept[@]}"
    # A good signature, but of a text that is in the signature file itself.
    echo hello | gpg_ --local-user "${name%%-*}@example.org" --clearsign > "$file.asc"
    srv_ 1 "$name.tar.gz has no good signature" "$name with a signed text" "${kept[@]}"
    old=nginx-1.31.1
    [ "$other" = angie ] || old=angie-1.12.6
    cp "$srv/www/$old.tar.gz" "$file"
    cp "$srv/www/$old.tar.gz.asc" "$file.asc"
    srv_ 1 "holds something else than $name" "$old under the name of $name" "${kept[@]}"
    # The key is pinned, the signature is from before its end.
    cp "$srv_keys/${name%%-*}.gpg" "$srv/key"
    gpg_ --export expired@example.org > "$srv_keys/${name%%-*}.gpg"
    sign_ expired "$file" --faked-system-time 20200201T000000
    srv_ 1 "$name.tar.gz has no good signature" "$name signed with an expired key" "${kept[@]}"
    : > "$srv_keys/${name%%-*}.gpg"
    srv_ 1 "cannot be used" "$name with an empty key file" "${kept[@]}"
    cp "$srv/key" "$srv_keys/${name%%-*}.gpg"
done
gpgconf --homedir "$srv/gpg" --kill all
# The keys in the repository are the ones named here, and no others. In the colon format
# the line after "pub" has the fingerprint.
# key_ <nginx or angie> <fingerprint>
key_() {
    case_ 0 "release-keys: $1.gpg has exactly the key that was checked" \
        test "$(gpg --no-options --homedir "$srv/gpg" --show-keys --with-colons \
            ".github/scripts/release-keys/$1.gpg" 2>/dev/null |
            awk -F: '$1 == "pub" { getline; print $10 }')" = "$2"
}
key_ nginx 43387825DDB1BB97EC36BA5D007C8D7C15D87369
key_ angie EB8EAF3D4EF1B1ECF34865A2617AB978CB849A76

# lint-nginx.sh on one file: the file name is printed, and NOLINT-nginx holds for
# the include order.
ngx="$badroot/ngx"
mkdir -p "$ngx/ci/linter" "$ngx/src"
git -C "$ngx" init -q
cp ci/linter/lib.sh ci/linter/lint-nginx.sh "$ngx/ci/linter/"
# nginx_ <exit> <output regex> <first line of the file> <description>
nginx_() {
    printf '%s\n#include <ngx_config.h>\n' "$3" > "$ngx/src/x.c"
    case_ "$1" "lint-nginx: $4" bash -c 'cd "$0" && out="$(ci/linter/lint-nginx.sh src/x.c)"
        rc=$?; printf "%s\n" "$out"; printf "%s\n" "$out" | grep -qE "$1" || exit 9
        exit "$rc"' "$ngx" "$2"
}
nginx_ 1 'src/x\.c:1:.*include' '#include <ngx_core.h>' "include order is checked"
nginx_ 0 'clean' '#include <ngx_core.h> /* NOLINT-nginx */' "include order honours NOLINT-nginx"
nginx_ 1 'src/x\.c:1:.*trailing' '// x ' "one file still gives file:line"

# install-linters.sh with an older ruff first on PATH and pipx's bin directory
# not on it. Every tool is a stub; sudo and apt-get only fail.
inst="$badroot/inst"
# pin_ <tool>: the version install-linters.sh wants, so a bump needs no edit here.
pin_() { sed -n "s/.*\"$1:$1==\([0-9.]*\)\".*/\1/p" ci/linter/install-linters.sh; }
mkdir -p "$inst/path" "$inst/pipx-bin"
for t in shellcheck cppcheck flawfinder yamllint python3 zizmor codespell \
    pre-commit actionlint gitleaks rustfmt cargo-deny; do
    printf '#!/bin/sh\nexit 0\n' > "$inst/path/$t"
done
printf '#!/bin/sh\nexit 1\n' > "$inst/path/sudo"
cp "$inst/path/sudo" "$inst/path/apt-get"
printf '#!/bin/sh\necho ruff 0.16.1\n' > "$inst/path/ruff"
printf '#!/bin/sh\necho %s\n' "$(pin_ semgrep)" > "$inst/path/semgrep"
cat > "$inst/path/pipx" <<'STUB'
#!/bin/sh
case "$1" in
    environment) echo "$STUB_BIN" ;;
    install) printf '#!/bin/sh\necho ruff %s\n' "$STUB_PIN" > "$STUB_DEST/ruff"
             chmod +x "$STUB_DEST/ruff" ;;
esac
STUB
chmod +x "$inst/path/"*
# inst_ <exit> <description> <env arguments>...
inst_() {
    local want="$1" desc="$2"; shift 2
    rm -f "$inst/pipx-bin/ruff" "$inst/github_path"
    case_ "$want" "install-linters: $desc" env -u GITHUB_PATH -u LINT_ONLY \
        "PATH=$inst/path:/usr/bin:/bin" "STUB_BIN=$inst/pipx-bin" \
        "STUB_DEST=$inst/pipx-bin" "STUB_PIN=$(pin_ ruff)" "$@" ci/linter/install-linters.sh
}
inst_ 0 "in a GitHub job the pinned ruff wins" "GITHUB_PATH=$inst/github_path"
case_ 0 "install-linters: the job's later steps get pipx's directory" \
    grep -qxF "$inst/pipx-bin" "$inst/github_path"
inst_ 1 "outside a job an older ruff is reported"
inst_ 0 "LINT_ONLY leaves out what its checkers do not run" LINT_ONLY=sh
inst_ 1 "LINT_ONLY installs what its checker runs" LINT_ONLY=python
inst_ 2 "a name in LINT_ONLY that is no checker is refused" LINT_ONLY=nosuchchecker
# Every checker has its tools listed; one that has not would be refused here.
for s in ci/linter/lint-*.sh; do
    n="${s#ci/linter/lint-}"; n="${n%.sh}"
    inst_ 0 "the tools of $n are known" "GITHUB_PATH=$inst/github_path" "LINT_ONLY=$n"
done
inst_ 1 "no bin directory from pipx is a failure" \
    "GITHUB_PATH=$inst/github_path" STUB_BIN=
# apt succeeds here, and the python3 on PATH still has no yaml.
mkdir "$inst/noyaml"
printf '#!/bin/sh\nexit 0\n' > "$inst/noyaml/sudo"
cp "$inst/noyaml/sudo" "$inst/noyaml/apt-get"
printf '#!/bin/sh\nexit 1\n' > "$inst/noyaml/python3"
chmod +x "$inst/noyaml/"*
case_ 1 "install-linters: a python3 that cannot import yaml is a failure" \
    says_ "$inst/noyaml/python3 cannot import yaml" env -u LINT_ONLY \
    "PATH=$inst/noyaml:$inst/path:/usr/bin:/bin" "GITHUB_PATH=$inst/github_path" \
    "STUB_BIN=$inst/pipx-bin" "STUB_DEST=$inst/pipx-bin" "STUB_PIN=$(pin_ ruff)" \
    ci/linter/install-linters.sh

# A path given as ./x selects the same files as x. Each stub marks, by its exit
# status, that the checker got as far as the tool.
dot="$badroot/dot"
mkdir "$dot"
for t in yamllint zizmor; do printf '#!/bin/sh\nexit 0\n' > "$dot/$t"; done
printf '#!/bin/sh\nexit 1\n' > "$dot/actionlint"
printf '#!/bin/sh\nexit 7\n' > "$dot/python3"
chmod +x "$dot/"*
case_ 1 "lint-yaml: ./ on a workflow still runs actionlint" \
    env "PATH=$dot:$PATH" ci/linter/lint-yaml.sh ./.github/workflows/ci.yml
# The rules compare files, so they run whichever files are given.
case_ 7 "lint-workflows: a README alone still runs the checks" \
    env "PATH=$dot:$PATH" ci/linter/lint-workflows.sh README.md

# A name with a space, a non-ASCII letter or a newline is one file in every mode.
# Each file has trailing whitespace, so lint-nginx.sh must report exactly it.
names="$badroot/names"
mkdir -p "$names/ci/linter" "$names/src" "$names/.github/workflows" "$names/bin"
# The repository variables of a git hook would point git at the real checkout.
clean_env=(env -u GIT_DIR -u GIT_WORK_TREE -u GIT_INDEX_FILE -u LINT_MODE)
"${clean_env[@]}" git -C "$names" init -q
cp ci/linter/lib.sh ci/linter/lint-nginx.sh ci/linter/lint-yaml.sh "$names/ci/linter/"
# name_ <description> <file name>
name_() {
    local mode
    printf '// x \n' > "$names/src/$2"
    "${clean_env[@]}" git -C "$names" add -- "src/$2"
    for mode in all staged explicit; do
        local args=() lint_mode="$mode"
        [ "$mode" != explicit ] || { args=("./src/$2"); lint_mode=all; }
        case_ 1 "lint_files: a name with $1, $mode" \
            says_ "lint-nginx: 1 file(s)" "${clean_env[@]}" "LINT_MODE=$lint_mode" \
            bash -c 'cd "$0" && exec ci/linter/lint-nginx.sh "$@"' "$names" "${args[@]}"
    done
    "${clean_env[@]}" git -C "$names" rm -qf -- "src/$2"
    mkdir -p "$names/src"
}
name_ "a space" 'a b.c'
name_ "a non-ASCII letter" $'caf\303\251.c'
name_ "a newline" $'n\nl.c'

# lint-yaml.sh gives actionlint such a workflow as one argument.
printf 'on: push\n' > "$names/.github/workflows/"$'n\nl.yml'
for t in yamllint zizmor; do printf '#!/bin/sh\nexit 0\n' > "$names/bin/$t"; done
printf '#!/bin/sh\nfor last; do :; done\n[ ! -f "$last" ] || exit 7\n' > "$names/bin/actionlint"
chmod +x "$names/bin/"*
"${clean_env[@]}" git -C "$names" add -- .github
case_ 1 "lint-yaml: a workflow name with a newline reaches actionlint" \
    says_ "actionlint (1 workflow(s))" "${clean_env[@]}" "PATH=$names/bin:$PATH" \
    bash -c 'cd "$0" && exec ci/linter/lint-yaml.sh' "$names"

# A name in the root with a leading dash is a file for yamllint, not an option.
printf 'a: 1\n' > "$names/-x.yml"
printf '#!/bin/sh\n[ "$#" -eq 1 ] && [ "$1" = ./-x.yml ]\n' > "$names/bin/yamllint"
case_ 0 "lint_files: a name with a leading dash is not an option" \
    "${clean_env[@]}" "PATH=$names/bin:$PATH" \
    bash -c 'cd "$0" && exec ci/linter/lint-yaml.sh ./-x.yml' "$names"

# A failing git diff is exit 2 in staged mode too.
printf '#!/bin/sh\n[ "$1" != diff ] || exit 1\nexec "%s" "$@"\n' "$(command -v git)" \
    > "$names/bin/git"
chmod +x "$names/bin/git"
case_ 2 "a failing git diff --cached is exit 2, not clean" \
    env LINT_MODE=staged "PATH=$names/bin:$PATH" ci/linter/lint-sh.sh

# The checks that bump-pr.sh wants to be required are the jobs that ci.yml runs. A
# renamed job would leave its old name required, and no pull request could merge.
# required_ <tree>
required_() {
    WORKFLOW_POLICY_ROOT="$1" PYTHONDONTWRITEBYTECODE=1 python3 - <<'PY'
import json, sys

sys.path.insert(0, "ci/linter")
import workflow_policy as policy

ran = set()
for _, call in policy.jobs(policy.load(policy.WORKFLOWS / "ci.yml")):
    member = policy.load(policy.WORKFLOWS / call["uses"].rpartition("/")[2])
    ran |= {
        f"{call['name']} / "
        + job["name"].replace("${{ matrix.nginx }}", str(leg.get("nginx", "")))
        for _, job in policy.jobs(member)
        for leg in policy._legs(job)
    }
with open("ci/tools/required-checks.json") as f:
    rules = json.load(f)["rules"]
wanted = {c["context"] for r in rules for c in r["parameters"]["required_status_checks"]}
for name in sorted(ran ^ wanted):
    print("only", "in ci.yml:" if name in ran else "in required-checks.json:", name)
sys.exit(ran != wanted)
PY
}
case_ 0 "required checks: the same as the jobs of ci.yml" required_ .
renamed="$badroot/renamed"
mkdir -p "$renamed/.github"
cp -r .github/workflows "$renamed/.github/"
sed -i 's/^    name: Semgrep, C scanners, cargo-deny$/    name: Renamed/' \
    "$renamed/.github/workflows/security-scanners.yml"
export -f required_
case_ 1 "required checks: a renamed job is noticed" \
    says_ "only in ci.yml: Security Scanners / Renamed" bash -c 'required_ "$1"' _ "$renamed"

# bump-pr.sh, in a repository of its own with a stub for GitHub, which makes the commit
# from what it is sent and refuses auto-merge as GitHub does. That GitHub waits for a
# required check is its part; the script's is to see that each one is required.
pr="$badroot/pr"
mkdir -p "$pr/ci/tools" "$pr/bin"
cp ci/tools/bump-pr.sh ci/tools/required-checks.json "$pr/ci/tools/"
printf 'old\n' > "$pr/tool.sh"
chmod +x "$pr/tool.sh"
printf 'old\n' > "$pr/gone"
"${clean_env[@]}" git -C "$pr" init -q -b master
"${clean_env[@]}" git -C "$pr" add ci tool.sh gone
"${clean_env[@]}" git -C "$pr" -c user.name=t -c user.email=t@example.org \
    -c commit.gpgsign=false -c core.hooksPath=/dev/null commit -qm base
cat > "$pr/bin/gh" <<'STUB'
#!/usr/bin/env bash
# STUB_FAIL names the call that fails; the other STUB_ variables change an answer.
set -euo pipefail
printf '%s\n' "${*//$'\n'/ }" >> "$STUB_LOG"
filter=.
for arg; do [ "${last:-}" != --jq ] || filter="$arg"; last="$arg"; done
answer() { jq -r "$filter"; }
step() { [ "${STUB_FAIL:-}" != "$1" ] || { echo "stub: $1 failed" >&2; exit 1; }; }
oid=1111111111111111111111111111111111111111
case "$*" in
    "api repos/o/r/git/refs "*) step ref ;;
    "api graphql --input - "*)
        step commit
        sent="$(cat)"
        GIT_INDEX_FILE="$(mktemp -u)"
        export GIT_INDEX_FILE
        trap 'rm -f "$GIT_INDEX_FILE"' EXIT
        git read-tree HEAD
        changes='.variables.input.fileChanges'
        while IFS=$'\t' read -r path data; do
            mode="$(git ls-files -s -- "$path" | cut -d' ' -f1)"
            blob="$(base64 -d <<<"$data" | git hash-object -w --stdin)"
            git update-index --cacheinfo "${STUB_MODE:-$mode},$blob,$path"
        done < <(jq -r "$changes.additions[] | [.path, .contents] | @tsv" <<<"$sent")
        jq -r "$changes.deletions[].path" <<<"$sent" | xargs -r git update-index --force-remove
        jq -n --arg oid "$oid" --arg tree "$(git write-tree)" --argjson signed "${STUB_SIGNED:-true}" \
            '{data: {createCommitOnBranch: {commit:
                {oid: $oid, tree: {oid: $tree}, signature: {isValid: $signed}}}}}' | answer ;;
    "api repos/o/r/pulls "*)
        step pulls
        echo "{\"node_id\": \"PR_1\", \"head\": {\"sha\": \"${STUB_PR_HEAD:-$oid}\"},
            \"html_url\": \"https://example.org/pull/1\"}" | answer ;;
    "api repos/o/r/rules/branches/master?"*)
        step rules
        jq '[{type: "pull_request", ruleset_id: 1}] + [.rules[] + {ruleset_id: 2}]' \
            ci/tools/required-checks.json | jq "${STUB_RULES:-.}" | answer ;;
    "api repos/o/r/rulesets/2 "*)
        step ruleset
        echo "{\"current_user_can_bypass\": \"${STUB_BYPASS:-never}\"}" | answer ;;
    "api graphql "*enablePullRequestAutoMerge*)
        step arm
        [[ " $* " == *" head=${STUB_HEAD:-$oid} "* ]] || { echo "stub: the head moved" >&2; exit 1; }
        echo ARMED >> "$STUB_LOG"
        echo '{"data": {"enablePullRequestAutoMerge": {"pullRequest":
            {"autoMergeRequest": {"mergeMethod": "MERGE"}}}}}' | answer ;;
    *) echo "stub: unexpected call" >&2; exit 1 ;;
esac
STUB
chmod +x "$pr/bin/gh"
# pr_ <exit> <output text> <armed: 0 or 1> <last call> <description> [variable]...
# A merge would be a call after the last one named here, and the stub refuses it.
pr_() {
    local want="$1" text="$2" armed="$3" last="$4" desc="$5"; shift 5
    : > "$pr/log"
    "${clean_env[@]}" git -C "$pr" reset -q --hard
    printf 'new\n' > "$pr/tool.sh"
    rm "$pr/gone"
    case_ "$want" "bump-pr: $desc" says_ "$text" "${clean_env[@]}" "PATH=$pr/bin:$PATH" \
        "STUB_LOG=$pr/log" GH_TOKEN=stub-token GITHUB_REPOSITORY=o/r "$@" "$pr/ci/tools/bump-pr.sh"
    case_ 0 "bump-pr: $desc, auto-merge on: $armed" \
        test "$(grep -cx ARMED "$pr/log")" -eq "$armed"
    case_ 0 "bump-pr: $desc, last call" \
        bash -c 'grep -vx ARMED "$0" | tail -n 1 | grep -qF -- "$1"' "$pr/log" "$last"
    case_ 1 "bump-pr: $desc, no token in arguments or .git/config" \
        grep -q stub-token "$pr/log" "$pr/.git/config"
}
arm=enablePullRequestAutoMerge
pr_ 0 "GitHub merges it when the required checks are green" 1 "$arm" \
    "with every check required, auto-merge is turned on"
case_ 0 "bump-pr: the branch starts at the checked out commit" \
    grep -qF "sha=$("${clean_env[@]}" git -C "$pr" rev-parse HEAD)" "$pr/log"
pr_ 1 "does not require exactly" 0 rules/branches "a repository without the rule" \
    'STUB_RULES=map(select(.type == "pull_request"))'
# A red, running or missing check holds the merge only when it is required.
checks='.[1].parameters.required_status_checks'
while IFS= read -r name; do
    pr_ 1 "does not require exactly" 0 rules/branches "$name is not required" \
        "STUB_RULES=del(${checks}[] | select(.context == \"$name\"))"
done < <(jq -r '.rules[].parameters.required_status_checks[].context' ci/tools/required-checks.json)
pr_ 1 "does not require exactly" 0 rules/branches "one check too many is required" \
    "STUB_RULES=$checks += [{context: \"x\", integration_id: 15368}]"
pr_ 1 "does not require exactly" 0 rules/branches "a check that any app may report" \
    "STUB_RULES=del(${checks}[0].integration_id)"
pr_ 1 "can bypass ruleset 2" 0 rulesets/2 "a token that can bypass the rule" STUB_BYPASS=always
pr_ 1 "the branch moved" 0 r/pulls "the head moved before the pull request" STUB_PR_HEAD=2222
pr_ 1 "GitHub refused auto-merge" 0 "$arm" "the head moved after the pull request" STUB_HEAD=2222
pr_ 1 "files and modes" 0 "graphql --input" "a commit that lost a file mode" STUB_MODE=100644
pr_ 1 "is not signed" 0 "graphql --input" "a commit without a signature" STUB_SIGNED=false
# An error at any step ends the run there.
pr_ 1 "stub: ref failed" 0 git/refs "the branch already exists" STUB_FAIL=ref
pr_ 1 "stub: commit failed" 0 "graphql --input" "no commit" STUB_FAIL=commit
pr_ 1 "stub: pulls failed" 0 r/pulls "no pull request" STUB_FAIL=pulls
pr_ 1 "could not be read" 0 rules/branches "the rules cannot be read" STUB_FAIL=rules
pr_ 1 "can bypass ruleset 2 (unknown)" 0 rulesets/2 "the ruleset cannot be read" STUB_FAIL=ruleset
# GitHub's answer when nothing holds the merge: no fall back to a direct one.
pr_ 1 "GitHub refused auto-merge" 0 "$arm" "auto-merge is refused" STUB_FAIL=arm
"${clean_env[@]}" git -C "$pr" reset -q --hard
: > "$pr/log"
case_ 0 "bump-pr: nothing changed" says_ "nothing changed" "${clean_env[@]}" \
    "PATH=$pr/bin:$PATH" "STUB_LOG=$pr/log" GH_TOKEN=stub-token GITHUB_REPOSITORY=o/r \
    "$pr/ci/tools/bump-pr.sh"
case_ 1 "bump-pr: nothing changed, no call to GitHub" grep -q . "$pr/log"

# ----------------------------------------------------------------------------
# CI Deep, the badges, the runs that CI Deep starts, and the scan for secrets.

# deep_ <exit> <output text> <description> <command that breaks a copy of the tree>
deep_() {
    local tree="$badroot/deep"
    rm -rf "$tree"
    mkdir -p "$tree/.github" "$tree/ci/tools"
    cp -r .github/workflows "$tree/.github/"
    cp ci/run.sh "$tree/ci/"
    cp ci/tools/env.sh "$tree/ci/tools/"
    (cd "$tree" && bash -c "$4")
    case_ "$1" "ci-deep: $3" says_ "$2" env "WORKFLOW_POLICY_ROOT=$tree" \
        python3 ci/linter/workflow_policy.py deep
}
deep_ 0 "ci-deep: CI Deep has" "the tree as it is" true
deep_ 1 "stage new of ci/run.sh is not in CI Deep" "a stage that CI Deep does not run" \
    "printf 'stage_new() {\n    true\n}\n' >> ci/run.sh"
deep_ 1 "job extra of ci.yml is not started by CI Deep" "a job of ci.yml that CI Deep lacks" \
    "printf '  extra:\n    name: Extra\n    uses: \$/.github/workflows/extra.yml\n' >> .github/workflows/ci.yml"
deep_ 1 "stage asan is not run on angie" "a server that a workflow leaves out" \
    "sed -i 's/oldest, angie]/oldest]/' .github/workflows/asan.yml"
deep_ 1 "stage test is not run on beta" "a new server" \
    "printf '    beta) NGINX_RELEASE=beta ;;\n' >> ci/tools/env.sh"
deep_ 1 "stage asan of ci/run.sh is not in CI Deep" "a workflow that is no longer started" \
    "sed -i '/dispatch-run.sh asan.yml/d' .github/workflows/ci-deep.yml"
deep_ 1 "job complete of ci-deep.yml does not need ci" "a run that is complete without a job" \
    "sed -i 's/coverage, ci]/coverage]/' .github/workflows/ci-deep.yml"
deep_ 1 "stage test is not run on angie" "a server that CI Deep leaves out" \
    "sed -i 's/nginx: \[stable, oldest, angie\]/nginx: [stable, oldest]/' .github/workflows/ci-deep.yml"
deep_ 1 "job asan of ci-deep.yml starts a run without exec" "a step that a cancel cannot reach" \
    "sed -i 's/run: exec \(.*asan.yml\)/run: \\1/' .github/workflows/ci-deep.yml"

deep_ 2 "matrix exclude is not supported" "a server that a matrix excludes" \
    "sed -i 's/^\( *\)nginx: .*oldest, angie\]/&\n\1exclude:\n\1  - nginx: angie/' .github/workflows/asan.yml"

deep_ 2 "matrix include next to other keys" "a matrix that mixes include and a key" \
    "sed -i '/nginx: \[stable, oldest, angie\]/a\        include: [{nginx: stable}]' .github/workflows/ci-deep.yml"
deep_ 1 "stage asan is not run on angie" "a step that overrides the server of its job" \
    "sed -i 's/^\( *\)- run: .*ci\/run.sh asan$/&\n\1  env:\n\1    NGINX: mainline/' .github/workflows/asan.yml"
deep_ 2 "a workflow-level env sets NGINX" "a server set for a whole workflow" \
    "sed -i 's/^jobs:$/env:\n  NGINX: mainline\n&/' .github/workflows/asan.yml"
deep_ 1 "stage asan of ci/run.sh is not in CI Deep" "a stage that is only printed" \
    "sed -i 's/run: \(.*ci\/run.sh asan\)$/run: echo \1/' .github/workflows/asan.yml"

# dispatch-run.sh with a stub for GitHub. It logs its arguments.
run="$badroot/run"
mkdir "$run"
cat > "$run/gh" <<'STUB'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$STUB_LOG"
case "$*" in
    "api -X POST repos/o/r/actions/workflows/x.yml/dispatches "*)
        [ -z "${STUB_HOLD:-}" ] || sleep "$STUB_HOLD"
        [ -z "${STUB_START_RC:-}" ] || exit "$STUB_START_RC"
        printf '%s' "${STUB_ANSWER-{\"workflow_run_id\": 7\}}" ;;
    "api -X POST repos/o/r/actions/runs/7/cancel") ;;
    "api repos/o/r/actions/runs/7 --jq "*) [ -n "$STUB_RUN" ] || exit 1; jq -r "$4" <<<"$STUB_RUN" ;;
    *) echo "stub: unexpected call" >&2; exit 1 ;;
esac
STUB
chmod +x "$run/gh"
# state_ <status> <conclusion as JSON> [commit]
state_() { printf '{"status":"%s","conclusion":%s,"head_sha":"%s"}' "$1" "$2" "${3:-abc}"; }
# run_ <exit> <output text> <cancels> <description> <run state> [variable]...
run_() {
    local want="$1" text="$2" cancels="$3" desc="$4" state="$5"; shift 5
    : > "$run/log"
    case_ "$want" "dispatch-run: $desc" says_ "$text" env "PATH=$run:$PATH" "STUB_LOG=$run/log" \
        "STUB_RUN=$state" GITHUB_REPOSITORY=o/r GITHUB_REF_NAME=main GITHUB_SHA=abc \
        POLL_SECONDS=0 WAIT_SECONDS=60 "$@" timeout 60 ci/tools/dispatch-run.sh x.yml n=1
    case_ 0 "dispatch-run: $desc, cancels: $cancels" \
        test "$(grep -c '/cancel$' "$run/log")" -eq "$cancels"
}
run_ 0 "x.yml: success" 0 "a green run" "$(state_ completed '"success"')"
case_ 0 "dispatch-run: asks for the run's ID, and passes ref and inputs" \
    grep -qF -- '-f ref=main -F return_run_details=true -f inputs[n]=1' "$run/log"
run_ 1 "x.yml: failure" 0 "a failed run" "$(state_ completed '"failure"')"
run_ 1 "x.yml: cancelled" 0 "a cancelled run" "$(state_ completed '"cancelled"')"
run_ 1 "x.yml: skipped" 0 "a skipped run" "$(state_ completed '"skipped"')"
run_ 1 "could not be started" 0 "a refused start" "" STUB_START_RC=1
run_ 1 "GitHub named no run" 0 "an answer without a run" "" STUB_ANSWER=
run_ 1 "has not ended after 0 seconds" 1 "a run that never starts" \
    "$(state_ queued null)" WAIT_SECONDS=0
run_ 1 "main moved" 1 "a run of another commit" "$(state_ completed '"success"' def)"
run_ 1 "cannot be read" 1 "a run that cannot be read" ""

# A cancel as GitHub sends it: "bash -e <file>" runs the step, and only that process
# gets INT, later TERM. set -m, or the background job would ignore INT.
# signal_ <cancels> <exit> <description> <line of the step> [<logged call> <hold>]
# The signal comes after that call is logged: by default the first read of the run.
# With <hold> the stub keeps the dispatch call open for that many seconds.
signal_() {
    local pid got i
    : > "$run/log"
    printf '%s\n' "$4" > "$run/step.sh"
    set -m
    env "PATH=$run:$PATH" "STUB_LOG=$run/log" "STUB_RUN=$(state_ queued null)" \
        GITHUB_REPOSITORY=o/r GITHUB_REF_NAME=main GITHUB_SHA=abc \
        POLL_SECONDS=20 WAIT_SECONDS=60 "STUB_HOLD=${6:-}" bash -e "$run/step.sh" >"$run/step.out" 2>&1 &
    pid=$!
    set +m
    for ((i = 0; i < 100; i++)); do
        ! grep -q "${5:-^api repos/o/r/actions/runs/7 --jq}" "$run/log" || break
        sleep 0.1
    done
    kill -INT "$pid"
    for ((i = 0; i < 20; i++)); do
        kill -0 "$pid" 2>/dev/null || break
        sleep 0.1
    done
    kill -TERM "$pid" 2>/dev/null
    for ((i = 0; i < 50; i++)); do
        kill -0 "$pid" 2>/dev/null || break
        sleep 0.1
    done
    kill -KILL "$pid" 2>/dev/null
    wait "$pid" 2>/dev/null; got=$?
    # Without exec the script is still there.
    kill -KILL -- "-$pid" 2>/dev/null
    case_ 0 "dispatch-run: $3, exit $2 and cancels: $1" \
        test "$got:$(grep -c '/cancel$' "$run/log")" = "$2:$1"
}
signal_ 1 130 "a cancelled step with exec" "exec ci/tools/dispatch-run.sh x.yml"
signal_ 0 143 "a cancelled step without exec" "ci/tools/dispatch-run.sh x.yml"
signal_ 1 130 "a cancel while the run is being started" "exec ci/tools/dispatch-run.sh x.yml" \
    "/dispatches " 1

# notify-failure.sh: one issue, then comments on it.
note="$badroot/note"
mkdir "$note"
cat > "$note/gh" <<'STUB'
#!/bin/sh
echo "$1 $2 $3" >> "$STUB_LOG"
[ "$1 $2" != "issue list" ] || { echo "$STUB_OPEN"; exit "${STUB_LIST_RC:-0}"; }
STUB
chmod +x "$note/gh"
# note_ <exit> <open issue> <list exit> <last call> <description>
note_() {
    : > "$note/log"
    case_ "$1" "notify-failure: $5" env "PATH=$note:$PATH" "STUB_LOG=$note/log" "STUB_OPEN=$2" \
        "STUB_LIST_RC=$3" GITHUB_REPOSITORY=o/r RUN_NAME=x RUN_CONCLUSION=failure RUN_URL=u \
        ci/tools/notify-failure.sh
    case_ 0 "notify-failure: $5, last call" \
        bash -c 'tail -n 1 "$0" | grep -qF -- "$1"' "$note/log" "$4"
}
note_ 0 "" 0 "issue create" "no open issue, so one is opened"
note_ 0 12 0 "issue comment 12" "the open issue gets a comment"
note_ 1 "" 1 "issue list" "a list that cannot be read opens nothing"

# lint-gitleaks.sh hands gitleaks what is staged; the stub looks at it.
leak="$badroot/leak"
mkdir -p "$leak/ci/linter" "$leak/bin"
cp ci/linter/lib.sh ci/linter/lint-gitleaks.sh "$leak/ci/linter/"
"${clean_env[@]}" git -C "$leak" init -q
printf 'x\n' > "$leak/tracked"
printf 'x\n' > "$leak/untracked"
"${clean_env[@]}" git -C "$leak" add tracked ci
cat > "$leak/bin/gitleaks" <<'STUB'
#!/bin/sh
for tree; do :; done
[ -f "$tree/tracked" ] && [ ! -e "$tree/untracked" ] || exit 3
[ -z "${TOKEN:-}" ] || ! grep -rqF -- "$TOKEN" "$tree" || exit 1
exit "$STUB_RC"
STUB
chmod +x "$leak/bin/gitleaks"
for pair in 0:0 1:1 126:2; do
    case_ "${pair#*:}" "lint-gitleaks: gitleaks exit ${pair%:*}, staged files only" \
        "${clean_env[@]}" "PATH=$leak/bin:$PATH" "STUB_RC=${pair%:*}" \
        bash -c 'cd "$0" && exec ci/linter/lint-gitleaks.sh' "$leak"
done
# Built from parts, so that no scanner finds a token in this file.
token="gh""p_$(printf '%s' 0123456789 abcdefghij KLMNOPQRST uvwxyz)"
printf '%s\n' "$token" > "$leak/secret"
"${clean_env[@]}" git -C "$leak" add secret
rm "$leak/secret"
case_ 1 "lint-gitleaks: a token that is staged and removed on disk is found" \
    "${clean_env[@]}" "PATH=$leak/bin:$PATH" STUB_RC=0 "TOKEN=$token" \
    bash -c 'cd "$0" && exec ci/linter/lint-gitleaks.sh' "$leak"
"${clean_env[@]}" git -C "$leak" rm -q --cached secret
rm "$leak/tracked"
case_ 0 "lint-gitleaks: a tracked file deleted on disk is scanned from the index" \
    "${clean_env[@]}" "PATH=$leak/bin:$PATH" STUB_RC=0 "TOKEN=$token" \
    bash -c 'cd "$0" && exec ci/linter/lint-gitleaks.sh' "$leak"

# release-check.sh with a stub for GitHub. STUB_RUNS are the runs and STUB_JOB the
# conclusion of "Complete run"; the script's own jq filters run.
rel="$badroot/release"
mkdir "$rel"
cat > "$rel/gh" <<'STUB'
#!/bin/sh
# api --paginate <path> --jq <filter>
echo "$*" >> "$STUB_LOG"
case "$3" in
    */runs\?head_sha=*) [ -z "${STUB_LIST_RC:-}" ] || exit 1 ;;
    */jobs\?*) [ -z "${STUB_JOBS_RC:-}" ] || exit 1 ;;
esac
case "$3" in
    *"/workflows/ci-deep.yml/runs?head_sha="*)
        printf '{"workflow_runs":[%s]}' "$STUB_RUNS" ;;
    *"/runs/7/attempts/$STUB_ATTEMPT/jobs?"*)
        printf '{"jobs":[{"name":"CI","conclusion":"success"}%s]}' \
            "${STUB_JOB:+,{\"name\":\"Complete run\",\"conclusion\":\"$STUB_JOB\"\}}" ;;
    *) exit 1 ;;
esac | jq -r "$5"
STUB
chmod +x "$rel/gh"
good=1111111111111111111111111111111111111111
other=2222222222222222222222222222222222222222
# rrun_ <status> <conclusion as JSON> [commit] [attempt]
rrun_() {
    printf '{"id":7,"run_attempt":%s,"status":"%s","conclusion":%s,"head_sha":"%s"}' \
        "${4:-1}" "$1" "$2" "${3:-$good}"
}
# rel_ <exit> <output text> <description> <runs> <Complete run> [variable]...
rel_() {
    local want="$1" text="$2" desc="$3" runs="$4" job="$5"; shift 5
    case_ "$want" "release-check: $desc" says_ "$text" env "PATH=$rel:$PATH" \
        "STUB_LOG=$rel/log" "STUB_RUNS=$runs" "STUB_JOB=$job" STUB_ATTEMPT=1 "$@" \
        ci/tools/release-check.sh "$good"
}
green="$(rrun_ completed '"success"')"
rel_ 0 "every part passed" "a complete green run" "$green" success
rel_ 1 "attempt 1: failure" "a red run" "$(rrun_ completed '"failure"')" success
rel_ 1 "still in_progress" "a run that still runs" "$(rrun_ in_progress null)" success
rel_ 1 "no complete green run" "a run of another commit" \
    "$(rrun_ completed '"success"' "$other")" success
rel_ 1 "no complete green run" "no run" "" success
rel_ 1 '"Complete run": skipped' "one part, or too little fuzzing" "$green" skipped
rel_ 1 '"Complete run": missing' "no job Complete run" "$green" ""
rel_ 1 '"Complete run": failure' "a failed Complete run" "$green" failure
rel_ 1 "attempt 2: failure" "a later attempt that failed" \
    "$(rrun_ completed '"failure"' "$good" 2)" success STUB_ATTEMPT=2
rel_ 0 "attempt 2: every part passed" "the jobs of the latest attempt are read" \
    "$(rrun_ completed '"success"' "$good" 2)" success STUB_ATTEMPT=2
rel_ 2 "runs of CI Deep cannot be read" "a list that cannot be read" "" success STUB_LIST_RC=1
rel_ 2 "cannot be read" "jobs that cannot be read" "$green" success STUB_JOBS_RC=1
case_ 2 "release-check: a short commit is refused" ci/tools/release-check.sh 1111111

# A file under ci/ that ci/, .github/ or .githooks/ names has to exist: a comment or a
# workflow that names a file that went misleads. Exit 2 when no path is named at all.
# paths_ <tree>
paths_() (
    unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE
    cd "$1" || exit 2
    hits="$(git grep -InoP '(?<![\w-])ci/[\w./-]*\.[A-Za-z]\w*' -- ci .github .githooks)" || exit 2
    bad=0
    while IFS=: read -r file line path; do
        [ -e "$path" ] || { echo "$file:$line: no file $path"; bad=1; }
    done <<< "$hits"
    exit "$bad"
)
case_ 0 "paths: every file under ci/ that is named exists" paths_ .
# planted_ <exit> <file> <line with %s for the folder> <description>
# The folder is filled in here, so that this file does not name the missing path.
planted_() {
    local tree="$badroot/paths"
    rm -rf "$tree"
    mkdir -p "$tree/ci" "$tree/.github/workflows"
    "${clean_env[@]}" git -C "$tree" init -q
    printf '# ci/run.sh\n' > "$tree/ci/run.sh"
    # shellcheck disable=SC2059
    printf "$3\n" ci >> "$tree/$2"
    "${clean_env[@]}" git -C "$tree" add -A
    case_ "$1" "paths: $4" says_ "${5:-}" env -u GIT_DIR bash -c "$(declare -f paths_); paths_ \"\$0\"" "$tree"
}
planted_ 0 ci/run.sh '# see %s/run.sh.' "a file that exists"
planted_ 1 ci/run.sh '# see %s/gone.sh' "a missing file in a comment" "ci/run.sh:2: no file"
planted_ 1 .github/workflows/x.yml '      - run: ./%s/tools/gone.py' "a missing file in a workflow" \
    ".github/workflows/x.yml:1: no file"

# Outside a git checkout no linter can start: that is exit 2, never "clean".
nogit="$badroot/nogit"
mkdir -p "$nogit/ci"
cp -r ci/linter "$nogit/ci/"
for s in ci/linter/run-all.sh ci/linter/lint-*.sh; do
    case_ 2 "outside a git checkout: $s exits 2" env -u GIT_DIR -u GIT_WORK_TREE \
        "GIT_CEILING_DIRECTORIES=$badroot" bash -c 'cd "$0" && "$1"' "$nogit" "$s"
done

if [ "$rc" -eq 0 ]; then
    echo "== lint gate selftest: all controls held =="
else
    echo "== lint gate selftest: FAILED ==" >&2
fi
exit "$rc"
