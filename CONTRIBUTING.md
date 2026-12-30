# Contributing

## Set up

```sh
export PATH="${CARGO_HOME:-$HOME/.cargo}/bin:$HOME/.local/bin:$PATH"
ci/tools/install-tools.sh packages valgrind rust nightly deny
ci/linter/install-linters.sh
git config core.hooksPath .githooks
```

The last line lets every commit check the staged files.

## Run the checks

```sh
ci/linter/run-all.sh        # all linters
ci/run.sh                   # build, Clippy, unit tests, request tests, Valgrind
ci/run.sh asan fuzz         # the stages that need nightly Rust
NGINX=oldest ci/run.sh build test   # or stable, or angie
```

The CI tests are stages of `ci/run.sh`. To repeat a failed one, run the command that
the job shows. `clippy` and `unit` that are named before `test` run beside its parts,
and their output is printed with theirs.

For one request test, build first and give it the paths:

```sh
source ci/tools/env.sh
NGINX_BIN="$NGINX_BIN" MODULE_SO="$MODULE_SO" python3 ci/t/test_body.py
```

## CI

A pull request gets the quick checks. It starts `.github/workflows/ci.yml`, which calls
these:

- Lint: the other checkers of `ci/linter/`, among them gitleaks.
- Security Scanners: Semgrep, flawfinder and cppcheck over the source; cargo-deny
  over the dependencies.
- Build&Test, on nginx mainline: the build, Clippy, the oldest and the newest supported
  Rust, the unit tests, and the request tests except the long ones
  (`TEST_PROFILE=quick`). A change of only Markdown or `CHANGES` skips it.

Everything else is in CI Deep (`ci-deep.yml`). It runs monthly and has every test: it
starts Lint, CodeQL, Build&Test with the long tests, Security Scanners, Valgrind and
ASan (all servers), Fuzzing (an hour) and at the end CI, each as a run of its own. It
also builds and tests with nginx stable, the oldest supported nginx and Angie, compares with nginx that has the zlib-ng patch
(`ci/run.sh comparison`), makes a coverage report, and builds and tests the README's
build with clang (`ci/run.sh clang`).

To run the long tests by hand, locally or on GitHub:

```sh
ci/run.sh build valgrind              # NGINX=stable, oldest or angie for another server
ci/run.sh asan
FUZZ_SECONDS=3600 ci/run.sh fuzz
gh workflow run ci-deep.yml --ref <branch>                  # every part
gh workflow run ci-deep.yml --ref <branch> -f part=valgrind # one part: or asan
gh workflow run ci-deep.yml --ref <branch> -f part=fuzz -f fuzz_seconds=600
```

The local commands need the tools from "Set up"; `asan` and `fuzz` need nightly Rust.

A run of every part with an hour of fuzzing or more, and only such a run, has a
successful job "Complete run". CI Deep can start a workflow on a branch only after
the default branch has its `workflow_dispatch` trigger, and it fails when the branch
moves while it runs.

Bump versions (`bump.yml`) runs weekly: it checks the dependencies against new
security advisories, and opens a pull request with newer versions of nginx, Angie,
actions and linters, which merges by itself when the required checks are green. When a
scheduled run of CI Deep, CodeQL or Bump versions fails, an issue is opened, or the
open one gets a comment.

Known limit: those checks use nginx mainline only and have no Valgrind, ASan or fuzzing.
The pull request of the weekly bump merges without the rest, also when it has a newer
nginx stable or Angie. A fault that only CI Deep sees can be on `master` until its next
run. Start CI Deep by hand on a branch that changes the memory handling or a version.

The bump takes a new nginx or Angie only with a good PGP signature by a key in
`.github/scripts/release-keys/`. When a project signs with another key, the run fails:
compare the new key with the project's site, then add it to that project's file.

The versions and checksums of what CI downloads are in `.github/versions.env`. Two
kinds are elsewhere: `ci/tools/build-filter.sh` names the commits that it fetches, and
`ci/linter/install-linters.sh` has the version and checksum of actionlint and gitleaks.

## Release

A release needs a complete green CI Deep on the exact commit to be released, with the
job "Complete run". A run on another commit does not count, and neither does a partial
run: one part, or less than an hour of fuzzing. A commit added after the run needs a
new run.

```sh
gh workflow run ci-deep.yml --ref master
ci/tools/release-check.sh "$(git rev-parse <commit>)"   # exit 0: that run is there
```

The script only reads from GitHub. It does not approve a release or a tag; that is
decided apart from it.

## Where things are

```text
src/                    the module
.cargo/config.toml      CFLAGS of a plain build, for link-time optimisation
build.rs                compiles src/request.c, chooses the linker for that
ci/run.sh               the stages that CI runs
ci/t/                   request tests: a real nginx, real sockets; bench.py
ci/unit/                unit tests of src/cache.rs, which needs no nginx
ci/fuzz/                fuzzer of src/cache.rs; regressions/ has inputs that failed
ci/tools/               builds nginx, installs tools, checks memory, bumps versions
ci/linter/              the linters, see its README
.github/versions.env    pinned versions and checksums
.github/scripts/        finds newer nginx and Angie; the keys that sign them
```

## Rules

- A new test must fail when the code it covers is broken. Try that, and say in the
  test what makes it fail.
- An input that the fuzzer finds goes into `ci/fuzz/regressions/` as a `.bin` file.
- A new workflow with tests must be started by `ci-deep.yml`, and be called by
  `ci.yml` if a pull request is to run it. One with runs of its own needs a badge in
  the README.
