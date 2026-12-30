#!/usr/bin/env bash
# The checks that CI runs, as stages. The workflows call this same script.
#
#   ci/run.sh                 build, clippy, unit, test and valgrind; asan and fuzz
#                             need nightly Rust
#   ci/run.sh <stage>...      only these, in this order; the first is usually build
#
# Stages: build, clippy, unit, test, valgrind, asan, fuzz, comparison, coverage, clang.
# NGINX=stable or NGINX=oldest takes another nginx than the mainline one, NGINX=angie
# takes Angie. comparison builds the servers that it needs itself.
#
# TEST_PROFILE=quick is what a pull request runs: the test stage without the long tests
# (memory, coexist) and without the builds against other nginx sources.
#
# The test stage runs its parts side by side; CHECK_JOBS sets how many at once, 1 is
# one after the other. CARGO_BUILD_JOBS (default 8) bounds the compile jobs.
# clippy and unit that come before test run as parts of it.
set -euo pipefail
# shellcheck source=ci/tools/env.sh
source "$(dirname "${BASH_SOURCE[0]}")/tools/env.sh"
cd "$ROOT"
# What run_parts has running, for stop_parts.
declare -A running=()
# The stages that the test stage runs as its own parts.
beside=()
export NGINX_BIN MODULE_SO
TARGET="$(rustc -vV | sed -n "s/^host: //p")"
# The test files that need a server, each ci/t/test_<name>.py. memory is first: it
# is long, and the test stage starts its parts in this order.
REQUEST_TESTS=(memory body cache coexist comparison header breach_guard config harness http2 proxy_cache acme)
# Memory for one part of the test stage, a module build being the largest.
PART_MIB=768

stage_build() {
    ./ci/tools/build-nginx.sh
    cargo build --locked --release
    ./ci/tools/check-symbols.sh
}

stage_clippy() {
    cargo clippy --locked --workspace --all-targets -- -D warnings
    # The oldest Rust that Cargo.toml promises.
    CARGO_TARGET_DIR="$ROOT/target/oldest" cargo "+$RUST_OLDEST" check --locked
}

stage_unit() {
    cargo test --locked -p zlibng-unit
}

# Ends every part that still runs, with all that it started. Each part leads its own
# process group.
stop_parts() {
    local pid
    for pid in "${!running[@]}"; do
        kill -TERM -- "-$pid" 2>/dev/null || true
    done
    # Time to clean up, then no more waiting.
    for pid in "${!running[@]}"; do
        for _ in {1..150}; do
            kill -0 -- "-$pid" 2>/dev/null || break
            sleep 0.1
        done
        kill -KILL -- "-$pid" 2>/dev/null || true
    done
    running=()
    rm -rf "${parts_dir:?}"
}

# run_parts <at a time> <command>...: the commands side by side. Each one's output is
# printed whole when it ends, and those that failed are added to FAILED.
run_parts() {
    local jobs="$1" next=0 pid i status seconds label
    shift
    local parts=("$@") command
    running=() # process ID: index in parts
    parts_dir="$(mktemp -d)"
    trap stop_parts EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    while [ "$next" -lt "${#parts[@]}" ] || [ "${#running[@]}" -gt 0 ]; do
        while [ "$next" -lt "${#parts[@]}" ] && [ "${#running[@]}" -lt "$jobs" ]; do
            # It is there to print, even if the part is killed before it writes.
            : >"$parts_dir/$next.out"
            # Job control for this one: a process group, and SIGINT not ignored.
            set -m
            (
                read -ra command <<<"${parts[next]}"
                SECONDS=0
                # Not behind "||", which would switch errexit off in a function.
                set +e
                (
                    set -e
                    "${command[@]}"
                ) </dev/null >"$parts_dir/$next.out" 2>&1
                status=$?
                echo "$status $SECONDS" >"$parts_dir/$next.status"
            ) &
            running[$!]="$next"
            set +m
            next=$((next + 1))
        done
        # Only waits; the exit statuses are in the files.
        wait -n || true
        for pid in "${!running[@]}"; do
            if kill -0 "$pid" 2>/dev/null; then
                continue
            fi
            i="${running[$pid]}"
            unset "running[$pid]"
            # No file: the part was killed before it could write one.
            status=unknown seconds="?"
            if [ -f "$parts_dir/$i.status" ]; then
                read -r status seconds <"$parts_dir/$i.status" || status=unknown
            fi
            label="${parts[i]#with_filters }"
            label="${label/#stage_/stage }"
            echo "== $label: $seconds s, exit status $status"
            cat "$parts_dir/$i.out"
            [ "$status" = 0 ] || FAILED+=("$label")
        done
    done
    rm -rf "${parts_dir:?}"
    trap - EXIT INT TERM
}

# with_filters <command>...: the zstd and brotli modules, and then the command.
with_filters() {
    ./ci/tools/build-filter.sh zstd brotli
    "$@"
}

stage_test() {
    local profile="${TEST_PROFILE:-full}"
    case "$profile" in
        full)
            # The parts share the downloaded tarballs, so these are fetched before them.
            unpack_nginx "$NGINX_RELEASE" "$NGINX_SHA256"
            unpack_nginx "nginx-$NGINX_OLDEST" "$NGINX_OLDEST_SHA256"
            ;;
        quick) ;;
        *) echo "error: TEST_PROFILE is full or quick, not $profile" >&2; return 2 ;;
    esac

    # The request tests first: all but one are short, so the builds start soon.
    local variants variant name jobs compile parts=()
    for name in "${REQUEST_TESTS[@]}"; do
        [[ $profile != quick || ! $name =~ ^(memory|coexist)$ ]] || continue
        # Only coexist loads the other modules, so only it waits for their build.
        if [ "$name" = coexist ]; then
            parts+=("with_filters python3 ci/t/test_$name.py")
        else
            parts+=("python3 ci/t/test_$name.py")
        fi
    done
    # After the first, memory, which is the longest.
    parts=("${parts[0]}" "${beside[@]/#/stage_}" "${parts[@]:1}")
    beside=()
    if [ "$profile" = full ]; then
        variants="$(./ci/t/test-flags.sh --list)"
        for variant in $variants; do
            parts+=("./ci/t/test-flags.sh $variant")
        done
        parts+=(./ci/t/test-no-gzip.sh)
    fi
    parts+=(./ci/t/test-config.sh "python3 ci/t/bench.py --rounds 0")

    FAILED=()
    jobs="$(python3 ci/tools/memcheck.py --jobs "$PART_MIB")"
    echo "== ${#parts[@]} parts, $jobs at a time"
    # At most eight parts compile (test-flags.sh, test-no-gzip.sh, the other modules,
    # clippy and unit). Side by side each gets half the jobs: 4 times CARGO_BUILD_JOBS
    # in all.
    compile="$CARGO_BUILD_JOBS"
    [ "$jobs" -eq 1 ] || compile=$(((compile + 1) / 2))
    CARGO_BUILD_JOBS="$compile" run_parts "$jobs" "${parts[@]}"
    if [ "${#FAILED[@]}" -gt 0 ]; then
        printf 'failed: %s\n' "${FAILED[@]}" >&2
        return 1
    fi
}

request_tests() {
    local name
    for name in "${REQUEST_TESTS[@]}"; do
        python3 "ci/t/test_$name.py"
    done
}

stage_valgrind() {
    ./ci/tools/build-nginx.sh valgrind
    ./ci/tools/build-filter.sh zstd brotli
    NGINX_BIN="$NGINX_DIR-valgrind/objs/${NGINX_BIN##*/}" python3 ci/tools/memcheck.py valgrind
}

stage_asan() {
    ./ci/tools/build-nginx.sh plain asan
    ./ci/tools/build-filter.sh zstd brotli
    NGINX_BUILD_DIR="$NGINX_DIR-asan/objs" CARGO_TARGET_DIR="$ROOT/target/asan" \
        CC=clang CFLAGS="-fsanitize=address -fno-omit-frame-pointer -g" \
        RUSTFLAGS=-Zsanitizer=address ASAN_OPTIONS=detect_leaks=0 \
        cargo "+$RUST_NIGHTLY" build --locked --release --target "$TARGET"
    NGINX_BIN="$NGINX_DIR-asan/objs/${NGINX_BIN##*/}" \
        MODULE_SO="$ROOT/target/asan/$TARGET/release/${MODULE_SO##*/}" \
        python3 ci/tools/memcheck.py asan
}

# FUZZ_SECONDS=0 only replays the inputs that failed before.
stage_fuzz() {
    local flags=(-Zsanitizer=address --cfg fuzzing -Cdebug-assertions -Ccodegen-units=1
        # What cargo-fuzz passes to rustc. The last one is needed to link.
        -Cpasses=sancov-module -Cllvm-args=-sanitizer-coverage-level=4
        -Cllvm-args=-sanitizer-coverage-inline-8bit-counters
        -Cllvm-args=-sanitizer-coverage-pc-table
        -Cllvm-args=-sanitizer-coverage-trace-compares
        -Cllvm-args=-asan-globals=false)
    RUSTFLAGS="${flags[*]}" CARGO_TARGET_DIR="$ROOT/target/fuzz" \
        cargo "+$RUST_NIGHTLY" build --locked --release -p zlibng-fuzz --target "$TARGET"
    local program="$ROOT/target/fuzz/$TARGET/release/compressor" seconds="${FUZZ_SECONDS:-60}"
    # A run on files executes each of them once.
    "$program" ci/fuzz/regressions/*.bin
    if [ "$seconds" -gt 0 ]; then
        mkdir -p .build/corpus .build/crashes
        "$program" -max_total_time="$seconds" -max_len=512 -timeout=10 -print_final_stats=1 \
            -artifact_prefix="$ROOT/.build/crashes/" .build/corpus ci/fuzz/regressions
    fi
}

# The README's comparison table: nginx with the zlib-ng patch, and gzip_disable
# degradation.
stage_comparison() {
    ./ci/tools/build-comparison.sh
    local servers="$ROOT/.build/comparison"
    NGINX_BIN="$servers/stock/objs/nginx" python3 ci/t/test_comparison_patch.py Degradation
    NGINX_BIN="$servers/patched/objs/nginx" python3 ci/t/test_comparison_patch.py
}

# A report, not a check: which lines of src/*.rs the request tests execute.
stage_coverage() {
    local dir="$ROOT/target/coverage" tools
    tools="$(rustc --print target-libdir)/../bin"
    export LLVM_PROFILE_FILE="$dir/profiles/%p-%m.profraw"
    CARGO_TARGET_DIR="$dir" RUSTFLAGS=-Cinstrument-coverage cargo build --locked --release
    # The build scripts wrote profiles too.
    rm -rf "$dir/profiles"
    local MODULE_SO="$dir/release/${MODULE_SO##*/}"
    ./ci/tools/build-filter.sh zstd brotli
    request_tests
    "$tools/llvm-profdata" merge -sparse "$dir"/profiles/*.profraw -o "$dir/all.profdata"
    "$tools/llvm-cov" report "$MODULE_SO" -instr-profile="$dir/all.profdata" "$ROOT"/src/*.rs |
        tee "$dir/report.txt"
    "$tools/llvm-cov" show "$MODULE_SO" -instr-profile="$dir/all.profdata" "$ROOT"/src/*.rs \
        >"$dir/lines.txt"
}

# The README's build with clang, and the request tests that see the compressor most.
# In a subshell, because of the exports.
stage_clang() (
    ./ci/tools/build-nginx.sh
    export CC=clang CFLAGS=-flto RUSTFLAGS=-Clinker-plugin-lto CARGO_TARGET_DIR="$ROOT/target/clang"
    MODULE_SO="$CARGO_TARGET_DIR/$TARGET/release/${MODULE_SO##*/}"
    cargo build --locked --release --target "$TARGET"
    ./ci/tools/check-symbols.sh "$MODULE_SO"
    for name in body header config; do
        python3 "ci/t/test_$name.py"
    done
)

if [ "$#" -eq 0 ]; then
    set -- build clippy unit test valgrind
fi
for stage in "$@"; do
    declare -F "stage_$stage" >/dev/null || { echo "error: no stage $stage" >&2; exit 2; }
done
while [ "$#" -gt 0 ]; do
    stage="$1"
    shift
    if [[ $stage =~ ^(clippy|unit)$ && " $* " == *" test "* ]]; then
        beside+=("$stage")
        continue
    fi
    echo "== stage $stage"
    "stage_$stage"
done
